"""Stage S.5/G1: short real-MLT PCMStreamHandle nonblocking probe verification.

Verification-only. This script starts real S1 audio-only MLT worker epochs with
the production AudioExportSession/PCMStreamHandle, uses the real handle's
Condition RLock for before/try/after, returns actual PCM bytes to this driver,
and compares plain, adapter-only-disabled, and adapter+enabled observer timing.
It never uses blocking-read probes, never claims realtime acceptance, and does
not start 300-second or Stage C work.
"""
from __future__ import annotations

from array import array
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization
from mediastudio.engines.mlt import AudioExportSession
import mediastudio.engines.mlt.pcm_stream as pcm_stream
from mediastudio.engines.mlt.pcm_stream import PCMStreamConfig, PCMStreamOutcome, PCMStreamState
from underrun_v2 import ClockAuthorization, ClockUse, NonBlockingProductionReaderAdapter, RTUnderrunV2Verifier

OUT = ROOT / "docs/evidence/phase1847c3_s5_g1_real_handle.json"
CLOCK = time.perf_counter_ns
RATE = 192_000
FRAMES = 30
CONFIG = PCMStreamConfig(max_buffer_bytes=384_000, read_chunk_bytes=32_768)
PREBUFFER = 96_000


def _tone(path: Path):
    a = array("h")
    for i in range(FRAMES * 1600):
        a.append(int(3000 * math.sin(2 * math.pi * 440 * i / 48000)))
        a.append(int(2000 * math.sin(2 * math.pi * 660 * i / 48000)))
    raw = a.tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(raw)
    return raw


