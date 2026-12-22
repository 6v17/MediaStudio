"""Stage S.6.4 deterministic fixed-plan/overdue/ledger/capacity tests (no MLT)."""
from __future__ import annotations

import ast
from dataclasses import replace
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path: sys.path.insert(0, str(ROOT / "scripts"))
from s6_2_g1_timing import build_fixed_plan, plan_identity
from s6_4_fixed_acceptance import (
    MAX_READ_ROWS, MAX_WAIT_RECORDS, MAX_RESOURCE_SAMPLES, MAX_FINAL_JSON_BYTES, OFFICIAL_EXPECTED_BYTES,
    SUPPLY_OK_FULL, SUPPLY_PARTIAL, SUPPLY_TIMEOUT_SHORT, SUPPLY_EMPTY, SUPPLY_EARLY_EOF, SUPPLY_PROVIDER_FAILURE, SUPPLY_BLOCKING_WAIT_FULL,
    BoundedRecords, FixedPlanCursor, validate_ledger, validate_play_preconditions, evidence_capacity_check,
)

T = 100_000_000
OFFICIAL = build_fixed_plan(0, OFFICIAL_EXPECTED_BYTES, tick_ns=T, bps=192_000)
SMALL = build_fixed_plan(0, 7 * 19_200, tick_ns=T, bps=192_000)


def _full_cursor(plan=OFFICIAL, *, call_starts=None, returns=None, classifications=None, causes=None):
    c = FixedPlanCursor(plan); rows = []
    for a in plan:
        i = a.tick_index; start = a.tick_due_ns if call_starts is None else call_starts.get(i, a.tick_due_ns)
        end = start + 100_000
        ret = 19_200 if returns is None else returns.get(i, 19_200)
        cls = SUPPLY_OK_FULL if classifications is None else classifications.get(i, SUPPLY_OK_FULL)
        cause = () if causes is None else tuple(causes.get(i, ()))
        rows.append(c.execute_read(call_start_ns=start, call_return_ns=end, returned_bytes=ret, supply_classification=cls, wait_entry_causes=cause))
    return c, rows


def test_official_plan_3000_immutable_fixed_fields_and_order():
    assert len(OFFICIAL) == 3000 and all(a.nominal_bytes == 19200 and a.cumulative_target == 19200 * a.tick_index for a in OFFICIAL)
    assert [a.tick_index for a in OFFICIAL] == list(range(1, 3001))
    assert OFFICIAL[4].cumulative_target == 96000 and OFFICIAL[5].cumulative_target == 115200 and OFFICIAL[6].cumulative_target == 134400
    assert all(a.tick_due_ns == a.tick_index * T and a.last_sample_due_ns == a.tick_index * T for a in OFFICIAL)
    assert plan_identity(OFFICIAL) == plan_identity(tuple(OFFICIAL)); assert OFFICIAL[-1].cumulative_target == 57_600_000


def test_normal_3000_ticks_execute_original_order_without_overdue():
    c, rows = _full_cursor()
    assert len(rows) == 3000 and c.next_index == 3000 and c.rows.overflow_count == 0
    assert [r.tick_index for r in rows] == list(range(1, 3001)) == [r.execution_index for r in rows]
    assert all(r.requested_bytes == r.nominal_bytes == 19200 and r.credited_tick_indices == (r.tick_index,) for r in rows)
    assert all(not r.overdue and not r.catch_up_execution and r.dispatch_late_ns == 0 for r in rows)
    v = c.validate(OFFICIAL); assert v.ok, v.reasons; assert v.hard_supply_events == (); assert c.hard_supply_events == []


def test_single_overdue_tick_uses_call_start_original_due_only():
    start = {3: SMALL[2].tick_due_ns + 500_000}; c, rows = _full_cursor(SMALL, call_starts=start)
    r = rows[2]; assert r.tick_index == 3 and r.original_tick_due_ns == SMALL[2].tick_due_ns
    assert r.call_start_ns == SMALL[2].tick_due_ns + 500_000 and r.overdue is True and r.catch_up_execution is True and r.dispatch_late_ns == 500_000
    assert all(not rows[i].overdue for i in (0, 1, 3, 4, 5, 6)); v = c.validate(SMALL); assert v.ok and v.hard_supply_events == ()


