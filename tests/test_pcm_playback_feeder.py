"""Thread/epoch/lifecycle tests for the standalone PCM playback Feeder/Controller."""
from __future__ import annotations

from collections import deque
from dataclasses import replace
import os
import struct
import threading
import time
from types import SimpleNamespace

import pytest

from mediastudio.engines.mlt.pcm_stream import PCMStreamTimeout
from mediastudio.playback.pcm_feeder import PCMOpenedStream, PCMPlaybackController


class FakeReader:
    def __init__(self, payload: bytes, *, block: bool = False):
        self.chunks = deque([payload[i:i + 4] for i in range(0, len(payload), 4)] if payload else [])
        self.block = block
        self.stopped = threading.Event()
        self.buffered_bytes = max(4, len(payload))

    def read_chunk(self, timeout=None):
        if self.stopped.is_set():
            return b""
        if self.block:
            time.sleep(min(0.02, timeout or 0.02))
            raise PCMStreamTimeout("fake blocking source")
        if not self.chunks:
            return b""
        return self.chunks.popleft()


class FakeHandle:
    def __init__(self, payload: bytes, *, block: bool = False):
        self.payload_bytes = len(payload)
        self.reader = FakeReader(payload, block=block)
        self.result = None
        self.stop_requested = False
        self.stop_calls = 0
        self.close_calls = 0
        self.closed = False

    def request_stop(self):
        self.stop_requested = True
        self.reader.stopped.set()
        return True

    def stop(self, timeout=None):
        self.stop_calls += 1
        self.reader.stopped.set()
        if self.result is None:
            self.result = SimpleNamespace(
                expected_pcm_bytes=0, delivered_pcm_bytes=0, consumed_pcm_bytes=0, outcome="cancelled", state="cancelled",
                worker_exited=True, worker_returncode=-9, reader_exited=True, pipe_closed=True,
                lease_cleanup_ok=True, cleanup_error=None, worker_cleanup_verified=False,
                to_dict=lambda: {"outcome": "cancelled"},
            )
        return self.result

    def finish(self, timeout=None):
        if self.result is None:
            self.result = SimpleNamespace(
                expected_pcm_bytes=self.payload_bytes, delivered_pcm_bytes=self.payload_bytes,
                consumed_pcm_bytes=self.payload_bytes, outcome="completed", state="completed",
                worker_exited=True, worker_returncode=0, reader_exited=True, pipe_closed=True,
                lease_cleanup_ok=True, cleanup_error=None, worker_cleanup_verified=True,
                to_dict=lambda: {"outcome": "completed", "expected_pcm_bytes": self.payload_bytes},
            )
        return self.result

    def close(self, timeout=None):
        self.close_calls += 1
        self.closed = True


class FakeProc:
    """Real pipe bytes + minimal Popen subset. Natural exit occurs after stdin close."""
    def __init__(self):
        r, w = os.pipe()
        self.read_fd = r
        self.stdin = os.fdopen(w, "wb", buffering=0)
        self.returncode = None
        self.killed = False

    def fileno(self):
        return self.stdin.fileno()

    def poll(self):
        if self.returncode is None and self.stdin.closed:
            self.returncode = 0
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9
        if not self.stdin.closed:
            self.stdin.close()

    def wait(self, timeout=None):
        end = time.monotonic() + (timeout or 10.0)
        while self.poll() is None:
            if time.monotonic() >= end:
                raise TimeoutError("fake proc wait")
            time.sleep(0.002)
        return self.returncode


def _drive(controller, until, timeout=3.0):
    events = []
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        events.extend(controller.poll())
        if until(controller, events):
            return events
        time.sleep(0.001)
    raise AssertionError(f"timeout: state={controller.state} events={events}")


def _drain_pipe(fd: int) -> bytes:
    out = bytearray()
    while True:
        part = os.read(fd, 65536)
        if not part:
            return bytes(out)
        out.extend(part)


def _payload(n=12):
    return bytes((i * 17 + 3) % 256 for i in range(n))


