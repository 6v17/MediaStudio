"""Stage S.5/G2.3: block kind bytes must not return more than requested_bytes."""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tests") not in sys.path: sys.path.insert(0, str(ROOT / "tests"))
if str(ROOT / "scripts") not in sys.path: sys.path.insert(0, str(ROOT / "scripts"))
import underrun_v2 as u
from test_phase1847c3_s5_g21_block_snapshots import _setup, _variant


def test_s523_bytes_return_above_request_with_self_consistent_snapshot_is_invalid_before_open_supply():
    v, base = _setup("bytes"); after = base.after; requested = base.requested_bytes
    assert requested == 19_200 and base.block_kind == "bytes" and base.block_returned_bytes == requested
    returned = requested + 4
    # Snapshot is fully coherent with the illegal declared return amount:
    # G2.1 after_block/state/race checks all pass; only the bytes upper bound
    # (0 < br <= requested_bytes) can reject it, before opening an episode.
    forged_ab = u.Counters(after.X + returned, after.Y + returned, after.B, "streaming")
    assert forged_ab.Y == forged_ab.X + forged_ab.B
    assert forged_ab.X == after.X + returned and forged_ab.Y >= after.Y
    bad = _variant(base, block_returned_bytes=returned, after_block=forged_ab)
    assert bad.attested and bad.block_snapshot_race_possible is False and bad.after_block.state == "streaming"
    v.observe(bad)
    assert v._open_supply is None and not v._pending_inflight and v._findings == []
    assert v._instrumentation_errors == ["BLOCK_RETURN_BYTES_INVALID"]
    r = v.finish()
    assert r.final_status is u.FinalStatus.INSTRUMENTATION_INVALID and not r.passed
    assert r.instrumentation_errors == ("BLOCK_RETURN_BYTES_INVALID",)
    assert r.findings == () and not r.by_class(u.EventClass.SUPPLY_SHORTFALL) and not r.by_class(u.EventClass.CORE_FAILURE)
    assert v._open_supply is None and not v._pending_inflight
    assert r.ring_dropped == 0 and not v._ring.overflowed
    assert any(e.get("kind") == "demand_probe" for e in r.ring_events)
