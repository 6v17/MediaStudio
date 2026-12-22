"""Stage S.5/G2.1: unified after_block/terminal-state validation for block kinds."""
from __future__ import annotations

from dataclasses import fields
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path: sys.path.insert(0, str(ROOT / "scripts"))
if str(ROOT / "tests") not in sys.path: sys.path.insert(0, str(ROOT / "tests"))
import underrun_v2 as u

from test_phase1847c3_s4_underrun_v2 import (  # noqa: E402
    ControlledClock, _empty_after_credit, _probe, _verifier, EventClass,
)

KINDS = ("bytes", "timeout", "failure", "cancelled", "eof")


def _setup(kind: str):
    clock = ControlledClock(); v = _verifier(expected=192_000); stream = u.ControlledMemoryStream(expected_bytes=192_000, y=96_000)
    v.start_play(1_000_000_000, buffered_bytes=96_000); seq, t = _empty_after_credit(v, clock, stream)
    kw = {"block_wait_ns": 500_000}
    if kind == "bytes": kw.update(block_bytes=19_200, block_deliver_bytes=19_200)
    elif kind == "timeout": kw.update(block_wait_ns=100_000_000)
    p = _probe(clock, stream, seq, due=t, d=19_200, block_kind=kind, **kw)
    assert p.attested and p.try_kind == "empty" and p.block_kind == kind
    return v, p


def _variant(base: u.DemandProbe, **changes) -> u.DemandProbe:
    # Test-only simulation of a faulty trusted adapter: all fields are copied
    # then explicitly re-issued through the module's private test issuer.
    values = {f.name: getattr(base, f.name) for f in fields(u.DemandProbe) if f.init}
    values.update(changes)
    return u._issue_demand_probe(**values)


@pytest.mark.parametrize("kind", KINDS)
def test_s521_valid_after_block_for_every_terminal_kind_is_accepted_and_classified(kind):
    v, p = _setup(kind); ab = p.after_block
    assert ab is not None and ab.Y == ab.X + ab.B
    assert ab.X == p.after.X + p.block_returned_bytes and ab.Y >= p.after.Y and p.block_snapshot_race_possible is False
    expected_state = {"bytes": "streaming", "timeout": "streaming", "failure": "failed", "cancelled": "cancelled", "eof": "completed"}[kind]
    assert ab.state == expected_state
    v.observe(p); r = v.finish()
    assert not r.instrumentation_errors, r.instrumentation_errors
    assert r.final_status is not u.FinalStatus.INSTRUMENTATION_INVALID and not r.passed
    if kind in ("bytes", "timeout"):
        assert r.by_class(EventClass.SUPPLY_SHORTFALL)
    else:
        assert r.by_class(EventClass.CORE_FAILURE)
    assert any(e.get("kind") == "demand_probe" and e.get("after_block") is not None for e in r.ring_events)


@pytest.mark.parametrize("issue,error", [
    ("missing", "BLOCK_AFTER_BLOCK_MISSING"),
    ("x_increment", "BLOCK_SNAPSHOT_X_INCREMENT_INCONSISTENT"),
    ("y_b", "BLOCK_SNAPSHOT_COUNTERS_INCONSISTENT"),
    ("race", "BLOCK_SNAPSHOT_RACE_POSSIBLE"),
    ("state", "BLOCK_TERMINAL_STATE_INCONSISTENT"),
])
def test_s521_every_invalid_after_block_variant_for_every_kind_is_invalid_not_supply_or_pass(issue, error):
    wrong_states = {"bytes": "failed", "timeout": "completed", "failure": "streaming", "cancelled": "streaming", "eof": "source_eof"}
    for kind in KINDS:
        v, base = _setup(kind); ab = base.after_block; assert ab is not None
        if issue == "missing": bad = _variant(base, after_block=None)
        elif issue == "x_increment": bad = _variant(base, after_block=u.Counters(ab.X + 4, ab.Y + 4, ab.B, ab.state))
        elif issue == "y_b": bad = _variant(base, after_block=u.Counters(ab.X, ab.Y + 4, ab.B, ab.state))
        elif issue == "race": bad = _variant(base, block_snapshot_race_possible=True)
        else: bad = _variant(base, after_block=u.Counters(ab.X, ab.Y, ab.B, wrong_states[kind]))
        assert bad.attested  # reissued only by test simulation of trusted adapter fault
        v.observe(bad); r = v.finish()
        assert r.final_status is u.FinalStatus.INSTRUMENTATION_INVALID and not r.passed, (kind, issue, r.final_status, r.instrumentation_errors)
        assert error in r.instrumentation_errors and r.findings == (), (kind, issue, r.instrumentation_errors, r.findings)
        assert not r.by_class(EventClass.SUPPLY_SHORTFALL) and not r.by_class(EventClass.CORE_FAILURE)
        assert not v._ring.overflowed and v._ring.dropped == 0
        # Invalid terminal snapshot must not leave an open valid-classification episode.
        assert v._open_supply is None and not v._pending_inflight


def test_s521_all_original_g2_real_blocking_probes_satisfy_unified_snapshot_gate():
    # Preserve G2 original evidence byte-for-byte; audit its recorded blocking
    # probes against the same strict predicates G2.1 now enforces.
    import hashlib, json
    path = ROOT / "docs/evidence/phase1847c3_s5_g2_real_blocking.json"
    raw_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    assert raw_hash == "95db6e51d56c59bef318c280f88f82873c7f216c2cd3e570c99abee1c7b1629f"
    report = json.loads(path.read_text(encoding="utf-8")); checked = 0; by_kind = {}
    for epoch in report["modes"]:
        for p in epoch["probes"]:
            if not p["used_blocking_continuation"]: continue
            checked += 1; k = p["block_kind"]; by_kind[k] = by_kind.get(k, 0) + 1
            ab = p["after_block"]; after = p["after"]; br = p["block_returned_bytes"]
            assert ab is not None and len(ab) == 4 and all(type(x) is int for x in ab[:3])
            assert ab[1] == ab[0] + ab[2]
            assert ab[0] == after[0] + br and ab[1] >= after[1]
            assert p["block_snapshot_race_possible"] is False
            assert (k == "bytes" and ab[3] in ("streaming", "source_eof")) or (k == "timeout" and ab[3] in ("streaming", "source_eof")) or (k == "failure" and ab[3] == "failed") or (k == "cancelled" and ab[3] == "cancelled") or (k == "eof" and ab[3] == "completed")
    assert checked == 26 and by_kind == {"bytes": 26}
    assert report["all_epochs_ok"] and report["all_instrumentation_valid"]