def test_feeder_thread_writes_wav_header_and_exact_pcm_then_completes():
    payload = _payload()
    handle = FakeHandle(payload, block=True)
    procs = []
    contexts = []

    def opener(frame, context):
        contexts.append((frame, context))
        return PCMOpenedStream(handle, len(payload))

    c = PCMPlaybackController(opener, ffplay_factory=lambda: procs.append(FakeProc()) or procs[-1], prebuffer_bytes=4)
    c.request_play(7, context={"revision": 3})
    events = _drive(c, lambda c, es: c.state == "playing", timeout=3)
    assert [e["kind"] for e in events] == ["ready"] and events[0]["token"] == c.token
    assert c.begin_drain() is True and c.state == "draining"
    handle.reader.block = False
    held = _drive(c, lambda c, es: any(e["kind"] == "completed" for e in es), timeout=3)
    assert c.state == "idle" and held[-1]["kind"] == "completed" and held[-1]["drain"] is True
    assert contexts == [(7, {"revision": 3})]
    assert handle.result is not None and handle.result.outcome == "completed"
    raw = _drain_pipe(procs[0].read_fd)
    os.close(procs[0].read_fd)
    assert len(raw) == 44 + len(payload) and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    assert raw[36:40] == b"data" and struct.unpack_from("<I", raw, 40)[0] == len(payload)
    assert struct.unpack_from("<I", raw, 4)[0] == 36 + len(payload)
    assert raw[44:] == payload
    assert handle.close_calls == 1


def test_cancel_during_prebuffer_cleans_handle_without_starting_video():
    payload = _payload(80000)
    handle = FakeHandle(payload)
    handle.reader.buffered_bytes = 0
    handle.reader.block = True
    c = PCMPlaybackController(lambda frame, context: PCMOpenedStream(handle, len(payload)), prebuffer_bytes=96000, prebuffer_timeout_s=50)
    token = c.request_play(2)["token"]
    end = time.monotonic() + 2
    while handle.close_calls == 0 and time.monotonic() < end:
        c.poll()
        if not c._active.thread.is_alive():
            break
        time.sleep(0.005)
    c.cancel("pause")
    assert c.token != token
    _drive(c, lambda c, es: c.state == "idle", timeout=3)
    assert handle.stop_requested and handle.stop_calls >= 1 and handle.close_calls >= 1
    assert not c._active


def test_new_play_supersedes_pending_and_waits_for_old_cleanup_before_opening_new_epoch():
    old_payload = _payload(80000)
    old_handle = FakeHandle(old_payload)
    old_handle.reader.buffered_bytes = 0
    old_handle.reader.block = True
    calls = []
    proc_count = []

    def opener(frame, context):
        calls.append(frame)
        if frame == 0:
            return PCMOpenedStream(old_handle, len(old_payload))
        fresh = FakeHandle(old_payload, block=True)
        fresh.reader.buffered_bytes = 96000
        return PCMOpenedStream(fresh, len(old_payload))

    c = PCMPlaybackController(opener, ffplay_factory=lambda: proc_count.append(FakeProc()) or proc_count[-1], prebuffer_bytes=96000)
    first = c.request_play(0)["token"]
    # Wait until old feeder is actually in its thread before superseding it.
    time.sleep(0.05)  # let the first feeder enter its waiting/reading loop
    second = c.request_play(1)["token"]
    third = c.request_play(3)["token"]
    assert third > second > first and c.state == "switching"
    events = _drive(c, lambda c, es: c.state == "playing", timeout=3)
    assert calls == [0, 3], "new epoch must not open until old Feeder terminal event; superseded pending must be dropped"
    assert [e["token"] for e in events] == [third] and events[0]["kind"] == "ready"
    assert c.frame == 3 and old_handle.close_calls >= 1
    c.cancel("test end")
    _drive(c, lambda c, es: c.state == "idle", timeout=3)


def test_drain_is_interruptible_by_new_epoch_and_by_cancel():
    payload = _payload(80000)
    handles = [FakeHandle(payload), FakeHandle(_payload())]
    for h in handles:
        h.reader = FakeReader(payload, block=True) if h is handles[1] else FakeReader(b"", block=True)
    calls = []
    procs = []

    def opener(frame, context):
        calls.append(frame)
        return PCMOpenedStream(handles[0] if frame == 10 else handles[1], len(payload))

    c = PCMPlaybackController(opener, ffplay_factory=lambda: procs.append(FakeProc()) or procs[-1], prebuffer_bytes=4)
    c.request_play(10)
    _drive(c, lambda c, es: c.state == "playing", timeout=2)
    assert c.begin_drain() and c.state == "draining"
    c.request_play(20)  # interrupt drain: old token invalid, new epoch only after cleanup
    assert c.state == "switching"
    _drive(c, lambda c, es: c.state == "playing", timeout=3)
    assert calls == [10, 20]
    c.cancel("stop")
    _drive(c, lambda c, es: c.state == "idle", timeout=3)
    assert handles[1].stop_requested


