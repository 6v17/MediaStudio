"""Phase 1.8.4-7C-2 independent continuous raw s16le PCM stdout supervisor.

One call = one fresh MLT worker subprocess + fresh Graph/Session/Consumer.
Only this module's parent-side coordinator commits terminal states. No Feeder,
Qt, TimelineWindow, legacy WAV or cache integration belongs here.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any

from mediastudio.core.project import Project
from mediastudio.engines.mlt.audio_export_plan import AudioExportPolicy, plan_audio_export
from mediastudio.engines.mlt.audio_export_session import (
    AudioDecodeAuthorization,
    AudioExportAuthorizationError,
    AudioExportSessionError,
    expected_pcm_sample_frames,
)
from mediastudio.engines.mlt.runtime import RUNTIME_VERSION, RuntimeLayout


class PCMStreamError(RuntimeError):
    """Base class for typed continuous PCM stream failures."""


class PCMStreamStateError(PCMStreamError):
    """Operation is illegal for the observed stream state/buffer."""


class PCMStreamConsumerOwnershipError(PCMStreamError):
    """A different thread tried to consume a reader already owned by one thread."""


class PCMStreamStartError(PCMStreamError):
    """The epoch could not be planned/launched."""


class PCMStreamTimeout(PCMStreamError):
    """A bounded wait elapsed; the stream state/counters did not change."""


class PCMStreamFailure(PCMStreamError):
    def __init__(self, result: PCMStreamResult) -> None:
        self.result = result
        super().__init__(f"PCM stream failed: outcome={result.outcome.value}, delivered={result.delivered_pcm_bytes}/{result.expected_pcm_bytes}, consumed={result.consumed_pcm_bytes}: {result.error_message or ''}")


class PCMStreamCancelled(PCMStreamError):
    def __init__(self, result: PCMStreamResult) -> None:
        self.result = result
        super().__init__(f"PCM stream cancelled by caller: delivered={result.delivered_pcm_bytes}/{result.expected_pcm_bytes}, consumed={result.consumed_pcm_bytes}")


class PCMStreamState(str, Enum):
    STARTING = "starting"
    STREAMING = "streaming"
    SOURCE_EOF = "source_eof"
    CANCELLING = "cancelling"
    FAILING = "failing"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class PCMStreamOutcome(str, Enum):
    COMPLETED = "completed"
    EARLY_EOF = "early_eof"
    CANCELLED_BY_CALLER = "cancelled_by_caller"
    CONSUMER_ERROR = "consumer_error"
    PROTOCOL_ERROR = "protocol_error"
    INTEGRITY_MISMATCH = "integrity_mismatch"
    TRANSPORT_ERROR = "transport_error"
    CLEANUP_ERROR = "cleanup_error"
    COORDINATOR_ERROR = "coordinator_error"


@dataclass(frozen=True)
class PCMStreamConfig:
    start_frame: int = 0
    max_buffer_bytes: int = 192_000
    read_chunk_bytes: int = 65_536
    stderr_tail_bytes: int = 16_384

    def __post_init__(self) -> None:
        for name in ("start_frame", "max_buffer_bytes", "read_chunk_bytes", "stderr_tail_bytes"):
            value = getattr(self, name)
            if type(value) is not int:
                raise TypeError(f"{name} must be an int")
        if self.start_frame < 0:
            raise ValueError("start_frame must be >= 0")
        if self.max_buffer_bytes <= 0 or self.max_buffer_bytes % 4:
            raise ValueError("max_buffer_bytes must be a positive multiple of 4")
        if self.read_chunk_bytes <= 0 or self.read_chunk_bytes % 4:
            raise ValueError("read_chunk_bytes must be a positive multiple of 4")
        if self.read_chunk_bytes > self.max_buffer_bytes:
            raise ValueError("read_chunk_bytes must be <= max_buffer_bytes")
        if self.stderr_tail_bytes < 0:
            raise ValueError("stderr_tail_bytes must be >= 0")


@dataclass(frozen=True)
class PCMStreamResult:
    epoch_id: str
    graph_kind: str
    plan_id: str
    start_frame: int
    expected_sample_frames: int
    expected_pcm_bytes: int
    delivered_pcm_bytes: int
    consumed_pcm_bytes: int
    discarded_buffer_bytes: int
    peak_buffer_bytes: int
    observed_excess_bytes: int
    pcm_format: str
    channels: int
    sample_width_bytes: int
    sample_rate: int
    worker_pid: int | None
    worker_returncode: int | None
    worker_exited: bool
    consumer_run_rc: int | None
    consumer_stop_called: bool
    state: PCMStreamState
    outcome: PCMStreamOutcome
    error_message: str | None
    source_eof_seen: bool
    reader_exited: bool
    pipe_closed: bool
    worker_cleanup_verified: bool
    forced_terminated: bool
    cleanup_error: str | None
    stderr_tail: str
    lease_cleanup_ok: bool
    authorized_profiles: tuple[str, ...]
    authorization_basis: str

    def to_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        d["state"] = self.state.value; d["outcome"] = self.outcome.value; d["authorized_profiles"] = list(self.authorized_profiles)
        return d


@dataclass(frozen=True)
class PCMCleanupRecoveryResult:
    """Explicit post-CLEANUP_ERROR reclamation record; never changes PCMResult."""
    original_outcome: str
    original_error_message: str | None
    confirmed: bool
    worker_exited: bool
    worker_returncode: int | None
    reader_exited: bool
    pipe_closed: bool
    lease_cleanup_ok: bool
    handle_closed: bool
    cleanup_error: str | None
    attempt: int

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


_TERMINATE_TIMEOUT = 5.0
_KILL_TIMEOUT = 3.0
_NORMAL_EXIT_TIMEOUT = 15.0
# Use the real interpreter, not a venv redirector that would make Popen.pid
# identify a launcher process rather than the worker reporting its own PID.
_WORKER_PYTHON = getattr(sys, "_base_executable", sys.executable)


def _truncate_err(message: str) -> str:
    return str(message)[:1000]


class PCMChunkReader:
    def __init__(self, handle: PCMStreamHandle) -> None:
        self._handle = handle

    @property
    def capacity_bytes(self) -> int:
        return self._handle._config.max_buffer_bytes

    @property
    def buffered_bytes(self) -> int:
        with self._handle._cv:
            return len(self._handle._buffer)

    @property
    def peak_buffered_bytes(self) -> int:
        with self._handle._cv:
            return self._handle._peak

    @property
    def consumer_thread_id(self) -> int | None:
        with self._handle._cv:
            return self._handle._consumer_owner

    def _args(self, max_bytes: int | None) -> int:
        n = self._handle._config.read_chunk_bytes if max_bytes is None else max_bytes
        if type(n) is not int or n <= 0 or n > self._handle._config.read_chunk_bytes or n % 4:
            raise ValueError("max_bytes must be a positive multiple of 4 and <= read_chunk_bytes")
        return n

    def _claim(self) -> int:
        tid = threading.get_ident()
        h = self._handle
        if h._consumer_owner is None:
            h._consumer_owner = tid
        elif h._consumer_owner != tid:
            raise PCMStreamConsumerOwnershipError("this PCMChunkReader is owned by another consumer thread")
        return tid

    def _read(self, max_bytes: int | None, timeout: float | None, block: bool) -> bytes | None:
        n = self._args(max_bytes)
        h = self._handle
        deadline = None if timeout is None else time.monotonic() + timeout
        with h._cv:
            self._claim()
            while True:
                if h._state is PCMStreamState.FAILED:
                    raise PCMStreamFailure(h._result)
                if h._state is PCMStreamState.CANCELLED:
                    raise PCMStreamCancelled(h._result)
                if h._state is PCMStreamState.COMPLETED:
                    return b""
                if h._state in (PCMStreamState.FAILING, PCMStreamState.CANCELLING):
                    pass  # wait for terminal resource cleanup
                elif h._buffer:
                    take = min(n, len(h._buffer)); take -= take % 4
                    if take:
                        data = bytes(h._buffer[:take]); del h._buffer[:take]
                        h._consumed += take; h._cv.notify_all()
                        return data
                elif h._state is PCMStreamState.SOURCE_EOF:
                    # Coordinator validates worker cleanup and commits terminal; never self-complete here.
                    pass
                if not block and h._state not in (PCMStreamState.FAILING, PCMStreamState.CANCELLING, PCMStreamState.SOURCE_EOF):
                    return None
                if not block and h._state in (PCMStreamState.SOURCE_EOF, PCMStreamState.FAILING, PCMStreamState.CANCELLING):
                    return None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PCMStreamTimeout("read_chunk timed out; stream state/counters unchanged")
                    h._cv.wait(remaining)
                else:
                    h._cv.wait()

    def read_chunk(self, max_bytes: int | None = None, timeout: float | None = None) -> bytes:
        return self._read(max_bytes, timeout, True)  # type: ignore[return-value]

    def try_read_chunk(self, max_bytes: int | None = None) -> bytes | None:
        return self._read(max_bytes, 0.0, False)


class PCMStreamHandle:
    """Supervisor returned by AudioExportSession.start_pcm_stream."""

    def __init__(self, *, epoch_id: str, config: PCMStreamConfig, plan: Any, expected_frames: int, expected_bytes: int, launch: dict[str, Any], authorization: AudioDecodeAuthorization, lease: Path, snapshot_path: Path, status_path: Path, stderr_path: Path, launch_path: Path, proc: subprocess.Popen[bytes], stderr_stream: Any, runtime_root: Path, expected_runtime_version: str, expected_binding_version: str) -> None:
        self._cv = threading.Condition(threading.RLock())
        self._epoch_id = epoch_id; self._config = config; self._plan = plan
        self._expected_frames = expected_frames; self._expected_bytes = expected_bytes
        self._launch = launch; self._authorization = authorization
        self._lease = lease; self._snapshot_path = snapshot_path; self._status_path = status_path; self._stderr_path = stderr_path; self._launch_path = launch_path
        self._proc = proc; self._stderr_stream = stderr_stream; self._runtime_root = runtime_root
        self._expected_runtime_version = expected_runtime_version; self._expected_binding_version = expected_binding_version
        self._pid = proc.pid; self._pipe = proc.stdout
        self._state = PCMStreamState.STARTING
        self._outcome: PCMStreamOutcome | None = None
        self._result: PCMStreamResult | None = None
        self._buffer = bytearray(); self._delivered = 0; self._consumed = 0; self._discarded = 0; self._peak = 0; self._observed_excess = 0
        self._source_eof = False; self._reader_exited = False; self._reader_error: str | None = None
        self._consumer_owner: int | None = None
        self._cancel_requested = False; self._fault: tuple[PCMStreamOutcome, str] | None = None
        self._stop_reading = False
        self._worker_rc: int | None = None; self._consumer_run_rc: int | None = None; self._consumer_stop_called = False
        self._forced_terminated = False; self._stderr_tail = ""
        self._lease_cleanup_ok = False
        self._worker_cleanup_verified = False
        self._resources_released = False
        self._recovery_lock = threading.Lock()
        self._cleanup_recovery_result: PCMCleanupRecoveryResult | None = None
        self._cleanup_recovery_attempts = 0
        self._worker_exited = False
        self._pipe_closed = False
        self._cleanup_error: str | None = None
        self._terminate_attempted = False
        self._kill_attempted = False
        self._reader = PCMChunkReader(self)
        self._reader_thread = threading.Thread(target=self._reader_loop, name=f"PCMReader-{epoch_id[:8]}", daemon=True)
        self._coord_thread = threading.Thread(target=self._coordinate, name=f"PCMCoord-{epoch_id[:8]}", daemon=True)
        self._started = time.monotonic()

    @property
    def reader(self) -> PCMChunkReader: return self._reader
    @property
    def state(self) -> PCMStreamState:
        with self._cv: return self._state
    @property
    def closed(self) -> bool:
        with self._cv: return self._result is not None and not self._coord_thread.is_alive() and self._stderr_stream.closed
    @property
    def result(self) -> PCMStreamResult | None:
        with self._cv: return self._result
    @property
    def worker_pid(self) -> int: return self._pid
    @property
    def cleanup_recovery(self) -> PCMCleanupRecoveryResult | None:
        with self._cv:
            return self._cleanup_recovery_result

    def _begin(self) -> None:
        with self._cv:
            if self._state is PCMStreamState.STARTING:
                self._state = PCMStreamState.STREAMING
        self._reader_thread.start(); self._coord_thread.start()

    def _fault_locked(self, outcome: PCMStreamOutcome, message: str) -> None:
        if self._result is None and self._fault is None:
            self._fault = (outcome, _truncate_err(message)); self._cv.notify_all()

    def _reader_loop(self) -> None:
        h = self; fd = h._pipe.fileno()
        try:
            while True:
                with h._cv:
                    while not h._stop_reading and h._delivered < h._expected_bytes and len(h._buffer) >= h._config.max_buffer_bytes:
                        h._cv.wait()
                    if h._stop_reading:
                        return
                    remaining = h._expected_bytes - h._delivered
                    capacity = h._config.max_buffer_bytes - len(h._buffer)
                    if remaining > 0:
                        n = min(h._config.read_chunk_bytes, capacity, remaining)
                        if n <= 0:
                            continue
                        guard = False
                    else:
                        n = 4096; guard = True
                data = os.read(fd, n)
                if not data:
                    with h._cv:
                        h._source_eof = True
                        if not h._stop_reading and h._state is PCMStreamState.STREAMING:
                            h._state = PCMStreamState.SOURCE_EOF
                        h._cv.notify_all()
                    return
                with h._cv:
                    if h._stop_reading:
                        return
                    if guard:
                        h._observed_excess += len(data)
                        h._fault_locked(PCMStreamOutcome.INTEGRITY_MISMATCH, f"raw stdout produced extra bytes past expected {h._expected_bytes}")
                        return
                    h._delivered += len(data); h._buffer.extend(data)
                    h._peak = max(h._peak, len(h._buffer))
                    if h._delivered % 4:
                        # Keep bounded bytes, but a terminal short/misaligned stream can never be success.
                        pass
                    h._cv.notify_all()
        except BaseException as exc:
            with h._cv:
                if not h._stop_reading and h._result is None:
                    h._reader_error = f"{type(exc).__name__}: {exc}"
                    h._fault_locked(PCMStreamOutcome.TRANSPORT_ERROR, f"reader OS error: {h._reader_error}")
                h._cv.notify_all()
        finally:
            with h._cv:
                h._reader_exited = True; h._cv.notify_all()

    def _read_status(self) -> dict[str, Any]:
        try:
            value = json.loads(self._status_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    def _status_protocol_problems(self, status: dict[str, Any], cleanup_ok: bool) -> list[str]:
        """Return protocol mismatches; any non-empty result forbids COMPLETED."""

        problems: list[str] = []
        if not status:
            return ["worker status missing/corrupt"]
        if status.get("stage") != "done":
            problems.append(f"worker status stage is {status.get('stage')!r}, expected 'done'")
        consumer_rc = status.get("consumer_run_rc")
        if type(consumer_rc) is not int:
            problems.append(f"worker status consumer_run_rc must be a strict int 0, got {consumer_rc!r} ({type(consumer_rc).__name__})")
        elif consumer_rc != 0:
            problems.append(f"worker status consumer_run_rc must be 0, got {consumer_rc!r}")
        if type(status.get("pid")) is not int or status.get("pid") != self._pid:
            problems.append(f"worker status pid {status.get('pid')!r} != launched pid {self._pid}")
        if status.get("plan_id") != self._plan.plan_id:
            problems.append("worker status plan_id mismatch")
        if status.get("mode") != self._plan.mode.value:
            problems.append("worker status mode mismatch")
        root = status.get("runtime_root")
        try:
            root_ok = isinstance(root, str) and os.path.normcase(os.path.normpath(str(Path(root).resolve()))) == os.path.normcase(os.path.normpath(str(self._runtime_root.resolve())))
        except Exception:
            root_ok = False
        if not root_ok:
            problems.append(f"worker runtime_root mismatch: {root!r} != {str(self._runtime_root)!r}")
        if status.get("runtime_version") != self._expected_runtime_version:
            problems.append(f"worker runtime_version mismatch: {status.get('runtime_version')!r} != {self._expected_runtime_version!r}")
        if status.get("binding_version") != self._expected_binding_version:
            problems.append(f"worker binding_version mismatch: {status.get('binding_version')!r} != {self._expected_binding_version!r}")
        auth_plan = status.get("authorization_plan_id")
        if auth_plan != self._plan.plan_id:
            problems.append("worker status authorization plan_id binding missing/mismatched")
        profiles = status.get("authorized_profiles")
        if not isinstance(profiles, list) or tuple(profiles) != self._authorization.profiles:
            problems.append("worker status authorized_profiles missing/mismatched")
        if status.get("authorization_basis") != self._authorization.basis:
            problems.append("worker status authorization basis missing/mismatched")
        if not cleanup_ok:
            problems.append("worker Consumer/stop/cleanup status incomplete")
        return problems

    def _read_stderr_tail(self) -> str:
        try:
            data = self._stderr_path.read_bytes()
            n = self._config.stderr_tail_bytes
            return data[-n:].decode("utf-8", "replace") if n else ""
        except Exception:
            return ""

    def _terminate_worker(self) -> None:
        proc = self._proc
        if proc.poll() is None:
            self._forced_terminated = True
            self._terminate_attempted = True
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=_TERMINATE_TIMEOUT)
            except BaseException:
                pass
            if proc.poll() is None:
                self._kill_attempted = True
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=_KILL_TIMEOUT)
                except BaseException:
                    pass
        try: self._worker_rc = proc.poll()
        except Exception: self._worker_rc = None
        self._worker_exited = self._worker_rc is not None
        if not self._worker_exited and self._cleanup_error is None:
            self._cleanup_error = "worker still alive after bounded terminate/kill confirmation"
        elif self._worker_exited and self._cleanup_error == "worker still alive after bounded terminate/kill confirmation":
            self._cleanup_error = None

    def _make_result(self, state: PCMStreamState, outcome: PCMStreamOutcome, message: str | None) -> PCMStreamResult:
        with self._cv:
            return PCMStreamResult(
                epoch_id=self._epoch_id, graph_kind=str(self._plan.mode.value), plan_id=self._plan.plan_id, start_frame=self._config.start_frame,
                expected_sample_frames=self._expected_frames, expected_pcm_bytes=self._expected_bytes,
                delivered_pcm_bytes=self._delivered, consumed_pcm_bytes=self._consumed, discarded_buffer_bytes=self._discarded,
                peak_buffer_bytes=self._peak, observed_excess_bytes=self._observed_excess, pcm_format="s16le", channels=2, sample_width_bytes=2, sample_rate=48000,
                worker_pid=self._pid, worker_returncode=self._worker_rc, worker_exited=self._worker_exited, consumer_run_rc=self._consumer_run_rc, consumer_stop_called=self._consumer_stop_called,
                state=state, outcome=outcome, error_message=message, source_eof_seen=self._source_eof, reader_exited=self._reader_exited,
                pipe_closed=self._pipe_closed, worker_cleanup_verified=self._worker_cleanup_verified, forced_terminated=self._forced_terminated, cleanup_error=self._cleanup_error, stderr_tail=self._stderr_tail,
                lease_cleanup_ok=self._lease_cleanup_ok, authorized_profiles=self._authorization.profiles, authorization_basis=self._authorization.basis,
            )

    def _release_resources(self, *, force: bool = False) -> bool:
        # Called only by coordinator after worker termination/exit.
        if self._resources_released and not force:
            return self._lease_cleanup_ok
        proc = self._proc
        try:
            if proc.poll() is None:
                self._terminate_worker()
            self._worker_rc = proc.poll()
        except Exception:
            self._worker_rc = None
        # Never claim success, delete a lease, or close a reader-owned pipe while
        # the worker process still has no confirmed exit status.
        self._worker_exited = self._worker_rc is not None
        if not self._worker_exited:
            if self._reader_thread is not threading.current_thread() and self._reader_thread.is_alive():
                self._reader_thread.join(timeout=_KILL_TIMEOUT)
            self._reader_exited = not self._reader_thread.is_alive()
            self._pipe_closed = bool(self._pipe is not None and self._pipe.closed)
            self._lease_cleanup_ok = False
            self._cleanup_error = self._cleanup_error or "worker exit could not be confirmed; lease retained and pipe not confirmed closed"
            self._resources_released = True
            return False
        if self._reader_thread is not threading.current_thread() and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=_KILL_TIMEOUT)
        self._reader_exited = not self._reader_thread.is_alive()
        try:
            if not self._stderr_stream.closed: self._stderr_stream.close()
        except Exception:
            pass
        self._stderr_tail = self._read_stderr_tail()
        if not self._reader_exited:
            self._pipe_closed = bool(self._pipe is not None and self._pipe.closed)
            self._lease_cleanup_ok = False
            self._cleanup_error = "reader thread did not exit after worker exit; lease retained"
            self._resources_released = True
            return False
        try:
            if self._pipe is not None and not self._pipe.closed: self._pipe.close()
        except Exception as exc:
            self._cleanup_error = f"pipe close failed: {type(exc).__name__}: {exc}"
        self._pipe_closed = bool(self._pipe is not None and self._pipe.closed)
        if not self._pipe_closed:
            self._lease_cleanup_ok = False
            self._resources_released = True
            return False
        ok = True
        # On Windows a just-terminated worker may still hold its cwd/file
        # handle for a short teardown interval. Retry bounded; never leak a
        # lease merely because the first rmtree raced process teardown.
        for attempt in range(10):
            try:
                shutil.rmtree(self._lease)
                break
            except FileNotFoundError:
                break
            except OSError:
                if attempt == 9:
                    ok = False
                else:
                    time.sleep(0.03 * (attempt + 1))
        if self._lease.exists():
            ok = False
        self._lease_cleanup_ok = ok and self._worker_exited and self._reader_exited and self._pipe_closed
        if not self._lease_cleanup_ok and self._cleanup_error is None:
            self._cleanup_error = "worker lease could not be fully removed"
        self._resources_released = True
        return self._lease_cleanup_ok

    def _coordinate(self) -> None:
        try:
            # Wait for a reason to act. Only this thread may commit terminal state or reap resources.
            while True:
                with self._cv:
                    while True:
                        if self._result is not None:
                            return
                        if self._fault is not None:
                            break
                        if self._cancel_requested:
                            self._outcome = PCMStreamOutcome.CANCELLED_BY_CALLER
                            self._state = PCMStreamState.CANCELLING
                            self._stop_reading = True; self._cv.notify_all()
                            break
                        if self._source_eof and self._reader_exited and (
                            self._delivered < self._expected_bytes
                            or (self._delivered == self._expected_bytes and self._consumed == self._expected_bytes and not self._buffer and self._discarded == 0)
                        ):
                            break
                        self._cv.wait()
                    if self._outcome is PCMStreamOutcome.CANCELLED_BY_CALLER:
                        action = "cancel"
                    elif self._fault is not None:
                        action = "fault"
                    elif self._source_eof and self._reader_exited:
                        action = "eof"
                    else:
                        continue
                if action == "cancel":
                    with self._cv:
                        self._stop_reading = True; self._cv.notify_all()
                    self._terminate_worker()
                    resources_ok = self._release_resources()
                    with self._cv:
                        self._discarded = len(self._buffer); self._buffer.clear()
                        if resources_ok:
                            result = self._make_result(PCMStreamState.CANCELLED, PCMStreamOutcome.CANCELLED_BY_CALLER, None)
                            self._result = result; self._state = PCMStreamState.CANCELLED; self._cv.notify_all()
                        else:
                            message = self._cleanup_error or "resource cleanup could not be confirmed after cancellation"
                            result = self._make_result(PCMStreamState.FAILED, PCMStreamOutcome.CLEANUP_ERROR, message)
                            self._result = result; self._state = PCMStreamState.FAILED; self._outcome = PCMStreamOutcome.CLEANUP_ERROR; self._cv.notify_all()
                    return
                if action == "fault":
                    with self._cv:
                        outcome, message = self._fault or (PCMStreamOutcome.TRANSPORT_ERROR, "unknown fault"); self._outcome = outcome; self._state = PCMStreamState.FAILING; self._stop_reading = True; self._cv.notify_all()
                    self._terminate_worker(); resources_ok = self._release_resources()
                    with self._cv:
                        self._discarded = len(self._buffer); self._buffer.clear()
                        if not resources_ok:
                            message = f"{message}; cleanup failed: {self._cleanup_error or 'resource cleanup could not be confirmed'}"
                            outcome = PCMStreamOutcome.CLEANUP_ERROR
                        result = self._make_result(PCMStreamState.FAILED, outcome, message)
                        self._result = result; self._state = PCMStreamState.FAILED; self._outcome = outcome; self._cv.notify_all()
                    return
                # EOF path: join worker, inspect protocol/status, classify early EOF or normal completion.
                action = self._normal_finalize()
                if action == "complete":
                    with self._cv:
                        result = self._make_result(PCMStreamState.COMPLETED, PCMStreamOutcome.COMPLETED, None)
                        self._result = result; self._state = PCMStreamState.COMPLETED; self._cv.notify_all()
                    return
                if action == "cancel":
                    continue
                # finalize returned failure result or committed terminal
                with self._cv:
                    if self._result is not None: return
                return
        except BaseException as exc:
            with self._cv:
                if self._result is not None:
                    return
                # Only publish the request under the Condition. Blocking process/
                # thread/file cleanup must happen outside the lock so the reader
                # can still acquire it in its finally path.
                self._state = PCMStreamState.FAILING
                self._outcome = PCMStreamOutcome.COORDINATOR_ERROR
                self._stop_reading = True
                self._cv.notify_all()
            cleanup_failure: str | None = None
            resources_ok = False
            try:
                self._terminate_worker()
            except BaseException as cleanup_exc:
                cleanup_failure = f"terminate/reap raised {type(cleanup_exc).__name__}: {cleanup_exc}"
            try:
                resources_ok = self._release_resources()
            except BaseException as cleanup_exc:
                cleanup_failure = cleanup_failure or f"release raised {type(cleanup_exc).__name__}: {cleanup_exc}"
            with self._cv:
                if self._result is not None:
                    return
                self._discarded = len(self._buffer); self._buffer.clear()
                resources_ok = bool(resources_ok and self._lease_cleanup_ok and self._worker_exited and self._reader_exited and self._pipe_closed)
                outcome = PCMStreamOutcome.COORDINATOR_ERROR if resources_ok else PCMStreamOutcome.CLEANUP_ERROR
                message = f"coordinator error: {type(exc).__name__}: {exc}"
                detail = cleanup_failure or self._cleanup_error
                if not resources_ok and detail:
                    message += f"; cleanup: {detail}"
                self._state = PCMStreamState.FAILED; self._outcome = outcome
                self._result = self._make_result(PCMStreamState.FAILED, outcome, message)
                self._cv.notify_all()

    def _normal_finalize(self) -> str:
        proc = self._proc
        try:
            proc.wait(timeout=_NORMAL_EXIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._terminate_worker()
        self._worker_rc = proc.returncode
        status = self._read_status()
        with self._cv:
            if self._result is not None: return "done"
            if self._cancel_requested:
                self._state = PCMStreamState.CANCELLING; self._outcome = PCMStreamOutcome.CANCELLED_BY_CALLER; self._stop_reading = True; self._cv.notify_all(); return "cancel"
        raw_consumer_rc = status.get("consumer_run_rc")
        self._consumer_run_rc = raw_consumer_rc if type(raw_consumer_rc) is int else None
        self._consumer_stop_called = bool(status.get("consumer_stop_called"))
        cleanup_ok = bool(status.get("stage") == "done" and type(raw_consumer_rc) is int and raw_consumer_rc == 0 and status.get("consumer_stop_called") is True and status.get("graph_closed") is True and status.get("cleanup_verified") is True)
        protocol_problems = self._status_protocol_problems(status, True)
        resources_ok = self._release_resources()
        self._worker_cleanup_verified = bool(cleanup_ok and resources_ok and not protocol_problems)
        with self._cv:
            if self._cancel_requested:
                self._state = PCMStreamState.CANCELLING; self._outcome = PCMStreamOutcome.CANCELLED_BY_CALLER; self._stop_reading = True; self._cv.notify_all(); return "cancel"
            if not resources_ok:
                outcome, message = PCMStreamOutcome.CLEANUP_ERROR, self._cleanup_error or "resource cleanup could not be confirmed"
            elif self._fault is not None and self._fault[0] is PCMStreamOutcome.TRANSPORT_ERROR:
                outcome, message = self._fault
            elif self._worker_rc not in (0, None) or status.get("stage") == "failed":
                outcome, message = PCMStreamOutcome.CONSUMER_ERROR, status.get("message") or f"worker/Consumer error rc={self._worker_rc}"
            elif protocol_problems:
                outcome, message = PCMStreamOutcome.PROTOCOL_ERROR, "; ".join(protocol_problems)[:1000]
            elif self._reader_error:
                outcome, message = PCMStreamOutcome.TRANSPORT_ERROR, self._reader_error
            elif self._delivered % 4:
                outcome, message = PCMStreamOutcome.INTEGRITY_MISMATCH, "delivered bytes are not 4-byte aligned"
            elif self._delivered > self._expected_bytes:
                outcome, message = PCMStreamOutcome.INTEGRITY_MISMATCH, "delivered bytes exceed expected"
            elif self._delivered < self._expected_bytes:
                outcome, message = PCMStreamOutcome.EARLY_EOF, f"stdout EOF delivered {self._delivered}/{self._expected_bytes} bytes"
            elif not cleanup_ok:
                outcome, message = PCMStreamOutcome.CONSUMER_ERROR, "worker protocol/cleanup verification failed"
            else:
                self._worker_cleanup_verified = True
                return "complete"
            self._discarded = len(self._buffer); self._buffer.clear()
            result = self._make_result(PCMStreamState.FAILED, outcome, message)
            self._result = result; self._state = PCMStreamState.FAILED; self._outcome = outcome; self._cv.notify_all()
            return "failed"

    # ---- public lifecycle/read-only API ----
    def request_stop(self) -> bool:
        with self._cv:
            if self._result is not None: return False
            self._cancel_requested = True; self._cv.notify_all(); return True

    def retry_cleanup(self, wait_timeout: float | None = None) -> PCMCleanupRecoveryResult:
        """Explicitly reclaim resources after a terminal CLEANUP_ERROR.

        This never changes the original frozen PCMStreamResult or reclassifies
        the playback outcome. It serializes against a previous recovery call,
        joins the original coordinator first, then re-runs only the resource
        verification/reclamation path.

        ``wait_timeout`` bounds only waiting for another retry call's recovery
        lock and for the original coordinator thread to exit. Once this call
        owns the recovery lock, the actual terminate/kill/Reader/lease steps use
        the PCM handle's existing bounded internal waits and are not cut short
        by ``wait_timeout``; the returned recovery record reports whether the
        resources were actually confirmed reclaimed.
        """
        if wait_timeout is not None and (isinstance(wait_timeout, bool) or not isinstance(wait_timeout, (int, float)) or wait_timeout < 0):
            raise ValueError("wait_timeout must be a non-negative number or None")
        with self._cv:
            original = self._result
            prior = self._cleanup_recovery_result
        if original is None:
            raise PCMStreamStateError("retry_cleanup requires a terminal CLEANUP_ERROR result")
        if original.outcome is not PCMStreamOutcome.CLEANUP_ERROR:
            raise PCMStreamStateError(f"retry_cleanup requires outcome cleanup_error, got {original.outcome.value}")
        if prior is not None and prior.confirmed:
            return prior
        deadline = None if wait_timeout is None else time.monotonic() + float(wait_timeout)
        remaining = None
        if deadline is not None:
            remaining = max(0.0, deadline - time.monotonic())
            if not self._recovery_lock.acquire(timeout=remaining):
                raise PCMStreamTimeout("cleanup retry timed out waiting for another retry")
        else:
            self._recovery_lock.acquire()
        try:
            with self._cv:
                prior = self._cleanup_recovery_result
            if prior is not None and prior.confirmed:
                return prior
            coord = self._coord_thread
            if coord.is_alive():
                if coord is threading.current_thread():
                    raise PCMStreamStateError("retry_cleanup cannot run on the completed coordinator thread")
                if deadline is not None:
                    coord.join(max(0.0, deadline - time.monotonic()))
                    if coord.is_alive():
                        raise PCMStreamTimeout("cleanup retry timed out waiting for the original coordinator to exit")
                else:
                    coord.join()
            # The original terminal is immutable. Re-enter only resource
            # reclamation with a serialized explicit force flag; already
            # confirmed Worker/Reader/Pipe steps are idempotently observed,
            # not terminated again, and lease deletion is retried.
            ok = self._release_resources(force=True)
            if ok:
                self._cleanup_error = None
            self._cleanup_recovery_attempts += 1
            closed = bool(self.closed)
            confirmed = bool(
                ok and self._worker_exited and self._reader_exited and self._pipe_closed
                and self._lease_cleanup_ok and closed and not self._cleanup_error
            )
            recovery = PCMCleanupRecoveryResult(
                original_outcome=original.outcome.value,
                original_error_message=original.error_message,
                confirmed=confirmed,
                worker_exited=bool(self._worker_exited),
                worker_returncode=self._worker_rc,
                reader_exited=bool(self._reader_exited),
                pipe_closed=bool(self._pipe_closed),
                lease_cleanup_ok=bool(self._lease_cleanup_ok),
                handle_closed=closed,
                cleanup_error=self._cleanup_error,
                attempt=self._cleanup_recovery_attempts,
            )
            with self._cv:
                self._cleanup_recovery_result = recovery
            return recovery
        finally:
            self._recovery_lock.release()

    def stop(self, timeout: float | None = None) -> PCMStreamResult:
        self.request_stop()
        with self._cv:
            if self._result is None:
                deadline = None if timeout is None else time.monotonic() + timeout
                while self._result is None:
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0: raise PCMStreamTimeout("stop timed out waiting for coordinator cleanup")
                        self._cv.wait(remaining)
                    else:
                        self._cv.wait()
            return self._result

    def join(self, timeout: float | None = None) -> PCMStreamResult:
        with self._cv:
            if self._result is not None:
                return self._result
            terminalish = self._state in (PCMStreamState.CANCELLING, PCMStreamState.FAILING) or self._cancel_requested
            safe_eof = self._state is PCMStreamState.SOURCE_EOF and not self._buffer
            if not terminalish and not safe_eof:
                raise PCMStreamStateError(f"join refuses to wait in state {self._state.value} with buffered bytes; read or stop explicitly")
            deadline = None if timeout is None else time.monotonic() + timeout
            while self._result is None:
                # A normal SOURCE_EOF finalizer can still need drain if buffer became populated only before EOF; table says buffer empty at call.
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0: raise PCMStreamTimeout("join timed out waiting for terminal state")
                    self._cv.wait(remaining)
                else:
                    self._cv.wait()
            return self._result

    def finish(self, timeout: float | None = None) -> PCMStreamResult:
        with self._cv:
            if self._state in (PCMStreamState.STARTING, PCMStreamState.STREAMING, PCMStreamState.CANCELLING, PCMStreamState.FAILING):
                raise PCMStreamStateError(f"finish is not allowed in active/transitional state {self._state.value}")
            if self._state is PCMStreamState.SOURCE_EOF and self._buffer:
                raise PCMStreamStateError("finish refuses to wait while unconsumed PCM remains; keep read_chunk or stop explicitly")
            if self._state is PCMStreamState.COMPLETED:
                return self._result  # type: ignore[return-value]
            if self._state is PCMStreamState.FAILED:
                raise PCMStreamFailure(self._result)  # type: ignore[arg-type]
            if self._state is PCMStreamState.CANCELLED:
                raise PCMStreamCancelled(self._result)  # type: ignore[arg-type]
            # SOURCE_EOF with empty buffer: wait for coordinator normal finalization.
            deadline = None if timeout is None else time.monotonic() + timeout
            while self._result is None:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0: raise PCMStreamTimeout("finish timed out waiting for final verification")
                    self._cv.wait(remaining)
                else:
                    self._cv.wait()
            if self._state is PCMStreamState.COMPLETED:
                return self._result
            if self._state is PCMStreamState.CANCELLED:
                raise PCMStreamCancelled(self._result)
            raise PCMStreamFailure(self._result)

    def close(self, timeout: float | None = None) -> None:
        with self._cv:
            if self._result is None:
                self._cancel_requested = True; self._cv.notify_all()
            result = self._result
        if result is None:
            self.stop(timeout=timeout)
        if self._coord_thread.is_alive() and self._coord_thread is not threading.current_thread():
            self._coord_thread.join(timeout=timeout if timeout is not None else _KILL_TIMEOUT)
        if self._reader_thread.is_alive() and self._reader_thread is not threading.current_thread():
            self._reader_thread.join(timeout=timeout if timeout is not None else _KILL_TIMEOUT)
        try:
            if not self._stderr_stream.closed: self._stderr_stream.close()
        except Exception:
            pass
        try:
            if self._pipe is not None and not self._pipe.closed: self._pipe.close()
        except Exception:
            pass

    def __enter__(self) -> PCMStreamHandle: return self
    def __exit__(self, exc_type, exc, tb) -> None: self.close()


def _worker_environment(runtime_root: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("QT_") or key.startswith("QTWEBENGINE"):
            env.pop(key, None)
    source_root = str(Path(__file__).resolve().parents[3])
    site_packages = str(Path(sys.prefix) / "Lib" / "site-packages")
    old = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = source_root + os.pathsep + site_packages + (os.pathsep + old if old else "")
    env["PYTHONUTF8"] = "1"; env["PYTHONUNBUFFERED"] = "1"
    env["MEDIASTUDIO_RUNTIME_DIR"] = str(runtime_root)
    return env


def _expected_runtime_metadata(runtime_root: Path) -> tuple[str, str]:
    layout = RuntimeLayout(runtime_root)
    try:
        manifest = json.loads(layout.manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PCMStreamStartError(f"MLT runtime manifest unavailable: {exc}") from exc
    runtime_version = manifest.get("mlt_version") if isinstance(manifest, dict) else None
    binding_version = manifest.get("binding_header_version") if isinstance(manifest, dict) else None
    if runtime_version != RUNTIME_VERSION or not isinstance(binding_version, str) or not binding_version:
        raise PCMStreamStartError(f"MLT runtime manifest version contract invalid: runtime={runtime_version!r}, binding={binding_version!r}, expected={RUNTIME_VERSION!r}")
    return str(runtime_version), binding_version


def _worker_command(lease: Path) -> list[str]:
    """Source/venv deployment command; tests may replace this protocol boundary."""

    return [_WORKER_PYTHON, "-u", "-m", "mediastudio.engines.mlt.pcm_stream_worker", "--lease", str(lease)]


def start_pcm_stream(
    project: Project,
    *,
    decode_authorization: AudioDecodeAuthorization | None,
    config: PCMStreamConfig | None = None,
    sequence_id: str | None = None,
    base_dir: str | Path | None = None,
    placeholder_path: str | Path | None = None,
    policy: AudioExportPolicy | None = None,
    runtime_root: str | Path | None = None,
) -> PCMStreamHandle:
    """Launch one fresh producer process and bounded stream handle (see design doc)."""
    if config is None:
        config = PCMStreamConfig()
    if not isinstance(config, PCMStreamConfig):
        raise TypeError("config must be PCMStreamConfig")
    if decode_authorization is None or not isinstance(decode_authorization, AudioDecodeAuthorization):
        raise AudioExportAuthorizationError("decode_profile_authorized is required before starting a PCM worker")
    policy = policy if policy is not None else AudioExportPolicy()
    if not isinstance(policy, AudioExportPolicy):
        raise TypeError("policy must be AudioExportPolicy")
    if not isinstance(project, Project):
        raise PCMStreamStartError("project must be a canonical Project")
    runtime_root = Path(runtime_root).expanduser().resolve() if runtime_root is not None else RuntimeLayout.default().root.resolve()
    expected_runtime_version, expected_binding_version = _expected_runtime_metadata(runtime_root)
    base = (Path(base_dir).expanduser().resolve() if base_dir is not None else Path.cwd())
    lease = Path(tempfile.mkdtemp(prefix="mediastudio-pcm-")).resolve()
    snapshot_path = lease / "snapshot.json"; launch_path = lease / "launch.json"; status_path = lease / "status.json"; stderr_path = lease / "worker.stderr.log"
    stderr_stream = None
    try:
        snapshot = project.to_json()
        snapshot_path.write_text(snapshot, encoding="utf-8")
        snap_project = Project.load(snapshot_path, check_files=False)
        plan = plan_audio_export(snap_project, sequence_id=sequence_id, base_dir=base, check_files=True, policy=policy)
        if not plan.audio_graph_eligible:
            raise PCMStreamStartError(f"PCM stream requires S1/S2 plan, got {plan.mode.value}/{plan.reason.value}")
        if decode_authorization.plan_id != plan.plan_id:
            raise AudioExportAuthorizationError("decode authorization is bound to a different plan_id")
        if config.start_frame >= (plan.total_frames or 0):
            raise PCMStreamStartError("start_frame must be < total_frames")
        if plan.mode.value == "s2_video_placeholder" and placeholder_path is None:
            raise PCMStreamStartError("S2 PCM stream requires caller-provided placeholder_path")
        expected_frames = expected_pcm_sample_frames(plan.total_frames - config.start_frame, plan.fps_num, plan.fps_den, plan.sample_rate)
        expected_bytes = expected_frames * 4
        placeholder = str(Path(placeholder_path).expanduser().resolve()) if plan.mode.value == "s2_video_placeholder" else None
        launch = {
            "schema": "mediastudio.pcm-stream-worker.v1", "epoch_id": uuid.uuid4().hex, "plan_id": plan.plan_id, "mode": plan.mode.value,
            "sequence_id": plan.sequence_id, "base_dir": str(base), "placeholder_path": placeholder,
            "policy": {"allowed_sample_rates": sorted(policy.allowed_sample_rates), "max_audio_tracks": policy.max_audio_tracks, "max_video_tracks": policy.max_video_tracks},
            "start_frame": config.start_frame, "max_buffer_bytes": config.max_buffer_bytes, "read_chunk_bytes": config.read_chunk_bytes,
            "runtime_root": str(runtime_root), "authorized_profiles": list(decode_authorization.profiles), "authorization_basis": decode_authorization.basis,
            "authorization_plan_id": decode_authorization.plan_id,
            "expected_runtime_version": expected_runtime_version, "expected_binding_version": expected_binding_version,
            "expected_sample_frames": expected_frames, "expected_pcm_bytes": expected_bytes,
        }
        launch_path.write_text(json.dumps(launch, ensure_ascii=False), encoding="utf-8")
        stderr_stream = open(stderr_path, "wb")
        command = _worker_command(lease)
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr_stream, cwd=str(lease), bufsize=0, env=_worker_environment(runtime_root), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        handle = PCMStreamHandle(epoch_id=launch["epoch_id"], config=config, plan=plan, expected_frames=expected_frames, expected_bytes=expected_bytes, launch=launch, authorization=decode_authorization, lease=lease, snapshot_path=snapshot_path, status_path=status_path, stderr_path=stderr_path, launch_path=launch_path, proc=proc, stderr_stream=stderr_stream, runtime_root=runtime_root, expected_runtime_version=expected_runtime_version, expected_binding_version=expected_binding_version)
        handle._begin()
        return handle
    except BaseException as exc:
        try:
            if stderr_stream is not None and not stderr_stream.closed: stderr_stream.close()
        except Exception:
            pass
        try:
            shutil.rmtree(lease)
        except Exception:
            pass
        if isinstance(exc, (PCMStreamError, AudioExportSessionError)):
            raise
        raise PCMStreamStartError(f"failed to start PCM stream worker: {type(exc).__name__}: {exc}") from exc


__all__ = [
    "PCMChunkReader", "PCMStreamConfig", "PCMStreamState", "PCMStreamOutcome", "PCMStreamResult", "PCMCleanupRecoveryResult", "PCMStreamHandle",
    "PCMStreamError", "PCMStreamStateError", "PCMStreamConsumerOwnershipError", "PCMStreamStartError", "PCMStreamTimeout",
    "PCMStreamFailure", "PCMStreamCancelled", "start_pcm_stream",
]
