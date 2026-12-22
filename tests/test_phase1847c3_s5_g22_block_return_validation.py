"""Stage S.5/G2.2: invalid block_returned_bytes per kind is rejected before open_supply."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tests") not in sys.path: sys.path.insert(0, str(ROOT / "tests"))
if str(ROOT / "scripts") not in sys.path: sys.path.insert(0, str(ROOT / "scripts"))
import underrun_v2 as u
from test_phase1847c3_s5_g21_block_snapshots import _setup, _variant


@pytest.mark.parametrize("kind,returned,error", [
    ("bytes", 0, "BLOCK_RETURN_BYTES_INVALID"),
    ("bytes", -4, "BLOCK_RETURN_BYTES_INVALID"),
    ("timeout", 4, "TIMEOUT_RETURNED_BYTES"),
    ("timeout", -4, "TIMEOUT_RETURNED_BYTES"),
    ("failure", 4, "BLOCK_TERMINAL_RETURNED_BYTES_INVALID"),
    ("failure", -4, "BLOCK_TERMINAL_RETURNED_BYTES_INVALID"),
    ("cancelled", 4, "BLOCK_TERMINAL_RETURNED_BYTES_INVALID"),
    ("cancelled", -4, "BLOCK_TERMINAL_RETURNED_BYTES_INVALID"),
    ("eof", 4, "BLOCK_TERMINAL_RETURNED_BYTES_INVALID"),
    ("eof", -4, "BLOCK_TERMINAL_RETURNED_BYTES_INVALID"),
])
def test_s522_invalid_return_amount_for_kind_is_rejected_before_open_supply_or_findings(kind, returned, error):
    v, base = _setup(kind); after = base.after; ab = base.after_block
    assert ab is not None and base.block_returned_bytes == (19_200 if kind == "bytes" else 0)
    # Keep the snapshot itself valid/coherent while making the declared return
    # amount semantically illegal for this block_kind. This isolates the G2.2
    # return-amount gate from the G2.1 after_block gate.
    if returned >= 0:
        forged_ab = u.Counters(after.X + returned, after.Y + returned, after.B, ab.state)
    else:
        forged_ab = u.Counters(after.X + returned, after.Y, after.B - returned, ab.state)
    assert forged_ab.Y == forged_ab.X + forged_ab.B
    assert forged_ab.X == after.X + returned and forged_ab.Y >= after.Y and forged_ab.state == ab.state
    bad = _variant(base, block_returned_bytes=returned, after_block=forged_ab)
    assert bad.attested and bad.block_snapshot_race_possible is False
    v.observe(bad)
    # Must fail before opening/updating any valid supply episode/finding.
    assert v._open_supply is None and not v._pending_inflight and v._findings == []
    assert v._instrumentation_errors == [error]
    r = v.finish()
    assert r.final_status is u.FinalStatus.INSTRUMENTATION_INVALID and not r.passed
    assert r.instrumentation_errors == (error,)
    assert r.findings == () and not r.by_class(u.EventClass.SUPPLY_SHORTFALL) and not r.by_class(u.EventClass.CORE_FAILURE)
    assert v._open_supply is None and not v._pending_inflight
    assert r.ring_dropped == 0 and v._ring.overflowed is False
    assert any(e.get("kind") == "demand_probe" for e in r.ring_events)
