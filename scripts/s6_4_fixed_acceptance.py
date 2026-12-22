"""Stage S.6.4 verification-only fixed-plan execution/ledger helpers.

Pure deterministic core plus bounded evidence containers. No production MLT/
PCM imports or changes. `FixedPlanCursor` executes exactly one read attempt per
immutable allocation in original order; overdue/catch-up are scheduling facts
(call_start > original due), never a rewrite of plan or a way to clear hard
supply events. Recovery rows are kept outside normal acceptance rows.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable, Sequence

from s6_2_g1_timing import PlannedAllocation, build_fixed_plan, plan_identity


MAX_READ_ROWS = 3000
MAX_WAIT_RECORDS = 8192
MAX_RESOURCE_SAMPLES = 800
MAX_FINAL_JSON_BYTES = 16 * 1024 * 1024
OFFICIAL_EXPECTED_BYTES = 57_600_000
OFFICIAL_NOMINAL = 19_200
OFFICIAL_TICKS = 3000

SUPPLY_OK_FULL = "SUPPLY_OK_FULL"
SUPPLY_PARTIAL = "SUPPLY_PARTIAL"
SUPPLY_TIMEOUT_SHORT = "SUPPLY_TIMEOUT_SHORT"
SUPPLY_EMPTY = "SUPPLY_EMPTY"
SUPPLY_EARLY_EOF = "SUPPLY_EARLY_EOF"
SUPPLY_PROVIDER_FAILURE = "SUPPLY_PROVIDER_FAILURE"
SUPPLY_BLOCKING_WAIT_FULL = "SUPPLY_BLOCKING_WAIT_FULL"
SUPPLY_INDETERMINATE = "SUPPLY_INDETERMINATE"
HARD_SUPPLY_CLASSES = frozenset({SUPPLY_PARTIAL, SUPPLY_TIMEOUT_SHORT, SUPPLY_EMPTY, SUPPLY_EARLY_EOF, SUPPLY_PROVIDER_FAILURE, SUPPLY_BLOCKING_WAIT_FULL})
VALID_SUPPLY_CLASSES = HARD_SUPPLY_CLASSES | {SUPPLY_OK_FULL, SUPPLY_INDETERMINATE}


class BoundedRecords:
    """Append-only capped list: never overwrite/drop old rows; count overflow."""
    def __init__(self, capacity: int):
        if type(capacity) is not int or capacity <= 0: raise ValueError("capacity must positive int")
        self.capacity = capacity; self._items: list[Any] = []; self.overflow_count = 0
    @property
    def items(self) -> tuple[Any, ...]: return tuple(self._items)
    @property
    def overflowed(self) -> bool: return self.overflow_count > 0
    def append(self, item: Any) -> bool:
        if len(self._items) >= self.capacity:
            self.overflow_count += 1
            return False
        self._items.append(item); return True


@dataclass(frozen=True)
class PreconditionValidation:
    ok: bool
    reasons: tuple[str, ...]
    conditions: dict[str, bool]


def validate_play_preconditions(*, delivered_at_play: int, expected_bytes: int, worker_alive_at_play: bool, state_at_play: str,
                                buffer_at_play: int, buffered_at_target: int, prebuffer_target_bytes: int = 96_000) -> PreconditionValidation:
    """Hard pre-read gate: all four facts must hold BEFORE plan/read creation."""
    reasons: list[str] = []
    ints_ok = all(type(v) is int for v in (delivered_at_play, expected_bytes, buffer_at_play, buffered_at_target, prebuffer_target_bytes))
    if not ints_ok:
        reasons.append("PRECONDITION_TYPE_INVALID")
    if type(worker_alive_at_play) is not bool:
        reasons.append("PRECONDITION_TYPE_INVALID:worker_alive_at_play")
    if type(state_at_play) is not str:
        reasons.append("PRECONDITION_TYPE_INVALID:state_at_play")
    delivered_ok = bool(ints_ok and 0 <= delivered_at_play < expected_bytes)
    worker_ok = worker_alive_at_play is True
    state_ok = type(state_at_play) is str and state_at_play == "streaming"
    buffer_at_play_ok = bool(ints_ok and buffer_at_play >= prebuffer_target_bytes)
    buffered_target_ok = bool(ints_ok and buffered_at_target >= prebuffer_target_bytes)
    if ints_ok and delivered_at_play >= expected_bytes: reasons.append("DELIVERED_NOT_LESS_THAN_EXPECTED")
    elif ints_ok and delivered_at_play < 0: reasons.append("DELIVERED_NEGATIVE")
    if not worker_ok: reasons.append("WORKER_NOT_ALIVE_AT_PLAY")
    if not state_ok: reasons.append("STATE_NOT_STREAMING_AT_PLAY")
    if ints_ok and buffer_at_play < prebuffer_target_bytes: reasons.append("BUFFER_AT_PLAY_BELOW_PREBUFFER")
    if ints_ok and buffered_at_target < prebuffer_target_bytes: reasons.append("BUFFERED_AT_TARGET_BELOW_PREBUFFER")
    if ints_ok and expected_bytes <= 0: reasons.append("EXPECTED_BYTES_INVALID")
    if ints_ok and prebuffer_target_bytes <= 0: reasons.append("PREBUFFER_TARGET_INVALID")
    conditions = {"delivered_less_than_expected": delivered_ok, "worker_alive_is_true": worker_ok, "state_is_streaming": state_ok,
                  "buffer_at_play_meets_prebuffer": buffer_at_play_ok, "buffered_at_target_meets_prebuffer": buffered_target_ok}
    return PreconditionValidation(all(conditions.values()) and not reasons, tuple(reasons), conditions)


@dataclass(frozen=True)
class ExecutionRecord:
    tick_index: int
    execution_index: int
    nominal_bytes: int
    cumulative_target: int
    original_tick_due_ns: int
    last_sample_due_ns: int
    requested_bytes: int
    returned_bytes: int | None
    call_start_ns: int
    call_return_ns: int
    dispatch_late_ns: int
    overdue: bool
    catch_up_execution: bool
    supply_classification: str
    wait_entry_causes: tuple[str, ...] = ()
    credited_tick_indices: tuple[int, ...] = ()


@dataclass(frozen=True)
class LedgerValidation:
    ok: bool
    reasons: tuple[str, ...]
    hard_supply_events: tuple[int, ...]
    normal_row_count: int
    recovery_row_count: int
    plan_identity_unchanged: bool


def _row_ok_for_class(row: ExecutionRecord, reasons: list[str]) -> None:
    requested = row.requested_bytes; R = row.returned_bytes; cls = row.supply_classification
    if cls not in VALID_SUPPLY_CLASSES:
        reasons.append(f"UNKNOWN_SUPPLY_CLASSIFICATION:{row.tick_index}:{cls}"); return
    if R is not None and (type(R) is not int or R < 0 or R > requested):
        reasons.append(f"RETURN_BYTES_INVALID:{row.tick_index}")
    if cls == SUPPLY_OK_FULL and R != requested: reasons.append(f"OK_FULL_BYTES_MISMATCH:{row.tick_index}")
    if cls == SUPPLY_PARTIAL and (type(R) is not int or not (0 < R < requested)): reasons.append(f"PARTIAL_BYTES_INVALID:{row.tick_index}")
    if cls == SUPPLY_EMPTY and R != 0: reasons.append(f"EMPTY_BYTES_INVALID:{row.tick_index}")
    if cls == SUPPLY_EARLY_EOF and R not in (0, None): reasons.append(f"EARLY_EOF_BYTES_INVALID:{row.tick_index}")
    if cls == SUPPLY_TIMEOUT_SHORT and R is not None and (type(R) is not int or R >= requested): reasons.append(f"TIMEOUT_SHORT_BYTES_INVALID:{row.tick_index}")
    if cls == SUPPLY_PROVIDER_FAILURE and R not in (None, 0): reasons.append(f"PROVIDER_FAILURE_BYTES_INVALID:{row.tick_index}")
    if cls == SUPPLY_BLOCKING_WAIT_FULL:
        if R != requested: reasons.append(f"BLOCKING_WAIT_FULL_BYTES_INVALID:{row.tick_index}")
        if not any(c.startswith("UPSTREAM_WAIT_CAUSE") for c in row.wait_entry_causes): reasons.append(f"BLOCKING_WAIT_FULL_WITHOUT_WAIT_CAUSE:{row.tick_index}")
    if cls == SUPPLY_OK_FULL and any(c.startswith("UPSTREAM_WAIT_CAUSE") for c in row.wait_entry_causes):
        reasons.append(f"FULL_WITH_UPSTREAM_WAIT_CAUSE:{row.tick_index}")
    if cls == SUPPLY_INDETERMINATE: reasons.append(f"SUPPLY_INDETERMINATE:{row.tick_index}")


def validate_ledger(plan: Sequence[PlannedAllocation], rows: Sequence[ExecutionRecord], *, original_identity: tuple[tuple[int, ...], ...] | None = None,
                    recovery_rows: Sequence[Any] = (), read_capacity: int = MAX_READ_ROWS) -> LedgerValidation:
    """Validate exact immutable 3000-row ledger; recovery is never counted."""
    reasons: list[str] = []; expected_n = len(plan)
    ident = plan_identity(plan); identity_ok = original_identity is None or ident == original_identity
    if not identity_ok: reasons.append("PLAN_IDENTITY_MUTATED")
    if expected_n == 0: reasons.append("EMPTY_PLAN")
    plan_types_ok = True
    _plan_int_fields = ("tick_index", "nominal_bytes", "cumulative_target", "tick_due_ns", "last_sample_due_ns")
    for alloc in plan:
        for field in _plan_int_fields:
            value = getattr(alloc, field)
            if type(value) is not int:
                reasons.append(f"PLAN_FIELD_TYPE_INVALID:{field}:{type(value).__name__}"); plan_types_ok = False
        if not all(type(getattr(alloc, f)) is int for f in _plan_int_fields): continue
        if alloc.nominal_bytes != OFFICIAL_NOMINAL: reasons.append(f"PLAN_NOMINAL_NOT_19200:{alloc.tick_index}")
        if alloc.cumulative_target != OFFICIAL_NOMINAL * alloc.tick_index: reasons.append(f"PLAN_C_INVALID:{alloc.tick_index}")
    if not plan_types_ok:
        return LedgerValidation(False, tuple(reasons), (), len(rows), len(recovery_rows), identity_ok)
    if len(rows) > read_capacity: reasons.append("READ_CAPACITY_EXCEEDED")
    if len(rows) != expected_n: reasons.append(f"READ_COUNT_MISMATCH:{len(rows)}!={expected_n}")
    _row_int_fields = ("tick_index", "execution_index", "nominal_bytes", "cumulative_target", "original_tick_due_ns", "last_sample_due_ns",
                       "requested_bytes", "call_start_ns", "call_return_ns", "dispatch_late_ns")
    _row_bool_fields = ("overdue", "catch_up_execution")
    seen_tick: set[int] = set(); seen_exec: set[int] = set()
    for pos, row in enumerate(rows):
        row_types_ok = True
        for field in _row_int_fields:
            value = getattr(row, field)
            if type(value) is not int:
                reasons.append(f"TYPE_INVALID:{pos}:{field}:{type(value).__name__}"); row_types_ok = False
        for field in _row_bool_fields:
            value = getattr(row, field)
            if type(value) is not bool:
                reasons.append(f"TYPE_INVALID:{pos}:{field}:{type(value).__name__}"); row_types_ok = False
        if row.returned_bytes is not None and type(row.returned_bytes) is not int:
            reasons.append(f"TYPE_INVALID:{pos}:returned_bytes:{type(row.returned_bytes).__name__}"); row_types_ok = False
        if type(row.wait_entry_causes) is not tuple or any(type(c) is not str for c in row.wait_entry_causes):
            reasons.append(f"TYPE_INVALID:{pos}:wait_entry_causes:{type(row.wait_entry_causes).__name__}"); row_types_ok = False
        if type(row.credited_tick_indices) is not tuple or any(type(c) is not int for c in row.credited_tick_indices):
            reasons.append(f"TYPE_INVALID:{pos}:credited_tick_indices:{type(row.credited_tick_indices).__name__}"); row_types_ok = False
        if type(row.supply_classification) is not str:
            reasons.append(f"TYPE_INVALID:{pos}:supply_classification:{type(row.supply_classification).__name__}"); row_types_ok = False
        if not row_types_ok:
            # Fail closed solely on protocol types; do not rely on Python
            # equality where True==1 or 19200.0==19200.
            continue
        k = row.tick_index
        if type(k) is not int or k < 1 or k > expected_n:
            reasons.append(f"TICK_INDEX_OUT_OF_RANGE:{pos}:{k}"); continue
        if k in seen_tick: reasons.append(f"DUPLICATE_TICK:{k}")
        seen_tick.add(k)
        if row.execution_index in seen_exec: reasons.append(f"DUPLICATE_EXECUTION_INDEX:{row.execution_index}")
        seen_exec.add(row.execution_index)
        if row.execution_index != pos + 1: reasons.append(f"EXECUTION_INDEX_NOT_ORDER:{pos}:{row.execution_index}")
        if k != pos + 1: reasons.append(f"OUT_OF_ORDER_OR_MISSING_TICK:{pos}:{k}")
        alloc = plan[k-1]
        if row.nominal_bytes != alloc.nominal_bytes or row.nominal_bytes != OFFICIAL_NOMINAL: reasons.append(f"NOMINAL_MISMATCH:{k}")
        if row.cumulative_target != alloc.cumulative_target: reasons.append(f"CUMULATIVE_TARGET_MISMATCH:{k}")
        if row.original_tick_due_ns != alloc.tick_due_ns: reasons.append(f"ORIGINAL_TICK_DUE_MISMATCH:{k}")
        if row.last_sample_due_ns != alloc.last_sample_due_ns: reasons.append(f"LAST_SAMPLE_DUE_MISMATCH:{k}")
        if row.requested_bytes != OFFICIAL_NOMINAL: reasons.append(f"REQUEST_NOT_FIXED_19200:{k}:{row.requested_bytes}")
        if row.credited_tick_indices != (k,): reasons.append(f"CREDITED_TICKS_NOT_SINGLETON:{k}:{row.credited_tick_indices}")
        if type(row.call_start_ns) is not int or row.call_start_ns < 0: reasons.append(f"CALL_START_INVALID:{k}"); continue
        if type(row.call_return_ns) is not int or row.call_return_ns < row.call_start_ns: reasons.append(f"CALL_RETURN_INVALID:{k}"); continue
        expected_overdue = row.call_start_ns > alloc.tick_due_ns
        expected_late = max(0, row.call_start_ns - alloc.tick_due_ns)
        if row.overdue is not expected_overdue: reasons.append(f"OVERDUE_FLAG_MISMATCH:{k}")
        if row.catch_up_execution is not expected_overdue: reasons.append(f"CATCHUP_FLAG_MISMATCH:{k}")
        if row.dispatch_late_ns != expected_late: reasons.append(f"DISPATCH_LATE_MISMATCH:{k}")
        _row_ok_for_class(row, reasons)
    missing = sorted(set(range(1, expected_n + 1)) - seen_tick)
    if missing: reasons.append("MISSING_TICKS:" + ",".join(map(str, missing[:20])))
    hard = tuple(row.tick_index for row in rows if type(row.tick_index) is int and type(row.supply_classification) is str and type(row.wait_entry_causes) is tuple
                 and all(type(c) is str for c in row.wait_entry_causes)
                 and (row.supply_classification != SUPPLY_OK_FULL or any(c.startswith("UPSTREAM_WAIT_CAUSE") for c in row.wait_entry_causes)))
    # Recovery rows are deliberately never used to fill normal_tick gaps/C/hard-event state.
    return LedgerValidation(not reasons, tuple(reasons), hard, len(rows), len(recovery_rows), identity_ok)


class FixedPlanCursor:
    """Execute one read attempt per immutable allocation, always earliest remaining."""
    def __init__(self, plan: Sequence[PlannedAllocation], *, max_read_rows: int = MAX_READ_ROWS):
        self.plan = tuple(plan); self.initial_identity = plan_identity(self.plan); self.next_index = 0
        self.rows = BoundedRecords(max_read_rows); self.hard_supply_events: list[dict[str, Any]] = []; self.plan_mutated = False
    @property
    def next_allocation(self) -> PlannedAllocation | None:
        return self.plan[self.next_index] if self.next_index < len(self.plan) else None
    def assert_plan_identity(self) -> bool:
        ok = plan_identity(self.plan) == self.initial_identity
        if not ok: self.plan_mutated = True
        return ok
    def execute_read(self, *, call_start_ns: int, call_return_ns: int, returned_bytes: int | None, supply_classification: str,
                     wait_entry_causes: Sequence[str] = ()) -> ExecutionRecord | None:
        if not self.assert_plan_identity(): return None
        alloc = self.next_allocation
        if alloc is None: return None
        if type(call_start_ns) is not int or type(call_return_ns) is not int or call_return_ns < call_start_ns: raise ValueError("invalid call timestamps")
        overdue = call_start_ns > alloc.tick_due_ns
        rec = ExecutionRecord(alloc.tick_index, self.next_index + 1, alloc.nominal_bytes, alloc.cumulative_target, alloc.tick_due_ns, alloc.last_sample_due_ns,
                              alloc.nominal_bytes, returned_bytes, call_start_ns, call_return_ns, max(0, call_start_ns - alloc.tick_due_ns), overdue, overdue,
                              supply_classification, tuple(wait_entry_causes), (alloc.tick_index,))
        self.rows.append(rec); self.next_index += 1
        if supply_classification != SUPPLY_OK_FULL or any(c.startswith("UPSTREAM_WAIT_CAUSE") for c in wait_entry_causes):
            # Latched forever; later full/valid rows do not pop this.
            self.hard_supply_events.append({"tick_index": alloc.tick_index, "classification": supply_classification, "wait_entry_causes": list(wait_entry_causes)})
        return rec
    def validate(self, plan: Sequence[PlannedAllocation] | None = None, *, recovery_rows: Sequence[Any] = ()) -> LedgerValidation:
        check_plan = self.plan if plan is None else tuple(plan)
        original = self.initial_identity if plan is None else plan_identity(self.plan)
        checked = validate_ledger(check_plan, self.rows.items, original_identity=original, recovery_rows=recovery_rows, read_capacity=self.rows.capacity)
        if self.rows.overflowed:
            return replace(checked, ok=False, reasons=("READ_CAPACITY_EXCEEDED",) + checked.reasons)
        return checked


def evidence_capacity_check(*, reads: int, waits: int, resource_samples: int, final_json_bytes: int | None = None,
                            max_reads: int = MAX_READ_ROWS, max_waits: int = MAX_WAIT_RECORDS, max_resource_samples: int = MAX_RESOURCE_SAMPLES,
                            max_json_bytes: int = MAX_FINAL_JSON_BYTES) -> dict[str, Any]:
    reasons: list[str] = []
    if reads > max_reads: reasons.append("READ_CAPACITY_EXCEEDED")
    if waits > max_waits: reasons.append("WAIT_EVIDENCE_CAPACITY_EXCEEDED")
    if resource_samples > max_resource_samples: reasons.append("RESOURCE_SAMPLE_CAPACITY_EXCEEDED")
    if final_json_bytes is not None and final_json_bytes > max_json_bytes: reasons.append("FINAL_JSON_CAPACITY_EXCEEDED")
    return {"ok": not reasons, "reasons": reasons, "reads": reads, "waits": waits, "resource_samples": resource_samples, "final_json_bytes": final_json_bytes,
            "limits": {"reads": max_reads, "waits": max_waits, "resource_samples": max_resource_samples, "final_json_bytes": max_json_bytes}}


__all__ = ["MAX_READ_ROWS", "MAX_WAIT_RECORDS", "MAX_RESOURCE_SAMPLES", "MAX_FINAL_JSON_BYTES", "OFFICIAL_EXPECTED_BYTES", "OFFICIAL_NOMINAL", "OFFICIAL_TICKS",
           "SUPPLY_OK_FULL", "SUPPLY_PARTIAL", "SUPPLY_TIMEOUT_SHORT", "SUPPLY_EMPTY", "SUPPLY_EARLY_EOF", "SUPPLY_PROVIDER_FAILURE", "SUPPLY_BLOCKING_WAIT_FULL", "HARD_SUPPLY_CLASSES",
           "BoundedRecords", "PreconditionValidation", "validate_play_preconditions", "ExecutionRecord", "LedgerValidation", "validate_ledger", "FixedPlanCursor", "evidence_capacity_check", "plan_identity", "replace"]
