"""Stage S.6.2/G1 deterministic fixed-time and read-attribution verification."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path: sys.path.insert(0, str(ROOT / "scripts"))
from s6_2_g1_timing import (
    ActualProgress, AuditedCondition, PlannedAllocation, TimedSegment, WaitObservation,
    WAIT_ATTRIBUTION_INDETERMINATE, UPSTREAM_WAIT, BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT, PRODUCER_BUFFER_FULL_WAIT,
    TERMINAL_CLEANUP_WAIT, OTHER_THREAD_WAIT, WaitRoleRegistry, ROLE_CONSUMER, ROLE_PRODUCER, ROLE_OTHER, ROLE_UNKNOWN,
    TRUSTED_WAIT_SEPARATION_METHOD, attribute_wait, build_fixed_plan, overdue_allocations, partition_timeline, plan_identity,
    summarize_waits, validate_transaction,
)


G2_REAL = ROOT / "docs/evidence/phase1847c3_s5_g2_real_blocking.json"
G2_SHA = "95db6e51d56c59bef318c280f88f82873c7f216c2cd3e570c99abee1c7b1629f"
T = 100_000_000
BPS = 192_000


def _seg(name, kind, start, end): return TimedSegment(name, kind, start, end)


def _assert_partition(segments, start, end):
    a = validate_transaction(segments, start, end)
    assert a.ok, a.reasons
    assert a.sum_ns == end - start
    assert a.wait_overlaps_service is False
    return a


def _service_transaction(t0=0):
    # Pure plan tests still exercise the same exact total/transaction validator.
    segs = [_seg("plan_only_pre","service",t0,t0+80), _seg("plan_only_post","service",t0+80,t0+200)]
    _assert_partition(segs,t0,t0+200)


def _obs(**changes):
    """Deterministic observation WITH explicit trusted core/reacquire evidence.

    Standard AuditedCondition observations leave these fields absent; deterministic
    cases use an instrumented core boundary and separate RLock reacquire interval.
    For changed wall bounds, deterministically split wall into pre/core/reacquire/post.
    """
    base = WaitObservation(reader_id="reader-A", condition_id=12345, thread_id=42, state="streaming", buffer_bytes=0,
                           buffer_capacity_bytes=19200, requested_bytes=4096, timeout=0.05, entered_ns=1000, returned_ns=2000,
                           lock_owned_at_entry=True, notified_or_woke=True, role=ROLE_CONSUMER,
                           core_wait_start_ns=1100, core_wait_end_ns=1800, lock_reacquire_start_ns=1800, lock_reacquire_end_ns=1850,
                           separation_method=TRUSTED_WAIT_SEPARATION_METHOD)
    sep_keys = {"core_wait_start_ns","core_wait_end_ns","lock_reacquire_start_ns","lock_reacquire_end_ns","separation_method"}
    if ("entered_ns" in changes or "returned_ns" in changes) and not (sep_keys & set(changes)):
        entered=changes.get("entered_ns",base.entered_ns); returned=changes.get("returned_ns",base.returned_ns)
        if type(entered) is int and type(returned) is int and returned>=entered:
            w=returned-entered; pre=min(100,w//10); rec=min(100,w//10); post=min(100,w//10); cs=entered+pre; ce=returned-post-rec
            # RLock reacquire follows the core notification boundary; trailing post covers Python/return.
            changes={**changes,"core_wait_start_ns":cs,"core_wait_end_ns":ce,"lock_reacquire_start_ns":ce,"lock_reacquire_end_ns":ce+rec}
    return replace(base, **changes)


def _exp_for(obs):
    registry=WaitRoleRegistry(42)
    if obs.role==ROLE_PRODUCER and obs.thread_id==43: registry.register_producer(43)
    elif obs.role==ROLE_OTHER and obs.thread_id==43: registry.register_other(43)
    return dict(expected_consumer_thread_id=42,expected_reader_id="reader-A",expected_condition_id=12345,expected_requested_bytes=4096,role_registry=registry)


def _obs_special(obs, attr):
    parts=(obs.core_wait_start_ns,obs.core_wait_end_ns,obs.lock_reacquire_start_ns,obs.lock_reacquire_end_ns)
    if obs.entered_ns is not None and obs.returned_ns is not None and obs.entered_ns<=obs.returned_ns and obs.separation_method==TRUSTED_WAIT_SEPARATION_METHOD and all(type(x) is int for x in parts):
        cs,ce,rs,re=parts
        if obs.entered_ns<=cs<=ce<=rs<=re<=obs.returned_ns:
            intervals=[]
            if cs>obs.entered_ns: intervals.append(("condition_wait_pre","x",obs.entered_ns,cs))
            if ce>cs: intervals.append(("upstream_wait" if attr.upstream else "wait_core_not_upstream","x",cs,ce))
            if rs>ce: intervals.append(("lock_reacquire","x",ce,rs))
            if re>rs: intervals.append(("lock_reacquire","x",rs,re))
            if obs.returned_ns>re: intervals.append(("condition_wait_post","x",re,obs.returned_ns))
            return [(k,s,e) for k,_,s,e in intervals]
    if obs.entered_ns is not None and obs.returned_ns is not None and obs.entered_ns<=obs.returned_ns:
        return [("condition_wait_wall",obs.entered_ns,obs.returned_ns)]
    return []


def _assert_obs_transaction(obs, attr):
    """Valid wait records get exact nonoverlap partition; missing/reversed is rejected."""
    if obs.entered_ns is not None and obs.returned_ns is not None and obs.entered_ns <= obs.returned_ns:
        start = obs.entered_ns - 500; end = obs.returned_ns + 700
        segs = partition_timeline(start, end, _obs_special(obs,attr))
        a = _assert_partition(segs,start,end)
        assert sum(s.end_ns-s.start_ns for s in segs if s.kind == "upstream_wait") == (attr.upstream_wait_ns if attr.upstream else 0)
        if attr.upstream:
            assert obs.condition_wait_wall_ns >= obs.core_wait_end_ns-obs.core_wait_start_ns
            assert (obs.lock_reacquire_end_ns-obs.lock_reacquire_start_ns) >= 0
        return a
    # No plausible complete wait interval: any fabricated interval must not sum to a valid transaction.
    if obs.entered_ns is not None and obs.returned_ns is not None:
        segs = partition_timeline(0, 1000, [("upstream_wait", obs.entered_ns, obs.returned_ns)])
        a = validate_transaction(segs, 0, 1000)
    else:
        a = validate_transaction([_seg("incomplete_wait","invalid",0,0)],0,1000)
    assert not a.ok
    return a


def test_fixed_plan_Ck_deadlines_are_immutable_and_isolated_from_actual_progress():
    plan = build_fixed_plan(1_000_000_000, 76_800)
    assert [(a.tick_index,a.nominal_bytes,a.cumulative_target,a.tick_due_ns,a.last_sample_due_ns) for a in plan] == [
        (1,19200,19200,1_100_000_000,1_100_000_000), (2,19200,38400,1_200_000_000,1_200_000_000),
        (3,19200,57600,1_300_000_000,1_300_000_000), (4,19200,76800,1_400_000_000,1_400_000_000)]
    ident = plan_identity(plan)
    for actual in (ActualProgress(0,0,0,0), ActualProgress(9600,19200,9600,19200), ActualProgress(76800,76800,0,0),
                   ActualProgress(12000,30000,18000,4096), ActualProgress(40000,40000,0,19200)):
        assert plan_identity(plan) == ident
        assert all(isinstance(a, PlannedAllocation) for a in plan)
    _service_transaction()


def test_previous_partial_actual_does_not_move_next_fixed_sample_deadline():
    plan = build_fixed_plan(0, 57600); before = plan_identity(plan)
    # A1 actual partial return/consumption, delivery and buffer differ widely; no plan API accepts them.
    actuals = [ActualProgress(9600,9600,0,9600), ActualProgress(9600,50000,40400,0), ActualProgress(19200,57600,38400,19200)]
    assert [a.last_sample_due_ns for a in plan] == [100_000_000,200_000_000,300_000_000]
    assert [a.cumulative_target for a in plan] == [19200,38400,57600]
    for a in actuals: assert plan_identity(plan) == before
    wrong_consumed_based = 0 + ((9600 + plan[1].nominal_bytes) * 1_000_000_000 + BPS - 1) // BPS
    assert wrong_consumed_based == 150_000_000 and plan[1].last_sample_due_ns == 200_000_000
    _service_transaction()


def test_missed_ticks_are_returned_individually_with_original_C_deadlines():
    plan = build_fixed_plan(0, 96000); ident = plan_identity(plan); wake = 260_000_000
    due = overdue_allocations(plan, 0, wake)
    assert len(due) == 2 and due[0] is plan[0] and due[1] is plan[1]
    assert [(a.tick_index,a.cumulative_target,a.tick_due_ns,a.last_sample_due_ns) for a in due] == [(1,19200,100_000_000,100_000_000),(2,38400,200_000_000,200_000_000)]
    # Processing overdue children individually cannot merge or rewrite original deadlines.
    child_due = [a.tick_due_ns for a in due]; _ = sum(a.nominal_bytes for a in due)
    assert child_due == [100_000_000,200_000_000] and len(set(child_due)) == 2 and plan_identity(plan) == ident
    # Actual lag after a partial does not change already/next due allocations.
    _ = ActualProgress(9600,19200,9600,9600)
    assert [a.tick_due_ns for a in overdue_allocations(plan,0,wake)] == child_due
    _service_transaction()


def test_catchup_children_keep_each_original_plan_deadline_and_partition_separately():
    plan = build_fixed_plan(0, 76800); due = overdue_allocations(plan, 0, 360_000_000); assert len(due) == 3
    wake = 360_000_000
    segs = [
        _seg("dispatch_tick1","service_gap",wake-1000,wake),
        _seg("catchup_child_1","consumer_service",wake,wake+120),
        _seg("catchup_child_2","consumer_service",wake+120,wake+300),
        _seg("catchup_child_3","consumer_service",wake+300,wake+450),
    ]
    a = _assert_partition(segs,wake-1000,wake+450)
    assert a.sum_ns == (wake+450)-(wake-1000)
    assert [(x.tick_index,x.cumulative_target,x.last_sample_due_ns) for x in due] == [(1,19200,100_000_000),(2,38400,200_000_000),(3,57600,300_000_000)]
    # A later child's later deadline cannot be used as the earliest child's deadline.
    assert [x.last_sample_due_ns for x in due] != [due[-1].last_sample_due_ns]*3


@pytest.mark.parametrize("changes,category,upstream,ns,reason", [
    ({}, UPSTREAM_WAIT, True, 700, None),
    ({"core_wait_start_ns":1100,"core_wait_end_ns":1050}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "WAIT_SEPARATION_INVALID"),
    ({"returned_ns":2000,"core_wait_start_ns":None}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "WAIT_SEPARATION_INCOMPLETE"),
    ({"separation_method":"untrusted_guess"}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "UNTRUSTED_WAIT_SEPARATION"),
    ({"buffer_bytes":4096}, BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT, False, None, None),
    ({"buffer_bytes":8192}, BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT, False, None, None),
    ({"state":"failed"}, TERMINAL_CLEANUP_WAIT, False, None, None),
    ({"state":"cancelling"}, TERMINAL_CLEANUP_WAIT, False, None, None),
    ({"state":"source_eof"}, TERMINAL_CLEANUP_WAIT, False, None, None),
    ({"state":"completed"}, TERMINAL_CLEANUP_WAIT, False, None, None),
    ({"thread_id":43,"role":ROLE_PRODUCER,"buffer_bytes":19200}, PRODUCER_BUFFER_FULL_WAIT, False, None, None),
    ({"thread_id":43,"role":ROLE_UNKNOWN}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "UNKNOWN_THREAD_ROLE"),
    ({"thread_id":43,"role":ROLE_UNKNOWN,"buffer_bytes":19200}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "UNKNOWN_THREAD_ROLE"),
    ({"thread_id":44,"role":ROLE_PRODUCER,"buffer_bytes":19200}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "UNTRUSTED_PRODUCER_ROLE"),
    ({"thread_id":43,"role":ROLE_OTHER,"buffer_bytes":19200}, OTHER_THREAD_WAIT, False, None, None),
    ({"thread_id":43,"role":ROLE_PRODUCER,"buffer_bytes":0}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "PRODUCER_WAIT_REASON_UNCONFIRMED"),
    ({"role":ROLE_UNKNOWN}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "ROLE_NOT_TRUSTED"),
    ({"reader_id":"reader-B"}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "CROSS_READER"),
    ({"condition_id":99999}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "CROSS_CONDITION"),
    ({"lock_owned_at_entry":False}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "SAME_LOCK_NOT_HELD"),
    ({"requested_bytes":2048}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "REQUEST_MISMATCH"),
    ({"entered_ns":None}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "MISSING_ENTERED_NS"),
    ({"returned_ns":None}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "MISSING_RETURNED_NS"),
    ({"state":None}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "MISSING_STATE"),
    ({"buffer_bytes":None}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "MISSING_BUFFER_BYTES"),
    ({"buffer_capacity_bytes":None}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "MISSING_BUFFER_CAPACITY_BYTES"),
    ({"timeout":0}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "INVALID_TIMEOUT"),
    ({"returned_ns":999}, WAIT_ATTRIBUTION_INDETERMINATE, False, None, "TIMESTAMPS_REVERSED"),
])
def test_wait_attribution_table_and_nonoverlap_partition(changes,category,upstream,ns,reason):
    obs = _obs(**changes); exp = _exp_for(obs)
    attr = attribute_wait(obs,**exp); summary = summarize_waits([obs],**exp)
    assert attr.category == category and attr.upstream is upstream and attr.upstream_wait_ns == ns
    assert attr.condition_wait_wall_ns == obs.condition_wait_wall_ns
    if reason is not None: assert attr.reason == reason
    if upstream:
        assert summary.status == UPSTREAM_WAIT and summary.upstream_wait_ns == ns and summary.condition_wait_wall_ns == 1000
    elif category == WAIT_ATTRIBUTION_INDETERMINATE:
        assert summary.status == WAIT_ATTRIBUTION_INDETERMINATE and summary.upstream_wait_ns is None
    else:
        assert summary.status == "NO_UPSTREAM_WAIT" and summary.upstream_wait_ns == 0
    _assert_obs_transaction(obs, attr)


def test_zero_one_and_multiple_waits_sum_only_validated_upstream_intervals():
    exp = _exp_for(_obs())
    empty = summarize_waits([],**exp); assert empty.status == "NO_UPSTREAM_WAIT" and empty.upstream_wait_ns == 0
    assert _assert_partition(partition_timeline(0,1000,[]),0,1000).sum_ns == 1000
    one = _obs(); assert summarize_waits([one],**exp).upstream_wait_ns == 700 and one.condition_wait_wall_ns == 1000
    two = [_obs(entered_ns=1000,returned_ns=2000), _obs(entered_ns=2100,returned_ns=4200)]
    summary = summarize_waits(two,**exp); assert summary.status == UPSTREAM_WAIT and summary.upstream_wait_ns == 2500 and summary.condition_wait_wall_ns == 3100
    pure=[o.core_wait_end_ns-o.core_wait_start_ns for o in two]; assert pure == [700,1800]
    special=[]
    for o in two: special += _obs_special(o,attribute_wait(o,**exp))
    segs = partition_timeline(900,4500,special); a = _assert_partition(segs,900,4500)
    assert sum(s.end_ns-s.start_ns for s in segs if s.kind=="upstream_wait") == sum(pure) == 2500 and a.sum_ns == 3600
    assert any(s.kind=="lock_reacquire" for s in segs)


def test_spurious_wake_and_timeout_retry_records_are_multiple_real_upstream_wait_intervals():
    # Spurious notify returns True but buffer still insufficient -> next real wait.
    spurious = [_obs(entered_ns=1000,returned_ns=2000,notified_or_woke=True), _obs(entered_ns=2100,returned_ns=4500,notified_or_woke=True)]
    exp = _exp_for(_obs())
    s = summarize_waits(spurious,**exp); assert s.status == UPSTREAM_WAIT and s.upstream_wait_ns == 2800 and s.wait_count == 2 and s.condition_wait_wall_ns == 3400
    # Timeout returns False while still short; retry is another actual wait, not erased by eventual full.
    retry = [_obs(entered_ns=500,returned_ns=1500,timeout=0.001,notified_or_woke=False), _obs(entered_ns=1600,returned_ns=3000,timeout=0.05,notified_or_woke=True)]
    s2 = summarize_waits(retry,**exp); assert s2.status == UPSTREAM_WAIT and s2.upstream_wait_ns == 1800 and s2.wait_count == 2 and s2.condition_wait_wall_ns == 2400
    for records in (spurious,retry):
        special=[]
        for o in records: special += _obs_special(o,attribute_wait(o,**exp))
        segs = partition_timeline(records[0].entered_ns-100,records[-1].returned_ns+100,special)
        _assert_partition(segs,records[0].entered_ns-100,records[-1].returned_ns+100)


def test_wait_overlap_duplicate_or_bad_timestamps_are_indeterminate_and_never_summed():
    exp = _exp_for(_obs())
    overlap = [_obs(entered_ns=1000,returned_ns=2000), _obs(entered_ns=1500,returned_ns=2500)]
    s = summarize_waits(overlap,**exp); assert s.status == WAIT_ATTRIBUTION_INDETERMINATE and s.upstream_wait_ns is None and s.reason == "WAIT_INTERVALS_OVERLAP"
    segs = [_seg("service_before","service",0,1500),_seg("overlapping_upstream_wait","upstream_wait",1000,2000),_seg("service_after","service",2000,3000)]
    a = validate_transaction(segs,0,3000); assert not a.ok and a.wait_overlaps_service and "OVERLAP_1" in a.reasons
    p = validate_transaction(partition_timeline(0,3000,[("upstream_wait",1000,2500),("upstream_wait",2000,2800)]),0,3000)
    assert not p.ok
    gap = [_seg("before","service",0,400),_seg("after","service",500,1000)]
    assert not validate_transaction(gap,0,1000).ok
    assert "GAP_1" in validate_transaction(gap,0,1000).reasons
    bad = [_seg("reverse","upstream_wait",500,499)]
    assert not validate_transaction(bad,500,499).ok


def test_observer_and_lock_service_segments_are_not_wait_and_do_not_change_upstream_sum():
    exp = _exp_for(_obs())
    obs = _obs(entered_ns=1000,returned_ns=2000); attr=attribute_wait(obs,**exp); s = summarize_waits([obs],**exp); assert s.upstream_wait_ns == 700 and s.condition_wait_wall_ns == 1000
    segs = partition_timeline(500,3500,[("lock_acquisition",500,550)]+_obs_special(obs,attr)+[("observer",2100,3100)])
    _assert_partition(segs,500,3500)
    assert [(x.kind,x.end_ns-x.start_ns) for x in segs if x.kind=="upstream_wait"] == [("upstream_wait",700)]
    assert sum(x.end_ns-x.start_ns for x in segs if x.kind=="lock_reacquire")==100
    # Observer grows to 800ns; only that segment changes, pure upstream attribution stays 700ns.
    segs2 = partition_timeline(500,3500,[("lock_acquisition",500,550)]+_obs_special(obs,attr)+[("observer",2100,2900)])
    _assert_partition(segs2,500,3500)
    assert summarize_waits([obs],**exp).upstream_wait_ns == 700
    assert sum(x.end_ns-x.start_ns for x in segs2 if x.kind=="observer") == 800


def _read_g2():
    raw = G2_REAL.read_bytes(); assert hashlib.sha256(raw).hexdigest() == G2_SHA
    return json.loads(raw)


def test_real_g2_historical_blocking_probe_exact_phases_wait_attribution_and_total():
    r = _read_g2(); m = r["modes"][0]; p = m["probes"][0]; w = p["condition_wait_calls"][0]
    t0,t1,t2,t3,t4,t5,t6,ta,tc = (p[k] for k in ("call_start_ns","lock_before_ns","lock_acquired_ns","try_completed_ns","lock_release_boundary_before_exit_ns","blocking_start_ns","blocking_end_ns","adapter_call_return_ns","call_return_ns"))
    we,wr = w["entered_ns"],w["returned_ns"]
    phases = [
        ("call_dispatch_pre_lock","service",t0,t1), ("initial_lock_acquisition","lock_service",t1,t2),
        ("initial_nonblocking_try","service",t2,t3), ("initial_try_finalize","finalization",t3,t4),
        ("exit_to_blocking_start","finalization",t4,t5), ("blocking_nonwait_before_wait","blocking_nonwait",t5,we),
        ("actual_condition_wait_wall","condition_wait_wall",we,wr), ("blocking_nonwait_after_wait","blocking_nonwait",wr,t6),
        ("after_block_and_adapter_finalize","finalization",t6,ta), ("adapter_to_caller_return","return_service",ta,tc),
    ]
    segs = [_seg(n,k,a,b) for n,k,a,b in phases]; audit = _assert_partition(segs,t0,tc)
    assert audit.sum_ns == p["read_duration_ns"] == 245_025_800
    assert t3-t2 == 18_100 and wr-we == w["duration_ns"] == 244_888_200 and (t6-t5)-(wr-we) == 40_500
    obs = WaitObservation(reader_id=p["lock_identity"],condition_id=p["lock_identity"],thread_id=w["thread_id"],state=p["before"][3],buffer_bytes=p["before"][2],
                          buffer_capacity_bytes=m["config"]["max_buffer_bytes"],requested_bytes=p["requested_bytes"],timeout=w["timeout"],entered_ns=we,returned_ns=wr,
                          lock_owned_at_entry=True,notified_or_woke=True,role=ROLE_CONSUMER)
    registry=WaitRoleRegistry(m["main_thread_id"])
    exp = dict(expected_consumer_thread_id=m["main_thread_id"],expected_reader_id=p["lock_identity"],expected_condition_id=p["lock_identity"],expected_requested_bytes=p["requested_bytes"],role_registry=registry)
    attr = attribute_wait(obs,**exp); assert attr.category == WAIT_ATTRIBUTION_INDETERMINATE and attr.reason == "WAIT_WALL_NOT_SEPARABLE" and attr.upstream_wait_ns is None
    assert obs.condition_wait_wall_ns == attr.condition_wait_wall_ns == 244_888_200
    summary = summarize_waits([obs],**exp); assert summary.status == WAIT_ATTRIBUTION_INDETERMINATE and summary.upstream_wait_ns is None and summary.condition_wait_wall_ns == 244_888_200
    assert obs.core_wait_start_ns is None and obs.lock_reacquire_start_ns is None and obs.separation_method is None
    # API shell/read-total are not upstream_wait; raw complete wait wall is diagnostic only.
    assert t6-t5 == 244_928_700 and p["read_duration_ns"] == 245_025_800
    assert p["read_duration_ns"] - obs.condition_wait_wall_ns == 137_600
    assert p["try_kind"] == "empty" and p["block_kind"] == "bytes" and p["actually_entered_condition_wait"] is True
    # Regression is read-only: hash before/after test remains exact.
    assert hashlib.sha256(G2_REAL.read_bytes()).hexdigest() == G2_SHA


class ToyReader:
    def __init__(self, *, capacity=8, buffer=0, requested=4, state="streaming", role_registry=None):
        self.reader_id="toy-reader-A"; self.capacity=capacity; self.buffer_bytes=buffer; self.requested_bytes=requested; self.state=state
        self.roles=role_registry if role_registry is not None else WaitRoleRegistry(threading.get_ident())
        self.cv=AuditedCondition(reader_id=self.reader_id,state_getter=lambda:self.state,buffer_getter=lambda:self.buffer_bytes,capacity_getter=lambda:self.capacity,
                                 requested_getter=lambda:self.requested_bytes,clock=time.perf_counter_ns,role_registry=self.roles)
    def expected(self, consumer_tid): return dict(expected_consumer_thread_id=consumer_tid,expected_reader_id=self.reader_id,expected_condition_id=self.cv.condition_id,expected_requested_bytes=self.requested_bytes,role_registry=self.roles)


def _wait_partition(reader,start,end,records,tid):
    summary = summarize_waits(records,**reader.expected(tid))
    special=[]
    for o in records:
        a=attribute_wait(o,**reader.expected(tid)); special += _obs_special(o,a)
    segs=partition_timeline(start,end,special); _assert_partition(segs,start,end)
    if summary.upstream_wait_ns is not None:
        assert sum(s.end_ns-s.start_ns for s in segs if s.kind=="upstream_wait")==summary.upstream_wait_ns
    else:
        assert sum(s.end_ns-s.start_ns for s in segs if s.kind=="upstream_wait")==0
    if summary.condition_wait_wall_ns is not None:
        assert sum(s.end_ns-s.start_ns for s in segs if s.kind in ("condition_wait_wall","condition_wait_pre","condition_wait_post","lock_reacquire","wait_core_not_upstream"))==summary.condition_wait_wall_ns
    return summary,segs


def test_real_condition_wrapper_zero_wait_full_buffer_is_no_upstream_wait():
    r=ToyReader(buffer=4,requested=4); tid=threading.get_ident(); t0=time.perf_counter_ns()
    with r.cv:
        consumed=min(r.requested_bytes,r.buffer_bytes); r.buffer_bytes-=consumed
    t1=time.perf_counter_ns(); rec=r.cv.snapshot(); assert rec==()
    summary=summarize_waits(rec,**r.expected(tid)); assert summary.status=="NO_UPSTREAM_WAIT" and summary.upstream_wait_ns==0
    _assert_partition([_seg("full_read_service","read_service",t0,t1)],t0,t1)


def test_real_condition_wrapper_one_wait_producer_fills_and_records_same_lock_metadata():
    r=ToyReader(buffer=0,requested=4); tid=threading.get_ident(); start=threading.Event()
    def producer():
        assert start.wait(1.0)
        with r.cv:
            r.buffer_bytes+=4; r.cv.notify_all()
    th=threading.Thread(target=producer,name="g1-toy-producer"); th.start(); t0=time.perf_counter_ns()
    with r.cv:
        start.set(); woke=r.cv.wait(timeout=1.0); assert r.buffer_bytes==4
    t1=time.perf_counter_ns(); th.join(1.0); assert not th.is_alive()
    rec=r.cv.snapshot(); assert len(rec)==1 and woke is True
    o=rec[0]; assert (o.reader_id,o.condition_id,o.thread_id,o.state,o.buffer_bytes,o.buffer_capacity_bytes,o.requested_bytes,o.timeout,o.lock_owned_at_entry)==(r.reader_id,r.cv.condition_id,tid,"streaming",0,r.capacity,r.requested_bytes,1.0,True)
    assert o.role==ROLE_CONSUMER and o.entered_ns<=o.returned_ns and o.condition_wait_wall_ns==o.returned_ns-o.entered_ns>0
    assert o.core_wait_start_ns is None and o.lock_reacquire_start_ns is None and o.separation_method is None
    summary,segs=_wait_partition(r,t0,t1,rec,tid); assert summary.status==WAIT_ATTRIBUTION_INDETERMINATE and summary.upstream_wait_ns is None and summary.reason=="WAIT_WALL_NOT_SEPARABLE" and summary.condition_wait_wall_ns==o.condition_wait_wall_ns>0
    assert "upstream_wait" not in [s.kind for s in segs] and any(s.kind=="condition_wait_wall" for s in segs)


def test_real_condition_wrapper_spurious_notify_then_fill_keeps_two_wall_only_waits():
    r=ToyReader(buffer=0,requested=4); tid=threading.get_ident(); started=threading.Event(); first_wake=threading.Event()
    def producer():
        assert started.wait(1.0)
        with r.cv: r.cv.notify_all()  # spurious: no data
        assert first_wake.wait(1.0)
        with r.cv: r.buffer_bytes+=4; r.cv.notify_all()
    th=threading.Thread(target=producer,name="g1-spurious-producer"); th.start(); t0=time.perf_counter_ns(); waits=0
    with r.cv:
        started.set()
        while r.buffer_bytes<r.requested_bytes:
            woke=r.cv.wait(timeout=1.0); waits+=1; assert woke is True
            if waits==1: first_wake.set()
        assert waits==2
    t1=time.perf_counter_ns(); th.join(1.0); rec=r.cv.snapshot(); assert len(rec)==2
    summary,segs=_wait_partition(r,t0,t1,rec,tid); assert summary.status==WAIT_ATTRIBUTION_INDETERMINATE and summary.categories==(WAIT_ATTRIBUTION_INDETERMINATE,WAIT_ATTRIBUTION_INDETERMINATE) and summary.reason=="WAIT_WALL_NOT_SEPARABLE"
    assert summary.upstream_wait_ns is None and summary.condition_wait_wall_ns==sum(o.returned_ns-o.entered_ns for o in rec)>0
    assert [s.kind for s in segs].count("condition_wait_wall")==2 and "upstream_wait" not in [s.kind for s in segs]


def test_real_condition_wrapper_timeout_then_retry_fill_records_both_waits():
    r=ToyReader(buffer=0,requested=4); tid=threading.get_ident(); start_second=threading.Event()
    def producer():
        assert start_second.wait(1.0)
        with r.cv: r.buffer_bytes+=4; r.cv.notify_all()
    th=threading.Thread(target=producer,name="g1-timeout-producer"); th.start(); t0=time.perf_counter_ns()
    with r.cv:
        first=r.cv.wait(timeout=0.005)  # real timeout, no data; retry is a new wait
        assert first is False and r.buffer_bytes==0
        start_second.set(); second=r.cv.wait(timeout=1.0); assert second is True and r.buffer_bytes==4
    t1=time.perf_counter_ns(); th.join(1.0); rec=r.cv.snapshot(); assert len(rec)==2
    assert rec[0].notified_or_woke is False and rec[1].notified_or_woke is True
    summary,segs=_wait_partition(r,t0,t1,rec,tid); assert summary.status==WAIT_ATTRIBUTION_INDETERMINATE and summary.upstream_wait_ns is None and summary.reason=="WAIT_WALL_NOT_SEPARABLE"
    assert summary.condition_wait_wall_ns==sum(o.returned_ns-o.entered_ns for o in rec)>0
    assert all(a.category==WAIT_ATTRIBUTION_INDETERMINATE and a.reason=="WAIT_WALL_NOT_SEPARABLE" and a.upstream_wait_ns is None for a in (attribute_wait(o,**r.expected(tid)) for o in rec))
    assert "upstream_wait" not in [s.kind for s in segs]


def test_real_condition_wrapper_buffer_sufficient_wait_is_not_upstream():
    r=ToyReader(buffer=4,requested=4); tid=threading.get_ident(); t0=time.perf_counter_ns()
    with r.cv: woke=r.cv.wait(timeout=0.005)
    t1=time.perf_counter_ns(); rec=r.cv.snapshot(); assert len(rec)==1 and woke is False
    attr=attribute_wait(rec[0],**r.expected(tid)); assert attr.category==BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT and attr.upstream_wait_ns is None and attr.condition_wait_wall_ns==rec[0].condition_wait_wall_ns>0
    summary,segs=_wait_partition(r,t0,t1,rec,tid); assert summary.status=="NO_UPSTREAM_WAIT" and summary.upstream_wait_ns==0 and summary.condition_wait_wall_ns==rec[0].condition_wait_wall_ns>0
    assert [s.kind for s in segs].count("upstream_wait")==0


def test_real_condition_wrapper_producer_buffer_full_wait_is_not_upstream():
    r=ToyReader(capacity=8,buffer=8,requested=4); consumer_tid=threading.get_ident(); box={}
    def producer():
        r.roles.register_producer(threading.get_ident())
        box["t0"]=time.perf_counter_ns()
        with r.cv: box["woke"]=r.cv.wait(timeout=0.005)  # buffer full producer; no notify -> real timeout
        box["t1"]=time.perf_counter_ns(); box["tid"]=threading.get_ident()
    th=threading.Thread(target=producer,name="g1-buffer-full-producer"); th.start(); th.join(1.0); assert not th.is_alive()
    rec=r.cv.snapshot(); assert len(rec)==1 and rec[0].thread_id==box["tid"]!=consumer_tid and box["woke"] is False
    assert rec[0].role==ROLE_PRODUCER and r.roles.role_of(rec[0].thread_id)==ROLE_PRODUCER
    attr=attribute_wait(rec[0],**r.expected(consumer_tid)); assert attr.category==PRODUCER_BUFFER_FULL_WAIT and attr.upstream is False and rec[0].buffer_bytes==r.capacity and attr.condition_wait_wall_ns==rec[0].condition_wait_wall_ns>0
    summary,segs=_wait_partition(r,box["t0"],box["t1"],rec,consumer_tid); assert summary.status=="NO_UPSTREAM_WAIT" and summary.upstream_wait_ns==0 and summary.condition_wait_wall_ns==rec[0].condition_wait_wall_ns>0
    assert "upstream_wait" not in [s.kind for s in segs]


@pytest.mark.parametrize("state",["failed","cancelling","source_eof","completed"])
def test_real_condition_wrapper_terminal_cleanup_wait_is_not_upstream(state):
    r=ToyReader(buffer=0,requested=4,state=state); tid=threading.get_ident(); t0=time.perf_counter_ns()
    with r.cv: woke=r.cv.wait(timeout=0.005)
    t1=time.perf_counter_ns(); rec=r.cv.snapshot(); assert len(rec)==1 and woke is False
    attr=attribute_wait(rec[0],**r.expected(tid)); assert attr.category==TERMINAL_CLEANUP_WAIT and attr.upstream is False and attr.upstream_wait_ns is None and attr.condition_wait_wall_ns==rec[0].condition_wait_wall_ns>0
    summary,segs=_wait_partition(r,t0,t1,rec,tid); assert summary.status=="NO_UPSTREAM_WAIT" and summary.upstream_wait_ns==0 and summary.condition_wait_wall_ns==rec[0].condition_wait_wall_ns>0
    assert "upstream_wait" not in [s.kind for s in segs]


def _hold_until_released(r, release, ready):
    with r.cv:
        ready.set(); assert release.wait(1.0)


def test_real_condition_lock_contention_and_after_block_reacquire_are_not_upstream_wait():
    r=ToyReader(buffer=4,requested=4); tid=threading.get_ident(); t0=time.perf_counter_ns(); timing=[]
    for phase in ("initial_lock","after_block_reacquire"):
        ready=threading.Event(); release=threading.Event()
        holder=threading.Thread(target=_hold_until_released,args=(r,release,ready),name="g1-hold-"+phase); holder.start(); assert ready.wait(1.0)
        def releaser(rel=release):
            time.sleep(0.012); rel.set()
        rt=threading.Thread(target=releaser,name="g1-release-"+phase); rt.start()
        tb=time.perf_counter_ns()
        with r.cv:
            ta=time.perf_counter_ns(); assert r.buffer_bytes==4
        rt.join(1.0); holder.join(1.0); assert not holder.is_alive() and not rt.is_alive()
        timing.append((phase,tb,ta)); assert ta>tb
        if phase=="initial_lock": time.sleep(0.001)
    t1=time.perf_counter_ns(); rec=r.cv.snapshot(); assert rec==()
    summary=summarize_waits(rec,**r.expected(tid)); assert summary.status=="NO_UPSTREAM_WAIT" and summary.upstream_wait_ns==0
    special=[("lock_acquisition" if n=="initial_lock" else "after_block_lock_acquisition",s,e) for n,s,e in timing]
    segs=partition_timeline(t0,t1,special); _assert_partition(segs,t0,t1)
    assert [s.kind for s in segs if s.kind in ("lock_acquisition","after_block_lock_acquisition")]==["lock_acquisition","after_block_lock_acquisition"]
    assert "upstream_wait" not in [s.kind for s in segs]


def test_real_condition_wrapper_observer_busy_time_is_separate_and_does_not_inflate_wait():
    r=ToyReader(buffer=0,requested=4); tid=threading.get_ident(); start=threading.Event()
    def producer():
        assert start.wait(1.0)
        with r.cv: r.buffer_bytes+=4; r.cv.notify_all()
    th=threading.Thread(target=producer,name="g1-observer-producer"); th.start(); t0=time.perf_counter_ns()
    with r.cv:
        start.set(); woke=r.cv.wait(timeout=1.0); assert woke is True
    t_read=time.perf_counter_ns(); th.join(1.0); rec=r.cv.snapshot(); assert len(rec)==1
    obs_start=time.perf_counter_ns()
    while time.perf_counter_ns()-obs_start < 300_000: pass
    obs_end=time.perf_counter_ns(); t_end=time.perf_counter_ns(); obs_duration=obs_end-obs_start; assert obs_duration>=300_000
    exp=r.expected(tid); summary=summarize_waits(rec,**exp); assert summary.status==WAIT_ATTRIBUTION_INDETERMINATE and summary.reason=="WAIT_WALL_NOT_SEPARABLE"
    wait_duration=rec[0].returned_ns-rec[0].entered_ns; assert summary.upstream_wait_ns is None and summary.condition_wait_wall_ns==wait_duration>0
    segs=partition_timeline(t0,t_end,[("condition_wait_wall",rec[0].entered_ns,rec[0].returned_ns),("observer",obs_start,obs_end)])
    _assert_partition(segs,t0,t_end)
    assert sum(s.end_ns-s.start_ns for s in segs if s.kind=="observer")==obs_duration
    assert sum(s.end_ns-s.start_ns for s in segs if s.kind=="condition_wait_wall")==wait_duration
    assert "upstream_wait" not in [s.kind for s in segs]


def test_real_condition_wait_includes_thread_delayed_release_and_reacquire_wall_is_not_pure_upstream():
    """Producer notifies early but keeps the RLock for15ms; waiter cannot reacquire until release."""
    r=ToyReader(buffer=0,requested=4); tid=threading.get_ident(); start=threading.Event()
    def producer():
        assert start.wait(1.0)
        with r.cv:
            r.buffer_bytes+=4; r.cv.notify_all()
            time.sleep(0.015)  # producer still holds the same lock after notification
    th=threading.Thread(target=producer,name="g1-delayed-release-producer"); th.start(); t0=time.perf_counter_ns()
    with r.cv:
        start.set(); woke=r.cv.wait(timeout=1.0); assert woke is True and r.buffer_bytes==4
    t1=time.perf_counter_ns(); th.join(1.0); assert not th.is_alive()
    rec=r.cv.snapshot(); assert len(rec)==1; o=rec[0]
    assert o.role==ROLE_CONSUMER and o.notified_or_woke is True
    wall=o.condition_wait_wall_ns; assert wall==o.returned_ns-o.entered_ns and wall>=10_000_000
    assert o.core_wait_start_ns is None and o.lock_reacquire_start_ns is None and o.separation_method is None
    attr=attribute_wait(o,**r.expected(tid)); assert attr.category==WAIT_ATTRIBUTION_INDETERMINATE and attr.reason=="WAIT_WALL_NOT_SEPARABLE"
    assert attr.condition_wait_wall_ns==wall and attr.upstream_wait_ns is None
    summary,segs=_wait_partition(r,t0,t1,rec,tid); assert summary.status==WAIT_ATTRIBUTION_INDETERMINATE and summary.upstream_wait_ns is None and summary.condition_wait_wall_ns==wall
    assert sum(s.end_ns-s.start_ns for s in segs if s.kind=="condition_wait_wall")==wall
    assert "upstream_wait" not in [s.kind for s in segs]


def test_separated_core_wait_and_lock_reacquire_intervals_are_disjoint_and_sum_to_wall():
    exp=_exp_for(_obs()); obs=_obs(); attr=attribute_wait(obs,**exp); summary=summarize_waits([obs],**exp)
    assert attr.category==UPSTREAM_WAIT and attr.upstream_wait_ns==700 and attr.condition_wait_wall_ns==1000
    assert summary.status==UPSTREAM_WAIT and summary.upstream_wait_ns==700 and summary.condition_wait_wall_ns==1000
    cs,ce,rs,re=obs.core_wait_start_ns,obs.core_wait_end_ns,obs.lock_reacquire_start_ns,obs.lock_reacquire_end_ns
    assert (cs,ce,rs,re)==(1100,1800,1800,1850) and ce-cs==700 and re-rs==50 and ce<=rs
    segs=partition_timeline(obs.entered_ns,obs.returned_ns,_obs_special(obs,attr)); audit=_assert_partition(segs,obs.entered_ns,obs.returned_ns)
    assert sum(s.end_ns-s.start_ns for s in segs if s.kind=="upstream_wait")==700
    assert sum(s.end_ns-s.start_ns for s in segs if s.kind=="lock_reacquire")==50
    assert sum(s.end_ns-s.start_ns for s in segs)==audit.sum_ns==obs.condition_wait_wall_ns==1000
    assert 700 != 1000 and 700+50 <1000  # pre/post Python scheduling account for remaining wall, not upstream wait


def test_unseparable_deterministic_wall_preserves_diagnostic_but_returns_null_pure_upstream():
    obs=_obs(core_wait_start_ns=None,core_wait_end_ns=None,lock_reacquire_start_ns=None,lock_reacquire_end_ns=None,separation_method=None)
    exp=_exp_for(obs); attr=attribute_wait(obs,**exp); summary=summarize_waits([obs],**exp)
    assert attr.category==WAIT_ATTRIBUTION_INDETERMINATE and attr.reason=="WAIT_WALL_NOT_SEPARABLE"
    assert attr.upstream is False and attr.upstream_wait_ns is None and attr.condition_wait_wall_ns==1000
    assert summary.status==WAIT_ATTRIBUTION_INDETERMINATE and summary.upstream_wait_ns is None and summary.condition_wait_wall_ns==1000
    segs=partition_timeline(500,2700,[("condition_wait_wall",obs.entered_ns,obs.returned_ns)]); _assert_partition(segs,500,2700)
    assert sum(s.end_ns-s.start_ns for s in segs if s.kind=="condition_wait_wall")==1000


def test_role_registry_unknown_and_forged_producer_never_become_producer_full_wait():
    registry=WaitRoleRegistry(42); exp=dict(expected_consumer_thread_id=42,expected_reader_id="reader-A",expected_condition_id=12345,expected_requested_bytes=4096,role_registry=registry)
    unknown=_obs(thread_id=43,role=ROLE_UNKNOWN,buffer_bytes=19200)
    u=attribute_wait(unknown,**exp); assert u.category==WAIT_ATTRIBUTION_INDETERMINATE and u.reason=="UNKNOWN_THREAD_ROLE" and u.upstream_wait_ns is None
    forged=_obs(thread_id=44,role=ROLE_PRODUCER,buffer_bytes=19200)
    f=attribute_wait(forged,**exp); assert f.category==WAIT_ATTRIBUTION_INDETERMINATE and f.reason=="UNTRUSTED_PRODUCER_ROLE" and f.upstream_wait_ns is None
    registry.register_producer(43)
    trusted=_obs(thread_id=43,role=ROLE_PRODUCER,buffer_bytes=19200)
    t=attribute_wait(trusted,**exp); assert t.category==PRODUCER_BUFFER_FULL_WAIT and t.upstream is False and t.upstream_wait_ns is None
    assert summarize_waits([unknown],**exp).status==WAIT_ATTRIBUTION_INDETERMINATE
    assert summarize_waits([forged],**exp).status==WAIT_ATTRIBUTION_INDETERMINATE
    assert summarize_waits([trusted],**exp).status=="NO_UPSTREAM_WAIT" and summarize_waits([trusted],**exp).upstream_wait_ns==0
    for obs in (unknown,forged,trusted): _assert_obs_transaction(obs,attribute_wait(obs,**exp))


class _SignallingRoleRegistry(WaitRoleRegistry):
    """Test registry that signals when wait-entry role lookup occurs."""
    def __init__(self, consumer_thread_id):
        super().__init__(consumer_thread_id); self.snapshot_event=threading.Event(); self._call_lock=threading.Lock(); self._calls={}
    def role_of(self, thread_id):
        role=super().role_of(thread_id)
        caller=threading.get_ident()
        with self._call_lock:
            if thread_id is not None and thread_id==caller: self._calls[thread_id]=self._calls.get(thread_id,0)+1
        if thread_id is not None and thread_id==caller and thread_id!=self._consumer: self.snapshot_event.set()
        return role
    def calls_from(self, thread_id):
        with self._call_lock: return self._calls.get(thread_id,0)


def test_wait_role_is_entry_snapshot_when_other_changes_to_producer_while_real_waiting():
    main_tid=threading.get_ident(); registry=_SignallingRoleRegistry(main_tid)
    r=ToyReader(capacity=8,buffer=8,requested=4,role_registry=registry); ready=threading.Event(); box={}
    def waiting_thread():
        tid=threading.get_ident(); box["tid"]=tid; registry.register_other(tid)  # explicit entry role OTHER
        with r.cv:
            ready.set(); box["woke"]=r.cv.wait(timeout=2.0)
        box["returned"]=True
    th=threading.Thread(target=waiting_thread,name="g111-entry-other"); th.start()
    assert ready.wait(1.0) and registry.snapshot_event.wait(1.0)
    # Acquiring this same RLock is possible only after the waiting thread has
    # really entered threading.Condition.wait and released the lock.
    with r.cv:
        assert registry.role_of(box["tid"])==ROLE_OTHER
        registry.register_producer(box["tid"])  # change AFTER entry snapshot, while really waiting
        assert registry.role_of(box["tid"])==ROLE_PRODUCER
        r.cv.notify_all()
    th.join(2.0); assert not th.is_alive() and box.get("returned") is True and box.get("woke") is True
    rec=r.cv.snapshot(); assert len(rec)==1; o=rec[0]
    assert o.role==ROLE_OTHER and registry.role_of(o.thread_id)==ROLE_PRODUCER and o.role!=registry.role_of(o.thread_id)
    assert registry.calls_from(o.thread_id)==1  # one lookup at entry, none after wake/return
    assert o.condition_wait_wall_ns==o.returned_ns-o.entered_ns>0 and o.core_wait_start_ns is None and o.lock_reacquire_start_ns is None
    attr=attribute_wait(o,**r.expected(main_tid))
    assert attr.category==WAIT_ATTRIBUTION_INDETERMINATE and attr.reason=="ROLE_NOT_TRUSTED" and attr.upstream is False and attr.upstream_wait_ns is None
    assert attr.condition_wait_wall_ns==o.condition_wait_wall_ns>0
    summary,segs=_wait_partition(r,o.entered_ns-1,o.returned_ns+1,rec,main_tid)
    assert summary.status==WAIT_ATTRIBUTION_INDETERMINATE and summary.upstream_wait_ns is None and "upstream_wait" not in [s.kind for s in segs]


def test_wait_role_stays_entry_producer_when_registry_changed_to_other_during_real_wait():
    main_tid=threading.get_ident(); registry=_SignallingRoleRegistry(main_tid)
    r=ToyReader(capacity=8,buffer=8,requested=4,role_registry=registry); ready=threading.Event(); box={}
    def waiting_thread():
        tid=threading.get_ident(); box["tid"]=tid; registry.register_producer(tid)  # explicit entry role PRODUCER
        with r.cv:
            ready.set(); box["woke"]=r.cv.wait(timeout=2.0)
        box["returned"]=True
    th=threading.Thread(target=waiting_thread,name="g111-entry-producer"); th.start()
    assert ready.wait(1.0) and registry.snapshot_event.wait(1.0)
    with r.cv:
        assert registry.role_of(box["tid"])==ROLE_PRODUCER
        registry.register_other(box["tid"])  # change AFTER entry snapshot, while really waiting
        assert registry.role_of(box["tid"])==ROLE_OTHER
        r.cv.notify_all()
    th.join(2.0); assert not th.is_alive() and box.get("returned") is True and box.get("woke") is True
    rec=r.cv.snapshot(); assert len(rec)==1; o=rec[0]
    assert o.role==ROLE_PRODUCER and registry.role_of(o.thread_id)==ROLE_OTHER and o.role!=registry.role_of(o.thread_id)
    assert registry.calls_from(o.thread_id)==1
    assert o.condition_wait_wall_ns==o.returned_ns-o.entered_ns>0 and o.core_wait_start_ns is None and o.lock_reacquire_start_ns is None
    attr=attribute_wait(o,**r.expected(main_tid))
    assert attr.category==WAIT_ATTRIBUTION_INDETERMINATE and attr.reason=="UNTRUSTED_PRODUCER_ROLE" and attr.upstream is False and attr.upstream_wait_ns is None
    assert attr.condition_wait_wall_ns==o.condition_wait_wall_ns>0
    summary,segs=_wait_partition(r,o.entered_ns-1,o.returned_ns+1,rec,main_tid)
    assert summary.status==WAIT_ATTRIBUTION_INDETERMINATE and summary.upstream_wait_ns is None and "upstream_wait" not in [s.kind for s in segs]
