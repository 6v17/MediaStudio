"""Formal Qt-thread preview worker: the only owner of preview MLT sessions.

Batch 1 deliberately keeps this module independent of TimelineHost/WebEngine.
The worker never reads or mutates an authoritative Project object: it receives
plain snapshots/commands and returns plain data.  A preview thread may own one
active session plus one candidate session during validation.
"""
from __future__ import annotations
from dataclasses import dataclass
import base64
import hashlib
import json
import threading
import time
from typing import Any

from PySide6.QtCore import QBuffer, QIODevice, QObject, QThread, Signal, Slot
from PySide6.QtGui import QImage

from ..core.project import Project
from ..engines.mlt.compiler import MltProjectCompiler
from ..engines.mlt.runtime import RuntimeLayout, initialize_mlt
from .contracts import PreviewFrame, PreviewTicket


@dataclass
class _SessionEntry:
    role: str
    generation: int
    revision: int
    sequence_id: str
    session: Any
    live: bool = True
    closed_at: float | None = None
    close_thread_id: int | None = None


class _WorkerBackend(QObject):
    """Lives only on the preview QThread after moveToThread."""

    ready = Signal(object)
    transactionStarted = Signal(object)
    transactionValidated = Signal(object)
    transactionRejected = Signal(object)
    sessionActivated = Signal(object)
    transactionRolledBack = Signal(object)
    frameReady = Signal(object)
    frameFailed = Signal(object)
    workerFailed = Signal(object)
    workerClosed = Signal(object)

    def __init__(self, snapshot_json: str | None, base_dir: str, sequence_id: str, preview_width: int, revision: int, generation: int, layout: RuntimeLayout | None) -> None:
        super().__init__()
        self._snapshot_json = snapshot_json
        self._base_dir = base_dir
        self._sequence_id = sequence_id
        self._preview_width = preview_width
        self._revision = revision
        self._generation = generation
        self._layout = layout
        self._owner_thread_id: int | None = None
        self._current: _SessionEntry | None = None
        self._candidate: _SessionEntry | None = None
        self._closed = False
        self._fatal: dict[str, Any] | None = None
        self.closed_info: dict[str, Any] | None = None
        self._stats: dict[str, int] = {
            "sessions_created": 0, "sessions_closed": 0, "live_sessions": 0, "max_live_sessions": 0,
            "candidates_validated": 0, "candidates_rejected": 0, "activations": 0, "rollbacks": 0,
            "close_errors": 0, "thread_violations": 0,
        }
        self._last_old_close_ms: float | None = None

    def _stats_payload(self, **extra: Any) -> dict[str, Any]:
        return {
            **extra, **self._stats,
            "owner_thread_id": self._owner_thread_id,
            "caller_thread_id": threading.get_native_id(),
            "current_generation": self._current.generation if self._current is not None else None,
            "candidate_present": self._candidate is not None,
        }

    def _fatal_payload(self, stage: str, code: str, message: str) -> dict[str, Any]:
        return self._stats_payload(stage=stage, code=code, message=message)

    def _close_entry(self, entry: _SessionEntry | None, reason: str) -> dict[str, Any]:
        if entry is None:
            return {"present": False, "closed": False, "close_ms": 0.0, "caller_thread_id": threading.get_native_id()}
        if threading.get_native_id() != self._owner_thread_id:
            self._stats["thread_violations"] += 1
            raise RuntimeError("MLT session close attempted outside preview worker thread")
        already = bool(entry.session.closed)
        started = time.perf_counter_ns()
        error: str | None = None
        try:
            if not already:
                entry.session.close()
        except Exception as exc:  # resource cleanup must still be recorded
            error = f"{type(exc).__name__}: {exc}"
            self._stats["close_errors"] += 1
        close_ms = (time.perf_counter_ns() - started) / 1e6
        closed = bool(entry.session.closed)
        if entry.live:
            entry.live = False
            self._stats["live_sessions"] -= 1
            self._stats["sessions_closed"] += 1
        entry.closed_at = time.perf_counter()
        entry.close_thread_id = threading.get_native_id()
        payload = {
            "present": True, "role": entry.role, "generation": entry.generation, "reason": reason,
            "already_closed": already, "closed": closed, "close_ms": close_ms,
            "caller_thread_id": threading.get_native_id(), "error": error,
        }
        if reason == "activation":
            self._last_old_close_ms = close_ms
        return payload

    @Slot()
    def initialize(self) -> None:
        self._owner_thread_id = threading.get_native_id()
        try:
            started = time.perf_counter_ns()
            init_ms = 0.0
            compile_ms = 0.0
            if self._snapshot_json is not None:
                init_started = time.perf_counter_ns()
                initialize_mlt(self._layout)
                init_ms = (time.perf_counter_ns() - init_started) / 1e6
                compile_started = time.perf_counter_ns()
                snapshot = json.loads(self._snapshot_json)
                project = Project.from_dict(snapshot)
                project.validate(check_files=True, base_dir=self._base_dir)
                session = MltProjectCompiler(preview_width=self._preview_width, layout=self._layout).compile(
                    project, sequence_id=self._sequence_id, base_dir=self._base_dir
                )
                compile_ms = (time.perf_counter_ns() - compile_started) / 1e6
                entry = _SessionEntry("initial", self._generation, self._revision, self._sequence_id, session)
                self._current = entry
                self._stats["sessions_created"] += 1
                self._stats["live_sessions"] += 1
                self._stats["max_live_sessions"] = max(self._stats["max_live_sessions"], self._stats["live_sessions"])
                info = session.info
                self.ready.emit(self._stats_payload(
                    stage="initialize", has_session=True, init_ms=init_ms, compile_ms=compile_ms,
                    total_ms=(time.perf_counter_ns() - started) / 1e6,
                    preview_width=info.preview_width, preview_height=info.preview_height,
                    total_frames=info.total_frames, has_audio=info.has_audio,
                    python_thread_name=threading.current_thread().name,
                ))
            else:
                self.ready.emit(self._stats_payload(stage="initialize", has_session=False, init_ms=0.0, compile_ms=0.0, total_ms=0.0))
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            self._fatal = {"stage": "initialize", "code": "worker_initialization_failed", "message": message}
            self.workerFailed.emit(self._fatal_payload("initialize", "worker_initialization_failed", message))

    @Slot(object)
    def begin_transaction(self, request: dict[str, Any]) -> None:
        operation_id = request.get("operation_id")
        started = time.perf_counter_ns()
        self.transactionStarted.emit(self._stats_payload(operation_id=operation_id, generation=request.get("generation"), stage="begin_transaction"))
        candidate: _SessionEntry | None = None
        try:
            if self._closed or self._fatal is not None:
                raise RuntimeError("preview worker cannot create a candidate in its current state")
            if threading.get_native_id() != self._owner_thread_id:
                raise RuntimeError("candidate session must be created on preview worker thread")
            if self._candidate is not None:
                self.transactionRejected.emit(self._stats_payload(
                    operation_id=operation_id, generation=request.get("generation"), stage="protocol",
                    code="candidate_already_exists", message="a candidate session is already present",
                    candidate_closed=False, elapsed_ms=(time.perf_counter_ns() - started) / 1e6,
                ))
                return
            candidate_generation = int(request["generation"])
            sequence_id = str(request["sequence_id"])
            compile_started = time.perf_counter_ns()
            snapshot = json.loads(request["candidate_snapshot_json"])
            project = Project.from_dict(snapshot)
            project.validate(check_files=True, base_dir=self._base_dir)
            session = MltProjectCompiler(preview_width=self._preview_width, layout=self._layout).compile(
                project, sequence_id=sequence_id, base_dir=self._base_dir
            )
            compile_ms = (time.perf_counter_ns() - compile_started) / 1e6
            candidate = _SessionEntry("candidate", candidate_generation, int(request["candidate_revision"]), sequence_id, session)
            self._stats["sessions_created"] += 1
            self._stats["live_sessions"] += 1
            self._stats["max_live_sessions"] = max(self._stats["max_live_sessions"], self._stats["live_sessions"])
            render_started = time.perf_counter_ns()
            packet = session.render(int(request["validation_frame"]))
            validation_render_ms = (time.perf_counter_ns() - render_started) / 1e6
            self._candidate = candidate
            self._stats["candidates_validated"] += 1
            self.transactionValidated.emit(self._stats_payload(
                operation_id=operation_id, base_revision=request.get("base_revision"), candidate_revision=request.get("candidate_revision"),
                generation=candidate_generation, sequence_id=sequence_id, validation_frame=int(request["validation_frame"]),
                rendered_frame=packet.position, compile_ms=compile_ms, validation_render_ms=validation_render_ms,
                validation_total_ms=(time.perf_counter_ns() - started) / 1e6,
                candidate_generation=candidate_generation,
            ))
        except Exception as exc:
            close_info: dict[str, Any] = {"present": False, "closed": False, "close_ms": 0.0}
            if candidate is not None:
                try:
                    close_info = self._close_entry(candidate, "validation_failure")
                except Exception as close_exc:
                    close_info = {"present": True, "closed": False, "error": f"{type(close_exc).__name__}: {close_exc}"}
            self._stats["candidates_rejected"] += 1
            self.transactionRejected.emit(self._stats_payload(
                operation_id=operation_id, generation=request.get("generation"), stage="compile_or_validate",
                code="preview_validation_failed", message=f"{type(exc).__name__}: {exc}",
                candidate_closed=bool(close_info.get("closed")), candidate_close=close_info,
                elapsed_ms=(time.perf_counter_ns() - started) / 1e6,
            ))

    @Slot(object)
    def activate_candidate(self, operation_id: int) -> None:
        candidate = self._candidate
        if self._closed or self._fatal is not None or candidate is None or candidate.live is False:
            message = "activation requested without a live validated candidate"
            self._fatal = {"stage": "activate_candidate", "code": "worker_protocol_error", "message": message, "operation_id": operation_id}
            self.workerFailed.emit(self._fatal_payload("activate_candidate", "worker_protocol_error", message) | {"operation_id": operation_id})
            return
        old = self._current
        self._current = candidate
        self._candidate = None
        self._generation = candidate.generation
        self._revision = candidate.revision
        self._sequence_id = candidate.sequence_id
        old_close: dict[str, Any] = {"present": False, "closed": False, "close_ms": 0.0}
        if old is not None:
            try:
                old_close = self._close_entry(old, "activation")
            except Exception as exc:
                old_close = {"present": True, "closed": False, "error": f"{type(exc).__name__}: {exc}"}
        self._stats["activations"] += 1
        self.sessionActivated.emit(self._stats_payload(
            operation_id=operation_id, generation=candidate.generation, revision=candidate.revision,
            sequence_id=candidate.sequence_id, old_session_closed=bool(old_close.get("closed")),
            old_close=old_close, old_close_ms=self._last_old_close_ms, has_session=True,
        ))

    @Slot(object)
    def deactivate_current(self, request: dict[str, Any]) -> None:
        """Commit an unrendered context (empty sequence or preview disabled): close current, no new session."""
        if self._closed or self._fatal is not None:
            message = "deactivation requested in an unavailable worker state"
            self._fatal = {"stage": "deactivate_current", "code": "worker_protocol_error", "message": message}
            self.workerFailed.emit(self._fatal_payload("deactivate_current", "worker_protocol_error", message))
            return
        old = self._current
        self._current = None
        old_close: dict[str, Any] = {"present": False, "closed": False, "close_ms": 0.0}
        if old is not None:
            try:
                old_close = self._close_entry(old, "activation")
            except Exception as exc:
                old_close = {"present": True, "closed": False, "error": f"{type(exc).__name__}: {exc}"}
        self._generation = int(request["generation"])
        self._revision = int(request["revision"])
        self._sequence_id = str(request.get("sequence_id") or "")
        self._stats["activations"] += 1
        self.sessionActivated.emit(self._stats_payload(
            operation_id=request.get("operation_id"), generation=self._generation,
            revision=self._revision, sequence_id=self._sequence_id,
            old_session_closed=bool(old_close.get("closed")), old_close=old_close,
            old_close_ms=self._last_old_close_ms, has_session=False,
        ))

    @Slot(object)
    def update_active_revision(self, payload: dict[str, Any]) -> None:
        """Read-only navigation increments Host revision without recompiling the Session."""
        current = self._current
        if self._closed or self._fatal is not None or current is None or not current.live:
            return
        if current.generation == int(payload["generation"]):
            current.revision = int(payload["revision"])
            self._revision = current.revision

    @Slot(object)
    def discard_candidate(self, operation_id: int) -> None:
        candidate = self._candidate
        if candidate is None:
            self.transactionRolledBack.emit(self._stats_payload(operation_id=operation_id, candidate_present=False, candidate_closed=False, reason="discard"))
            return
        if self._closed or self._fatal is not None:
            self.transactionRolledBack.emit(self._stats_payload(operation_id=operation_id, candidate_present=True, candidate_closed=False, reason="discard_worker_unavailable"))
            return
        self._candidate = None
        self._stats["rollbacks"] += 1
        close_info = self._close_entry(candidate, "discard_candidate")
        self.transactionRolledBack.emit(self._stats_payload(
            operation_id=operation_id, candidate_present=True, candidate_closed=bool(close_info.get("closed")),
            candidate_close=close_info, candidate_close_ms=close_info.get("close_ms"), reason="discard",
        ))

    @Slot(object)
    def request_frame(self, ticket: PreviewTicket) -> None:
        current = self._current
        if self._closed or self._fatal is not None or current is None or not current.live:
            self.frameFailed.emit(self._stats_payload(ticket=ticket.to_dict(), stage="request_frame", code="no_active_session", message="no live active preview session"))
            return
        if threading.get_native_id() != self._owner_thread_id:
            self.frameFailed.emit(self._stats_payload(ticket=ticket.to_dict(), stage="request_frame", code="thread_ownership_violation", message="frame request handled outside worker thread"))
            return
        if ticket.generation != current.generation or ticket.sequence_id != current.sequence_id or ticket.revision != current.revision:
            self.frameFailed.emit(self._stats_payload(ticket=ticket.to_dict(), stage="request_frame", code="stale_active_session", message="ticket does not match active worker session", active_generation=current.generation))
            return
        try:
            t0 = time.perf_counter_ns()
            packet = current.session.render(ticket.frame)
            t1 = time.perf_counter_ns()
            rgba_sha = hashlib.sha256(packet.rgba).hexdigest()
            # A: Qt PNG only. This is intentionally the formal baseline encoder.
            t_png = time.perf_counter_ns()
            image = QImage(packet.rgba, packet.width, packet.height, packet.width * 4, QImage.Format_RGBA8888).copy()
            buffer = QBuffer()
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            if not image.save(buffer, "PNG"):
                raise RuntimeError("QImage PNG encoding failed")
            png = bytes(buffer.data())
            buffer.close()
            t_png_end = time.perf_counter_ns()
            encoded = base64.b64encode(png).decode("ascii")
            t2 = time.perf_counter_ns()
            frame = PreviewFrame(
                ticket=ticket, data_url="data:image/png;base64," + encoded, width=packet.width, height=packet.height,
                rgba_sha256=rgba_sha, png_sha256=hashlib.sha256(png).hexdigest(), png_bytes=len(png),
                render_ms=(t1 - t0) / 1e6, png_encode_ms=(t_png_end - t_png) / 1e6,
                base64_ms=(t2 - t_png_end) / 1e6, total_ms=(t2 - t0) / 1e6,
                worker_thread_id=threading.get_native_id(),
            )
            self.frameReady.emit(frame)
        except Exception as exc:
            self.frameFailed.emit(self._stats_payload(ticket=ticket.to_dict(), stage="render_or_encode", code="preview_render_failed", message=f"{type(exc).__name__}: {exc}"))

    @Slot()
    def shutdown(self) -> None:
        if self._closed:
            QThread.currentThread().quit()
            return
        self._closed = True
        close_log: list[dict[str, Any]] = []
        try:
            if self._candidate is not None:
                candidate = self._candidate
                self._candidate = None
                close_log.append({"step": "candidate", **self._close_entry(candidate, "shutdown")})
            if self._current is not None:
                current = self._current
                self._current = None
                close_log.append({"step": "current", **self._close_entry(current, "shutdown")})
            self.closed_info = self._stats_payload(
                stage="shutdown", closed=True, close_thread_id=threading.get_native_id(),
                same_thread_as_create=threading.get_native_id() == self._owner_thread_id,
                close_log=close_log, all_sessions_closed=self._stats["live_sessions"] == 0,
                all_created_sessions_closed=self._stats["sessions_closed"] == self._stats["sessions_created"],
            )
        finally:
            if self.closed_info is None:
                self.closed_info = self._stats_payload(stage="shutdown", closed=True, close_thread_id=threading.get_native_id(), same_thread_as_create=threading.get_native_id() == self._owner_thread_id)
            self.workerClosed.emit(self.closed_info)
            QThread.currentThread().quit()


