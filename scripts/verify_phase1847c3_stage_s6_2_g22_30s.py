"""Stage S.6.2/G2.2 30-second normal media-rate sustained verification.

Real MLT S1/S2 fresh handles, normal actual 96,000-byte prebuffer, fixed
100ms tick / 19200B nominal plan (same media rate), real adapter/bytes and
consumer Condition.wait observer. Records per-tick buffer/delivery/consumption,
partial/timeout/wait facts, and ProcessResourceSampler CPU/RSS/threads/handles
curves for the worker and host measurement process. Verification-only: no
production/config/buffer/chunk/prebuffer/priority changes, no300s/StageC.
"""
from __future__ import annotations

import argparse
from array import array
from datetime import datetime, timezone
import gc
import hashlib
import json
import math
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization
from mediastudio.engines.mlt import AudioExportSession
import mediastudio.engines.mlt.pcm_stream as pcm_stream
from mediastudio.engines.mlt.pcm_stream import PCMStreamConfig, PCMStreamState, PCMStreamOutcome
from underrun_v2 import BlockingProductionReaderAdapter
from s6_2_g1_timing import WaitRoleRegistry, attribute_wait, build_fixed_plan, overdue_allocations, partition_timeline, plan_identity, summarize_waits, validate_transaction
from verify_phase1847c3_stage_s6_2_g2 import ProductionConsumerWaitObserver, _entry_cause, _wait_dict, _classify_attempt
from stage_s_resource_sampler import ProcessResourceSampler

OUT = ROOT / "docs/evidence/phase1847c3_s6_2_g22_30s.json"
FRAMES = 900
EXPECTED = FRAMES * 1600 * 4
BPS = 192_000; TICK_NS = 100_000_000; NOMINAL = 19_200; PREBUFFER = 96_000; PREBUFFER_TIMEOUT_NS = 30_000_000_000; READ_TIMEOUT_S = 2.0
CONFIG = PCMStreamConfig(max_buffer_bytes=384_000, read_chunk_bytes=32_768)
CLOCK = time.perf_counter_ns


def _tone(path: Path, frames: int) -> bytes:
    a = array("h")
    for i in range(frames * 1600):
        a.append(int(3000 * math.sin(2 * math.pi * 440 * i / 48000)))
        a.append(int(2000 * math.sin(2 * math.pi * 660 * i / 48000)))
    raw = a.tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(raw)
    return raw


def _s1(src: Path) -> Project:
    fps = FrameRate(30, 1)
    asset = MediaAsset(id="a", name="G2.2 sustained tone", path=str(src), duration_frames=FRAMES, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="c", timeline_start=0, source_in=0, source_out=FRAMES)])
    seq = Sequence(id="seq_s6g22_s1", name="S6.2 G2.2 S1", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
    p = Project(id="project_s6g22_s1", name="S6.2 G2.2 S1", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)
    p.validate(check_files=True); return p


def _s2(src: Path, placeholder: Path) -> Project:
    fps = FrameRate(30, 1)
    va = MediaAsset(id="v", name="G2.2 black placeholder", path=str(placeholder), duration_frames=FRAMES, frame_rate=fps, width=32, height=32, has_audio=False, kind="video")
    aa = MediaAsset(id="a", name="G2.2 sustained tone", path=str(src), duration_frames=FRAMES, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    tracks = [Track(id="video", name="video", kind=TrackKind.VIDEO, clips=[Clip(asset_id="v", id="vc", timeline_start=0, source_in=0, source_out=FRAMES)]),
              Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="ac", timeline_start=0, source_in=0, source_out=FRAMES)])]
    seq = Sequence(id="seq_s6g22_s2", name="S6.2 G2.2 S2", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=tracks)
    p = Project(id="project_s6g22_s2", name="S6.2 G2.2 S2", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[va, aa], sequences=[seq], active_sequence_id=seq.id)
    p.validate(check_files=True); return p


