"""Stage S.6.2/G1 verification-only deterministic timing helpers.

No production PCM reader/worker/verifier imports or changes. This module models
immutable planned deadlines, wait-entry same-lock observations, attribution and
exact transaction partitioning for deterministic tests. It is not a production
scheduler and does not emit legacy verifier probes or change thresholds.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import threading
import time
from typing import Any, Callable, Iterable, Sequence


def _ceil_div(n: int, d: int) -> int:
    return (n + d - 1) // d


@dataclass(frozen=True)
class PlannedAllocation:
    tick_index: int
    nominal_bytes: int
    cumulative_target: int
    tick_due_ns: int
    last_sample_due_ns: int


def build_fixed_plan(t_play_ns: int, expected_bytes: int, *, tick_ns: int = 100_000_000, bps: int = 192_000) -> tuple[PlannedAllocation, ...]:
    """Build plan solely from planned bytes/time. No actual-consumption argument exists."""
    if any(type(v) is not int for v in (t_play_ns, expected_bytes, tick_ns, bps)) or t_play_ns < 0 or expected_bytes <= 0 or expected_bytes % 4 or tick_ns <= 0 or bps <= 0:
        raise ValueError("invalid fixed plan inputs")
    nominal = bps * tick_ns // 1_000_000_000
    if nominal <= 0 or nominal % 4: raise ValueError("bps*tick must yield positive multiple-of-4 nominal bytes")
    out = []; target = 0; k = 1
    while target < expected_bytes:
        planned = min(nominal, expected_bytes - target)
        if planned % 4: raise ValueError("remaining nominal plan must be multiple-of-4")
        target += planned
        out.append(PlannedAllocation(k, planned, target, t_play_ns + k * tick_ns, t_play_ns + _ceil_div(target * 1_000_000_000, bps)))
        k += 1
    return tuple(out)


@dataclass(frozen=True)
class ActualProgress:
    """Observed quantities deliberately separate from immutable plan C/B_k."""
    X_consumed: int
    Y_delivered: int
    B_buffer: int
    R_returned: int


def plan_identity(plan: Sequence[PlannedAllocation]) -> tuple[tuple[int, ...], ...]:
    """Fingerprint of planned fields only; ActualProgress cannot be supplied."""
    return tuple((a.tick_index, a.nominal_bytes, a.cumulative_target, a.tick_due_ns, a.last_sample_due_ns) for a in plan)


def overdue_allocations(plan: Sequence[PlannedAllocation], start_index: int, now_ns: int) -> tuple[PlannedAllocation, ...]:
    """Return every due undispatched logical allocation individually, original fields intact."""
    if start_index < 0 or start_index > len(plan): raise ValueError("bad start_index")
    return tuple(a for a in plan[start_index:] if a.tick_due_ns <= now_ns)


@dataclass(frozen=True)
class WaitObservation:
    reader_id: Any
    condition_id: int | None
    thread_id: int | None
    state: str | None
    buffer_bytes: int | None
    buffer_capacity_bytes: int | None
    requested_bytes: int | None
    timeout: float | None
    entered_ns: int | None
    returned_ns: int | None
    lock_owned_at_entry: bool
    notified_or_woke: bool | None = None
    role: str = "unknown"
    # Optional deterministic core/reacquire evidence. A standard Python
    # Condition.wait wrapper cannot supply these; its full API wall stays
    # diagnostic only.
    core_wait_start_ns: int | None = None
    core_wait_end_ns: int | None = None
    lock_reacquire_start_ns: int | None = None
    lock_reacquire_end_ns: int | None = None
    separation_method: str | None = None

    @property
    def condition_wait_wall_ns(self) -> int | None:
        if self.entered_ns is None or self.returned_ns is None: return None
        if self.entered_ns < 0 or self.returned_ns < self.entered_ns: return None
        return self.returned_ns - self.entered_ns


ROLE_CONSUMER = "consumer"
ROLE_PRODUCER = "producer"
ROLE_OTHER = "other"
ROLE_UNKNOWN = "unknown"
TRUSTED_WAIT_SEPARATION_METHOD = "deterministic_instrumented_wait_core"


class WaitRoleRegistry:
    """Verification fixture registry: thread identities are assigned, never inferred."""
    def __init__(self, consumer_thread_id: int):
        if type(consumer_thread_id) is not int or consumer_thread_id <= 0: raise ValueError("invalid consumer thread id")
        self._lock = threading.Lock(); self._consumer = consumer_thread_id; self._roles: dict[int, str] = {}
    def register_producer(self, thread_id: int) -> None:
        if type(thread_id) is not int or thread_id <= 0 or thread_id == self._consumer: raise ValueError("invalid producer thread id")
        with self._lock: self._roles[thread_id] = ROLE_PRODUCER
    def register_other(self, thread_id: int) -> None:
        if type(thread_id) is not int or thread_id <= 0 or thread_id == self._consumer: raise ValueError("invalid other thread id")
        with self._lock: self._roles[thread_id] = ROLE_OTHER
    def role_of(self, thread_id: int | None) -> str:
        if thread_id is None: return ROLE_UNKNOWN
        if thread_id == self._consumer: return ROLE_CONSUMER
        with self._lock: return self._roles.get(thread_id, ROLE_UNKNOWN)


@dataclass(frozen=True)
class WaitAttribution:
    category: str
    upstream: bool
    upstream_wait_ns: int | None
    reason: str | None = None
    condition_wait_wall_ns: int | None = None


UPSTREAM_WAIT = "UPSTREAM_WAIT"
WAIT_ATTRIBUTION_INDETERMINATE = "WAIT_ATTRIBUTION_INDETERMINATE"
BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT = "BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT"
PRODUCER_BUFFER_FULL_WAIT = "PRODUCER_BUFFER_FULL_WAIT"
TERMINAL_CLEANUP_WAIT = "TERMINAL_CLEANUP_WAIT"
OTHER_THREAD_WAIT = "OTHER_THREAD_WAIT"


def attribute_wait(obs: WaitObservation, *, expected_consumer_thread_id: int, expected_reader_id: Any, expected_condition_id: int,
                   expected_requested_bytes: int, role_registry: WaitRoleRegistry | None = None) -> WaitAttribution:
    """Classify from same-lock wait-entry metadata; uncertain -> null, never a guess.

    A producer waiting because buffer is full is recognized by non-consumer
    thread + streaming + buffer at capacity. Other non-consumer records are
    indeterminate, never counted as PCM upstream waits for the consumer read.
    """
    wall = obs.condition_wait_wall_ns
    def indet(reason: str) -> WaitAttribution: return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, reason, wall)
    def result(category: str, upstream: bool = False, ns: int | None = None) -> WaitAttribution: return WaitAttribution(category, upstream, ns, None, wall)
    if role_registry is None: return indet("MISSING_TRUSTED_ROLE_REGISTRY")
    required = {"condition_id": obs.condition_id, "thread_id": obs.thread_id, "state": obs.state, "buffer_bytes": obs.buffer_bytes,
                "buffer_capacity_bytes": obs.buffer_capacity_bytes, "requested_bytes": obs.requested_bytes, "entered_ns": obs.entered_ns, "returned_ns": obs.returned_ns}
    for name, value in required.items():
        if value is None: return indet("MISSING_" + name.upper())
    for name, value in (("condition_id", obs.condition_id), ("entered_ns", obs.entered_ns), ("returned_ns", obs.returned_ns), ("buffer_capacity_bytes", obs.buffer_capacity_bytes)):
        if type(value) is not int or value < 0: return indet("INVALID_" + name.upper())
    if obs.returned_ns < obs.entered_ns: return indet("TIMESTAMPS_REVERSED")
    if obs.timeout is not None and obs.timeout <= 0: return indet("INVALID_TIMEOUT")
    # Role is checked against a controlled identity registry; claims alone never suffice.
    trusted_role = role_registry.role_of(obs.thread_id)
    if obs.role == ROLE_PRODUCER and trusted_role != ROLE_PRODUCER: return indet("UNTRUSTED_PRODUCER_ROLE")
    if obs.role != trusted_role: return indet("ROLE_NOT_TRUSTED")
    if trusted_role == ROLE_UNKNOWN: return indet("UNKNOWN_THREAD_ROLE")
    # Non-consumer trusted roles are never consumer upstream waits.
    if obs.thread_id != expected_consumer_thread_id:
        if trusted_role == ROLE_PRODUCER:
            if obs.state == "streaming" and obs.buffer_bytes >= obs.buffer_capacity_bytes:
                return result(PRODUCER_BUFFER_FULL_WAIT)
            return indet("PRODUCER_WAIT_REASON_UNCONFIRMED")
        if trusted_role == ROLE_OTHER: return result(OTHER_THREAD_WAIT)
        return indet("UNKNOWN_THREAD_ROLE")
    if trusted_role != ROLE_CONSUMER: return indet("EXPECTED_CONSUMER_ROLE_MISMATCH")
    if obs.reader_id != expected_reader_id: return indet("CROSS_READER")
    if obs.condition_id != expected_condition_id: return indet("CROSS_CONDITION")
    if obs.lock_owned_at_entry is not True: return indet("SAME_LOCK_NOT_HELD")
    if obs.requested_bytes != expected_requested_bytes: return indet("REQUEST_MISMATCH")
    if obs.state != "streaming": return result(TERMINAL_CLEANUP_WAIT)
    if obs.buffer_bytes >= obs.requested_bytes: return result(BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT)
    # Streaming consumer shortage is necessary but NOT sufficient: full API wall
    # includes RLock reacquire and Python scheduling, so only explicit validated
    # deterministic core boundaries may produce a pure upstream interval.
    parts = (obs.core_wait_start_ns, obs.core_wait_end_ns, obs.lock_reacquire_start_ns, obs.lock_reacquire_end_ns)
    if obs.separation_method is None and all(x is None for x in parts): return indet("WAIT_WALL_NOT_SEPARABLE")
    if obs.separation_method is None or any(x is None for x in parts): return indet("WAIT_SEPARATION_INCOMPLETE")
    if obs.separation_method != TRUSTED_WAIT_SEPARATION_METHOD: return indet("UNTRUSTED_WAIT_SEPARATION")
    if any(type(x) is not int or x < 0 for x in parts): return indet("WAIT_SEPARATION_INVALID")
    cs,ce,rs,re = parts
    if not (obs.entered_ns <= cs <= ce <= rs <= re <= obs.returned_ns): return indet("WAIT_SEPARATION_INVALID")
    return result(UPSTREAM_WAIT, True, ce-cs)


@dataclass(frozen=True)
class WaitSummary:
    status: str
    upstream_wait_ns: int | None
    categories: tuple[str, ...]
    reason: str | None
    wait_count: int
    condition_wait_wall_ns: int | None = None


def summarize_waits(observations: Sequence[WaitObservation], *, expected_consumer_thread_id: int, expected_reader_id: Any, expected_condition_id: int,
                    expected_requested_bytes: int, role_registry: WaitRoleRegistry | None = None) -> WaitSummary:
    """Sum only validated upstream waits; any uncertain/overlapping evidence => null."""
    attrs = [attribute_wait(o, expected_consumer_thread_id=expected_consumer_thread_id, expected_reader_id=expected_reader_id,
                            expected_condition_id=expected_condition_id, expected_requested_bytes=expected_requested_bytes, role_registry=role_registry) for o in observations]
    categories = tuple(a.category for a in attrs)
    walls = [o.condition_wait_wall_ns for o in observations]
    wall_total = None if any(w is None for w in walls) else sum(walls)
    bad = next((a for a in attrs if a.category == WAIT_ATTRIBUTION_INDETERMINATE), None)
    if bad is not None: return WaitSummary(WAIT_ATTRIBUTION_INDETERMINATE, None, categories, bad.reason, len(observations), wall_total)
    up = sorted(((o.core_wait_start_ns, o.core_wait_end_ns) for o, a in zip(observations, attrs) if a.upstream), key=lambda z: (z[0], z[1]))
    for (_, prev_end), (next_start, _) in zip(up, up[1:]):
        if next_start < prev_end: return WaitSummary(WAIT_ATTRIBUTION_INDETERMINATE, None, categories, "WAIT_INTERVALS_OVERLAP", len(observations), wall_total)
    return WaitSummary("UPSTREAM_WAIT" if up else "NO_UPSTREAM_WAIT", sum(e - s for s, e in up), categories, None, len(observations), wall_total)


@dataclass(frozen=True)
class TimedSegment:
    name: str
    kind: str
    start_ns: int
    end_ns: int


@dataclass(frozen=True)
class SegmentationAudit:
    ok: bool
    reasons: tuple[str, ...]
    sum_ns: int
    wait_overlaps_service: bool


def validate_transaction(segments: Sequence[TimedSegment], total_start_ns: int, total_end_ns: int) -> SegmentationAudit:
    """Require a gap-free, overlap-free exact partition from t0 to tEnd."""
    reasons = []
    if not segments: return SegmentationAudit(False, ("NO_SEGMENTS",), 0, False)
    for i, s in enumerate(segments):
        if type(s.start_ns) is not int or type(s.end_ns) is not int or s.start_ns < 0 or s.end_ns < s.start_ns:
            reasons.append("BAD_SEGMENT_" + str(i))
    if reasons: return SegmentationAudit(False, tuple(reasons), 0, False)
    if segments[0].start_ns != total_start_ns: reasons.append("FIRST_NOT_TOTAL_START")
    if segments[-1].end_ns != total_end_ns: reasons.append("LAST_NOT_TOTAL_END")
    wait_overlap = False; prev_end = total_start_ns
    for i, s in enumerate(segments):
        if i and s.start_ns < prev_end:
            reasons.append("OVERLAP_" + str(i))
            if s.kind == "upstream_wait" or segments[i - 1].kind == "upstream_wait": wait_overlap = True
        elif i and s.start_ns > prev_end: reasons.append("GAP_" + str(i))
        prev_end = s.end_ns
    total = total_end_ns - total_start_ns; summed = sum(s.end_ns - s.start_ns for s in segments)
    if summed != total: reasons.append("SUM_MISMATCH")
    return SegmentationAudit(not reasons, tuple(reasons), summed, wait_overlap)


def partition_timeline(total_start_ns: int, total_end_ns: int, special: Sequence[tuple[str, int, int]]) -> tuple[TimedSegment, ...]:
    """Put wait/observer/etc intervals in special; fill exact gaps as service_gap.

    Invalid/overlapping special intervals are emitted in original order so the
    caller's validate_transaction reports INVALID rather than this helper hiding it.
    """
    if total_end_ns < total_start_ns: return (TimedSegment("invalid_total", "invalid", total_start_ns, total_end_ns),)
    spans = sorted(enumerate(special), key=lambda x: (x[1][1], x[1][2], x[0]))
    out = []; cursor = total_start_ns; previous_end = total_start_ns
    for original_i, (kind, start, end) in spans:
        if start < cursor or start < total_start_ns or end > total_end_ns or end < start:
            # Keep exact bad span ahead of prior material, plus a tail sentinel,
            # so validator fails overlap/gap/sum rather than masking evidence.
            out.append(TimedSegment(f"invalid_special_{original_i}", kind if kind != "upstream_wait" else "upstream_wait", start, end))
            return tuple(out) + (TimedSegment("invalid_tail", "invalid", total_end_ns, total_end_ns),)
        if start > cursor: out.append(TimedSegment(f"gap_{len(out)}", "service_gap", cursor, start))
        out.append(TimedSegment(f"{kind}_{original_i}", kind, start, end)); cursor = end; previous_end = end
    if cursor < total_end_ns: out.append(TimedSegment("tail_service_gap", "service_gap", cursor, total_end_ns))
    return tuple(out)


class AuditedCondition:
    """Verification-only wrapper around a real threading.Condition.

    At each wait entry, while the caller already owns the same RLock, captures
    thread/reader/condition identity, state, buffer/capacity, request, timeout
    and entered timestamp. Delegates actual wait/notify to the real Condition;
    samples returned timestamp after it returns. It never changes production
    code or used by production; records are diagnostic deterministic fixtures.
    """
    def __init__(self, *, reader_id: Any, state_getter: Callable[[], str], buffer_getter: Callable[[], int], capacity_getter: Callable[[], int],
                 requested_getter: Callable[[], int], clock: Callable[[], int] = time.perf_counter_ns, role_registry: WaitRoleRegistry | None = None):
        self._cv = threading.Condition(threading.RLock()); self.reader_id = reader_id; self._state_getter = state_getter; self._buffer_getter = buffer_getter
        self._capacity_getter = capacity_getter; self._requested_getter = requested_getter; self.clock = clock
        self.role_registry = role_registry
        self._records: list[WaitObservation] = []; self._records_lock = threading.Lock()
    @property
    def condition_id(self) -> int: return id(self._cv)
    @property
    def underlying(self) -> threading.Condition: return self._cv
    def __enter__(self): self._cv.__enter__(); return self
    def __exit__(self, exc_type, exc, tb): return self._cv.__exit__(exc_type, exc, tb)
    def notify_all(self): self._cv.notify_all()
    def notify(self, n=1): self._cv.notify(n)
    def wait(self, timeout: float | None = None) -> bool:
        owned = bool(self._cv._lock._is_owned())
        if not owned: raise RuntimeError("AuditedCondition.wait requires same real lock ownership at entry")
        entered = self.clock(); tid = threading.get_ident(); state = self._state_getter(); buf = self._buffer_getter(); cap = self._capacity_getter(); requested = self._requested_getter()
        # Snapshot the trusted role together with all other wait-entry metadata,
        # BEFORE entering the real Condition.wait. Never re-query after wake or
        # return: the record must describe entry, not a later registry edit.
        role = self.role_registry.role_of(tid) if self.role_registry is not None else ROLE_UNKNOWN
        result = self._cv.wait(timeout=timeout); returned = self.clock()
        # Full Condition.wait API wall only. No core/reacquire boundaries are
        # observable here, so these separation fields stay None: pure upstream
        # attribution must be INDETERMINATE/null for a streaming shortage.
        obs = WaitObservation(reader_id=self.reader_id, condition_id=self.condition_id, thread_id=tid, state=state, buffer_bytes=buf, buffer_capacity_bytes=cap,
                              requested_bytes=requested, timeout=timeout, entered_ns=entered, returned_ns=returned, lock_owned_at_entry=owned,
                              notified_or_woke=result, role=role)
        with self._records_lock: self._records.append(obs)
        return result
    def snapshot(self) -> tuple[WaitObservation, ...]:
        with self._records_lock: return tuple(self._records)


__all__ = ["PlannedAllocation", "ActualProgress", "build_fixed_plan", "plan_identity", "overdue_allocations", "WaitObservation", "WaitAttribution", "WaitRoleRegistry",
           "ROLE_CONSUMER", "ROLE_PRODUCER", "ROLE_OTHER", "ROLE_UNKNOWN", "TRUSTED_WAIT_SEPARATION_METHOD", "WaitSummary", "attribute_wait", "summarize_waits",
           "TimedSegment", "SegmentationAudit", "validate_transaction", "partition_timeline", "AuditedCondition"]
