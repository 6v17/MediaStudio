"""Stage S.6.4 verification-only 300s-S2 acceptance script (not run officially here).

Implements approved S.6.3/S.6.3.1 fixed plan/overdue semantics and bounded
evidence. Default CLI is a short real S2 PREFLIGHT only, not acceptance. The
official 300s mode requires an explicit `--mode official300` invocation and is
not run by this task. No production/PCM/Reader/Worker/MLT/config changes.
"""
from __future__ import annotations

import argparse
import dataclasses
from datetime import datetime, timezone
import gc
import hashlib
import json
import platform
from pathlib import Path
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
from s6_2_g1_timing import WaitRoleRegistry, WaitObservation, attribute_wait, build_fixed_plan, partition_timeline, plan_identity, summarize_waits, validate_transaction, ROLE_UNKNOWN
from s6_4_fixed_acceptance import (
    MAX_READ_ROWS, MAX_WAIT_RECORDS, MAX_RESOURCE_SAMPLES, MAX_FINAL_JSON_BYTES, OFFICIAL_NOMINAL, OFFICIAL_TICKS, OFFICIAL_EXPECTED_BYTES,
    BoundedRecords, FixedPlanCursor, ExecutionRecord, validate_ledger, evidence_capacity_check, SUPPLY_OK_FULL, validate_play_preconditions,
)
from verify_phase1847c3_stage_s6_2_g2 import _entry_cause, _wait_dict, _classify_attempt
from verify_phase1847c3_stage_s6_2_g21_overlap import _tone, _s2
from stage_s_resource_sampler import ProcessResourceSampler
from verify_1847c3_stage_s import _load_bench300, _ensure_placeholder, _grant

CLOCK = time.perf_counter_ns
TICK_NS = 100_000_000; BPS = 192_000; PREBUFFER = 96_000; PREBUFFER_TIMEOUT_NS = 30_000_000_000; READ_TIMEOUT_S = 2.0; RESOURCE_INTERVAL_S = 0.5
CONFIG = PCMStreamConfig(max_buffer_bytes=384_000, read_chunk_bytes=32_768)
PREFLIGHT_OUT = ROOT / "docs/evidence/phase1847c3_s6_4_preflight.json"
OFFICIAL_OUT = ROOT / "docs/evidence/phase1847c3_s6_4_300s.json"
OFFICIAL_SHA = "32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10"


def official_plan_shape() -> tuple[int, int]:
    plan = build_fixed_plan(0, OFFICIAL_EXPECTED_BYTES, tick_ns=TICK_NS, bps=BPS)
    assert len(plan) == OFFICIAL_TICKS == 3000 and all(a.nominal_bytes == OFFICIAL_NOMINAL == 19200 for a in plan)
    return len(plan), sum(a.nominal_bytes for a in plan)


class BoundedProcessResourceSampler(ProcessResourceSampler):
    """Existing sampler with hard800 sample cap; overflow counted, old retained."""
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw); self.resource_overflow_count = 0; self.resource_capacity = MAX_RESOURCE_SAMPLES
    def _record(self):
        if len(self.samples) >= MAX_RESOURCE_SAMPLES:
            self.resource_overflow_count += 1; return
        super()._record()


