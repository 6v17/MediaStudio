"""Stage S.4 deterministic T01-T20 acceptance for verification-only RT-UNDERRUN-v2.

All producers/readers/clocks are controlled in-memory objects. No MLT/PCM Worker,
real-time playback, legacy P0 result or production module is used or changed.
"""
from __future__ import annotations

from dataclasses import fields, replace
from array import array
import copy
import sys
import threading
import time
import json
import base64
from types import SimpleNamespace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from underrun_v2 import (  # noqa: E402
    ClockAuthorization, ClockAuthorizationKind, ClockUse, ControlledMemoryStream, Counters, DemandProbe, EventClass, FinalStatus,
    EvidenceBoundaryError, EVIDENCE_DEFAULT_MAX_DEPTH, EVIDENCE_DEFAULT_MAX_NODES, FixedEventRing, ReadOnlyProductionReaderContractAdapter, RTUnderrunV2Verifier, probe_from_atomic_memory,
)
import underrun_v2 as underrun_v2_module  # noqa: E402
from mediastudio.engines.mlt.pcm_stream import PCMChunkReader, PCMStreamCancelled, PCMStreamConfig, PCMStreamConsumerOwnershipError, PCMStreamFailure, PCMStreamState  # noqa: E402

TBASE = 1_000_000_000
PERIOD = 100_000_000      # 100ms => 19,200 bytes
AUTH = ClockAuthorization.test_controlled("controlled_perf_counter_ns")


class ControlledClock:
    def __init__(self, ns: int = TBASE) -> None: self.ns = int(ns)
    def __call__(self) -> int: return self.ns
    def advance(self, ns: int) -> None: self.ns += int(ns)
    def advance_to(self, ns: int) -> None:
        if ns < self.ns: raise ValueError("controlled clock cannot go backward")
        self.ns = int(ns)


def _verifier(expected: int = 96_000, *, authorization: ClockAuthorization | None = AUTH, enabled: bool = True, capacity: int = 4096, timeout_ns: int = 30_000_000_000, expected_lock_identity: int | None = None) -> RTUnderrunV2Verifier:
    return RTUnderrunV2Verifier(expected_bytes=expected, prebuffer_target_bytes=96_000, clock=lambda: TBASE, clock_name="controlled_perf_counter_ns", authorization=authorization, required_use=ClockUse.DETERMINISTIC_TEST_ONLY, telemetry_enabled=enabled, ring_capacity=capacity, prebuffer_timeout_ns=timeout_ns, expected_lock_identity=expected_lock_identity)


def _probe(clock: ControlledClock, stream: ControlledMemoryStream, seq: int, *, due: int, d: int, **kw) -> DemandProbe:
    return probe_from_atomic_memory(seq, clock, stream, scheduled_due_ns=due, requested_bytes=d, **kw)


def _internal_fault_reseal(probe: DemandProbe, **changes) -> DemandProbe:
    """Test-only simulation of an internally faulty trusted adapter.

    Normal public replace() deliberately drops the issuance witness. These
    tests need a minted-but-inconsistent probe to exercise downstream validators.
    """
    assert probe.attested
    tampered = replace(probe, **changes)
    assert not tampered.attested
    object.__setattr__(tampered, "_mint", probe._mint)
    return tampered


class _AdvanceOnCallClock(ControlledClock):
    """Authentic adapter clock that advances during the atomic interval."""
    def __init__(self, ns: int, call_number: int, delta_ns: int) -> None:
        super().__init__(ns); self.call_number = call_number; self.delta_ns = delta_ns; self.calls = 0
    def __call__(self) -> int:
        self.calls += 1
        if self.calls == self.call_number: self.ns += self.delta_ns
        return self.ns


def _complete_initial_buffer(v: RTUnderrunV2Verifier, clock: ControlledClock, stream: ControlledMemoryStream, *, expected: int = 96_000, tplay: int = TBASE, seq_start: int = 1, start_tick: int = 1) -> int:
    """Consume an initial healthy buffer at 100ms/19200-byte due ticks; no new delivery needed."""
    seq = seq_start
    for i in range(start_tick, expected // 19_200 + 1):
        t = tplay + i * PERIOD; clock.advance_to(t); x = stream.X
        d = min(expected, (t - tplay) * 192_000 // 1_000_000_000) - x
        assert d > 0 and d % 4 == 0
        v.observe(_probe(clock, stream, seq, due=t, d=d)); seq += 1
    return seq


def _empty_after_credit(v: RTUnderrunV2Verifier, clock: ControlledClock, stream: ControlledMemoryStream) -> tuple[int, int]:
    seq = _complete_initial_buffer(v, clock, stream)
    t = TBASE + 600_000_000; clock.advance_to(t); assert stream.X == 96_000 and stream.B == 0
    return seq, t


def test_t01_normal_prebuffer_ready_full_consumption_passes_with_no_findings():
    clock = ControlledClock(TBASE - 100_000_000); v = _verifier(); stream = ControlledMemoryStream(expected_bytes=96_000, y=96_000)
    v.begin_prebuffer(clock()); clock.advance_to(TBASE); assert v.prebuffer_sample(clock(), 96_000)
    _complete_initial_buffer(v, clock, stream)
    r = v.finish(core_outcome="completed")
    assert r.final_status is FinalStatus.PASS and r.passed and not r.findings and not r.instrumentation_errors
    assert stream.X == 96_000 and stream.Y == 96_000 and stream.B == 0 and r.ring_events[-1]["try_kind"] == "full"


def test_t02_data_always_ready_but_legacy_read_crosses_coarse_tick_is_phase_only_and_keeps_legacy():
    clock = ControlledClock(TBASE); v = _verifier(); stream = ControlledMemoryStream(expected_bytes=96_000, y=96_000)
    v.start_play(TBASE, buffered_bytes=96_000); _complete_initial_buffer(v, clock, stream)
    legacy = {"legacy_p0_positive": True, "positive": True, "post_return_only": True, "raw_available": True, "legacy_deficit_bytes": 2880}
    r = v.finish(core_outcome="completed", legacy=legacy)
    assert r.final_status is FinalStatus.PASS and r.passed
    assert not r.by_class(EventClass.SUPPLY_SHORTFALL) and not r.by_class(EventClass.INDETERMINATE)
    ph = r.by_class(EventClass.PHASE_ONLY); assert len(ph) == 1 and not ph[0].affects_verdict
    assert ph[0].subtype == "LEGACY_POST_RETURN_COARSE_TICK" and ph[0].details["legacy_preserved"] == legacy
    assert r.legacy == legacy and any(e["kind"] == "demand_probe" for e in r.ring_events)


def test_t03_real_short_supply_pause_empty_then_500us_success_retains_episode():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=96_000)
    v.start_play(TBASE, buffered_bytes=96_000); seq, t = _empty_after_credit(v, clock, stream)
    p = _probe(clock, stream, seq, due=t, d=19_200, block_kind="bytes", block_wait_ns=500_000, block_bytes=19_200, block_deliver_bytes=19_200, pipe_available_bytes=0, worker_alive=True)
    v.observe(p); assert p.try_kind == "empty" and p.blocking_end_ns - p.lock_acquired_ns == 500_000
    # Resume remaining planned bytes. Delivery is after (not before) the recorded empty observation.
    t_end = TBASE + 1_000_000_000; clock.advance_to(t_end); stream.deliver(192_000 - stream.Y); assert stream.B == 192_000 - stream.X
    v.observe(_probe(clock, stream, seq + 1, due=t_end, d=192_000 - stream.X, worker_alive=True)); r = v.finish(core_outcome="completed")
    assert r.final_status is FinalStatus.FAIL_SUPPLY and not r.passed
    s = r.by_class(EventClass.SUPPLY_SHORTFALL); assert len(s) == 1
    e = s[0]; assert e.start_ns == p.lock_acquired_ns and e.end_ns == p.blocking_end_ns and e.duration_ns == 500_000
    assert e.requested_bytes == 19_200 and e.returned_bytes == 19_200 and e.gap_bytes == 0 and e.peak_gap_bytes == 19_200 and not e.timeout
    assert e.subtype == "UPSTREAM_SUPPLY_SHORTFALL_AT_PARENT_BOUNDARY" and stream.X == 192_000


def test_t04_producer_jitter_fully_absorbed_by_buffer_is_advisory_not_supply_or_consumer_failure():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=140_000)
    v.start_play(TBASE, buffered_bytes=140_000)
    for i in range(1, 6):
        t = TBASE + i * PERIOD; clock.advance_to(t); v.observe(_probe(clock, stream, i, due=t, d=19_200))
    assert stream.X == 96_000 and stream.B == 44_000
    v.note_buffered_jitter(TBASE + PERIOD, TBASE + 5 * PERIOD)
    stream.deliver(52_000)
    for i in range(6, 11):
        t = TBASE + i * PERIOD; clock.advance_to(t); v.observe(_probe(clock, stream, i, due=t, d=19_200))
    r = v.finish(core_outcome="completed")
    assert r.final_status is FinalStatus.PASS and r.passed and not r.findings and not r.instrumentation_errors
    assert r.advisories == ("BUFFERED_PRODUCER_JITTER_ABSORBED",) and stream.X == stream.Y == 192_000