def test_failure_is_reported_and_never_auto_falls_back_to_another_epoch():
    calls = []

    def opener(frame, context):
        calls.append(frame)
        raise RuntimeError("no production authorization")

    c = PCMPlaybackController(opener, ffplay_factory=lambda: (_ for _ in ()).throw(AssertionError("ffplay must not start")), prebuffer_bytes=4)
    c.request_play(0)
    events = _drive(c, lambda c, es: c.state == "failed", timeout=2)
    assert events[-1]["kind"] == "failed" and "authorization" in events[-1]["message"]
    assert calls == [0] and c.state == "failed" and c.error is not None
    # A failed epoch is a terminal state and never silently calls opener again.
    assert c.poll() == []


def test_ready_from_old_token_cannot_start_a_new_video_epoch():
    old = FakeHandle(_payload(), block=True)
    new = FakeHandle(_payload(), block=True)
    # No prebuffer for old -> it never gets ready; new uses tiny target and readiness.
    old.reader.buffered_bytes = 4
    new.reader.buffered_bytes = 4
    seen = []

    def opener(frame, context):
        return PCMOpenedStream(old if frame == 1 else new, len(_payload()))

    c = PCMPlaybackController(opener, ffplay_factory=lambda: _SlowReadyProc(), prebuffer_bytes=4)
    c.request_play(1)
    # Poll until old ready event is queued; supersede before consuming it.
    time.sleep(0.03)
    token = c.request_play(2)["token"]
    events = _drive(c, lambda c, es: c.state == "playing", timeout=3)
    assert all(e["token"] == token and e["kind"] != "cancelled" for e in events)
    assert c.frame == 2 and c.token == token
    c.cancel("end")
    _drive(c, lambda c, es: c.state == "idle", timeout=3)


class _SlowReadyProc(FakeProc):
    def kill(self):
        super().kill()


class _UnconfirmedCleanupHandle(FakeHandle):
    def stop(self, timeout=None):
        self.stop_calls += 1
        self.reader.stopped.set()
        self.result = SimpleNamespace(
            expected_pcm_bytes=0, delivered_pcm_bytes=0, consumed_pcm_bytes=0,
            outcome="failed", state="failed",
            worker_exited=False, worker_returncode=None, reader_exited=False,
            pipe_closed=False, lease_cleanup_ok=False, cleanup_error="forced failed cleanup",
            worker_cleanup_verified=False, to_dict=lambda: {"outcome": "failed"},
        )
        return self.result


class _FlakyCleanupHandle(FakeHandle):
    """Initial stop fails; explicit retry_cleanup uses the new recovery result contract."""
    def __init__(self, payload: bytes, *, fail_attempts: int = 1):
        super().__init__(payload, block=True)
        self.fail_remaining = fail_attempts
        self.retry_calls = 0
        self.recovery = None

    def stop(self, timeout=None):
        self.stop_calls += 1
        self.reader.stopped.set()
        if self.result is None:
            self.result = SimpleNamespace(
                expected_pcm_bytes=0, delivered_pcm_bytes=0, consumed_pcm_bytes=0,
                outcome="cleanup_error", state="failed", worker_exited=False, worker_returncode=None,
                reader_exited=False, pipe_closed=False, lease_cleanup_ok=False,
                cleanup_error="transient cleanup failure", worker_cleanup_verified=False,
                to_dict=lambda: {"outcome": "cleanup_error"},
            )
        return self.result

    def retry_cleanup(self, wait_timeout=None):
        self.retry_calls += 1
        self.closed = True
        if self.fail_remaining > 0:
            self.fail_remaining -= 1
            values = dict(confirmed=False, original_outcome="cleanup_error", worker_exited=False,
                          worker_returncode=None, reader_exited=False, pipe_closed=False,
                          lease_cleanup_ok=False, handle_closed=True, cleanup_error="still pinned")
        else:
            values = dict(confirmed=True, original_outcome="cleanup_error", worker_exited=True,
                          worker_returncode=-9, reader_exited=True, pipe_closed=True,
                          lease_cleanup_ok=True, handle_closed=True, cleanup_error=None)
        self.recovery = SimpleNamespace(**values, to_dict=lambda: dict(values))
        return self.recovery


def _wait(predicate, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.002)
    raise AssertionError("wait timeout")


