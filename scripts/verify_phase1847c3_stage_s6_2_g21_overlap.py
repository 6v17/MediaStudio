"""Stage S.6.2/G2.1 short real producer/consumer overlap verification.

Two verification-only demand modes on fresh real MLT S1/S2 handles with a
6-second fixture and normal actual 96,000-byte prebuffer:
  realtime_overlap: fixed 100ms plan, nominal 19200B/tick (normal media rate).
  drain_wait_stress: deliberately over-demand fixed 5ms plan, 32768B/tick,
    to drain the real buffer and exercise actual consumer Condition.wait.
The stress mode is NOT normal playback/acceptance demand; partial/wait hard
events under it are expected observations, not MLT supply insufficiency for the
normal realtime plan. Recovery tail only completes remaining expected bytes
after the fixed plan; it never mutates allocations/C/deadlines. No production
source/config/buffer/chunk/prebuffer/priority changes; no300s/StageC.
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
from s6_2_g1_timing import PlannedAllocation, WaitRoleRegistry, attribute_wait, build_fixed_plan, overdue_allocations, partition_timeline, plan_identity, summarize_waits, validate_transaction
from verify_phase1847c3_stage_s6_2_g2 import ProductionConsumerWaitObserver, _entry_cause, _wait_dict, _classify_attempt

OUT = ROOT / "docs/evidence/phase1847c3_s6_2_g21_overlap.json"
FRAMES = 180
EXPECTED = FRAMES * 1600 * 4
BPS = 192_000; TICK_NS = 100_000_000; STRESS_TICK_NS = 5_000_000; NORMAL_NOMINAL = 19_200; STRESS_NOMINAL = 32_768
PREBUFFER = 96_000; PREBUFFER_TIMEOUT_NS = 30_000_000_000; READ_TIMEOUT_S = 2.0
CONFIG = PCMStreamConfig(max_buffer_bytes=384_000, read_chunk_bytes=32_768)
CLOCK = time.perf_counter_ns
MODES = ("realtime_overlap", "drain_wait_stress")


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
    asset = MediaAsset(id="a", name="G2.1 overlap tone", path=str(src), duration_frames=FRAMES, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="c", timeline_start=0, source_in=0, source_out=FRAMES)])
    seq = Sequence(id="seq_s6g21_s1", name="S6.2 G2.1 S1", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
    p = Project(id="project_s6g21_s1", name="S6.2 G2.1 S1", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)
    p.validate(check_files=True); return p


def _s2(src: Path, placeholder: Path) -> Project:
    fps = FrameRate(30, 1)
    va = MediaAsset(id="v", name="G2.1 black placeholder", path=str(placeholder), duration_frames=FRAMES, frame_rate=fps, width=32, height=32, has_audio=False, kind="video")
    aa = MediaAsset(id="a", name="G2.1 overlap tone", path=str(src), duration_frames=FRAMES, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    tracks = [Track(id="video", name="video", kind=TrackKind.VIDEO, clips=[Clip(asset_id="v", id="vc", timeline_start=0, source_in=0, source_out=FRAMES)]),
              Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="ac", timeline_start=0, source_in=0, source_out=FRAMES)])]
    seq = Sequence(id="seq_s6g21_s2", name="S6.2 G2.1 S2", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=tracks)
    p = Project(id="project_s6g21_s2", name="S6.2 G2.1 S2", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[va, aa], sequences=[seq], active_sequence_id=seq.id)
    p.validate(check_files=True); return p


def _stress_plan(t_play: int, expected: int) -> tuple[PlannedAllocation, ...]:
    out = []; target = 0; k = 1
    while target < expected:
        nominal = min(STRESS_NOMINAL, expected - target); target += nominal
        out.append(PlannedAllocation(k, nominal, target, t_play + k * STRESS_TICK_NS, t_play + (target * 1_000_000_000 + BPS - 1) // BPS)); k += 1
    return tuple(out)


def _run_one(mode: str, kind: str, cycle: int, project, raw: bytes, placeholder: Path | None) -> dict:
    expected = len(raw); clock = CLOCK
    if clock is not time.perf_counter_ns: raise ValueError("G2.1 requires perf_counter_ns")
    export = plan_audio_export(project, check_files=True)
    grant = AudioDecodeAuthorization(export.plan_id, ("s6_2_g21_overlap_fixture",), "S.6.2/G2.1 verification-only overlap fixture; not production authorization")
    mode_tick_ns = TICK_NS if mode == "realtime_overlap" else STRESS_TICK_NS
    row = {"mode": mode, "kind": kind, "cycle": cycle, "expected_pcm_bytes": expected, "expected_sha256": hashlib.sha256(raw).hexdigest(), "clock": "perf_counter_ns",
           "config": CONFIG.__dict__, "frames": FRAMES, "normal_prebuffer_target_bytes": PREBUFFER, "tick_ns": mode_tick_ns, "stress_tick_not_normal_playback": mode == "drain_wait_stress", "media_bps": BPS,
           "mode_nominal_bytes_per_tick": NORMAL_NOMINAL if mode == "realtime_overlap" else STRESS_NOMINAL, "stress_not_normal_playback_demand": mode == "drain_wait_stress",
           "status": "running", "ok": False, "error": None, "traceback_tail": None}
    h = None; observer = None
    try:
        t_call = clock(); kwargs = {} if placeholder is None else {"placeholder_path": placeholder}
        h = AudioExportSession.start_pcm_stream(project, decode_authorization=grant, config=CONFIG, **kwargs); t_return = clock()
        if type(h) is not pcm_stream.PCMStreamHandle: raise AssertionError("G2.1 requires real production PCMStreamHandle")
        cv = h._cv; cv_id = id(cv); main_tid = threading.get_ident(); registry = WaitRoleRegistry(main_tid); adapter = BlockingProductionReaderAdapter(h, clock)
        row.update({"handle_type": type(h).__name__, "reader_type": type(h.reader).__name__, "worker_pid": h.worker_pid, "condition_lock_type": type(cv._lock).__name__,
                    "condition_id": cv_id, "consumer_thread_id": main_tid, "t_call_ns": t_call, "t_handle_return_ns": t_return})
        observer = ProductionConsumerWaitObserver(handle=h, clock=clock, registry=registry); observer.install()
        deadline = t_return + PREBUFFER_TIMEOUT_NS
        while True:
            buffered = h.reader.buffered_bytes; now = clock()
            if buffered >= PREBUFFER: break
            if now >= deadline: raise TimeoutError(f"G2.1 normal prebuffer timeout actual={buffered}/{PREBUFFER}")
            time.sleep(0.002)
        t_play = clock(); buffered_at_target = h.reader.buffered_bytes
        if buffered_at_target < PREBUFFER: raise AssertionError("G2.1 prebuffer regressed")
        with cv:
            delivered_at_play = int(h._delivered); buffer_at_play = len(h._buffer); state_at_play = h._state.value
        worker_alive_at_play = h._proc.poll() is None
        plan = build_fixed_plan(t_play, expected, tick_ns=TICK_NS, bps=BPS) if mode == "realtime_overlap" else _stress_plan(t_play, expected)
        ident = plan_identity(plan)
        row.update({"t_play_ns": t_play, "buffered_at_target": buffered_at_target, "prebuffer_wait_from_return_ms": (t_play - t_return) / 1e6,
                    "prebuffer_wait_from_call_ms": (t_play - t_call) / 1e6, "delivered_at_play": delivered_at_play, "buffer_at_play": buffer_at_play,
                    "state_at_play": state_at_play, "worker_alive_at_play": worker_alive_at_play, "producer_active_at_play": bool(delivered_at_play < expected and worker_alive_at_play),
                    "plan_identity_before": ident, "allocations": [{"tick_index": a.tick_index, "nominal_bytes": a.nominal_bytes, "cumulative_target": a.cumulative_target,
                                                                    "tick_due_ns": a.tick_due_ns, "last_sample_due_ns": a.last_sample_due_ns} for a in plan]})
        consumed = 0; sha = hashlib.sha256(); reads = []; recovery_reads = []; wait_probes = []; max_overdue_observed = 0; wait_events = []
        plan_ticks = 0; read_index = 0

        def do_read(phase: str, alloc_or_due, nominal: int, logical_tick_index: int, recovery_index: int | None = None):
            nonlocal consumed, read_index
            if isinstance(alloc_or_due, PlannedAllocation):
                due = alloc_or_due.tick_due_ns; cumulative = alloc_or_due.cumulative_target; sample_due = alloc_or_due.last_sample_due_ns; tick_no = alloc_or_due.tick_index
            else:
                due = alloc_or_due; cumulative = None; sample_due = None; tick_no = logical_tick_index
            now = clock()
            if now < due: time.sleep((due - now) / 1_000_000_000)
            before_records = len(observer.records); observer.current_request = nominal
            call_start = clock(); res = adapter.read_chunk(tick_no, scheduled_due_ns=due, requested_bytes=nominal, timeout=READ_TIMEOUT_S); call_return = clock(); observer.current_request = None
            p = res.probe; data = res.data; R = None if data is None else len(data)
            if p.scheduled_due_ns != due: raise AssertionError("G2.1 deadline rewritten")
            if not (p.attested and p.atomic_same_lock and p.consumer_owner_ok and p.lock_identity == cv_id and p.lock_owned_before and p.lock_owned_after): raise AssertionError("G2.1 Probe identity/lock invalid")
            if cv._is_owned(): raise AssertionError("G2.1 adapter returned holding Condition")
            new_obs = observer.records[before_records:]; exp = dict(expected_consumer_thread_id=main_tid, expected_reader_id=cv_id, expected_condition_id=cv_id,
                                                                    expected_requested_bytes=nominal, role_registry=registry)
            attrs = [attribute_wait(o, **exp) for o in new_obs]; summary = summarize_waits(new_obs, **exp); causes = [_entry_cause(o, a) for o, a in zip(new_obs, attrs)]
            supply = _classify_attempt(R, nominal, p, causes)
            special = [("condition_wait_wall", o.entered_ns, o.returned_ns) for o in new_obs]; segs = partition_timeline(call_start, call_return, special); audit = validate_transaction(segs, call_start, call_return)
            wait_rows = [_wait_dict(o, a, c) for o, a, c in zip(new_obs, attrs, causes)]
            record = {"phase": phase, "read_index": read_index, "tick_index": tick_no, "recovery_index": recovery_index, "scheduled_due_ns": due, "nominal_bytes": nominal, "requested_bytes": nominal,
                      "returned_bytes": R, "cumulative_target": cumulative, "last_sample_due_ns": sample_due, "call_start_ns": call_start, "call_return_ns": call_return,
                      "dispatch_late_ns": max(0, call_start - due), "read_wall_ns": call_return - call_start, "try_kind": p.try_kind, "block_kind": p.block_kind,
                      "blocking_start_ns": p.blocking_start_ns, "blocking_end_ns": p.blocking_end_ns, "actual_X_before": p.before.X, "actual_X_after": p.after.X,
                      "actual_Y_before": p.before.Y, "actual_Y_after": p.after.Y, "buffer_before": p.before.B, "buffer_after": p.after.B,
                      "buffer_net_change": p.after.B - p.before.B, "supply_classification": supply, "consumer_wait_calls": len(new_obs), "wait_events": wait_rows,
                      "wait_summary": {"status": summary.status, "upstream_wait_ns": summary.upstream_wait_ns, "condition_wait_wall_ns": summary.condition_wait_wall_ns, "categories": list(summary.categories), "reason": summary.reason},
                      "timing_transaction": {"ok": audit.ok, "reasons": list(audit.reasons), "sum_ns": audit.sum_ns, "wait_overlaps_service": audit.wait_overlaps_service}}
            if not audit.ok: raise AssertionError(f"G2.1 timing partition invalid {audit.reasons}")
            if R is not None and R > nominal: raise AssertionError("returned exceeds nominal request")
            if R is not None and R > 0:
                if consumed + R > expected: raise AssertionError("consumed beyond expected")
                sha.update(data); consumed += R
            wait_events.extend(wait_rows); read_index += 1
            return record

        probe_triggered = False
        for alloc in plan:
            now = clock()
            if now < alloc.tick_due_ns: time.sleep((alloc.tick_due_ns - now) / 1_000_000_000)
            overdue = overdue_allocations(plan, plan_ticks, clock()); max_overdue_observed = max(max_overdue_observed, len(overdue))
            rec = do_read("fixed_plan", alloc, alloc.nominal_bytes, alloc.tick_index); reads.append(rec); plan_ticks += 1
            if plan_identity(plan) != ident: raise AssertionError("G2.1 plan mutated")
            if consumed >= expected: break
            # Verification-only drain stress trigger: after a real read leaves
            # the real buffer exactly empty, immediately issue a blocking adapter
            # attempt. This is an explicit wait-attribution probe, not normal
            # playback; returned bytes are still actual consumed PCM.
            if mode == "drain_wait_stress" and rec["buffer_after"] == 0 and not probe_triggered:
                for attempt in range(1, 4):
                    if consumed >= expected: break
                    due = clock(); nominal = min(STRESS_NOMINAL, expected - consumed)
                    probe = do_read("post_drain_wait_probe", due, nominal, logical_tick_index=0, recovery_index=attempt); wait_probes.append(probe)
                    if probe["consumer_wait_calls"] > 0: probe_triggered = True; break
                    if probe["returned_bytes"] is None or probe["buffer_after"] != 0: break
                if probe_triggered: break
        # Recovery tail for remaining expected bytes after the fixed plan was exhausted.
        if consumed < expected:
            last_due = reads[-1]["scheduled_due_ns"]
            ridx = 0
            while consumed < expected:
                ridx += 1; due = last_due + ridx * mode_tick_ns; nominal = min(STRESS_NOMINAL, expected - consumed)
                rec = do_read("recovery_tail", due, nominal, logical_tick_index=len(plan) + ridx, recovery_index=ridx); recovery_reads.append(rec)
                if rec["returned_bytes"] is None: break
        t_data = clock(); observer.restore()
        all_reads = reads + wait_probes + recovery_reads
        row.update({"t_data_ns": t_data, "data_bytes": consumed, "data_sha256": sha.hexdigest(), "data_sha_matches": sha.hexdigest() == hashlib.sha256(raw).hexdigest(),
                    "play_to_data_ms": (t_data - t_play) / 1e6, "handle_return_to_data_ms": (t_data - t_return) / 1e6, "read_allocations": reads, "wait_probes": wait_probes, "recovery_reads": recovery_reads,
                    "all_reads": all_reads, "plan_identity_after": plan_identity(plan), "plan_unchanged": plan_identity(plan) == ident, "max_overdue_allocations_seen": max_overdue_observed,
                    "real_consumer_wait_calls": len(observer.records), "nonconsumer_wait_calls_not_recorded": observer.nonconsumer_wait_calls})
        if consumed == expected:
            end_deadline = clock() + 20_000_000_000
            while h.state not in (PCMStreamState.SOURCE_EOF, PCMStreamState.COMPLETED):
                if clock() > end_deadline: raise TimeoutError("G2.1 handle did not reach EOF")
                time.sleep(0.0005)
            core = h.finish(timeout=30)
        else:
            core = h.stop(timeout=15) if h.result is None else h.result
        t_core = clock(); h.close(timeout=10); t_closed = clock()
        cleanup = {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "worker_returncode": h._proc.poll(), "lease_exists": h._lease.exists(),
                   "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))], "observer_restored": not observer._installed}
        cleanup_ok = bool(cleanup["closed"] and not cleanup["reader_alive"] and not cleanup["coord_alive"] and cleanup["worker_returncode"] == 0 and not cleanup["lease_exists"]
                          and not cleanup["pcm_threads_remaining"] and cleanup["observer_restored"] and core.worker_exited and core.reader_exited and core.pipe_closed
                          and core.lease_cleanup_ok and core.worker_cleanup_verified and core.cleanup_error is None)
        core_ok = bool(core.state is PCMStreamState.COMPLETED and core.outcome is PCMStreamOutcome.COMPLETED and core.worker_returncode == 0 and core.consumer_run_rc == 0
                       and core.consumer_stop_called and core.delivered_pcm_bytes == expected and core.consumed_pcm_bytes == expected and core.discarded_buffer_bytes == 0)
        supply_counts = {}
        for r in all_reads: supply_counts[r["supply_classification"]] = supply_counts.get(r["supply_classification"], 0) + 1
        wait_rows_all = [w for r in all_reads for w in r["wait_events"]]
        ys = [delivered_at_play] + [r["actual_Y_after"] for r in all_reads]
        buffer_increments = [r["buffer_before"] - previous for r, previous in zip(all_reads, [buffer_at_play] + [x["buffer_after"] for x in all_reads[:-1]])]
        row.update({"t_core_ns": t_core, "t_closed_ns": t_closed, "total_call_to_closed_ms": (t_closed - t_call) / 1e6,
                    "core": {"state": core.state.value, "outcome": core.outcome.value, "expected": core.expected_pcm_bytes, "delivered": core.delivered_pcm_bytes, "consumed": core.consumed_pcm_bytes,
                             "discarded": core.discarded_buffer_bytes, "peak_buffer": core.peak_buffer_bytes, "worker_returncode": core.worker_returncode, "consumer_run_rc": core.consumer_run_rc,
                             "consumer_stop_called": core.consumer_stop_called, "worker_cleanup_verified": core.worker_cleanup_verified, "lease_cleanup_ok": core.lease_cleanup_ok},
                    "cleanup": cleanup, "cleanup_ok": cleanup_ok, "core_ok": core_ok, "supply_classification_counts": supply_counts, "real_consumer_wait_wall_ns": sum(w["condition_wait_wall_ns"] or 0 for w in wait_rows_all),
                    "real_consumer_wait_rows": wait_rows_all, "producer_delivery_progressed_after_play": max(ys) > delivered_at_play, "max_delivered_observed": max(ys),
                    "buffer_before_values": [buffer_at_play] + [r["buffer_before"] for r in all_reads], "buffer_after_values": [r["buffer_after"] for r in all_reads],
                    "buffer_refill_steps_positive": sum(v > 0 for v in buffer_increments), "buffer_net_drain_positions": sum(v < 0 for v in buffer_increments),
                    "buffer_before_min": min(r["buffer_before"] for r in all_reads), "buffer_before_max": max(r["buffer_before"] for r in all_reads),
                    "all_timing_partitions_ok": all(r["timing_transaction"]["ok"] for r in all_reads), "all_plan_requests_nominal": all(r["requested_bytes"] == r["nominal_bytes"] for r in reads),
                    "all_plan_returns_nominal": all(r["returned_bytes"] == r["nominal_bytes"] for r in reads),
                    "upstream_wait_rows": [w for w in wait_rows_all if w["entry_cause"].startswith("UPSTREAM_WAIT_CAUSE")],
                    "indeterminate_upstream_wait_rows": [w for w in wait_rows_all if w["category"] == "WAIT_ATTRIBUTION_INDETERMINATE" and w["reason"] == "WAIT_WALL_NOT_SEPARABLE" and w["upstream_wait_ns"] is None]})
        base_ok = bool(row["data_sha_matches"] and consumed == expected and core_ok and cleanup_ok and row["plan_unchanged"] and row["all_timing_partitions_ok"] and row["producer_active_at_play"] and row["producer_delivery_progressed_after_play"])
        if mode == "realtime_overlap":
            mode_ok = bool(row["all_plan_returns_nominal"] and all(r["returned_bytes"] == NORMAL_NOMINAL for r in reads))
        else:
            uw = row["upstream_wait_rows"]; iw = row["indeterminate_upstream_wait_rows"]
            mode_ok = bool(row["real_consumer_wait_calls"] > 0 and len(uw) > 0 and len(uw) == len(iw) and all(w["upstream_wait_ns"] is None and w["condition_wait_wall_ns"] is not None and w["condition_wait_wall_ns"] > 0 for w in uw)
                           and row["real_consumer_wait_wall_ns"] > 0 and any(p["consumer_wait_calls"] > 0 for p in wait_probes) and ("SUPPLY_PARTIAL" in supply_counts or "SUPPLY_BLOCKING_WAIT_FULL" in supply_counts))
        row["acceptance_gates"] = {"base_integrity_cleanup_overlap": base_ok, "mode_specific": mode_ok}; row["ok"] = base_ok and mode_ok
        row["status"] = "complete" if row["ok"] else "checks_failed"
        return row
    except BaseException as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"; row["traceback_tail"] = traceback.format_exc()[-4000:]; row["ok"] = False; row["status"] = "failed"
        return row
    finally:
        if observer is not None and observer._installed:
            try: observer.restore()
            except BaseException: pass
        if h is not None and not h.closed:
            try: h.close(timeout=10)
            except BaseException: pass
        if h is not None:
            row.setdefault("cleanup_finally", {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "lease_exists": h._lease.exists(),
                                                "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]})


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--out", default=str(OUT)); parser.add_argument("--only-mode", default=None)
    args = parser.parse_args()
    report = {"schema": "mediastudio.phase1847c3.stage_s6_2.g21.overlap.v1", "stage": "S.6.2/G2.1", "started_utc": datetime.now(timezone.utc).isoformat(),
              "head_before_commit": "247fc7c885c2c7cd3340a4314c1480617a8feba0", "scope": "Short real MLT S1/S2 producer-consumer overlap only; normal prebuffer/config; verification-only; no300s/StageC/production changes.",
              "status": "running", "frames": FRAMES, "expected_pcm_bytes": EXPECTED, "config": CONFIG.__dict__, "normal_prebuffer_target_bytes": PREBUFFER, "normal_realtime_tick_ns": TICK_NS, "stress_tick_ns": STRESS_TICK_NS,
              "modes": [{"id": "realtime_overlap", "tick_ns": TICK_NS, "nominal_bytes_per_tick": NORMAL_NOMINAL, "purpose": "Normal media-rate fixed100ms plan overlap; full nominal/integrity/cleanup expected."},
                        {"id": "drain_wait_stress", "tick_ns": STRESS_TICK_NS, "nominal_bytes_per_tick": STRESS_NOMINAL, "purpose": "Deliberately over-demand verification-only drain stress with fixed5ms ticks/32768B to exercise real buffer depletion and actual Condition.wait; partial/wait hard events expected, NOT normal playback/MLT supply insufficiency."}],
              "plan_semantics": "Normal mode uses G1 build_fixed_plan normal nominal19200/100ms. Stress mode fixed nominal32768/5ms; every allocation/deadline immutable; no wake-based enlargement. Recovery tail only after plan exhaustion consumes remaining expected bytes and is recorded separately, never edits planned C/deadlines. Stress5ms tick/over-demand is not normal playback plan and is only a short verification wait-attribution stress.",
              "wait_semantics": "Same G2 real Condition.wait instance observer, consumer-only, role consumer, no inner core/reacquire hook. Every real shortage wait wall retained; pure upstream_wait_ns must be null and attribution INDETERMINATE WAIT_WALL_NOT_SEPARABLE. No residual guesses.",
              "python": platform.python_version(), "platform": platform.platform(), "results": []}
    try:
        with tempfile.TemporaryDirectory(prefix="s6-g21-", dir=str(ROOT / ".cache")) as td:
            base = Path(td); src = base / "g21_tone_6s.wav"; raw = _tone(src, FRAMES); s1 = _s1(src)
            video = base / "g21_black_180.mp4"; ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
            subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", str(FRAMES), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)], check=True, timeout=60)
            s2 = _s2(src, video)
            report.update({"source_wav_sha256": hashlib.sha256(src.read_bytes()).hexdigest(), "expected_pcm_sha256": hashlib.sha256(raw).hexdigest(), "placeholder_sha256": hashlib.sha256(video.read_bytes()).hexdigest()})
            modes = MODES if args.only_mode is None else (args.only_mode,)
            for cycle in range(2):
                kinds = (("s1_audio_only", s1, None), ("s2_video_placeholder", s2, video))
                if cycle % 2: kinds = tuple(reversed(kinds))
                for kind, project, placeholder in kinds:
                    for mode in modes:
                        row = _run_one(mode, kind, cycle, project, raw, placeholder); report["results"].append(row)
                        print("G2.1", mode, kind, "cycle", cycle, "ok", row.get("ok"), "bytes", row.get("data_bytes"), "waits", row.get("real_consumer_wait_calls"),
                              "wallns", row.get("real_consumer_wait_wall_ns"), "supply", row.get("supply_classification_counts"), "err", row.get("error"), flush=True)
                        gc.collect()
        grouped = {}
        for mode in modes:
            for kind in ("s1_audio_only", "s2_video_placeholder"):
                rows = [r for r in report["results"] if r["mode"] == mode and r["kind"] == kind]
                grouped[f"{mode}:{kind}"] = {"count": len(rows), "ok": sum(bool(r.get("ok")) for r in rows), "errors": [r.get("error") for r in rows if not r.get("ok")],
                                               "worker_pids": [r.get("worker_pid") for r in rows], "real_consumer_wait_calls": [r.get("real_consumer_wait_calls") for r in rows],
                                               "supply_counts": [r.get("supply_classification_counts") for r in rows]}
        report["summary"] = grouped; report["all_ok"] = bool(report["results"]) and all(r.get("ok") for r in report["results"]); report["status"] = "complete" if report["all_ok"] else "checks_failed"
    except BaseException as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-4000:]; report["status"] = "failed"
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    out = Path(args.out); out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("status") == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