def test_t05_consumer_wakes_20ms_late_with_data_already_in_buffer_is_consumer_lag_not_supply():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=192_000)
    v.start_play(TBASE, buffered_bytes=192_000); due = TBASE + PERIOD; clock.advance_to(due + 20_000_000)
    p = _probe(clock, stream, 1, due=due, d=23_040); v.observe(p)
    # Catch up all remaining ready bytes on time so the final status isolates the recorded consumer lag.
    t = TBASE + 1_000_000_000; clock.advance_to(t); v.observe(_probe(clock, stream, 2, due=t, d=192_000 - stream.X)); r = v.finish(core_outcome="completed")
    assert r.final_status is FinalStatus.NOT_PASS_CONSUMER and not r.passed and not r.by_class(EventClass.SUPPLY_SHORTFALL)
    c = r.by_class(EventClass.CONSUMER_LAG); assert len(c) == 1
    e = c[0]; assert e.subtype == "WAKE_OR_SERVICE_LATE" and e.affects_verdict and not e.timeout
    assert e.start_ns == due and e.end_ns == due + 20_000_000 and e.duration_ns == 20_000_000 and e.returned_bytes == e.requested_bytes == 23_040 and e.gap_bytes == 0


def test_t06_consumer_absence_fills_target_and_backpressures_producer_is_consumer_lag_induced_not_mlt():
    clock = ControlledClock(); v = _verifier(expected=480_000); stream = ControlledMemoryStream(expected_bytes=480_000, y=384_000)
    v.start_play(TBASE, buffered_bytes=384_000); due = TBASE + PERIOD; t = TBASE + 2_500_000_000; clock.advance_to(t)
    p = _probe(clock, stream, 1, due=due, d=32_768); v.observe(p)
    r = v.finish()
    assert r.final_status is FinalStatus.NOT_PASS_CONSUMER and not r.passed and not any(f.classification is EventClass.SUPPLY_SHORTFALL for f in r.findings)
    c = r.by_class(EventClass.CONSUMER_LAG); assert len(c) == 1 and c[0].subtype == "BACKPRESSURE_INDUCED" and c[0].affects_verdict
    assert c[0].start_ns == due and c[0].end_ns == t and c[0].duration_ns == t - due and c[0].returned_bytes == c[0].requested_bytes == 32_768 and c[0].gap_bytes == 0
    assert c[0].details["G_at_lock_before"] == 96_000 and c[0].details["buffer_before"] == 384_000 and stream.B == 384_000 - 32_768


def test_t07_empty_then_success_after_300us_even_if_only_partial_bytes_returned_remains_supply_shortfall():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=96_000)
    v.start_play(TBASE, buffered_bytes=96_000); seq, t = _empty_after_credit(v, clock, stream)
    p = _probe(clock, stream, seq, due=t, d=19_200, block_kind="bytes", block_wait_ns=300_000, block_bytes=4_800, block_deliver_bytes=4_800, pipe_available_bytes=0, worker_alive=True)
    v.observe(p); r = v.finish()
    assert r.final_status is FinalStatus.FAIL_SUPPLY and not r.passed
    e = r.by_class(EventClass.SUPPLY_SHORTFALL)[0]
    assert e.start_ns == p.lock_acquired_ns and e.end_ns == p.blocking_end_ns and e.duration_ns == 300_000 and not e.timeout
    assert e.requested_bytes == 19_200 and e.returned_bytes == 4_800 and e.gap_bytes == 14_400 and e.peak_gap_bytes == 19_200
    assert p.try_kind == "empty" and p.block_kind == "bytes" and stream.X == 100_800 and stream.Y == 100_800 and stream.B == 0


def test_t08_partial_demand_preserves_immediate_gap_without_waiting_or_minimum_duration():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, x=80_000, y=88_000)
    v.start_play(TBASE, buffered_bytes=96_000); t = TBASE + 500_000_000; clock.advance_to(t); p = _probe(clock, stream, 1, due=t, d=16_000)
    assert p.try_kind == "partial" and p.returned_bytes == 8_000 and p.blocking_start_ns is None
    v.observe(p); r = v.finish()
    assert r.final_status is FinalStatus.FAIL_SUPPLY and not r.passed
    e = r.by_class(EventClass.SUPPLY_SHORTFALL)[0]
    assert e.start_ns == e.end_ns == p.lock_acquired_ns == p.try_completed_ns and e.duration_ns == 0
    assert e.requested_bytes == 16_000 and e.returned_bytes == 8_000 and e.gap_bytes == e.peak_gap_bytes == 8_000 and not e.timeout
    assert e.details["block_kind"] == "partial_immediate" and stream.B == 0


def test_t09_ready_full_is_not_supply_shortfall():
    clock = ControlledClock(); v = _verifier(expected=96_000); stream = ControlledMemoryStream(expected_bytes=96_000, y=96_000); v.start_play(TBASE, buffered_bytes=96_000)
    t = TBASE + PERIOD; clock.advance_to(t); p = _probe(clock, stream, 1, due=t, d=19_200); v.observe(p)
    assert p.try_kind == "full" and p.returned_bytes == 19_200
    _complete_initial_buffer(v, clock, stream, seq_start=2, start_tick=2)
    r = v.finish(core_outcome="completed")
    assert r.final_status is FinalStatus.PASS and not r.findings and r.by_class(EventClass.SUPPLY_SHORTFALL) == []


def test_t10_real_timeout_with_no_data_is_evidence_inside_confirmed_shortfall_from_empty_not_its_start():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=96_000); v.start_play(TBASE, buffered_bytes=96_000)
    seq, t = _empty_after_credit(v, clock, stream); p = _probe(clock, stream, seq, due=t, d=19_200, block_kind="timeout", block_wait_ns=100_000_000)
    v.observe(p); r = v.finish(); e = r.by_class(EventClass.SUPPLY_SHORTFALL)[0]
    assert r.final_status is FinalStatus.FAIL_SUPPLY and e.timeout and e.start_ns == p.lock_acquired_ns == t and e.end_ns == t + 100_000_000 and e.duration_ns == 100_000_000
    assert e.requested_bytes == 19_200 and e.returned_bytes == 0 and e.gap_bytes == e.peak_gap_bytes == 19_200 and e.details["block_kind"] == "timeout" and stream.X == 96_000


def test_t11_normal_expected_cap_and_tail_are_not_starvation():
    clock = ControlledClock(); v = _verifier(); stream = ControlledMemoryStream(expected_bytes=96_000, y=96_000); v.start_play(TBASE, buffered_bytes=96_000)
    _complete_initial_buffer(v, clock, stream); r = v.finish(core_outcome="completed")
    assert stream.X == stream.Y == 96_000 and clock() == TBASE + 500_000_000 and r.final_status is FinalStatus.PASS
    assert not r.findings and not r.by_class(EventClass.SUPPLY_SHORTFALL) and not r.instrumentation_errors


def test_t12_early_eof_is_core_failure_not_supply_starvation_label():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, x=96_000, y=96_000); v.start_play(TBASE, buffered_bytes=96_000)
    t = TBASE + 600_000_000; v.note_core_failure("EARLY_EOF", t_ns=t); r = v.finish(consumed_bytes=96_000)
    assert r.final_status is FinalStatus.FAIL_CORE and not r.passed and not r.by_class(EventClass.SUPPLY_SHORTFALL)
    e = r.by_class(EventClass.CORE_FAILURE); assert len(e) == 1 and e[0].subtype == "EARLY_EOF" and e[0].start_ns == e[0].end_ns == t and e[0].duration_ns == 0


def test_t13_prebuffer_timeout_is_startup_failure_not_post_play_starvation():
    clock = ControlledClock(TBASE); v = _verifier(expected=192_000, timeout_ns=100_000_000); v.begin_prebuffer(clock()); assert not v.prebuffer_sample(TBASE + 50_000_000, 48_000); assert not v.prebuffer_sample(TBASE + 100_000_000, 48_000)
    r = v.finish(); assert r.final_status is FinalStatus.PREBUFFER_TIMEOUT and not r.passed and not r.by_class(EventClass.SUPPLY_SHORTFALL) and not r.by_class(EventClass.CONSUMER_LAG)
    e = r.by_class(EventClass.PREBUFFER_TIMEOUT)[0]; assert e.start_ns == TBASE and e.end_ns == TBASE + 100_000_000 and e.duration_ns == 100_000_000 and e.details["buffered_bytes"] == 48_000


def test_t14_planned_y_bracket_ambiguity_is_indeterminate_not_pass_or_false_shortfall():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=96_000); v.start_play(TBASE, buffered_bytes=96_000)
    t = TBASE + 500_000_000; clock.advance_to(t); stepping = _AdvanceOnCallClock(t, 3, 16_000_000); p = _probe(stepping, stream, 1, due=t, d=96_000)
    assert p.before.Y == 96_000 and p.try_kind == "full"; v.observe(p); r = v.finish()
    assert r.final_status is FinalStatus.INDETERMINATE and not r.passed and not r.by_class(EventClass.SUPPLY_SHORTFALL)
    e = r.by_class(EventClass.INDETERMINATE)[0]; assert e.subtype == "G_CLOCK_PHASE_AMBIGUOUS" and e.affects_verdict
    assert e.start_ns == t and e.end_ns == t + 16_000_000 and e.duration_ns == 16_000_000 and e.details["G_lo_bytes"] == 0 and e.details["G_hi_bytes"] == 3_072 and e.details["Y_snapshot"] == 96_000


