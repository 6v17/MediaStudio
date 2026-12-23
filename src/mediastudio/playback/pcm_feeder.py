"""Bounded S1 PCM feeding for the production TimelineWindow.

The Feeder thread is the sole PCMChunkReader consumer and owns all blocking
read/write/close work.  GUI code calls only the non-blocking Controller methods
and consumes events from the main thread.  No Qt import is needed here.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from ..engines.mlt.pcm_stream import PCMStreamTimeout


@dataclass(frozen=True)
class PCMOpenedStream:
    """Fresh per-epoch PCM producer and its exact WAV data length."""
    handle: Any
    expected_pcm_bytes: int


class _PCMFeederCancelled(Exception):
    pass


def _riff_header(pcm_bytes: int) -> bytes:
    if not isinstance(pcm_bytes, int) or pcm_bytes < 0 or pcm_bytes % 4:
        raise ValueError("expected PCM bytes must be a non-negative multiple of 4")
    channels, sample_rate, bits = 2, 48_000, 16
    block = channels * bits // 8
    return (
        b"RIFF" + struct.pack("<I", 36 + pcm_bytes) + b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, sample_rate,
                                sample_rate * block, block, bits)
        + b"data" + struct.pack("<I", pcm_bytes)
    )


def default_ffplay_factory() -> subprocess.Popen[bytes]:
    exe = shutil.which("ffplay")
    if exe is None:
        raise FileNotFoundError("ffplay is required for S1 PCM playback but was not found on PATH")
    return subprocess.Popen(
        [exe, "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit", "-i", "pipe:0"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class PCMPlaybackFeeder:
    """Own one PCM epoch: opener, bounded reader, WAV feed, ffplay and cleanup.

    ``event_sink`` is called from the feeder thread; Controller puts those events
    in its main-thread poll queue. ``cancel`` is safe to call from another thread
    and never joins/blocks. The feeder thread performs the final validated cleanup.
    """

    def __init__(self, token: int, frame: int, *, opener: Callable[[], PCMOpenedStream],
                 ffplay_factory: Callable[[], Any], event_sink: Callable[[dict[str, Any]], None],
                 prebuffer_bytes: int = 96_000, prebuffer_timeout_s: float = 30.0,
                 read_timeout_s: float = 0.05, ffplay_exit_timeout_s: float = 20.0,
                 cleanup_timeout_s: float = 15.0) -> None:
        self.token = int(token)
        self.frame = int(frame)
        self._opener = opener
        self._ffplay_factory = ffplay_factory
        self._event_sink = event_sink
        self._prebuffer_bytes = int(prebuffer_bytes)
        self._prebuffer_timeout_s = float(prebuffer_timeout_s)
        self._read_timeout_s = float(read_timeout_s)
        self._ffplay_exit_timeout_s = float(ffplay_exit_timeout_s)
        self._cleanup_timeout_s = float(cleanup_timeout_s)
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._handle: Any = None
        self._proc: Any = None
        self.thread = threading.Thread(target=self._run, name=f"PCMFeeder-{self.token}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def cancel(self, reason: str = "cancel") -> None:
        """Non-blocking cross-thread cancellation.

        request_stop wakes the reader/coordinator; kill breaks a blocked pipe write.
        The feeder thread still owns waiting, join, finish and close.
        """
        self._cancel.set()
        with self._lock:
            handle, proc = self._handle, self._proc
        if handle is not None:
            try:
                handle.request_stop()
            except BaseException:
                pass
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except BaseException:
                pass

    def _emit(self, kind: str, **detail: Any) -> None:
        self._event_sink({"token": self.token, "kind": kind, "frame": self.frame, **detail})

    def _kill_proc(self) -> None:
        with self._lock:
            proc = self._proc
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except BaseException:
                pass
            try:
                proc.wait(timeout=5.0)
            except BaseException:
                pass
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
            except BaseException:
                pass

    def _cleanup_cancelled(self, handle: Any) -> None:
        if handle is not None:
            try:
                handle.request_stop()
            except BaseException:
                pass
        self._kill_proc()
        if handle is not None:
            try:
                handle.stop(timeout=self._cleanup_timeout_s)
            except BaseException:
                pass
            try:
                handle.close(timeout=self._cleanup_timeout_s)
            except BaseException:
                pass

    @staticmethod
    def _write_all(fd: int, data: bytes) -> None:
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            if not isinstance(data, (bytes, bytearray, memoryview)):
                raise TypeError("PCM chunk must be bytes-like")
            n = os.write(fd, view[offset:offset + 262_144])
            if n <= 0:
                raise OSError("os.write returned no bytes")
            offset += n

    def _run(self) -> None:
        handle = None
        try:
            if self._cancel.is_set():
                raise _PCMFeederCancelled()
            opened = self._opener()
            if not isinstance(opened, PCMOpenedStream):
                raise TypeError("stream opener must return PCMOpenedStream")
            handle = opened.handle
            with self._lock:
                self._handle = handle
            if self._cancel.is_set():
                raise _PCMFeederCancelled()
            expected_bytes = int(opened.expected_pcm_bytes)
            header = _riff_header(expected_bytes)
            started = time.monotonic()
            while True:
                if self._cancel.is_set():
                    raise _PCMFeederCancelled()
                if handle.reader.buffered_bytes >= self._prebuffer_bytes:
                    break
                if handle.result is not None:
                    raise RuntimeError(f"PCM stream ended before prebuffer: {handle.result.to_dict()}")
                if time.monotonic() - started >= self._prebuffer_timeout_s:
                    raise TimeoutError(f"PCM prebuffer timeout: {handle.reader.buffered_bytes}/{self._prebuffer_bytes} bytes")
                time.sleep(0.005)
            proc = self._ffplay_factory()
            with self._lock:
                self._proc = proc
            if self._cancel.is_set():
                raise _PCMFeederCancelled()
            if proc.stdin is None:
                raise RuntimeError("ffplay stdin pipe was not created")
            fd = proc.stdin.fileno()
            self._emit("ready")
            self._write_all(fd, header)
            while True:
                if self._cancel.is_set():
                    raise _PCMFeederCancelled()
                try:
                    chunk = handle.reader.read_chunk(timeout=self._read_timeout_s)
                except PCMStreamTimeout:
                    continue
                if not isinstance(chunk, (bytes, bytearray)) or (chunk and len(chunk) % 4):
                    raise RuntimeError("invalid PCM chunk or byte alignment")
                if chunk == b"":
                    break
                self._write_all(fd, chunk)
            if self._cancel.is_set():
                raise _PCMFeederCancelled()
            try:
                proc.stdin.close()
            except BaseException:
                pass
            deadline = time.monotonic() + self._ffplay_exit_timeout_s
            while proc.poll() is None:
                if self._cancel.is_set():
                    raise _PCMFeederCancelled()
                if time.monotonic() >= deadline:
                    raise TimeoutError("ffplay did not exit naturally after PCM EOF")
                time.sleep(0.01)
            if proc.returncode != 0:
                raise RuntimeError(f"ffplay exited with code {proc.returncode}")
            result = handle.finish(timeout=self._cleanup_timeout_s)
            if result.expected_pcm_bytes != expected_bytes or result.delivered_pcm_bytes != expected_bytes or result.consumed_pcm_bytes != expected_bytes:
                raise RuntimeError("PCM byte ledger does not match the declared WAV length")
            handle.close(timeout=self._cleanup_timeout_s)
            with self._lock:
                self._handle = self._proc = None
            self._emit("completed", result=result.to_dict())
        except _PCMFeederCancelled as exc:
            self._cleanup_cancelled(handle)
            self._emit("cancelled", reason=str(exc) or "cancelled")
        except BaseException as exc:
            self._cleanup_cancelled(handle)
            self._emit("failed", error_type=type(exc).__name__, message=str(exc))


class PCMPlaybackController:
    """Deterministic playback-epoch state machine, driven only from the main thread.

    Events are polled instead of sent through Qt signals, keeping the lifecycle
    independently testable and ensuring the Host applies them on its own thread.
    """

    def __init__(self, opener: Callable[[int, Any], PCMOpenedStream], *, ffplay_factory: Callable[[], Any] = default_ffplay_factory,
                 prebuffer_bytes: int = 96_000, prebuffer_timeout_s: float = 30.0) -> None:
        if not callable(opener):
            raise TypeError("PCM playback requires an explicit stream opener/authorization binding")
        self._opener = opener
        self._ffplay_factory = ffplay_factory
        self._prebuffer_bytes = prebuffer_bytes
        self._prebuffer_timeout_s = prebuffer_timeout_s
        self._inbox: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
        self.token = 0
        self.state = "idle"
        self.frame: int | None = None
        self.error: str | None = None
        self._active: PCMPlaybackFeeder | None = None
        self._active_token: int | None = None
        self._pending: tuple[int, int, Any] | None = None
        self._closed = False

    def _new_feeder(self, token: int, frame: int, context: Any) -> PCMPlaybackFeeder:
        return PCMPlaybackFeeder(
            token, frame, opener=lambda: self._opener(frame, context), ffplay_factory=self._ffplay_factory,
            event_sink=self._inbox.put, prebuffer_bytes=self._prebuffer_bytes,
            prebuffer_timeout_s=self._prebuffer_timeout_s,
        )

    def _launch_pending(self) -> None:
        if self._pending is None or self._closed:
            return
        token, frame, context = self._pending
        self._pending = None
        if token != self.token:
            return
        feeder = self._new_feeder(token, frame, context)
        self._active = feeder
        self._active_token = token
        self.frame = frame
        self.state = "starting"
        feeder.start()

    def request_play(self, frame: int, *, context: Any = None) -> dict[str, Any]:
        """Start a new PCM epoch. Replaces old work; never blocks for cleanup."""
        if self._closed:
            raise RuntimeError("PCM playback controller is closed")
        if not isinstance(frame, int) or isinstance(frame, bool) or frame < 0:
            raise ValueError("PCM playback requires a non-negative integer frame")
        self.token += 1
        self.error = None
        self.frame = frame
        self._pending = (self.token, frame, context)
        if self._active is not None:
            self._active.cancel("superseded")
            self.state = "switching"
        else:
            self._launch_pending()
        return {"token": self.token, "state": self.state, "frame": frame}

    def cancel(self, reason: str = "cancel") -> int:
        """Invalidate current token and interrupt current/pending audio work."""
        self.token += 1
        self._pending = None
        self.error = None
        if self._active is not None:
            self._active.cancel(reason)
            if self.state != "switching":
                self.state = "cancelling"
        elif self.state not in ("idle", "failed"):
            self.state = "idle"
        return self.token

    def begin_drain(self) -> bool:
        """Video reached last frame: keep feeding to natural EOF, remain cancellable."""
        if self._active is not None and self._active_token == self.token and self.state == "playing":
            self.state = "draining"
            return True
        return False

    def poll(self) -> list[dict[str, Any]]:
        """Apply feeder events on the main thread and return public token events."""
        out: list[dict[str, Any]] = []
        while True:
            try:
                event = self._inbox.get_nowait()
            except queue.Empty:
                break
            event_token = event.get("token")
            if self._active is None or event_token != self._active_token:
                continue
            kind = event.get("kind")
            current = event_token == self.token
            if kind == "ready":
                if current and self.state == "starting":
                    self.state = "playing"
                    out.append(event)
                else:
                    self._active.cancel("stale_ready")
                continue
            if kind in ("completed", "cancelled", "failed"):
                self._active = None
                self._active_token = None
                if current:
                    if kind == "failed":
                        self.state = "failed"
                        self.error = str(event.get("message") or event.get("error_type") or "PCM playback failed")
                        out.append(event)
                    elif kind == "completed":
                        was_draining = self.state == "draining"
                        self.state = "idle"
                        if was_draining:
                            event = {**event, "drain": True}
                        out.append(event)
                    else:
                        self.state = "idle"
                elif self._pending is None and self.state in ("cancelling", "switching"):
                    # The terminal event belongs to an invalidated token. It is
                    # intentionally not published, but its cleanup still ends
                    # the cancellation/switching state.
                    self.state = "idle"
                if self._pending is not None and self._pending[0] == self.token:
                    self._launch_pending()
                continue
            # Unknown feeder event is ignored; it must not alter video state.
        return out

    def snapshot(self) -> dict[str, Any]:
        return {"backend": "pcm_stream", "token": self.token, "state": self.state, "frame": self.frame, "error": self.error}

    def close(self, timeout: float = 20.0) -> bool:
        """Close from the main thread with bounded wait; no Qt event loop needed."""
        self._closed = True
        self.token += 1
        self._pending = None
        if self._active is not None:
            self._active.cancel("close")
        deadline = time.monotonic() + timeout
        while self._active is not None and time.monotonic() < deadline:
            self.poll()
            time.sleep(0.01)
        self.poll()
        self.state = "idle" if self._active is None else "cancelling"
        return self._active is None
