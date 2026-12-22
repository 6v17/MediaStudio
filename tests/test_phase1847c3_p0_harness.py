"""7C-3 Stage P0 only: verification harness/clock synthetic tests, no performance claims."""
from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from realtime_consumption_harness import (  # noqa: E402
    RealtimeConsumptionConfig, RealtimeConsumptionReport, RealtimeOutcome, RealtimePCMConsumer, SyntheticPCMHandle,
)


def test_realtime_config_defaults_frozen_and_effective_target():
    c = RealtimeConsumptionConfig()
    assert c.prebuffer_target_bytes == 96_000 and c.bytes_per_second == 192_000
    assert c.max_buffer_bytes == 384_000 and c.request_chunk_bytes == 32_768
    assert c.sample_interval_ms == 50 and c.prebuffer_timeout_ms == 5_000
    with pytest.raises(FrozenInstanceError):
        c.prebuffer_target_bytes = 1  # type: ignore[misc]
    assert c.effective_target(192_000) == 96_000
    assert c.effective_target(96_000) == 96_000
    assert c.effective_target(48_000) == 48_000  # expected smaller than500ms uses min
    for bad in (0, -4, 3, 48_002, 48_000.0, "96000", None, True):
        with pytest.raises(ValueError):
            c.effective_target(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("field", ["prebuffer_target_bytes", "bytes_per_second", "max_buffer_bytes", "request_chunk_bytes", "sample_interval_ms", "prebuffer_timeout_ms"])
@pytest.mark.parametrize("bad_type", [True, False, 1.0, "96000", None])
def test_realtime_config_rejects_non_int_types(field, bad_type):
    with pytest.raises(TypeError):
        RealtimeConsumptionConfig(**{field: bad_type})


@pytest.mark.parametrize(("field", "value"), [
    ("prebuffer_target_bytes", 0), ("prebuffer_target_bytes", -4), ("prebuffer_target_bytes", 6), ("prebuffer_target_bytes", 384_004), ("prebuffer_target_bytes", 385_000),
    ("max_buffer_bytes", 0), ("max_buffer_bytes", -4), ("max_buffer_bytes", 6),
    ("request_chunk_bytes", 0), ("request_chunk_bytes", -4), ("request_chunk_bytes", 6), ("request_chunk_bytes", 384_004),
    ("bytes_per_second", 0), ("bytes_per_second", -4), ("bytes_per_second", 192_002),
    ("sample_interval_ms", 0), ("sample_interval_ms", -1),
    ("prebuffer_timeout_ms", 0), ("prebuffer_timeout_ms", -1),
])
def test_realtime_config_rejects_positive_alignment_and_capacity_violations(field, value):
    with pytest.raises(ValueError):
        RealtimeConsumptionConfig(**{field: value})


def _run_synthetic_pause() -> tuple[RealtimeConsumptionReport, SyntheticPCMHandle]:
    cfg = RealtimeConsumptionConfig(sample_interval_ms=10, prebuffer_timeout_ms=3_000)
    expected = 384_000
    handle = SyntheticPCMHandle(expected_bytes=expected, capacity_bytes=cfg.max_buffer_bytes, steps=[("delay", 80), ("emit", 96_000), ("delay", 850), ("emit", expected - 96_000)])
    t_call = time.monotonic_ns()
    report = RealtimePCMConsumer(cfg).consume(handle, expected, t_call_start_ns=t_call)
    return report, handle


def test_synthetic_prebuffer_wait_not_starvation_and_pause_deficit_grows_recovers_without_eof_tail():
    report, handle = _run_synthetic_pause()
    try:
        assert report.outcome is RealtimeOutcome.COMPLETED and report.core_outcome == "completed"
        assert report.effective_prebuffer_target_bytes == 96_000 and report.prebuffer_target_met and report.play_started
        assert report.buffered_at_prebuffer_target is not None and report.buffered_at_prebuffer_target >= 96_000
        assert report.prebuffer_wait_ms is not None and report.prebuffer_wait_ms >= 50  # includes scripted startup delay; not a performance measurement
        assert report.consumed_bytes == 384_000 and report.sha256 == handle.expected_sha256
        # The prebuffer wait precedes t_play_start and contributes no starvation interval.
        assert report.first_starvation_offset_ms is not None and report.first_starvation_offset_ms >= 300
        assert report.starvation_event_count >= 1 and report.total_starvation_ms > 50
        assert report.max_deficit_bytes > 5_000 and report.cumulative_deficit_byte_ms > 0
        assert report.final_planned_bytes == report.final_actual_bytes == 384_000 and report.final_deficit_bytes == 0
        assert report.starvation_events_after_expected == 0 and report.tail_samples >= 2
        assert report.intervals and all(i.end_offset_ms >= i.start_offset_ms and i.duration_ms >= 0 and i.start_offset_ms >= 0 for i in report.intervals)
        assert max(i.peak_deficit_bytes for i in report.intervals) == report.max_deficit_bytes
        # At least one chunk returned late during the synthetic producer pause.
        assert any(e["lateness_ms"] > 0 for e in report.chunk_events)
        assert not handle.writer_alive and not handle.stopped
    finally:
        handle.close()


def test_synthetic_prebuffer_timeout_is_startup_failure_not_post_play_starvation():
    cfg = RealtimeConsumptionConfig(sample_interval_ms=10, prebuffer_timeout_ms=50)
    expected = 192_000
    handle = SyntheticPCMHandle(expected_bytes=expected, capacity_bytes=cfg.max_buffer_bytes, steps=[("delay", 500), ("emit", expected)])
    t0 = time.monotonic_ns()
    report = RealtimePCMConsumer(cfg).consume(handle, expected, t_call_start_ns=t0)
    try:
        assert report.outcome is RealtimeOutcome.PREBUFFER_TIMEOUT and report.core_outcome is None
        assert not report.prebuffer_target_met and not report.play_started
        assert report.t_play_start_ns is None and report.prebuffer_wait_ms is None
        assert report.buffered_at_prebuffer_target is None and report.consumed_bytes == 0
        assert report.first_starvation_offset_ms is None and report.starvation_event_count == 0
        assert report.max_deficit_bytes == 0 and report.cumulative_deficit_byte_ms == 0
        assert report.error and "prebuffer target not reached" in report.error
        assert (time.monotonic_ns() - t0) / 1_000_000 < 350
        assert not handle.writer_alive and handle.stopped
        assert handle.result is not None and handle.result.outcome == "cancelled"
    finally:
        handle.close()


def test_synthetic_expected_smaller_than_target_uses_effective_minimum():
    cfg = RealtimeConsumptionConfig()  # target defaults96k
    expected = 48_000  # 250ms payload, smaller than prebuffer target
    assert cfg.effective_target(expected) == expected
    handle = SyntheticPCMHandle(expected_bytes=expected, capacity_bytes=cfg.max_buffer_bytes, steps=[("emit", expected)])
    report = RealtimePCMConsumer(cfg).consume(handle, expected)
    try:
        assert report.effective_prebuffer_target_bytes == expected == 48_000
        assert report.outcome is RealtimeOutcome.COMPLETED and report.prebuffer_target_met and report.play_started
        assert report.buffered_at_prebuffer_target is not None and report.buffered_at_prebuffer_target >= expected
        assert report.consumed_bytes == report.expected_bytes == 48_000 and report.sha256 == handle.expected_sha256
        assert report.final_deficit_bytes == 0 and report.starvation_events_after_expected == 0
        assert report.total_starvation_ms < 100  # synthetic realtime sanity, not performance acceptance
    finally:
        handle.close()