def test_t15a_missing_or_unauthorized_clock_gate_is_instrumentation_invalid():
    v = _verifier(authorization=None); v.start_play(TBASE, buffered_bytes=96_000); r = v.finish(core_outcome="completed", consumed_bytes=96_000)
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and r.findings == () and "CLOCK_UNVALIDATED" in r.instrumentation_errors


def test_t15b_backward_candidate_clock_never_falls_back_to_coarse_or_passes():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=192_000); v.start_play(TBASE, buffered_bytes=192_000)
    t = TBASE + 200_000_000; clock.advance_to(t); v.observe(_probe(clock, stream, 1, due=t, d=38_400)); clock.ns = t - 50_000_000  # inject a deliberately broken candidate clock
    p = _probe(clock, stream, 2, due=clock(), d=4); v.observe(p); r = v.finish()
    assert p.seq == 2 and r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and "CLOCK_BACKWARD" in r.instrumentation_errors
    assert "EVENT_ORDER_OR_CLOCK_NON_MONOTONIC" in r.instrumentation_errors or "CLOCK_BACKWARD" in r.instrumentation_errors


def _empty_with_pipe(v, clock, stream, *, qpipe, alive):
    seq, t = _empty_after_credit(v, clock, stream); p = _probe(clock, stream, seq, due=t, d=19_200, block_kind="bytes", block_wait_ns=400_000, block_bytes=19_200, block_deliver_bytes=19_200, pipe_available_bytes=qpipe, worker_alive=alive); v.observe(p)
    return p, v.finish()


def test_t16_pipe_has_enough_bytes_but_reader_has_not_moved_them_is_delivery_shortfall_not_mlt_stall():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=96_000); v.start_play(TBASE, buffered_bytes=96_000)
    p, r = _empty_with_pipe(v, clock, stream, qpipe=32_768, alive=True)
    assert r.final_status is FinalStatus.FAIL_SUPPLY and not r.passed
    e = r.by_class(EventClass.SUPPLY_SHORTFALL)[0]; assert e.subtype == "DELIVERY_SHORTFALL_READER" and e.details["pipe_available_bytes"] == 32_768 and e.details["worker_alive"] is True
    assert e.start_ns == p.lock_acquired_ns and e.end_ns == p.blocking_end_ns and e.duration_ns == 400_000 and e.gap_bytes == 0 and e.peak_gap_bytes == 19_200


def test_t17_pipe_empty_and_worker_alive_is_upstream_boundary_shortfall_not_internal_mlt_claim():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=96_000); v.start_play(TBASE, buffered_bytes=96_000)
    p, r = _empty_with_pipe(v, clock, stream, qpipe=0, alive=True)
    assert r.final_status is FinalStatus.FAIL_SUPPLY and not r.passed
    e = r.by_class(EventClass.SUPPLY_SHORTFALL)[0]; assert e.subtype == "UPSTREAM_SUPPLY_SHORTFALL_AT_PARENT_BOUNDARY" and e.details["pipe_available_bytes"] == 0 and e.details["worker_alive"] is True
    assert e.start_ns == p.lock_acquired_ns and e.end_ns == p.blocking_end_ns and e.duration_ns == 400_000 and e.gap_bytes == 0 and e.peak_gap_bytes == 19_200


def test_t18a_fixed_ring_capacity_overflow_is_recorded_and_cannot_pass():
    clock = ControlledClock(); v = _verifier(capacity=1); stream = ControlledMemoryStream(expected_bytes=96_000, y=96_000)
    v.start_play(TBASE, buffered_bytes=96_000); clock.advance_to(TBASE + PERIOD); v.observe(_probe(clock, stream, 1, due=TBASE + PERIOD, d=19_200)); r = v.finish()
    assert r.ring_capacity == 1 and r.ring_dropped >= 1 and "RING_OVERFLOW_EVENT_DROPPED" in r.instrumentation_errors and r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed
    assert len(r.ring_events) == 1


def test_t18b_sequence_gap_or_lost_event_is_instrumentation_invalid():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=192_000); v.start_play(TBASE, buffered_bytes=192_000)
    t = TBASE + PERIOD; clock.advance_to(t); v.observe(_probe(clock, stream, 1, due=t, d=19_200)); t2 = TBASE + 2 * PERIOD; clock.advance_to(t2); v.observe(_probe(clock, stream, 3, due=t2, d=19_200)); r = v.finish()
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and "EVENT_SEQUENCE_GAP_OR_OUT_OF_ORDER" in r.instrumentation_errors and not r.by_class(EventClass.SUPPLY_SHORTFALL)


def test_t18c_non_atomic_snapshot_try_race_keeps_bracket_and_is_invalid_never_pretends_atomic():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=192_000); v.start_play(TBASE, buffered_bytes=192_000)
    t = TBASE + PERIOD; clock.advance_to(t); p = _internal_fault_reseal(_probe(clock, stream, 1, due=t, d=19_200), atomic_same_lock=False, race_possible=True); v.observe(p); r = v.finish()
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and "SNAPSHOT_TRY_NOT_ATOMIC_OR_RACE_OR_WRONG_OWNER" in r.instrumentation_errors and not r.passed
    raw = [e for e in r.ring_events if e["kind"] == "demand_probe"][0]; assert raw["lock_before_ns"] == t and raw["lock_release_boundary_before_exit_ns"] == t and raw["race_possible"] is True and raw["atomic_same_lock"] is False
    assert not r.by_class(EventClass.SUPPLY_SHORTFALL) and r.authorization["clock_name"] == "controlled_perf_counter_ns"


def test_t18d_inconsistent_same_lock_counters_is_instrumentation_invalid():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=192_000); v.start_play(TBASE, buffered_bytes=192_000)
    t = TBASE + PERIOD; clock.advance_to(t); p = _probe(clock, stream, 1, due=t, d=19_200); p = _internal_fault_reseal(p, after=Counters(p.after.X, p.after.Y - 100, p.after.B - 100, p.after.state)); v.observe(p); r = v.finish()
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and "SNAPSHOT_TRANSITION_INCONSISTENT" in r.instrumentation_errors and not r.by_class(EventClass.SUPPLY_SHORTFALL)


