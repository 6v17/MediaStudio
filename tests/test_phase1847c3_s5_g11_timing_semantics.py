"""Stage S.5/G1.1: schedule-deadline preservation and truthful lock-boundary naming."""
from __future__ import annotations

from dataclasses import fields
import importlib.util
from pathlib import Path
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path: sys.path.insert(0, str(ROOT / "scripts"))
import underrun_v2


def _script():
    path = ROOT / "scripts" / "verify_phase1847c3_stage_s5_g1.py"
    spec = importlib.util.spec_from_file_location("s5_g11_verify_script", path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def test_s511_planned_due_is_computed_once_and_never_overwritten_by_call_times():
    m = _script(); rate = m.RATE
    t_play = 1_000_000_000
    for consumed, request in ((0, 32_768), (32_768, 32_768), (163_840, 28_160), (2304, 4096)):
        expected = t_play + ((consumed + request) * 1_000_000_000 + rate - 1) // rate
        assert m._scheduled_due_ns(t_play, consumed, request) == expected
        # Sleeping/waking and invoking much later must not replace original due.
        call_start = expected + 123_456; call_return = call_start + 54_321
        timing = m._timing_sample(clock=m.CLOCK, t_play_ns=t_play, consumed_bytes=consumed, requested_bytes=request, call_start_ns=call_start, call_return_ns=call_return, try_completed_ns=call_start + 40_000)
        assert timing["scheduled_due_ns"] == expected and timing["scheduled_due_ns"] != call_start and timing["scheduled_due_ns"] != call_return
        assert timing["call_start_ns"] == call_start and timing["call_return_ns"] == call_return and timing["try_completed_ns"] == call_start + 40_000
        assert timing["call_late_ns"] == 123_456 and timing["read_service_ns"] == 54_321
        assert timing["scheduled_due_ns"] < timing["call_start_ns"] < timing["try_completed_ns"] < timing["call_return_ns"]


def test_s511_clock_domain_is_explicit_and_other_clocks_are_rejected():
    m = _script()
    assert m.CLOCK is time.perf_counter_ns and m.CLOCK_NAME == "perf_counter_ns"
    args = dict(clock=m.CLOCK, t_play_ns=2_000_000_000, consumed_bytes=0, requested_bytes=4096, call_start_ns=2_000_100_000, call_return_ns=2_000_150_000)
    sample = m._timing_sample(**args)
    assert all(sample[name] is not None for name in ("scheduled_due_ns", "call_start_ns", "call_return_ns", "read_service_ns", "call_late_ns"))
    for other in (time.monotonic_ns, time.time_ns, lambda: time.perf_counter_ns()):
        with pytest.raises(ValueError, match="perf_counter_ns"): m._timing_sample(**{**args, "clock": other})
    source = (ROOT / "scripts" / "verify_phase1847c3_stage_s5_g1.py").read_text(encoding="utf-8")
    assert "time.monotonic_ns" not in source and "time.monotonic(" not in source
    with pytest.raises(ValueError): m._timing_sample(**{**args, "call_return_ns": args["call_start_ns"] - 1})


def test_s511_lock_timestamp_is_named_before_exit_boundary_not_fake_post_release():
    names = {f.name for f in fields(underrun_v2.DemandProbe)}
    assert "lock_release_boundary_before_exit_ns" in names and "lock_released_ns" not in names
    doc = underrun_v2.DemandProbe.__doc__ or ""
    assert "not an actual post-release timestamp" in doc and "still owned" in doc
    # The verification-layer wording/source must not claim the old name is a real release time.
    source = (ROOT / "scripts" / "underrun_v2.py").read_text(encoding="utf-8")
    assert "lock_released_ns" not in source
    assert "lock_release_boundary_before_exit_ns" in source