def test_unconfirmed_cleanup_emits_cleanup_failed_and_never_unlocks_pending_epoch():
    from mediastudio.playback.pcm_feeder import PCMPlaybackFeeder
    old = _UnconfirmedCleanupHandle(_payload(80000))
    old.reader.buffered_bytes = 0
    old.reader.block = True
    events = []
    feeder = PCMPlaybackFeeder(7, 0, opener=lambda: PCMOpenedStream(old, old.payload_bytes),
                               ffplay_factory=lambda: (_ for _ in ()).throw(AssertionError("no ffplay before prebuffer")),
                               event_sink=events.append, prebuffer_timeout_s=50)
    feeder.start()
    _wait(lambda: feeder._handle is old)
    feeder.cancel("review")
    _wait(lambda: bool(events))
    assert events[0]["kind"] == "cleanup_failed" and events[0]["cleanup_confirmed"] is False
    assert events[0]["cleanup"]["handle"]["result"]["worker_exited"] is False
    assert old.result.lease_cleanup_ok is False

    old2 = _UnconfirmedCleanupHandle(_payload(80000)); old2.reader.buffered_bytes = 0; old2.reader.block = True
    fresh = FakeHandle(_payload(), block=True); fresh.reader.buffered_bytes = 96000
    calls = []
    def opener(frame, context):
        calls.append(frame)
        return PCMOpenedStream(old2 if frame == 0 else fresh, old2.payload_bytes if frame == 0 else fresh.payload_bytes)
    c = PCMPlaybackController(opener, ffplay_factory=lambda: FakeProc(), prebuffer_bytes=96000)
    c.request_play(0); time.sleep(0.05); c.request_play(5)
    got = []
    end = time.monotonic() + 2
    while c.state != "cleanup_failed" and time.monotonic() < end:
        got += c.poll(); time.sleep(0.003)
    assert c.state == "cleanup_failed" and c._active is not None
    assert calls == [0], "pending epoch must not start after unconfirmed cleanup"
    assert got and got[-1]["kind"] == "cleanup_failed"
    with pytest.raises(RuntimeError, match="cleanup"):
        c.request_play(6)


def test_pending_epoch_starts_only_after_old_handle_was_closed():
    payload = _payload(80000); order = []
    class Marked(FakeHandle):
        def close(self, timeout=None):
            order.append("old_close")
            return super().close(timeout)
    old = Marked(payload, block=True); old.reader.buffered_bytes = 0
    fresh = FakeHandle(_payload(), block=True); fresh.reader.buffered_bytes = 96000
    def opener(frame, context):
        if frame == 5:
            order.append("new_open")
        return PCMOpenedStream(old if frame == 0 else fresh, payload if frame == 0 else fresh.payload_bytes)
    c = PCMPlaybackController(opener, ffplay_factory=lambda: FakeProc(), prebuffer_bytes=96000)
    c.request_play(0); time.sleep(0.05); c.request_play(5)
    _drive(c, lambda c, es: c.state == "playing", timeout=3)
    assert order == ["old_close", "new_open"] and old.closed and old.close_calls == 1
    c.cancel("end")
    _drive(c, lambda c, es: c.state == "idle", timeout=3)


