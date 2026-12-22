"""Stage S.1 verification-only bounded timing diagnostics.

Does not modify production modules. Optional Condition-method wrappers and polling
inject observation overhead into the observed epoch; this is disclosed with every
snapshot. No unbounded event list is kept: rolling and focused windows are fixed
capacity deques. Timestamps are monotonic_ns.
"""
from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import os
import sys
import threading
import time
from typing import Any


class RealtimeDiagnosticRecorder:
    def __init__(self, handle: Any, *, t0_ns: int, expected_bytes: int, bytes_per_second: int = 192_000, capacity: int = 16_384,
                 focus_before_ms: int = 3_000, focus_after_ms: int = 2_000, poll_interval_ms: float | None = 2.0, label: str = "") -> None:
        if type(capacity) is not int or capacity <= 0: raise ValueError("capacity must be positive int")
        if focus_before_ms < 0 or focus_after_ms < 0: raise ValueError("focus windows must be nonnegative")
        if poll_interval_ms is not None and poll_interval_ms < 0.5: raise ValueError("poll interval must be >=0.5ms")
        self.handle = handle; self.t0_ns = int(t0_ns); self.expected_bytes = int(expected_bytes); self.bytes_per_second = int(bytes_per_second); self.capacity = capacity
        self.focus_before_ns = int(focus_before_ms * 1_000_000); self.focus_after_ns = int(focus_after_ms * 1_000_000); self.poll_interval_ms = poll_interval_ms; self.label = label
        self._lock = threading.Lock(); self._ring: deque[dict[str, Any]] = deque(maxlen=capacity); self._focus: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._seq = 0; self._emitted = 0; self._evicted = 0; self._trigger_ns: int | None = None; self._focus_deadline_ns: int | None = None
        self._t_play_ns: int | None = None; self._b0 = 0; self._stop = threading.Event(); self._thread: threading.Thread | None = None
        self._thread_cpu_start_ns = 0; self._thread_cpu_end_ns = 0; self._poll_count = 0; self._poll_late_count = 0; self._poll_error_count = 0
        self._events_by_kind: dict[str, int] = {}; self._hooks_installed = False; self._lease = getattr(handle, "_lease", None)
        self._reader = getattr(handle, "_reader_thread", None); self._coord = getattr(handle, "_coord_thread", None)
        self._pid = int(getattr(handle, "worker_pid", 0)); self._pipe = getattr(handle, "_pipe", None)
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
        if self._kernel is not None:
            self._kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]; self._kernel.OpenProcess.restype = wintypes.HANDLE
            self._kernel.CloseHandle.argtypes = [wintypes.HANDLE]; self._kernel.CloseHandle.restype = wintypes.BOOL
            self._kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]; self._kernel.GetExitCodeProcess.restype = wintypes.BOOL
            self._kernel.PeekNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]; self._kernel.PeekNamedPipe.restype = wintypes.BOOL

    def set_play_context(self, t_play_ns: int, b0: int = 0) -> None:
        with self._lock: self._t_play_ns = int(t_play_ns); self._b0 = int(b0)

    def _append_locked(self, now: int, item: dict[str, Any]) -> None:
        if len(self._ring) == self.capacity: self._evicted += 1
        self._ring.append(item)
        if self._trigger_ns is not None and self._focus_deadline_ns is not None and now <= self._focus_deadline_ns:
            if len(self._focus) == self.capacity: self._evicted += 1
            self._focus.append(item)

    def emit(self, event: str, *, now_ns: int | None = None, **fields: Any) -> dict[str, Any]:
        now = time.monotonic_ns() if now_ns is None else int(now_ns)
        with self._lock:
            self._seq += 1; self._emitted += 1; self._events_by_kind[event] = self._events_by_kind.get(event, 0) + 1
            item = {"seq": self._seq, "monotonic_ns": now, "offset_ms": round((now - self.t0_ns) / 1_000_000, 4),
                    "thread": threading.current_thread().name, "event": event, **fields}
            self._append_locked(now, item)
        return item

    def mark_starvation(self, now_ns: int, *, planned_bytes: int, actual_bytes: int, deficit_bytes: int) -> None:
        with self._lock:
            if self._trigger_ns is not None: return
            self._trigger_ns = int(now_ns); self._focus_deadline_ns = int(now_ns) + self.focus_after_ns
            lower = int(now_ns) - self.focus_before_ns
            self._focus.extend(x for x in self._ring if lower <= x["monotonic_ns"] <= now_ns)
        self.emit("starvation_detected", now_ns=now_ns, planned_bytes=planned_bytes, actual_bytes=actual_bytes, deficit_bytes=deficit_bytes)

    def _planned_locked(self, now: int) -> int:
        if self._t_play_ns is None: return 0
        return min(self.expected_bytes, self._b0 + max(0, now - self._t_play_ns) * self.bytes_per_second // 1_000_000_000)

    @staticmethod
    def _location(thread: threading.Thread | None) -> str | None:
        if thread is None or thread.ident is None: return None
        frame = sys._current_frames().get(thread.ident)
        if frame is None: return None
        name = os.path.basename(frame.f_code.co_filename); return f"{name}:{frame.f_code.co_name}:{frame.f_lineno}"

    def _pipe_available(self) -> int | None:
        if self._kernel is None: return None
        try:
            import msvcrt
            fd = self._pipe.fileno(); os_handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd)); available = wintypes.DWORD()
            ok = self._kernel.PeekNamedPipe(os_handle, None, 0, None, ctypes.byref(available), None)
            return int(available.value) if ok else None
        except Exception:
            return None

    def _worker_alive(self) -> bool | None:
        if self._kernel is None or not self._pid: return None
        h = self._kernel.OpenProcess(0x1000, False, self._pid)
        if not h: return False
        try:
            code = wintypes.DWORD()
            return bool(self._kernel.GetExitCodeProcess(h, ctypes.byref(code))) and int(code.value) == 259
        finally:
            self._kernel.CloseHandle(h)

    def _poll_once(self) -> None:
        started_ns = time.monotonic_ns(); now = started_ns; h = self.handle
        try:
            with h._cv:
                delivered = h._delivered; consumed = h._consumed; buffered = len(h._buffer); peak = h._peak
                state = h._state.value; reader_alive = h._reader_thread.is_alive(); coord_alive = h._coord_thread.is_alive()
            with self._lock:
                planned = self._planned_locked(now); bps = self.bytes_per_second
            deficit = max(planned - consumed, 0)
            self.emit("poll", now_ns=now, poll_duration_ms=round((time.monotonic_ns() - started_ns) / 1_000_000, 4), delivered_bytes=delivered, consumed_bytes=consumed, buffered_bytes=buffered, peak_buffer_bytes=peak, planned_bytes=planned, deficit_bytes=deficit,
                      buffer_capacity_bytes=h._config.max_buffer_bytes, stream_state=state, pipe_available_bytes=self._pipe_available(), worker_pid=self._pid, worker_alive=self._worker_alive(),
                      reader_alive=reader_alive, coordinator_alive=coord_alive, reader_location=self._location(self._reader), coordinator_location=self._location(self._coord),
                      lease_exists=self._lease.exists() if self._lease is not None else None)
        except Exception as exc:
            self._poll_error_count += 1; self.emit("poll_error", now_ns=now, error=f"{type(exc).__name__}: {exc}")

    def _poll_loop(self) -> None:
        interval_ns = int(self.poll_interval_ms * 1_000_000); next_ns = time.monotonic_ns(); self._thread_cpu_start_ns = time.thread_time_ns()
        self.emit("diagnostic_poll_start", poll_interval_ms=self.poll_interval_ms, capacity=self.capacity)
        while not self._stop.wait(max(0.0, (next_ns - time.monotonic_ns()) / 1_000_000_000)):
            self._poll_once(); self._poll_count += 1; next_ns += interval_ns; now = time.monotonic_ns()
            if now > next_ns + interval_ns:
                self._poll_late_count += 1; next_ns = now + interval_ns
        self._thread_cpu_end_ns = time.thread_time_ns(); self.emit("diagnostic_poll_end")

    def start_polling(self) -> None:
        if self.poll_interval_ms is None or self._thread is not None: return
        self._thread = threading.Thread(target=self._poll_loop, name="StageS1DiagnosticPoll", daemon=True); self._thread.start()

    def install_condition_hooks(self) -> None:
        """Verification-local wrappers around this one handle's existing Condition methods."""
        if self._hooks_installed: return
        cv = self.handle._cv; orig_wait = cv.wait; orig_notify_all = cv.notify_all; rec = self
        def wait(timeout: float | None = None):
            started = time.monotonic_ns(); rec.emit("cv_wait_enter", now_ns=started, timeout_ms=None if timeout is None else round(timeout * 1000.0, 3))
            try:
                result = orig_wait(timeout)
            except BaseException as exc:
                rec.emit("cv_wait_exit", now_ns=time.monotonic_ns(), waited_ms=round((time.monotonic_ns() - started) / 1_000_000, 4), exception=f"{type(exc).__name__}: {exc}")
                raise
            ended = time.monotonic_ns(); rec.emit("cv_wait_exit", now_ns=ended, waited_ms=round((ended - started) / 1_000_000, 4), notified=bool(result)); return result
        def notify_all():
            h = rec.handle
            rec.emit("cv_notify_all", buffered_bytes=len(h._buffer), delivered_bytes=h._delivered, consumed_bytes=h._consumed, stream_state=h._state.value)
            return orig_notify_all()
        cv.wait = wait; cv.notify_all = notify_all; self._hooks_installed = True; self.emit("condition_hooks_installed")

    def snapshot(self, *, trigger_only: bool = False) -> dict[str, Any]:
        if self._thread is not None and self._thread.is_alive(): raise RuntimeError("stop polling before snapshot")
        with self._lock:
            events = list(self._focus) if self._trigger_ns is not None else list(self._ring)
            return {"label": self.label, "capacity": self.capacity, "rolling_capacity": self.capacity, "focus_before_ms": self.focus_before_ns / 1_000_000, "focus_after_ms": self.focus_after_ns / 1_000_000,
                    "poll_interval_ms": self.poll_interval_ms, "emitted": self._emitted, "in_ring": len(self._ring), "evicted": self._evicted, "events_by_kind": dict(self._events_by_kind),
                    "trigger_ns": self._trigger_ns, "trigger_offset_ms": None if self._trigger_ns is None else round((self._trigger_ns - self.t0_ns) / 1_000_000, 4),
                    "focus_deadline_ns": self._focus_deadline_ns, "events_included": len(events), "events": events, "poll_count": self._poll_count, "poll_late_count": self._poll_late_count, "poll_error_count": self._poll_error_count,
                    "sampler_thread_cpu_seconds": round((self._thread_cpu_end_ns - self._thread_cpu_start_ns) / 1_000_000_000, 6) if self._thread_cpu_end_ns else None,
                    "condition_hooks_installed": self._hooks_installed,
                    "overhead_warning": "Optional diagnostic mode adds Condition wrappers and high-frequency cv-lock/pipe/frame polling; it can perturb scheduling. Not zero-overhead and not an acceptance performance measurement."}

    def stop_polling(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive(): self._thread.join(timeout=5)