def test_multiple_overdue_execute_consecutively_original_order_each_19200():
    wake = SMALL[4].tick_due_ns + 50_000  # A5 due time +50us; A2..A5 all overdue at same wake
    starts = {i: wake for i in (2, 3, 4, 5)}; c, rows = _full_cursor(SMALL, call_starts=starts)
    got = rows[1:5]
    assert [r.tick_index for r in got] == [2, 3, 4, 5] and [r.execution_index for r in got] == [2, 3, 4, 5]
    assert all(r.requested_bytes == 19200 and r.nominal_bytes == 19200 and r.returned_bytes == 19200 and r.credited_tick_indices == (r.tick_index,) for r in got)
    assert [r.call_start_ns for r in got] == [wake] * 4
    assert [r.original_tick_due_ns for r in got] == [a.tick_due_ns for a in SMALL[1:5]]
    assert [r.dispatch_late_ns for r in got] == [wake - a.tick_due_ns for a in SMALL[1:5]]
    assert all(r.overdue and r.catch_up_execution for r in got)
    assert c.validate(SMALL).ok and c.hard_supply_events == []


def test_A5_partial_then_A6_A7_full_keeps_hard_event_latched_and_no_request_growth():
    c = FixedPlanCursor(SMALL); rows = []
    for a in SMALL:
        i = a.tick_index; ret = 9600 if i == 5 else 19200; cls = SUPPLY_PARTIAL if i == 5 else SUPPLY_OK_FULL
        rows.append(c.execute_read(call_start_ns=a.tick_due_ns, call_return_ns=a.tick_due_ns + 100_000, returned_bytes=ret, supply_classification=cls))
    assert [r.supply_classification for r in rows[4:7]] == [SUPPLY_PARTIAL, SUPPLY_OK_FULL, SUPPLY_OK_FULL]
    assert all(r.requested_bytes == 19200 for r in rows[5:7]); assert all(r.credited_tick_indices == (r.tick_index,) for r in rows[5:7])
    assert c.hard_supply_events == [{"tick_index": 5, "classification": SUPPLY_PARTIAL, "wait_entry_causes": []}]
    v = c.validate(SMALL); assert v.ok and v.hard_supply_events == (5,)


def test_full_read_with_upstream_shortage_wait_is_hard_and_cannot_be_cleared_later():
    causes = {5: ("UPSTREAM_WAIT_CAUSE_CONFIRMED_BY_ENTRY_METADATA_PURE_DURATION_INDETERMINATE",)}
    classes = {5: SUPPLY_BLOCKING_WAIT_FULL}; c, rows = _full_cursor(SMALL, classifications=classes, causes=causes)
    assert rows[4].returned_bytes == 19200 and rows[4].supply_classification == SUPPLY_BLOCKING_WAIT_FULL
    assert all(r.supply_classification == SUPPLY_OK_FULL for r in rows[5:7])
    assert [e["tick_index"] for e in c.hard_supply_events] == [5]; v = c.validate(SMALL); assert v.ok and v.hard_supply_events == (5,)


@pytest.mark.parametrize("ret,cls,reason", [
    (None, SUPPLY_TIMEOUT_SHORT, "TIMEOUT"), (0, SUPPLY_EMPTY, "EMPTY"), (None, SUPPLY_PROVIDER_FAILURE, "PROVIDER_FAILURE"), (0, SUPPLY_EARLY_EOF, "EARLY_EOF"),
])
def test_timeout_empty_provider_failure_early_eof_recorded_and_hard_latched(ret, cls, reason):
    c = FixedPlanCursor(SMALL); rows = []
    for a in SMALL:
        i = a.tick_index
        if i == 5: rows.append(c.execute_read(call_start_ns=a.tick_due_ns, call_return_ns=a.tick_due_ns + 50_000, returned_bytes=ret, supply_classification=cls))
        else: rows.append(c.execute_read(call_start_ns=a.tick_due_ns, call_return_ns=a.tick_due_ns + 50_000, returned_bytes=19200, supply_classification=SUPPLY_OK_FULL))
    assert rows[4].returned_bytes == ret and rows[4].supply_classification == cls
    assert [e["tick_index"] for e in c.hard_supply_events] == [5]
    v = c.validate(SMALL); assert v.ok and v.hard_supply_events == (5,)