class BoundedProductionConsumerWaitObserver:
    """Verification-only real Condition.wait instance wrapper, bounded8192 waits."""
    def __init__(self, handle, clock, registry):
        self.handle = handle; self.cv = handle._cv; self.clock = clock; self.registry = registry
        self.consumer_tid = threading.get_ident(); self.current_request = None
        self._original_wait = self.cv.wait; self._had_instance_wait = "wait" in vars(self.cv); self._old_instance_wait = vars(self.cv).get("wait")
        self._records = BoundedRecords(MAX_WAIT_RECORDS); self._records_lock = threading.Lock(); self._installed = False; self.nonconsumer_wait_calls = 0
    @property
    def records(self):
        with self._records_lock: return self._records.items
    @property
    def wait_overflow_count(self):
        with self._records_lock: return self._records.overflow_count
    def install(self):
        if self._installed: raise RuntimeError("observer already installed")
        original = self._original_wait; observer = self
        def observed_wait(*args, **kwargs):
            if len(args) > 1 or (args and kwargs) or kwargs.keys() - {"timeout"}: raise TypeError("unexpected Condition.wait arguments")
            timeout = args[0] if args else kwargs.get("timeout"); tid = threading.get_ident()
            if tid != observer.consumer_tid:
                with observer._records_lock: observer.nonconsumer_wait_calls += 1
                return original(timeout=timeout)
            owned = bool(observer.cv._lock._is_owned()); entered = observer.clock(); h = observer.handle
            state = str(getattr(h._state, "value", h._state)); buffer_bytes = len(h._buffer); capacity = h._config.max_buffer_bytes; requested = observer.current_request
            role = observer.registry.role_of(tid) if observer.registry is not None else ROLE_UNKNOWN
            result = original(timeout=timeout); returned = observer.clock()
            obs = WaitObservation(reader_id=id(observer.cv), condition_id=id(observer.cv), thread_id=tid, state=state, buffer_bytes=buffer_bytes,
                                  buffer_capacity_bytes=capacity, requested_bytes=requested, timeout=timeout, entered_ns=entered, returned_ns=returned,
                                  lock_owned_at_entry=owned, notified_or_woke=result, role=role)
            with observer._records_lock: observer._records.append(obs)
            return result
        self._observed = observed_wait; self.cv.wait = observed_wait; self._installed = True
    def restore(self):
        if not self._installed: return
        if self._had_instance_wait: self.cv.wait = self._old_instance_wait
        else: del self.cv.wait
        self._installed = False


def _stats(values):
    vals = list(values)
    if not vals: return {"n": 0, "min": None, "median": None, "max": None, "mean": None}
    import statistics
    return {"n": len(vals), "min": min(vals), "median": statistics.median(vals), "max": max(vals), "mean": sum(vals) / len(vals)}


