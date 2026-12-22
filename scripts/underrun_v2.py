"""RT-UNDERRUN-v2 verification-only classifier (Stage S.4).

Not imported by production playback, PCM Worker/Reader, UI or the legacy P0
harness. Callers must opt in explicitly. All event timing uses one injected
integer-nanosecond candidate clock (normally time.perf_counter_ns after the
S.3 limited authorization); no monotonic_ns arithmetic is mixed in.
"""
from __future__ import annotations

import base64
from collections import deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import Enum
import math
import threading
import time
from types import MappingProxyType
from typing import Any, Callable

RATE = 192_000
EVIDENCE_DEFAULT_MAX_DEPTH = 32
EVIDENCE_DEFAULT_MAX_NODES = 50_000
_PROBE_TRY_KINDS = frozenset({"full", "partial", "empty", "eof", "failure", "cancelled"})
_PROBE_BLOCK_KINDS = frozenset({"bytes", "timeout", "eof", "failure", "cancelled"})
_COUNTER_STATES = frozenset({"starting", "streaming", "source_eof", "cancelling", "failing", "completed", "cancelled", "failed"})


class EvidenceBoundaryError(ValueError):
    """A value cannot cross the recursive evidence-type allowlist."""
    def __init__(self, reason: str, path: str = "$") -> None:
        self.reason = reason; self.path = path
        super().__init__(f"{reason} at {path}")


def _freeze(value: Any, *, max_depth: int = EVIDENCE_DEFAULT_MAX_DEPTH, max_nodes: int = EVIDENCE_DEFAULT_MAX_NODES) -> Any:
    """Freeze ONLY the explicit evidence allowlist; reject/copy everything else.

    Supported immutable output: None, bool, int, finite float, str, bytes,
    Enum value recursively, str-key Mapping, list/tuple, set/frozenset.
    bytearray is explicitly copied to immutable bytes. memoryview, array.array
    and arbitrary/custom objects are rejected rather than passed by reference.
    Cycles, excessive depth and excessive node count are rejected.
    """
    if type(max_depth) is not int or max_depth < 0 or type(max_nodes) is not int or max_nodes <= 0: raise ValueError("invalid evidence limits")
    nodes = 0; active: set[int] = set()

    def visit(v: Any, depth: int, path: str) -> Any:
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes: raise EvidenceBoundaryError("EVIDENCE_NODE_LIMIT", path)
        if depth > max_depth: raise EvidenceBoundaryError("EVIDENCE_DEPTH_LIMIT", path)
        t = type(v)
        if v is None or t is bool or t is int or t is str: return v
        if t is float:
            if not math.isfinite(v): raise EvidenceBoundaryError("EVIDENCE_FLOAT_NOT_FINITE", path)
            return v
        if t is bytes: return v
        if t is bytearray: return bytes(v)
        if isinstance(v, Enum): return visit(v.value, depth + 1, path + ".value")
        if t is dict or t is MappingProxyType or isinstance(v, Mapping):
            oid = id(v)
            if oid in active: raise EvidenceBoundaryError("EVIDENCE_CYCLE", path)
            if len(v) > max_nodes: raise EvidenceBoundaryError("EVIDENCE_NODE_LIMIT", path)
            active.add(oid); out: dict[str, Any] = {}; nd = depth + 1
            try:
                for k, item in v.items():
                    if not isinstance(k, str): raise EvidenceBoundaryError("EVIDENCE_MAPPING_KEY_NOT_STR", path + ".<key>")
                    key = str(k); nodes += 1
                    if nodes > max_nodes: raise EvidenceBoundaryError("EVIDENCE_NODE_LIMIT", path)
                    it = type(item)
                    if item is None or it is bool or it is int or it is str or it is bytes:
                        nodes += 1
                        if nodes > max_nodes: raise EvidenceBoundaryError("EVIDENCE_NODE_LIMIT", path)
                        if nd > max_depth: raise EvidenceBoundaryError("EVIDENCE_DEPTH_LIMIT", f"{path}[{key!r}]")
                        out[key] = item
                    else: out[key] = visit(item, nd, f"{path}[{key!r}]")
                return MappingProxyType(out)
            finally: active.remove(oid)
        if t is list or t is tuple or isinstance(v, (list, tuple)):
            oid = id(v)
            if oid in active: raise EvidenceBoundaryError("EVIDENCE_CYCLE", path)
            if len(v) > max_nodes: raise EvidenceBoundaryError("EVIDENCE_NODE_LIMIT", path)
            active.add(oid); items = []; nd = depth + 1
            try:
                for i, item in enumerate(v):
                    it = type(item)
                    if item is None or it is bool or it is int or it is str or it is bytes:
                        nodes += 1
                        if nodes > max_nodes: raise EvidenceBoundaryError("EVIDENCE_NODE_LIMIT", path)
                        if nd > max_depth: raise EvidenceBoundaryError("EVIDENCE_DEPTH_LIMIT", f"{path}[{i}]")
                        items.append(item)
                    else: items.append(visit(item, nd, f"{path}[{i}]"))
                return tuple(items)
            finally: active.remove(oid)
        if t is set or t is frozenset or isinstance(v, (set, frozenset)):
            oid = id(v)
            if oid in active: raise EvidenceBoundaryError("EVIDENCE_CYCLE", path)
            active.add(oid); items = []; nd = depth + 1
            try:
                for item in v:
                    it = type(item)
                    if item is None or it is bool or it is int or it is str or it is bytes:
                        nodes += 1
                        if nodes > max_nodes: raise EvidenceBoundaryError("EVIDENCE_NODE_LIMIT", path)
                        if nd > max_depth: raise EvidenceBoundaryError("EVIDENCE_DEPTH_LIMIT", path)
                        items.append(item)
                    else: items.append(visit(item, nd, path + "{set}"))
                return frozenset(items)
            finally: active.remove(oid)
        raise EvidenceBoundaryError("EVIDENCE_TYPE_UNSUPPORTED", f"{path}<{t.__name__}>")

    return visit(value, 0, "$")


def _thaw(value: Any) -> Any:
    """Return an independent JSON-safe plain-data copy of already-frozen evidence."""
    if isinstance(value, Enum): return _thaw(value.value)
    if type(value) is bytes:
        return {"$evidence_type": "bytes", "base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, Mapping): return {str(k): _thaw(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)): return [_thaw(v) for v in value]
    if isinstance(value, (list, tuple)): return [_thaw(v) for v in value]
    if value is None or type(value) in (bool, int, str): return value
    if type(value) is float and math.isfinite(value): return value
    raise EvidenceBoundaryError("EVIDENCE_TO_DICT_UNSUPPORTED", f"<{type(value).__name__}>")


def _counters_plain(c: Counters) -> dict[str, Any]:
    return {"X": c.X, "Y": c.Y, "B": c.B, "state": c.state}


class EventClass(str, Enum):
    SUPPLY_SHORTFALL = "SUPPLY_SHORTFALL"
    CONSUMER_LAG = "CONSUMER_LAG"
    PHASE_ONLY = "PHASE_ONLY"
    INDETERMINATE = "INDETERMINATE"
    CORE_FAILURE = "CORE_FAILURE"
    PREBUFFER_TIMEOUT = "PREBUFFER_TIMEOUT"
    INSTRUMENTATION_INVALID = "INSTRUMENTATION_INVALID"


class FinalStatus(str, Enum):
    PASS = "PASS"
    FAIL_SUPPLY = "FAIL_SUPPLY"
    NOT_PASS_CONSUMER = "NOT_PASS_CONSUMER"
    INDETERMINATE = "INDETERMINATE"
    FAIL_CORE = "FAIL_CORE"
    PREBUFFER_TIMEOUT = "PREBUFFER_TIMEOUT"
    INSTRUMENTATION_INVALID = "INSTRUMENTATION_INVALID"
    DISABLED = "DISABLED"


class ClockAuthorizationKind(str, Enum):
    TEST_CONTROLLED = "TEST_CONTROLLED"
    S3_LIMITED = "S3_LIMITED"
    UNAUTHORIZED = "UNAUTHORIZED"


class ClockUse(str, Enum):
    DETERMINISTIC_TEST_ONLY = "S4_DETERMINISTIC_TEST_ONLY"
    S3_LIMITED_VERIFICATION_EVENT_CANDIDATE = "S3_LIMITED_VERIFICATION_EVENT_CANDIDATE_SAME_HOST_AC_CONTROLLED_TRIALS"


@dataclass(frozen=True)
class ClockAuthorization:
    """Explicit kind + allowed-use scope; clock-name equality alone grants nothing."""
    clock_name: str
    kind: ClockAuthorizationKind
    allowed_uses: frozenset[ClockUse]
    authorized: bool = True
    evidence: str = ""
    conditions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ClockAuthorizationKind): raise TypeError("authorization kind must be ClockAuthorizationKind")
        if type(self.authorized) is not bool: raise TypeError("authorized must be strict bool")
        uses = frozenset(self.allowed_uses)
        if any(not isinstance(x, ClockUse) for x in uses): raise TypeError("allowed_uses must contain ClockUse")
        # Normalize caller-owned containers into immutable values on the frozen
        # object. Validating a temporary copy while retaining a mutable original
        # was a S.4.2 confirmed scope-expansion bug.
        object.__setattr__(self, "allowed_uses", uses)
        object.__setattr__(self, "conditions", tuple(self.conditions))
        if not self.authorized:
            if self.kind is not ClockAuthorizationKind.UNAUTHORIZED: raise ValueError("only UNAUTHORIZED kind may be unauthorized")
            return
        if self.kind is ClockAuthorizationKind.TEST_CONTROLLED:
            if uses != frozenset({ClockUse.DETERMINISTIC_TEST_ONLY}): raise ValueError("TEST_CONTROLLED may authorize deterministic tests only; no production/S3 scope")
        elif self.kind is ClockAuthorizationKind.S3_LIMITED:
            if uses != frozenset({ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE}): raise ValueError("S3_LIMITED scope cannot be expanded")
            if self.clock_name != "perf_counter_ns": raise ValueError("S3 limited authorization applies only to perf_counter_ns")
            required = {"same_host_windows_python", "ac_power", "same_power_scheme_observed_state", "controlled_verification_trials_only", "not_production_timebase", "no_os_s3_s0_or_battery_transition_claim"}
            if not required.issubset(set(self.conditions)): raise ValueError("S3 limited authorization conditions missing")
        else: raise ValueError("UNAUTHORIZED kind cannot grant uses")

    def allows(self, use: ClockUse) -> bool:
        return bool(self.authorized and self.kind is not ClockAuthorizationKind.UNAUTHORIZED and use in self.allowed_uses)

    @classmethod
    def test_controlled(cls, clock_name: str) -> "ClockAuthorization":
        return cls(clock_name, ClockAuthorizationKind.TEST_CONTROLLED, frozenset({ClockUse.DETERMINISTIC_TEST_ONLY}), True, "S.4 controlled deterministic test fixture only", ("not_time_perf_counter_authorization", "not_production", "tests_only"))

    @classmethod
    def s3_limited(cls) -> "ClockAuthorization":
        return cls("perf_counter_ns", ClockAuthorizationKind.S3_LIMITED, frozenset({ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE}), True,
                   "Stage S.3 limited authorization; original evidence unchanged", ("same_host_windows_python", "ac_power", "same_power_scheme_observed_state", "controlled_verification_trials_only", "not_production_timebase", "no_os_s3_s0_or_battery_transition_claim"))

    @classmethod
    def unauthorized(cls, clock_name: str) -> "ClockAuthorization":
        return cls(clock_name, ClockAuthorizationKind.UNAUTHORIZED, frozenset(), False, "explicitly unauthorized")


