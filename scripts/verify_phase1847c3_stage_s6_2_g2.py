"""Stage S.6.2/G2 short real MLT S1/S2 verification using G1 timing helpers.

Verification-only: new fixed nominal 100ms plan, real production MLT short
handles, real BlockingProductionReaderAdapter bytes, normal actual 96,000-byte
prebuffer, and a runtime instance wrapper on the real consumer Condition.wait.
No production source/reader/worker/MLT/Feeder/Timeline/playback edits and no old
verifier thresholds changed. This script does not use the old RT-UNDERRUN-v2
classification as acceptance: it records the new fixed-plan facts and the G1
wall-only/INDETERMINATE wait semantics. No real long/300s/Stage C.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import gc
import hashlib
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization
from mediastudio.engines.mlt import AudioExportSession
import mediastudio.engines.mlt.pcm_stream as pcm_stream
from mediastudio.engines.mlt.pcm_stream import PCMStreamConfig, PCMStreamState, PCMStreamOutcome
from underrun_v2 import BlockingProductionReaderAdapter
from s6_2_g1_timing import (
    WaitObservation, WaitRoleRegistry, ROLE_UNKNOWN, attribute_wait, build_fixed_plan, overdue_allocations,
    partition_timeline, plan_identity, summarize_waits, validate_transaction,
)
from verify_phase1847c3_stage_s5_g1 import _tone, _project
from verify_phase1847c3_stage_s5_g2 import _s2_project

OUT = ROOT / "docs/evidence/phase1847c3_s6_2_g2_short_real_mlt.json"
FRAMES = 30
EXPECTED = FRAMES * 1600 * 4
TICK_NS = 100_000_000
TICK_MS = 100
BPS = 192_000
PREBUFFER = 96_000
PREBUFFER_TIMEOUT_NS = 30_000_000_000
READ_TIMEOUT_S = 2.0
CONFIG = PCMStreamConfig(max_buffer_bytes=384_000, read_chunk_bytes=32_768)
CLOCK = time.perf_counter_ns


class ProductionConsumerWaitObserver:
    """Runtime verification-only wrapper on the real Condition instance wait."""
    def __init__(self, handle, clock, registry):
        self.handle = handle; self.cv = handle._cv; self.clock = clock; self.registry = registry
        self.consumer_tid = threading.get_ident(); self.current_request = None
        self._original_wait = self.cv.wait; self._had_instance_wait = "wait" in vars(self.cv); self._old_instance_wait = vars(self.cv).get("wait")
        self._records = []; self._records_lock = threading.Lock(); self._installed = False; self.nonconsumer_wait_calls = 0; self._observed_wait = None

    @property
    def records(self):
        with self._records_lock: return tuple(self._records)

    def install(self):
        if self._installed: raise RuntimeError("observer already installed")
        original = self._original_wait; observer = self
        def observed_wait(*args, **kwargs):
            if len(args) > 1 or (args and kwargs) or kwargs.keys() - {"timeout"}: raise TypeError("unexpected Condition.wait arguments")
            timeout = args[0] if args else kwargs.get("timeout")
            tid = threading.get_ident()
            if tid != observer.consumer_tid:
                with observer._records_lock: observer.nonconsumer_wait_calls += 1
                return original(timeout=timeout)
            owned = bool(observer.cv._lock._is_owned())
            entered = observer.clock(); h = observer.handle
            state = str(getattr(h._state, "value", h._state)); buffer_bytes = len(h._buffer); capacity = h._config.max_buffer_bytes
            requested = observer.current_request
            # Snapshot role at entry, before real wait; this fixture registry is
            # never mutated, but the same ordering as G1.1.1 is mandatory.
            role = observer.registry.role_of(tid) if observer.registry is not None else ROLE_UNKNOWN
            result = original(timeout=timeout); returned = observer.clock()
            obs = WaitObservation(reader_id=id(observer.cv), condition_id=id(observer.cv), thread_id=tid, state=state, buffer_bytes=buffer_bytes,
                                  buffer_capacity_bytes=capacity, requested_bytes=requested, timeout=timeout, entered_ns=entered, returned_ns=returned,
                                  lock_owned_at_entry=owned, notified_or_woke=result, role=role)
            with observer._records_lock: observer._records.append(obs)
            return result
        self._observed_wait = observed_wait; self.cv.wait = observed_wait; self._installed = True

    def restore(self):
        if not self._installed: return
        if self._had_instance_wait: self.cv.wait = self._old_instance_wait
        else: del self.cv.wait
        self._installed = False


def _wait_dict(obs: WaitObservation, attribution, cause: str) -> dict:
    return {"reader_id": obs.reader_id, "condition_id": obs.condition_id, "thread_id": obs.thread_id, "role": obs.role, "state": obs.state,
            "buffer_bytes": obs.buffer_bytes, "buffer_capacity_bytes": obs.buffer_capacity_bytes, "requested_bytes": obs.requested_bytes,
            "timeout": obs.timeout, "entered_ns": obs.entered_ns, "returned_ns": obs.returned_ns, "notified_or_woke": obs.notified_or_woke,
            "lock_owned_at_entry": obs.lock_owned_at_entry, "condition_wait_wall_ns": obs.condition_wait_wall_ns,
            "category": attribution.category, "reason": attribution.reason, "upstream_is_pure": attribution.upstream,
            "upstream_wait_ns": attribution.upstream_wait_ns, "entry_cause": cause}


def _entry_cause(obs: WaitObservation, attribution) -> str:
    if attribution.category == "UPSTREAM_WAIT": return "UPSTREAM_CAUSE_AND_PURE_DURATION_CONFIRMED"
    if attribution.category == "WAIT_ATTRIBUTION_INDETERMINATE" and attribution.reason == "WAIT_WALL_NOT_SEPARABLE":
        return "UPSTREAM_WAIT_CAUSE_CONFIRMED_BY_ENTRY_METADATA_PURE_DURATION_INDETERMINATE"
    return attribution.category


def _classify_attempt(returned: int | None, nominal: int, p, causes: list[str]) -> str:
    if returned is None:
        if p.block_kind == "timeout": return "SUPPLY_TIMEOUT_SHORT"
        if p.block_kind in ("failure", "cancelled"): return "SUPPLY_PROVIDER_FAILURE"
        if p.block_kind == "eof": return "SUPPLY_EARLY_EOF"
        return "SUPPLY_INDETERMINATE"
    if returned == 0: return "SUPPLY_EARLY_EOF" if p.block_kind == "eof" else "SUPPLY_EMPTY"
    if returned < nominal: return "SUPPLY_PARTIAL"
    if returned > nominal: return "PROTOCOL_RETURN_EXCEEDS_NOMINAL"
    if any(c.startswith("UPSTREAM_WAIT_CAUSE") for c in causes): return "SUPPLY_BLOCKING_WAIT_FULL"
    return "SUPPLY_OK_FULL"


def _run_epoch(kind: str, cycle: int, project, raw: bytes, placeholder: Path | None) -> dict:
    expected = len(raw); clock = CLOCK
    if clock is not time.perf_counter_ns: raise ValueError("G2 event clock must be time.perf_counter_ns")
    export_plan = plan_audio_export(project, check_files=True)
    grant = AudioDecodeAuthorization(export_plan.plan_id, ("s6_2_g2_short_real_fixture",), "S.6.2/G2 short real MLT verification-only fixture; not production authorization")
    row = {"kind": kind, "cycle": cycle, "expected_pcm_bytes": expected, "expected_sha256": hashlib.sha256(raw).hexdigest(), "clock": "perf_counter_ns",
           "config": CONFIG.__dict__, "tick_ns": TICK_NS, "bytes_per_second": BPS, "nominal_bytes_per_tick": BPS * TICK_NS // 1_000_000_000,
           "normal_prebuffer_target_bytes": PREBUFFER, "read_timeout_s": READ_TIMEOUT_S, "ok": False, "error": None, "traceback_tail": None}
    h = None; observer = None
    try:
        t_call = clock(); kwargs = {} if placeholder is None else {"placeholder_path": placeholder}
        h = AudioExportSession.start_pcm_stream(project, decode_authorization=grant, config=CONFIG, **kwargs); t_return = clock()
        if type(h) is not pcm_stream.PCMStreamHandle: raise AssertionError("G2 requires real production PCMStreamHandle")
        cv = h._cv; cv_id = id(cv); main_tid = threading.get_ident(); registry = WaitRoleRegistry(main_tid)
        adapter = BlockingProductionReaderAdapter(h, clock)
        row.update({"handle_type": type(h).__name__, "reader_type": type(h.reader).__name__, "worker_pid": h.worker_pid, "condition_lock_type": type(cv._lock).__name__,
                    "condition_id": cv_id, "consumer_thread_id": main_tid, "t_call_ns": t_call, "t_handle_return_ns": t_return, "call_to_handle_return_ms": (t_return - t_call) / 1e6})
        observer = ProductionConsumerWaitObserver(handle=h,clock=clock,registry=registry); observer.install()
        # -------- real normal prebuffer: actual value, no fake buffer --------
        deadline = t_return + PREBUFFER_TIMEOUT_NS
        while True:
            buffered = h.reader.buffered_bytes; now = clock()
            if buffered >= PREBUFFER: break
            if now >= deadline: raise TimeoutError(f"G2 normal prebuffer timeout actual={buffered}/{PREBUFFER}")
            time.sleep(0.002)
        t_play = clock(); buffered_at_target = h.reader.buffered_bytes
        if buffered_at_target < PREBUFFER: raise AssertionError("G2 prebuffer regressed below target")
        plan = build_fixed_plan(t_play, expected, tick_ns=TICK_NS, bps=BPS)
        row.update({"t_play_ns": t_play, "buffered_at_prebuffer_target": buffered_at_target, "prebuffer_wait_from_return_ms": (t_play - t_return) / 1e6,
                    "prebuffer_wait_from_call_ms": (t_play - t_call) / 1e6, "plan_identity_before": plan_identity(plan),
                    "allocations": [{"tick_index": a.tick_index, "nominal_bytes": a.nominal_bytes, "cumulative_target": a.cumulative_target,
                                     "tick_due_ns": a.tick_due_ns, "last_sample_due_ns": a.last_sample_due_ns} for a in plan]})
        # -------- immutable fixed nominal plan; overdue allocations preserved one-by-one --------
        consumed = 0; sha = hashlib.sha256(); reads = []; next_index = 0; plan_before = plan_identity(plan); max_overdue_observed = 0
        while next_index < len(plan):
            alloc = plan[next_index]; now = clock()
            if now < alloc.tick_due_ns:
                time.sleep((alloc.tick_due_ns - now) / 1_000_000_000); continue
            overdue = overdue_allocations(plan, next_index, clock()); max_overdue_observed = max(max_overdue_observed, len(overdue))
            if alloc.cumulative_target - alloc.nominal_bytes != consumed:
                # Actual lag/lead never mutates plan, but a healthy fixed-nominal run should stay aligned until a hard event.
                if not any(x.get("supply_classification") != "SUPPLY_OK_FULL" for x in reads):
                    raise AssertionError("G2 cumulative plan/actual mismatch before any supply event")
            before_records = len(observer.records)
            observer.current_request = alloc.nominal_bytes
            call_start = clock()
            result = adapter.read_chunk(alloc.tick_index, scheduled_due_ns=alloc.tick_due_ns, requested_bytes=alloc.nominal_bytes, timeout=READ_TIMEOUT_S)
            call_return = clock(); observer.current_request = None
            p = result.probe; data = result.data; R = None if data is None else len(data)
            if p.scheduled_due_ns != alloc.tick_due_ns: raise AssertionError("G2 scheduled due rewritten")
            if not (p.attested and p.atomic_same_lock and p.consumer_owner_ok and p.lock_identity == cv_id and p.lock_owned_before and p.lock_owned_after): raise AssertionError("G2 Probe identity/lock evidence invalid")
            if cv._is_owned(): raise AssertionError("G2 adapter returned while owning real Condition")
            new_obs = observer.records[before_records:]
            exp = dict(expected_consumer_thread_id=main_tid, expected_reader_id=cv_id, expected_condition_id=cv_id, expected_requested_bytes=alloc.nominal_bytes, role_registry=registry)
            attrs = [attribute_wait(o, **exp) for o in new_obs]
            summary = summarize_waits(new_obs, **exp)
            causes = [_entry_cause(o, a) for o, a in zip(new_obs, attrs)]
            supply = _classify_attempt(R, alloc.nominal_bytes, p, causes)
            special = [("condition_wait_wall", o.entered_ns, o.returned_ns) for o in new_obs]
            segments = partition_timeline(call_start, call_return, special)
            audit = validate_transaction(segments, call_start, call_return)
            wait_rows = [_wait_dict(o, a, c) for o, a, c in zip(new_obs, attrs, causes)]
            actual_before = ActualProgressView(p.before.X, p.before.Y, p.before.B, 0)
            actual_after = ActualProgressView(p.after.X, p.after.Y, p.after.B, R or 0)
            read_row = {"tick_index": alloc.tick_index, "tick_due_ns": alloc.tick_due_ns, "last_sample_due_ns": alloc.last_sample_due_ns,
                        "nominal_bytes": alloc.nominal_bytes, "cumulative_target": alloc.cumulative_target, "requested_bytes": alloc.nominal_bytes, "returned_bytes": R,
                        "call_start_ns": call_start, "call_return_ns": call_return, "dispatch_late_ns": max(0, call_start - alloc.tick_due_ns),
                        "request_return_after_due_ns": call_return - alloc.last_sample_due_ns, "read_wall_ns": call_return - call_start,
                        "try_kind": p.try_kind, "block_kind": p.block_kind, "blocking_start_ns": p.blocking_start_ns, "blocking_end_ns": p.blocking_end_ns,
                        "returned_equals_nominal": R == alloc.nominal_bytes, "actual_X_before": p.before.X, "actual_X_after": p.after.X,
                        "actual_Y_before": p.before.Y, "actual_Y_after": p.after.Y, "buffer_before": p.before.B, "buffer_after": p.after.B,
                        "plan_C_at_tick": alloc.cumulative_target, "actual_R": R, "actual_X": actual_after.X if R is not None and R > 0 else actual_before.X,
                        "actual_Y": actual_after.Y, "actual_buffer_B": actual_after.B,
                        "plan_identity_after": plan_identity(plan), "supply_classification": supply, "consumer_wait_calls": len(new_obs),
                        "wait_events": wait_rows, "wait_summary": {"status": summary.status, "upstream_wait_ns": summary.upstream_wait_ns,
                                                                    "condition_wait_wall_ns": summary.condition_wait_wall_ns, "categories": list(summary.categories), "reason": summary.reason},
                        "timing_transaction": {"ok": audit.ok, "reasons": list(audit.reasons), "sum_ns": audit.sum_ns, "wait_overlaps_service": audit.wait_overlaps_service,
                                               "segments": [{"name": s.name, "kind": s.kind, "start_ns": s.start_ns, "end_ns": s.end_ns} for s in segments]}}
            reads.append(read_row)
            if not audit.ok: raise AssertionError(f"G2 timing transaction partition invalid: {audit.reasons}")
            if plan_identity(plan) != plan_before: raise AssertionError("G2 actual observations changed immutable plan")
            next_index += 1
            if data is None:
                # Do not enlarge next request for this failure; keep nominal allocations.
                time.sleep(max(0, (plan[next_index].tick_due_ns - clock()) / 1_000_000_000) if next_index < len(plan) else 0)
                continue
            if R == 0: continue
            if R > alloc.nominal_bytes or consumed + R > expected: raise AssertionError("G2 returned bytes beyond this fixed nominal allocation/expected")
            sha.update(data); consumed += R
        t_data = clock(); observer.restore()
        row.update({"t_data_ns": t_data, "data_bytes": consumed, "data_sha256": sha.hexdigest(), "data_sha_matches": sha.hexdigest() == hashlib.sha256(raw).hexdigest(),
                    "play_to_data_ms": (t_data - t_play) / 1e6, "handle_return_to_data_ms": (t_data - t_return) / 1e6, "read_allocations": reads,
                    "plan_identity_after": plan_identity(plan), "plan_unchanged": plan_identity(plan) == plan_before, "max_overdue_allocations_seen": max_overdue_observed,
                    "real_consumer_wait_calls": len(observer.records), "nonconsumer_wait_calls_not_recorded": observer.nonconsumer_wait_calls})
        if consumed == expected:
            deadline = clock() + 20_000_000_000
            while h.state not in (PCMStreamState.SOURCE_EOF, PCMStreamState.COMPLETED):
                if clock() > deadline: raise TimeoutError("G2 handle did not reach EOF for core finish")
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
        for r in reads: supply_counts[r["supply_classification"]] = supply_counts.get(r["supply_classification"], 0) + 1
        wait_events = [w for r in reads for w in r["wait_events"]]
        row.update({"t_core_ns": t_core, "t_closed_ns": t_closed, "total_call_to_closed_ms": (t_closed - t_call) / 1e6, "core": {"state": core.state.value, "outcome": core.outcome.value,
                    "expected": core.expected_pcm_bytes, "delivered": core.delivered_pcm_bytes, "consumed": core.consumed_pcm_bytes, "discarded": core.discarded_buffer_bytes,
                    "peak_buffer": core.peak_buffer_bytes, "worker_returncode": core.worker_returncode, "consumer_run_rc": core.consumer_run_rc, "consumer_stop_called": core.consumer_stop_called,
                    "worker_cleanup_verified": core.worker_cleanup_verified, "lease_cleanup_ok": core.lease_cleanup_ok},
                    "cleanup": cleanup, "cleanup_ok": cleanup_ok, "core_ok": core_ok, "supply_classification_counts": supply_counts,
                    "all_reads_full_nominal": all(r["returned_equals_nominal"] for r in reads), "condition_wait_wall_total_ns": sum(w["condition_wait_wall_ns"] or 0 for w in wait_events),
                    "pure_upstream_wait_ns_total": None if any(w["upstream_wait_ns"] is None for w in wait_events) else sum(w["upstream_wait_ns"] for w in wait_events),
                    "all_observed_shortage_wait_durations_indeterminate": all((w["entry_cause"] != "UPSTREAM_WAIT_CAUSE_CONFIRMED_BY_ENTRY_METADATA_PURE_DURATION_INDETERMINATE") or (w["category"] == "WAIT_ATTRIBUTION_INDETERMINATE" and w["upstream_wait_ns"] is None) for w in wait_events)})
        gates = {"sha_matches": bool(row["data_sha_matches"]), "consumed_equals_expected": consumed == expected, "core_ok": core_ok, "cleanup_ok": cleanup_ok,
                 "all_reads_full_nominal": bool(row["all_reads_full_nominal"]), "plan_unchanged": bool(row["plan_unchanged"]),
                 "all_timing_transactions_ok": all(bool(r["timing_transaction"]["ok"]) for r in reads),
                 "all_supply_classifications_ok_full": len(reads) > 0 and all(r["supply_classification"] == "SUPPLY_OK_FULL" for r in reads),
                 "no_confirmed_upstream_wait_cause_or_pure_wait": not any(w["entry_cause"].startswith("UPSTREAM_WAIT_CAUSE") for w in wait_events)}
        row["acceptance_gates"] = gates
        row["ok"] = all(gates.values())
        if not row["ok"]: row["error"] = "G2 integrity/supply/cleanup checks not all true"
        return row
    except BaseException as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"; row["traceback_tail"] = traceback.format_exc()[-4000:]; row["ok"] = False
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


@dataclass(frozen=True)
class ActualProgressView:
    X: int
    Y: int
    B: int
    R: int


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--out", default=str(OUT)); parser.add_argument("--epochs-per-kind", type=int, default=2)
    args = parser.parse_args()
    if args.epochs_per_kind <= 0: raise ValueError("epochs must be positive")
    report = {"schema": "mediastudio.phase1847c3.stage_s6_2.g2.short_real_mlt.v1", "stage": "S.6.2/G2", "started_utc": datetime.now(timezone.utc).isoformat(),
              "head_before_commit": "acdc3dbe50aa033711e258fd551cc80bb5d2d349", "scope": "Short real MLT S1/S2 independent handles, fixed nominal100ms plan, G1 timing/wait attribution semantics; verification-only; no300s/StageC/production integration.",
              "status": "running", "epochs_per_kind": args.epochs_per_kind, "config": CONFIG.__dict__, "frames": FRAMES, "expected_pcm_bytes": EXPECTED,
              "normal_prebuffer_target_bytes": PREBUFFER, "tick_ns": TICK_NS, "bytes_per_second": BPS, "nominal_bytes_per_tick": 19200,
              "plan_semantics": "Immutable A_k built from t_play and planned bytes only: C_k=sum B_j, tick_due=t_play+kT, last_sample_due=t_play+ceil(C_k*1e9/BPS). Requested fixed nominal per tick even if late; overdue allocations individually dispatched; no dynamic-due/lateness-enlarged request.",
              "wait_semantics": "Runtime verification-only instance wrapper on real production handle Condition.wait, consumer thread only, captures entry thread/reader/condition/state/buffer/capacity/request/timeout and entered/returned. No inner core-wait/reacquire hook: any real streaming buffer-shortage wait keeps full condition_wait_wall_ns diagnostic but pure upstream_wait_ns is null and attribution WAIT_ATTRIBUTION_INDETERMINATE (WAIT_WALL_NOT_SEPARABLE). Entry metadata can confirm wait cause but never fabricates pure duration.",
              "not_using_old_verifier_as_acceptance": True, "python": platform.python_version(), "platform": platform.platform(), "modes": []}
    try:
        with tempfile.TemporaryDirectory(prefix="s6-g2-", dir=str(ROOT / ".cache")) as td:
            base = Path(td); src = base / "g2_short_tone.wav"; raw = _tone(src); s1 = _project(src)
            video = base / "g2_short_black.mp4"; ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
            subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", str(FRAMES), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)], check=True, timeout=60)
            s2 = _s2_project(src, video)
            report.update({"source_wav_sha256": hashlib.sha256(src.read_bytes()).hexdigest(), "expected_pcm_sha256": hashlib.sha256(raw).hexdigest(), "placeholder_sha256": hashlib.sha256(video.read_bytes()).hexdigest()})
            for cycle in range(args.epochs_per_kind):
                kinds = (("s1_audio_only", s1, None), ("s2_video_placeholder", s2, video))
                if cycle % 2: kinds = tuple(reversed(kinds))
                for kind, project, placeholder in kinds:
                    row = _run_epoch(kind, cycle, project, raw, placeholder); report["modes"].append(row)
                    print("G2", cycle, kind, "ok", row.get("ok"), "bytes", row.get("data_bytes"), "ticks", len(row.get("read_allocations", [])),
                          "waits", row.get("real_consumer_wait_calls"), "supply", row.get("supply_classification_counts"), "err", row.get("error"), flush=True)
                    gc.collect()
        by_kind = {}
        for kind in ("s1_audio_only", "s2_video_placeholder"):
            rows = [r for r in report["modes"] if r["kind"] == kind]
            by_kind[kind] = {"epochs": len(rows), "ok_epochs": sum(bool(r.get("ok")) for r in rows), "unique_worker_pids": len({r.get("worker_pid") for r in rows if r.get("worker_pid") is not None}),
                              "bytes_all_expected": all(r.get("data_bytes") == EXPECTED for r in rows), "sha_all_match": all(r.get("data_sha_matches") for r in rows),
                              "all_10_fixed_allocations": all(len(r.get("read_allocations", [])) == 10 for r in rows),
                              "all_allocations_full_nominal": all(bool(r.get("all_reads_full_nominal")) for r in rows), "all_cleanup_ok": all(bool(r.get("cleanup_ok")) for r in rows),
                              "all_core_ok": all(bool(r.get("core_ok")) for r in rows), "all_plans_unchanged": all(bool(r.get("plan_unchanged")) for r in rows),
                              "real_consumer_wait_calls": sum(int(r.get("real_consumer_wait_calls", 0)) for r in rows),
                              "condition_wait_wall_total_ns": sum(int(r.get("condition_wait_wall_total_ns", 0)) for r in rows),
                              "supply_counts": [r.get("supply_classification_counts") for r in rows], "failures": [{"cycle": r.get("cycle"), "error": r.get("error"), "traceback_tail": r.get("traceback_tail")} for r in rows if not r.get("ok")]}
        report["summary_by_kind"] = by_kind
        report["all_ok"] = all(r.get("ok") for r in report["modes"]) and len(report["modes"]) == 2 * args.epochs_per_kind
        report["status"] = "complete" if report["all_ok"] else "incomplete_or_failed"
    except BaseException as exc:
        report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-4000:]
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    out = Path(args.out); out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("status") == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