def _write_capacity_safe(report: dict, out: Path) -> tuple[int, bool]:
    """Write <=16MiB final JSON. If oversized, preserve raw sidecar + INVALID marker."""
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    encoded = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) <= MAX_FINAL_JSON_BYTES:
        out.parent.mkdir(parents=True, exist_ok=True); out.write_bytes(encoded); return len(encoded), True
    sidecar = out.with_name(out.stem + ".overflow_raw.json")
    sidecar.write_bytes(encoded)
    marker = {"schema": report.get("schema"), "mode": report.get("mode"), "status": "INVALID_EVIDENCE", "reason": "FINAL_JSON_CAPACITY_EXCEEDED",
              "actual_json_bytes": len(encoded), "limit_bytes": MAX_FINAL_JSON_BYTES, "raw_sidecar_preserved": str(sidecar.relative_to(ROOT)) if sidecar.is_relative_to(ROOT) else str(sidecar),
              "hard_gates": report.get("verdict"), "note": "Oversized raw measurement preserved separately; final marker under cap is not acceptance."}
    marker_bytes = (json.dumps(marker, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    out.parent.mkdir(parents=True, exist_ok=True); out.write_bytes(marker_bytes); return len(encoded), False


def run_real(mode: str, project, raw: bytes | None, expected_sha: str, frames: int, expected_bytes: int, placeholder: Path | None) -> dict:
    expected = expected_bytes; clock = CLOCK; preflight = mode == "preflight"
    row = {"schema": "mediastudio.phase1847c3.stage_s6_4.fixed_plan_acceptance.v1", "mode": mode, "preflight_only_not_acceptance": preflight,
           "started_utc": datetime.now(timezone.utc).isoformat(), "head_before_commit": "f517be00dad730fc81141bb3b9548ba07eaa7d36", "clock": "perf_counter_ns",
           "frames": frames, "expected_pcm_bytes": expected, "expected_pcm_sha256": expected_sha, "config": CONFIG.__dict__, "tick_ns": TICK_NS, "bytes_per_second": BPS,
           "nominal_bytes_per_tick": OFFICIAL_NOMINAL, "planned_tick_count": expected // OFFICIAL_NOMINAL, "normal_prebuffer_target_bytes": PREBUFFER,
           "caps": {"reads": MAX_READ_ROWS, "waits": MAX_WAIT_RECORDS, "resource_samples": MAX_RESOURCE_SAMPLES, "final_json_bytes": MAX_FINAL_JSON_BYTES},
           "resource_sampling_interval_s": RESOURCE_INTERVAL_S, "status": "running", "error": None, "traceback_tail": None}
    h = None; observer = None; sampler = None
    try:
        export = plan_audio_export(project, check_files=True)
        grant = AudioDecodeAuthorization(export.plan_id, ("s6_4_verification_fixture",), "S.6.4 verification-only fixed-plan acceptance/preflight; not production authorization")
        t_call = clock(); kwargs = {} if placeholder is None else {"placeholder_path": placeholder}
        h = AudioExportSession.start_pcm_stream(project, decode_authorization=grant, config=CONFIG, **kwargs); t_return = clock()
        if type(h) is not pcm_stream.PCMStreamHandle: raise AssertionError("S.6.4 requires real production PCMStreamHandle")
        cv = h._cv; cv_id = id(cv); main_tid = threading.get_ident(); registry = WaitRoleRegistry(main_tid); adapter = BlockingProductionReaderAdapter(h, clock)
        sampler = BoundedProcessResourceSampler(h.worker_pid, interval_s=RESOURCE_INTERVAL_S, lease_path=h._lease, t0_ns=t_call, label=f"S6.4-{mode}"); sampler.start()
        observer = BoundedProductionConsumerWaitObserver(handle=h, clock=clock, registry=registry); observer.install()
        deadline = t_return + PREBUFFER_TIMEOUT_NS
        while True:
            buffered = h.reader.buffered_bytes; now = clock()
            if buffered >= PREBUFFER: break
            if now >= deadline: raise TimeoutError(f"S.6.4 normal prebuffer timeout {buffered}/{PREBUFFER}")
            time.sleep(0.002)
        t_play = clock(); buffered_at_target = h.reader.buffered_bytes
        if buffered_at_target < PREBUFFER: raise AssertionError("S.6.4 prebuffer regressed")
        with cv:
            delivered_at_play = int(h._delivered); buffer_at_play = len(h._buffer); state_at_play = h._state.value
        worker_alive_at_play = h._proc.poll() is None
        preconditions = validate_play_preconditions(delivered_at_play=delivered_at_play, expected_bytes=expected, worker_alive_at_play=worker_alive_at_play,
                                                     state_at_play=state_at_play, buffer_at_play=buffer_at_play, buffered_at_target=buffered_at_target,
                                                     prebuffer_target_bytes=PREBUFFER)
        row["preconditions"] = {"observed": {"delivered_at_play": delivered_at_play, "expected_bytes": expected, "worker_alive_at_play": worker_alive_at_play,
                                             "state_at_play": state_at_play, "buffer_at_play": buffer_at_play, "buffered_at_target": buffered_at_target,
                                             "prebuffer_target_bytes": PREBUFFER}, "conditions": preconditions.conditions, "reasons": list(preconditions.reasons), "ok": preconditions.ok}
        row["hard_preconditions_ok"] = preconditions.ok
        if not preconditions.ok:
            # Hard pre-read gate: do NOT call build_fixed_plan or any read.
            failure = "NOT_EVALUATED_PRECONDITION_FAILED"
            row["verdict_pre_serialization"] = {"hard_preconditions": "FAIL", "hard_data_integrity": failure, "hard_supply": failure,
                                                "hard_lifecycle_cleanup": failure, "evidence_clock_capacity": failure,
                                                "realtime": "NOT_EVALUATED_PRECONDITION_FAILED", "resource": "NOT_EVALUATED_PRECONDITION_FAILED"}
            row.update({"ok": False, "status": "preflight_precondition_failed" if preflight else "official_precondition_failed", "acceptance_eligible": False,
                        "reads_executed": 0, "plan_created": False, "plan_identity_before": None, "plan_identity_after": None, "hard_supply_events_latched": [],
                        "error": "PLAY_PRECONDITIONS_FAILED: " + ",".join(preconditions.reasons), "finished_utc": datetime.now(timezone.utc).isoformat()})
            return row
        plan = build_fixed_plan(t_play, expected, tick_ns=TICK_NS, bps=BPS); initial_identity = plan_identity(plan)
        row["plan_created"] = True
        if len(plan) != expected // OFFICIAL_NOMINAL or any(a.nominal_bytes != OFFICIAL_NOMINAL for a in plan): raise AssertionError("S.6.4 plan shape invalid")
        cursor = FixedPlanCursor(plan, max_read_rows=MAX_READ_ROWS)
        row.update({"handle_type": type(h).__name__, "reader_type": type(h.reader).__name__, "worker_pid": h.worker_pid, "condition_id": cv_id, "consumer_thread_id": main_tid,
                    "t_call_ns": t_call, "t_handle_return_ns": t_return, "t_play_ns": t_play, "buffered_at_target": buffered_at_target,
                    "prebuffer_wait_from_return_ms": (t_play - t_return) / 1e6, "prebuffer_wait_from_call_ms": (t_play - t_call) / 1e6,
                    "delivered_at_play": delivered_at_play, "buffer_at_play": buffer_at_play, "state_at_play": state_at_play, "worker_alive_at_play": worker_alive_at_play,
                    "producer_active_at_play": bool(delivered_at_play < expected and worker_alive_at_play), "plan_identity_before": initial_identity,
                    "allocations": [dataclasses.asdict(a) for a in plan]})
        consumed = 0; sha = hashlib.sha256(); read_rows = []; wait_events_all = []; hard_supply_events = []; all_timing_ok = True
        for alloc in plan:
            if cursor.next_index != alloc.tick_index - 1 or cursor.next_allocation != alloc: raise AssertionError("S.6.4 cursor order violated")
            now = clock()
            if now < alloc.tick_due_ns: time.sleep((alloc.tick_due_ns - now) / 1_000_000_000)
            before_records = len(observer.records); before_overflow = observer.wait_overflow_count; observer.current_request = alloc.nominal_bytes
            call_start = clock(); res = adapter.read_chunk(alloc.tick_index, scheduled_due_ns=alloc.tick_due_ns, requested_bytes=alloc.nominal_bytes, timeout=READ_TIMEOUT_S); call_return = clock(); observer.current_request = None
            p = res.probe; data = res.data; R = None if data is None else len(data)
            if p.scheduled_due_ns != alloc.tick_due_ns: raise AssertionError("S.6.4 scheduled due rewritten")
            if not (p.attested and p.atomic_same_lock and p.consumer_owner_ok and p.lock_identity == cv_id and p.lock_owned_before and p.lock_owned_after): raise AssertionError("S.6.4 Probe identity/lock invalid")
            if cv._is_owned(): raise AssertionError("S.6.4 adapter returned holding Condition")
            new_obs = observer.records[before_records:]
            exp = dict(expected_consumer_thread_id=main_tid, expected_reader_id=cv_id, expected_condition_id=cv_id, expected_requested_bytes=alloc.nominal_bytes, role_registry=registry)
            attrs = [attribute_wait(o, **exp) for o in new_obs]; summary = summarize_waits(new_obs, **exp); causes = [_entry_cause(o, a) for o, a in zip(new_obs, attrs)]
            supply = _classify_attempt(R, alloc.nominal_bytes, p, causes)
            special = [("condition_wait_wall", o.entered_ns, o.returned_ns) for o in new_obs]; segs = partition_timeline(call_start, call_return, special); audit = validate_transaction(segs, call_start, call_return); all_timing_ok = all_timing_ok and audit.ok
            if R is not None and R > alloc.nominal_bytes: raise AssertionError("S.6.4 returned beyond fixed nominal")
            if R is not None and R > 0:
                if consumed + R > expected: raise AssertionError("S.6.4 consumed beyond expected")
                sha.update(data); consumed += R
            wait_rows = [_wait_dict(o, a, c) for o, a, c in zip(new_obs, attrs, causes)]; wait_events_all.extend(wait_rows)
            # Execution ledger uses only fixed plan fields and exact call_start overdue rule.
            rec = cursor.execute_read(call_start_ns=call_start, call_return_ns=call_return, returned_bytes=R, supply_classification=supply, wait_entry_causes=causes)
            if rec is None: raise AssertionError("S.6.4 cursor refused allocation (plan mutation/exhaustion)")
            if observer.wait_overflow_count != before_overflow:
                # overflow count is evidence failure; no extra rows appended/overwritten
                pass
            rich = {"tick_index": alloc.tick_index, "execution_index": rec.execution_index, "nominal_bytes": alloc.nominal_bytes, "cumulative_target": alloc.cumulative_target,
                    "original_tick_due_ns": alloc.tick_due_ns, "last_sample_due_ns": alloc.last_sample_due_ns, "requested_bytes": alloc.nominal_bytes, "returned_bytes": R,
                    "credited_tick_indices": [alloc.tick_index], "call_start_ns": call_start, "call_return_ns": call_return, "dispatch_late_ns": rec.dispatch_late_ns,
                    "overdue": rec.overdue, "catch_up_execution": rec.catch_up_execution, "read_wall_ns": call_return - call_start,
                    "request_return_after_due_ns": call_return - alloc.last_sample_due_ns, "try_kind": p.try_kind, "block_kind": p.block_kind,
                    "actual_X_before": p.before.X, "actual_X_after": p.after.X, "actual_Y_before": p.before.Y, "actual_Y_after": p.after.Y,
                    "buffer_before": p.before.B, "buffer_after": p.after.B, "supply_classification": supply, "wait_entry_causes": list(causes),
                    "consumer_wait_calls": len(new_obs), "wait_events": wait_rows,
                    "wait_summary": {"status": summary.status, "upstream_wait_ns": summary.upstream_wait_ns, "condition_wait_wall_ns": summary.condition_wait_wall_ns, "categories": list(summary.categories), "reason": summary.reason},
                    "timing_transaction_ok": audit.ok, "timing_reasons": list(audit.reasons)}
            read_rows.append(rich)
            if supply != SUPPLY_OK_FULL or any(c.startswith("UPSTREAM_WAIT_CAUSE") for c in causes):
                hard_supply_events.append({"tick_index": alloc.tick_index, "classification": supply, "wait_entry_causes": list(causes)})
            if not cursor.assert_plan_identity(): raise AssertionError("S.6.4 plan identity mutated")
        t_data = clock(); observer.restore(); ledger = cursor.validate(plan)
        row.update({"t_data_ns": t_data, "data_bytes": consumed, "data_sha256": sha.hexdigest(), "data_sha_matches": sha.hexdigest() == expected_sha,
                    "play_to_data_ms": (t_data - t_play) / 1e6, "reads_executed": len(read_rows), "read_allocations": read_rows, "plan_identity_after": plan_identity(plan),
                    "plan_unchanged": plan_identity(plan) == initial_identity, "ledger_validation": {"ok": ledger.ok, "reasons": list(ledger.reasons), "hard_supply_event_ticks": list(ledger.hard_supply_events), "normal_row_count": ledger.normal_row_count, "recovery_row_count": ledger.recovery_row_count},
                    "hard_supply_events_latched": hard_supply_events, "hard_supply_event_ticks_latched": [x["tick_index"] for x in hard_supply_events],
                    "all_timing_transactions_ok": all_timing_ok, "real_consumer_wait_calls": len(observer.records), "real_wait_overflow_count": observer.wait_overflow_count,
                    "nonconsumer_wait_calls_not_recorded": observer.nonconsumer_wait_calls, "recovery_rows_in_normal_acceptance": 0})
        if consumed == expected:
            deadline_core = clock() + 20_000_000_000
            while h.state not in (PCMStreamState.SOURCE_EOF, PCMStreamState.COMPLETED):
                if clock() > deadline_core: raise TimeoutError("S.6.4 handle did not reach EOF")
                time.sleep(0.0005)
            core = h.finish(timeout=30)
        else:
            core = h.stop(timeout=15) if h.result is None else h.result
        t_core = clock(); resources = sampler.finish(); resource_overflow = sampler.resource_overflow_count; sampler = None
        resources["resource_capacity"] = MAX_RESOURCE_SAMPLES; resources["resource_overflow_count"] = resource_overflow
        h.close(timeout=10); t_closed = clock()
        cleanup = {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "worker_returncode": h._proc.poll(), "lease_exists": h._lease.exists(),
                   "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))], "observer_restored": not observer._installed}
        lifecycle_ok = bool(cleanup["closed"] and not cleanup["reader_alive"] and not cleanup["coord_alive"] and cleanup["worker_returncode"] == 0 and not cleanup["lease_exists"]
                            and not cleanup["pcm_threads_remaining"] and cleanup["observer_restored"] and core.worker_exited and core.reader_exited and core.pipe_closed
                            and core.lease_cleanup_ok and core.worker_cleanup_verified and core.cleanup_error is None and core.worker_returncode == 0 and core.consumer_run_rc == 0 and core.consumer_stop_called)
        core_completed = bool(core.state is PCMStreamState.COMPLETED and core.outcome is PCMStreamOutcome.COMPLETED and core.delivered_pcm_bytes == expected and core.consumed_pcm_bytes == expected and core.discarded_buffer_bytes == 0)
        hard_data = bool(row["data_sha_matches"] and consumed == expected and core_completed and row["reads_executed"] == len(plan))
        hard_supply = not hard_supply_events and bool(ledger.ok) and not any(r["supply_classification"] != SUPPLY_OK_FULL for r in read_rows)
        capacity_pre = evidence_capacity_check(reads=len(read_rows), waits=len(wait_events_all), resource_samples=resources["sample_count"], final_json_bytes=None)
        capacity_ready = bool(capacity_pre["ok"] and cursor.rows.overflow_count == 0 and observer.wait_overflow_count == 0 and resource_overflow == 0 and ledger.ok and all_timing_ok and row["plan_unchanged"])
        wait_wall_ns = sum(int(w.get("condition_wait_wall_ns") or 0) for w in wait_events_all)
        row.update({"t_core_ns": t_core, "t_closed_ns": t_closed, "total_call_to_closed_ms": (t_closed - t_call) / 1e6,
                    "core": {"state": core.state.value, "outcome": core.outcome.value, "expected": core.expected_pcm_bytes, "delivered": core.delivered_pcm_bytes, "consumed": core.consumed_pcm_bytes,
                             "discarded": core.discarded_buffer_bytes, "peak_buffer": core.peak_buffer_bytes, "worker_returncode": core.worker_returncode, "consumer_run_rc": core.consumer_run_rc,
                             "consumer_stop_called": core.consumer_stop_called, "worker_cleanup_verified": core.worker_cleanup_verified, "lease_cleanup_ok": core.lease_cleanup_ok},
                    "cleanup": cleanup, "hard_lifecycle_ok": lifecycle_ok, "resources": resources, "resources_overview": {"sample_count": resources["sample_count"], "worker_alive_sample_count": resources["worker_alive_sample_count"],
                    "host": resources["host"], "worker": resources["worker"]},
                    "evidence_capacity_pre_serialization": capacity_pre, "all_timing_transactions_ok": all_timing_ok,
                    "realtime_diagnostics": {"status": "DIAGNOSTIC_ONLY / POLICY_NOT_APPROVED", "dispatch_late_ns": _stats(r["dispatch_late_ns"] for r in read_rows),
                                             "read_wall_ns": _stats(r["read_wall_ns"] for r in read_rows), "request_return_after_due_ns": _stats(r["request_return_after_due_ns"] for r in read_rows),
                                             "overdue_execution_count": sum(bool(r["overdue"]) for r in read_rows), "real_consumer_wait_calls": len(observer.records), "real_consumer_wait_wall_ns": wait_wall_ns,
                                             "note": "No approved realtime budget; never PASS/FAIL; overdue execution is not supply failure by itself; real shortage wait cause is hard supply but pure duration stays null."},
                    "resource_observation": {"status": "RESOURCE_OBSERVED" if resources["sample_count"] > 0 and resource_overflow == 0 else "RESOURCE_SAMPLING_INCOMPLETE_OR_CAPACITY_EXCEEDED",
                                             "note": "No threshold/no leak claim; host includes script/observer/evidence/sampler."}})
        row["verdict_pre_serialization"] = {"hard_data_integrity": "PASS" if hard_data else "FAIL", "hard_supply": "PASS" if hard_supply else "FAIL",
                                            "hard_preconditions": "PASS" if preconditions.ok else "FAIL", "hard_lifecycle_cleanup": "PASS" if lifecycle_ok else "FAIL",
                                            "evidence_clock_capacity": "VALID" if capacity_ready else "INVALID",
                                            "realtime": "DIAGNOSTIC_ONLY / POLICY_NOT_APPROVED", "resource": row["resource_observation"]["status"]}
        row["ok"] = bool(preconditions.ok and hard_data and hard_supply and lifecycle_ok and capacity_ready)
        if preflight:
            row["status"] = "preflight_wiring_pass" if row["ok"] else "preflight_checks_failed"
            row["acceptance_eligible"] = False
        else:
            row["status"] = "official_measurement_complete_pending_independent_review" if row["ok"] else "official_hard_gates_failed"
            row["acceptance_eligible"] = False  # independent review only; never auto acceptance
        row["finished_utc"] = datetime.now(timezone.utc).isoformat()
        return row
    except BaseException as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"; row["traceback_tail"] = traceback.format_exc()[-4000:]; row["status"] = "failed"; row["ok"] = False; return row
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
    parser = argparse.ArgumentParser(); parser.add_argument("--mode", choices=("preflight", "official300"), default="preflight"); parser.add_argument("--out", default=None)
    args = parser.parse_args()
    if args.mode == "official300":
        report = None; project = _load_bench300(); placeholder = _ensure_placeholder(9000)
        report = run_real("official300", project, None, OFFICIAL_SHA, 9000, OFFICIAL_EXPECTED_BYTES, placeholder)
        out = Path(args.out) if args.out else OFFICIAL_OUT
    else:
        with tempfile.TemporaryDirectory(prefix="s6g4-preflight-", dir=str(ROOT / ".cache")) as td:
            base = Path(td); src = base / "preflight_tone_6s.wav"; frames = 180; raw = _tone(src, frames); placeholder = base / "preflight_black.mp4"
            ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
            subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", str(frames), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(placeholder)], check=True, timeout=60)
            project = _s2(src, placeholder); expected_sha = hashlib.sha256(raw).hexdigest()
            report = run_real("preflight", project, raw, expected_sha, frames, len(raw), placeholder)
            report["preflight_fixture_tone_sha256"] = expected_sha; report["preflight_placeholder_sha256"] = hashlib.sha256(placeholder.read_bytes()).hexdigest()
        out = Path(args.out) if args.out else PREFLIGHT_OUT
    size, cap_ok = _write_capacity_safe(report, out)
    print("S.6.4", args.mode, "status", report.get("status"), "ok", report.get("ok"), "bytes", report.get("data_bytes"), "reads", report.get("reads_executed"),
          "hard_supply_events", len(report.get("hard_supply_events_latched", [])), "json_bytes", size, "cap_ok", cap_ok, "out", str(out), "error", report.get("error"), flush=True)
    return 0 if report.get("ok") and cap_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