def _run_epoch(kind: str, cycle: int, project, raw: bytes, placeholder: Path | None) -> dict:
    expected = len(raw); clock = CLOCK
    if clock is not time.perf_counter_ns: raise ValueError("G2.2 requires perf_counter_ns")
    export = plan_audio_export(project, check_files=True)
    grant = AudioDecodeAuthorization(export.plan_id, ("s6_2_g22_sustained_fixture",), "S.6.2/G2.2 30-second verification-only sustained fixture; not production authorization")
    row = {"kind": kind, "cycle": cycle, "expected_pcm_bytes": expected, "expected_sha256": hashlib.sha256(raw).hexdigest(), "clock": "perf_counter_ns",
           "config": CONFIG.__dict__, "frames": FRAMES, "duration_s": FRAMES / 30.0, "normal_prebuffer_target_bytes": PREBUFFER, "tick_ns": TICK_NS, "nominal_bytes_per_tick": NOMINAL,
           "bytes_per_second": BPS, "planned_tick_count": expected // NOMINAL, "status": "running", "ok": False, "error": None, "traceback_tail": None}
    h = None; observer = None; sampler = None
    try:
        t_call = clock(); kwargs = {} if placeholder is None else {"placeholder_path": placeholder}
        h = AudioExportSession.start_pcm_stream(project, decode_authorization=grant, config=CONFIG, **kwargs); t_return = clock()
        if type(h) is not pcm_stream.PCMStreamHandle: raise AssertionError("G2.2 requires real production PCMStreamHandle")
        cv = h._cv; cv_id = id(cv); main_tid = threading.get_ident(); registry = WaitRoleRegistry(main_tid); adapter = BlockingProductionReaderAdapter(h, clock)
        sampler = ProcessResourceSampler(h.worker_pid, interval_s=0.5, lease_path=h._lease, t0_ns=t_call, label=f"G2.2-{kind}-{cycle}"); sampler.start()
        row.update({"handle_type": type(h).__name__, "reader_type": type(h.reader).__name__, "worker_pid": h.worker_pid, "condition_lock_type": type(cv._lock).__name__,
                    "condition_id": cv_id, "consumer_thread_id": main_tid, "t_call_ns": t_call, "t_handle_return_ns": t_return, "call_to_handle_return_ms": (t_return - t_call) / 1e6})
        observer = ProductionConsumerWaitObserver(handle=h, clock=clock, registry=registry); observer.install()
        deadline = t_return + PREBUFFER_TIMEOUT_NS
        while True:
            buffered = h.reader.buffered_bytes; now = clock()
            if buffered >= PREBUFFER: break
            if now >= deadline: raise TimeoutError(f"G2.2 normal prebuffer timeout actual={buffered}/{PREBUFFER}")
            time.sleep(0.002)
        t_play = clock(); buffered_at_target = h.reader.buffered_bytes
        if buffered_at_target < PREBUFFER: raise AssertionError("G2.2 prebuffer regressed")
        with cv:
            delivered_at_play = int(h._delivered); buffer_at_play = len(h._buffer); state_at_play = h._state.value
        worker_alive_at_play = h._proc.poll() is None
        plan = build_fixed_plan(t_play, expected, tick_ns=TICK_NS, bps=BPS); ident = plan_identity(plan)
        if len(plan) != expected // NOMINAL or any(a.nominal_bytes != NOMINAL for a in plan): raise AssertionError("G2.2 fixed plan shape unexpected")
        row.update({"t_play_ns": t_play, "buffered_at_target": buffered_at_target, "prebuffer_wait_from_return_ms": (t_play - t_return) / 1e6,
                    "prebuffer_wait_from_call_ms": (t_play - t_call) / 1e6, "delivered_at_play": delivered_at_play, "buffer_at_play": buffer_at_play,
                    "state_at_play": state_at_play, "worker_alive_at_play": worker_alive_at_play, "producer_active_at_play": bool(delivered_at_play < expected and worker_alive_at_play),
                    "plan_identity_before": ident, "allocations": [{"tick_index": a.tick_index, "nominal_bytes": a.nominal_bytes, "cumulative_target": a.cumulative_target,
                                                                    "tick_due_ns": a.tick_due_ns, "last_sample_due_ns": a.last_sample_due_ns} for a in plan]})
        consumed = 0; sha = hashlib.sha256(); reads = []; wait_events = []; max_overdue_observed = 0
        for alloc in plan:
            now = clock()
            if now < alloc.tick_due_ns: time.sleep((alloc.tick_due_ns - now) / 1_000_000_000)
            overdue = overdue_allocations(plan, alloc.tick_index - 1, clock()); max_overdue_observed = max(max_overdue_observed, len(overdue))
            before_records = len(observer.records); observer.current_request = alloc.nominal_bytes
            call_start = clock(); res = adapter.read_chunk(alloc.tick_index, scheduled_due_ns=alloc.tick_due_ns, requested_bytes=alloc.nominal_bytes, timeout=READ_TIMEOUT_S); call_return = clock(); observer.current_request = None
            p = res.probe; data = res.data; R = None if data is None else len(data)
            if p.scheduled_due_ns != alloc.tick_due_ns: raise AssertionError("G2.2 scheduled due rewritten")
            if not (p.attested and p.atomic_same_lock and p.consumer_owner_ok and p.lock_identity == cv_id and p.lock_owned_before and p.lock_owned_after): raise AssertionError("G2.2 Probe lock/identity invalid")
            if cv._is_owned(): raise AssertionError("G2.2 adapter returned holding Condition")
            new_obs = observer.records[before_records:]; exp = dict(expected_consumer_thread_id=main_tid, expected_reader_id=cv_id, expected_condition_id=cv_id,
                                                                    expected_requested_bytes=alloc.nominal_bytes, role_registry=registry)
            attrs = [attribute_wait(o, **exp) for o in new_obs]; summary = summarize_waits(new_obs, **exp); causes = [_entry_cause(o, a) for o, a in zip(new_obs, attrs)]
            supply = _classify_attempt(R, alloc.nominal_bytes, p, causes)
            special = [("condition_wait_wall", o.entered_ns, o.returned_ns) for o in new_obs]; segs = partition_timeline(call_start, call_return, special); audit = validate_transaction(segs, call_start, call_return)
            if not audit.ok: raise AssertionError(f"G2.2 timing partition invalid {audit.reasons}")
            if R is not None and R > alloc.nominal_bytes: raise AssertionError("G2.2 returned beyond nominal")
            if R is not None and R > 0:
                if consumed + R > expected: raise AssertionError("G2.2 consumed beyond expected")
                sha.update(data); consumed += R
            wait_rows = [_wait_dict(o, a, c) for o, a, c in zip(new_obs, attrs, causes)]; wait_events.extend(wait_rows)
            reads.append({"tick_index": alloc.tick_index, "tick_due_ns": alloc.tick_due_ns, "last_sample_due_ns": alloc.last_sample_due_ns, "nominal_bytes": alloc.nominal_bytes, "cumulative_target": alloc.cumulative_target,
                          "requested_bytes": alloc.nominal_bytes, "returned_bytes": R, "call_start_ns": call_start, "call_return_ns": call_return,
                          "dispatch_late_ns": max(0, call_start - alloc.tick_due_ns), "read_wall_ns": call_return - call_start, "request_return_after_due_ns": call_return - alloc.last_sample_due_ns,
                          "try_kind": p.try_kind, "block_kind": p.block_kind, "blocking_start_ns": p.blocking_start_ns, "blocking_end_ns": p.blocking_end_ns,
                          "actual_X_before": p.before.X, "actual_X_after": p.after.X, "actual_Y_before": p.before.Y, "actual_Y_after": p.after.Y,
                          "buffer_before": p.before.B, "buffer_after": p.after.B, "buffer_net_change": p.after.B - p.before.B,
                          "supply_classification": supply, "consumer_wait_calls": len(new_obs), "wait_events": wait_rows,
                          "wait_summary": {"status": summary.status, "upstream_wait_ns": summary.upstream_wait_ns, "condition_wait_wall_ns": summary.condition_wait_wall_ns, "categories": list(summary.categories), "reason": summary.reason},
                          "timing_transaction": {"ok": audit.ok, "reasons": list(audit.reasons), "sum_ns": audit.sum_ns, "wait_overlaps_service": audit.wait_overlaps_service}})
            if plan_identity(plan) != ident: raise AssertionError("G2.2 actual observations mutated plan")
        t_data = clock(); observer.restore()
        row.update({"t_data_ns": t_data, "data_bytes": consumed, "data_sha256": sha.hexdigest(), "data_sha_matches": sha.hexdigest() == hashlib.sha256(raw).hexdigest(),
                    "play_to_data_ms": (t_data - t_play) / 1e6, "handle_return_to_data_ms": (t_data - t_return) / 1e6, "read_allocations": reads,
                    "plan_identity_after": plan_identity(plan), "plan_unchanged": plan_identity(plan) == ident, "max_overdue_allocations_seen": max_overdue_observed,
                    "real_consumer_wait_calls": len(observer.records), "nonconsumer_wait_calls_not_recorded": observer.nonconsumer_wait_calls,
                    "reads_executed": len(reads)})
        if consumed == expected:
            end_deadline = clock() + 20_000_000_000
            while h.state not in (PCMStreamState.SOURCE_EOF, PCMStreamState.COMPLETED):
                if clock() > end_deadline: raise TimeoutError("G2.2 handle did not reach EOF")
                time.sleep(0.0005)
            core = h.finish(timeout=30)
        else:
            core = h.stop(timeout=15) if h.result is None else h.result
        t_core = clock(); resources = sampler.finish(); sampler = None
        h.close(timeout=10); t_closed = clock()
        cleanup = {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "worker_returncode": h._proc.poll(), "lease_exists": h._lease.exists(),
                   "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))], "observer_restored": not observer._installed}
        cleanup_ok = bool(cleanup["closed"] and not cleanup["reader_alive"] and not cleanup["coord_alive"] and cleanup["worker_returncode"] == 0 and not cleanup["lease_exists"]
                          and not cleanup["pcm_threads_remaining"] and cleanup["observer_restored"] and core.worker_exited and core.reader_exited and core.pipe_closed
                          and core.lease_cleanup_ok and core.worker_cleanup_verified and core.cleanup_error is None)
        core_ok = bool(core.state is PCMStreamState.COMPLETED and core.outcome is PCMStreamOutcome.COMPLETED and core.worker_returncode == 0 and core.consumer_run_rc == 0
                       and core.consumer_stop_called and core.delivered_pcm_bytes == expected and core.consumed_pcm_bytes == expected and core.discarded_buffer_bytes == 0)
        supply_counts = {}
        for r in reads: supply_counts[r["supply_classification"]] = supply_counts.get(r["supply_classification"], 0) + 1
        ys = [delivered_at_play] + [r["actual_Y_after"] for r in reads]
        increments = [r["buffer_before"] - previous for r, previous in zip(reads, [buffer_at_play] + [x["buffer_after"] for x in reads[:-1]])]
        row.update({"t_core_ns": t_core, "t_closed_ns": t_closed, "total_call_to_closed_ms": (t_closed - t_call) / 1e6,
                    "core": {"state": core.state.value, "outcome": core.outcome.value, "expected": core.expected_pcm_bytes, "delivered": core.delivered_pcm_bytes, "consumed": core.consumed_pcm_bytes,
                             "discarded": core.discarded_buffer_bytes, "peak_buffer": core.peak_buffer_bytes, "worker_returncode": core.worker_returncode, "consumer_run_rc": core.consumer_run_rc,
                             "consumer_stop_called": core.consumer_stop_called, "worker_cleanup_verified": core.worker_cleanup_verified, "lease_cleanup_ok": core.lease_cleanup_ok},
                    "cleanup": cleanup, "cleanup_ok": cleanup_ok, "core_ok": core_ok, "resources": resources,
                    "supply_classification_counts": supply_counts, "returned_bytes_values": sorted(set(r["returned_bytes"] for r in reads)),
                    "producer_delivery_progressed_after_play": max(ys) > delivered_at_play, "max_delivered_observed": max(ys), "delivery_positive_steps": sum(b > a for a, b in zip(ys, ys[1:])),
                    "buffer_before_values": [r["buffer_before"] for r in reads], "buffer_after_values": [r["buffer_after"] for r in reads],
                    "buffer_before_min": min(r["buffer_before"] for r in reads), "buffer_before_max": max(r["buffer_before"] for r in reads),
                    "buffer_after_min": min(r["buffer_after"] for r in reads), "buffer_after_max": max(r["buffer_after"] for r in reads),
                    "buffer_refill_steps_positive": sum(v > 0 for v in increments), "buffer_refill_step_values": increments,
                    "all_timing_partitions_ok": all(r["timing_transaction"]["ok"] for r in reads), "all_requested_nominal": all(r["requested_bytes"] == NOMINAL for r in reads),
                    "all_returned_nominal": all(r["returned_bytes"] == NOMINAL for r in reads), "no_timeouts": sum(r["try_kind"] == "timeout" or r["block_kind"] == "timeout" for r in reads) == 0,
                    "no_partial": sum(r["supply_classification"] == "SUPPLY_PARTIAL" for r in reads) == 0, "real_consumer_wait_rows": wait_events,
                    "total_cumulative_target_at_end": plan[-1].cumulative_target})
        gates = {"data_sha_matches": bool(row["data_sha_matches"]), "consumed_equals_expected": consumed == expected, "core_ok": core_ok, "cleanup_ok": cleanup_ok,
                 "all_timing_partitions_ok": row["all_timing_partitions_ok"], "plan_unchanged": row["plan_unchanged"], "all_requests_nominal": row["all_requested_nominal"],
                 "producer_active_at_play": row["producer_active_at_play"], "producer_progressed_after_play": row["producer_delivery_progressed_after_play"],
                 "all_planned_ticks_executed": len(reads) == len(plan) == expected // NOMINAL, "all_returns_full_nominal": row["all_returned_nominal"],
                 "all_supply_ok_full": len(reads) > 0 and all(r["supply_classification"] == "SUPPLY_OK_FULL" for r in reads), "no_consumer_waits": row["real_consumer_wait_calls"] == 0}
        row["acceptance_gates"] = gates; row["ok"] = all(gates.values()); row["status"] = "complete" if row["ok"] else "checks_failed"
        return row
    except BaseException as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"; row["traceback_tail"] = traceback.format_exc()[-4000:]; row["ok"] = False; row["status"] = "failed"
        return row
    finally:
        if observer is not None and observer._installed:
            try: observer.restore()
            except BaseException: pass
        if sampler is not None:
            try: row.setdefault("resources_after_failure", sampler.finish())
            except BaseException: pass
        if h is not None and not h.closed:
            try: h.close(timeout=10)
            except BaseException: pass
        if h is not None:
            row.setdefault("cleanup_finally", {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "lease_exists": h._lease.exists(),
                                                "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]})


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()
    report = {"schema": "mediastudio.phase1847c3.stage_s6_2.g22.sustained30s.v1", "stage": "S.6.2/G2.2", "started_utc": datetime.now(timezone.utc).isoformat(),
              "head_before_commit": "092fc477f751a48ed4bb79390020531108a50a46", "scope": "30-second normal media-rate S1/S2 sustained verification; normal actual96k prebuffer/fixed100ms plan/real PCM/resource sampling; verification-only; no300s/StageC/production changes.",
              "status": "running", "frames": FRAMES, "duration_s": FRAMES / 30.0, "expected_pcm_bytes": EXPECTED, "config": CONFIG.__dict__, "normal_prebuffer_target_bytes": PREBUFFER,
              "tick_ns": TICK_NS, "nominal_bytes_per_tick": NOMINAL, "planned_tick_count": EXPECTED // NOMINAL, "bytes_per_second": BPS,
              "resource_sampling": "ProcessResourceSampler 0.5s interval for host measurement process and real worker; raw samples retained. Host CPU/RSS includes measurement script/observer/evidence memory, not solely verifier cost; worker CPU/RSS/threads/handles are direct worker observations. No causal attribution/resource acceptance threshold predeclared.",
              "wait_semantics": "Same real consumer Condition.wait observer; wall-only if any real shortage wait => WAIT_ATTRIBUTION_INDETERMINATE/WAIT_WALL_NOT_SEPARABLE and pure upstream null, never guessed.",
              "python": platform.python_version(), "platform": platform.platform(), "python_version": platform.python_version(), "results": []}
    try:
        with tempfile.TemporaryDirectory(prefix="s6-g22-", dir=str(ROOT / ".cache")) as td:
            base = Path(td); src = base / "g22_tone_30s.wav"; raw = _tone(src, FRAMES); s1 = _s1(src)
            video = base / "g22_black_900.mp4"; ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
            subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", str(FRAMES), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)], check=True, timeout=90)
            s2 = _s2(src, video)
            report.update({"source_wav_sha256": hashlib.sha256(src.read_bytes()).hexdigest(), "expected_pcm_sha256": hashlib.sha256(raw).hexdigest(), "placeholder_sha256": hashlib.sha256(video.read_bytes()).hexdigest()})
            for cycle, (kind, project, placeholder) in enumerate((("s1_audio_only", s1, None), ("s2_video_placeholder", s2, video))):
                row = _run_epoch(kind, cycle, project, raw, placeholder); report["results"].append(row)
                print("G2.2", kind, "ok", row.get("ok"), "bytes", row.get("data_bytes"), "reads", row.get("reads_executed"), "waits", row.get("real_consumer_wait_calls"),
                      "bufminmax", row.get("buffer_before_min"), row.get("buffer_before_max"), "refill", row.get("buffer_refill_steps_positive"), "supply", row.get("supply_classification_counts"), "err", row.get("error"), flush=True)
                gc.collect()
        report["all_ok"] = len(report["results"]) == 2 and all(r.get("ok") for r in report["results"]); report["status"] = "complete" if report["all_ok"] else "checks_failed"
    except BaseException as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-4000:]; report["status"] = "failed"
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    out = Path(args.out); out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("status") == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