@dataclass(frozen=True)
class Counters:
    """All values are integer byte counters captured under the reader lock."""
    X: int
    Y: int
    B: int
    state: str = "streaming"


@dataclass(frozen=True)
class DemandProbe:
    """One same-lock snapshot+try result and optional following blocking return.

    lock_before..lock_release_boundary_before_exit and try_completed are
    consecutive readings of the SAME candidate clock. The last is sampled
    while the lock is still owned just before the acquisition boundary exits;
    it is not an actual post-release timestamp. scheduled_due_ns is when this
    demand was due.
    A bracketed adapter that cannot perform snapshot+try under one lock must set
    atomic_same_lock=False, race_possible=True: it is never silently accepted.
    """
    seq: int
    scheduled_due_ns: int
    lock_before_ns: int
    lock_acquired_ns: int
    try_completed_ns: int
    # Sampled while this thread still owns the RLock, immediately before
    # leaving the acquisition boundary. This is NOT an actual post-release
    # timestamp; exact Condition release/wakeup boundary is not observable by
    # this verification-only adapter without a production hook.
    lock_release_boundary_before_exit_ns: int
    before: Counters
    after: Counters
    requested_bytes: int
    try_kind: str                 # full | partial | empty | eof | failure | cancelled
    returned_bytes: int | None
    atomic_same_lock: bool = False
    race_possible: bool = False
    consumer_owner_ok: bool = True
    lock_identity: int | None = None
    lock_owned_before: bool = False
    lock_owned_after: bool = False
    pipe_available_bytes: int | None = None
    worker_alive: bool | None = None
    blocking_start_ns: int | None = None
    blocking_end_ns: int | None = None
    block_kind: str | None = None  # bytes | timeout | eof | failure | cancelled
    block_returned_bytes: int = 0
    after_block: Counters | None = None
    block_snapshot_race_possible: bool = False
    # Module-private issuance witness. init=False means public construction and
    # dataclasses.replace() cannot copy it onto a new/tampered value. Only the
    # trusted adapters in this module issue evidence via _issue_demand_probe().
    # This is an internal-component provenance guard, not a cryptographic
    # capability against arbitrary in-process code.
    _mint: Any = field(default=None, init=False, repr=False, compare=False)

    @property
    def attested(self) -> bool:
        # Missing attestation is a rejected public/incomplete object, not an
        # internal exception. Unknown errors from the property itself still
        # propagate (only a missing _mint is defaulted).
        return getattr(self, "_mint", None) is _EVIDENCE_MINT


_EVIDENCE_MINT = object()


def _issue_demand_probe(**fields: Any) -> DemandProbe:
    """Trusted-adapter issuance only (module internal; not a public security API)."""
    probe = DemandProbe(**fields)
    object.__setattr__(probe, "_mint", _EVIDENCE_MINT)
    return probe


def _probe_structure_error(p: DemandProbe) -> tuple[str, str] | None:
    """Validate every Probe field BEFORE payload construction/serialization.

    Returns (field, reason) for input-boundary type/structure violations.
    It intentionally performs only explicit type/value inspections: unknown
    internal bugs are not caught or converted here.
    """
    try:
        if type(p.seq) is not int: return "seq", "PROBE_FIELD_INVALID"
        for name in ("scheduled_due_ns", "lock_before_ns", "lock_acquired_ns", "try_completed_ns", "lock_release_boundary_before_exit_ns"):
            v = getattr(p, name)
            if type(v) is not int or v < 0: return name, "INVALID_TIMESTAMP_TYPE_OR_NEGATIVE"
        for cname in ("before", "after"):
            c = getattr(p, cname)
            if type(c) is not Counters: return cname, "PROBE_FIELD_INVALID_COUNTERS"
            for f in ("X", "Y", "B"):
                if type(getattr(c, f)) is not int: return f"{cname}.{f}", "PROBE_FIELD_INVALID_COUNTERS"
            if type(c.state) is not str or c.state not in _COUNTER_STATES: return f"{cname}.state", "PROBE_FIELD_INVALID_COUNTER_STATE"
        if type(p.requested_bytes) is not int: return "requested_bytes", "PROBE_FIELD_INVALID"
        if type(p.try_kind) is not str or p.try_kind not in _PROBE_TRY_KINDS: return "try_kind", "PROBE_FIELD_INVALID_ENUM"
        if p.returned_bytes is not None and type(p.returned_bytes) is not int: return "returned_bytes", "PROBE_FIELD_INVALID"
        for name in ("atomic_same_lock", "race_possible", "consumer_owner_ok", "lock_owned_before", "lock_owned_after", "block_snapshot_race_possible"):
            if type(getattr(p, name)) is not bool: return name, "PROBE_FIELD_INVALID_BOOL"
        if p.lock_identity is not None and type(p.lock_identity) is not int: return "lock_identity", "PROBE_FIELD_INVALID"
        if p.pipe_available_bytes is not None and (type(p.pipe_available_bytes) is not int or p.pipe_available_bytes < 0): return "pipe_available_bytes", "PROBE_FIELD_INVALID"
        if p.worker_alive is not None and type(p.worker_alive) is not bool: return "worker_alive", "PROBE_FIELD_INVALID_BOOL"
        for name in ("blocking_start_ns", "blocking_end_ns"):
            v = getattr(p, name)
            if v is not None and (type(v) is not int or v < 0): return name, "PROBE_FIELD_INVALID"
        if p.block_kind is not None and (type(p.block_kind) is not str or p.block_kind not in _PROBE_BLOCK_KINDS): return "block_kind", "PROBE_FIELD_INVALID_ENUM"
        if type(p.block_returned_bytes) is not int: return "block_returned_bytes", "PROBE_FIELD_INVALID"
        if p.after_block is not None:
            c = p.after_block
            if type(c) is not Counters: return "after_block", "PROBE_FIELD_INVALID_COUNTERS"
            for f in ("X", "Y", "B"):
                if type(getattr(c, f)) is not int: return f"after_block.{f}", "PROBE_FIELD_INVALID_COUNTERS"
            if type(c.state) is not str or c.state not in _COUNTER_STATES: return "after_block.state", "PROBE_FIELD_INVALID_COUNTER_STATE"
    except AttributeError:
        return "<missing>", "PROBE_FIELD_INVALID"
    return None