def test_t19_late_inflight_success_with_already_ready_bytes_is_transient_consumer_catchup_and_can_pass_after_catchup():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=192_000); v.start_play(TBASE, buffered_bytes=192_000)
    t = TBASE + PERIOD; stepping = _AdvanceOnCallClock(t, 3, 20_000_000); p = _probe(stepping, stream, 1, due=t, d=19_200)
    v.observe(p); assert p.try_kind == "full"; seq = 2
    for end in range(200_000_000, 1_000_000_001, 100_000_000):
        tt = TBASE + end; stepping.advance_to(tt); d = min(192_000, end * 192_000 // 1_000_000_000) - stream.X
        if d: v.observe(_probe(stepping, stream, seq, due=tt, d=d)); seq += 1
    r = v.finish(core_outcome="completed")
    assert stream.X == stream.Y == 192_000 and r.final_status is FinalStatus.PASS and r.passed and not r.by_class(EventClass.SUPPLY_SHORTFALL)
    e = r.by_class(EventClass.CONSUMER_LAG); assert len(e) == 1 and e[0].subtype == "INFLIGHT_CATCHUP" and not e[0].affects_verdict
    assert e[0].start_ns == t and e[0].end_ns == t + 20_000_000 and e[0].duration_ns == 20_000_000 and e[0].gap_bytes == e[0].peak_gap_bytes == 3_840
    assert e[0].details["G_definite_zero"] is True and e[0].details["C_after_bracket_hi_bytes"] == 3_840


def test_t19b_inflight_consumer_lag_never_observed_resolving_is_not_allowed_to_pass():
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = ControlledMemoryStream(expected_bytes=192_000, y=192_000); v.start_play(TBASE, buffered_bytes=192_000)
    t = TBASE + PERIOD; stepping = _AdvanceOnCallClock(t, 3, 20_000_000); p = _probe(stepping, stream, 1, due=t, d=19_200); v.observe(p)
    r = v.finish()
    assert r.final_status is FinalStatus.NOT_PASS_CONSUMER and not r.passed and not r.by_class(EventClass.SUPPLY_SHORTFALL)
    c = r.by_class(EventClass.CONSUMER_LAG); assert [x.subtype for x in c] == ["INFLIGHT_CATCHUP", "UNRESOLVED_INFLIGHT_CONSUMER_LAG"]
    assert c[0].affects_verdict is False and c[1].affects_verdict is True and c[1].gap_bytes is None and c[1].end_ns is None
    assert stream.X == 19_200 and stream.Y == 192_000 and stream.B == 172_800


def test_t20_legacy_positive_without_raw_cannot_be_reinterpreted_or_pass_v2():
    v = _verifier(expected=192_000); legacy = {"legacy_p0_deficit_bytes": 2880, "positive": True, "raw_available": False, "records": ["historical_unchanged"]}; r = v.finish(legacy=legacy)
    assert r.final_status is FinalStatus.INDETERMINATE and not r.passed and not r.by_class(EventClass.SUPPLY_SHORTFALL)
    e = r.by_class(EventClass.INDETERMINATE)[0]; assert e.subtype == "LEGACY_AMBIGUOUS_RAW_MISSING" and e.affects_verdict
    assert e.details["legacy_preserved"]["records"] == ("historical_unchanged",) and r.legacy["records"] == ("historical_unchanged",)
    assert r.legacy["legacy_p0_deficit_bytes"] == 2880 and r.ring_events == () and not r.instrumentation_errors


def test_telemetry_is_default_off_and_fixed_ring_retains_exact_capacity_without_unbounded_history():
    v = RTUnderrunV2Verifier(expected_bytes=96_000); v.start_play(TBASE, buffered_bytes=96_000)
    assert v.finish() .final_status is FinalStatus.DISABLED and v.ring_snapshot() == ()
    ring = FixedEventRing(3)
    for i in range(5): ring.append({"seq": i})
    snap = ring.snapshot(); assert ring.capacity == len(snap) == 3 and ring.overflowed and ring.dropped == 2 and [x["seq"] for x in snap] == [2, 3, 4]


class _FakeProductionHandle:
    """Only the existing reader-relevant fields; never starts a worker or pipe."""
    def __init__(self, data: bytes = b"", state: PCMStreamState = PCMStreamState.STREAMING, *, max_buffer_bytes: int = 32, read_chunk_bytes: int = 8) -> None:
        self._cv = threading.Condition(threading.RLock()); self._buffer = bytearray(data); self._consumed = 0; self._delivered = len(data); self._state = state
        self._consumer_owner = None; self._config = PCMStreamConfig(max_buffer_bytes=max_buffer_bytes, read_chunk_bytes=read_chunk_bytes); self._result = None
        self._reader = PCMChunkReader(self)
    @property
    def reader(self) -> PCMChunkReader: return self._reader
    def deliver(self, data: bytes) -> None:
        """Fake producer: every update uses the same handle Condition RLock as try/snapshot."""
        if type(data) is not bytes or not data or len(data) % 4: raise ValueError("delivery must be nonempty aligned bytes")
        with self._cv:
            if self._state is not PCMStreamState.STREAMING: raise ValueError("delivery only in streaming state")
            self._buffer.extend(data); self._delivered += len(data)


def test_production_try_read_chunk_ownership_state_and_same_consumer_lock_contract():
    """Read-only audit of the actual production PCMChunkReader API, no worker created."""
    h = _FakeProductionHandle(b"abcdefgh"); r = PCMChunkReader(h); owner = threading.get_ident()
    with h._cv:  # RLock is reentrant: a same-consumer verification probe can hold it around snapshot+try.
        assert r.try_read_chunk(4) == b"abcd"
    assert h._consumer_owner == owner and h._consumed == 4 and bytes(h._buffer) == b"efgh"
    error = []
    def foreign_probe():
        try: r.try_read_chunk(4)
        except BaseException as exc: error.append(exc)
    t = threading.Thread(target=foreign_probe); t.start(); t.join()
    assert len(error) == 1 and isinstance(error[0], PCMStreamConsumerOwnershipError) and h._consumed == 4 and bytes(h._buffer) == b"efgh"
    assert r.try_read_chunk(8) == b"efgh"  # partial buffer response; caller compares q to requested D
    assert r.try_read_chunk(4) is None and h._consumed == 8  # empty nonterminal -> None, no new bytes

    completed = _FakeProductionHandle(b"zzzz", PCMStreamState.COMPLETED); rc = PCMChunkReader(completed)
    assert rc.try_read_chunk(4) == b"" and completed._consumed == 0  # terminal EOF is distinct from empty None
    eof = _FakeProductionHandle(b"", PCMStreamState.SOURCE_EOF); re = PCMChunkReader(eof)
    assert re.try_read_chunk(4) is None and eof._consumed == 0
    terminal_result = SimpleNamespace(outcome=SimpleNamespace(value="failed"), delivered_pcm_bytes=0, expected_pcm_bytes=4, consumed_pcm_bytes=0, error_message="controlled test result")
    failed = _FakeProductionHandle(b"", PCMStreamState.FAILED); failed._result = terminal_result
    with pytest.raises(PCMStreamFailure): PCMChunkReader(failed).try_read_chunk(4)
    cancelled = _FakeProductionHandle(b"", PCMStreamState.CANCELLED); cancelled._result = terminal_result
    with pytest.raises(PCMStreamCancelled): PCMChunkReader(cancelled).try_read_chunk(4)


def test_s41_atomic_flag_is_backed_by_real_rlock_and_producer_blocks_inside_probe():
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=192_000, y=96_000)
    v = _verifier(expected=192_000); v.start_play(TBASE, buffered_bytes=96_000)
    t = TBASE + PERIOD; clock.advance_to(t)
    producer_started = threading.Event(); producer_done = threading.Event()
    class WitnessClock(ControlledClock):
        def __init__(self, inner): super().__init__(inner.ns); self.calls = 0
        def __call__(self):
            self.calls += 1
            if self.calls == 3:  # try_completed, inside the same RLock interval
                assert stream._lock._is_owned()
                producer_started.set(); assert not producer_done.wait(0.05)  # deliver cannot interleave before after snapshot
                assert stream._lock._is_owned()
            return self.ns
    witness = WitnessClock(clock)
    def producer():
        producer_started.wait(); stream.deliver(4); producer_done.set()
    th = threading.Thread(target=producer); th.start()
    p = _probe(witness, stream, 1, due=t, d=19_200); assert producer_done.wait(1.0); th.join(1.0); assert not th.is_alive()
    assert witness.calls == 4 and p.atomic_same_lock and p.lock_owned_before and p.lock_owned_after and not p.race_possible and p.consumer_owner_ok
    assert p.lock_identity == stream.lock_identity == id(stream._lock) and not stream._lock._is_owned()
    assert (p.before.X, p.before.Y, p.before.B) == (0, 96_000, 96_000)
    assert (p.after.X, p.after.Y, p.after.B) == (19_200, 96_000, 76_800)
    assert (stream.X, stream.Y, stream.B) == (19_200, 96_004, 76_804)
    v.observe(p); r = v.finish()
    assert r.final_status is FinalStatus.PASS and not r.instrumentation_errors and not r.findings and r.ring_events[-1]["seq"] == 1


def test_s41_concurrent_producer_deliver_snapshot_try_never_torn_and_sequence_consistent():
    clock = ControlledClock(TBASE)
    stream = ControlledMemoryStream(expected_bytes=4_000, y=4)
    v = RTUnderrunV2Verifier(expected_bytes=4_000, prebuffer_target_bytes=4, clock=lambda: TBASE, clock_name="controlled_perf_counter_ns", authorization=AUTH,
                             required_use=ClockUse.DETERMINISTIC_TEST_ONLY, telemetry_enabled=True, ring_capacity=8192)
    v.start_play(TBASE, buffered_bytes=4); barrier = threading.Barrier(2)
    def producer():
        barrier.wait()
        for _ in range(999): stream.deliver(4)
    th = threading.Thread(target=producer); th.start(); barrier.wait(); seq = 0
    while seq < 5000 and stream.X < 4_000:
        next_x = stream.X + 4; due = TBASE + (next_x * 1_000_000_000 + 191_999) // 192_000; clock.advance_to(due); seq += 1
        p = _probe(clock, stream, seq, due=due, d=4)
        assert p.seq == seq and p.atomic_same_lock and p.lock_owned_before and p.lock_owned_after and p.lock_identity == stream.lock_identity
        assert p.before.Y == p.before.X + p.before.B and p.after.Y == p.after.X + p.after.B and p.after.Y == p.before.Y
        q = 0 if p.returned_bytes is None else p.returned_bytes
        assert p.after.X == p.before.X + q and p.after.B == p.before.B - q
        v.observe(p)
    th.join(5.0); assert not th.is_alive() and stream.X == stream.Y == 4_000 and stream.B == 0 and seq < 5000
    r = v.finish(); assert not r.instrumentation_errors and all(f.classification is EventClass.SUPPLY_SHORTFALL for f in r.findings)
    assert r.final_status in (FinalStatus.PASS, FinalStatus.FAIL_SUPPLY) and r.ring_events[-1]["seq"] == seq
    assert len([e for e in r.ring_events if e["kind"] == "demand_probe"]) == seq


class _RaisingClock(ControlledClock):
    def __init__(self, inner, fail_call=3): super().__init__(inner.ns); self.calls = 0; self.fail_call = fail_call
    def __call__(self):
        self.calls += 1
        if self.calls == self.fail_call: raise RuntimeError("controlled clock exception inside probe")
        return self.ns


def test_s41_exception_in_probe_releases_rlock_and_repeated_call_does_not_deadlock():
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=192_000, y=96_000); t = TBASE + PERIOD; clock.advance_to(t)
    with pytest.raises(RuntimeError): _probe(_RaisingClock(clock, 3), stream, 1, due=t, d=19_200)
    assert not stream._lock._is_owned() and (stream.X, stream.Y, stream.B) == (19_200, 96_000, 76_800)  # try occurred before clock failed; lock released, no rollback claimed
    acquired = threading.Event()
    def contender():
        with stream._lock: acquired.set()
    th = threading.Thread(target=contender); th.start(); assert acquired.wait(1.0); th.join(1.0); assert not th.is_alive()
    stream.deliver(4); assert stream.B == 76_804
    # Invalid forced result also raises while holding the lock, then the SAME stream is usable repeatedly.
    # force_try full needs 4 buffered; use an empty-state stream to hit the exception without consuming.
    empty = ControlledMemoryStream(expected_bytes=16, y=0)
    with pytest.raises(ValueError): _probe(clock, empty, 1, due=t, d=4, force_try="full")
    assert not empty._lock._is_owned(); empty.deliver(4); p = _probe(clock, empty, 1, due=t, d=4); assert p.atomic_same_lock and p.try_kind == "full"
    p_again = _probe(clock, stream, 3, due=t + 2, d=4); assert p_again.atomic_same_lock and p_again.seq == 3 and p_again.lock_owned_before and p_again.lock_owned_after


