"""Stage S.5/G2: short real-MLT blocking-read verification at the boundary of PCMChunkReader.

Verification-only. Real S1/S2 MLT workers and the real production PCMStreamHandle
are used. The first demand is a tiny 4-byte request scheduled just after the
handle returns, so the initial nonblocking try can observe an empty buffer and
the same consumer thread calls the real read_chunk(timeout) to enter blocking
continuation. We bypass/do not evaluate the normal 96k prebuffer for this
blocking-adapter smoke: verifier start_play uses prebuffer_target=4 and a
declared minimal buffered_bytes=4, not an actual prebuffer measurement. This
is NOT realtime/StageS acceptance and never starts 300-second or Stage C work.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gc
import hashlib
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization
from mediastudio.engines.mlt import AudioExportSession
import mediastudio.engines.mlt.pcm_stream as pcm_stream
from mediastudio.engines.mlt.pcm_stream import PCMStreamConfig, PCMStreamState, PCMStreamOutcome
from underrun_v2 import (
    BlockingProductionReaderAdapter, ConditionWaitObserver, ClockAuthorization, ClockUse,
    RTUnderrunV2Verifier,
)
from verify_phase1847c3_stage_s5_g1 import _tone, _project, _stats, _scheduled_due_ns, CLOCK, CLOCK_NAME, RATE

OUT = ROOT / "docs/evidence/phase1847c3_s5_g2_real_blocking.json"
FRAMES = 30
EXPECTED = FRAMES * 1600 * 4
CONFIG = PCMStreamConfig(max_buffer_bytes=384_000, read_chunk_bytes=32_768)
PREBUFFER_FOR_BLOCKING_SMOKE = 4


def _s2_project(src: Path, placeholder: Path) -> Project:
    fps = FrameRate(30, 1)
    va = MediaAsset(id="v", name="G2 black video placeholder", path=str(placeholder), duration_frames=FRAMES, frame_rate=fps, width=32, height=32, has_audio=False, kind="video")
    aa = MediaAsset(id="a", name="G2 audio tone", path=str(src), duration_frames=FRAMES, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    tracks = [Track(id="video", name="video", kind=TrackKind.VIDEO, clips=[Clip(asset_id="v", id="vc", timeline_start=0, source_in=0, source_out=FRAMES)]),
              Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="ac", timeline_start=0, source_in=0, source_out=FRAMES)])]
    seq = Sequence(id="seq_s5g2_s2", name="S5 G2 S2", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=tracks)
    p = Project(id="project_s5g2_s2", name="S5 G2 S2", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[va, aa], sequences=[seq], active_sequence_id=seq.id)
    p.validate(check_files=True); return p


def _run_one(kind: str, cycle: int, project: Project, raw: bytes, placeholder: Path | None) -> dict:
    expected = len(raw); clock = CLOCK
    if clock is not time.perf_counter_ns: raise ValueError("G2 only permits S3 candidate perf_counter_ns")
    plan = plan_audio_export(project, check_files=True); grant = AudioDecodeAuthorization(plan.plan_id, ("s5_g2_real_fixture",), "S5/G2 blocking verification-only real Handle fixture; not production authorization")
    record = {"kind": kind, "cycle": cycle, "expected_bytes": expected, "expected_sha256": hashlib.sha256(raw).hexdigest(), "clock": CLOCK_NAME,
              "prebuffer_evaluated": False, "prebuffer_bypass_for_blocking_smoke": True, "prebuffer_target_declared": PREBUFFER_FOR_BLOCKING_SMOKE, "config": CONFIG.__dict__,
              "failure": None}
    h = None; tracker = None; v = None
    try:
        t_call = clock(); kwargs = {} if placeholder is None else {"placeholder_path": placeholder}
        h = AudioExportSession.start_pcm_stream(project, decode_authorization=grant, config=CONFIG, **kwargs); t_handle_return = clock()
        if type(h) is not pcm_stream.PCMStreamHandle: raise AssertionError("not the real production PCMStreamHandle")
        cv = h._cv; lock_id = id(cv); adapter = BlockingProductionReaderAdapter(h, clock); tracker = ConditionWaitObserver(cv, clock)
        v = RTUnderrunV2Verifier(expected_bytes=expected, prebuffer_target_bytes=PREBUFFER_FOR_BLOCKING_SMOKE, clock=clock, clock_name="perf_counter_ns",
                                 authorization=ClockAuthorization.s3_limited(), required_use=ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE, telemetry_enabled=True, ring_capacity=16_384)
        # Blocking adapter smoke: t_play is an actual perf-clock boundary, but the
        # normal 96k prebuffer is deliberately bypassed (declared minimal value 4).
        t_play = t_handle_return; v.start_play(t_play, buffered_bytes=PREBUFFER_FOR_BLOCKING_SMOKE)
        record.update({"worker_pid": h.worker_pid, "handle_type": type(h).__name__, "reader_type": type(h.reader).__name__, "condition_lock_type": type(cv._lock).__name__, "condition_lock_identity": lock_id,
                       "main_thread_id": threading.get_ident(), "t_handle_return_ns": t_handle_return, "t_play_ns": t_play, "call_to_handle_return_ms": (t_handle_return - t_call) / 1e6})
        consumed = 0; sha = hashlib.sha256(); seq = 0; attempts = 0; probes = []; kinds = {}; blocking_continuations = 0; actual_wait_probes = 0; total_wait_calls = 0
        max_attempts = 100
        while consumed < expected and attempts < max_attempts:
            attempts += 1
            request = 4 if attempts == 1 else min(CONFIG.read_chunk_bytes, expected - consumed)
            scheduled_due_ns = _scheduled_due_ns(t_play, consumed, request)
            while clock() < scheduled_due_ns: time.sleep(max(0.00002, (scheduled_due_ns - clock()) / 1_000_000_000))
            call_start_ns = clock(); seq += 1
            with tracker:
                res = adapter.read_chunk(seq, scheduled_due_ns=scheduled_due_ns, requested_bytes=request, timeout=2.0)
                call_return_ns = clock()
            wait_calls = tracker.snapshot(); p = res.probe; data = res.data
            if cv._is_owned(): raise AssertionError("G2 adapter returned while Condition lock still owned")
            if tracker.count != len(wait_calls): raise AssertionError("G2 wait diagnostic changed during probe handling")
            actually_waited = len(wait_calls) > 0
            if res.used_blocking_continuation:
                blocking_continuations += 1
                if p.blocking_start_ns is None or p.blocking_end_ns is None or p.block_kind is None: raise AssertionError("G2 incomplete blocking evidence")
                if p.after_block is None: raise AssertionError("G2 missing after_block")
                if p.blocking_end_ns < p.blocking_start_ns or call_return_ns < p.blocking_end_ns or p.blocking_start_ns < p.lock_release_boundary_before_exit_ns: raise AssertionError("G2 blocking boundary order")
                if p.after_block.X != p.after.X + p.block_returned_bytes or p.after_block.Y < p.after.Y or p.after_block.Y != p.after_block.X + p.after_block.B: raise AssertionError("G2 after_block counter constraint failed")
                if p.block_snapshot_race_possible is not False: raise AssertionError("G2 real after_block snapshot was not proven coherent")
            if actually_waited: actual_wait_probes += 1
            total_wait_calls += len(wait_calls); kinds[p.block_kind or p.try_kind] = kinds.get(p.block_kind or p.try_kind, 0) + 1
            probes.append({"seq": seq, "requested_bytes": request, "returned_bytes": None if data is None else len(data), "try_kind": p.try_kind, "block_kind": p.block_kind, "block_returned_bytes": p.block_returned_bytes,
                           "used_blocking_continuation": res.used_blocking_continuation, "actually_entered_condition_wait": actually_waited, "condition_wait_calls": wait_calls,
                           "scheduled_due_ns": scheduled_due_ns, "call_start_ns": call_start_ns, "call_return_ns": call_return_ns, "call_late_ns": max(0, call_start_ns - scheduled_due_ns),
                           "read_duration_ns": call_return_ns - call_start_ns, "adapter_call_return_ns": res.call_return_ns,
                           "lock_before_ns": p.lock_before_ns, "lock_acquired_ns": p.lock_acquired_ns, "try_completed_ns": p.try_completed_ns, "lock_release_boundary_before_exit_ns": p.lock_release_boundary_before_exit_ns,
                           "blocking_start_ns": p.blocking_start_ns, "blocking_end_ns": p.blocking_end_ns,
                           "before": [p.before.X, p.before.Y, p.before.B, p.before.state], "after": [p.after.X, p.after.Y, p.after.B, p.after.state],
                           "after_block": None if p.after_block is None else [p.after_block.X, p.after_block.Y, p.after_block.B, p.after_block.state],
                           "atomic_same_lock": p.atomic_same_lock, "block_snapshot_race_possible": p.block_snapshot_race_possible, "consumer_owner_ok": p.consumer_owner_ok, "attested": p.attested, "lock_identity": p.lock_identity})
            if not (p.attested and p.atomic_same_lock and p.consumer_owner_ok and p.lock_identity == lock_id and p.lock_owned_before and p.lock_owned_after): raise AssertionError("G2 real Probe lock/owner/attestation violation")
            # Observe only after adapter exited the real Condition lock.
            v.observe(p)
            if data is None or block_kind_terminal(p):
                if p.block_kind in ("failure", "cancelled"):
                    record["failure"] = f"terminal blocking {p.block_kind} at seq {seq}"; break
                if p.block_kind == "timeout":
                    time.sleep(0.0005); continue
                raise AssertionError("G2 unexpected no-data blocking result")
            if type(data) is not bytes or len(data) % 4 or len(data) > request or consumed + len(data) > expected: raise AssertionError("G2 invalid actual PCM chunk")
            if len(data) == 0: raise AssertionError("G2 unexpected EOF before expected bytes")
            sha.update(data); consumed += len(data)
        t_data = clock()
        if consumed != expected: raise AssertionError(f"G2 did not drain expected bytes: {consumed}/{expected}")
        if attempts >= max_attempts: raise AssertionError("G2 exceeded attempt cap")
        end_wait = clock() + 20_000_000_000
        while h.state not in (PCMStreamState.SOURCE_EOF, PCMStreamState.COMPLETED):
            if clock() > end_wait: raise TimeoutError("G2 real handle did not reach EOF")
            time.sleep(0.0005)
        core = h.finish(timeout=30); t_core = clock()
        result = v.finish(core_outcome="completed", consumed_bytes=core.consumed_pcm_bytes)
        record.update({"attempts": attempts, "blocking_continuations": blocking_continuations, "probes_with_actual_condition_wait": actual_wait_probes, "total_condition_wait_calls": total_wait_calls,
                       "probe_kinds": kinds, "probes": probes, "data_bytes": consumed, "data_sha256": sha.hexdigest(), "bytes_equal_expected": sha.digest() == hashlib.sha256(raw).digest(),
                       "all_probe_properties_ok": True, "t_data_ns": t_data, "t_core_ns": t_core, "handle_return_to_data_ms": (t_data - t_handle_return) / 1e6,
                       "core": {"state": core.state.value, "outcome": core.outcome.value, "expected": core.expected_pcm_bytes, "delivered": core.delivered_pcm_bytes, "consumed": core.consumed_pcm_bytes, "discarded": core.discarded_buffer_bytes,
                                "peak_buffer": core.peak_buffer_bytes, "observed_excess": core.observed_excess_bytes, "consumer_run_rc": core.consumer_run_rc, "worker_returncode": core.worker_returncode,
                                "consumer_stop_called": core.consumer_stop_called, "worker_cleanup_verified": core.worker_cleanup_verified, "lease_cleanup_ok": core.lease_cleanup_ok, "worker_exited": core.worker_exited, "reader_exited": core.reader_exited, "pipe_closed": core.pipe_closed},
                       "verifier_result": {"final_status": result.final_status.value, "passed": result.passed, "instrumentation_errors": list(result.instrumentation_errors), "finding_count": len(result.findings),
                                           "findings": [(f.classification.value, f.subtype, f.seq, f.gap_bytes, f.returned_bytes, f.timeout, dict(f.details)) for f in result.findings], "ring_events": len(result.ring_events),
                                           "ring_capacity": result.ring_capacity, "ring_dropped": result.ring_dropped, "demand_events": sum(1 for e in result.ring_events if e.get("kind") == "demand_probe")}})
        h.close(timeout=10)
        if not (h.closed and not h._reader_thread.is_alive() and not h._coord_thread.is_alive() and h._proc.poll() is not None and not h._lease.exists()): raise AssertionError("G2 cleanup incomplete")
        record["cleanup"] = {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "worker_returncode": h._proc.poll(), "lease_exists": h._lease.exists(),
                             "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]}
        record["ok"] = True
        return record
    except BaseException as exc:
        import traceback
        record["error"] = f"{type(exc).__name__}: {exc}"; record["traceback_tail"] = traceback.format_exc()[-3000:]; record["ok"] = False
        return record
    finally:
        if tracker is not None:
            try: tracker.restore()
            except Exception: pass
        if h is not None and not h.closed:
            try: h.close(timeout=5)
            except Exception: pass


def block_kind_terminal(p) -> bool:
    return p.block_kind in ("eof", "failure", "cancelled")


def _summary(rows: list[dict]) -> dict:
    good = [x for x in rows if x.get("ok")]
    return {"epochs": len(rows), "ok_epochs": len(good), "all_pcm_bytes_sha_match": all(x.get("bytes_equal_expected") for x in good),
            "blocking_continuations_total": sum(x.get("blocking_continuations", 0) for x in good), "probes_with_actual_condition_wait_total": sum(x.get("probes_with_actual_condition_wait", 0) for x in good),
            "total_condition_wait_calls": sum(x.get("total_condition_wait_calls", 0) for x in good),
            "actual_wait_probes_by_epoch": [x.get("probes_with_actual_condition_wait") for x in good],
            "first_request_blocked_by_epoch": [bool(x.get("probes") and x["probes"][0].get("actually_entered_condition_wait")) for x in good],
            "final_statuses": [x.get("verifier_result", {}).get("final_status") for x in good], "instrumentation_errors": sorted(set(e for x in good for e in x.get("verifier_result", {}).get("instrumentation_errors", []))),
            "ring_dropped_total": sum(x.get("verifier_result", {}).get("ring_dropped", 0) for x in good)}


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--out", default=str(OUT)); parser.add_argument("--epochs", type=int, default=3); args = parser.parse_args()
    if args.epochs < 3: raise ValueError("G2 requires at least 3 fresh epochs per graph kind")
    report = {"schema": "mediastudio.phase1847c3.stage_s5.g2_real_blocking.v1", "stage": "S.5/G2", "started_utc": datetime.now(timezone.utc).isoformat(), "head_before_commit": "d668280",
              "scope": "Short real MLT S1/S2 PCMStreamHandle blocking-read adapter verification only. Normal96k prebuffer NOT evaluated (minimal declared4 bypass); not realtime/StageS acceptance; no300s/StageC/G3.",
              "clock_scope": "All event/diagnostic/wait-wrapper clock samples use S3-limited verification time.perf_counter_ns. read_chunk internal timeout uses its own Python monotonic seconds and is not a verifier event timestamp.",
              "wait_observer_scope": "ConditionWaitObserver wraps only the verification-observed Condition INSTANCE wait to count Python-level wait invocations; restored after each epoch. Diagnostic only, adds verification perturbation, not exact OS wakeup/release timestamp and never used as DemandProbe verifier timestamps.",
              "config": CONFIG.__dict__, "frames": FRAMES, "expected_pcm_bytes": EXPECTED, "epochs_requested_per_kind": args.epochs, "modes": []}
    try:
        with tempfile.TemporaryDirectory(prefix="s5-g2-", dir=str(ROOT / ".cache")) as td:
            base = Path(td); src = base / "g2_tone.wav"; raw = _tone(src); s1 = _project(src)
            video = base / "g2_black_30.mp4"; ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
            subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", str(FRAMES), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)], check=True, timeout=60)
            s2 = _s2_project(src, video)
            report.update({"source_wav_sha256": hashlib.sha256(src.read_bytes()).hexdigest(), "expected_pcm_sha256": hashlib.sha256(raw).hexdigest(), "placeholder_sha256": hashlib.sha256(video.read_bytes()).hexdigest()})
            for kind, project, placeholder in (("s1_audio_only", s1, None), ("s2_video_placeholder", s2, video)):
                for cycle in range(args.epochs):
                    row = _run_one(kind, cycle, project, raw, placeholder); report["modes"].append(row)
                    print(kind, cycle, row.get("ok"), "blocks", row.get("blocking_continuations"), "actualwait", row.get("probes_with_actual_condition_wait"), "waitcalls", row.get("total_condition_wait_calls"), "kinds", row.get("probe_kinds"), "ver", row.get("verifier_result", {}).get("final_status"), row.get("error"), flush=True)
                    gc.collect()
        report["summary_by_kind"] = {kind: _summary([x for x in report["modes"] if x["kind"] == kind]) for kind in ("s1_audio_only", "s2_video_placeholder")}
        report["all_epochs_ok"] = all(x.get("ok") and x.get("bytes_equal_expected") for x in report["modes"])
        report["all_instrumentation_valid"] = all(x.get("verifier_result", {}).get("final_status") != "INSTRUMENTATION_INVALID" and not x.get("verifier_result", {}).get("instrumentation_errors") for x in report["modes"] if x.get("ok"))
        report["all_kinds_have_actual_waits"] = all(v["probes_with_actual_condition_wait_total"] > 0 for v in report["summary_by_kind"].values())
        report["status"] = "complete" if report["all_epochs_ok"] and report["all_instrumentation_valid"] and report["all_kinds_have_actual_waits"] else "incomplete_or_failed"
    except BaseException as exc:
        import traceback
        report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-3000:]
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    out = Path(args.out); out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("status") == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
