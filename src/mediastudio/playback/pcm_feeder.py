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


def default_ffplay_factory(
    executable: str | os.PathLike[str], *, cwd: str | os.PathLike[str] | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    """Start the explicitly bound ffplay; never resolve it from PATH."""
    if executable is None or not str(executable):
        raise ValueError("an explicitly bound absolute ffplay executable is required")
    exe = os.fspath(executable)
    if not os.path.isabs(exe):
        raise ValueError("ffplay executable must be an absolute path")
    return subprocess.Popen(
        [exe, "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit", "-i", "pipe:0"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0,
        cwd=None if cwd is None else os.fspath(cwd), env=env,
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
        self._retry_available = False
        self._retry_running = False
        self._retry_context: dict[str, Any] | None = None
        self._retry_thread: threading.Thread | None = None
        self._cleanup_attempt = 1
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

    def _finish_terminal(self, handle: Any, kind: str, detail: dict[str, Any]) -> None:
        """Verify cleanup and emit the requested terminal; cleanup failure is retryable."""
        confirmed, cleanup = self._cleanup_cancelled(handle)
        if confirmed:
            with self._lock:
                self._handle = self._proc = None
                self._retry_available = False
                self._retry_running = False
                self._retry_context = None
            self._emit(kind, cleanup_confirmed=True, cleanup=cleanup,
                       retried=self._cleanup_attempt > 1, cleanup_attempt=self._cleanup_attempt, **detail)
            return
        with self._lock:
            self._retry_available = True
            self._retry_running = False
            self._retry_context = {"kind": kind, "detail": dict(detail)}
        self._emit("cleanup_failed", cleanup_confirmed=False, cleanup=cleanup,
                   requested_terminal=kind, cleanup_attempt=self._cleanup_attempt,
                   message="PCM cleanup was not confirmed; an explicit retry is required", detail=detail)

    def request_cleanup_retry(self) -> bool:
        """Retry the retained handle/proc cleanup on a fresh daemon thread.

        No new epoch is opened. Success only emits the originally requested
        terminal kind with cleanup_confirmed=True; failure repeats cleanup_failed.
        """
        with self._lock:
            if self._retry_available is not True or self._retry_running or self._handle is None:
                return False
            if not callable(getattr(self._handle, "retry_cleanup", None)):
                return False
            self._retry_running = True
            self._cleanup_attempt += 1
            context = dict(self._retry_context or {})
            handle = self._handle
        def retry_worker() -> None:
            try:
                self._retry_terminal(handle, str(context.get("kind", "failed")), dict(context.get("detail") or {}))
            except BaseException as exc:
                with self._lock:
                    self._retry_running = False
                    self._retry_available = True
                self._emit("cleanup_failed", cleanup_confirmed=False, cleanup=None,
                           requested_terminal=context.get("kind", "failed"), cleanup_attempt=self._cleanup_attempt,
                           message=f"PCM cleanup retry raised {type(exc).__name__}: {exc}")
        thread = threading.Thread(target=retry_worker, name=f"PCMFeederRetry-{self.token}-{self._cleanup_attempt}", daemon=True)
        self._retry_thread = thread
        thread.start()
        return True

    def _retry_terminal(self, handle: Any, kind: str, detail: dict[str, Any]) -> None:
        """Recover through PCMStreamHandle.retry_cleanup only; never replay stop()."""
        ffplay = self._stop_ffplay()
        recovery_dict: dict[str, Any] | None = None
        error: str | None = None
        try:
            recovery = handle.retry_cleanup(wait_timeout=self._cleanup_timeout_s)
            recovery_dict = recovery.to_dict() if hasattr(recovery, "to_dict") else dict(recovery)
            # Do not trust a single advertised flag: require every live
            # resource field from the independent recovery result.
            confirmed = bool(
                ffplay["confirmed"] and recovery_dict.get("confirmed") is True
                and recovery_dict.get("original_outcome") == "cleanup_error"
                and recovery_dict.get("worker_exited") is True
                and recovery_dict.get("worker_returncode") is not None
                and recovery_dict.get("reader_exited") is True
                and recovery_dict.get("pipe_closed") is True
                and recovery_dict.get("lease_cleanup_ok") is True
                and recovery_dict.get("handle_closed") is True
                and not recovery_dict.get("cleanup_error")
            )
        except BaseException as exc:
            error = f"{type(exc).__name__}: {exc}"
            confirmed = False
        cleanup = {"ffplay": ffplay, "recovery": recovery_dict, "error": error}
        if confirmed:
            with self._lock:
                self._handle = self._proc = None
                self._retry_available = False
                self._retry_running = False
                self._retry_context = None
            self._emit(kind, cleanup_confirmed=True, cleanup=cleanup, retried=True,
                       cleanup_attempt=self._cleanup_attempt, **detail)
            return
        with self._lock:
            self._retry_running = False
            self._retry_available = True
        self._emit("cleanup_failed", cleanup_confirmed=False, cleanup=cleanup,
                   requested_terminal=kind, cleanup_attempt=self._cleanup_attempt,
                   message=error or "PCM cleanup retry was not confirmed", detail=detail)

    def _stop_ffplay(self) -> dict[str, Any]:
        """Kill (if needed), wait for exit and verify; return auditable details."""
        with self._lock:
            proc = self._proc
        if proc is None:
            return {"confirmed": True, "present": False, "returncode": None, "errors": []}
        errors: list[str] = []
        try:
            if proc.poll() is None:
                proc.kill()
        except BaseException as exc:
            errors.append(f"ffplay.kill: {type(exc).__name__}: {exc}")
        try:
            proc.wait(timeout=5.0)
        except BaseException as exc:
            errors.append(f"ffplay.wait: {type(exc).__name__}: {exc}")
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except BaseException as exc:
            errors.append(f"ffplay.stdin.close: {type(exc).__name__}: {exc}")
        try:
            poll = proc.poll()
        except BaseException as exc:
            errors.append(f"ffplay.poll: {type(exc).__name__}: {exc}")
            poll = None
        confirmed = poll is not None
        return {"confirmed": confirmed, "present": True, "returncode": poll, "errors": errors}

    @staticmethod
    def _cleanup_fields(result: Any) -> dict[str, Any]:
        names = ("worker_exited", "worker_returncode", "reader_exited", "pipe_closed",
                 "lease_cleanup_ok", "cleanup_error", "worker_cleanup_verified", "outcome", "state")
        fields = {}
        for name in names:
            value = getattr(result, name, None)
            fields[name] = value.value if hasattr(value, "value") else value
        return fields

    def _cleanup_cancelled(self, handle: Any) -> tuple[bool, dict[str, Any]]:
        cleanup: dict[str, Any] = {"ffplay": None, "handle": None}
        if handle is not None:
            try:
                handle.request_stop()
            except BaseException as exc:
                cleanup.setdefault("request_stop_error", f"{type(exc).__name__}: {exc}")
        cleanup["ffplay"] = self._stop_ffplay()
        handle_ok = handle is None
        if handle is not None:
            stop_error = None
            close_error = None
            try:
                handle.stop(timeout=self._cleanup_timeout_s)
            except BaseException as exc:
                stop_error = f"{type(exc).__name__}: {exc}"
            try:
                handle.close(timeout=self._cleanup_timeout_s)
            except BaseException as exc:
                close_error = f"{type(exc).__name__}: {exc}"
            try:
                result = handle.result
                closed = bool(handle.closed)
            except BaseException as exc:
                result, closed = None, False
                cleanup["state_error"] = f"{type(exc).__name__}: {exc}"
            fields = self._cleanup_fields(result) if result is not None else {}
            handle_ok = bool(
                result is not None and closed
                and fields.get("worker_exited") is True
                and fields.get("worker_returncode") is not None
                and fields.get("reader_exited") is True
                and fields.get("pipe_closed") is True
                and fields.get("lease_cleanup_ok") is True
                and not fields.get("cleanup_error")
            )
            cleanup["handle"] = {
                "confirmed": handle_ok, "closed": closed, "result": fields,
                "stop_error": stop_error, "close_error": close_error,
            }
        confirmed = bool(handle_ok and cleanup["ffplay"]["confirmed"])
        return confirmed, cleanup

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
            prebuffer_target = min(self._prebuffer_bytes, expected_bytes)
            started = time.monotonic()
            while True:
                if self._cancel.is_set():
                    raise _PCMFeederCancelled()
                if handle.reader.buffered_bytes >= prebuffer_target:
                    break
                if handle.result is not None:
                    raise RuntimeError(f"PCM stream ended before prebuffer: {handle.result.to_dict()}")
                if time.monotonic() - started >= self._prebuffer_timeout_s:
                    raise TimeoutError(f"PCM prebuffer timeout: {handle.reader.buffered_bytes}/{prebuffer_target} bytes")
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
            if not bool(getattr(handle, "closed", False)):
                raise RuntimeError("PCM handle was not confirmed closed after a completed stream")
            with self._lock:
                self._handle = self._proc = None
            self._emit("completed", cleanup_confirmed=True, result=result.to_dict())
        except _PCMFeederCancelled as exc:
            self._finish_terminal(handle, "cancelled", {"reason": str(exc) or "cancelled"})
        except BaseException as exc:
            self._finish_terminal(handle, "failed", {"error_type": type(exc).__name__, "message": str(exc)})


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
        self._close_deadline: float | None = None
        self._close_timed_out = False
        self._close_retry_started = False

    def _new_feeder(self, token: int, frame: int, context: Any) -> PCMPlaybackFeeder:
        return PCMPlaybackFeeder(
            token, frame, opener=lambda: self._opener(frame, context), ffplay_factory=self._ffplay_factory,
            event_sink=self._inbox.put, prebuffer_bytes=self._prebuffer_bytes,
            prebuffer_timeout_s=self._prebuffer_timeout_s,
        )

    def _launch_pending(self) -> None:
        if self._pending is None or self._closed or self.state == "cleanup_failed" or self._active is not None:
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
        if self.state == "cleanup_failed":
            raise RuntimeError("PCM cleanup was not confirmed; no new epoch may start")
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
        if self._active is not None:
            if self.state == "cleanup_failed":
                return self.token
            self.error = None
            self._active.cancel(reason)
            if self.state not in ("switching", "closing", "closing_timeout"):
                self.state = "cancelling"
        elif not self._closed and self.state not in ("idle", "failed"):
            self.state = "idle"
        return self.token

    def retry_cleanup(self) -> bool:
        """Explicit recovery entry after cleanup_failed; still never unlocks pending."""
        if self._active is None or self.state != "cleanup_failed":
            return False
        retry = getattr(self._active, "request_cleanup_retry", None)
        if not callable(retry) or not retry():
            return False
        self.state = "cleanup_retrying"
        self.error = None
        return True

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
            if kind == "cleanup_failed":
                # The feeder thread has ended, but the process/thread/lease
                # confirmation did not pass. Keep ownership pinned: no terminal
                # success is published and no queued epoch may start.
                self._pending = None
                self.state = "cleanup_failed"
                self.error = str(event.get("message") or "PCM cleanup was not confirmed")
                out.append({**event, "token": self.token, "owner_token": event_token, "cleanup_confirmed": False})
                if self._closed and not self._close_retry_started:
                    # One automatic escalation attempt while closing. Further
                    # failures stay pinned and can be retried explicitly.
                    self._close_retry_started = True
                    self.retry_cleanup()
                continue
            if kind in ("completed", "cancelled", "failed"):
                if event.get("cleanup_confirmed") is not True:
                    self._pending = None
                    self.state = "cleanup_failed"
                    self.error = "PCM terminal arrived without confirmed cleanup"
                    continue
                was_cleanup_retrying = self.state == "cleanup_retrying"
                self._active = None
                self._active_token = None
                if self._closed:
                    self.state = "closed"
                    self._close_deadline = None
                    self.error = None
                    out.append({"token": self.token, "kind": "closed", "cleanup_confirmed": True,
                                "terminal_kind": kind, "owner_token": event_token, "recovered": was_cleanup_retrying})
                    continue
                if current:
                    if kind == "failed":
                        self.state = "failed"
                        self.error = str(event.get("message") or event.get("error_type") or "PCM playback failed")
                        out.append({**event, "recovered": was_cleanup_retrying})
                    elif kind == "completed":
                        was_draining = self.state == "draining"
                        self.state = "idle"
                        if was_draining:
                            event = {**event, "drain": True}
                        out.append(event)
                    else:
                        self.state = "idle"
                        if was_cleanup_retrying:
                            out.append({"token": self.token, "kind": "cleanup_recovered",
                                        "cleanup_confirmed": True, "terminal_kind": kind})
                elif self._pending is None and self.state in ("cancelling", "switching", "cleanup_retrying"):
                    # The terminal event belongs to an invalidated token. It is
                    # intentionally not published, but its cleanup still ends
                    # the cancellation/switching state.
                    self.state = "idle"
                    if was_cleanup_retrying:
                        out.append({"token": self.token, "kind": "cleanup_recovered",
                                    "cleanup_confirmed": True, "terminal_kind": kind, "owner_token": event_token})
                if self._pending is not None and self._pending[0] == self.token:
                    self._launch_pending()
                continue
            # Unknown feeder event is ignored; it must not alter video state.
        if (
            self._closed and self._active is not None and self._close_deadline is not None
            and not self._close_timed_out and time.monotonic() >= self._close_deadline
        ):
            self._close_timed_out = True
            if self.state != "cleanup_failed":
                self.state = "closing_timeout"
            self.error = "PCM close timed out with cleanup still pending"
            # Preserve ownership. If cleanup already failed, escalate through
            # the explicit retry path once; otherwise re-signal interruption.
            if self.state == "cleanup_failed" and not self._close_retry_started:
                self._close_retry_started = True
                self.retry_cleanup()
            else:
                self._active.cancel("close_timeout")
            out.append({"token": self.token, "kind": "close_timeout", "cleanup_confirmed": False})
        return out

    def snapshot(self) -> dict[str, Any]:
        return {"backend": "pcm_stream", "token": self.token, "state": self.state, "frame": self.frame,
                "error": self.error, "close_pending": bool(self._closed and self._active is not None),
                "close_timed_out": self._close_timed_out,
                "retry_available": bool(
                    self._active is not None and self.state == "cleanup_failed"
                    and getattr(self._active, "_retry_available", False)
                    and callable(getattr(getattr(self._active, "_handle", None), "retry_cleanup", None))
                ),
                "cleanup_attempt": None if self._active is None else getattr(self._active, "_cleanup_attempt", None)}

    def begin_close(self, timeout_s: float = 20.0) -> dict[str, Any]:
        """Non-blocking close for a GUI caller: cancel and return; poll for terminal."""
        if not self._closed:
            self._closed = True
            self.token += 1
            self._pending = None
            self._close_timed_out = False
            self._close_retry_started = False
            if self._active is not None:
                self._close_deadline = time.monotonic() + max(0.0, float(timeout_s))
                if self.state == "cleanup_failed":
                    self._close_retry_started = True
                    self.retry_cleanup()
                elif self.state != "cleanup_retrying":
                    self.state = "closing"
                    self._active.cancel("close")
            else:
                self.state = "closed"
                self._close_deadline = None
        return self.snapshot()

    def close(self, timeout: float = 20.0) -> bool:
        """Bounded blocking convenience for non-GUI callers/tests."""
        if not self._closed:
            self.begin_close(timeout_s=timeout)
        deadline = time.monotonic() + timeout
        while self._active is not None and time.monotonic() < deadline:
            self.poll()
            time.sleep(0.01)
        self.poll()
        return self._active is None and self.state == "closed"