def _project(src: Path) -> Project:
    fps = FrameRate(30, 1)
    asset = MediaAsset(id="a", name="G1 tone", path=str(src), duration_frames=FRAMES, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="c", timeline_start=0, source_in=0, source_out=FRAMES)])
    seq = Sequence(id="seq_s5g1", name="S5 G1", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
    p = Project(id="project_s5g1", name="S5 G1", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)
    p.validate(check_files=True); return p


def _stats(values):
    values = sorted(values)
    return {"n": len(values), "min": values[0] if values else None, "median": statistics.median(values) if values else None, "max": values[-1] if values else None, "all": values}


def _run_one(mode: str, project: Project, raw: bytes) -> dict:
    expected = len(raw); clock = CLOCK
    auth = ClockAuthorization.s3_limited(); required = ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE
    grant_plan = plan_audio_export(project, check_files=True)
    grant = AudioDecodeAuthorization(grant_plan.plan_id, ("s5_g1_real_fixture",), "S5/G1 short verification-only real handle probe; not production authorization")
    record = {"mode": mode, "telemetry_enabled": mode == "adapter_enabled", "clock": "time.perf_counter_ns", "requested_pcm_bytes": expected, "config": CONFIG.__dict__}
    h = None; v = None; sampler = None
    try:
        t_call = clock(); h = AudioExportSession.start_pcm_stream(project, decode_authorization=grant, config=CONFIG); t_return = clock()
        assert type(h) is pcm_stream.PCMStreamHandle and type(h.reader) is pcm_stream.PCMChunkReader
        cv = h._cv; lock_id = id(cv); record.update({"handle_type": type(h).__name__, "reader_type": type(h.reader).__name__, "worker_pid": h.worker_pid, "condition_lock_identity": lock_id,
                                                        "condition_lock_type": type(cv._lock).__name__, "main_thread_id": threading.get_ident(), "call_to_return_ms": (t_return - t_call) / 1e6})
        adapter = None if mode == "plain_try" else NonBlockingProductionReaderAdapter(h, clock)
        if v is not None or mode == "adapter_enabled":
            v = RTUnderrunV2Verifier(expected_bytes=expected, prebuffer_target_bytes=PREBUFFER, clock=clock, clock_name="perf_counter_ns", authorization=auth, required_use=required,
                                     telemetry_enabled=True, ring_capacity=16_384); v.begin_prebuffer(t_call)
        # Same prebuffer polling policy for all modes. Nonblocking smoke only; not scheduling parity.
        t_pre_start = clock()
        while True:
            buffered = h.reader.buffered_bytes
            now = clock()
            if buffered >= PREBUFFER: break
            if now - t_pre_start > 10_000_000_000: raise TimeoutError("G1 prebuffer target not reached in 10s")
            time.sleep(0.0005)
        t_play = clock()
        if v is not None:
            assert v.prebuffer_sample(t_play, buffered) is True
        record.update({"prebuffer_wait_ms": (t_play - t_return) / 1e6, "buffered_at_prebuffer_target": buffered, "t_play_from_return_ms": (t_play - t_return) / 1e6})
        consumed = 0; sha = hashlib.sha256(); seq = 0; attempts = 0; kinds = {"full": 0, "partial": 0, "empty": 0, "eof": 0}
        try_ns = []; observe_ns = []; probes = []; observed_after_unlock = 0
        while consumed < expected:
            remaining = expected - consumed; target_request = min(CONFIG.read_chunk_bytes, remaining)
            # Real-time verification-only pacing to a nonblocking try at the planned demand. No blocking reader call.
            while True:
                now = clock(); planned = min(expected, (max(0, now - t_play) * RATE) // 1_000_000_000)
                allowed = planned - consumed
                if allowed >= target_request: break
                due = t_play + ((consumed + target_request) * 1_000_000_000 + RATE - 1) // RATE
                time.sleep(max(0.00005, (due - clock()) / 1_000_000_000))
            request = target_request; due = clock(); attempts += 1
            if mode == "plain_try":
                s = clock(); data = h.reader.try_read_chunk(max_bytes=request); elapsed = clock() - s
                assert not cv._is_owned(); kind = "empty" if data is None else ("eof" if data == b"" else ("full" if len(data) == request else "partial"))
            else:
                seq += 1; s = clock(); result = adapter.try_read(seq, scheduled_due_ns=due, requested_bytes=request); elapsed = clock() - s
                p = result.probe; data = result.data; kind = p.try_kind
                assert p.attested and p.atomic_same_lock and p.consumer_owner_ok and p.lock_identity == lock_id and p.lock_owned_before and p.lock_owned_after
                assert p.before.Y == p.before.X + p.before.B and p.after.Y == p.after.X + p.after.B
                assert not cv._is_owned() and threading.get_ident() == h._consumer_owner
                probes.append({"seq": seq, "try_kind": kind, "requested_bytes": request, "returned_bytes": None if data is None else len(data), "before": [p.before.X, p.before.Y, p.before.B, p.before.state],
                               "after": [p.after.X, p.after.Y, p.after.B, p.after.state], "lock_identity": p.lock_identity, "consumer_owner_ok": p.consumer_owner_ok, "atomic_same_lock": p.atomic_same_lock})
                if v is not None:
                    assert data is None or (type(data) is bytes and len(data) > 0) or data == b""
                    # For a real-time smoke read that returned bytes or empty while due, observe AFTER the lock was released.
                    assert not cv._is_owned()
                    o = clock(); v.observe(p); observe_ns.append(clock() - o); assert not cv._is_owned(); observed_after_unlock += 1
                else:
                    # Disabled means no verifier exists/observer is never called.
                    pass
            try_ns.append(elapsed); kinds[kind] = kinds.get(kind, 0) + 1
            if data is None:
                time.sleep(0.0002); continue
            if type(data) is not bytes or len(data) % 4 or len(data) > request or consumed + len(data) > expected: raise RuntimeError("G1 invalid real bytes/result")
            if len(data) == 0:
                break
            sha.update(data); consumed += len(data)
        t_data = clock()
        # On completed normal end, stop. Do not pass terminal EOF as an overdue DemandProbe to observe.
        end_wait = time.monotonic() + 10
        while h.state not in (PCMStreamState.SOURCE_EOF, PCMStreamState.COMPLETED):
            if time.monotonic() > end_wait: raise TimeoutError("G1 real handle did not reach EOF state")
            time.sleep(0.0005)
        core = h.finish(timeout=20); t_core = clock()
        assert core.state.value == "completed" and core.outcome is PCMStreamOutcome.COMPLETED and core.consumed_pcm_bytes == expected and core.delivered_pcm_bytes == expected
        terminal = {"eof_data_is_empty_bytes": False, "adapter_eof_probe": None}
        if mode == "plain_try":
            eof = h.reader.try_read_chunk(max_bytes=4); terminal["eof_data_is_empty_bytes"] = (eof == b"")
        else:
            ep = adapter.try_read(seq + 1, scheduled_due_ns=clock(), requested_bytes=4); terminal["eof_data_is_empty_bytes"] = (ep.data == b"")
            terminal["adapter_eof_probe"] = {"try_kind": ep.probe.try_kind, "returned_bytes": ep.probe.returned_bytes, "attested": ep.probe.attested, "atomic_same_lock": ep.probe.atomic_same_lock,
                                             "consumer_owner_ok": ep.probe.consumer_owner_ok, "before": [ep.probe.before.X, ep.probe.before.Y, ep.probe.before.B, ep.probe.before.state],
                                             "after": [ep.probe.after.X, ep.probe.after.Y, ep.probe.after.B, ep.probe.after.state], "observed_as_demand": False}
        result = None
        if v is not None:
            result = v.finish(core_outcome="completed", consumed_bytes=core.consumed_pcm_bytes)
        record["terminal"] = terminal; record["core"] = {"state": core.state.value, "outcome": core.outcome.value, "expected": core.expected_pcm_bytes, "delivered": core.delivered_pcm_bytes, "consumed": core.consumed_pcm_bytes,
                                                           "discarded": core.discarded_buffer_bytes, "peak_buffer": core.peak_buffer_bytes, "observed_excess": core.observed_excess_bytes, "worker_rc": core.worker_returncode, "consumer_run_rc": core.consumer_run_rc,
                                                           "worker_cleanup_verified": core.worker_cleanup_verified, "lease_cleanup_ok": core.lease_cleanup_ok}
        record.update({"data_bytes": consumed, "data_sha256": sha.hexdigest(), "expected_sha256": hashlib.sha256(raw).hexdigest(), "bytes_equal_expected": consumed == expected and sha.digest() == hashlib.sha256(raw).digest(),
                       "attempts": attempts, "try_kinds": kinds, "try_call_ns": _stats(try_ns), "observe_ns": _stats(observe_ns), "probes": probes, "observed_only_after_unlock": observed_after_unlock,
                       "prebuffer_to_data_ms": (t_data - t_play) / 1e6, "prebuffer_to_core_ms": (t_core - t_play) / 1e6})
        if result is not None:
            record["verifier_result"] = {"final_status": result.final_status.value, "passed": result.passed, "instrumentation_errors": list(result.instrumentation_errors), "finding_count": len(result.findings),
                                          "findings": [(f.classification.value, f.subtype, f.seq) for f in result.findings], "ring_events": len(result.ring_events), "ring_capacity": result.ring_capacity, "ring_dropped": result.ring_dropped,
                                          "demand_events": sum(1 for e in result.ring_events if e.get("kind") == "demand_probe")}
        handle_cleanup_ok = True
        h.close(timeout=10)
        assert h.closed and not h._reader_thread.is_alive() and not h._coord_thread.is_alive() and h._proc.poll() is not None and not h._lease.exists()
        assert core.lease_cleanup_ok and core.worker_exited and core.reader_exited and core.pipe_closed and core.cleanup_error is None
        record["cleanup"] = {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "worker_returncode": h._proc.poll(), "lease_exists": h._lease.exists(),
                             "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]}
        record["ok"] = True
        return record
    except BaseException as exc:
        import traceback
        record["ok"] = False; record["error"] = f"{type(exc).__name__}: {exc}"; record["traceback_tail"] = traceback.format_exc()[-2500:]
        return record
    finally:
        if h is not None and not h.closed:
            try: h.close(timeout=5)
            except Exception: pass


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--out", default=str(OUT)); parser.add_argument("--rounds", type=int, default=3); args = parser.parse_args()
    if type(args.rounds) is not int or args.rounds <= 0: raise ValueError("rounds must be positive")
    out = Path(args.out)
    report = {"schema": "mediastudio.phase1847c3.stage_s5.g1_real_handle.v1", "stage": "S.5/G1", "started_utc": datetime.now(timezone.utc).isoformat(), "scope": "Short real MLT S1 audio-only PCMStreamHandle, nonblocking try probe smoke only; not blocking-read/realtime/300s/StageC acceptance; verification layer only.",
              "head_before_commit": "590fde3", "clock_scope": "S3-limited verification candidate time.perf_counter_ns only; P0 monotonic harness unchanged", "rounds": args.rounds, "modes": []}
    try:
        with tempfile.TemporaryDirectory(prefix="s5-g1-", dir=str(ROOT / ".cache")) as td:
            src = Path(td) / "g1_tone.wav"; raw = _tone(src); project = _project(src)
            report.update({"source_wav_sha256": hashlib.sha256(src.read_bytes()).hexdigest(), "expected_pcm_bytes": len(raw), "expected_pcm_sha256": hashlib.sha256(raw).hexdigest(),
                           "pcm_config": CONFIG.__dict__, "frames": FRAMES, "prebuffer_target_bytes": PREBUFFER, "source_is_real_mlt_graph_media": True})
            for cycle in range(args.rounds):
                for mode in ("plain_try", "adapter_disabled", "adapter_enabled"):
                    row = _run_one(mode, project, raw); row["cycle"] = cycle; report["modes"].append(row); print(cycle, mode, row.get("ok"), row.get("try_kinds"), "try_med", row.get("try_call_ns", {}).get("median"), "obs_med", row.get("observe_ns", {}).get("median"), row.get("verifier_result", {}).get("final_status"), flush=True)
        report["all_modes_ok"] = all(x.get("ok") and x.get("bytes_equal_expected") for x in report["modes"])
        enabled = [x for x in report["modes"] if x.get("mode") == "adapter_enabled"]
        report["enabled_classified_pass"] = bool(enabled) and all(x.get("verifier_result", {}).get("final_status") == "PASS" and not x["verifier_result"]["instrumentation_errors"] for x in enabled)
        report["enabled_instrumentation_valid"] = bool(enabled) and all(x.get("verifier_result", {}).get("final_status") != "INSTRUMENTATION_INVALID" and not x["verifier_result"]["instrumentation_errors"] for x in enabled)
        report["summary_by_mode"] = {}
        for mode in ("plain_try", "adapter_disabled", "adapter_enabled"):
            rows = [x for x in report["modes"] if x.get("mode") == mode and x.get("ok")]
            kinds = {}
            for x in rows:
                for k, n in x["try_kinds"].items(): kinds[k] = kinds.get(k, 0) + n
            report["summary_by_mode"][mode] = {"epochs": len(rows), "try_kinds_total": kinds, "try_call_ns": _stats([v for x in rows for v in x["try_call_ns"]["all"]]),
                                               "observe_ns": _stats([v for x in rows for v in x["observe_ns"]["all"]]), "prebuffer_wait_ms": [x["prebuffer_wait_ms"] for x in rows],
                                               "prebuffer_to_data_ms": [x["prebuffer_to_data_ms"] for x in rows], "all_bytes_equal": all(x["bytes_equal_expected"] for x in rows),
                                               "ring_dropped_total": sum(x.get("verifier_result", {}).get("ring_dropped", 0) for x in rows)}
        report["status"] = "complete" if report["all_modes_ok"] else "failed"
    except BaseException as exc:
        import traceback
        report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-2500:]
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report["status"] == "complete" and report.get("enabled_instrumentation_valid") else 1


if __name__ == "__main__":
    raise SystemExit(main())