def test_retry_same_tick_duplicate_rejected():
    c, rows = _full_cursor(SMALL); bad = list(rows) + [replace(rows[1], execution_index=8)]
    v = validate_ledger(SMALL, bad, original_identity=c.initial_identity)
    assert not v.ok and "DUPLICATE_TICK:2" in v.reasons and "READ_COUNT_MISMATCH:8!=7" in v.reasons


@pytest.mark.parametrize("kind", ["missing", "duplicate", "out_of_order"])
def test_missing_duplicate_out_of_order_tick_rejected(kind):
    c, rows = _full_cursor(SMALL)
    if kind == "missing": bad = rows[:2] + rows[3:]
    elif kind == "duplicate": bad = rows[:2] + [rows[1]] + rows[2:]
    else: bad = [rows[0], rows[2], rows[1]] + rows[3:]
    v = validate_ledger(SMALL, bad, original_identity=c.initial_identity)
    assert not v.ok
    if kind == "missing": assert any(r.startswith("MISSING_TICKS") for r in v.reasons)
    if kind == "duplicate": assert any(r.startswith("DUPLICATE_TICK") for r in v.reasons)
    if kind == "out_of_order": assert any(r.startswith("OUT_OF_ORDER") for r in v.reasons)


def test_request_enlargement_merge_and_return_split_rejected():
    c, rows = _full_cursor(SMALL); ident = c.initial_identity
    enlarged = list(rows); enlarged[1] = replace(enlarged[1], requested_bytes=38400)
    v = validate_ledger(SMALL, enlarged, original_identity=ident); assert not v.ok and any(r.startswith("REQUEST_NOT_FIXED_19200") for r in v.reasons)
    merged = list(rows); merged[1] = replace(merged[1], requested_bytes=38400, returned_bytes=38400)
    v2 = validate_ledger(SMALL, merged, original_identity=ident); assert not v2.ok and any(r.startswith("REQUEST_NOT_FIXED_19200") for r in v2.reasons)
    oversize = list(rows); oversize[1] = replace(oversize[1], returned_bytes=38400)
    v3 = validate_ledger(SMALL, oversize, original_identity=ident); assert not v3.ok and any(r.startswith("RETURN_BYTES_INVALID") for r in v3.reasons)
    split = list(rows); split[1] = replace(split[1], credited_tick_indices=(2, 3))
    v4 = validate_ledger(SMALL, split, original_identity=ident); assert not v4.ok and any(r.startswith("CREDITED_TICKS_NOT_SINGLETON") for r in v4.reasons)


def test_deadline_C_and_plan_identity_modifications_fail_closed():
    c, rows = _full_cursor(SMALL); ident = c.initial_identity
    due = list(rows); due[2] = replace(due[2], original_tick_due_ns=due[2].original_tick_due_ns + 1)
    v = validate_ledger(SMALL, due, original_identity=ident); assert not v.ok and any(r.startswith("ORIGINAL_TICK_DUE_MISMATCH") for r in v.reasons)
    ck = list(rows); ck[2] = replace(ck[2], cumulative_target=ck[2].cumulative_target + 19200)
    v2 = validate_ledger(SMALL, ck, original_identity=ident); assert not v2.ok and any(r.startswith("CUMULATIVE_TARGET_MISMATCH") for r in v2.reasons)
    mutated = list(SMALL); mutated[2] = replace(mutated[2], tick_due_ns=mutated[2].tick_due_ns + 1)
    v3 = c.validate(mutated); assert not v3.ok and "PLAN_IDENTITY_MUTATED" in v3.reasons and v3.plan_identity_unchanged is False
    v4 = validate_ledger(SMALL, rows, original_identity=plan_identity(tuple(mutated))); assert not v4.ok and "PLAN_IDENTITY_MUTATED" in v4.reasons


def test_recovery_tail_never_fills_missing_normal_allocation_or_C_credit():
    c, rows = _full_cursor(SMALL); ident = c.initial_identity; missing = rows[:4] + rows[5:]  # A5 absent
    recovery = [{"kind": "recovery_tail", "returned_bytes": 19200, "credited_tick_indices": [5]}, {"kind": "recovery_tail", "returned_bytes": 19200}]
    v = validate_ledger(SMALL, missing, original_identity=ident, recovery_rows=recovery)
    assert not v.ok and any(r.startswith("MISSING_TICKS") for r in v.reasons) and v.recovery_row_count == 2 and v.normal_row_count == 6
    assert [r.tick_index for r in missing] != list(range(1, 8))


