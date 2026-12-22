"""Stage S.6: one short-clock real 300-second S2 supply acceptance run.

Verification-only. Uses the existing real bench300 project, production MLT S2
worker/handle/reader, the G2 BlockingProductionReaderAdapter returning actual
PCM bytes, and RT-UNDERRUN-v2 telemetry enabled with the high-resolution
perf_counter_ns candidate. Normal real prebuffer=96,000 bytes is measured from
the actual handle buffer. During normal playback a fixed 100ms scheduled tick
(no 1/2/5ms polling) requests the planned bytes; 3000 ticks cover exactly
57,600,000 bytes/300s. Event evidence lives in the fixed-capacity 16,384 ring;
only a bounded per-read timing summary is retained outside it.
No production/threshold/prebuffer/buffer/priority/scheduler changes.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gc
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
from mediastudio.engines.mlt import AudioExportSession
import mediastudio.engines.mlt.pcm_stream as pcm_stream
from mediastudio.engines.mlt.pcm_stream import PCMStreamConfig, PCMStreamState, PCMStreamOutcome
from underrun_v2 import BlockingProductionReaderAdapter, ClockAuthorization, ClockUse, RTUnderrunV2Verifier
from stage_s_resource_sampler import ProcessResourceSampler
from verify_1847c3_stage_s import _load_bench300, _ensure_placeholder, _grant, _sha, BENCH300_BYTES, BENCH300_SHA, BENCH300_PROJECT
from verify_phase1847c3_stage_s5_g1 import _scheduled_due_ns, CLOCK, CLOCK_NAME

OUT = ROOT / "docs/evidence/phase1847c3_s6_300s.json"
EXPECTED = BENCH300_BYTES
EXPECTED_SHA = BENCH300_SHA
BPS = 192_000
PREBUFFER = 96_000
BUFFER_CAP = 384_000
REQUEST_CHUNK = 32_768
TICK_MS = 100
TICK_NS = TICK_MS * 1_000_000
DEFAULT_TICKS = 3000
RING_CAPACITY = 16_384
PREBUFFER_TIMEOUT_NS = 30_000_000_000
CONFIG = PCMStreamConfig(max_buffer_bytes=BUFFER_CAP, read_chunk_bytes=REQUEST_CHUNK)


def _summary(values):
    vals = [x for x in values if x is not None]
    if not vals: return {"n": 0, "min": None, "median": None, "max": None, "mean": None}
    return {"n": len(vals), "min": min(vals), "median": statistics.median(vals), "max": max(vals), "mean": sum(vals) / len(vals)}


def _class_summary(findings):
    out = {}
    for f in findings:
        key = f"{f['classification']}:{f['subtype']}"
        out[key] = out.get(key, 0) + 1
    return out


def _stop_for_incomplete(handle):
    if handle.result is not None: return handle.result
    try: return handle.stop(timeout=15)
    except BaseException: return None


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--out", default=str(OUT)); parser.add_argument("--ticks", type=int, default=DEFAULT_TICKS)
    args = parser.parse_args(); ticks = args.ticks
    if ticks <= 0: raise ValueError("ticks must be positive")
    report = {"schema": "mediastudio.phase1847c3.stage_s6.long_supply.v1", "stage": "S.6", "started_utc": datetime.now(timezone.utc).isoformat(), "head_before_commit": "99de44d",
              "production_version": __import__("mediastudio").__version__, "python": platform.python_version(), "platform": platform.platform(),
              "scope": "One real S2 bench300 duration supply run with verification-layer G2 adapter/high-resolution event clock/telemetry; no production integration, no Stage C, no automatic gate enable.",
              "project": str(BENCH300_PROJECT.relative_to(ROOT)), "expected_pcm_bytes": EXPECTED, "expected_pcm_sha256": EXPECTED_SHA,
              "config": {"PCMStreamConfig": CONFIG.__dict__, "prebuffer_target_bytes": PREBUFFER, "bytes_per_second": BPS, "request_chunk_bytes": REQUEST_CHUNK,
                         "normal_playback_tick_ms": TICK_MS, "planned_ticks": ticks, "normal_playback_ticks_official": DEFAULT_TICKS, "planned_play_duration_s": ticks * TICK_MS / 1000.0,
                         "prebuffer_timeout_ms": PREBUFFER_TIMEOUT_NS // 1_000_000, "ring_capacity": RING_CAPACITY},
              "clock": "S3-limited verification candidate time.perf_counter_ns only for all event/read/observe/verifier timestamps; production read_chunk internal timeout uses its own Python monotonic seconds and is never recorded as event time.",
              "event_evidence_scope": "Authoritative event timeline is VerificationResult ring_events in this JSON. Fixed ring capacity 16384, expected ~3 prebuffer events + one demand per tick. Per-read timing summary is bounded to ticks+256 rows; no unbounded normal-playback log. Resource sampler raw samples retained.",
              "pilot_not_acceptance": ticks != DEFAULT_TICKS, "pcm_actual_bytes_delivered_to_consumer_via_adapter": True, "status": "running", "error": None}
    h = None; sampler = None; adapter = None; v = None
    read_rows = []; max_read_rows = ticks + 256
    try:
        project = _load_bench300(); seq = project.active_sequence
        if seq.duration_frames != 9000 or int(seq.frame_rate.num) != 30: raise RuntimeError("bench300 project duration/frame-rate mismatch")
        placeholder = _ensure_placeholder(9000)
        report.update({"sequence_frames": seq.duration_frames, "fps": f"{seq.frame_rate.num}/{seq.frame_rate.den}", "placeholder": str(placeholder), "placeholder_sha256": _sha(placeholder)})
        clock = CLOCK
        if clock is not time.perf_counter_ns: raise ValueError("S6 event clock must be time.perf_counter_ns")
        grant = _grant(project)
        t_call = clock(); h = AudioExportSession.start_pcm_stream(project, decode_authorization=grant, config=CONFIG, placeholder_path=placeholder); t_return = clock()
        if type(h) is not pcm_stream.PCMStreamHandle: raise AssertionError("S6 requires real production PCMStreamHandle")
        cv = h._cv; pid = h.worker_pid; lock_id = id(cv)
        report.update({"worker_pid": pid, "handle_type": type(h).__name__, "reader_type": type(h.reader).__name__, "condition_lock_type": type(cv._lock).__name__, "condition_lock_identity": lock_id,
                       "consumer_thread_id": threading.get_ident(), "t_call_ns": t_call, "t_handle_return_ns": t_return, "call_to_handle_return_ms": (t_return - t_call) / 1e6})
        sampler = ProcessResourceSampler(pid, interval_s=0.5, lease_path=h._lease, t0_ns=t_call, label="S6-300s"); sampler.start()
        v = RTUnderrunV2Verifier(expected_bytes=EXPECTED, prebuffer_target_bytes=PREBUFFER, clock=clock, clock_name="perf_counter_ns", authorization=ClockAuthorization.s3_limited(),
                                 required_use=ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE, telemetry_enabled=True, ring_capacity=RING_CAPACITY, prebuffer_timeout_ns=PREBUFFER_TIMEOUT_NS,
                                 expected_lock_identity=lock_id)
        adapter = BlockingProductionReaderAdapter(h, clock)
        if v.begin_prebuffer(t_return) != t_return: raise AssertionError("S6 begin_prebuffer failed")
        # Normal actual 96,000-byte prebuffer. This pre-playback wait uses 2ms polling like the existing harness, not normal-playback polling.
        deadline = t_return + PREBUFFER_TIMEOUT_NS
        while True:
            buffered = h.reader.buffered_bytes; now = clock()
            if buffered >= PREBUFFER: break
            if now >= deadline: raise TimeoutError(f"S6 actual prebuffer timeout buffered={buffered}/{PREBUFFER}")
            time.sleep(0.002)
        t_play = clock(); buffered_at_target = h.reader.buffered_bytes
        if buffered_at_target < PREBUFFER: raise AssertionError("S6 prebuffer value regressed below target")
        if not v.prebuffer_sample(t_play, buffered_at_target): raise AssertionError("S6 real prebuffer_sample did not enter playing")
        report.update({"t_play_ns": t_play, "buffered_at_prebuffer_target": buffered_at_target, "prebuffer_target_actual_ge_target": buffered_at_target >= PREBUFFER,
                       "prebuffer_wait_from_return_ms": (t_play - t_return) / 1e6, "prebuffer_wait_from_call_ms": (t_play - t_call) / 1e6})
        # -------- normal playback: one event-driven planned read per 100ms tick --------
        sha = hashlib.sha256(); consumed = 0; seq_no = 0; ticks_executed = 0; next_tick = t_play + TICK_NS
        total_observe_ns = 0; timeouts = 0; blocking_continuations = 0; terminal_core_kind = None
        official_end = t_play + ticks * TICK_NS
        while consumed < EXPECTED and next_tick <= official_end:
            now = clock()
            if now < next_tick:
                time.sleep((next_tick - now) / 1_000_000_000); continue
            elapsed = max(0, now - t_play); planned = min(EXPECTED, elapsed * BPS // 1_000_000_000); due = min(REQUEST_CHUNK, planned - consumed)
            if due >= 4:
                request = (due // 4) * 4; scheduled_due_ns = _scheduled_due_ns(t_play, consumed, request)
                seq_no += 1; ticks_executed += 1; call_start_ns = clock()
                res = adapter.read_chunk(seq_no, scheduled_due_ns=scheduled_due_ns, requested_bytes=request, timeout=TICK_MS / 1000.0)
                call_return_ns = clock(); p = res.probe; data = res.data
                if p.scheduled_due_ns != scheduled_due_ns: raise AssertionError("S6 scheduled due overwritten")
                if not (p.attested and p.atomic_same_lock and p.consumer_owner_ok and p.lock_identity == lock_id and p.lock_owned_before and p.lock_owned_after): raise AssertionError("S6 Probe lock/attestation violation")
                if cv._is_owned(): raise AssertionError("S6 adapter returned while holding real Condition")
                observe_start = clock(); v.observe(p); observe_end = clock(); observe_ns = observe_end - observe_start
                total_observe_ns += observe_ns
                if cv._is_owned(): raise AssertionError("S6 observe returned while holding real Condition")
                kind = p.block_kind or p.try_kind
                if p.blocking_start_ns is not None: blocking_continuations += 1
                if kind == "timeout": timeouts += 1
                if len(read_rows) >= max_read_rows: raise BufferError("S6 bounded per-read summary cap exceeded; refusing unbounded evidence growth")
                read_rows.append({"seq": seq_no, "scheduled_due_ns": scheduled_due_ns, "call_start_ns": call_start_ns, "call_return_ns": call_return_ns,
                                  "call_late_ns": max(0, call_start_ns - scheduled_due_ns), "read_duration_ns": call_return_ns - call_start_ns, "observe_ns": observe_ns,
                                  "requested_bytes": request, "returned_bytes": None if data is None else len(data), "read_kind": kind, "try_kind": p.try_kind, "block_kind": p.block_kind,
                                  "blocking_start_ns": p.blocking_start_ns, "blocking_end_ns": p.blocking_end_ns, "block_returned_bytes": p.block_returned_bytes,
                                  "x_before": p.before.X, "y_before": p.before.Y, "buffer_before": p.before.B, "state_before": p.before.state,
                                  "x_after": p.after.X, "y_after": p.after.Y, "buffer_after": p.after.B, "state_after": p.after.state,
                                  "observations_valid": not v._instrumentation_errors and not v._ring.overflowed})
                if data is None:
                    if kind in ("failure", "cancelled"): terminal_core_kind = kind; break
                    next_tick += TICK_NS; continue
                if data == b"": terminal_core_kind = "eof_before_expected"; break
                if type(data) is not bytes or len(data) % 4 or len(data) > request or consumed + len(data) > EXPECTED: raise AssertionError("S6 invalid actual PCM chunk")
                sha.update(data); consumed += len(data)
                if seq_no % 300 == 0: print("S6 progress", seq_no, consumed, "/", EXPECTED, "buffer", p.after.B, "observe_ms_sum", round(total_observe_ns / 1e6, 3), flush=True)
            next_tick += TICK_NS
        t_data = clock(); report.update({"t_data_ns": t_data, "ticks_executed": ticks_executed, "read_requests": seq_no, "timeouts": timeouts, "blocking_continuations": blocking_continuations,
                                         "data_bytes": consumed, "data_sha256": sha.hexdigest(), "data_sha_matches_expected": sha.hexdigest() == EXPECTED_SHA,
                                         "handle_return_to_data_ms": (t_data - t_return) / 1e6, "play_to_data_ms": (t_data - t_play) / 1e6,
                                         "observe_total_ns": total_observe_ns, "observe_ns": _summary([x["observe_ns"] for x in read_rows]),
                                         "read_duration_ns": _summary([x["read_duration_ns"] for x in read_rows]), "call_late_ns": _summary([x["call_late_ns"] for x in read_rows]),
                                         "buffer_before_bytes": _summary([x["buffer_before"] for x in read_rows]), "buffer_after_bytes": _summary([x["buffer_after"] for x in read_rows]),
                                         "terminal_core_kind": terminal_core_kind, "read_timing_rows": read_rows})
        if consumed == EXPECTED:
            end_wait = clock() + 20_000_000_000
            while h.state not in (PCMStreamState.SOURCE_EOF, PCMStreamState.COMPLETED):
                if clock() > end_wait: raise TimeoutError("S6 real handle did not reach EOF after full consumption")
                time.sleep(0.0005)
            core = h.finish(timeout=30)
        else:
            core = _stop_for_incomplete(h)
            if core is None: core = h.result
            if core is None: raise TimeoutError("S6 incomplete consumption and no core result")
        t_core = clock(); resources = sampler.finish(); sampler = None
        verifier_result = v.finish(core_outcome=core.outcome.value if core.outcome is not None else None, consumed_bytes=core.consumed_pcm_bytes)
        h.close(timeout=10); t_closed = clock()
        cleanup = {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "worker_returncode": h._proc.poll(), "lease_exists": h._lease.exists(),
                   "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]}
        cleanup_ok = bool(cleanup["closed"] and not cleanup["reader_alive"] and not cleanup["coord_alive"] and cleanup["worker_returncode"] == 0 and not cleanup["lease_exists"] and not cleanup["pcm_threads_remaining"]
                          and core.worker_exited and core.reader_exited and core.pipe_closed and core.lease_cleanup_ok and core.worker_cleanup_verified and core.cleanup_error is None)
        vr = verifier_result.to_dict()
        findings = vr["findings"]; counts = _class_summary(findings); supply_count = sum(1 for f in findings if f["classification"] == "SUPPLY_SHORTFALL")
        errors = list(verifier_result.instrumentation_errors); ring_len = len(verifier_result.ring_events); expected_ring_len = 3 + seq_no if consumed == EXPECTED else None
        evidence_complete = bool(not errors and verifier_result.ring_dropped == 0 and ring_len <= RING_CAPACITY and (expected_ring_len is None or ring_len == expected_ring_len))
        core_dict = core.to_dict()
        report.update({"t_core_ns": t_core, "t_closed_ns": t_closed, "total_run_ms": (t_closed - t_call) / 1e6, "play_to_core_ms": (t_core - t_play) / 1e6,
                       "core_result": core_dict, "cleanup": cleanup, "cleanup_ok": cleanup_ok, "resources": resources,
                       "verifier": {"final_status": verifier_result.final_status.value, "passed": verifier_result.passed, "instrumentation_errors": errors, "finding_count": len(findings),
                                    "finding_classification_counts": counts, "supply_shortfall_count": supply_count, "ring_capacity": verifier_result.ring_capacity, "ring_dropped": verifier_result.ring_dropped,
                                    "ring_events_len": ring_len, "expected_ring_events_len_for_full_run": 3 + seq_no, "evidence_complete": evidence_complete},
                       "verification_result_raw": vr})
        # Six requested success conditions; WAKE/CONSUMER_LAG findings remain visible and are not relabeled as MLT supply shortage.
        conditions = {"1_pcm_consumed_equals_expected": consumed == EXPECTED and core.consumed_pcm_bytes == EXPECTED,
                      "2_final_sha256_matches_independent_oracle": sha.hexdigest() == EXPECTED_SHA,
                      "3_worker_normal_exit_and_consumer_stop": core.worker_returncode == 0 and core.consumer_run_rc == 0 and core.consumer_stop_called and core.state.value == "completed" and core.outcome.value == "completed",
                      "4_reader_coordinator_pipe_lease_cleaned": cleanup_ok,
                      "5_no_instrumentation_error_ring_drop_or_incomplete_evidence": evidence_complete,
                      "6_no_verified_supply_shortfall": supply_count == 0}
        report["six_success_conditions"] = conditions; report["six_success_conditions_met"] = all(conditions.values())
        report["status"] = "complete" if consumed == EXPECTED and core.state.value == "completed" else ("incomplete_pilot" if ticks != DEFAULT_TICKS else "incomplete_or_failed")
        report["no_supply_shortfall_claim_scope"] = "SUPPLY_SHORTFALL count from RT-UNDERRUN-v2 findings on this run under the reported plan/clock; WAKE_OR_SERVICE_LATE and CONSUMER_LAG kept separately, not called MLT supply insufficiency."
        gc.collect()
    except BaseException as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-4000:]; report["status"] = "failed"
    finally:
        if sampler is not None:
            try: report.setdefault("resources_after_failure", sampler.finish())
            except BaseException: pass
        if h is not None and not h.closed:
            try: h.close(timeout=10)
            except BaseException: pass
        if h is not None:
            try:
                report.setdefault("cleanup_finally", {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "lease_exists": h._lease.exists(),
                                                        "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]})
            except BaseException: pass
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    out = Path(args.out); out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("status") == "complete" and (args.ticks != DEFAULT_TICKS or report.get("six_success_conditions_met")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