class PreviewWorker(QObject):
    """Main-thread handle for the formal preview worker QThread."""
    ready = Signal(object)
    transactionStarted = Signal(object)
    transactionValidated = Signal(object)
    transactionRejected = Signal(object)
    sessionActivated = Signal(object)
    transactionRolledBack = Signal(object)
    frameReady = Signal(object)
    frameFailed = Signal(object)
    workerFailed = Signal(object)
    workerClosed = Signal(object)
    _beginRequested = Signal(object)
    _activateRequested = Signal(object)
    _discardRequested = Signal(object)
    _deactivateRequested = Signal(object)
    _reviseRequested = Signal(object)
    _frameRequested = Signal(object)
    _shutdownRequested = Signal()

    def __init__(self, project: Project | None, *, base_dir: str, sequence_id: str | None = None, preview_width: int = 640, revision: int = 1, generation: int = 1, layout: RuntimeLayout | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.main_thread_id = threading.get_native_id()
        sequence_id = sequence_id or (project.active_sequence_id if project is not None else "")
        if project is not None and not sequence_id:
            raise ValueError("preview worker requires a sequence id when a project is supplied")
        snapshot_json = json.dumps(project.to_dict()) if project is not None else None
        self._thread = QThread()
        self._thread.setObjectName("MediaStudio-PreviewWorker")
        self._backend = _WorkerBackend(snapshot_json, str(base_dir), str(sequence_id), preview_width, revision, generation, layout)
        self._backend.moveToThread(self._thread)
        self._thread.started.connect(self._backend.initialize)
        self._beginRequested.connect(self._backend.begin_transaction)
        self._activateRequested.connect(self._backend.activate_candidate)
        self._discardRequested.connect(self._backend.discard_candidate)
        self._deactivateRequested.connect(self._backend.deactivate_current)
        self._reviseRequested.connect(self._backend.update_active_revision)
        self._frameRequested.connect(self._backend.request_frame)
        self._shutdownRequested.connect(self._backend.shutdown)
        self._backend.ready.connect(self.ready)
        self._backend.transactionStarted.connect(self.transactionStarted)
        self._backend.transactionValidated.connect(self.transactionValidated)
        self._backend.transactionRejected.connect(self.transactionRejected)
        self._backend.sessionActivated.connect(self.sessionActivated)
        self._backend.transactionRolledBack.connect(self.transactionRolledBack)
        self._backend.frameReady.connect(self.frameReady)
        self._backend.frameFailed.connect(self.frameFailed)
        self._backend.workerFailed.connect(self.workerFailed)
        self._backend.workerClosed.connect(self.workerClosed)
        self._started = False

    @property
    def thread_id(self) -> str:
        return self._thread.objectName()

    def is_running(self) -> bool:
        return self._thread.isRunning()

    def start(self) -> None:
        if self._started:
            raise RuntimeError("preview worker already started")
        self._started = True
        self._thread.start()

    def _require_running(self) -> None:
        if not self._started or not self._thread.isRunning():
            raise RuntimeError("preview worker thread is not running")

    def begin_transaction(self, request: dict[str, Any]) -> None:
        self._require_running()
        self._beginRequested.emit(dict(request))

    def activate_candidate(self, operation_id: int) -> None:
        self._require_running()
        self._activateRequested.emit(int(operation_id))

    def discard_candidate(self, operation_id: int) -> None:
        self._require_running()
        self._discardRequested.emit(int(operation_id))

    def deactivate_current(self, request: dict[str, Any]) -> None:
        """Ask Worker to close current and adopt an explicit no-session context."""
        self._require_running()
        self._deactivateRequested.emit(dict(request))

    def update_active_revision(self, generation: int, revision: int) -> None:
        self._require_running()
        self._reviseRequested.emit({"generation": int(generation), "revision": int(revision)})

    def request_frame(self, ticket: PreviewTicket) -> None:
        self._require_running()
        self._frameRequested.emit(ticket)

    def close(self, timeout_ms: int = 8000) -> dict[str, Any]:
        """Synchronous shutdown is only for close; it never terminates the thread."""
        if self._started and self._thread.isRunning():
            self._shutdownRequested.emit()
            if not self._thread.wait(timeout_ms):
                raise TimeoutError("preview worker did not close in time (thread deliberately not terminated)")
        info = dict(self._backend.closed_info or {})
        info.update({
            "thread_finished": self._thread.isFinished(), "thread_running_after_wait": self._thread.isRunning(),
            "main_thread_id": self.main_thread_id, "started": self._started,
        })
        return info