@pytest.mark.parametrize("size", [1200, 32000, 96000])
def test_prebuffer_target_is_clamped_to_expected_length(size):
    payload = (bytes(range(256)) * ((size + 255) // 256))[:size]
    h = FakeHandle(payload, block=True); h.reader.buffered_bytes = size
    procs = []
    c = PCMPlaybackController(lambda f, x: PCMOpenedStream(h, len(payload)),
                              ffplay_factory=lambda: procs.append(FakeProc()) or procs[-1],
                              prebuffer_bytes=96000, prebuffer_timeout_s=0.3)
    c.request_play(0)
    _drive(c, lambda c, es: c.state == "playing", timeout=2)
    assert procs
    drained: list[bytes] = []
    reader_thread = threading.Thread(target=lambda: drained.append(_drain_pipe(procs[0].read_fd)))
    reader_thread.start()
    c.begin_drain(); h.reader.block = False
    _drive(c, lambda c, es: c.state == "idle", timeout=2)
    reader_thread.join(timeout=2)
    raw = drained[0]; os.close(procs[0].read_fd)
    assert len(raw) == 44 + size and raw[44:] == payload
    assert struct.unpack_from("<I", raw, 40)[0] == size


def test_bad_expected_byte_alignment_is_rejected_before_ffplay():
    payload = _payload(1200); h = FakeHandle(payload); h.reader.buffered_bytes = 1200
    events = []
    c = PCMPlaybackController(lambda f, x: PCMOpenedStream(h, 1201),
                              ffplay_factory=lambda: (_ for _ in ()).throw(AssertionError("ffplay must not start")),
                              prebuffer_bytes=96000)
    c.request_play(0)
    _drive(c, lambda c, es: c.state == "failed", timeout=2)
    state = c.snapshot()
    assert "multiple of 4" in state["error"]


def test_cleanup_failed_can_be_retried_to_verified_terminal_and_releases_epoch():
    payload = _payload(80000)
    flaky = _FlakyCleanupHandle(payload, fail_attempts=0)
    flaky.reader.buffered_bytes = 0
    fresh = FakeHandle(_payload(), block=True); fresh.reader.buffered_bytes = 96000
    calls = []
    def opener(frame, context):
        calls.append(frame)
        return PCMOpenedStream(flaky if frame == 0 else fresh, flaky.payload_bytes if frame == 0 else fresh.payload_bytes)
    c = PCMPlaybackController(opener, ffplay_factory=lambda: FakeProc(), prebuffer_bytes=96000)
    c.request_play(0)
    _wait(lambda: c._active is not None and c._active._handle is flaky)
    c.cancel("pause")
    _drive(c, lambda c, es: c.state == "cleanup_failed", timeout=3)
    assert c._active is not None and c.snapshot()["retry_available"] is True
    with pytest.raises(RuntimeError):
        c.request_play(9)
    with pytest.raises(RuntimeError):
        c.request_play(0)
    assert c.retry_cleanup() is True
    assert c.state == "cleanup_retrying"
    events = _drive(c, lambda c, es: c.state == "idle", timeout=3)
    assert flaky.stop_calls == 1 and flaky.retry_calls == 1 and flaky.closed and c._active is None
    assert any(e["kind"] == "cleanup_recovered" for e in events)
    assert c.request_play(7)["state"] in ("starting", "playing")
    _drive(c, lambda c, es: c.state == "playing", timeout=3)
    assert calls == [0, 7]
    c.cancel("end"); _drive(c, lambda c, es: c.state == "idle", timeout=3)


def test_close_escalates_one_retry_after_cleanup_failed_and_closes_on_recovery():
    payload = _payload(80000)
    flaky = _FlakyCleanupHandle(payload, fail_attempts=0)
    flaky.reader.buffered_bytes = 96000
    c = PCMPlaybackController(lambda f, x: PCMOpenedStream(flaky, flaky.payload_bytes),
                              ffplay_factory=lambda: FakeProc(), prebuffer_bytes=4)
    c.request_play(0); _drive(c, lambda c, es: c.state == "playing", timeout=2)
    c.begin_close(timeout_s=5.0)
    events = _drive(c, lambda c, es: c.state == "closed", timeout=3)
    assert flaky.stop_calls == 1 and flaky.retry_calls == 1 and flaky.closed and c._active is None
    assert any(e["kind"] == "cleanup_failed" for e in events) and events[-1]["kind"] == "closed"
    assert c.begin_close()["state"] == "closed"


def test_unrecoverable_cleanup_stays_diagnostic_after_timeout_then_explicit_retry_recovers():
    payload = _payload(80000)
    flaky = _FlakyCleanupHandle(payload, fail_attempts=10)
    flaky.reader.buffered_bytes = 96000
    c = PCMPlaybackController(lambda f, x: PCMOpenedStream(flaky, flaky.payload_bytes),
                              ffplay_factory=lambda: FakeProc(), prebuffer_bytes=4)
    c.request_play(0); _drive(c, lambda c, es: c.state == "playing", timeout=2)
    c.begin_close(timeout_s=0.05)
    events = []
    end = time.monotonic() + 2
    while not c._close_timed_out and time.monotonic() < end:
        events += c.poll(); time.sleep(0.005)
    events += c.poll()
    snap = c.snapshot()
    assert c._close_timed_out and snap["close_pending"] and snap["state"] != "closed"
    assert c._active is not None and not c.close(timeout=0.01)
    assert not any(e["kind"] == "closed" for e in events)
    # The automatic attempt was not an infinite loop; an explicit retry can recover.
    flaky.fail_remaining = 0
    assert c.retry_cleanup() is True
    _drive(c, lambda c, es: c.state == "closed", timeout=3)
    assert c._active is None and not c.snapshot()["close_pending"]
    assert c.error is None
