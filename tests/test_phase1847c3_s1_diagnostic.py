"""Stage S.1 verification-only tests: detector semantics and bounded ring."""
from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from realtime_consumption_harness import RealtimeConsumptionConfig, RealtimeOutcome, RealtimePCMConsumer  # noqa: E402
from stream_diagnostic import RealtimeDiagnosticRecorder  # noqa: E402


class _CoarseClock:
    """Deterministic stand-in for a clock which only advances at coarse ticks."""
    def __init__(self) -> None: self.ns = 1_000_000_000
    def __call__(self) -> int: return self.ns
    def sleep(self, seconds: float) -> None: self.ns += max(1, int(seconds * 1_000_000_000))
    def tick(self) -> None: self.ns += 16_000_000


class _AlwaysDataReader:
    def __init__(self, clock: _CoarseClock, total: int) -> None:
        self.clock = clock; self.remaining = bytes((i * 17 + 3) & 255 for i in range(total)); self.first = True; self.calls = []
    @property
    def buffered_bytes(self) -> int: return len(self.remaining)
    def read_chunk(self, max_bytes=None, timeout=None) -> bytes:
        self.calls.append((max_bytes, timeout, self.clock()))
        if self.first:
            self.first = False
            self.clock.tick()  # available data, but the call returns after the next coarse tick
        if not self.remaining: return b""
        take = min(max_bytes, len(self.remaining)); data = self.remaining[:take]; self.remaining = self.remaining[take:]; return data


class _AlwaysDataHandle:
    def __init__(self, total: int) -> None:
        self.clock = _CoarseClock(); self.expected_sha = None; self._reader = _AlwaysDataReader(self.clock, total)
        self.result = None
    @property
    def reader(self): return self._reader
    def finish(self, timeout=None):
        self.result = SimpleNamespace(outcome="completed"); return self.result


def test_p0_marks_deficit_when_read_crosses_coarse_tick_even_though_data_always_available():
    expected = 65_536
    handle = _AlwaysDataHandle(expected)
    cfg = RealtimeConsumptionConfig(sample_interval_ms=100, prebuffer_timeout_ms=3_000)
    consumer = RealtimePCMConsumer(cfg, clock_ns=handle.clock, sleep=handle.clock.sleep)
    report = consumer.consume(handle, expected, t_call_start_ns=handle.clock())
    assert report.outcome is RealtimeOutcome.COMPLETED and report.consumed_bytes == expected
    # Every read returned bytes from an already-populated buffer. There was no
    # producer pause and no read timeout; only the first call crossed a tick.
    assert report.consumed_bytes - len(handle.reader.remaining) == expected
    assert handle.reader.calls and all(a is None or a <= 2**31 for a, _t, _now in handle.reader.calls)
    assert report.starvation_event_count == 1, report.intervals
    assert report.first_starvation_offset_ms is not None and report.max_deficit_bytes >= 3_000
    assert any(c[0] > 0 for c in handle.reader.calls)
    # This is a detector/semantics counterexample: P0's "starvation" label is
    # not synonymous with producer timeout or an empty bounded buffer.


def test_diagnostic_ring_is_fixed_capacity_and_focus_retains_only_bounded_window():
    handle = SimpleNamespace(_lease=None, _reader_thread=None, _coord_thread=None, worker_pid=0, _pipe=None)
    t0 = 10_000_000_000
    rec = RealtimeDiagnosticRecorder(handle, t0_ns=t0, expected_bytes=1000, capacity=8, focus_before_ms=10, focus_after_ms=10, poll_interval_ms=None)
    for i in range(100): rec.emit("pre", now_ns=t0 + i * 1_000_000, index=i)
    assert len(rec._ring) == 8 and rec.snapshot()["events_included"] == 8 and rec.snapshot()["evicted"] >= 92
    rec.mark_starvation(t0 + 100_000_000, planned_bytes=100, actual_bytes=70, deficit_bytes=30)
    for i in range(1, 25): rec.emit("post", now_ns=t0 + 100_000_000 + i * 1_000_000, index=i)
    snap = rec.snapshot()
    assert len(rec._ring) == rec._focus.maxlen == 8
    assert snap["events_included"] <= 8 and snap["trigger_offset_ms"] == 100.0
    assert snap["evicted"] > 0 and snap["events_by_kind"]["starvation_detected"] == 1
    assert all(t0 + 90_000_000 <= e["monotonic_ns"] <= t0 + 110_000_000 for e in snap["events"])
