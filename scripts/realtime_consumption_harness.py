"""Phase 1.8.4-7C-3 Stage P0 verification-only realtime consumer harness.

No production imports are required. It consumes a 7C-2 PCM reader at 1x on an
ordinary worker thread, uses time.monotonic_ns as the sole realtime clock, and
records prebuffer wait separately from post-play starvation. It is a P0 test
instrument, not a performance result or a Feeder/playback implementation.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
import hashlib
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable


@dataclass(frozen=True)
class RealtimeConsumptionConfig:
    prebuffer_target_bytes: int = 96_000
    bytes_per_second: int = 192_000
    max_buffer_bytes: int = 384_000
    request_chunk_bytes: int = 32_768
    sample_interval_ms: int = 50
    prebuffer_timeout_ms: int = 5_000

    def __post_init__(self) -> None:
        for name in ("prebuffer_target_bytes", "bytes_per_second", "max_buffer_bytes", "request_chunk_bytes", "sample_interval_ms", "prebuffer_timeout_ms"):
            value = getattr(self, name)
            if type(value) is not int:
                raise TypeError(f"{name} must be an int, got {type(value).__name__}")
        if self.prebuffer_target_bytes <= 0 or self.prebuffer_target_bytes % 4:
            raise ValueError("prebuffer_target_bytes must be positive multiple of 4")
        if self.max_buffer_bytes <= 0 or self.max_buffer_bytes % 4:
            raise ValueError("max_buffer_bytes must be positive multiple of 4")
        if self.request_chunk_bytes <= 0 or self.request_chunk_bytes % 4:
            raise ValueError("request_chunk_bytes must be positive multiple of 4")
        if self.bytes_per_second <= 0 or self.bytes_per_second % 4:
            raise ValueError("bytes_per_second must be positive multiple of 4")
        if self.prebuffer_target_bytes > self.max_buffer_bytes:
            raise ValueError("prebuffer_target_bytes must be <= max_buffer_bytes")
        if self.request_chunk_bytes > self.max_buffer_bytes:
            raise ValueError("request_chunk_bytes must be <= max_buffer_bytes")
        if self.sample_interval_ms <= 0:
            raise ValueError("sample_interval_ms must be positive")
        if self.prebuffer_timeout_ms <= 0:
            raise ValueError("prebuffer_timeout_ms must be positive")

    def effective_target(self, expected_bytes: int) -> int:
        if type(expected_bytes) is not int or expected_bytes <= 0 or expected_bytes % 4:
            raise ValueError("expected_bytes must be a positive multiple of 4")
        return min(self.prebuffer_target_bytes, expected_bytes)


class RealtimeOutcome(str, Enum):
    COMPLETED = "completed"
    PREBUFFER_TIMEOUT = "prebuffer_timeout"
    CORE_FAILURE = "core_failure"
    HARNESS_ERROR = "harness_error"


@dataclass(frozen=True)
class StarvationInterval:
    start_offset_ms: float
    end_offset_ms: float
    duration_ms: float
    peak_deficit_bytes: int


@dataclass(frozen=True)
class RealtimeConsumptionReport:
    outcome: RealtimeOutcome
    config: RealtimeConsumptionConfig
    expected_bytes: int
    effective_prebuffer_target_bytes: int
    prebuffer_target_met: bool
    play_started: bool
    t_prebuffer_start_ns: int
    t_prebuffer_reached_ns: int | None
    t_play_start_ns: int | None
    t_finished_ns: int
    prebuffer_wait_ms: float | None
    prebuffer_fill_after_return_ms: float | None
    buffered_at_prebuffer_target: int | None
    consumed_bytes: int
    sha256: str
    chunks_read: int
    first_starvation_offset_ms: float | None
    intervals: tuple[StarvationInterval, ...]
    starvation_event_count: int
    total_starvation_ms: float
    max_deficit_bytes: int
    cumulative_deficit_byte_ms: float
    final_planned_bytes: int
    final_actual_bytes: int
    final_deficit_bytes: int
    starvation_events_after_expected: int
    tail_samples: int
    core_outcome: str | None
    error: str | None
    samples: tuple[dict[str, Any], ...]
    chunk_events: tuple[dict[str, Any], ...]

    def to_dict(self, *, include_raw: bool = False) -> dict[str, Any]:
        out = asdict(self)
        out["outcome"] = self.outcome.value
        out["config"] = asdict(self.config)
        if not include_raw:
            out["samples"] = {"count": len(self.samples)}
            out["chunk_events"] = {"count": len(self.chunk_events)}
        return out


class RealtimePCMConsumer:
    """Single-consumer realtime schedule over a bounded PCM reader handle."""

    def __init__(self, config: RealtimeConsumptionConfig | None = None, *, clock_ns: Callable[[], int] = time.monotonic_ns, sleep: Callable[[float], None] = time.sleep) -> None:
        self.config = config or RealtimeConsumptionConfig()
        if not isinstance(self.config, RealtimeConsumptionConfig):
            raise TypeError("config must be RealtimeConsumptionConfig")
        self._clock_ns = clock_ns
        self._sleep = sleep

    def consume(self, handle: Any, expected_bytes: int, *, t_call_start_ns: int | None = None, t_handle_return_ns: int | None = None, record_raw_events: bool = True, diagnostic: Any | None = None) -> RealtimeConsumptionReport:
        config = self.config
        effective = config.effective_target(expected_bytes)
        clock = self._clock_ns
        start_ns = clock() if t_call_start_ns is None else int(t_call_start_ns)
        returned_ns = None if t_handle_return_ns is None else int(t_handle_return_ns)
        reader = handle.reader
        tick_s = config.sample_interval_ms / 1000.0
        samples: list[dict[str, Any]] = []
        chunks: list[dict[str, Any]] = []
        intervals: list[StarvationInterval] = []
        state: dict[str, Any] = {"t_play": None, "consumed": 0, "hash": hashlib.sha256(), "chunks": 0, "first": None, "peak": 0, "max_def": 0, "cum_byte_ms": 0.0, "prev_sample_ns": None, "prev_def": 0, "open": None, "after_expected": 0, "tail": 0, "last_planned": 0, "rest": None}
        if diagnostic is not None:
            diagnostic.emit("harness_consume_start", expected_bytes=expected_bytes, effective_prebuffer_target_bytes=effective, record_raw_events=record_raw_events)

        def close_open(now: int) -> None:
            opened = state["open"]
            if opened is not None:
                st = opened["start_ns"]; dur_ms = (now - st) / 1_000_000
                intervals.append(StarvationInterval((st - state["t_play"]) / 1_000_000, (now - state["t_play"]) / 1_000_000, dur_ms, opened["peak"]))
                state["open"] = None

        def sample(now: int, *, tail: bool = False) -> int:
            if state["t_play"] is None:
                return 0
            elapsed = max(0, now - state["t_play"])
            planned = min(expected_bytes, (elapsed * config.bytes_per_second) // 1_000_000_000)
            actual = state["consumed"]
            deficit = max(planned - actual, 0)
            prev_ns = state["prev_sample_ns"]; prev_def = state["prev_def"]
            if prev_ns is not None and now > prev_ns:
                dt_ms = (now - prev_ns) / 1_000_000
                state["cum_byte_ms"] += (prev_def + deficit) * 0.5 * dt_ms
            state["prev_sample_ns"] = now; state["prev_def"] = deficit
            if actual == expected_bytes and deficit > 0:
                state["after_expected"] += 1
            if tail: state["tail"] += 1
            if deficit > 0:
                if diagnostic is not None:
                    diagnostic.mark_starvation(now, planned_bytes=planned, actual_bytes=actual, deficit_bytes=deficit)
                if state["open"] is None:
                    state["open"] = {"start_ns": now, "peak": deficit}
                    if state["first"] is None: state["first"] = (now - state["t_play"]) / 1_000_000
                elif deficit > state["open"]["peak"]:
                    state["open"]["peak"] = deficit
                state["peak"] = max(state["peak"], deficit); state["max_def"] = max(state["max_def"], deficit)
            else:
                close_open(now)
            state["last_planned"] = planned
            if record_raw_events and len(samples) < 100_000:
                samples.append({"t_offset_ms": round(elapsed / 1_000_000, 3), "planned_bytes": planned, "actual_bytes": actual, "deficit_bytes": deficit, "tail": tail})
            return planned

        def report(outcome: RealtimeOutcome, error: str | None = None, core_outcome: str | None = None) -> RealtimeConsumptionReport:
            ended = clock()
            close_open(ended)
            reached = state["t_play"]
            return RealtimeConsumptionReport(
                outcome=outcome, config=config, expected_bytes=expected_bytes, effective_prebuffer_target_bytes=effective,
                prebuffer_target_met=reached is not None, play_started=reached is not None,
                t_prebuffer_start_ns=start_ns, t_prebuffer_reached_ns=reached, t_play_start_ns=reached, t_finished_ns=ended,
                prebuffer_wait_ms=None if reached is None else round((reached - start_ns) / 1_000_000, 3),
                prebuffer_fill_after_return_ms=None if reached is None or returned_ns is None else round((reached - returned_ns) / 1_000_000, 3),
                buffered_at_prebuffer_target=state.get("buffered_at_target"), consumed_bytes=state["consumed"], sha256=state["hash"].hexdigest(), chunks_read=state["chunks"],
                first_starvation_offset_ms=state["first"], intervals=tuple(intervals), starvation_event_count=len(intervals), total_starvation_ms=round(sum(x.duration_ms for x in intervals), 3),
                max_deficit_bytes=state["peak"], cumulative_deficit_byte_ms=round(state["cum_byte_ms"], 3), final_planned_bytes=state["last_planned"], final_actual_bytes=state["consumed"],
                final_deficit_bytes=max(state["last_planned"] - state["consumed"], 0), starvation_events_after_expected=state["after_expected"], tail_samples=state["tail"],
                core_outcome=core_outcome, error=error, samples=tuple(samples), chunk_events=tuple(chunks),
            )

        def stop_on_timeout() -> str | None:
            try:
                if hasattr(handle, "stop"): handle.stop(timeout=5)
            except BaseException as exc:
                return f"{type(exc).__name__}: {exc}"
            return None

        # -------- prebuffer wait: before t_play_start, starvation is not defined --------
        deadline_ns = start_ns + config.prebuffer_timeout_ms * 1_000_000
        while True:
            now = clock()
            try:
                buffered = int(reader.buffered_bytes)
            except BaseException as exc:
                return report(RealtimeOutcome.CORE_FAILURE, f"reader state error during prebuffer: {type(exc).__name__}: {exc}")
            if buffered >= effective:
                state["t_play"] = now; state["buffered_at_target"] = buffered; state["prev_sample_ns"] = now; state["prev_def"] = 0
                if diagnostic is not None:
                    diagnostic.set_play_context(now, state["consumed"])
                    diagnostic.emit("prebuffer_reached", now_ns=now, buffered_bytes=buffered, effective_target_bytes=effective)
                break
            # Timeout takes priority only while still active; a terminal failed source may report its outcome sooner.
            if now >= deadline_ns:
                if diagnostic is not None:
                    diagnostic.emit("prebuffer_timeout", now_ns=now, buffered_bytes=buffered, effective_target_bytes=effective)
                err = stop_on_timeout()
                rep = report(RealtimeOutcome.PREBUFFER_TIMEOUT, "prebuffer target not reached before explicit timeout" + (f"; stop: {err}" if err else ""))
                return rep
            try:
                result = getattr(handle, "result", None)
                if result is not None:
                    state["t_play"] = None
                    return report(RealtimeOutcome.CORE_FAILURE, f"source became terminal before prebuffer target: {getattr(result, 'outcome', result)!r}")
            except Exception:
                pass
            self._sleep(min(0.002, max(0.0001, config.sample_interval_ms / 1000.0)))

        t_play = state["t_play"]
        B0 = state["consumed"]
        # -------- realtime play: monotonic planned clock never pauses for producer --------
        while state["consumed"] < expected_bytes:
            now = clock()
            elapsed = max(0, now - state["t_play"])
            planned = min(expected_bytes, (elapsed * config.bytes_per_second) // 1_000_000_000)
            due = min(config.request_chunk_bytes, planned - state["consumed"])
            if due >= 4:
                request = (due // 4) * 4
                attempt_ns = clock()
                if diagnostic is not None:
                    diagnostic.emit("read_attempt", now_ns=attempt_ns, requested_bytes=request, timeout_ms=config.sample_interval_ms, planned_bytes=planned, actual_bytes=state["consumed"], deficit_bytes=max(planned - state["consumed"], 0), buffered_bytes=reader.buffered_bytes)
                read_call_ns = clock()
                try:
                    data = reader.read_chunk(max_bytes=request, timeout=tick_s)
                except BaseException as exc:
                    name = type(exc).__name__
                    if name == "PCMStreamTimeout" or isinstance(exc, TimeoutError):
                        # Starvation is producer shortage after a real read attempt, not the
                        # ordinary scheduling latency before checking an available buffer.
                        timeout_ns = clock(); timed_planned = sample(timeout_ns)
                        if diagnostic is not None:
                            diagnostic.emit("read_timeout", now_ns=timeout_ns, requested_bytes=request, returned_bytes=0, wait_ms=round((timeout_ns - read_call_ns) / 1_000_000, 4), timeout=True, planned_bytes=timed_planned, actual_bytes=state["consumed"], deficit_bytes=max(timed_planned - state["consumed"], 0), buffered_bytes=reader.buffered_bytes)
                        continue
                    if diagnostic is not None:
                        diagnostic.emit("read_error", requested_bytes=request, exception=f"{name}: {exc}")
                    return report(RealtimeOutcome.CORE_FAILURE, f"reader raised {name}: {exc}")
                actual_done = clock()
                if data:
                    if type(data) is not bytes or not data or len(data) > request or len(data) % 4:
                        return report(RealtimeOutcome.HARNESS_ERROR, f"reader returned invalid chunk length {len(data) if data else 0} for request {request}")
                    if state["consumed"] + len(data) > expected_bytes:
                        return report(RealtimeOutcome.HARNESS_ERROR, "reader returned more than expected PCM bytes")
                    state["hash"].update(data); state["consumed"] += len(data); state["chunks"] += 1
                    after = state["consumed"]
                    due_ns = t_play + ((after - B0) * 1_000_000_000 + config.bytes_per_second - 1) // config.bytes_per_second
                    deficit_now = max(sample(actual_done) - after, 0)
                    if diagnostic is not None:
                        diagnostic.emit("read_return", now_ns=actual_done, requested_bytes=request, returned_bytes=len(data), wait_ms=round((actual_done - read_call_ns) / 1_000_000, 4), timeout=False, planned_bytes=state["last_planned"], actual_bytes=after, deficit_bytes=deficit_now, buffered_bytes=reader.buffered_bytes)
                    if record_raw_events and len(chunks) < 100_000:
                        chunks.append({"bytes_completed": after, "actual_read_completed_monotonic_ns": actual_done, "planned_due_monotonic_ns": due_ns, "lateness_ms": round((actual_done - due_ns) / 1_000_000, 3), "deficit_after_bytes": deficit_now})
                    continue
                # b"" is verified core completion, but harness has not consumed expected bytes.
                if diagnostic is not None:
                    diagnostic.emit("premature_eof", requested_bytes=request, returned_bytes=0, actual_bytes=state["consumed"])
                return report(RealtimeOutcome.CORE_FAILURE, f"source EOF before expected consumption: {state['consumed']}/{expected_bytes}")
            # No complete 4-byte frame due yet: sleep only until next frame is planned or sampling tick.
            next_target = state["consumed"] + 4
            next_due_ns = t_play + ((next_target - B0) * 1_000_000_000 + config.bytes_per_second - 1) // config.bytes_per_second
            sleep_ns = max(1, min(next_due_ns - now, config.sample_interval_ms * 1_000_000))
            self._sleep(sleep_ns / 1_000_000_000)

        # planned is capped at expected: sample at/after completion and finish core; no tail starvation.
        sample(clock(), tail=True)
        core_outcome = None
        error = None
        try:
            core_result = handle.finish(timeout=30)
            core_outcome = str(getattr(getattr(core_result, "outcome", core_result), "value", getattr(core_result, "outcome", core_result)))
        except BaseException as exc:
            error = f"core finish raised {type(exc).__name__}: {exc}"
            core_outcome = str(getattr(getattr(getattr(exc, "result", None), "outcome", None), "value", None))
        sample(clock(), tail=True)
        outcome = RealtimeOutcome.COMPLETED if error is None and core_outcome == "completed" else RealtimeOutcome.CORE_FAILURE
        if diagnostic is not None:
            diagnostic.emit("harness_consume_finished", outcome=outcome.value, consumed_bytes=state["consumed"], core_outcome=core_outcome, error=error)
        return report(outcome, error, core_outcome)


# ------------------------- synthetic bounded producer for P0 only -------------------------
@dataclass(frozen=True)
class SyntheticCoreResult:
    outcome: str
    delivered_bytes: int
    consumed_bytes: int
    peak_buffer_bytes: int
    stopped: bool
    writer_exited: bool


class SyntheticPCMHandle:
    """Bounded condition-buffer producer driven by a scripted writer thread.

    steps: list of ("delay", milliseconds) or ("emit", bytes). This tests the
    verification clock/accounting; it does not measure MLT or real performance.
    """

    def __init__(self, *, expected_bytes: int, steps: list[tuple[str, int]], capacity_bytes: int) -> None:
        self.expected_bytes = expected_bytes; self.capacity_bytes = capacity_bytes; self.steps = steps
        self._cv = threading.Condition(threading.RLock()); self._buffer = bytearray(); self._stop = False; self._eof = False; self._finished = False
        self.delivered = 0; self.consumed = 0; self.peak = 0; self.stopped = False; self.writer_error = None
        self._data = bytes(((i * 37 + 11) & 0xFF) for i in range(expected_bytes))
        self.expected_sha256 = hashlib.sha256(self._data).hexdigest()
        self._reader = _SyntheticReader(self)
        self._writer = threading.Thread(target=self._write_loop, name="SyntheticPCMWriter", daemon=True)
        self.result: SyntheticCoreResult | None = None
        self._writer.start()

    @property
    def reader(self): return self._reader
    @property
    def buffered_bytes(self) -> int:
        with self._cv: return len(self._buffer)
    @property
    def writer_alive(self) -> bool: return self._writer.is_alive()

    def _write_loop(self) -> None:
        pos = 0
        try:
            for kind, value in self.steps:
                if kind == "delay":
                    if self._stop or self._eof: break
                    if self._stop_event_wait(value / 1000.0): return
                elif kind == "emit":
                    remaining = int(value); end = min(self.expected_bytes, pos + remaining)
                    while pos < end:
                        with self._cv:
                            while not self._stop and self.capacity_bytes - len(self._buffer) < 4:
                                self._cv.wait()
                            if self._stop: return
                            part = min(4096, end - pos, self.capacity_bytes - len(self._buffer))
                            part -= part % 4
                            if part <= 0:
                                self._cv.wait(); continue
                            self._buffer.extend(self._data[pos:pos + part]); pos += part; self.delivered += part
                            self.peak = max(self.peak, len(self._buffer)); self._cv.notify_all()
                else:
                    raise ValueError(f"unknown synthetic step {kind!r}")
            with self._cv:
                if not self._stop: self._eof = True
                self._cv.notify_all()
        except BaseException as exc:
            self.writer_error = f"{type(exc).__name__}: {exc}"
            with self._cv:
                self._eof = True; self._cv.notify_all()

    def _stop_event_wait(self, seconds: float) -> bool:
        # Wait on a stop-aware condition in small bounded chunks; no wall-clock semantics are asserted from this sleep.
        end = time.monotonic() + seconds
        while not self._stop:
            remaining = end - time.monotonic()
            if remaining <= 0: return False
            with self._cv:
                if self._stop: return True
                self._cv.wait(min(remaining, 0.02))
        return True

    def _read(self, max_bytes: int, timeout: float | None) -> bytes:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cv:
            while True:
                if self._stop: raise RuntimeError("synthetic stream cancelled")
                if self._buffer:
                    take = min(max_bytes, len(self._buffer)); take -= take % 4
                    if take:
                        data = bytes(self._buffer[:take]); del self._buffer[:take]; self.consumed += take; self._cv.notify_all(); return data
                if self._eof: return b""
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0: raise TimeoutError("synthetic read timeout")
                    self._cv.wait(remaining)
                else:
                    self._cv.wait()

    def finish(self, timeout: float | None = None) -> SyntheticCoreResult:
        self._writer.join(timeout=5 if timeout is None else min(timeout, 5))
        with self._cv:
            self._finished = True
            outcome = "completed" if self._eof and not self._stop and self.writer_error is None and self.delivered == self.expected_bytes and not self._buffer else "cancelled" if self._stop else "failed"
            self.result = SyntheticCoreResult(outcome, self.delivered, self.consumed, self.peak, self._stop, not self._writer.is_alive())
            return self.result

    def stop(self, timeout: float | None = None) -> SyntheticCoreResult:
        with self._cv:
            self._stop = True; self.stopped = True; self._cv.notify_all()
        self._writer.join(timeout=5 if timeout is None else timeout)
        with self._cv:
            if self.result is None:
                self.result = SyntheticCoreResult("cancelled", self.delivered, self.consumed, self.peak, True, not self._writer.is_alive())
            return self.result

    def close(self) -> None:
        if self.writer_alive: self.stop(timeout=2)


class _SyntheticReader:
    def __init__(self, handle: SyntheticPCMHandle) -> None: self._handle = handle

    @property
    def buffered_bytes(self) -> int:
        with self._handle._cv: return len(self._handle._buffer)

    @property
    def peak_buffered_bytes(self) -> int:
        with self._handle._cv: return self._handle.peak

    def read_chunk(self, max_bytes: int | None = None, timeout: float | None = None) -> bytes:
        if max_bytes is None: max_bytes = 16_384
        if type(max_bytes) is not int or max_bytes <= 0 or max_bytes % 4: raise ValueError("max_bytes must be positive multiple of 4")
        return self._handle._read(max_bytes, timeout)