def test_s41_wrong_lock_identity_and_claimed_atomic_without_ownership_evidence_are_invalid():
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=192_000, y=192_000); v = _verifier(expected=192_000, expected_lock_identity=stream.lock_identity); v.start_play(TBASE, buffered_bytes=192_000)
    t = TBASE + PERIOD; clock.advance_to(t); p = _probe(clock, stream, 1, due=t, d=19_200)
    wrong_lock = _internal_fault_reseal(p, lock_identity=p.lock_identity + 1); v.observe(wrong_lock); r = v.finish()
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and "LOCK_IDENTITY_CHANGED_WRONG_LOCK" in r.instrumentation_errors and not r.passed
    v2 = _verifier(expected=192_000); stream2 = ControlledMemoryStream(expected_bytes=192_000, y=192_000); v2.start_play(TBASE, buffered_bytes=192_000)
    p2 = _probe(clock, stream2, 1, due=t, d=19_200); forged = _internal_fault_reseal(p2, atomic_same_lock=True, race_possible=False, lock_owned_before=False)
    assert forged.lock_identity is not None and forged.lock_owned_after  # even explicit True + real identity alone is insufficient
    v2.observe(forged); r2 = v2.finish(); assert r2.final_status is FinalStatus.INSTRUMENTATION_INVALID and "LOCK_OWNERSHIP_EVIDENCE_MISSING" in r2.instrumentation_errors


def test_s41_clock_authorization_distinguishes_test_s3_limited_and_out_of_scope():
    assert AUTH.kind is ClockAuthorizationKind.TEST_CONTROLLED and AUTH.allows(ClockUse.DETERMINISTIC_TEST_ONLY) and not AUTH.allows(ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE)
    s3 = ClockAuthorization.s3_limited(); assert s3.kind is ClockAuthorizationKind.S3_LIMITED and s3.allows(ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE) and not s3.allows(ClockUse.DETERMINISTIC_TEST_ONLY)
    # Same clock_name is not enough: a controlled fixture named perf_counter_ns has TEST scope only.
    same_name_test = ClockAuthorization.test_controlled("perf_counter_ns"); fixture = ControlledClock()
    v = RTUnderrunV2Verifier(expected_bytes=96_000, clock=fixture, clock_name="perf_counter_ns", authorization=same_name_test, telemetry_enabled=True)
    assert v._instrumentation_errors == ["CLOCK_SCOPE_NOT_AUTHORIZED"] and v.finish().final_status is FinalStatus.INSTRUMENTATION_INVALID
    # S3 limited authorization can be accepted only for the real perf_counter_ns callable and its exact allowed use.
    accepted = RTUnderrunV2Verifier(expected_bytes=96_000, clock=time.perf_counter_ns, clock_name="perf_counter_ns", authorization=s3, telemetry_enabled=True)
    assert accepted._check_authorization() and accepted._instrumentation_errors == []
    wrong_use = RTUnderrunV2Verifier(expected_bytes=96_000, clock=time.perf_counter_ns, clock_name="perf_counter_ns", authorization=s3, required_use=ClockUse.DETERMINISTIC_TEST_ONLY, telemetry_enabled=True)
    assert wrong_use._instrumentation_errors == ["CLOCK_SCOPE_NOT_AUTHORIZED"]
    wrong_callable = RTUnderrunV2Verifier(expected_bytes=96_000, clock=lambda: TBASE, clock_name="perf_counter_ns", authorization=s3, telemetry_enabled=True)
    assert wrong_callable._instrumentation_errors == ["CLOCK_KIND_MISMATCH"]
    unauthorized = _verifier(authorization=ClockAuthorization.unauthorized("controlled_perf_counter_ns"))
    assert unauthorized._instrumentation_errors == ["CLOCK_UNVALIDATED"] and not unauthorized.finish().passed
    # A caller cannot construct an S3 authorization with extra uses: scope expansion fails closed.
    with pytest.raises(ValueError): replace(s3, allowed_uses=frozenset({ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE, ClockUse.DETERMINISTIC_TEST_ONLY}))
    with pytest.raises(ValueError): ClockAuthorization.test_controlled("controlled_perf_counter_ns").__class__("controlled_perf_counter_ns", ClockAuthorizationKind.S3_LIMITED, frozenset({ClockUse.DETERMINISTIC_TEST_ONLY}), True)


def test_s41_production_reader_adapter_same_condition_rlock_snapshot_try_after_and_owner():
    clock = ControlledClock(); h = _FakeProductionHandle(b"x" * 96_000, max_buffer_bytes=384_000, read_chunk_bytes=32_768); adapter = ReadOnlyProductionReaderContractAdapter(h, clock); t = TBASE + PERIOD; clock.advance_to(t)
    v = RTUnderrunV2Verifier(expected_bytes=192_000, prebuffer_target_bytes=96_000, clock=clock, clock_name="controlled_perf_counter_ns", authorization=AUTH, required_use=ClockUse.DETERMINISTIC_TEST_ONLY,
                             telemetry_enabled=True, ring_capacity=4096, expected_lock_identity=id(h._cv)); v.start_play(TBASE, buffered_bytes=96_000)
    p = adapter.probe(1, scheduled_due_ns=t, requested_bytes=19_200)
    assert p.atomic_same_lock and p.lock_owned_before and p.lock_owned_after and not p.race_possible and p.consumer_owner_ok and p.lock_identity == id(h._cv)
    assert (p.before.X, p.before.Y, p.before.B) == (0, 96_000, 96_000) and (p.after.X, p.after.Y, p.after.B) == (19_200, 96_000, 76_800)
    assert p.try_kind == "full" and p.returned_bytes == 19_200 and not h._cv._is_owned()
    v.observe(p); r = v.finish(); assert r.final_status is FinalStatus.PASS and not r.instrumentation_errors and not r.findings
    # A foreign thread cannot borrow the adapter to probe: production owner claim rejects it and leaves counters untouched.
    errors = []; before = (h._consumed, h._delivered, len(h._buffer))
    def foreign():
        try: adapter.probe(2, scheduled_due_ns=t + 1, requested_bytes=4)
        except BaseException as exc: errors.append(exc)
    th = threading.Thread(target=foreign); th.start(); th.join(1.0); assert not th.is_alive() and len(errors) == 1 and isinstance(errors[0], PCMStreamConsumerOwnershipError)
    assert (h._consumed, h._delivered, len(h._buffer)) == before and not h._cv._is_owned()


def test_s41_production_reader_adapter_concurrent_producer_cannot_forge_atomic_snapshot():
    clock = ControlledClock(); h = _FakeProductionHandle(b"\0" * 4, max_buffer_bytes=384_000, read_chunk_bytes=32_768); adapter = ReadOnlyProductionReaderContractAdapter(h, clock)
    v = RTUnderrunV2Verifier(expected_bytes=4_000, prebuffer_target_bytes=4, clock=clock, clock_name="controlled_perf_counter_ns", authorization=AUTH, required_use=ClockUse.DETERMINISTIC_TEST_ONLY,
                             telemetry_enabled=True, ring_capacity=8192, expected_lock_identity=id(h._cv)); v.start_play(TBASE, buffered_bytes=4)
    barrier = threading.Barrier(2)
    def producer():
        barrier.wait()
        for _ in range(999): h.deliver(b"\0" * 4)
    th = threading.Thread(target=producer); th.start(); barrier.wait(); seq = 0
    while seq < 5000 and h._consumed < 4_000:
        next_x = h._consumed + 4; due = TBASE + (next_x * 1_000_000_000 + 191_999) // 192_000; clock.advance_to(due); seq += 1
        p = adapter.probe(seq, scheduled_due_ns=due, requested_bytes=4)
        assert p.seq == seq and p.atomic_same_lock and p.lock_owned_before and p.lock_owned_after and p.lock_identity == id(h._cv)
        assert p.before.Y == p.before.X + p.before.B and p.after.Y == p.after.X + p.after.B and p.after.Y == p.before.Y
        q = 0 if p.returned_bytes is None else p.returned_bytes
        assert p.after.X == p.before.X + q and p.after.B == p.before.B - q
        v.observe(p)
    th.join(5.0); assert not th.is_alive() and h._consumed == h._delivered == 4_000 and len(h._buffer) == 0 and seq < 5000 and not h._cv._is_owned()
    r = v.finish(); assert not r.instrumentation_errors and all(f.classification is EventClass.SUPPLY_SHORTFALL for f in r.findings)
    assert r.final_status in (FinalStatus.PASS, FinalStatus.FAIL_SUPPLY) and r.ring_events[-1]["seq"] == seq


def test_s43_audit_a2_b_authorization_fields_normalized_and_strict_bool_closes_mutable_scope_alias():
    mutable = {ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE}; conditions = list(ClockAuthorization.s3_limited().conditions)
    auth = ClockAuthorization("perf_counter_ns", ClockAuthorizationKind.S3_LIMITED, mutable, True, "normalized-input", conditions)
    assert type(auth.allowed_uses) is frozenset and type(auth.conditions) is tuple
    assert auth.allows(ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE) and not auth.allows(ClockUse.DETERMINISTIC_TEST_ONLY)
    mutable.add(ClockUse.DETERMINISTIC_TEST_ONLY); conditions.clear()
    assert not auth.allows(ClockUse.DETERMINISTIC_TEST_ONLY) and len(auth.conditions) == 6
    with pytest.raises(TypeError): replace(auth, authorized="yes")
    with pytest.raises(TypeError): replace(auth, authorized=1)
    with pytest.raises(ValueError): replace(auth, authorized=False)  # only explicitly UNAUTHORIZED may be revoked/non-granting
    with pytest.raises(ValueError): replace(auth, allowed_uses=mutable)  # retained immutable snapshot now has two uses, rejecting expansion