def test_ontime_start_late_completion_is_not_overdue():
    starts = {2: SMALL[1].tick_due_ns}; c = FixedPlanCursor(SMALL)
    for a in SMALL:
        start = starts.get(a.tick_index, a.tick_due_ns); end = start + (50_000_000 if a.tick_index == 2 else 100_000)
        c.execute_read(call_start_ns=start, call_return_ns=end, returned_bytes=19200, supply_classification=SUPPLY_OK_FULL)
    r = c.rows.items[1]; assert r.overdue is False and r.catch_up_execution is False and r.dispatch_late_ns == 0
    assert r.call_return_ns > SMALL[1].last_sample_due_ns and c.validate(SMALL).ok


def test_bounded_records_overflow_keeps_old_rows_and_never_overwrites():
    b = BoundedRecords(3)
    for x in range(1, 6): b.append(x)
    assert b.items == (1, 2, 3) and b.overflow_count == 2 and b.overflowed and b.capacity == 3
    c = FixedPlanCursor(SMALL, max_read_rows=2); rows = []
    for a in SMALL: rows.append(c.execute_read(call_start_ns=a.tick_due_ns, call_return_ns=a.tick_due_ns + 1, returned_bytes=19200, supply_classification=SUPPLY_OK_FULL))
    assert len(c.rows.items) == 2 and [r.tick_index for r in c.rows.items] == [1, 2] and c.rows.overflow_count == 5 and c.next_index == 7
    v = c.validate(SMALL); assert not v.ok and "READ_CAPACITY_EXCEEDED" in v.reasons and any(r.startswith("READ_COUNT_MISMATCH") for r in v.reasons)


def test_evidence_capacity_limits_and_json_budget_fail_closed():
    assert (MAX_READ_ROWS, MAX_WAIT_RECORDS, MAX_RESOURCE_SAMPLES, MAX_FINAL_JSON_BYTES) == (3000, 8192, 800, 16 * 1024 * 1024)
    assert evidence_capacity_check(reads=3000, waits=8192, resource_samples=800, final_json_bytes=MAX_FINAL_JSON_BYTES)["ok"]
    for kw, reason in [({"reads": 3001}, "READ_CAPACITY_EXCEEDED"), ({"waits": 8193}, "WAIT_EVIDENCE_CAPACITY_EXCEEDED"),
                       ({"resource_samples": 801}, "RESOURCE_SAMPLE_CAPACITY_EXCEEDED"), ({"final_json_bytes": MAX_FINAL_JSON_BYTES + 1}, "FINAL_JSON_CAPACITY_EXCEEDED")]:
        base = dict(reads=1, waits=0, resource_samples=1, final_json_bytes=1); base.update(kw)
        result = evidence_capacity_check(**base); assert not result["ok"] and reason in result["reasons"]


def _preconditions(**changes):
    base = dict(delivered_at_play=96_000, expected_bytes=5_760_000, worker_alive_at_play=True, state_at_play="streaming",
                buffer_at_play=96_000, buffered_at_target=96_000, prebuffer_target_bytes=96_000)
    base.update(changes); return validate_play_preconditions(**base)


def test_play_preconditions_all_satisfied_before_plan_and_reads():
    p = _preconditions()
    assert p.ok and p.reasons == ()
    assert p.conditions == {"delivered_less_than_expected": True, "worker_alive_is_true": True, "state_is_streaming": True,
                            "buffer_at_play_meets_prebuffer": True, "buffered_at_target_meets_prebuffer": True}


@pytest.mark.parametrize("changes,reason", [
    ({"worker_alive_at_play": False}, "WORKER_NOT_ALIVE_AT_PLAY"),
    ({"delivered_at_play": 5_760_000}, "DELIVERED_NOT_LESS_THAN_EXPECTED"),
    ({"delivered_at_play": 5_760_001}, "DELIVERED_NOT_LESS_THAN_EXPECTED"),
    ({"state_at_play": "completed"}, "STATE_NOT_STREAMING_AT_PLAY"),
    ({"state_at_play": "cancelling"}, "STATE_NOT_STREAMING_AT_PLAY"),
    ({"state_at_play": "source_eof"}, "STATE_NOT_STREAMING_AT_PLAY"),
    ({"buffer_at_play": 95_996}, "BUFFER_AT_PLAY_BELOW_PREBUFFER"),
    ({"buffered_at_target": 95_996}, "BUFFERED_AT_TARGET_BELOW_PREBUFFER"),
    ({"worker_alive_at_play": 1}, "PRECONDITION_TYPE_INVALID:worker_alive_at_play"),
    ({"state_at_play": None}, "PRECONDITION_TYPE_INVALID:state_at_play"),
    ({"delivered_at_play": 96_000.0}, "PRECONDITION_TYPE_INVALID"),
    ({"buffer_at_play": True}, "PRECONDITION_TYPE_INVALID"),
])
def test_play_preconditions_fail_closed_before_plan_creation(changes, reason):
    p = _preconditions(**changes)
    assert not p.ok and reason in p.reasons
    assert not all(p.conditions.values())