@dataclass(frozen=True)
class Finding:
    classification: EventClass
    subtype: str
    start_ns: int | None = None
    end_ns: int | None = None
    duration_ns: int | None = None
    requested_bytes: int | None = None
    returned_bytes: int | None = None
    gap_bytes: int | None = None
    peak_gap_bytes: int | None = None
    timeout: bool = False
    affects_verdict: bool = True
    seq: int | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "details", _freeze(self.details))


@dataclass(frozen=True)
class VerificationResult:
    final_status: FinalStatus
    passed: bool
    findings: tuple[Finding, ...]
    advisories: tuple[str, ...]
    instrumentation_errors: tuple[str, ...]
    ring_events: tuple[Any, ...]
    ring_capacity: int
    ring_dropped: int
    legacy: Any
    authorization: Any
    telemetry_enabled: bool

    def by_class(self, classification: EventClass) -> list[Finding]:
        return [f for f in self.findings if f.classification is classification]

    def to_dict(self) -> dict[str, Any]:
        return {"final_status": self.final_status.value, "passed": self.passed,
                "findings": [{"classification": f.classification.value, "subtype": f.subtype, "start_ns": f.start_ns, "end_ns": f.end_ns, "duration_ns": f.duration_ns, "requested_bytes": f.requested_bytes, "returned_bytes": f.returned_bytes, "gap_bytes": f.gap_bytes, "peak_gap_bytes": f.peak_gap_bytes, "timeout": f.timeout, "affects_verdict": f.affects_verdict, "seq": f.seq, "details": _thaw(f.details)} for f in self.findings],
                "advisories": list(self.advisories), "instrumentation_errors": list(self.instrumentation_errors), "ring_events": _thaw(self.ring_events), "ring_capacity": self.ring_capacity, "ring_dropped": self.ring_dropped, "legacy": _thaw(self.legacy), "authorization": _thaw(self.authorization), "telemetry_enabled": self.telemetry_enabled}


class FixedEventRing:
    """Fixed-capacity event ring. Any eviction sets overflow and invalidates a run."""
    def __init__(self, capacity: int, *, max_depth: int = EVIDENCE_DEFAULT_MAX_DEPTH, max_nodes: int = EVIDENCE_DEFAULT_MAX_NODES) -> None:
        if type(capacity) is not int or capacity <= 0: raise ValueError("ring capacity must be positive int")
        self.capacity = capacity; self._max_depth = max_depth; self._max_nodes = max_nodes; self._items: deque[Any] = deque(maxlen=capacity); self.dropped = 0; self.overflowed = False; self.last_key: tuple[int, int] | None = None; self._sealed = False

    @property
    def sealed(self) -> bool:
        return self._sealed

    def seal(self) -> None:
        self._sealed = True

    def append(self, event: dict[str, Any]) -> None:
        if self._sealed: raise RuntimeError("event ring sealed")
        # Freeze is fallible input validation. Commit capacity counters/items
        # only after it succeeds, so a rejected event cannot pollute statistics.
        frozen = _freeze(event, max_depth=self._max_depth, max_nodes=self._max_nodes)
        if len(self._items) == self.capacity:
            self.overflowed = True; self.dropped += 1
        self._items.append(frozen)

    def snapshot(self) -> list[Any]:
        return list(self._items)


