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


@dataclass(frozen=True)
class WaitAttribution:
    category: str
    upstream: bool
    upstream_wait_ns: int | None
    reason: str | None = None


UPSTREAM_WAIT = "UPSTREAM_WAIT"
WAIT_ATTRIBUTION_INDETERMINATE = "WAIT_ATTRIBUTION_INDETERMINATE"
BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT = "BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT"
PRODUCER_BUFFER_FULL_WAIT = "PRODUCER_BUFFER_FULL_WAIT"
TERMINAL_CLEANUP_WAIT = "TERMINAL_CLEANUP_WAIT"


def attribute_wait(obs: WaitObservation, *, expected_consumer_thread_id: int, expected_reader_id: Any, expected_condition_id: int,
                   expected_requested_bytes: int) -> WaitAttribution:
    """Classify from same-lock wait-entry metadata; uncertain -> null, never a guess.

    A producer waiting because buffer is full is recognized by non-consumer
    thread + streaming + buffer at capacity. Other non-consumer records are
    indeterminate, never counted as PCM upstream waits for the consumer read.
    """
    required = {"condition_id": obs.condition_id, "thread_id": obs.thread_id, "state": obs.state, "buffer_bytes": obs.buffer_bytes,
                "buffer_capacity_bytes": obs.buffer_capacity_bytes, "requested_bytes": obs.requested_bytes, "entered_ns": obs.entered_ns, "returned_ns": obs.returned_ns}
    for name, value in required.items():
        if value is None: return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, "MISSING_" + name.upper())
    for name, value in (("condition_id", obs.condition_id), ("entered_ns", obs.entered_ns), ("returned_ns", obs.returned_ns), ("buffer_capacity_bytes", obs.buffer_capacity_bytes)):
        if type(value) is not int or value < 0: return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, "INVALID_" + name.upper())
    if obs.returned_ns < obs.entered_ns: return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, "TIMESTAMPS_REVERSED")
    if obs.timeout is not None and obs.timeout <= 0: return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, "INVALID_TIMEOUT")
    # Non-consumer producer waiting for full buffer is explicitly not upstream.
    if obs.thread_id != expected_consumer_thread_id:
        if obs.state == "streaming" and obs.buffer_bytes >= obs.buffer_capacity_bytes:
            return WaitAttribution(PRODUCER_BUFFER_FULL_WAIT, False, None, None)
        return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, "CROSS_THREAD_OR_NONCONSUMER")
    if obs.reader_id != expected_reader_id: return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, "CROSS_READER")
    if obs.condition_id != expected_condition_id: return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, "CROSS_CONDITION")
    if obs.lock_owned_at_entry is not True: return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, "SAME_LOCK_NOT_HELD")
    if obs.requested_bytes != expected_requested_bytes: return WaitAttribution(WAIT_ATTRIBUTION_INDETERMINATE, False, None, "REQUEST_MISMATCH")
    if obs.state != "streaming": return WaitAttribution(TERMINAL_CLEANUP_WAIT, False, None, None)
    if obs.buffer_bytes >= obs.requested_bytes: return WaitAttribution(BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT, False, None, None)
    return WaitAttribution(UPSTREAM_WAIT, True, obs.returned_ns - obs.entered_ns, None)


@dataclass(frozen=True)
class WaitSummary:
    status: str
    upstream_wait_ns: int | None
    categories: tuple[str, ...]
    reason: str | None
    wait_count: int


def summarize_waits(observations: Sequence[WaitObservation], *, expected_consumer_thread_id: int, expected_reader_id: Any, expected_condition_id: int,
                    expected_requested_bytes: int) -> WaitSummary:
    """Sum only validated upstream waits; any uncertain/overlapping evidence => null."""
    attrs = [attribute_wait(o, expected_consumer_thread_id=expected_consumer_thread_id, expected_reader_id=expected_reader_id,
                            expected_condition_id=expected_condition_id, expected_requested_bytes=expected_requested_bytes) for o in observations]
    categories = tuple(a.category for a in attrs)
    bad = next((a for a in attrs if a.category == WAIT_ATTRIBUTION_INDETERMINATE), None)
    if bad is not None: return WaitSummary(WAIT_ATTRIBUTION_INDETERMINATE, None, categories, bad.reason, len(observations))
    up = sorted(((o.entered_ns, o.returned_ns) for o, a in zip(observations, attrs) if a.upstream), key=lambda z: (z[0], z[1]))
    for (_, prev_end), (next_start, _) in zip(up, up[1:]):
        if next_start < prev_end: return WaitSummary(WAIT_ATTRIBUTION_INDETERMINATE, None, categories, "WAIT_INTERVALS_OVERLAP", len(observations))
    return WaitSummary("UPSTREAM_WAIT" if up else "NO_UPSTREAM_WAIT", sum(e - s for s, e in up), categories, None, len(observations))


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
                 requested_getter: Callable[[], int], clock: Callable[[], int] = time.perf_counter_ns):
        self._cv = threading.Condition(threading.RLock()); self.reader_id = reader_id; self._state_getter = state_getter; self._buffer_getter = buffer_getter
        self._capacity_getter = capacity_getter; self._requested_getter = requested_getter; self.clock = clock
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
        result = self._cv.wait(timeout=timeout); returned = self.clock()
        obs = WaitObservation(self.reader_id, self.condition_id, tid, state, buf, cap, requested, timeout, entered, returned, owned, result)
        with self._records_lock: self._records.append(obs)
        return result
    def snapshot(self) -> tuple[WaitObservation, ...]:
        with self._records_lock: return tuple(self._records)


__all__ = ["PlannedAllocation", "ActualProgress", "build_fixed_plan", "plan_identity", "overdue_allocations", "WaitObservation", "WaitAttribution",
           "WaitSummary", "attribute_wait", "summarize_waits", "TimedSegment", "SegmentationAudit", "validate_transaction", "partition_timeline", "AuditedCondition"]