def test_s43_audit_c_d_public_probe_or_replace_is_unattested_and_cannot_pass_or_rebind_lock():
    E = 96_000; t = TBASE + 500_000_000
    forged = DemandProbe(seq=1, scheduled_due_ns=t, lock_before_ns=t, lock_acquired_ns=t, try_completed_ns=t, lock_release_boundary_before_exit_ns=t, before=Counters(0, E, E), after=Counters(E, E, 0), requested_bytes=E, try_kind="full", returned_bytes=E, atomic_same_lock=True, race_possible=False, consumer_owner_ok=True, lock_identity=424242, lock_owned_before=True, lock_owned_after=True)
    assert not forged.attested
    v = _verifier(expected=E); v.start_play(TBASE, buffered_bytes=E); v.observe(forged); r = v.finish()
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and not r.by_class(EventClass.SUPPLY_SHORTFALL)
    assert r.instrumentation_errors == ("EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED",) and r.findings == ()
    assert any(e["kind"] == "unattested_demand_rejected" for e in r.ring_events)
    # A genuine adapter-minted probe loses the private issuance witness when publicly replaced.
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); clock.advance_to(TBASE + PERIOD)
    valid = _probe(clock, stream, 1, due=TBASE + PERIOD, d=19200); assert valid.attested
    tampered = replace(valid, lock_identity=valid.lock_identity + 123456789); assert not tampered.attested
    v2 = _verifier(expected=19200); v2.start_play(TBASE, buffered_bytes=19200); v2.observe(tampered); r2 = v2.finish(core_outcome="completed")
    assert not r2.passed and r2.final_status is FinalStatus.INSTRUMENTATION_INVALID and "EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED" in r2.instrumentation_errors


def test_s43_audit_e_f_finish_is_idempotent_and_finished_verifier_rejects_all_mutation():
    clock = ControlledClock(); v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200)
    r1 = v.finish(core_outcome="completed"); r2 = v.finish(core_outcome="completed"); r3 = v.finish(core_outcome=None, consumed_bytes=19200)
    assert r1 is r2 is r3 and r1.final_status is FinalStatus.FAIL_CORE and [f.subtype for f in r1.findings] == ["COMPLETED_BUT_UNDERCONSUMED"]
    assert len(r1.findings) == 1 and "NO_PLAY_START_OR_TERMINAL_EVIDENCE" not in r1.instrumentation_errors
    legacy = {"positive": True, "raw_available": False}; vl = _verifier(expected=19200); l1 = vl.finish(legacy=legacy); l2 = vl.finish(legacy=legacy); l3 = vl.finish(legacy={"positive": False})
    assert l1 is l2 is l3 and l1.final_status is FinalStatus.INDETERMINATE and len(l1.findings) == 1
    # After finalization all mutating entry points fail before changing state.
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t); vn = _verifier(expected=19200); vn.start_play(TBASE, buffered_bytes=19200)
    vn.observe(_probe(clock, stream, 1, due=t, d=19200)); rn = vn.finish(core_outcome="completed"); assert rn.final_status is FinalStatus.PASS and vn._t_play_ns == TBASE
    for action in (lambda: vn.start_play(TBASE + 12345, buffered_bytes=19200), lambda: vn.begin_prebuffer(TBASE), lambda: vn.note_core_failure("TAMPER", t_ns=TBASE + 1), lambda: vn.note_buffered_jitter(TBASE, TBASE + 1), lambda: vn.observe(None), lambda: vn.prebuffer_sample(TBASE + 1, 19200)):
        with pytest.raises(RuntimeError, match="finished"): action()
    assert vn._t_play_ns == TBASE and vn.finish(core_outcome="failed") is rn and rn.final_status is FinalStatus.PASS


def test_s43_audit_g_h_returned_ring_findings_legacy_are_deep_readonly_and_to_dict_is_plain_copy():
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t); v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200)
    p = _probe(clock, stream, 1, due=t, d=19200); v.observe(p); r = v.finish(core_outcome="completed"); assert r.final_status is FinalStatus.PASS and r.passed
    idx = next(i for i, e in enumerate(r.ring_events) if e.get("kind") == "demand_probe"); assert r.ring_events[idx]["before"]["X"] == 0
    with pytest.raises(TypeError): r.ring_events[idx]["before"]["X"] = 888888
    assert r.ring_events[idx]["before"]["X"] == 0 and v.ring_snapshot()[idx]["before"]["X"] == 0
    # details is an immutable mapping; frozen dataclass no longer exposes a mutable dict.
    vbad = _verifier(expected=19200); vbad.start_play(TBASE, buffered_bytes=19200); rb = vbad.finish(core_outcome="completed"); f = rb.findings[0]
    with pytest.raises(TypeError): f.details["tampered"] = "caller"
    vl = _verifier(expected=19200); legacy = {"positive": True, "raw_available": False, "records": ["historical_unchanged"]}; rl = vl.finish(legacy=legacy)
    assert type(rl.legacy["records"]) is tuple and rl.legacy["records"] == ("historical_unchanged",)
    with pytest.raises(TypeError): rl.legacy["records"][0] = "x"
    with pytest.raises(TypeError): rl.findings[0].details["legacy_preserved"]["records"][0] = "x"
    plain = r.to_dict(); assert json.loads(json.dumps(plain))["final_status"] == "PASS" and plain["ring_events"][idx]["before"]["X"] == 0
    # to_dict is an independent plain-data copy; mutating it cannot alter retained ring/finding evidence.
    plain["ring_events"][idx]["before"]["X"] = 777; assert v.ring_snapshot()[idx]["before"]["X"] == 0


def test_s45_evidence_allowlist_freezes_supported_types_and_json_to_dict_is_independent():
    raw = bytearray(b"abc\x00"); value = {"none": None, "bool": True, "int": 7, "finite": 1.25, "s": "文字", "bytes": b"\x00\xff", "mutable": raw,
                                           "enum": ClockUse.DETERMINISTIC_TEST_ONLY, "list": [1, {"x": [2]}], "tuple": (3,), "set": {4, 5}, "frozen": frozenset({6})}
    frozen = underrun_v2_module._freeze(value)
    assert frozen["none"] is None and frozen["bool"] is True and frozen["int"] == 7 and frozen["finite"] == 1.25 and frozen["s"] == "文字"
    assert frozen["bytes"] == b"\x00\xff" and frozen["mutable"] == b"abc\x00" and type(frozen["mutable"]) is bytes and frozen["mutable"] is not raw
    raw[0] = 90; assert frozen["mutable"] == b"abc\x00"  # explicit independent copy
    assert frozen["enum"] == ClockUse.DETERMINISTIC_TEST_ONLY.value and frozen["list"][0] == 1 and frozen["list"][1]["x"] == (2,)
    assert type(frozen) is type(underrun_v2_module.MappingProxyType({}))
    assert isinstance(frozen["list"], tuple) and isinstance(frozen["tuple"], tuple) and isinstance(frozen["set"], frozenset) and isinstance(frozen["frozen"], frozenset)
    with pytest.raises(TypeError): frozen["list"][1]["x"] = (9,)
    plain = underrun_v2_module._thaw(frozen)
    assert plain["bytes"] == {"$evidence_type": "bytes", "base64": base64.b64encode(b"\x00\xff").decode("ascii")}
    assert plain["mutable"] == {"$evidence_type": "bytes", "base64": base64.b64encode(b"abc\x00").decode("ascii")}
    assert plain["enum"] == ClockUse.DETERMINISTIC_TEST_ONLY.value and isinstance(plain["list"], list) and isinstance(plain["set"], list)
    text = json.dumps(plain, ensure_ascii=False); assert json.loads(text)["bytes"]["$evidence_type"] == "bytes"
    plan2 = json.loads(text); plan2["list"][1]["x"][0] = 999; assert frozen["list"][1]["x"] == (2,)


@pytest.mark.parametrize("bad,reason", [
    (memoryview(b"ab"), "EVIDENCE_TYPE_UNSUPPORTED"),
    (array("b", [1, 2]), "EVIDENCE_TYPE_UNSUPPORTED"),
    (object(), "EVIDENCE_TYPE_UNSUPPORTED"),
])
def test_s45_evidence_allowlist_rejects_nonallowlisted_mutable_or_unknown_objects(bad, reason):
    with pytest.raises(EvidenceBoundaryError) as exc: underrun_v2_module._freeze({"bad": bad})
    assert exc.value.reason == reason and "bad" in str(exc.value)


def test_s45_evidence_allowlist_rejects_bad_keys_float_and_custom_mutable_class():
    class Box:
        def __init__(self): self.v = 1
    for key in (1, b"k", ("k",)):
        with pytest.raises(EvidenceBoundaryError) as exc: underrun_v2_module._freeze({key: 1})
        assert exc.value.reason == "EVIDENCE_MAPPING_KEY_NOT_STR"
    for f in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(EvidenceBoundaryError) as exc: underrun_v2_module._freeze(f)
        assert exc.value.reason == "EVIDENCE_FLOAT_NOT_FINITE"
    with pytest.raises(EvidenceBoundaryError) as exc: underrun_v2_module._freeze({"box": Box()})
    assert exc.value.reason == "EVIDENCE_TYPE_UNSUPPORTED"