class RTUnderrunV2Verifier:
    def __init__(self, *, expected_bytes: int, prebuffer_target_bytes: int = 96_000, clock: Callable[[], int] = time.perf_counter_ns, clock_name: str = "perf_counter_ns",
                 authorization: ClockAuthorization | None = None, required_use: ClockUse = ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE,
                 telemetry_enabled: bool = False, ring_capacity: int = 16_384, prebuffer_timeout_ns: int = 30_000_000_000, expected_lock_identity: int | None = None,
                 evidence_max_depth: int = EVIDENCE_DEFAULT_MAX_DEPTH, evidence_max_nodes: int = EVIDENCE_DEFAULT_MAX_NODES) -> None:
        if type(expected_bytes) is not int or expected_bytes <= 0 or expected_bytes % 4: raise ValueError("expected_bytes must be positive multiple of 4")
        if type(prebuffer_target_bytes) is not int or prebuffer_target_bytes <= 0 or prebuffer_target_bytes % 4: raise ValueError("prebuffer_target must be positive multiple of 4")
        self.expected_bytes = expected_bytes; self.prebuffer_target_bytes = prebuffer_target_bytes; self.effective_prebuffer_target = min(expected_bytes, prebuffer_target_bytes)
        self.clock = clock; self.clock_name = clock_name; self.authorization = authorization; self.required_use = required_use; self.telemetry_enabled = telemetry_enabled; self.prebuffer_timeout_ns = int(prebuffer_timeout_ns)
        if type(evidence_max_depth) is not int or evidence_max_depth < 0 or type(evidence_max_nodes) is not int or evidence_max_nodes <= 0: raise ValueError("invalid evidence limits")
        self.evidence_max_depth = evidence_max_depth; self.evidence_max_nodes = evidence_max_nodes
        self._ring = FixedEventRing(ring_capacity, max_depth=evidence_max_depth, max_nodes=evidence_max_nodes); self._findings: list[Finding] = []; self._advisories: list[str] = []; self._instrumentation_errors: list[str] = []
        self._last_seq = 0; self._last_monotonic_ns: int | None = None; self._started = False; self._playing = False; self._finished = False
        self._t_play_ns: int | None = None; self._b0 = 0; self._t_prebuffer_start_ns: int | None = None; self._last_state: Counters | None = None
        self._open_supply: dict[str, Any] | None = None; self._next_event = 0; self._clock_failed = False; self._legacy: Any = None; self._pending_inflight = False; self._lock_identity: int | None = expected_lock_identity; self._final_result: VerificationResult | None = None; self._finishing = False
        if expected_lock_identity is not None and (type(expected_lock_identity) is not int or expected_lock_identity <= 0): raise ValueError("expected_lock_identity must be positive int")
        if telemetry_enabled: self._check_authorization()

    def _check_authorization(self) -> bool:
        a = self.authorization
        if a is None: self._invalidate("CLOCK_UNVALIDATED"); return False
        if not isinstance(a, ClockAuthorization) or not a.authorized or a.kind is ClockAuthorizationKind.UNAUTHORIZED:
            self._invalidate("CLOCK_UNVALIDATED"); return False
        if a.clock_name != self.clock_name: self._invalidate("CLOCK_NAME_MISMATCH"); return False
        if not a.allows(self.required_use): self._invalidate("CLOCK_SCOPE_NOT_AUTHORIZED"); return False
        if a.kind is ClockAuthorizationKind.S3_LIMITED and self.clock is not time.perf_counter_ns: self._invalidate("CLOCK_KIND_MISMATCH"); return False
        if a.kind is ClockAuthorizationKind.TEST_CONTROLLED and self.clock is time.perf_counter_ns: self._invalidate("CLOCK_KIND_MISMATCH"); return False
        return True

    def _invalidate(self, reason: str) -> None:
        if reason not in self._instrumentation_errors: self._instrumentation_errors.append(reason)

    def _record(self, kind: str, payload: dict[str, Any]) -> bool:
        if not self.telemetry_enabled: return True
        try:
            self._ring.append({"kind": kind, **payload})
        except EvidenceBoundaryError:
            # Evidence serialization is an input-boundary failure: keep it as a
            # deterministic instrumentation error. Unknown internal exceptions
            # (RuntimeError/bugs/etc.) deliberately propagate unchanged.
            self._invalidate(f"EVIDENCE_EVENT_SERIALIZATION_INVALID:{kind}")
            return False
        if self._ring.overflowed: self._invalidate("RING_OVERFLOW_EVENT_DROPPED")
        return True

    def ring_snapshot(self) -> tuple[Any, ...]:
        """Read-only external view; internal ring itself is private and may be sealed."""
        return tuple(self._ring.snapshot())

    def _read_clock(self) -> int | None:
        try:
            v = self.clock()
        except BaseException:
            self._invalidate("CLOCK_EXCEPTION"); self._clock_failed = True; return None
        if type(v) is not int or v < 0:
            self._invalidate("CLOCK_TYPE_OR_NEGATIVE"); return None
        if self._last_monotonic_ns is not None and v < self._last_monotonic_ns:
            self._invalidate("CLOCK_BACKWARD")
        self._last_monotonic_ns = v if self._last_monotonic_ns is None else max(v, self._last_monotonic_ns)
        return v

    def begin_prebuffer(self, t0_ns: int | None = None) -> int | None:
        if not self.telemetry_enabled: return None
        if self._finished: raise RuntimeError("epoch finished")
        if self._started: raise RuntimeError("epoch already started")
        self._check_authorization()
        t = self._read_clock() if t0_ns is None else int(t0_ns)
        self._started = True; self._t_prebuffer_start_ns = t; self._record("prebuffer_begin", {"t_ns": t, "target_bytes": self.effective_prebuffer_target})
        return t

    def prebuffer_sample(self, t_ns: int, buffered_bytes: int) -> bool:
        if not self.telemetry_enabled: return False
        if self._finished: raise RuntimeError("epoch finished")
        self._record("prebuffer_sample", {"t_ns": t_ns, "buffered_bytes": buffered_bytes})
        if buffered_bytes >= self.effective_prebuffer_target:
            self._playing = True; self._t_play_ns = t_ns; self._b0 = 0
            self._record("play_start", {"t_ns": t_ns, "buffered_bytes": buffered_bytes})
            return True
        if self._t_prebuffer_start_ns is not None and t_ns - self._t_prebuffer_start_ns >= self.prebuffer_timeout_ns:
            self._findings.append(Finding(EventClass.PREBUFFER_TIMEOUT, "PREBUFFER_TIMEOUT", self._t_prebuffer_start_ns, t_ns, t_ns - self._t_prebuffer_start_ns, details={"buffered_bytes": buffered_bytes, "effective_target_bytes": self.effective_prebuffer_target}))
        return False

    def start_play(self, t_play_ns: int, *, buffered_bytes: int) -> None:
        """Controlled-test convenience; production consumers should use prebuffer_sample."""
        if not self.telemetry_enabled: return
        if self._finished: raise RuntimeError("epoch finished")
        self._check_authorization()
        if buffered_bytes < self.effective_prebuffer_target: raise ValueError("prebuffer target not reached")
        self._started = True; self._playing = True; self._t_play_ns = t_play_ns; self._b0 = 0; self._last_monotonic_ns = t_play_ns; self._record("play_start", {"t_ns": t_play_ns, "buffered_bytes": buffered_bytes})

    def _planned(self, t_ns: int) -> int:
        if self._t_play_ns is None: raise RuntimeError("not playing")
        return min(self.expected_bytes, self._b0 + max(0, t_ns - self._t_play_ns) * RATE // 1_000_000_000)

    @staticmethod
    def _valid_counters(c: Counters) -> bool:
        return all(type(v) is int and v >= 0 for v in (c.X, c.Y, c.B)) and c.Y == c.X + c.B

    def _open_supply_event(self, p: DemandProbe, gap: int, q: int) -> None:
        self._next_event += 1
        attribution = "INDETERMINATE_ATTRIBUTION"
        if p.pipe_available_bytes is not None and p.pipe_available_bytes >= gap: attribution = "DELIVERY_SHORTFALL_READER"
        elif p.pipe_available_bytes == 0 and p.worker_alive is True: attribution = "UPSTREAM_SUPPLY_SHORTFALL_AT_PARENT_BOUNDARY"
        self._open_supply = {"id": self._next_event, "seq": p.seq, "start_ns": p.lock_acquired_ns, "requested_bytes": p.requested_bytes, "returned_bytes": q, "gap_bytes": gap, "peak_gap_bytes": gap, "pipe_available_bytes": p.pipe_available_bytes, "worker_alive": p.worker_alive, "attribution": attribution, "initial_kind": p.try_kind}

    def _finish_supply_event(self, end_ns: int, returned: int, *, timeout: bool = False, block_kind: str | None = None, attribution: str | None = None) -> None:
        o = self._open_supply
        if o is None: return
        gap_end = max(0, o["requested_bytes"] - returned)
        self._findings.append(Finding(EventClass.SUPPLY_SHORTFALL, o["attribution"] if attribution is None else attribution, o["start_ns"], end_ns, max(0, end_ns - o["start_ns"]), requested_bytes=o["requested_bytes"],
                                      returned_bytes=returned, gap_bytes=gap_end, peak_gap_bytes=max(o["peak_gap_bytes"], gap_end), timeout=timeout, seq=o["seq"],
                                      details={"event_id": o["id"], "initial_try_kind": o["initial_kind"], "initial_gap_bytes": o["gap_bytes"], "block_kind": block_kind, "pipe_available_bytes": o["pipe_available_bytes"], "worker_alive": o["worker_alive"]}))
        self._open_supply = None

    def observe(self, p: DemandProbe) -> None:
        """Process one demand event. Disabled telemetry deliberately does nothing."""
        if not self.telemetry_enabled: return
        if self._finished: raise RuntimeError("epoch finished")
        if type(p) is not DemandProbe or not p.attested:
            self._invalidate("EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED")
            # No attribute of the untrusted Probe is read/serialized here.
            # The rejection summary contains only fixed module-owned literals.
            self._record("unattested_demand_rejected", {"reason": "missing, invalid, or replaced module-private adapter mint"})
            return
        # Validate the complete field structure before reading nested counters,
        # building a payload, appending to the ring, or mutating sequence state.
        structure_error = _probe_structure_error(p)
        if structure_error is not None:
            field, reason = structure_error
            self._invalidate(f"PROBE_FIELD_INVALID:{field}")
            self._record("invalid_demand_rejected", {"seq": p.seq if type(p.seq) is int else None, "field": field, "reason": reason})
            return
        if not self._record("demand_probe", {"seq": p.seq, "scheduled_due_ns": p.scheduled_due_ns, "lock_before_ns": p.lock_before_ns, "lock_acquired_ns": p.lock_acquired_ns, "try_completed_ns": p.try_completed_ns,
                                      "lock_release_boundary_before_exit_ns": p.lock_release_boundary_before_exit_ns, "before": _counters_plain(p.before), "after": _counters_plain(p.after), "requested_bytes": p.requested_bytes, "try_kind": p.try_kind, "returned_bytes": p.returned_bytes,
                                      "atomic_same_lock": p.atomic_same_lock, "race_possible": p.race_possible, "consumer_owner_ok": p.consumer_owner_ok, "pipe_available_bytes": p.pipe_available_bytes, "worker_alive": p.worker_alive,
                                      "blocking_start_ns": p.blocking_start_ns, "blocking_end_ns": p.blocking_end_ns, "block_kind": p.block_kind, "block_returned_bytes": p.block_returned_bytes, "after_block": None if p.after_block is None else _counters_plain(p.after_block)}): return
        if self._instrumentation_errors: return
        # Structural and clock validation happens before any semantic use.
        times = (p.scheduled_due_ns, p.lock_before_ns, p.lock_acquired_ns, p.try_completed_ns, p.lock_release_boundary_before_exit_ns)
        if any(type(x) is not int for x in times) or any(x < 0 for x in times): self._invalidate("INVALID_TIMESTAMP_TYPE_OR_NEGATIVE"); return
        if not (p.scheduled_due_ns <= p.lock_before_ns <= p.lock_acquired_ns <= p.try_completed_ns <= p.lock_release_boundary_before_exit_ns): self._invalidate("EVENT_ORDER_OR_CLOCK_NON_MONOTONIC"); return
        if self._last_monotonic_ns is not None and p.lock_before_ns < self._last_monotonic_ns: self._invalidate("CLOCK_BACKWARD"); return
        self._last_monotonic_ns = p.lock_release_boundary_before_exit_ns
        if p.seq != self._last_seq + 1: self._invalidate("EVENT_SEQUENCE_GAP_OR_OUT_OF_ORDER"); return
        self._last_seq = p.seq
        if not p.atomic_same_lock or p.race_possible or not p.consumer_owner_ok: self._invalidate("SNAPSHOT_TRY_NOT_ATOMIC_OR_RACE_OR_WRONG_OWNER"); return
        if type(p.lock_identity) is not int or p.lock_identity <= 0 or not p.lock_owned_before or not p.lock_owned_after: self._invalidate("LOCK_OWNERSHIP_EVIDENCE_MISSING"); return
        if self._lock_identity is None: self._lock_identity = p.lock_identity
        elif p.lock_identity != self._lock_identity: self._invalidate("LOCK_IDENTITY_CHANGED_WRONG_LOCK"); return
        if not self._valid_counters(p.before) or not self._valid_counters(p.after): self._invalidate("SNAPSHOT_COUNTER_INCONSISTENT"); return
        if p.after.Y != p.before.Y or p.after.X < p.before.X or p.after.B != p.after.Y - p.after.X: self._invalidate("SNAPSHOT_TRANSITION_INCONSISTENT"); return
        q = 0 if p.returned_bytes is None else p.returned_bytes
        if type(p.requested_bytes) is not int or p.requested_bytes <= 0 or p.requested_bytes % 4: self._invalidate("INVALID_DEMAND_BYTES"); return
        expected_after_x = p.before.X + (q if p.try_kind in ("full", "partial") else 0)
        valid_shape = (p.try_kind == "full" and q == p.requested_bytes) or (p.try_kind == "partial" and 0 < q < p.requested_bytes) or (p.try_kind == "empty" and q == 0) or (p.try_kind in ("eof", "failure", "cancelled") and q == 0)
        if not valid_shape or type(q) is not int or p.after.X != expected_after_x: self._invalidate("TRY_RESULT_OR_COUNTER_TRANSITION_INVALID"); return
        before, after = p.before, p.after
        # Persist the latest coherent native counters even when this probe
        # produces a semantic finding rather than a plain full-success path.
        self._last_state = after
        p_lo = self._planned(p.lock_before_ns); p_hi = self._planned(p.lock_release_boundary_before_exit_ns); p_try = self._planned(p.try_completed_ns)
        # Demand must have been due when the locked operation began.
        if p.requested_bytes > p_lo - before.X: self._invalidate("REQUESTED_BYTES_EXCEED_DUE"); return

        if p.try_kind in ("failure", "cancelled") or after.state in ("failed", "cancelled"):
            self._findings.append(Finding(EventClass.CORE_FAILURE, "TRY_" + p.try_kind.upper(), p.lock_acquired_ns, p.try_completed_ns, p.try_completed_ns - p.lock_acquired_ns, seq=p.seq)); return
        if p.try_kind == "eof":
            if before.X < self.expected_bytes: self._findings.append(Finding(EventClass.CORE_FAILURE, "EARLY_EOF", p.try_completed_ns, p.try_completed_ns, 0, seq=p.seq, details={"consumed": before.X, "expected": self.expected_bytes}))
            elif self._open_supply is not None: self._finish_supply_event(p.try_completed_ns, q, block_kind="eof")
            return

        gap = p.requested_bytes - q
        short = p.try_kind in ("empty", "partial")
        late_at_start = p.scheduled_due_ns < p.lock_acquired_ns
        if short:
            if p.try_kind == "partial":
                if self._open_supply is None: self._open_supply_event(p, gap, q)
                else:
                    self._open_supply["peak_gap_bytes"] = max(self._open_supply["peak_gap_bytes"], gap)
                # Immediate partial bytes are already a complete observation: no waiting is required to retain it.
                self._finish_supply_event(p.try_completed_ns, q, block_kind="partial_immediate")
                return
            # Empty must have an explicitly recorded blocking continuation, or stay open for later finalization.
            if p.blocking_start_ns is None:
                if self._open_supply is None: self._open_supply_event(p, gap, q)
                else:
                    self._open_supply["peak_gap_bytes"] = max(self._open_supply["peak_gap_bytes"], gap)
                return
            if type(p.blocking_start_ns) is not int or type(p.blocking_end_ns) is not int or p.blocking_start_ns < p.try_completed_ns or p.blocking_end_ns < p.blocking_start_ns:
                self._invalidate("BLOCKING_BRACKET_INVALID"); return
            if p.blocking_end_ns < p.lock_release_boundary_before_exit_ns: self._invalidate("BLOCKING_END_BEFORE_TRY_RELEASE"); return
            # Unified blocking-terminal evidence gate. This runs for bytes,
            # timeout, failure, cancelled and eof BEFORE opening/extending any
            # supply classification or executing a block_kind branch.
            ab = p.after_block
            if ab is None: self._invalidate("BLOCK_AFTER_BLOCK_MISSING"); return
            if not self._valid_counters(ab): self._invalidate("BLOCK_SNAPSHOT_COUNTERS_INCONSISTENT"); return
            if ab.X != after.X + p.block_returned_bytes: self._invalidate("BLOCK_SNAPSHOT_X_INCREMENT_INCONSISTENT"); return
            if ab.Y < after.Y: self._invalidate("BLOCK_SNAPSHOT_Y_DECREASED"); return
            if p.block_snapshot_race_possible is not False: self._invalidate("BLOCK_SNAPSHOT_RACE_POSSIBLE"); return
            if p.block_kind == "bytes":
                if ab.state not in ("streaming", "source_eof"): self._invalidate("BLOCK_TERMINAL_STATE_INCONSISTENT"); return
            elif p.block_kind == "timeout":
                if ab.state not in ("streaming", "source_eof"): self._invalidate("BLOCK_TERMINAL_STATE_INCONSISTENT"); return
            elif p.block_kind == "failure":
                if ab.state != "failed": self._invalidate("BLOCK_TERMINAL_STATE_INCONSISTENT"); return
            elif p.block_kind == "cancelled":
                if ab.state != "cancelled": self._invalidate("BLOCK_TERMINAL_STATE_INCONSISTENT"); return
            elif p.block_kind == "eof":
                if ab.state != "completed": self._invalidate("BLOCK_TERMINAL_STATE_INCONSISTENT"); return
            else:
                self._invalidate("BLOCK_KIND_INVALID"); return
            # block_returned_bytes semantics must also be valid BEFORE the
            # supply episode is opened/updated. A structurally valid Probe with
            # e.g. bytes/br=0 or timeout/br=4 must not leave a pending finding.
            br = p.block_returned_bytes
            if p.block_kind == "bytes":
                # read_chunk(max_bytes=requested) can never return more than
                # requested_bytes; reject an otherwise counter-coherent Probe.
                if type(br) is not int or br <= 0 or br > p.requested_bytes: self._invalidate("BLOCK_RETURN_BYTES_INVALID"); return
            elif p.block_kind == "timeout":
                if br != 0: self._invalidate("TIMEOUT_RETURNED_BYTES"); return
            elif br != 0:
                self._invalidate("BLOCK_TERMINAL_RETURNED_BYTES_INVALID"); return
            # Only fully validated snapshots/return amounts may feed supply/core classification.
            if self._open_supply is None: self._open_supply_event(p, gap, q)
            else:
                self._open_supply["peak_gap_bytes"] = max(self._open_supply["peak_gap_bytes"], gap)
            self._last_monotonic_ns = max(self._last_monotonic_ns or 0, p.blocking_end_ns)
            self._last_state = ab
            if p.block_kind == "bytes":
                self._finish_supply_event(p.blocking_end_ns, q + br, block_kind="bytes")
                return
            if p.block_kind == "timeout":
                self._finish_supply_event(p.blocking_end_ns, q, timeout=True, block_kind="timeout"); return
            if p.block_kind in ("failure", "cancelled"):
                self._finish_supply_event(p.blocking_end_ns, q, block_kind=p.block_kind)
                self._findings.append(Finding(EventClass.CORE_FAILURE, "BLOCK_" + p.block_kind.upper(), p.blocking_start_ns, p.blocking_end_ns, p.blocking_end_ns - p.blocking_start_ns, seq=p.seq)); return
            if p.block_kind == "eof":
                self._finish_supply_event(p.blocking_end_ns, q, block_kind="eof")
                if after.X < self.expected_bytes: self._findings.append(Finding(EventClass.CORE_FAILURE, "EARLY_EOF_DURING_BLOCK", p.blocking_end_ns, p.blocking_end_ns, 0, seq=p.seq))
                return
            self._invalidate("BLOCK_KIND_INVALID"); return

        # Full requested bytes were returned. Close any empty-wait episode at this recovery.
        if self._open_supply is not None:
            self._finish_supply_event(p.try_completed_ns, q, block_kind="later_full")
        # Classify parent readiness with the coherent lock bracket.
        g_lo = max(p_lo - before.Y, 0); g_hi = max(p_hi - before.Y, 0)
        if g_lo > 0:
            # Enough bytes for this chunk were buffered, but cumulative delivered Y is behind plan.
            # This is consumer backlog/backpressure unless an earlier shortfall already captured supply.
            self._findings.append(Finding(EventClass.CONSUMER_LAG, "BACKPRESSURE_INDUCED" if late_at_start else "CONSUMER_BACKLOG", p.scheduled_due_ns, p.try_completed_ns, p.try_completed_ns - p.scheduled_due_ns, p.requested_bytes, q, 0, 0, False, seq=p.seq,
                                          details={"G_at_lock_before": g_lo, "buffer_before": before.B, "consumer_late_ns": max(0, p.lock_acquired_ns - p.scheduled_due_ns)})); return
        if g_hi > 0:
            self._findings.append(Finding(EventClass.INDETERMINATE, "G_CLOCK_PHASE_AMBIGUOUS", p.lock_before_ns, p.lock_release_boundary_before_exit_ns, p.lock_release_boundary_before_exit_ns - p.lock_before_ns, p.requested_bytes, q, q, 0, seq=p.seq,
                                          details={"G_lo_bytes": g_lo, "G_hi_bytes": g_hi, "P_lo": p_lo, "P_hi": p_hi, "Y_snapshot": before.Y})); return
        # Parent delivered at least P_hi (G definitely zero). Any missing progress is consumer-side.
        if after.X < p_hi or late_at_start:
            transient = not late_at_start and after.X < p_hi and p_hi - after.X <= max(4, self.expected_bytes - after.X)
            subtype = "INFLIGHT_CATCHUP" if transient else "WAKE_OR_SERVICE_LATE"
            if transient: self._pending_inflight = True
            self._findings.append(Finding(EventClass.CONSUMER_LAG, subtype, p.scheduled_due_ns if late_at_start else p.lock_before_ns, p.try_completed_ns, max(0, p.try_completed_ns - (p.scheduled_due_ns if late_at_start else p.lock_before_ns)),
                                          p.requested_bytes, q, max(0, p_hi - after.X), max(0, p_hi - after.X), False, not transient, seq=p.seq,
                                          details={"C_after_bracket_hi_bytes": max(0, p_hi - after.X), "G_definite_zero": True, "try_duration_ns": p.try_completed_ns - p.lock_acquired_ns, "consumer_late_ns": max(0, p.lock_acquired_ns - p.scheduled_due_ns)}))
        else:
            # A following fully-ready operation whose coherent X reached P_hi
            # resolves an earlier in-flight consumer transient.
            self._pending_inflight = False

    def note_buffered_jitter(self, start_ns: int, end_ns: int) -> None:
        """Advisory only: caller observed upstream pause absorbed by already-delivered credit."""
        if not self.telemetry_enabled: return
        if self._finished: raise RuntimeError("epoch finished")
        if self._last_state is None or self._t_play_ns is None: self._advisories.append("BUFFERED_PRODUCER_JITTER_OBSERVED"); return
        p_end = self._planned(end_ns); p_before = self._planned(start_ns)
        # Only advisory when parent delivered Y already covered planned throughout this interval.
        if self._last_state.Y >= p_end and self._last_state.X >= p_before:
            self._advisories.append("BUFFERED_PRODUCER_JITTER_ABSORBED")
        else: self._invalidate("JITTER_ADVISORY_NOT_BUFFERED")

    def note_core_failure(self, outcome: str, *, t_ns: int) -> None:
        if not self.telemetry_enabled: return
        if self._finished: raise RuntimeError("epoch finished")
        self._findings.append(Finding(EventClass.CORE_FAILURE, outcome, t_ns, t_ns, 0)); self._finished = True

    def finish(self, *, core_outcome: str | None = None, legacy: Mapping[str, Any] | None = None, consumed_bytes: int | None = None) -> VerificationResult:
        if self._final_result is not None: return self._final_result
        if self._finishing: raise RuntimeError("finish already in progress")
        if core_outcome is not None and type(core_outcome) is not str: raise TypeError("core_outcome must be str or None")
        if legacy is not None and not isinstance(legacy, Mapping): raise EvidenceBoundaryError("EVIDENCE_LEGACY_NOT_MAPPING")
        if consumed_bytes is not None and (type(consumed_bytes) is not int or consumed_bytes < 0): raise ValueError("consumed_bytes must be nonnegative int or None")
        self._finishing = True
        try:
            # -------- validate/freeze every external input BEFORE any commit --------
            legacy_clean = None if legacy is None else _freeze(legacy, max_depth=self.evidence_max_depth, max_nodes=self.evidence_max_nodes)
            auth_clean = None if self.authorization is None else _freeze(asdict(self.authorization), max_depth=self.evidence_max_depth, max_nodes=self.evidence_max_nodes)
            if not self.telemetry_enabled:
                result = VerificationResult(FinalStatus.DISABLED, False, (), (), (), (), self._ring.capacity, self._ring.dropped, legacy_clean, auth_clean, False)
                self._ring.seal(); self._final_result = result; self._finished = True
                return result
            findings = list(self._findings); advisories = list(self._advisories); errors = list(self._instrumentation_errors)
            def invalid(reason: str) -> None:
                if reason not in errors: errors.append(reason)
            if self._ring.overflowed: invalid("RING_OVERFLOW_EVENT_DROPPED")
            if self._open_supply is not None:
                o = self._open_supply
                findings.append(Finding(EventClass.SUPPLY_SHORTFALL, o["attribution"] + "_PENDING_AT_FINISH", o["start_ns"], None, None, o["requested_bytes"], o["returned_bytes"], o["gap_bytes"], o["peak_gap_bytes"], False, seq=o["seq"], details={"event_id": o["id"], "initial_try_kind": o["initial_kind"], "block_kind": None}))
            if self._pending_inflight:
                findings.append(Finding(EventClass.CONSUMER_LAG, "UNRESOLVED_INFLIGHT_CONSUMER_LAG", affects_verdict=True, details={"resolution": "no later fully-ready coherent observation caught X up to P_hi"}))
            if self._t_play_ns is None and not any(f.classification is EventClass.PREBUFFER_TIMEOUT for f in findings) and not (legacy_clean and legacy_clean.get("positive") and not legacy_clean.get("raw_available", False)):
                if core_outcome not in ("completed",): invalid("NO_PLAY_START_OR_TERMINAL_EVIDENCE")
            x = consumed_bytes if consumed_bytes is not None else (self._last_state.X if self._last_state is not None else None)
            if core_outcome == "completed":
                if x is None or x < self.expected_bytes: findings.append(Finding(EventClass.CORE_FAILURE, "COMPLETED_BUT_UNDERCONSUMED", seq=None))
            elif core_outcome not in (None, "completed"):
                findings.append(Finding(EventClass.CORE_FAILURE, "CORE_" + core_outcome.upper()))
            if legacy_clean:
                if legacy_clean.get("positive") and not legacy_clean.get("raw_available", False):
                    findings.append(Finding(EventClass.INDETERMINATE, "LEGACY_AMBIGUOUS_RAW_MISSING", affects_verdict=True, details={"legacy_preserved": dict(legacy_clean)}))
                elif legacy_clean.get("positive") and legacy_clean.get("post_return_only"):
                    findings.append(Finding(EventClass.PHASE_ONLY, "LEGACY_POST_RETURN_COARSE_TICK", affects_verdict=False, details={"legacy_preserved": dict(legacy_clean)}))
            if errors: status = FinalStatus.INSTRUMENTATION_INVALID
            elif any(f.classification is EventClass.PREBUFFER_TIMEOUT for f in findings): status = FinalStatus.PREBUFFER_TIMEOUT
            elif any(f.classification is EventClass.CORE_FAILURE for f in findings): status = FinalStatus.FAIL_CORE
            elif any(f.classification is EventClass.SUPPLY_SHORTFALL for f in findings): status = FinalStatus.FAIL_SUPPLY
            elif any(f.classification is EventClass.CONSUMER_LAG and f.affects_verdict for f in findings): status = FinalStatus.NOT_PASS_CONSUMER
            elif any(f.classification is EventClass.INDETERMINATE and f.affects_verdict for f in findings): status = FinalStatus.INDETERMINATE
            elif core_outcome == "completed" and (x is None or x < self.expected_bytes): status = FinalStatus.FAIL_CORE
            else: status = FinalStatus.PASS
            # Construct the complete immutable result before publishing any terminal state.
            result = VerificationResult(status, status is FinalStatus.PASS, tuple(findings), tuple(advisories), tuple(errors), tuple(self._ring.snapshot()), self._ring.capacity, self._ring.dropped,
                                        legacy_clean, auth_clean, True)
            # -------- transaction commit: pure assignments, no fallible input work after this point --------
            self._findings = findings; self._advisories = advisories; self._instrumentation_errors = errors
            self._legacy = legacy_clean; self._open_supply = None
            self._ring.seal(); self._final_result = result; self._finished = True
            return result
        finally:
            self._finishing = False


def probe_from_atomic_memory(seq: int, clock: Callable[[], int], stream: "ControlledMemoryStream", *, scheduled_due_ns: int, requested_bytes: int, force_try: str | None = None,
                             pipe_available_bytes: int | None = None, worker_alive: bool | None = None, block_wait_ns: int = 0, block_kind: str | None = None, block_bytes: int | None = None,
                             block_deliver_bytes: int | None = None) -> DemandProbe:
    """Small deterministic in-memory reader adapter used by S.4 tests.

    It acquires stream._lock (a real threading.RLock) and records actual
    ownership before/after snapshot and try inside that one lock interval.
    atomic_same_lock is derived from those checks, never a fixture constant.
    No probe/helper thread calls try; a concurrent producer uses deliver() on
    the same lock and cannot interleave a before/try/after interval.
    """
    return stream._probe(seq, clock, scheduled_due_ns=scheduled_due_ns, requested_bytes=requested_bytes, force_try=force_try, pipe_available_bytes=pipe_available_bytes, worker_alive=worker_alive, block_wait_ns=block_wait_ns, block_kind=block_kind, block_bytes=block_bytes, block_deliver_bytes=block_deliver_bytes)


class ReadOnlyProductionReaderContractAdapter:
    """S.4.1 verification-only adapter for the real production PCMChunkReader + fake handle.

    Must be called by the one consumer thread that owns the reader. It never
    starts a probe thread and never starts an MLT worker/pipe. The handle's
    existing Condition RLock is acquired once; before snapshot, reentrant
    try_read_chunk, and after snapshot all occur inside that same ownership
    interval. Producer updates must also take handle._cv (the contract fixture
    deliver() does), otherwise this is not a valid atomic usage.
    """
    def __init__(self, handle: Any, clock: Callable[[], int]) -> None:
        self.handle = handle; self.reader = handle.reader; self.cv = handle._cv; self.clock = clock
        if getattr(self.reader, "_handle", None) is not handle: raise ValueError("reader does not belong to handle")
        if getattr(self.cv, "_lock", None) is None or not hasattr(self.cv, "_is_owned"): raise ValueError("handle Condition RLock evidence unavailable")

    def _snapshot_locked(self) -> Counters:
        h = self.handle; return Counters(int(h._consumed), int(h._delivered), len(h._buffer), str(getattr(h._state, "value", h._state)))

    def probe(self, seq: int, *, scheduled_due_ns: int, requested_bytes: int, pipe_available_bytes: int | None = None, worker_alive: bool | None = None) -> DemandProbe:
        if type(requested_bytes) is not int or requested_bytes <= 0 or requested_bytes % 4: raise ValueError("requested_bytes must be positive multiple of 4")
        lock_before = self.clock()
        with self.cv:
            obtained = bool(self.cv._is_owned()); lock_acquired = self.clock(); before = self._snapshot_locked(); returned = None; kind = "empty"; declared: int | None = None
            try:
                result = self.reader.try_read_chunk(max_bytes=requested_bytes)
                if result is None: kind = "empty"; declared = None
                elif isinstance(result, bytes) and len(result) == 0: kind = "eof"; declared = 0
                elif isinstance(result, bytes):
                    declared = len(result); kind = "full" if declared == requested_bytes else "partial"
                else: raise TypeError("production try_read_chunk returned neither bytes nor None")
            except BaseException as exc:
                name = type(exc).__name__
                if name == "PCMStreamFailure": kind = "failure"; declared = 0
                elif name == "PCMStreamCancelled": kind = "cancelled"; declared = 0
                else: raise
            after = self._snapshot_locked(); try_completed = self.clock(); owned_after = bool(self.cv._is_owned()); release_boundary_before_exit = self.clock()
        owned_after_release = bool(self.cv._is_owned()); atomic = bool(obtained and owned_after and not owned_after_release)
        return _issue_demand_probe(seq=seq, scheduled_due_ns=scheduled_due_ns, lock_before_ns=lock_before, lock_acquired_ns=lock_acquired, try_completed_ns=try_completed, lock_release_boundary_before_exit_ns=release_boundary_before_exit,
                           before=before, after=after, requested_bytes=requested_bytes, try_kind=kind, returned_bytes=declared, atomic_same_lock=atomic, race_possible=not atomic, consumer_owner_ok=obtained,
                           lock_identity=id(self.cv), lock_owned_before=obtained, lock_owned_after=owned_after, pipe_available_bytes=pipe_available_bytes, worker_alive=worker_alive)


@dataclass(frozen=True)
class NonBlockingReadResult:
    """G1 actual bytes plus the evidence from the same real nonblocking try."""
    data: bytes | None
    probe: DemandProbe


class NonBlockingProductionReaderAdapter:
    """S.5/G1 verification-only reader that returns the bytes it consumed.

    This is the nonblocking smoke-test adapter, not a blocking-read acceptance
    implementation. It uses the real PCMStreamHandle's existing Condition RLock
    and only public try_read_chunk for the read. before snapshot, actual
    nonblocking try, and after snapshot happen while that RLock is continuously
    owned by this one consumer thread. The verifier must be called by the caller
    AFTER try_read returns and releases the Condition lock.
    """

    def __init__(self, handle: Any, clock: Callable[[], int]) -> None:
        self.handle = handle; self.reader = handle.reader; self.cv = handle._cv; self.clock = clock
        if getattr(self.reader, "_handle", None) is not handle: raise ValueError("reader does not belong to handle")
        if getattr(self.cv, "_lock", None) is None or not hasattr(self.cv, "_is_owned"): raise ValueError("handle Condition RLock evidence unavailable")

    def _snapshot_locked(self) -> Counters:
        h = self.handle; return Counters(int(h._consumed), int(h._delivered), len(h._buffer), str(getattr(h._state, "value", h._state)))

    def try_read(self, seq: int, *, scheduled_due_ns: int, requested_bytes: int) -> NonBlockingReadResult:
        if type(requested_bytes) is not int or requested_bytes <= 0 or requested_bytes % 4: raise ValueError("requested_bytes must be positive multiple of 4")
        h = self.handle; tid = threading.get_ident()
        lock_before = self.clock()
        with self.cv:
            obtained = bool(self.cv._is_owned()); owner_before = h._consumer_owner
            lock_acquired = self.clock(); before = self._snapshot_locked()
            data: bytes | None = None; kind = "empty"; declared: int | None = None
            try:
                result = self.reader.try_read_chunk(max_bytes=requested_bytes)
                if result is None: data = None; kind = "empty"; declared = None
                elif type(result) is bytes and len(result) == 0: data = result; kind = "eof"; declared = 0
                elif type(result) is bytes:
                    data = result; declared = len(result); kind = "full" if declared == requested_bytes else "partial"
                else: raise TypeError("production try_read_chunk returned neither bytes nor None")
            except BaseException as exc:
                name = type(exc).__name__
                if name == "PCMStreamFailure": data = None; kind = "failure"; declared = 0
                elif name == "PCMStreamCancelled": data = None; kind = "cancelled"; declared = 0
                else: raise
            after = self._snapshot_locked(); owner_after = h._consumer_owner
            try_completed = self.clock(); owned_after = bool(self.cv._is_owned()); release_boundary_before_exit = self.clock()
        owned_after_release = bool(self.cv._is_owned())
        atomic = bool(obtained and owned_after and not owned_after_release)
        owner_ok = bool(atomic and owner_before in (None, tid) and owner_after == tid)
        probe = _issue_demand_probe(seq=seq, scheduled_due_ns=scheduled_due_ns, lock_before_ns=lock_before, lock_acquired_ns=lock_acquired, try_completed_ns=try_completed, lock_release_boundary_before_exit_ns=release_boundary_before_exit,
                                    before=before, after=after, requested_bytes=requested_bytes, try_kind=kind, returned_bytes=declared, atomic_same_lock=atomic, race_possible=not atomic, consumer_owner_ok=owner_ok,
                                    lock_identity=id(self.cv), lock_owned_before=obtained, lock_owned_after=owned_after)
        return NonBlockingReadResult(data=data, probe=probe)


@dataclass(frozen=True)
class BlockingReadResult:
    """G2 actual data plus complete initial-try/blocking-continuation evidence."""
    data: bytes | None
    probe: DemandProbe
    used_blocking_continuation: bool
    call_return_ns: int


class BlockingProductionReaderAdapter:
    """S.5/G2 verification-only blocking read adapter on the real handle.

    Initial snapshot+try occur under the real Condition RLock. Only when that
    try returns None/empty do we exit that lock, call the real public
    reader.read_chunk(timeout=...) in the same consumer thread (its internal
    Condition.wait is allowed to release/reacquire the lock), then reacquire
    the same lock for after_block. The whole blocking interval is NOT atomic.
    blocking_start/end are public API boundary samples, never claimed to be
    exact Condition.wait release/wakeup timestamps.
    """

    def __init__(self, handle: Any, clock: Callable[[], int]) -> None:
        self.handle = handle; self.reader = handle.reader; self.cv = handle._cv; self.clock = clock
        self.nonblocking = NonBlockingProductionReaderAdapter(handle, clock)

    def read_chunk(self, seq: int, *, scheduled_due_ns: int, requested_bytes: int, timeout: float | None = None) -> BlockingReadResult:
        immediate = self.nonblocking.try_read(seq, scheduled_due_ns=scheduled_due_ns, requested_bytes=requested_bytes)
        p = immediate.probe
        if p.try_kind != "empty":
            return BlockingReadResult(data=immediate.data, probe=p, used_blocking_continuation=False, call_return_ns=self.clock())
        # Initial try was an atomic empty observation while owning the real RLock.
        # It is intentionally not observed separately: one demand is represented
        # by one complete Probe with its blocking continuation.
        tid = threading.get_ident(); blocking_start = self.clock()
        data: bytes | None = None; block_kind = ""; block_returned = 0
        try:
            actual = self.reader.read_chunk(max_bytes=requested_bytes, timeout=timeout)
            if type(actual) is not bytes: raise TypeError("production read_chunk returned neither bytes nor None")
            data = actual
            if len(actual) == 0: block_kind = "eof"; block_returned = 0
            else: block_kind = "bytes"; block_returned = len(actual)
        except BaseException as exc:
            name = type(exc).__name__
            if name == "PCMStreamTimeout": data = None; block_kind = "timeout"; block_returned = 0
            elif name == "PCMStreamFailure": data = None; block_kind = "failure"; block_returned = 0
            elif name == "PCMStreamCancelled": data = None; block_kind = "cancelled"; block_returned = 0
            else: raise
        # Public read_chunk returned/raised before this sample (it is not a wait-internal timestamp).
        blocking_end = self.clock()
        # Reacquire the same real lock for a coherent after_block counter snapshot.
        with self.cv:
            after_block_obtained = bool(self.cv._is_owned())
            after_block = self.nonblocking._snapshot_locked()
            after_block_owned = bool(self.cv._is_owned()); owner_after_block = self.handle._consumer_owner
        after_block_owned_after_exit = bool(self.cv._is_owned())
        constraints_ok = bool(
            after_block.X == p.after.X + block_returned
            and after_block.Y >= p.after.Y
            and after_block.Y == after_block.X + after_block.B
        )
        owner_ok = bool(owner_after_block == tid and after_block_obtained and after_block_owned and not after_block_owned_after_exit and id(self.cv) == p.lock_identity)
        snapshot_race_possible = not bool(constraints_ok and owner_ok)
        probe = _issue_demand_probe(
            seq=p.seq, scheduled_due_ns=p.scheduled_due_ns, lock_before_ns=p.lock_before_ns, lock_acquired_ns=p.lock_acquired_ns, try_completed_ns=p.try_completed_ns,
            lock_release_boundary_before_exit_ns=p.lock_release_boundary_before_exit_ns, before=p.before, after=p.after, requested_bytes=p.requested_bytes,
            try_kind="empty", returned_bytes=p.returned_bytes, atomic_same_lock=p.atomic_same_lock, race_possible=p.race_possible, consumer_owner_ok=bool(p.consumer_owner_ok and owner_ok),
            lock_identity=p.lock_identity, lock_owned_before=p.lock_owned_before, lock_owned_after=p.lock_owned_after,
            blocking_start_ns=blocking_start, blocking_end_ns=blocking_end, block_kind=block_kind, block_returned_bytes=block_returned,
            after_block=after_block, block_snapshot_race_possible=snapshot_race_possible,
        )
        return BlockingReadResult(data=data, probe=probe, used_blocking_continuation=True, call_return_ns=self.clock())


class ConditionWaitObserver:
    """Verification-only counter of Python-level Condition.wait calls.

    Installs a delegating wrapper on the real Condition INSTANCE only for a
    short G2 verification run, then restores the class method. It never changes
    production source or the wait timeout/return semantics. It records only
    calls from the selected consumer thread while ``record()`` is active.
    These are diagnostic Python wrapper boundary samples, not precise OS
    release/wakeup timestamps and not verifier DemandProbe event timestamps.
    """

    def __init__(self, condition: Any, clock: Callable[[], int]) -> None:
        self.condition = condition; self.clock = clock; self.wait_entered = threading.Event()
        self._had_instance_wait = "wait" in vars(condition); self._old_instance_wait = vars(condition).get("wait")
        self._original_wait = condition.wait
        self._state_lock = threading.Lock(); self._recording = False; self._target_ident: int | None = None; self.calls: list[dict[str, Any]] = []

        def tracked_wait(timeout: float | None = None):
            ident = threading.get_ident()
            with self._state_lock:
                active = self._recording and ident == self._target_ident
                call = None
                if active:
                    entered = self.clock()
                    call = {"thread_id": ident, "timeout": timeout, "entered_ns": entered, "returned_ns": None, "duration_ns": None}
                    self.calls.append(call); self.wait_entered.set()
            try:
                return self._original_wait(timeout)
            finally:
                if active:
                    returned = self.clock()
                    with self._state_lock:
                        call["returned_ns"] = returned; call["duration_ns"] = returned - call["entered_ns"]

        self._tracked_wait = tracked_wait
        condition.wait = tracked_wait

    def __enter__(self) -> "ConditionWaitObserver":
        with self._state_lock:
            self.calls = []; self._target_ident = threading.get_ident(); self._recording = True; self.wait_entered.clear()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        with self._state_lock:
            self._recording = False; self._target_ident = None

    @property
    def count(self) -> int:
        with self._state_lock: return len(self.calls)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._state_lock: return [dict(x) for x in self.calls]

    def restore(self) -> None:
        with self._state_lock: self._recording = False; self._target_ident = None
        if self._had_instance_wait: self.condition.wait = self._old_instance_wait
        else: del self.condition.wait


class ControlledMemoryStream:
    """Memory-only counters with a real RLock shared by producer/snapshot/try."""
    def __init__(self, *, expected_bytes: int, x: int = 0, y: int = 0, state: str = "streaming") -> None:
        if type(expected_bytes) is not int or expected_bytes <= 0 or expected_bytes % 4: raise ValueError("expected_bytes invalid")
        if any(type(v) is not int or v < 0 for v in (x, y)) or x > y or y > expected_bytes: raise ValueError("invalid initial counters")
        self.expected_bytes = expected_bytes; self._x = x; self._y = y; self.state = state; self._lock = threading.RLock()
    @property
    def X(self) -> int:
        with self._lock: return self._x
    @property
    def Y(self) -> int:
        with self._lock: return self._y
    @property
    def B(self) -> int:
        with self._lock: return self._y - self._x
    @property
    def lock_identity(self) -> int: return id(self._lock)
    def deliver(self, nbytes: int) -> None:
        with self._lock:
            if type(nbytes) is not int or nbytes < 0 or self._y + nbytes > self.expected_bytes: raise ValueError("invalid delivery")
            if self.state != "streaming": raise ValueError("delivery only in streaming state")
            self._y += nbytes
    def snapshot(self) -> Counters:
        with self._lock: return self._counters_locked()
    def consume_direct(self, nbytes: int) -> None:
        """Only for memory-only overhead baseline; still uses the same real RLock."""
        with self._lock:
            if type(nbytes) is not int or nbytes <= 0 or nbytes % 4 or nbytes > self._y - self._x: raise ValueError("invalid direct memory consumption")
            self._x += nbytes
    def _counters_locked(self) -> Counters: return Counters(self._x, self._y, self._y - self._x, self.state)
    def _probe(self, seq: int, clock: Callable[[], int], *, scheduled_due_ns: int, requested_bytes: int, force_try: str | None, pipe_available_bytes: int | None, worker_alive: bool | None, block_wait_ns: int, block_kind: str | None, block_bytes: int | None, block_deliver_bytes: int | None) -> DemandProbe:
        lock_before = clock()
        with self._lock:
            obtained = bool(self._lock._is_owned()); lock_acquired = clock(); before = self._counters_locked(); q = 0; kind = force_try
            if kind is None:
                if before.B >= requested_bytes: kind = "full"; q = requested_bytes
                elif before.B > 0: kind = "partial"; q = before.B
                else: kind = "empty"; q = 0
            elif kind == "full": q = requested_bytes
            elif kind == "partial": q = requested_bytes // 2
            if kind in ("full", "partial"):
                if q > before.B: raise ValueError("not enough memory-buffer bytes for requested try result")
                self._x += q
            after = self._counters_locked(); try_completed = clock(); released_owned = bool(self._lock._is_owned()); release_boundary_before_exit = clock()
        owned_after_release = bool(self._lock._is_owned())
        atomic = bool(obtained and released_owned and not owned_after_release and self.lock_identity == id(self._lock))
        block_start = block_end = None; aft_block = None; br = 0
        if kind == "empty" and block_kind is not None:
            block_start = release_boundary_before_exit
            if block_kind == "bytes":
                br = int(block_bytes if block_bytes is not None else requested_bytes)
                delivered = int(block_deliver_bytes if block_deliver_bytes is not None else br)
                if br <= 0 or delivered < 0: raise ValueError("invalid block delivery")
                self.deliver(delivered)
                with self._lock:
                    if br > self._y - self._x: raise ValueError("invalid block bytes")
                    self._x += br; aft_block = self._counters_locked()
            elif block_kind == "timeout":
                with self._lock: aft_block = self._counters_locked()
            elif block_kind in ("failure", "cancelled", "eof"):
                with self._lock:
                    self.state = {"failure": "failed", "cancelled": "cancelled", "eof": "completed"}[block_kind]
                    aft_block = self._counters_locked()
            block_end = block_start + int(block_wait_ns)
            if aft_block is None:
                with self._lock: aft_block = self._counters_locked()
            if hasattr(clock, "advance_to"): clock.advance_to(block_end)
        return _issue_demand_probe(seq=seq, scheduled_due_ns=scheduled_due_ns, lock_before_ns=lock_before, lock_acquired_ns=lock_acquired, try_completed_ns=try_completed, lock_release_boundary_before_exit_ns=release_boundary_before_exit,
                           before=before, after=after, requested_bytes=requested_bytes, try_kind=kind, returned_bytes=q, atomic_same_lock=atomic, race_possible=not atomic, consumer_owner_ok=obtained,
                           lock_identity=self.lock_identity, lock_owned_before=obtained, lock_owned_after=released_owned, pipe_available_bytes=pipe_available_bytes, worker_alive=worker_alive,
                           blocking_start_ns=block_start, blocking_end_ns=block_end, block_kind=block_kind, block_returned_bytes=br, after_block=aft_block)