@pytest.mark.parametrize("field,kind", [
    ("tick_index", "true"), ("execution_index", "true"), ("execution_index", "float_one"),
    ("nominal_bytes", "true_19200"), ("nominal_bytes", "float_value"), ("cumulative_target", "float_value"),
    ("original_tick_due_ns", "float_value"), ("last_sample_due_ns", "float_value"), ("requested_bytes", "true"),
    ("returned_bytes", "float_value"), ("returned_bytes", "true"), ("call_start_ns", "float_value"), ("call_return_ns", "float_value"),
    ("dispatch_late_ns", "float_value"), ("overdue", "one"), ("catch_up_execution", "one"),
    ("credited_tick_indices", "list_value"), ("wait_entry_causes", "list_empty"), ("supply_classification", "int_value"),
])
def test_ledger_rejects_forged_protocol_field_types_even_when_python_equality_passes(field, kind):
    c, rows = _full_cursor(SMALL); row = rows[2]; k = row.tick_index
    if kind == "true": bad = True
    elif kind == "true_19200": bad = True
    elif kind == "one": bad = 1
    elif kind == "float_one": bad = 1.0
    elif kind == "float_value": bad = float(getattr(row, field))
    elif kind == "list_value": bad = [k]
    elif kind == "list_empty": bad = []
    elif kind == "int_value": bad = 123
    else: raise AssertionError(kind)
    forged = list(rows); forged[2] = replace(row, **{field: bad})
    v = validate_ledger(SMALL, forged, original_identity=c.initial_identity)
    assert not v.ok
    assert any(r.startswith("TYPE_INVALID:") and f":{field}:" in r for r in v.reasons), v.reasons


def test_ledger_rejects_nonint_plan_protocol_fields_fail_closed():
    c, rows = _full_cursor(SMALL); mutated = list(SMALL)
    mutated[2] = replace(mutated[2], nominal_bytes=19200.0)
    v = validate_ledger(mutated, rows, original_identity=c.initial_identity)
    assert not v.ok and any(r.startswith("PLAN_FIELD_TYPE_INVALID:nominal_bytes") for r in v.reasons)
    changed = list(SMALL); changed[1] = replace(changed[1], tick_index=True)  # bool must not satisfy int protocol
    v2 = validate_ledger(changed, rows, original_identity=c.initial_identity)
    assert not v2.ok and any(r.startswith("PLAN_FIELD_TYPE_INVALID:tick_index") for r in v2.reasons)


def test_s6_4_script_enforces_preconditions_before_plan_and_in_final_verdict():
    source = (ROOT / "scripts/verify_phase1847c3_stage_s6_4_300s.py").read_text(encoding="utf-8")
    assert source.index("if not preconditions.ok:") < source.index("plan = build_fixed_plan(t_play, expected")
    assert '"hard_preconditions": "FAIL"' in source and '"hard_preconditions": "PASS" if preconditions.ok else "FAIL"' in source
    assert "row[\"ok\"] = bool(preconditions.ok and hard_data and hard_supply and lifecycle_ok and capacity_ready)" in source


def test_precondition_read_path_passes_raw_delivered_without_preconversion():
    source = (ROOT / "scripts/verify_phase1847c3_stage_s6_4_300s.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assigns = [node for node in ast.walk(tree) if isinstance(node, ast.Assign)
               and any(isinstance(target, ast.Name) and target.id == "delivered_at_play" for target in node.targets)]
    assert len(assigns) == 1
    value = assigns[0].value
    assert isinstance(value, ast.Attribute) and value.attr == "_delivered" and isinstance(value.value, ast.Name) and value.value.id == "h"
    assert "int(h._delivered)" not in source