def test_s45_evidence_cycles_depth_and_node_limits_are_rejected_without_state_mutation_or_finalization():
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200); v.observe(_probe(clock, stream, 1, due=t, d=19200))
    before = (len(v._findings), len(v._instrumentation_errors), len(v._advisories), len(v.ring_snapshot()))
    cyc_m = {}; cyc_m["self"] = cyc_m; cyc_l = []; cyc_l.append(cyc_l)
    deep = 0
    for _ in range(EVIDENCE_DEFAULT_MAX_DEPTH + 1): deep = [deep]
    huge = list(range(EVIDENCE_DEFAULT_MAX_NODES + 1))
    class Box:
        def __init__(self): self.v = 7
    with pytest.raises(EvidenceBoundaryError) as exc: underrun_v2_module._freeze(cyc_l)
    assert exc.value.reason == "EVIDENCE_CYCLE"
    bads = [(cyc_m, "EVIDENCE_CYCLE"), ({"list_cycle": cyc_l}, "EVIDENCE_CYCLE"), ({"deep": deep}, "EVIDENCE_DEPTH_LIMIT"), ({"huge": huge}, "EVIDENCE_NODE_LIMIT"), ({"box": Box()}, "EVIDENCE_TYPE_UNSUPPORTED")]
    for bad, reason in bads:
        with pytest.raises(EvidenceBoundaryError) as exc: v.finish(core_outcome="completed", legacy=bad)
        assert exc.value.reason == reason
        assert not v._finished and v._final_result is None and v._legacy is None and not v._finishing and not v._ring.sealed
        assert (len(v._findings), len(v._instrumentation_errors), len(v._advisories), len(v.ring_snapshot())) == before
    # The same verifier is safely retryable and then commits exactly once.
    r = v.finish(core_outcome="completed"); r2 = v.finish(core_outcome="failed", legacy=cyc_m)
    assert r is r2 and r.final_status is FinalStatus.PASS and r.ring_events[-1]["seq"] == 1 and v._ring.sealed


def test_s45_finish_freeze_exception_leaves_no_half_final_state_and_safe_retry(monkeypatch):
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200); v.observe(_probe(clock, stream, 1, due=t, d=19200))
    before = (len(v._findings), len(v._instrumentation_errors), len(v._advisories), len(v.ring_snapshot()))
    real_freeze = underrun_v2_module._freeze
    def explode(*args, **kwargs): raise RuntimeError("injected freeze process exception")
    with monkeypatch.context() as m:
        m.setattr(underrun_v2_module, "_freeze", explode)
        with pytest.raises(RuntimeError, match="injected freeze"): v.finish(core_outcome="completed", legacy={"positive": False})
        assert not v._finished and v._final_result is None and v._legacy is None and not v._finishing and not v._ring.sealed
        assert (len(v._findings), len(v._instrumentation_errors), len(v._advisories), len(v.ring_snapshot())) == before
    r = v.finish(core_outcome="completed"); assert r.final_status is FinalStatus.PASS and v._final_result is r and v._finished and v._ring.sealed


def test_s45_finish_accepts_bytearray_as_bytes_copy_and_to_dict_is_json_safe_independent():
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200); v.observe(_probe(clock, stream, 1, due=t, d=19200))
    original = bytearray(b"abc\x00"); legacy = {"blob": original, "enum": ClockUse.DETERMINISTIC_TEST_ONLY, "nested": [{"b": bytearray(b"xy")}]}
    r = v.finish(core_outcome="completed", legacy=legacy); assert r.final_status is FinalStatus.PASS and r.passed
    assert type(r.legacy["blob"]) is bytes and r.legacy["blob"] == b"abc\x00" and r.legacy["blob"] is not original
    original[0] = 90
    assert r.legacy["blob"] == b"abc\x00" and r.legacy["nested"][0]["b"] == b"xy" and type(r.legacy["nested"][0]["b"]) is bytes
    plain = r.to_dict(); encoded = json.dumps(plain, ensure_ascii=False); decoded = json.loads(encoded)
    assert decoded["legacy"]["blob"] == {"$evidence_type": "bytes", "base64": "YWJjAA=="} and decoded["legacy"]["enum"] == ClockUse.DETERMINISTIC_TEST_ONLY.value
    assert plain["legacy"]["blob"] is not r.legacy["blob"]; plain["legacy"]["blob"]["base64"] = "changed"; plain["legacy"]["nested"][0]["b"] = 1
    assert r.legacy["blob"] == b"abc\x00" and r.legacy["nested"][0]["b"] == b"xy"


def test_s45_ring_is_private_sealed_readonly_snapshot_and_preserves_capacity_overflow_dropped():
    # Standalone sealed ring: append after seal rejects without changing dropped/overflow.
    ring = FixedEventRing(2); ring.append({"i": 1}); ring.append({"i": 2}); ring.seal(); assert ring.sealed and not ring.overflowed and ring.dropped == 0
    with pytest.raises(RuntimeError, match="sealed"): ring.append({"i": 3})
    assert ring.dropped == 0 and not ring.overflowed and [x["i"] for x in ring.snapshot()] == [1, 2]
    # Verifier exposes no mutable ring attribute, only immutable snapshots and sealed internal ring after finish.
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200); v.observe(_probe(clock, stream, 1, due=t, d=19200))
    snap = v.ring_snapshot(); assert isinstance(snap, tuple) and isinstance(snap[-1], type(underrun_v2_module.MappingProxyType({})))
    with pytest.raises(TypeError): snap[-1]["before"]["X"] = 9
    assert not hasattr(v, "ring") and not v._ring.sealed
    r = v.finish(core_outcome="completed"); assert v._ring.sealed and r.ring_capacity == 4096 and r.ring_dropped == 0 and len(r.ring_events) == 2
    with pytest.raises(RuntimeError, match="sealed"): v._ring.append({"kind": "after_finish"})
    with pytest.raises(AttributeError): v.ring.append({"kind": "after_finish"})
    assert len(v.ring_snapshot()) == len(v._ring.snapshot()) == 2 and r.ring_dropped == v._ring.dropped == 0
    # Existing overflow behaviour remains fail-closed: capacity1 + start event triggers second-event eviction.
    vo = _verifier(expected=19200, capacity=1); so = ControlledMemoryStream(expected_bytes=19200, y=19200); vo.start_play(TBASE, buffered_bytes=19200); vo.observe(_probe(clock, so, 1, due=t, d=19200)); ro = vo.finish()
    assert ro.final_status is FinalStatus.INSTRUMENTATION_INVALID and ro.ring_dropped >= 1 and ro.ring_capacity == 1 and vo._ring.sealed
    with pytest.raises(RuntimeError): vo._ring.append({"kind": "late"})


def test_s47_ring_append_freeze_failure_is_atomic_full_nonfull_valid_overflow_and_sealed():
    full = FixedEventRing(1); full.append({"ok": 1})
    snap = full.snapshot(); before = (full.dropped, full.overflowed, full.sealed)
    with pytest.raises(EvidenceBoundaryError) as exc: full.append({"kind": "bad", "obj": object()})
    assert exc.value.reason == "EVIDENCE_TYPE_UNSUPPORTED"
    assert full.snapshot() == snap and (full.dropped, full.overflowed, full.sealed) == before
    nonfull = FixedEventRing(2); before = (nonfull.dropped, nonfull.overflowed, nonfull.sealed, nonfull.snapshot())
    with pytest.raises(EvidenceBoundaryError): nonfull.append({"kind": "bad", "obj": object()})
    assert (nonfull.dropped, nonfull.overflowed, nonfull.sealed, nonfull.snapshot()) == before
    # Only a valid append on a full ring evicts and increments the statistics.
    full.append({"ok": 2}); assert full.overflowed and full.dropped == 1 and [u["ok"] for u in full.snapshot()] == [2]
    before = (full.dropped, full.overflowed, full.snapshot())
    with pytest.raises(EvidenceBoundaryError): full.append({"obj": object()})
    assert (full.dropped, full.overflowed, full.snapshot()) == before
    full.seal(); before = (full.dropped, full.overflowed, full.snapshot())
    with pytest.raises(RuntimeError, match="sealed"): full.append({"ok": 3})
    with pytest.raises(RuntimeError, match="sealed"): full.append({"obj": object()})
    assert (full.dropped, full.overflowed, full.snapshot()) == before and full.sealed


@pytest.mark.parametrize("field,value", [
    ("seq", "1"), ("scheduled_due_ns", -1), ("lock_before_ns", "t"), ("lock_acquired_ns", -1), ("try_completed_ns", "t"), ("lock_release_boundary_before_exit_ns", -1),
    ("before", None), ("after", None), ("before", Counters("bad", 19200, 19200, "streaming")),
    ("after", Counters(0, 19200, 19200, "bogus")), ("requested_bytes", "19200"), ("try_kind", "bogus"), ("returned_bytes", True),
    ("atomic_same_lock", 1), ("race_possible", 0), ("consumer_owner_ok", "yes"), ("lock_identity", True), ("lock_owned_before", 1), ("lock_owned_after", 0),
    ("pipe_available_bytes", object()), ("pipe_available_bytes", -1), ("worker_alive", 1), ("blocking_start_ns", -1), ("blocking_end_ns", "x"),
    ("block_kind", "bogus"), ("block_returned_bytes", True), ("after_block", "bad"), ("block_snapshot_race_possible", 1),
])
def test_s47_malformed_minted_probe_all_fields_are_deterministic_invalid_not_exception_and_never_pass(field, value):
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200); p = _probe(clock, stream, 1, due=t, d=19200); assert p.attested
    object.__setattr__(p, field, value)
    # Structure validation precedes nested reads/payload serialization: no input-boundary exception escapes.
    try: v.observe(p); caught = False
    except BaseException: caught = True
    assert not caught and not v._finished and v._final_result is None
    assert [e["kind"] for e in v.ring_snapshot()] == ["play_start", "invalid_demand_rejected"]
    rejection = v.ring_snapshot()[-1]; err_field = rejection["field"]
    assert (err_field == field or err_field.startswith(field + ".")) and rejection["reason"].startswith("PROBE_FIELD_INVALID" if field not in ("scheduled_due_ns", "lock_before_ns", "lock_acquired_ns", "try_completed_ns", "lock_release_boundary_before_exit_ns") else "INVALID_TIMESTAMP")
    assert v._instrumentation_errors == [f"PROBE_FIELD_INVALID:{err_field}"] and v._last_seq == 0
    # Even if a caller wraps observe in try/except and fabricates complete-core arguments, the result cannot PASS.
    try: caught_again = False; v.observe(p)
    except BaseException: caught_again = True
    assert not caught_again
    r = v.finish(core_outcome="completed", consumed_bytes=19200)
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and r.passed is False
    assert r.instrumentation_errors == (f"PROBE_FIELD_INVALID:{err_field}",) and r.findings == ()


def test_s47_unattested_bad_seq_no_exception_safe_rejection_and_cannot_clear_invalid():
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200)
    forged = DemandProbe(seq=object(), scheduled_due_ns=t, lock_before_ns=t, lock_acquired_ns=t, try_completed_ns=t, lock_release_boundary_before_exit_ns=t, before=Counters(0, 19200, 19200), after=Counters(0, 19200, 19200), requested_bytes=4, try_kind="empty", returned_bytes=None)
    try: v.observe(forged); caught = False
    except BaseException: caught = True
    assert not caught and v._instrumentation_errors == ["EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED"]
    assert v.ring_snapshot()[-1]["kind"] == "unattested_demand_rejected" and "seq" not in v.ring_snapshot()[-1] and v._ring.dropped == 0 and not v._ring.overflowed
    # A subsequent structurally valid minted probe records evidence but cannot erase the existing invalid state.
    good = _probe(clock, stream, 1, due=t, d=19200); v.observe(good)
    assert "EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED" in v._instrumentation_errors and v._last_seq == 0 and not v._finished
    r = v.finish(core_outcome="completed", consumed_bytes=19200)
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and "EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED" in r.instrumentation_errors


def test_s47_record_serialization_boundary_failure_is_instrumentation_error_without_ring_count_pollution(monkeypatch):
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    v = _verifier(expected=19200, capacity=1); v.start_play(TBASE, buffered_bytes=19200); p = _probe(clock, stream, 1, due=t, d=19200)
    before = (v.ring_snapshot(), v._ring.dropped, v._ring.overflowed, list(v._instrumentation_errors))
    def boundary_fail(*args, **kwargs): raise EvidenceBoundaryError("EVIDENCE_TYPE_UNSUPPORTED", "$")
    with monkeypatch.context() as m:
        m.setattr(underrun_v2_module, "_freeze", boundary_fail)
        try: v.observe(p); caught = False
        except BaseException: caught = True
        assert not caught
        assert (v.ring_snapshot(), v._ring.dropped, v._ring.overflowed) == before[:3]
        assert v._instrumentation_errors == ["EVIDENCE_EVENT_SERIALIZATION_INVALID:demand_probe"]
    r = v.finish(core_outcome="completed", consumed_bytes=19200)
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and r.ring_dropped == 0 and not r.ring_events[-1].get("kind") == "demand_probe"
    assert r.instrumentation_errors == ("EVIDENCE_EVENT_SERIALIZATION_INVALID:demand_probe",)


def test_s47_unknown_internal_record_exception_is_not_swallowed(monkeypatch):
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    v = _verifier(expected=19200, capacity=1); v.start_play(TBASE, buffered_bytes=19200); p = _probe(clock, stream, 1, due=t, d=19200)
    before = (v.ring_snapshot(), v._ring.dropped, v._ring.overflowed, list(v._instrumentation_errors))
    def internal_bug(*args, **kwargs): raise RuntimeError("injected unknown internal failure")
    with monkeypatch.context() as m:
        m.setattr(underrun_v2_module, "_freeze", internal_bug)
        with pytest.raises(RuntimeError, match="injected unknown internal failure"): v.observe(p)
    assert (v.ring_snapshot(), v._ring.dropped, v._ring.overflowed, list(v._instrumentation_errors)) == before


@pytest.mark.parametrize("mode", ["public_construction", "dataclasses_replace", "delete_mint", "mint_none", "mint_wrong_object", "mint_string", "mint_true", "bare_missing_fields"])
def test_s48_missing_wrong_or_replaced_attestation_is_deterministic_unattested_and_never_pass(mode):
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    valid = _probe(clock, stream, 1, due=t, d=19200); assert valid.attested and valid.__dict__["_mint"] is underrun_v2_module._EVIDENCE_MINT
    if mode == "public_construction":
        p = DemandProbe(**{f.name: getattr(valid, f.name) for f in fields(DemandProbe) if f.init})
    elif mode == "dataclasses_replace":
        p = replace(valid)
    elif mode == "delete_mint":
        p = copy.copy(valid); object.__delattr__(p, "_mint"); assert "_mint" not in p.__dict__
    elif mode == "mint_none":
        p = copy.copy(valid); object.__setattr__(p, "_mint", None)
    elif mode == "mint_wrong_object":
        p = copy.copy(valid); object.__setattr__(p, "_mint", object())
    elif mode == "mint_string":
        p = copy.copy(valid); object.__setattr__(p, "_mint", "not-the-module-sentinel")
    elif mode == "mint_true":
        p = copy.copy(valid); object.__setattr__(p, "_mint", True)
    else:
        p = object.__new__(DemandProbe)
    assert p.attested is False  # missing _mint is a safe False, never AttributeError
    v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200)
    try: v.observe(p); escaped = False
    except BaseException: escaped = True
    assert not escaped and not v._finished and v._final_result is None
    assert v._instrumentation_errors == ["EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED"] and v._last_seq == 0
    rejection = v.ring_snapshot()[-1]
    assert set(rejection) == {"kind", "reason"} and rejection["kind"] == "unattested_demand_rejected"
    assert all(type(x) is str for x in rejection.values()) and all(x is not p for x in rejection.values())
    assert v._ring.dropped == 0 and not v._ring.overflowed
    # A later valid minted Probe records evidence but cannot clear the prior INVALID state.
    assert valid.attested
    v.observe(valid)
    assert v._instrumentation_errors == ["EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED"] and v._last_seq == 0
    r = v.finish(core_outcome="completed", consumed_bytes=19200)
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and r.findings == ()
    assert r.instrumentation_errors == ("EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED",)
    assert [e["kind"] for e in r.ring_events] == ["play_start", "unattested_demand_rejected", "demand_probe"]
    assert set(r.ring_events[1]) == {"kind", "reason"}  # no untrusted field was read or copied into evidence
    assert json.loads(json.dumps(r.to_dict()))["final_status"] == "INSTRUMENTATION_INVALID"


def test_s48_missing_mint_with_all_other_fields_missing_does_not_read_probe_and_never_pass():
    # Bare object: no initialized dataclass fields at all, including no seq/Counters.
    bare = object.__new__(DemandProbe)
    assert bare.attested is False
    v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200)
    try: v.observe(bare); escaped = False
    except BaseException: escaped = True
    assert not escaped and v._instrumentation_errors == ["EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED"]
    assert v.ring_snapshot()[-1] == {"kind": "unattested_demand_rejected", "reason": "missing, invalid, or replaced module-private adapter mint"}
    r = v.finish(core_outcome="completed", consumed_bytes=19200)
    assert r.final_status is FinalStatus.INSTRUMENTATION_INVALID and not r.passed and r.instrumentation_errors == ("EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED",)
    assert r.ring_dropped == 0 and len(r.ring_events) == 2


def test_s48_unknown_internal_attestation_error_still_propagates_without_mutation(monkeypatch):
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=19200, y=19200); t = TBASE + PERIOD; clock.advance_to(t)
    v = _verifier(expected=19200); v.start_play(TBASE, buffered_bytes=19200); p = _probe(clock, stream, 1, due=t, d=19200)
    before = (v.ring_snapshot(), v._ring.dropped, v._ring.overflowed, list(v._instrumentation_errors), v._last_seq)
    def broken_attestation(self): raise RuntimeError("injected unknown attestation failure")
    with monkeypatch.context() as m:
        m.setattr(DemandProbe, "attested", property(broken_attestation))
        with pytest.raises(RuntimeError, match="injected unknown attestation failure"): v.observe(p)
    assert (v.ring_snapshot(), v._ring.dropped, v._ring.overflowed, list(v._instrumentation_errors), v._last_seq) == before
