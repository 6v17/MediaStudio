"""PySide6 + Qt WebEngine host for the Phase 1.3.1 read-only timeline UI.

Python owns the canonical Project, preview rendering and the WebChannel object.
React receives two versioned JSON payloads:
  * getSnapshot(): canonical Project embedded unchanged + playhead/revision
  * getPreview():  a real PNG of the canonical compiled MLT frame (if available)

No project editing slots are exposed in this phase. The only live JS-facing
method besides getters is set_playhead_frame(), which moves a read-only preview
cursor for verification/future transport wiring without touching the project.
"""

from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import replace
from functools import partial
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from typing import Any

from PySide6.QtCore import QBuffer, QIODevice, QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QImage
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QMainWindow

from ..core.project import Project
from ..core.editing import EditCommandError, apply_clip_edit
from ..core.media_import import import_media
from ..core.media_library import MediaLibraryError, missing_media_assets, relink_media_asset, remove_media_asset, resolve_asset_path
from ..core.project_lifecycle import ProjectLifecycleError, activate_sequence, add_track, create_blank_project, create_sequence, remove_track, set_track_enabled, set_track_locked
from ..engines.mlt.media_thumbnails import ThumbnailError, generate_thumbnail, thumbnail_cache_dir, thumbnail_data_url, thumbnail_path
from ..engines.mlt.media_probe import probe_media
from ..engines.mlt.compiler import MltProjectCompiler, MltProjectSession
from ..preview import PreviewFrame, PreviewSessionCoordinator, TransactionState, ValidatedCandidate
from ..preview.encoder import validate_encoder_name
from ..playback import PCMOpenedStream, PCMPlaybackController
from .timeline_snapshot import (
    TimelineSnapshotError,
    build_timeline_snapshot,
    select_sequence_id,
)


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def frontend_dist_dir() -> Path:
    override = os.environ.get("MEDIASTUDIO_FRONTEND_DIST")
    if override:
        return Path(override).expanduser().resolve()
    # src/mediastudio/ui/timeline_window.py -> repository root
    return Path(__file__).resolve().parents[3] / "frontend" / "dist"


class TimelineHost(QObject):
    """Object registered as ``mediastudio`` on the QWebChannel."""

    snapshotChanged = Signal(str)
    previewChanged = Signal(str)
    playbackChanged = Signal(str)
    mediaImportChanged = Signal(str)
    thumbnailChanged = Signal(str)
    exportChanged = Signal(str)
    audioMonitorChanged = Signal(str)
    projectCommandCompleted = Signal(str)
    previewContextChanged = Signal(str)
    previewDisplayed = Signal(str)
    pcmAudioChanged = Signal(str)
    pcmCloseFinished = Signal(bool)

    def __init__(
        self,
        project: Project,
        *,
        sequence_id: str | None = None,
        playhead_frame: int = 0,
        revision: int = 1,
        preview_width: int = 640,
        base_dir: str | Path | None = None,
        render_preview: bool = True,
        project_path: str | Path | None = None,
        preview_pipeline: str = "legacy",
        preview_encoder: str | None = None,
        pcm_decode_authorization: Any | None = None,
        pcm_placeholder_path: str | Path | None = None,
        pcm_stream_opener: Any | None = None,
        pcm_ffplay_factory: Any | None = None,
        pcm_worker_launch: Any | None = None,
        pcm_host_adapter: Any | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if pcm_host_adapter is not None and (
                pcm_stream_opener is not None or pcm_decode_authorization is not None
                or pcm_ffplay_factory is not None or pcm_worker_launch is not None):
            raise ValueError(
                "pcm_host_adapter cannot be combined with legacy pcm_stream_opener/"
                "pcm_decode_authorization/pcm_ffplay_factory/pcm_worker_launch")
        if pcm_worker_launch is not None:
            from ..engines.mlt.pcm_worker_launch import PCMWorkerLaunch
            if not isinstance(pcm_worker_launch, PCMWorkerLaunch):
                raise ValueError("pcm_worker_launch must be a PCMWorkerLaunch derived from a RuntimeClosure")
        if pcm_decode_authorization is not None and pcm_stream_opener is None:
            from ..engines.mlt.pcm_worker_launch import PCMWorkerLaunch
            if not isinstance(pcm_worker_launch, PCMWorkerLaunch):
                raise ValueError(
                    "legacy authorized PCM playback requires an explicit standalone "
                    "pcm_worker_launch derived from a RuntimeClosure")
        self._pcm_worker_launch = pcm_worker_launch
        project.validate()
        selected = select_sequence_id(project, sequence_id)
        self._project = deepcopy(project)
        self._sequence_id = selected
        self._revision = revision
        self._preview_width = preview_width
        self._base_dir = base_dir
        self._render_preview_enabled = render_preview
        if preview_pipeline not in ("legacy", "formal"):
            raise ValueError("preview_pipeline must be 'legacy' or 'formal'")
        self._preview_pipeline = preview_pipeline
        self._preview_encoder = validate_encoder_name(preview_encoder if preview_encoder is not None else ("fast_zlib" if preview_pipeline == "formal" else "qt"))
        self._preview_coordinator: PreviewSessionCoordinator | None = None
        self._pcm_decode_authorization = pcm_decode_authorization
        self._pcm_placeholder_path = pcm_placeholder_path
        self._pcm_stream_opener = pcm_stream_opener
        self._pcm_host_adapter = pcm_host_adapter
        self._pcm_controller: PCMPlaybackController | None = None
        self._pcm_poll_timer = QTimer(self)
        self._pcm_poll_timer.setInterval(20)
        self._pcm_poll_timer.timeout.connect(self._poll_pcm_audio)
        self._pcm_last_event: dict[str, Any] = {"kind": "idle"}
        self._pcm_adapter_pending: dict[str, Any] | None = None
        self._pcm_adapter_active: dict[str, Any] | None = None
        self._pcm_adapter_context_generation: int | None = None
        self._pcm_adapter_context_error: dict[str, Any] | None = None
        self._pcm_deferred_resume = False
        self._pcm_close_requested = False
        self._pcm_close_pending = False
        self._pcm_adapter_close_initiated = False
        self._formal_pending: dict[int, dict[str, Any]] = {}
        self._formal_deferred_save: dict[str, Any] | None = None
        self._formal_deferred_seek: int | None = None
        self._formal_closing = False
        self._formal_preview_needs_refresh = False
        self._formal_rebuild_requested = False
        self._formal_displayed_count = 0
        self._formal_last_displayed: dict[str, Any] | None = None
        self._formal_closed_info: dict[str, Any] | None = None
        self._project_path = Path(project_path).resolve() if project_path else None
        self._saved_json = self._project.to_json()
        self._save_error: str | None = None
        self._autosave_status = "idle"
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(1200)
        self._autosave_timer.timeout.connect(self._autosave_now)
        self._recovery_project: Project | None = None
        self._playback_state = "paused"
        self._due = 0.0
        self._playback_timer = QTimer(self)
        self._playback_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._playback_timer.setInterval(5)
        self._playback_timer.timeout.connect(self._playback_tick)
        self._import_busy = False
        self._import_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._import_thread: threading.Thread | None = None
        self._import_items: list[dict[str, Any]] = []
        self._import_total = 0
        self._import_status: dict[str, Any] = {"state": "idle", "completed": 0, "total": 0, "items": []}
        self._import_completion_waiting: dict[str, Any] | None = None
        self._import_poll_timer = QTimer(self)
        self._import_poll_timer.setInterval(40)
        self._import_poll_timer.timeout.connect(self._poll_import)
        cache_root = thumbnail_cache_dir(self._project_path)
        self._thumbnail_cache_dir = cache_root
        self._thumbnail_queue: queue.Queue[Any] = queue.Queue()
        self._thumbnail_results: queue.Queue[Any] = queue.Queue()
        self._thumbnail_thread: threading.Thread | None = None
        self._thumbnail_pending: set[str] = set()
        self._thumbnail_poll_timer = QTimer(self)
        self._thumbnail_poll_timer.setInterval(50)
        self._thumbnail_poll_timer.timeout.connect(self._poll_thumbnails)
        self._export_proc: subprocess.Popen[bytes] | None = None
        self._export_status_file: Path | None = None
        self._export_output: Path | None = None
        self._export_tempdir: tempfile.TemporaryDirectory[str] | None = None
        self._export_cancel_requested = False
        self._export_started = 0.0
        self._export_last_emit = 0.0
        self._export_status: dict[str, Any] = {"state": "idle", "elapsed_seconds": 0.0, "items": []}
        self._export_poll_timer = QTimer(self)
        self._export_poll_timer.setInterval(100)
        self._export_poll_timer.timeout.connect(self._poll_export)
        cache_base = self._project_path.parent if self._project_path is not None else Path.cwd()
        self._monitor_cache_dir = cache_base / ".mediastudio-cache" / "monitor"
        self._monitor_gen_proc: subprocess.Popen[bytes] | None = None
        self._monitor_gen_status: Path | None = None
        self._monitor_gen_tempdir: tempfile.TemporaryDirectory[str] | None = None
        self._monitor_gen_key: str | None = None
        self._monitor_gen_output: Path | None = None
        self._monitor_gen_stderr: Path | None = None
        self._monitor_ready_key: str | None = None
        self._monitor_proc: subprocess.Popen[bytes] | None = None
        self._monitor_proc_key: str | None = None
        self._monitor_proc_frame: int | None = None
        self._monitor_proc_started_at: float | None = None
        self._playback_started_at: float | None = None
        self._monitor_pending_play = False
        self._monitor_status: dict[str, Any] = {"state": "idle", "backend": "ffplay", "message": None}
        self._monitor_poll_timer = QTimer(self)
        self._monitor_poll_timer.setInterval(80)
        self._monitor_poll_timer.timeout.connect(self._poll_audio_monitor)
        self._undo_stack: list[Project] = []
        self._redo_stack: list[Project] = []
        self._playhead_frame = playhead_frame
        self._snapshot = self._make_snapshot(self._project, playhead_frame, revision)
        self._discover_recovery()
        self._snapshot = self._make_snapshot(self._project, playhead_frame, revision)
        self._preview: dict[str, Any] | None = None
        self.preview_error: str | None = None
        self._session: MltProjectSession | None = None
        if self._preview_pipeline == "legacy" and render_preview and self._project.get_sequence(selected).duration_frames > 0:
            try:
                self._session = MltProjectCompiler(preview_width=preview_width).compile(
                    self._project, sequence_id=selected, base_dir=base_dir
                )
                self._preview = self._render_payload(self._snapshot["playhead_frame"])
            except Exception as exc:  # timeline remains usable as pure data view
                self.preview_error = f"{type(exc).__name__}: {exc}"
                self._session = None
                self._preview = None
        if self._preview_pipeline == "formal":
            self._start_formal_preview()
        if self._pcm_host_adapter is not None:
            self._pcm_poll_timer.start()
            self._pcm_adapter_context_changed("initial")
        elif pcm_stream_opener is not None or pcm_decode_authorization is not None:
            opener = pcm_stream_opener if pcm_stream_opener is not None else self._open_authorized_pcm_stream
            if pcm_ffplay_factory is None and pcm_worker_launch is not None:
                from ..playback.pcm_feeder import default_ffplay_factory
                _launch = pcm_worker_launch
                pcm_ffplay_factory = lambda: default_ffplay_factory(
                    str(_launch.ffplay_path), cwd=_launch.deployment_root,
                    env=_launch.ffplay_environment(),
                )
            if pcm_ffplay_factory is None:
                self._pcm_controller = PCMPlaybackController(opener)
            else:
                self._pcm_controller = PCMPlaybackController(opener, ffplay_factory=pcm_ffplay_factory)
            self._pcm_poll_timer.start()

    # -- formal preview transaction coordinator (Phase 1.8.3-A Batch2) ------
    def _formal_base_dir(self) -> str:
        if self._base_dir is not None:
            return str(self._base_dir)
        if self._project_path is not None:
            return str(self._project_path.parent)
        return str(Path.cwd())

    def _start_formal_preview(self) -> None:
        old = self._preview_coordinator
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
            old.deleteLater()
        self._preview_coordinator = None
        self._formal_pending.clear()
        has_frames = self._project.get_sequence(self._sequence_id).duration_frames > 0
        worker_project = self._project if self._render_preview_enabled and has_frames else None
        coordinator = PreviewSessionCoordinator(
            worker_project, base_dir=self._formal_base_dir(), sequence_id=self._sequence_id,
            preview_width=self._preview_width, revision=self._revision, generation=1, png_encoder=self._preview_encoder, parent=self,
        )
        coordinator.ready.connect(self._on_formal_ready)
        coordinator.transactionFinished.connect(self._on_formal_transaction_finished)
        coordinator.sessionActivated.connect(self._on_formal_session_activated)
        coordinator.frameReady.connect(self._on_formal_frame_ready)
        coordinator.frameFailed.connect(self._on_formal_frame_failed)
        coordinator.workerError.connect(self._on_formal_worker_error)
        self._preview_coordinator = coordinator

    def _formal_busy_code(self) -> str | None:
        c = self._preview_coordinator
        if self._formal_closing:
            return "closing"
        if c is None:
            return "preview_worker_unavailable"
        if c.state in (TransactionState.PENDING, TransactionState.VALIDATING) or c.snapshot().get("active_operation_id") is not None:
            return "transaction_busy"
        if c.state == TransactionState.COMMITTED or c.state == TransactionState.CLOSING or c.activation_pending is not None:
            return "preview_switching" if c.state != TransactionState.CLOSING else "closing"
        return None

    def _formal_busy_json(self) -> str | None:
        code = self._formal_busy_code()
        if code is None:
            return None
        return _json({"ok": False, "code": code, "revision": self._revision, "message": "preview transaction state does not allow this command"})

    def _formal_unavailable_json(self) -> str | None:
        c = self._preview_coordinator
        if c is None or c.state == TransactionState.WORKER_ERROR or not c.worker_available:
            return _json({"ok": False, "code": "preview_worker_unavailable", "revision": self._revision, "message": self.preview_error or "preview worker is unavailable"})
        return None

    def _formal_propose(self, *, kind: str, candidate: Project, undo: list[Project], redo: list[Project], playhead_frame: int, target_sequence_id: str | None = None, allow_preview_failure: bool = False, extras: dict[str, Any] | None = None, clear_recovery: bool = False) -> str:
        c = self._preview_coordinator
        assert c is not None
        blocked = self._formal_busy_json()
        if blocked is None and not allow_preview_failure:
            blocked = self._formal_unavailable_json()
        if blocked is not None:
            return blocked
        target = target_sequence_id or self._sequence_id
        total = candidate.get_sequence(target).duration_frames
        playhead = max(0, min(int(playhead_frame), total))
        validation_frame = max(0, min(playhead, total - 1)) if total > 0 else 0
        meta: dict[str, Any] = {
            "kind": kind, "candidate": candidate, "undo": list(undo), "redo": list(redo),
            "playhead_frame": playhead, "target_sequence_id": target, "extras": dict(extras or {}),
            "clear_recovery": clear_recovery, "allow_preview_failure": allow_preview_failure,
            "restart_preview_after_commit": allow_preview_failure,
        }
        handler = lambda descriptor: self._formal_commit_from_descriptor(descriptor, meta)
        if not self._render_preview_enabled or total <= 0:
            result = c.commit_without_preview(commit_handler=handler, sequence_id=target)
        elif allow_preview_failure and (c.state == TransactionState.WORKER_ERROR or not c.worker_available):
            # Explicit repair policy: Worker is already unavailable, commit repair with no Session.
            result = c.commit_without_preview(commit_handler=lambda descriptor: self._formal_commit_from_descriptor(
                replace(descriptor, preview_failed=True, preview_error=self.preview_error or "preview worker unavailable"), meta), sequence_id=target)
        else:
            result = c.propose_transaction(_json(candidate.to_dict()), base_revision=self._revision, sequence_id=target, validation_frame=validation_frame, commit_handler=handler, allow_preview_failure=allow_preview_failure)
        if not result.get("ok"):
            return _json(result)
        op = int(result["operation_id"])
        meta["operation_id"] = op
        # commit_without_preview() can finish synchronously (for example an empty
        # timeline): transactionFinished may already have popped meta and finalized
        # the completion callbacks before control returns here. Do not re-register
        # an operation that is no longer pending.
        if bool(result.get("pending", True)) and op not in self._formal_pending:
            self._formal_pending[op] = meta
        return _json({"ok": True, "accepted": True, "pending": bool(result.get("pending", True)), "operation_id": op, "status": result.get("status", "pending"), "base_revision": result.get("base_revision"), "candidate_revision": result.get("candidate_revision"), "generation": result.get("generation"), **meta.get("extras", {})})

    def _formal_commit_from_descriptor(self, descriptor: ValidatedCandidate, meta: dict[str, Any]) -> None:
        """Synchronous commit handler: the only mutation of authoritative tuple for formal transactions."""
        self._formal_pending.setdefault(descriptor.operation_id, meta)
        self._project = meta["candidate"]
        self._undo_stack = meta["undo"]
        self._redo_stack = meta["redo"]
        self._sequence_id = descriptor.sequence_id
        self._revision = descriptor.candidate_revision
        self._playhead_frame = int(meta["playhead_frame"])
        self.preview_error = descriptor.preview_error
        if meta.get("clear_recovery"):
            self._recovery_project = None
        self._preview = None
        self._pcm_adapter_context_changed("formal_commit")
        total_after = self._project.get_sequence(self._sequence_id).duration_frames
        no_preview = (not self._render_preview_enabled) or total_after <= 0 or descriptor.preview_failed or descriptor.preview_error is not None
        if no_preview:
            self.previewChanged.emit(_json({"frame": None, "data_url": "", "width": 0, "height": 0, "generation": descriptor.generation, "revision": descriptor.candidate_revision}))
        self._refresh_persistence(True)
        self._invalidate_audio_monitor()
        self._snapshot = self._make_snapshot(self._project, self._playhead_frame, self._revision)
        self._formal_preview_needs_refresh = True
        self.snapshotChanged.emit(_json(self._snapshot))
        meta["committed"] = True

    def _finish_import_status(self, *, committed: bool, counts: dict[str, int] | None = None,
                              message: str | None = None) -> None:
        """Publish the terminal import status after adoption/activation has settled."""
        self._import_completion_waiting = None
        self._import_busy = False
        self._import_thread = None
        self._import_status.pop("applying", None)
        self._import_status.update({"state": "done" if committed else "failed",
                                    "adopted": committed, "revision": self._revision})
        if counts is not None:
            self._import_status["counts"] = dict(counts)
        if not committed:
            self._import_status.update({"code": "import_apply_failed",
                                        "message": message if message is not None else "preview validation failed"})
        self._emit_import()

    def _on_formal_transaction_finished(self, payload: dict[str, Any]) -> None:
        op = payload.get("operation_id"); meta = self._formal_pending.pop(op, None) if isinstance(op, int) else None
        if meta is None:
            return
        committed = payload.get("status") == "committed" and payload.get("ok") is True
        result: dict[str, Any] = {
            "ok": committed, "status": payload.get("status"), "operation_id": op, "kind": meta["kind"],
            "revision": self._revision, "generation": self._preview_coordinator.generation if self._preview_coordinator is not None else None,
            "snapshot": self._snapshot, "activation_pending": bool(payload.get("activation_pending", False)),
            **meta.get("extras", {}),
        }
        if committed:
            result["changed"] = True
            if payload.get("preview_failed"):
                result["preview_error"] = self.preview_error
            if meta.get("restart_preview_after_commit"):
                self._formal_rebuild_requested = True
        else:
            result.update({"code": payload.get("code", "transaction_failed"), "message": payload.get("message", ""), "changed": False})
            self.projectCommandCompleted.emit(_json({**result, "snapshot": self._snapshot}))
        if meta.get("kind") == "import":
            counts = meta.get("extras", {}).get("counts")
            if committed and payload.get("activation_pending"):
                # The transaction is committed, but the formal coordinator is still
                # switching to the post-import preview context. Publish "done" only
                # after activation settles so done means the editing UI is usable.
                self._import_completion_waiting = {"operation_id": op,
                                                   "counts": dict(counts) if counts is not None else None}
            else:
                self._finish_import_status(committed=committed, counts=counts,
                                           message=payload.get("message", "preview validation failed"))
        if committed:
            # Success completion is emitted here; snapshot was already published by commit_handler.
            result["snapshot"] = self._snapshot
            self.projectCommandCompleted.emit(_json(result))
        self._emit_formal_context()
        QTimer.singleShot(0, self._formal_after_idle)

    def _on_formal_session_activated(self, payload: dict[str, Any]) -> None:
        if self._formal_closing:
            return
        waiting = self._import_completion_waiting
        if waiting is not None and waiting.get("operation_id") == payload.get("operation_id"):
            self._finish_import_status(committed=True, counts=waiting.get("counts"))
        self._formal_preview_needs_refresh = True
        self._emit_formal_context()
        QTimer.singleShot(0, self._formal_after_idle)

    def _on_formal_ready(self, info: dict[str, Any]) -> None:
        if self._formal_closing:
            return
        if info.get("has_session"):
            self.preview_error = None
            self._snapshot = self._make_snapshot(self._project, self._playhead_frame, self._revision)
            self.snapshotChanged.emit(_json(self._snapshot))
        self._formal_preview_needs_refresh = bool(info.get("has_session"))
        self._emit_formal_context()
        QTimer.singleShot(0, self._formal_after_idle)

    def _on_formal_worker_error(self, payload: dict[str, Any]) -> None:
        if self._formal_closing:
            return
        if self._import_completion_waiting is not None:
            # The import transaction itself is already committed/adopted. Do not
            # leave import_busy stuck if preview activation fails afterwards.
            self._finish_import_status(committed=True,
                                       counts=self._import_completion_waiting.get("counts"))
        self.preview_error = f"PreviewWorker: {payload.get('message') or payload.get('code') or 'worker failed'}"
        self._emit_formal_context()
        self._snapshot = self._make_snapshot(self._project, self._playhead_frame, self._revision)
        self.snapshotChanged.emit(_json(self._snapshot))

    def _on_formal_frame_ready(self, frame: PreviewFrame) -> None:
        if self._formal_closing:
            return
        envelope = frame.to_envelope()
        self._preview = {
            **envelope, "frame": frame.ticket.frame, "rgba_sha256": frame.rgba_sha256, "png_sha256": frame.png_sha256,
            "render_ms": frame.render_ms, "png_encode_ms": frame.png_encode_ms, "base64_ms": frame.base64_ms,
            "worker_total_ms": frame.total_ms, "worker_thread_id": frame.worker_thread_id,
        }
        self.previewChanged.emit(_json(self._preview))

    @Slot(str)
    def reportPreviewDisplayed(self, raw: str) -> None:
        """Production React rAF acknowledgement for acceptance metrics; never mutates authority."""
        if self._preview_pipeline != "formal" or self._formal_closing:
            return
        try:
            data = json.loads(raw); ticket = data.get("ticket")
            if not isinstance(ticket, dict):
                return
            c = self._preview_coordinator
            if c is None or ticket.get("generation") != c.generation or ticket.get("revision") != c.revision or ticket.get("sequence_id") != c.sequence_id or ticket.get("epoch") != c.epoch:
                return
            ack = {"ticket": ticket, "js_displayed_ms": data.get("js_displayed_ms"), "host_ack_at": time.perf_counter(), "clock_frame": self._playhead_frame, "clock_lag_frames": self._playhead_frame - int(ticket.get("frame", 0))}
            self._formal_displayed_count += 1
            self._formal_last_displayed = ack
            self.previewDisplayed.emit(_json(ack))
        except Exception:
            return

    def _on_formal_frame_failed(self, payload: dict[str, Any]) -> None:
        if self._formal_closing:
            return
        self.preview_error = f"{payload.get('code', 'preview_failed')}: {payload.get('message', 'preview frame failed')}"

    def _formal_context_payload(self) -> dict[str, Any]:
        c = self._preview_coordinator
        if c is None:
            return {"pipeline": "formal", "status": "unavailable", "generation": None, "revision": self._revision, "epoch": None, "sequence_id": self._sequence_id, "worker_available": False, "has_active_session": False}
        return {
            "pipeline": "formal", "status": c.state.value, "generation": c.generation, "revision": c.revision,
            "epoch": c.epoch, "sequence_id": c.sequence_id, "worker_available": c.worker_available,
            "has_active_session": c.has_active_session, "activation_pending": c.activation_pending,
        }

    def _emit_formal_context(self) -> None:
        if self._formal_closing:
            return
        self.previewContextChanged.emit(_json(self._formal_context_payload()))

    @Slot(result=str)
    def getPreviewContext(self) -> str:
        return _json(self._formal_context_payload() if self._preview_pipeline == "formal" else {"pipeline": "legacy", "revision": self._revision})

    def _formal_request_preview(self) -> None:
        c = self._preview_coordinator
        if c is None or not self._render_preview_enabled or not c.has_active_session or c.state != TransactionState.IDLE:
            return
        total = self._project.get_sequence(self._sequence_id).duration_frames
        if total <= 0:
            return
        c.request_frame(min(self._playhead_frame, total - 1))

    def _formal_after_idle(self) -> None:
        c = self._preview_coordinator
        if self._formal_rebuild_requested and not self._formal_closing and c is not None and c.state in (TransactionState.IDLE, TransactionState.WORKER_ERROR):
            self._formal_rebuild_requested = False
            self._start_formal_preview()
            return
        if c is None or self._formal_closing or c.state != TransactionState.IDLE or c.activation_pending is not None:
            return
        if self._formal_deferred_seek is not None:
            frame = self._formal_deferred_seek; self._formal_deferred_seek = None
            self._formal_apply_seek(frame)
            if self._pcm_deferred_resume:
                self._pcm_deferred_resume = False
                if self._pcm_host_adapter is not None and self._playback_state != "playing":
                    if self._pcm_adapter_context_error is None:
                        self._pcm_adapter_request("play", self._playhead_frame)
                elif self._pcm_controller is not None and self._playback_state != "playing":
                    self._pcm_request_play(self._playhead_frame)
        if self._formal_deferred_save is not None:
            request = self._formal_deferred_save; self._formal_deferred_save = None
            try:
                if request["kind"] == "save":
                    raw_result = self.saveProject(request.get("raw", ""))
                else:
                    raw_result = self.saveProjectAsAt(request.get("raw", "{}"))
                result = json.loads(raw_result)
            except Exception as exc:
                result = {"ok": False, "code": "save_failed", "message": f"{type(exc).__name__}: {exc}", "snapshot": self._snapshot}
            self.projectCommandCompleted.emit(_json({"ok": bool(result.get("ok")), "status": "committed" if result.get("ok") else "rejected", "operation_id": None, "kind": request["kind"], "deferred": True, "revision": self._revision, "snapshot": self._snapshot, "code": result.get("code"), "message": result.get("message")}))
        if self._formal_preview_needs_refresh:
            self._formal_preview_needs_refresh = False
            self._emit_formal_context()
            self._formal_request_preview()

    def _formal_apply_seek(self, frame: int) -> None:
        c = self._preview_coordinator
        total = self._project.get_sequence(self._sequence_id).duration_frames
        self._playhead_frame = frame
        if total > 0:
            self._snapshot["playhead_frame"] = min(frame, total)
        if c is not None:
            c.advance_epoch("host_seek")
        self._emit_formal_context()
        self._emit_playback()
        if total > 0 and c is not None and c.has_active_session and c.state == TransactionState.IDLE:
            c.request_frame(min(frame, total - 1))

    # -- opt-in S1 PCM playback lifecycle (default remains legacy WAV) ---------
    def _pcm_payload(self) -> dict[str, Any]:
        if self._pcm_host_adapter is not None:
            return {**self._pcm_host_adapter.snapshot(), "last_event": self._pcm_last_event,
                    "video_state": self._playback_state, "video_frame": self._playhead_frame,
                    "host_adapter_pending": self._pcm_adapter_pending,
                    "host_adapter_active": self._pcm_adapter_active}
        if self._pcm_controller is None:
            return {"backend": "legacy_wav", "state": "disabled"}
        return {**self._pcm_controller.snapshot(), "last_event": self._pcm_last_event,
                "video_state": self._playback_state, "video_frame": self._playhead_frame}

    def _emit_pcm_audio(self) -> None:
        if self._pcm_controller is not None or self._pcm_host_adapter is not None:
            self.pcmAudioChanged.emit(_json(self._pcm_payload()))

    @Slot(result=str)
    def getPcmAudioState(self) -> str:
        return _json(self._pcm_payload())

    @Slot(result=str)
    def retryPcmCleanup(self) -> str:
        """Explicit recovery entry after cleanup_failed; never starts playback."""
        adapter = self._pcm_host_adapter
        if adapter is not None:
            retried = bool(adapter.retry_cleanup())
            if retried:
                self._pcm_last_event = {"kind": "cleanup_retrying"}
            self._emit_pcm_audio()
            return _json({"ok": retried, "state": adapter.phase, "audio": adapter.snapshot()})
        c = self._pcm_controller
        if c is None:
            return _json({"ok": False, "code": "pcm_not_enabled", "state": "disabled"})
        retried = c.retry_cleanup()
        if retried:
            self._pcm_last_event = {"kind": "cleanup_retrying"}
        self._emit_pcm_audio()
        return _json({"ok": retried, "state": c.state, "audio": c.snapshot()})

    def _pcm_context(self) -> dict[str, Any]:
        return {
            "project": deepcopy(self._project), "sequence_id": self._sequence_id,
            "base_dir": self._formal_base_dir(), "revision": self._revision,
        }

    def _pcm_plan_is_silent(self) -> bool:
        """Planner-authoritative SILENT check; never starts or authorizes PCM."""
        if not self._monitor_has_audio():
            return True
        try:
            from ..engines.mlt.audio_export_plan import plan_audio_export
            plan = plan_audio_export(self._project, sequence_id=self._sequence_id,
                                     base_dir=self._formal_base_dir(), check_files=True)
            return bool(plan.mode.value == "silent" and plan.reason.value == "silent_no_audio_tracks")
        except Exception:
            return False

    def _open_authorized_pcm_stream(self, frame: int, context: dict[str, Any]) -> PCMOpenedStream:
        """Worker-thread callback: requires caller-supplied plan-bound authorization."""
        from ..engines.mlt.audio_export_plan import plan_audio_export
        from ..engines.mlt.audio_export_session import AudioExportSession, AudioDecodeAuthorization, expected_pcm_sample_frames
        from ..engines.mlt.pcm_stream import PCMStreamConfig
        from ..engines.mlt.pcm_worker_launch import PCMWorkerLaunch
        authorization = self._pcm_decode_authorization
        if not isinstance(authorization, AudioDecodeAuthorization):
            raise PermissionError("PCM playback requires explicit AudioDecodeAuthorization; none was supplied")
        project = context["project"]
        plan = plan_audio_export(project, sequence_id=context["sequence_id"], base_dir=context["base_dir"], check_files=True)
        if not plan.audio_graph_eligible or plan.total_frames is None or plan.sample_rate is None:
            raise RuntimeError(f"PCM playback is not eligible for this audio plan: {plan.mode.value}/{plan.reason.value}")
        if authorization.plan_id != plan.plan_id:
            raise PermissionError("supplied PCM decode authorization is bound to a different plan")
        if plan.mode.value == "s2_video_placeholder" and self._pcm_placeholder_path is None:
            raise RuntimeError("S2 PCM playback requires a placeholder_path")
        launch = getattr(self, "_pcm_worker_launch", None)
        if not isinstance(launch, PCMWorkerLaunch):
            raise RuntimeError("legacy authorized PCM playback requires an explicit standalone Worker launch")
        expected_frames = expected_pcm_sample_frames(plan.total_frames - frame, plan.fps_num, plan.fps_den, plan.sample_rate)
        handle = AudioExportSession.start_pcm_stream(
            project, decode_authorization=authorization,
            config=PCMStreamConfig(start_frame=frame), sequence_id=context["sequence_id"],
            base_dir=context["base_dir"],
            placeholder_path=self._pcm_placeholder_path if plan.mode.value == "s2_video_placeholder" else None,
            launch=launch,
        )
        return PCMOpenedStream(handle, expected_frames * 4)

    def _pcm_request_play(self, frame: int) -> dict[str, Any]:
        c = self._pcm_controller
        assert c is not None
        request = c.request_play(frame, context=self._pcm_context())
        self._pcm_last_event = {"kind": "requested", "frame": frame, "token": request["token"]}
        self._emit_pcm_audio()
        return request

    def _pcm_adapter_request(self, kind: str, frame: int) -> Any:
        adapter = self._pcm_host_adapter
        assert adapter is not None
        if self._pcm_adapter_context_error is not None:
            raise RuntimeError("pcm_context_unavailable: " + str(self._pcm_adapter_context_error.get("message")))
        request = adapter.request_seek(frame) if kind == "seek" else adapter.request_play(frame)
        if getattr(request, "state", None) != "audio_pending":
            raise RuntimeError(f"PCM adapter returned unexpected request state: {getattr(request, 'state', None)!r}")
        self._pcm_adapter_pending = {
            "intent_generation": request.intent_generation,
            "context_generation": request.context_generation, "kind": kind, "frame": frame,
        }
        self._pcm_adapter_active = None
        self._pcm_last_event = {"kind": "requested", "intent_generation": request.intent_generation,
                                "frame": frame}
        self._emit_pcm_audio()
        return request

    def _pcm_adapter_context_unavailable_json(self) -> str | None:
        error = self._pcm_adapter_context_error
        if error is None:
            return None
        return _json({"ok": False, "code": "pcm_context_unavailable",
                      "message": error.get("message"), "playback": self._playback_payload()})

    def _pcm_adapter_context_changed(self, reason: str) -> bool:
        """Fail-closed context handoff; never propagates an Adapter exception."""
        adapter = self._pcm_host_adapter
        if adapter is None:
            return False
        self._playback_timer.stop()
        if self._playback_state == "playing":
            self._playback_state = "paused"
            self._emit_playback()
        self._pcm_adapter_pending = None
        self._pcm_adapter_active = None
        self._pcm_deferred_resume = False
        try:
            generation = adapter.begin_context(
                self._project, sequence_id=self._sequence_id,
                base_dir=self._formal_base_dir(),
                placeholder_path=self._pcm_placeholder_path,
            )
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            info: dict[str, Any] = {
                "code": "pcm_context_unavailable", "reason": reason, "message": message,
            }
            try:
                adapter.invalidate_context(f"context_prepare_failed:{reason}")
            except Exception as invalidate_exc:
                info["invalidate_message"] = f"{type(invalidate_exc).__name__}: {invalidate_exc}"
            self._pcm_adapter_context_generation = None
            self._pcm_adapter_context_error = info
            self._pcm_last_event = {"kind": "context_unavailable", "reason": reason,
                                    "message": message}
            self._emit_pcm_audio()
            return False
        self._pcm_adapter_context_generation = generation
        self._pcm_adapter_context_error = None
        self._pcm_last_event = {"kind": "context_requested", "reason": reason,
                                "generation": generation}
        self._emit_pcm_audio()
        return True

    def _pcm_adapter_stop_video_for_pcm(self) -> None:
        if self._playback_state == "playing":
            self._playback_timer.stop()
            self._playback_state = "paused"
            self._emit_playback()

    def _pcm_adapter_handle_event(self, event: Any) -> None:
        kind = getattr(event, "kind", None)
        context = getattr(event, "context_generation", None)
        intent = getattr(event, "intent_generation", None)
        pending = self._pcm_adapter_pending
        active = self._pcm_adapter_active
        pending_match = pending is not None and (
            pending["intent_generation"] == intent and pending["context_generation"] == context)
        active_match = active is not None and (
            active["intent_generation"] == intent and active["context_generation"] == context)
        if kind == "audio_ready":
            if not pending_match:
                return
            try:
                snapshot = self._pcm_host_adapter.snapshot()
            except Exception:
                return
            if not isinstance(snapshot, dict) or snapshot.get("context_generation") != context:
                return
            self._pcm_adapter_active = pending
            self._pcm_adapter_pending = None
            if self._playback_state != "playing":
                self._begin_video_playback()
            return
        if kind == "audio_completed":
            if active_match:
                self._pcm_adapter_active = None
            return
        if kind in ("context_denied", "context_failed", "revocation_failed",
                    "cleanup_failed", "ownership_uncertain"):
            self._pcm_adapter_pending = None
            self._pcm_adapter_active = None
            self._pcm_adapter_stop_video_for_pcm()
            return
        if kind in ("audio_failed", "audio_cancelled", "cancelled", "authorization_denied",
                    "authorization_failed", "authorization_cancelled", "authorization_invalidated",
                    "handoff_rejected", "close_timeout"):
            if pending_match:
                self._pcm_adapter_pending = None
            if active_match:
                self._pcm_adapter_active = None
                self._pcm_adapter_stop_video_for_pcm()
            return
        # authorization_pending, audio_starting and controller acceptance are
        # deliberately not ready events: only audio_ready may start the video.

    def _poll_pcm_audio(self) -> None:
        """Main-thread event consumer; Controller already filters stale tokens."""
        adapter = self._pcm_host_adapter
        if adapter is not None:
            try:
                events = adapter.poll()
            except Exception as exc:
                self._pcm_last_event = {"kind": "adapter_poll_failed",
                                        "message": f"{type(exc).__name__}: {exc}"}
                self._emit_pcm_audio()
                return
            for event in events:
                kind = getattr(event, "kind", None)
                if kind:
                    self._pcm_last_event = {"kind": kind}
                    self._pcm_adapter_handle_event(event)
                    self._emit_pcm_audio()
            if (self._pcm_close_requested and self._pcm_adapter_close_initiated
                    and getattr(adapter, "phase", None) == "closed"):
                self._pcm_close_pending = False
                self._pcm_poll_timer.stop()
                self.pcmCloseFinished.emit(True)
            return
        c = self._pcm_controller
        if c is None:
            return
        for event in c.poll():
            token = event.get("token")
            if token != c.token:
                continue
            self._pcm_last_event = event
            if event["kind"] == "ready":
                # Only this current token may start/resume the video timer.
                if self._playback_state != "playing":
                    self._begin_video_playback()
            elif event["kind"] == "failed":
                # First version deliberately has no automatic WAV fallback.
                if self._playback_state == "playing":
                    self._playback_timer.stop()
                    self._playback_state = "paused"
                    self._emit_playback()
            elif event["kind"] == "closed":
                self._pcm_close_pending = False
                self._pcm_poll_timer.stop()
                self.pcmCloseFinished.emit(True)
            elif event["kind"] == "cleanup_failed":
                # Keep ownership pinned even outside close; stop the video rather
                # than leaving it running while an old audio resource is unconfirmed.
                if self._playback_state == "playing":
                    self._playback_timer.stop()
                    self._playback_state = "paused"
                    self._emit_playback()
                if c._closed:
                    self._pcm_close_pending = True
            elif event["kind"] == "cleanup_recovered":
                # No playback restart here: cleanup recovery only restores a
                # usable idle controller. The caller must explicitly Play again.
                self._pcm_close_pending = bool(c._closed)
            elif event["kind"] == "close_timeout":
                # Timeout is not close success. Keep the timer running so a
                # later Feeder terminal can finish the handoff.
                self._pcm_close_pending = True
            self._emit_pcm_audio()

    def _pcm_seek_action(self, frame: int, total: int) -> str:
        c = self._pcm_controller
        assert c is not None
        was_active = self._playback_state == "playing" or c.state in ("starting", "switching", "playing", "draining")
        resume = was_active and frame < total
        coordinator = self._preview_coordinator
        busy = coordinator is not None and (
            coordinator.state in (TransactionState.PENDING, TransactionState.VALIDATING, TransactionState.COMMITTED)
            or coordinator.activation_pending is not None
        )
        if busy:
            # Invalidate old audio now. The target is applied only when preview
            # becomes idle, then a fresh token is requested from the applied frame.
            self._formal_deferred_seek = frame
            self._playback_timer.stop()
            self._playback_state = "paused"
            self._playhead_frame = frame
            if total > 0:
                self._snapshot["playhead_frame"] = min(frame, total)
            self._pcm_deferred_resume = resume
            c.cancel("deferred_seek")
            self._pcm_last_event = {"kind": "cancelled", "reason": "deferred_seek"}
            self._emit_playback()
            self._emit_pcm_audio()
            return _json({"ok": True, "deferred": True, "playback": self._playback_payload(), "audio_pending": resume, "audio": c.snapshot()})
        if frame >= total:
            # There is no explicit stop action; seeking past the tail stops playback.
            self._playback_timer.stop()
            self._playback_state = "paused"
            c.cancel("seek_end")
            self._pcm_deferred_resume = False
            self._formal_apply_seek(frame)
            self._emit_pcm_audio()
            return _json({"ok": True, "playback": self._playback_payload(), "audio": c.snapshot()})
        if resume:
            self._playback_timer.stop()
            self._playback_state = "paused"
            self._formal_apply_seek(frame)
            self._pcm_request_play(frame)
            return _json({"ok": True, "playback": self._playback_payload(), "audio_pending": True, "audio": c.snapshot()})
        c.cancel("seek_paused")
        self._pcm_deferred_resume = False
        self._formal_apply_seek(frame)
        self._emit_pcm_audio()
        return _json({"ok": True, "playback": self._playback_payload(), "audio": c.snapshot()})

    def _pcm_adapter_seek_action(self, frame: int, total: int) -> str:
        adapter = self._pcm_host_adapter
        assert adapter is not None
        was_active = (self._playback_state == "playing"
                      or self._pcm_adapter_pending is not None
                      or self._pcm_adapter_active is not None)
        resume = was_active and frame < total
        coordinator = self._preview_coordinator
        busy = coordinator is not None and (
            coordinator.state in (TransactionState.PENDING, TransactionState.VALIDATING, TransactionState.COMMITTED)
            or coordinator.activation_pending is not None)

        def cancel_audio(reason: str) -> None:
            adapter.pause(reason)
            self._pcm_adapter_pending = None
            self._pcm_adapter_active = None
            self._pcm_last_event = {"kind": "cancelled", "reason": reason}

        if busy:
            self._formal_deferred_seek = frame
            self._playback_timer.stop()
            self._playback_state = "paused"
            self._playhead_frame = frame
            if total > 0:
                self._snapshot["playhead_frame"] = min(frame, total)
            self._pcm_deferred_resume = resume
            cancel_audio("deferred_seek")
            self._emit_playback()
            self._emit_pcm_audio()
            return _json({"ok": True, "deferred": True, "playback": self._playback_payload(),
                          "audio_pending": resume, "audio": adapter.snapshot()})
        if frame >= total:
            self._playback_timer.stop()
            self._playback_state = "paused"
            cancel_audio("seek_end")
            self._pcm_deferred_resume = False
            self._formal_apply_seek(frame)
            self._emit_pcm_audio()
            return _json({"ok": True, "playback": self._playback_payload(), "audio": adapter.snapshot()})
        if resume:
            self._playback_timer.stop()
            self._playback_state = "paused"
            self._formal_apply_seek(frame)
            request = self._pcm_adapter_request("seek", frame)
            return _json({"ok": True, "playback": self._playback_payload(), "audio_pending": True,
                          "audio": adapter.snapshot(), "intent_generation": request.intent_generation,
                          "context_generation": request.context_generation})
        adapter.pause("seek_paused")
        self._pcm_adapter_pending = None
        self._pcm_adapter_active = None
        self._pcm_deferred_resume = False
        self._pcm_last_event = {"kind": "cancelled", "reason": "seek_paused"}
        self._formal_apply_seek(frame)
        self._emit_pcm_audio()
        return _json({"ok": True, "playback": self._playback_payload(), "audio": adapter.snapshot()})

    def _pcm_adapter_legacy_seek_action(self, frame: int, total: int) -> str:
        adapter = self._pcm_host_adapter
        assert adapter is not None
        was_active = (self._playback_state == "playing"
                      or self._pcm_adapter_pending is not None
                      or self._pcm_adapter_active is not None)
        resume = was_active and frame < total
        if resume:
            self._playback_timer.stop()
            self._playback_state = "paused"
            self._show_playback_frame(frame)
            request = self._pcm_adapter_request("seek", frame)
            return _json({"ok": True, "playback": self._playback_payload(), "audio_pending": True,
                          "audio": adapter.snapshot(), "intent_generation": request.intent_generation,
                          "context_generation": request.context_generation})
        adapter.pause("seek_end" if frame >= total else "seek_paused")
        self._pcm_adapter_pending = None
        self._pcm_adapter_active = None
        self._pcm_deferred_resume = False
        self._pcm_last_event = {"kind": "cancelled", "reason": "seek_end" if frame >= total else "seek_paused"}
        if self._playhead_frame != frame:
            self._show_playback_frame(min(frame, max(0, total - 1)))
            self._playhead_frame = frame
            self._snapshot["playhead_frame"] = frame
            self._emit_playback()
        self._emit_pcm_audio()
        return _json({"ok": True, "playback": self._playback_payload(), "audio": adapter.snapshot()})

    def _formal_playback_command(self, raw: str) -> str:
        try:
            payload = json.loads(raw) if raw else {}
            action = payload.get("action", "toggle")
            if action == "toggle":
                if self._pcm_host_adapter is not None and self._pcm_adapter_pending is not None:
                    action = "pause"
                else:
                    action = "pause" if self._playback_state == "playing" else "play"
            if action == "pause":
                self._pause_playback()
                return _json({"ok": True, "playback": self._playback_payload()})
            if action == "play":
                blocked = self._formal_busy_json()
                if blocked is not None:
                    return blocked
                if self._playback_state == "playing":
                    return _json({"ok": True, "playback": self._playback_payload()})
                context_blocked = self._pcm_adapter_context_unavailable_json()
                if context_blocked is not None:
                    return context_blocked
                c = self._preview_coordinator
                total = self._project.get_sequence(self._sequence_id).duration_frames
                if c is None or not self._render_preview_enabled or not c.worker_available or not c.has_active_session or total <= 0:
                    return _json({"ok": False, "code": "no_preview", "message": "canonical preview is unavailable", "playback": self._playback_payload()})
                if self._playhead_frame >= total - 1:
                    self._playhead_frame = 0
                    self._snapshot["playhead_frame"] = 0
                    c.advance_epoch("play_rewind")
                    self._emit_formal_context()
                if self._pcm_host_adapter is not None:
                    request = self._pcm_adapter_request("play", self._playhead_frame)
                    return _json({"ok": True, "playback": self._playback_payload(),
                                  "audio_pending": True, "audio": self._pcm_host_adapter.snapshot(),
                                  "intent_generation": request.intent_generation,
                                  "context_generation": request.context_generation})
                if self._pcm_controller is not None:
                    if self._pcm_plan_is_silent():
                        # No PCM resources are created for a legitimate silent
                        # project. Cancel any pending old request, clear its
                        # deferred-resume bit, and play the video directly.
                        self._pcm_deferred_resume = False
                        self._pcm_controller.cancel("silent_project")
                        self._pcm_last_event = {"kind": "silent", "reason": "no_audio_tracks"}
                        self._emit_pcm_audio()
                        self._begin_video_playback()
                        return _json({"ok": True, "playback": self._playback_payload(), "audio": self._pcm_controller.snapshot()})
                    if self._pcm_controller.state in ("starting", "switching"):
                        return _json({"ok": True, "playback": self._playback_payload(), "audio_pending": True, "audio": self._pcm_controller.snapshot()})
                    self._pcm_request_play(self._playhead_frame)
                    return _json({"ok": True, "playback": self._playback_payload(), "audio_pending": True, "audio": self._pcm_controller.snapshot()})
                audio_result = self._prepare_audio_monitor()
                if audio_result == "preparing":
                    return _json({"ok": True, "playback": self._playback_payload(), "audio_pending": True, "audio": self._monitor_status})
                if audio_result == "ready":
                    self._start_audio_proc(self._playhead_frame, self._monitor_key())
                self._monitor_pending_play = False
                self._begin_video_playback()
                return _json({"ok": True, "playback": self._playback_payload(), "audio": self._monitor_status})
            if action == "seek":
                frame = payload.get("frame")
                if not isinstance(frame, int) or isinstance(frame, bool):
                    raise ValueError("frame must be an integer")
                total = self._project.get_sequence(self._sequence_id).duration_frames
                frame = max(0, min(total, frame))
                if self._pcm_host_adapter is not None:
                    return self._pcm_adapter_seek_action(frame, total)
                if self._pcm_controller is not None:
                    return self._pcm_seek_action(frame, total)
                c = self._preview_coordinator
                if c is not None and (c.state in (TransactionState.PENDING, TransactionState.VALIDATING, TransactionState.COMMITTED) or c.activation_pending is not None):
                    self._formal_deferred_seek = frame
                    self._playhead_frame = frame
                    if total > 0:
                        self._snapshot["playhead_frame"] = min(frame, total)
                    self._emit_playback()
                    return _json({"ok": True, "deferred": True, "playback": self._playback_payload()})
                self._formal_apply_seek(frame)
                if self._playback_state == "playing":
                    rate = self._playback_payload()
                    self._due = time.perf_counter() + rate["fps_den"] / rate["fps_num"]
                    key = self._monitor_key()
                    if self._monitor_ready_key == key or self._monitor_cache_path(key).is_file():
                        self._start_audio_proc(self._playhead_frame, key)
                return _json({"ok": True, "playback": self._playback_payload()})
            return _json({"ok": False, "code": "invalid_action", "message": f"unknown playback action {action!r}"})
        except Exception as exc:
            return _json({"ok": False, "code": "playback_failed", "message": str(exc)})

    def _formal_playback_tick(self) -> None:
        if self._playback_state != "playing":
            return
        now = time.perf_counter()
        if now < self._due:
            return
        total = self._project.get_sequence(self._sequence_id).duration_frames
        rate = self._project.get_sequence(self._sequence_id).frame_rate
        period = rate.den / rate.num
        steps = max(1, int((now - self._due) / period) + 1)
        frame = min(total - 1, self._playhead_frame + steps)
        self._due += steps * period
        self._playhead_frame = frame
        self._snapshot["playhead_frame"] = frame
        c = self._preview_coordinator
        if frame >= total - 1:
            self._playback_timer.stop()
            self._playback_state = "paused"
            self._emit_playback()
            if self._pcm_host_adapter is not None:
                self._pcm_last_event = {"kind": "draining"}
                self._emit_pcm_audio()
            elif self._pcm_controller is not None:
                self._pcm_controller.begin_drain()
                self._pcm_last_event = {"kind": "draining"}
                self._emit_pcm_audio()
            else:
                self._stop_audio_proc(emit=True)
            if c is not None:
                c.advance_epoch("playback_end")
                self._emit_formal_context()
                if c.has_active_session and c.worker_available:
                    c.request_frame(frame)
            return
        if c is not None and c.worker_available:
            c.request_frame(frame)
        self._emit_playback()

    @Slot(result=str)
    def getPreviewPipelineState(self) -> str:
        c = self._preview_coordinator
        return _json({"pipeline": self._preview_pipeline, "preview_encoder": self._preview_encoder, "displayed_count": self._formal_displayed_count, "last_displayed": self._formal_last_displayed, "coordinator": c.snapshot() if c is not None else None, "deferred_save": self._formal_deferred_save is not None, "deferred_seek": self._formal_deferred_seek})

    def _history_info(self) -> dict[str, Any]:
        return {"undo_depth": len(self._undo_stack), "redo_depth": len(self._redo_stack), "can_undo": bool(self._undo_stack), "can_redo": bool(self._redo_stack)}

    def _autosave_path(self) -> Path | None:
        return None if self._project_path is None else Path(str(self._project_path) + ".autosave.json")

    @property
    def is_dirty(self) -> bool:
        return self._project.to_json() != self._saved_json

    def _persistence_info(self) -> dict[str, Any]:
        return {"dirty": self.is_dirty, "save_available": self._project_path is not None, "file_name": self._project_path.name if self._project_path else None, "autosave_status": self._autosave_status, "autosave_file": self._autosave_path().name if self._autosave_path() else None, "recovery_available": self._recovery_project is not None, "error": self._save_error or getattr(self, "preview_error", None)}

    def _refresh_persistence(self, changed: bool) -> None:
        if changed and self.is_dirty and self._project_path is not None:
            self._autosave_status = "scheduled"
            self._autosave_timer.start()
        elif not self.is_dirty:
            self._autosave_timer.stop()
            self._autosave_status = "idle"

    def _discover_recovery(self) -> None:
        autosave = self._autosave_path()
        if autosave is None or not autosave.is_file():
            return
        try:
            candidate = Project.load(autosave)
            if candidate.to_json() != self._saved_json:
                self._recovery_project = candidate
        except Exception as exc:
            self._save_error = f"Autosave is unreadable: {exc}"

    def _autosave_now(self) -> None:
        if self._preview_pipeline == "formal":
            c = self._preview_coordinator
            if self._formal_closing or (c is not None and c.state in (TransactionState.PENDING, TransactionState.VALIDATING, TransactionState.COMMITTED, TransactionState.CLOSING)):
                if self.is_dirty:
                    self._autosave_timer.start()
                return
        autosave = self._autosave_path()
        if not self.is_dirty or autosave is None:
            return
        try:
            self._project.save(autosave)
            self._autosave_status = "written"
            self._save_error = None
        except Exception as exc:
            self._autosave_status = "failed"
            self._save_error = f"{type(exc).__name__}: {exc}"
        self._snapshot = self._make_snapshot(self._project, self._playhead_frame, self._revision)
        self.snapshotChanged.emit(_json(self._snapshot))

    def _make_snapshot(self, project: Project, playhead_frame: int, revision: int) -> dict[str, Any]:
        snapshot = build_timeline_snapshot(project, sequence_id=self._sequence_id, playhead_frame=playhead_frame, revision=revision, history=self._history_info())
        snapshot["persistence"] = self._persistence_info()
        base = self._project_path.parent if self._project_path is not None else (Path(self._base_dir) if self._base_dir is not None else Path.cwd())
        missing = missing_media_assets(project, base)
        snapshot["media_health"] = {"missing_assets": missing, "count": len(missing)}
        return snapshot

    def _publish(self) -> None:
        self._snapshot = self._make_snapshot(self._project, self._playhead_frame, self._revision)
        self.snapshotChanged.emit(_json(self._snapshot))
        if self._preview_pipeline == "formal":
            # Formal preview frames are asynchronous Worker results only. Never render here.
            self._formal_preview_needs_refresh = True
            QTimer.singleShot(0, self._formal_after_idle)
            return
        if self._session is not None:
            payload = self._render_payload(self._playhead_frame)
            if payload is not None:
                self._preview = payload
                self.previewChanged.emit(_json(payload))
        else:
            # Empty Sequence (all clips deleted): valid canonical project, but
            # MLT compiler refuses a zero-frame tractor. Publish an explicit
            # null preview instead of leaving the last stale frame visible.
            self._preview = None
            self.previewChanged.emit(_json({"frame": None, "data_url": "", "width": 0, "height": 0}))

    def _commit_transaction(self, project: Project, undo: list[Project], redo: list[Project], playhead_frame: int, sequence_id: str | None = None, *, allow_preview_failure: bool = False) -> bool:
        """Compile candidate preview before publishing any authoritative state."""
        if self._preview_pipeline == "formal":
            raise RuntimeError("legacy main-thread _commit_transaction is forbidden in formal preview mode")
        new_session: MltProjectSession | None = None
        target_sequence_id = sequence_id or self._sequence_id
        has_frames = project.get_sequence(target_sequence_id).duration_frames > 0
        if self._render_preview_enabled and has_frames:
            try:
                new_session = MltProjectCompiler(preview_width=self._preview_width).compile(
                    project, sequence_id=target_sequence_id, base_dir=self._base_dir
                )
                new_session.render(playhead_frame)
            except Exception as exc:
                self.preview_error = f"{type(exc).__name__}: {exc}"
                if new_session is not None:
                    new_session.close()
                if not allow_preview_failure:
                    return False
                new_session = None
        old_session = self._session
        self._session = new_session
        if old_session is not None:
            old_session.close()
        self._project, self._undo_stack, self._redo_stack = project, undo, redo
        self._sequence_id = target_sequence_id
        self._playhead_frame = playhead_frame
        self._revision += 1
        self._pcm_adapter_context_changed("legacy_commit")
        self._refresh_persistence(True)
        if new_session is not None or not has_frames:
            self.preview_error = None
        self._invalidate_audio_monitor()
        self._publish()
        return True

    @Slot(str, result=str)
    def applyClipEdit(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
            self._pause_playback()
            if self._import_busy:
                return _json({"ok": False, "code": "import_in_progress", "revision": self._revision, "message": "wait for media probing to finish"})
            payload = json.loads(raw)
            if not isinstance(payload, dict) or payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision, "message": "command base_revision does not match authoritative revision"})
            candidate, changed = apply_clip_edit(self._project, self._sequence_id, payload)
            if not changed:
                return _json({"ok": True, "changed": False, "snapshot": self._snapshot})
            playhead = payload.get("playhead_frame", self._playhead_frame)
            if not isinstance(playhead, int) or isinstance(playhead, bool):
                raise EditCommandError("invalid_command", "playhead_frame must be an integer")
            playhead = max(0, min(playhead, candidate.get_sequence(self._sequence_id).duration_frames))
            undo = [*self._undo_stack, deepcopy(self._project)]
            if len(undo) > 100:
                undo = undo[-100:]
            if self._preview_pipeline == "formal":
                return self._formal_propose(kind="clip_edit", candidate=candidate, undo=undo, redo=[], playhead_frame=playhead)
            if not self._commit_transaction(candidate, undo, [], playhead):
                return _json({"ok": False, "code": "preview_failed", "revision": self._revision, "message": self.preview_error or "preview recompilation failed"})
            return _json({"ok": True, "changed": True, "revision": self._revision, "snapshot": self._snapshot})
        except (EditCommandError, ValueError, KeyError, TypeError) as exc:
            return _json({"ok": False, "code": getattr(exc, "code", "invalid_command"), "revision": self._revision, "message": str(exc)})

    def _history_command(self, raw: str, redo: bool) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
            self._pause_playback()
            if self._import_busy:
                return _json({"ok": False, "code": "import_in_progress", "revision": self._revision, "message": "wait for media probing to finish"})
            payload = json.loads(raw) if raw else {}
            if not isinstance(payload, dict) or payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision, "message": "history command base_revision does not match"})
            source, target = (self._redo_stack, self._undo_stack) if redo else (self._undo_stack, self._redo_stack)
            if not source:
                return _json({"ok": False, "code": "nothing_to_undo" if not redo else "nothing_to_redo", "revision": self._revision, "message": "history stack is empty"})
            candidate = source[-1]
            new_source, new_target = source[:-1], [*target, deepcopy(self._project)]
            playhead = payload.get("playhead_frame", self._playhead_frame)
            if not isinstance(playhead, int) or isinstance(playhead, bool):
                raise EditCommandError("invalid_command", "playhead_frame must be an integer")
            playhead = max(0, min(playhead, candidate.get_sequence(self._sequence_id).duration_frames))
            undo, redo_stack = (new_target, new_source) if redo else (new_source, new_target)
            # For undo: new_source is remaining undo, new_target is redo. For redo vice versa.
            if self._preview_pipeline == "formal":
                return self._formal_propose(kind="redo" if redo else "undo", candidate=deepcopy(candidate), undo=list(undo), redo=list(redo_stack), playhead_frame=playhead)
            if not self._commit_transaction(deepcopy(candidate), list(undo), list(redo_stack), playhead):
                return _json({"ok": False, "code": "preview_failed", "revision": self._revision, "message": self.preview_error or "preview recompilation failed"})
            return _json({"ok": True, "changed": True, "revision": self._revision, "snapshot": self._snapshot})
        except (EditCommandError, ValueError, KeyError, TypeError) as exc:
            return _json({"ok": False, "code": getattr(exc, "code", "invalid_command"), "revision": self._revision, "message": str(exc)})

    @Slot(str, result=str)
    def undo(self, raw: str) -> str:
        return self._history_command(raw, False)

    @Slot(str, result=str)
    def redo(self, raw: str) -> str:
        return self._history_command(raw, True)

    def _adopt_document(self, project: Project, path: Path) -> str:
        if self._preview_pipeline == "formal":
            return self._adopt_document_formal(project, path)
        self._pause_playback()
        project.validate()
        self._sequence_id = select_sequence_id(project)
        candidate_session: MltProjectSession | None = None
        error: str | None = None
        if self._render_preview_enabled and project.get_sequence(self._sequence_id).duration_frames > 0:
            try:
                candidate_session = MltProjectCompiler(preview_width=self._preview_width).compile(project, sequence_id=self._sequence_id, base_dir=path.parent)
                candidate_session.render(0)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                if candidate_session is not None:
                    candidate_session.close()
                candidate_session = None
        if self._session is not None:
            self._session.close()
        self._session = candidate_session
        self.preview_error = error
        self._project = project
        self._project_path = path
        self._base_dir = path.parent
        self._saved_json = project.to_json()
        self._revision = 1
        self._undo_stack, self._redo_stack = [], []
        self._playhead_frame = 0
        self._autosave_timer.stop()
        self._autosave_status = "idle"
        self._save_error = None
        self._recovery_project = None
        self._thumbnail_cache_dir = thumbnail_cache_dir(path)
        self._discover_recovery()
        self._formal_deferred_seek = None
        self._pcm_adapter_context_changed("adopt_document_legacy")
        self._invalidate_audio_monitor()
        self._publish()
        return _json({"ok": True, "snapshot": self._snapshot, "preview_error": error})

    def _adopt_document_formal(self, project: Project, path: Path) -> str:
        """Idle-only document switch; preserves the existing policy that Open/New
        still adopts the new document if preview build fails."""
        blocked = self._formal_busy_json()
        if blocked is not None:
            return blocked
        self._pause_playback()
        project.validate()
        self._project = project
        self._project_path = path
        self._base_dir = path.parent
        self._saved_json = project.to_json()
        self._revision = 1
        self._undo_stack, self._redo_stack = [], []
        self._sequence_id = select_sequence_id(project)
        self._playhead_frame = 0
        self._autosave_timer.stop()
        self._autosave_status = "idle"
        self._save_error = None
        self._recovery_project = None
        self._thumbnail_cache_dir = thumbnail_cache_dir(path)
        self._discover_recovery()
        self.preview_error = None
        self._preview = None
        self._formal_pending.clear()
        self._formal_deferred_save = None
        self._formal_deferred_seek = None
        self._start_formal_preview()  # closes old Worker coordinator, starts new generation 1 Worker
        self._pcm_adapter_context_changed("adopt_document_formal")
        self._invalidate_audio_monitor()
        self._publish()
        return _json({"ok": True, "snapshot": self._snapshot, "preview_error": self.preview_error})

    @Slot(str, result=str)
    def newProjectAt(self, raw: str) -> str:
        if self._preview_pipeline == "formal":
            blocked = self._formal_busy_json()
            if blocked is not None:
                return blocked
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress", "message": "wait for media probing to finish"})
        if self._export_proc is not None:
            return _json({"ok": False, "code": "export_in_progress", "message": "wait for export to finish or cancel it"})
        try:
            payload = json.loads(raw)
            path = Path(str(payload.get("path") or "")).expanduser().resolve()
            if not str(path) or path.is_dir():
                raise ValueError("a project file path is required")
            project = create_blank_project(str(payload.get("name") or path.stem))
            path.parent.mkdir(parents=True, exist_ok=True)
            project.save(path)
            old_autosave = self._autosave_path()
            if old_autosave is not None and old_autosave.exists():
                old_autosave.unlink()
            new_autosave = Path(str(path) + ".autosave.json")
            if new_autosave.exists():
                new_autosave.unlink()
            return self._adopt_document(project, path)
        except Exception as exc:
            return _json({"ok": False, "code": getattr(exc, "code", "new_project_failed"), "message": str(exc)})

    @Slot(str, result=str)
    def openProjectAt(self, raw: str) -> str:
        if self._preview_pipeline == "formal":
            blocked = self._formal_busy_json()
            if blocked is not None:
                return blocked
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress", "message": "wait for media probing to finish"})
        if self._export_proc is not None:
            return _json({"ok": False, "code": "export_in_progress", "message": "wait for export to finish or cancel it"})
        try:
            payload = json.loads(raw)
            path = Path(str(payload.get("path") or "")).expanduser().resolve()
            if not path.is_file():
                return _json({"ok": False, "code": "project_not_found", "message": f"project file does not exist: {path}"})
            project = Project.load(path, check_files=False)
            if not project.sequences:
                project, _ = create_sequence(project)
            elif project.active_sequence_id is None:
                project.active_sequence_id = project.sequences[0].id
                project.validate()
            return self._adopt_document(project, path)
        except Exception as exc:
            return _json({"ok": False, "code": "open_failed", "message": f"{type(exc).__name__}: {exc}"})

    @Slot(str, result=str)
    def saveProjectAsAt(self, raw: str) -> str:
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress", "message": "wait for media probing to finish"})
        if self._export_proc is not None:
            return _json({"ok": False, "code": "export_in_progress", "message": "wait for export to finish or cancel it"})
        if self._preview_pipeline == "formal" and self._formal_busy_code() is not None:
            if self._formal_closing:
                return _json({"ok": False, "code": "closing", "revision": self._revision})
            self._formal_deferred_save = {"kind": "save_as", "raw": raw}
            return _json({"ok": True, "accepted": True, "deferred": True, "code": "save_deferred", "message": "Save As waits for the active preview transaction to commit", "revision": self._revision})
        try:
            payload = json.loads(raw)
            path = Path(str(payload.get("path") or "")).expanduser().resolve()
            if not str(path) or path.is_dir():
                raise ValueError("a project file path is required")
            candidate = deepcopy(self._project)
            old_base = self._project_path.parent if self._project_path else Path(self._base_dir or Path.cwd())
            candidate.media_assets = [asset if Path(asset.path).is_absolute() else replace(asset, path=str((old_base / asset.path).resolve())) for asset in candidate.media_assets]
            candidate.validate(check_files=True, base_dir=path.parent)
            path.parent.mkdir(parents=True, exist_ok=True)
            candidate.save(path)
            old_autosave = self._autosave_path()
            if old_autosave is not None and old_autosave.exists():
                old_autosave.unlink()
            target_autosave = Path(str(path) + ".autosave.json")
            if target_autosave.exists():
                target_autosave.unlink()
            self._pause_playback()
            self._project = candidate
            self._project_path = path
            self._base_dir = path.parent
            self._saved_json = candidate.to_json()
            self._autosave_timer.stop()
            self._autosave_status = "idle"
            self._save_error = None
            self._recovery_project = None
            self._thumbnail_cache_dir = thumbnail_cache_dir(path)
            self._pcm_adapter_context_changed("save_as")
            self._publish()
            return _json({"ok": True, "snapshot": self._snapshot})
        except Exception as exc:
            return _json({"ok": False, "code": "save_as_failed", "message": str(exc)})

    @Slot(result=str)
    def newProjectDialog(self) -> str:
        if self._preview_pipeline == "formal":
            blocked = self._formal_busy_json()
            if blocked is not None:
                return blocked
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress"})
        from PySide6.QtWidgets import QFileDialog
        start = str(self._project_path.parent if self._project_path else Path.cwd())
        path, _ = QFileDialog.getSaveFileName(self.parent(), "New MediaStudio project", str(Path(start) / "Untitled.project.json"), "MediaStudio project (*.json)")
        if not path:
            return _json({"ok": False, "code": "cancelled"})
        return self.newProjectAt(_json({"path": path}))

    @Slot(result=str)
    def openProjectDialog(self) -> str:
        if self._preview_pipeline == "formal":
            blocked = self._formal_busy_json()
            if blocked is not None:
                return blocked
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress"})
        from PySide6.QtWidgets import QFileDialog
        start = str(self._project_path.parent if self._project_path else Path.cwd())
        path, _ = QFileDialog.getOpenFileName(self.parent(), "Open MediaStudio project", start, "MediaStudio project (*.json)")
        if not path:
            return _json({"ok": False, "code": "cancelled"})
        return self.openProjectAt(_json({"path": path}))

    @Slot(result=str)
    def saveProjectAsDialog(self) -> str:
        if self._preview_pipeline == "formal":
            blocked = self._formal_busy_json()
            if blocked is not None:
                return blocked
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress"})
        from PySide6.QtWidgets import QFileDialog
        start = str(self._project_path.parent if self._project_path else Path.cwd())
        path, _ = QFileDialog.getSaveFileName(self.parent(), "Save MediaStudio project as", str(Path(start) / "Untitled.project.json"), "MediaStudio project (*.json)")
        if not path:
            return _json({"ok": False, "code": "cancelled"})
        return self.saveProjectAsAt(_json({"path": path}))

    @Slot(str, result=str)
    def createSequence(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
            if self._import_busy:
                return _json({"ok": False, "code": "import_in_progress"})
            payload = json.loads(raw)
            if payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision})
            self._pause_playback()
            candidate, sequence_id = create_sequence(self._project, payload.get("name"))
            if self._preview_pipeline == "formal":
                return self._formal_propose(kind="create_sequence", candidate=candidate, undo=[], redo=[], playhead_frame=0, target_sequence_id=sequence_id, extras={"sequence_id": sequence_id})
            if not self._commit_transaction(candidate, [], [], 0, sequence_id=sequence_id):
                return _json({"ok": False, "code": "preview_failed", "message": self.preview_error or "preview failed"})
            return _json({"ok": True, "changed": True, "revision": self._revision, "sequence_id": sequence_id, "snapshot": self._snapshot})
        except Exception as exc:
            return _json({"ok": False, "code": getattr(exc, "code", "sequence_failed"), "message": str(exc)})

    @Slot(str, result=str)
    def selectSequence(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
                if self._import_busy:
                    return _json({"ok": False, "code": "import_in_progress", "revision": self._revision})
            payload = json.loads(raw)
            if payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision})
            self._pause_playback()
            candidate, changed = activate_sequence(self._project, payload.get("sequence_id"))
            if not changed:
                return _json({"ok": True, "changed": False, "snapshot": self._snapshot})
            if self._preview_pipeline == "formal":
                return self._formal_propose(kind="select_sequence", candidate=candidate, undo=[], redo=[], playhead_frame=0, target_sequence_id=payload["sequence_id"], extras={"sequence_id": payload["sequence_id"]})
            if not self._commit_transaction(candidate, [], [], 0, sequence_id=payload["sequence_id"]):
                return _json({"ok": False, "code": "preview_failed", "message": self.preview_error or "preview failed"})
            return _json({"ok": True, "changed": True, "revision": self._revision, "snapshot": self._snapshot})
        except Exception as exc:
            return _json({"ok": False, "code": getattr(exc, "code", "sequence_failed"), "message": str(exc)})

    @Slot(str, result=str)
    def addTrack(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
            if self._import_busy:
                return _json({"ok": False, "code": "import_in_progress"})
            payload = json.loads(raw)
            if payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision})
            self._pause_playback()
            candidate, track_id = add_track(self._project, self._sequence_id, payload.get("kind"), payload.get("name"))
            if self._preview_pipeline == "formal":
                return self._formal_propose(kind="add_track", candidate=candidate, undo=[*self._undo_stack, deepcopy(self._project)][-100:], redo=[], playhead_frame=self._playhead_frame, extras={"track_id": track_id})
            if not self._commit_transaction(candidate, [*self._undo_stack, deepcopy(self._project)][-100:], [], self._playhead_frame):
                return _json({"ok": False, "code": "preview_failed", "message": self.preview_error or "preview failed"})
            return _json({"ok": True, "changed": True, "revision": self._revision, "track_id": track_id, "snapshot": self._snapshot})
        except Exception as exc:
            return _json({"ok": False, "code": getattr(exc, "code", "track_failed"), "message": str(exc)})

    @Slot(str, result=str)
    def removeTrack(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
            if self._import_busy:
                return _json({"ok": False, "code": "import_in_progress"})
            payload = json.loads(raw)
            if payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision})
            self._pause_playback()
            candidate = remove_track(self._project, self._sequence_id, payload.get("track_id"))
            if self._preview_pipeline == "formal":
                return self._formal_propose(kind="remove_track", candidate=candidate, undo=[*self._undo_stack, deepcopy(self._project)][-100:], redo=[], playhead_frame=min(self._playhead_frame, candidate.get_sequence(self._sequence_id).duration_frames))
            if not self._commit_transaction(candidate, [*self._undo_stack, deepcopy(self._project)][-100:], [], min(self._playhead_frame, candidate.get_sequence(self._sequence_id).duration_frames)):
                return _json({"ok": False, "code": "preview_failed", "message": self.preview_error or "preview failed"})
            return _json({"ok": True, "changed": True, "revision": self._revision, "snapshot": self._snapshot})
        except Exception as exc:
            return _json({"ok": False, "code": getattr(exc, "code", "track_failed"), "message": str(exc)})

    @Slot(str, result=str)
    def setTrackLocked(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
            if self._import_busy:
                return _json({"ok": False, "code": "import_in_progress"})
            payload = json.loads(raw)
            if not isinstance(payload, dict) or payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision})
            self._pause_playback()
            candidate, changed = set_track_locked(
                self._project, self._sequence_id, payload.get("track_id"), payload.get("locked"))
            if not changed:
                return _json({"ok": True, "changed": False, "revision": self._revision, "snapshot": self._snapshot})
            undo = [*self._undo_stack, deepcopy(self._project)][-100:]
            if self._preview_pipeline == "formal":
                return self._formal_propose(
                    kind="set_track_locked", candidate=candidate, undo=undo, redo=[],
                    playhead_frame=self._playhead_frame,
                    extras={"track_id": payload.get("track_id"), "locked": payload.get("locked")},
                )
            if not self._commit_transaction(candidate, undo, [], self._playhead_frame):
                return _json({"ok": False, "code": "preview_failed", "message": self.preview_error or "preview failed"})
            return _json({"ok": True, "changed": True, "revision": self._revision, "snapshot": self._snapshot})
        except Exception as exc:
            return _json({"ok": False, "code": getattr(exc, "code", "track_failed"),
                          "revision": self._revision, "message": str(exc)})

    @Slot(str, result=str)
    def setTrackEnabled(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
            if self._import_busy:
                return _json({"ok": False, "code": "import_in_progress"})
            payload = json.loads(raw)
            if not isinstance(payload, dict) or payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision})
            self._pause_playback()
            candidate, changed = set_track_enabled(
                self._project, self._sequence_id, payload.get("track_id"), payload.get("enabled"))
            if not changed:
                return _json({"ok": True, "changed": False, "revision": self._revision, "snapshot": self._snapshot})
            undo = [*self._undo_stack, deepcopy(self._project)][-100:]
            if self._preview_pipeline == "formal":
                return self._formal_propose(
                    kind="set_track_enabled", candidate=candidate, undo=undo, redo=[],
                    playhead_frame=self._playhead_frame,
                    extras={"track_id": payload.get("track_id"), "enabled": payload.get("enabled")},
                )
            if not self._commit_transaction(candidate, undo, [], self._playhead_frame):
                return _json({"ok": False, "code": "preview_failed", "message": self.preview_error or "preview failed"})
            return _json({"ok": True, "changed": True, "revision": self._revision, "snapshot": self._snapshot})
        except Exception as exc:
            return _json({"ok": False, "code": getattr(exc, "code", "track_failed"),
                          "revision": self._revision, "message": str(exc)})

    @Slot(result=str)
    def getExportStatus(self) -> str:
        return _json(dict(self._export_status))

    @Slot(result=str)
    def exportMp4Dialog(self) -> str:
        if self._export_proc is not None or self._import_busy:
            return _json({"ok": False, "code": "export_in_progress" if self._export_proc is not None else "import_in_progress"})
        from PySide6.QtWidgets import QFileDialog
        start = str(self._project_path.parent / "exports" if self._project_path else Path.cwd() / "exports")
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in self._project.name).strip("_") or "export"
        path, _ = QFileDialog.getSaveFileName(self.parent(), "Export MP4", str(Path(start) / f"{safe}.mp4"), "MPEG-4 video (*.mp4)")
        if not path:
            return _json({"ok": False, "code": "cancelled"})
        return self.exportMp4At(_json({"path": path}))

    @Slot(str, result=str)
    def exportMp4At(self, raw: str) -> str:
        if self._export_proc is not None or self._import_busy:
            return _json({"ok": False, "code": "export_in_progress" if self._export_proc is not None else "import_in_progress"})
        try:
            payload = json.loads(raw)
            if payload.get("base_revision") is not None and payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision})
            output = Path(str(payload.get("path") or "")).expanduser().resolve()
            if not str(output) or output.suffix.lower() != ".mp4" or output.is_dir():
                return _json({"ok": False, "code": "invalid_output_path", "message": "export requires a .mp4 file path"})
            base_dir = self._project_path.parent if self._project_path is not None else Path(self._base_dir or Path.cwd())
            self._project.validate(check_files=True, base_dir=base_dir)
            for asset in self._project.media_assets:
                source = Path(asset.path).expanduser()
                if not source.is_absolute():
                    source = base_dir / source
                if source.resolve() == output:
                    return _json({"ok": False, "code": "output_is_source", "message": "export target must not overwrite an imported source file"})
            sequence = self._project.get_sequence(self._sequence_id)
            if sequence.duration_frames <= 0:
                return _json({"ok": False, "code": "empty_timeline", "message": "add at least one Clip before exporting"})
            self._pause_playback()
            tempdir = tempfile.TemporaryDirectory(prefix="mediastudio-export-")
            temp = Path(tempdir.name)
            snapshot = temp / "snapshot.json"
            status_file = temp / "status.json"
            snapshot.write_text(self._project.to_json(), encoding="utf-8")
            env = os.environ.copy()
            source_root = str(Path(__file__).resolve().parents[2])
            env["PYTHONPATH"] = os.pathsep.join([source_root, sysconfig.get_path("purelib")] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
            worker_python = getattr(sys, "_base_executable", sys.executable)
            command = [worker_python, "-m", "mediastudio.export_worker", "--snapshot", str(snapshot), "--base-dir", str(base_dir), "--sequence-id", self._sequence_id, "--output", str(output), "--status", str(status_file)]
            self._export_proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
            self._export_status_file = status_file
            self._export_output = output
            self._export_tempdir = tempdir
            self._export_cancel_requested = False
            self._export_started = time.perf_counter()
            self._export_last_emit = self._export_started
            self._export_status = {"state": "running", "stage": "preparing", "output_path": str(output), "output_name": output.name, "total_frames": sequence.duration_frames, "has_audio": any(t.kind.value == "audio" and t.enabled and t.clips for t in sequence.tracks), "elapsed_seconds": 0.0, "progress": None}
            self._export_poll_timer.start()
            self.exportChanged.emit(_json(self._export_status))
            return _json({"ok": True, "status": self._export_status})
        except Exception as exc:
            if self._export_tempdir is not None:
                self._export_tempdir.cleanup()
                self._export_tempdir = None
            self._export_proc = None
            self._export_status = {"state": "failed", "stage": "failed", "code": getattr(exc, "code", "export_failed"), "message": str(exc), "elapsed_seconds": 0.0, "items": []}
            self.exportChanged.emit(_json(self._export_status))
            return _json({"ok": False, "code": self._export_status["code"], "message": str(exc), "status": self._export_status})

    @Slot(result=str)
    def cancelExport(self) -> str:
        proc = self._export_proc
        if proc is None or proc.poll() is not None:
            return _json({"ok": False, "code": "no_active_export"})
        self._export_cancel_requested = True
        self._export_status["state"] = "cancelling"
        self.exportChanged.emit(_json(self._export_status))
        self._terminate_process_tree(proc)
        return _json({"ok": True, "state": "cancelling"})

    def _poll_export(self) -> None:
        proc = self._export_proc
        if proc is None:
            self._export_poll_timer.stop()
            return
        elapsed = time.perf_counter() - self._export_started
        status_file = self._export_status_file
        changed = False
        if status_file is not None and status_file.is_file():
            try:
                worker = json.loads(status_file.read_text(encoding="utf-8"))
                stage = worker.get("stage")
                if stage in ("compiling", "rendering", "done", "failed"):
                    if self._export_status.get("stage") != stage:
                        changed = True
                        self._export_status["stage"] = stage
                    for key in ("has_audio", "total_frames", "return_code", "size_bytes"):
                        if key in worker and self._export_status.get(key) != worker[key]:
                            self._export_status[key] = worker[key]
                            changed = True
                    if stage == "failed":
                        self._export_status["worker_message"] = worker.get("message")
            except Exception:
                pass
        returncode = proc.poll()
        if returncode is None:
            self._export_status["elapsed_seconds"] = round(elapsed, 2)
            if changed or elapsed - self._export_last_emit >= 0.25:
                self._export_last_emit = time.perf_counter()
                self.exportChanged.emit(_json(self._export_status))
            return
        self._export_poll_timer.stop()
        worker = {}
        if status_file is not None and status_file.is_file():
            try:
                worker = json.loads(status_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        cancelled = self._export_cancel_requested
        output = self._export_output
        self._export_status["elapsed_seconds"] = round(elapsed, 2)
        self._export_status["return_code"] = returncode
        if cancelled:
            self._export_status.update({"state": "cancelled", "stage": "cancelled", "message": "Export cancelled. Existing target files were not replaced."})
        elif returncode == 0 and worker.get("stage") == "done" and output is not None and output.is_file() and output.stat().st_size > 0:
            self._export_status.update({"state": "done", "stage": "done", "output_path": str(output), "output_name": output.name, "size_bytes": output.stat().st_size, "has_audio": worker.get("has_audio", self._export_status.get("has_audio")), "progress": 100})
            self._export_status.pop("message", None)
        else:
            self._export_status.update({"state": "failed", "stage": "failed", "code": "export_failed", "message": worker.get("message") or f"MLT export worker exited with code {returncode}"})
        if output is not None:
            for partial in output.parent.glob(f".{output.stem}.*.partial.mp4"):
                try:
                    partial.unlink()
                except OSError:
                    pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        if self._export_tempdir is not None:
            self._export_tempdir.cleanup()
            self._export_tempdir = None
        self._export_proc = None
        self._export_status_file = None
        self._export_output = None
        self.exportChanged.emit(_json(self._export_status))

    @Slot(str, result=str)
    def saveProject(self, raw: str = "") -> str:
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress", "message": "wait for media probing to finish", "snapshot": self._snapshot})
        if self._preview_pipeline == "formal" and self._formal_busy_code() is not None:
            if self._formal_closing:
                return _json({"ok": False, "code": "closing", "revision": self._revision, "snapshot": self._snapshot})
            self._formal_deferred_save = {"kind": "save", "raw": raw}
            return _json({"ok": True, "accepted": True, "deferred": True, "code": "save_deferred", "message": "save waits for the active preview transaction to reach a committed state", "revision": self._revision, "snapshot": self._snapshot})
        if self._project_path is None:
            return _json({"ok": False, "code": "no_project_path", "message": "project has no file path", "snapshot": self._snapshot})
        try:
            self._project.validate(check_files=True, base_dir=self._project_path.parent)
            self._project.save(self._project_path)
            self._saved_json = self._project.to_json()
            autosave = self._autosave_path()
            if autosave is not None and autosave.exists():
                autosave.unlink()
            self._recovery_project = None
            self._save_error = None
            self._autosave_timer.stop()
            self._autosave_status = "idle"
        except Exception as exc:
            self._save_error = f"Save failed: {type(exc).__name__}: {exc}"
            self._autosave_status = "failed"
            self._snapshot = self._make_snapshot(self._project, self._playhead_frame, self._revision)
            self.snapshotChanged.emit(_json(self._snapshot))
            return _json({"ok": False, "code": "save_failed", "message": self._save_error, "snapshot": self._snapshot})
        self._snapshot = self._make_snapshot(self._project, self._playhead_frame, self._revision)
        self.snapshotChanged.emit(_json(self._snapshot))
        return _json({"ok": True, "snapshot": self._snapshot})

    @Slot(str, result=str)
    def recoverAutosave(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
            if self._import_busy:
                return _json({"ok": False, "code": "import_in_progress", "message": "wait for media probing to finish", "revision": self._revision})
            payload = json.loads(raw)
            if payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "message": "recovery base_revision is stale", "revision": self._revision})
            if self._recovery_project is None:
                return _json({"ok": False, "code": "no_recovery", "message": "no autosave recovery is available", "revision": self._revision})
            candidate = deepcopy(self._recovery_project)
            candidate.validate()
            if self._preview_pipeline == "formal":
                return self._formal_propose(kind="recover_autosave", candidate=candidate, undo=[*self._undo_stack, deepcopy(self._project)][-100:], redo=[], playhead_frame=self._playhead_frame, clear_recovery=True)
            if not self._commit_transaction(candidate, [*self._undo_stack, deepcopy(self._project)][-100:], [], self._playhead_frame):
                return _json({"ok": False, "code": "preview_failed", "message": self.preview_error or "preview failed", "revision": self._revision})
            self._recovery_project = None
            self._publish()
            return _json({"ok": True, "snapshot": self._snapshot})
        except Exception as exc:
            return _json({"ok": False, "code": "recovery_failed", "message": str(exc), "revision": self._revision})

    @Slot(str, result=str)
    def discardRecovery(self, raw: str = "") -> str:
        if self._preview_pipeline == "formal":
            blocked = self._formal_busy_json()
            if blocked is not None:
                return blocked
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress", "message": "wait for media probing to finish", "snapshot": self._snapshot})
        self._recovery_project = None
        autosave = self._autosave_path()
        try:
            if autosave is not None and autosave.exists():
                autosave.unlink()
            self._save_error = None
        except Exception as exc:
            self._save_error = f"Could not remove autosave: {exc}"
        self._snapshot = self._make_snapshot(self._project, self._playhead_frame, self._revision)
        self.snapshotChanged.emit(_json(self._snapshot))
        return _json({"ok": self._save_error is None, "snapshot": self._snapshot})

    @Slot(result=str)
    def getSnapshot(self) -> str:
        return _json(self._snapshot)

    @Slot(result=str)
    def getPreview(self) -> str:
        if self._preview is None:
            return _json({"frame": None, "data_url": "", "width": 0, "height": 0})
        return _json(self._preview)

    @Slot(result=str)
    def getAudioMonitorStatus(self) -> str:
        return _json(dict(self._monitor_status))

    def _monitor_emit(self) -> None:
        self.audioMonitorChanged.emit(_json(dict(self._monitor_status)))

    def _monitor_key(self) -> str:
        raw = _json({"version": 1, "sequence_id": self._sequence_id, "project": self._project.to_json()})
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]

    def _monitor_has_audio(self) -> bool:
        sequence = self._project.get_sequence(self._sequence_id)
        return any(track.kind.value == "audio" and track.enabled and track.clips for track in sequence.tracks)

    def _monitor_cache_path(self, key: str) -> Path:
        return self._monitor_cache_dir / f"{key}.wav"

    def _monitor_status_set(self, state: str, **extra: Any) -> None:
        self._monitor_status = {"state": state, "backend": "ffplay", "message": None, **extra}
        self._monitor_emit()

    def _stop_audio_proc(self, *, emit: bool = False) -> None:
        proc = self._monitor_proc
        self._monitor_proc = None
        self._monitor_proc_key = None
        self._monitor_proc_frame = None
        self._monitor_proc_started_at = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if emit and self._monitor_status.get("state") in ("playing", "paused"):
            self._monitor_status_set("ready" if self._monitor_ready_key == self._monitor_key() else "idle")

    def _cancel_monitor_generation(self) -> None:
        proc = self._monitor_gen_proc
        output = self._monitor_gen_output
        self._monitor_gen_proc = None
        if proc is not None and proc.poll() is None:
            self._terminate_process_tree(proc)
        if output is not None:
            for partial in output.parent.glob(f".{output.stem}.*.partial.wav"):
                try:
                    partial.unlink()
                except OSError:
                    pass
        if self._monitor_gen_tempdir is not None:
            try:
                self._monitor_gen_tempdir.cleanup()
            except Exception:
                pass
        self._monitor_gen_tempdir = None
        self._monitor_gen_status = None
        self._monitor_gen_key = None
        self._monitor_gen_output = None
        self._monitor_gen_stderr = None

    def _terminate_process_tree(self, proc: subprocess.Popen[bytes], timeout: float = 5.0) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                proc.terminate()
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _invalidate_audio_monitor(self) -> None:
        self._stop_audio_proc()
        self._cancel_monitor_generation()
        self._monitor_pending_play = False
        self._monitor_ready_key = None
        self._monitor_status = {"state": "idle", "backend": "ffplay", "message": None}
        self._monitor_emit()

    def _start_audio_proc(self, frame: int, key: str) -> bool:
        exe = shutil.which("ffplay")
        if exe is None:
            self._monitor_status_set("unavailable", message="ffplay is not on PATH; video plays silently")
            return False
        path = self._monitor_cache_path(key)
        if not path.is_file() or path.stat().st_size <= 44:
            self._monitor_status_set("error", message="prepared mixed WAV is missing")
            return False
        self._stop_audio_proc()
        sequence = self._project.get_sequence(self._sequence_id)
        offset = max(0, frame) * sequence.frame_rate.den / sequence.frame_rate.num
        command = [exe, "-nodisp", "-autoexit", "-loglevel", "error", "-ss", f"{offset:.6f}", "-i", str(path)]
        try:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as exc:
            self._monitor_status_set("unavailable", message=f"ffplay could not start: {exc}")
            return False
        self._monitor_proc = proc
        self._monitor_proc_key = key
        self._monitor_proc_frame = frame
        self._monitor_proc_started_at = time.perf_counter()
        self._monitor_status = {"state": "playing", "backend": "ffplay", "message": None, "audio_offset_seconds": round(offset, 4), "wav_path": str(path)}
        self._monitor_emit()
        if not self._monitor_poll_timer.isActive():
            self._monitor_poll_timer.start()
        return True

    def _prepare_audio_monitor(self) -> str:
        if not self._monitor_has_audio():
            self._monitor_status_set("silent", message="no enabled audio-track clips")
            return "no_audio"
        if shutil.which("ffplay") is None:
            self._monitor_status_set("unavailable", message="ffplay is not on PATH; video plays silently")
            return "unavailable"
        key = self._monitor_key()
        path = self._monitor_cache_path(key)
        if path.is_file() and path.stat().st_size > 44:
            self._monitor_ready_key = key
            return "ready"
        if self._monitor_gen_proc is not None and self._monitor_gen_proc.poll() is None and self._monitor_gen_key == key:
            self._monitor_pending_play = True
            return "preparing"
        self._cancel_monitor_generation()
        self._monitor_cache_dir.mkdir(parents=True, exist_ok=True)
        tempdir = tempfile.TemporaryDirectory(prefix="mediastudio-monitor-")
        temp = Path(tempdir.name)
        snapshot = temp / "snapshot.json"; status_file = temp / "status.json"
        stderr_file = temp / "worker.stderr.log"
        snapshot.write_text(self._project.to_json(), encoding="utf-8")
        env = os.environ.copy(); source_root = str(Path(__file__).resolve().parents[2])
        env["PYTHONPATH"] = os.pathsep.join([source_root, sysconfig.get_path("purelib")] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
        worker_python = getattr(sys, "_base_executable", sys.executable)
        command = [worker_python, "-m", "mediastudio.monitor_worker", "--snapshot", str(snapshot), "--base-dir", str(self._project_path.parent if self._project_path is not None else Path(self._base_dir or Path.cwd())), "--sequence-id", self._sequence_id, "--output", str(path), "--status", str(status_file)]
        try:
            with open(stderr_file, "wb") as error_stream:
                self._monitor_gen_proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=error_stream, env=env)
        except Exception as exc:
            tempdir.cleanup()
            self._monitor_status_set("error", message=f"audio mixdown worker could not start: {exc}")
            return "unavailable"
        self._monitor_gen_status = status_file; self._monitor_gen_tempdir = tempdir
        self._monitor_gen_key = key; self._monitor_gen_output = path
        self._monitor_gen_stderr = stderr_file
        self._monitor_pending_play = True
        self._monitor_status_set("preparing", message="building mixed PCM audio for monitor")
        if not self._monitor_poll_timer.isActive():
            self._monitor_poll_timer.start()
        return "preparing"

    def _begin_video_playback(self) -> None:
        self._playback_state = "playing"
        rate = self._playback_payload()
        now = time.perf_counter()
        self._playback_started_at = now
        self._due = now + rate["fps_den"] / rate["fps_num"]
        if self._preview_pipeline == "formal":
            c = self._preview_coordinator
            if c is not None:
                c.advance_epoch("play")
                self._emit_formal_context()
                self._formal_request_preview()
        self._playback_timer.start()
        self._emit_playback()

    def _poll_audio_monitor(self) -> None:
        gen = self._monitor_gen_proc
        if gen is not None:
            status = {}
            if self._monitor_gen_status is not None and self._monitor_gen_status.is_file():
                try:
                    status = json.loads(self._monitor_gen_status.read_text(encoding="utf-8"))
                except Exception:
                    status = {}
            if self._monitor_status.get("state") == "preparing" and status.get("stage") == "rendering":
                self._monitor_status["stage"] = "rendering"; self._monitor_emit()
            rc = gen.poll()
            if rc is not None:
                key = self._monitor_gen_key; output = self._monitor_gen_output
                stderr_detail = ""
                if self._monitor_gen_stderr is not None and self._monitor_gen_stderr.is_file():
                    try:
                        stderr_detail = self._monitor_gen_stderr.read_text(encoding="utf-8", errors="replace").strip()[-1200:]
                    except OSError:
                        stderr_detail = ""
                self._cancel_monitor_generation()
                if key == self._monitor_key():
                    if rc == 0 and status.get("stage") == "done" and output is not None and output.is_file():
                        self._monitor_ready_key = key
                        if self._monitor_pending_play and self._playback_state != "playing":
                            self._monitor_pending_play = False
                            self._monitor_status_set("ready", duration_seconds=status.get("duration_seconds"), wav_path=str(output))
                            self._start_audio_proc(self._playhead_frame, key)
                            self._begin_video_playback()
                        else:
                            self._monitor_status_set("ready", duration_seconds=status.get("duration_seconds"), wav_path=str(output))
                    elif rc == 0 and status.get("stage") == "silent":
                        pending_play = self._monitor_pending_play
                        self._monitor_pending_play = False
                        self._monitor_status_set("silent", message=status.get("reason"))
                        if pending_play and self._playback_state != "playing":
                            self._begin_video_playback()
                    else:
                        pending_play = self._monitor_pending_play
                        self._monitor_pending_play = False
                        message = status.get("message") or f"audio mixdown worker exited with {rc}"
                        if stderr_detail:
                            message += f" | stderr: {stderr_detail}"
                        self._monitor_status_set("error", message=message)
                        if pending_play and self._playback_state != "playing":
                            self._begin_video_playback()
        proc = self._monitor_proc
        if proc is not None and proc.poll() is not None:
            rc = proc.returncode; key = self._monitor_proc_key
            self._monitor_proc = None
            if rc != 0:
                detail = ""
                try:
                    detail = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()[:400] if proc.stderr is not None else ""
                except Exception:
                    pass
                self._monitor_status_set("unavailable", message=detail or f"ffplay exited with code {rc}; no audio output device?")
            elif self._playback_state == "playing" and self._playhead_frame < self._project.get_sequence(self._sequence_id).duration_frames - 1:
                self._monitor_status_set("ready", message="audio device output ended")
            else:
                self._monitor_status_set("ready")
        if self._monitor_gen_proc is None and self._monitor_proc is None and not self._monitor_pending_play:
            self._monitor_poll_timer.stop()

    def _playback_payload(self) -> dict[str, Any]:
        sequence = self._project.get_sequence(self._sequence_id)
        return {"state": self._playback_state, "frame": self._playhead_frame, "total_frames": sequence.duration_frames, "fps_num": sequence.frame_rate.num, "fps_den": sequence.frame_rate.den, "revision": self._revision}

    def _emit_playback(self) -> None:
        self.playbackChanged.emit(_json(self._playback_payload()))

    @Slot(result=str)
    def getPlayback(self) -> str:
        return _json(self._playback_payload())

    def _pause_playback(self) -> None:
        adapter = self._pcm_host_adapter
        if adapter is not None:
            adapter.pause("pause")
            self._pcm_adapter_pending = None
            self._pcm_adapter_active = None
            self._pcm_deferred_resume = False
            self._pcm_last_event = {"kind": "cancelled", "reason": "pause"}
            self._emit_pcm_audio()
        elif self._pcm_controller is not None:
            self._pcm_controller.cancel("pause")
            self._pcm_deferred_resume = False
            self._pcm_last_event = {"kind": "cancelled", "reason": "pause"}
            self._emit_pcm_audio()
        self._monitor_pending_play = False
        was_playing = self._playback_state == "playing"
        if was_playing:
            self._playback_timer.stop()
            self._playback_state = "paused"
            self._emit_playback()
        if self._preview_pipeline == "formal" and was_playing:
            c = self._preview_coordinator
            if c is not None and c.worker_available:
                c.advance_epoch("pause")
                self._emit_formal_context()
                total = self._project.get_sequence(self._sequence_id).duration_frames
                if total > 0 and c.has_active_session:
                    c.request_frame(min(self._playhead_frame, total - 1))
        self._stop_audio_proc(emit=True)

    def _show_playback_frame(self, frame: int) -> None:
        self._playhead_frame = frame
        self._snapshot = self._make_snapshot(self._project, frame, self._revision)
        payload = self._render_payload(frame)
        if payload is not None:
            self._preview = payload
            self.previewChanged.emit(_json(payload))
        self._emit_playback()

    def _playback_tick(self) -> None:
        if self._preview_pipeline == "formal":
            self._formal_playback_tick()
            return
        if self._playback_state != "playing":
            return
        now = time.perf_counter()
        if now < self._due:
            return
        sequence = self._project.get_sequence(self._sequence_id)
        total = sequence.duration_frames
        period = self._playback_payload()["fps_den"] / self._playback_payload()["fps_num"]
        steps = max(1, int((now - self._due) / period) + 1)
        frame = min(total - 1, self._playhead_frame + steps)
        self._due += steps * period
        self._show_playback_frame(frame)
        if frame >= total - 1:
            self._playback_timer.stop()
            self._playback_state = "paused"
            self._emit_playback()
            self._stop_audio_proc(emit=True)

    @Slot(str, result=str)
    def playbackCommand(self, raw: str) -> str:
        if self._preview_pipeline == "formal":
            return self._formal_playback_command(raw)
        try:
            payload = json.loads(raw) if raw else {}
            action = payload.get("action", "toggle")
            total = self._project.get_sequence(self._sequence_id).duration_frames
            if action == "toggle":
                if self._pcm_host_adapter is not None and self._pcm_adapter_pending is not None:
                    action = "pause"
                else:
                    action = "pause" if self._playback_state == "playing" else "play"
            if action == "pause":
                self._pause_playback()
                return _json({"ok": True, "playback": self._playback_payload()})
            if action == "play":
                if self._playback_state == "playing":
                    return _json({"ok": True, "playback": self._playback_payload()})
                context_blocked = self._pcm_adapter_context_unavailable_json()
                if context_blocked is not None:
                    return context_blocked
                if self._session is None or total <= 0:
                    return _json({"ok": False, "code": "no_preview", "message": "canonical preview is unavailable"})
                if self._playhead_frame >= total - 1:
                    self._show_playback_frame(0)
                if self._pcm_host_adapter is not None:
                    request = self._pcm_adapter_request("play", self._playhead_frame)
                    return _json({"ok": True, "playback": self._playback_payload(),
                                  "audio_pending": True, "audio": self._pcm_host_adapter.snapshot(),
                                  "intent_generation": request.intent_generation,
                                  "context_generation": request.context_generation})
                audio_result = self._prepare_audio_monitor()
                if audio_result == "preparing":
                    return _json({"ok": True, "playback": self._playback_payload(), "audio_pending": True, "audio": self._monitor_status})
                if audio_result == "ready":
                    self._start_audio_proc(self._playhead_frame, self._monitor_key())
                self._monitor_pending_play = False
                self._begin_video_playback()
                return _json({"ok": True, "playback": self._playback_payload(), "audio": self._monitor_status})
            if action == "seek":
                frame = payload.get("frame")
                if not isinstance(frame, int) or isinstance(frame, bool):
                    raise ValueError("frame must be an integer")
                frame = max(0, min(total, frame))
                if self._pcm_host_adapter is not None:
                    return self._pcm_adapter_legacy_seek_action(frame, total)
                if self._playhead_frame != frame:
                    if self._playback_state == "playing" and frame >= total:
                        self._pause_playback()
                    self._show_playback_frame(min(frame, max(0, total - 1)))
                    self._playhead_frame = frame
                    self._snapshot["playhead_frame"] = frame
                    self._emit_playback()
                if self._playback_state == "playing":
                    rate = self._playback_payload()
                    self._due = time.perf_counter() + rate["fps_den"] / rate["fps_num"]
                    key = self._monitor_key()
                    if self._monitor_ready_key == key or self._monitor_cache_path(key).is_file():
                        self._start_audio_proc(self._playhead_frame, key)
                return _json({"ok": True, "playback": self._playback_payload()})
            return _json({"ok": False, "code": "invalid_action", "message": f"unknown playback action {action!r}"})
        except Exception as exc:
            return _json({"ok": False, "code": "playback_failed", "message": str(exc)})

    @Slot(str, result=str)
    def getAssetThumbnail(self, raw: str) -> str:
        try:
            payload = json.loads(raw)
            asset_id = payload.get("asset_id") if isinstance(payload, dict) else None
            asset = next((a for a in self._project.media_assets if a.id == asset_id), None)
            if asset is None:
                return _json({"asset_id": asset_id, "status": "missing_asset"})
            cached = thumbnail_path(asset, self._thumbnail_cache_dir)
            if cached.is_file() and cached.stat().st_size > 0:
                return _json({"asset_id": asset.id, "status": "ready", "data_url": thumbnail_data_url(cached), "cached": True})
            if asset.id not in self._thumbnail_pending:
                self._thumbnail_pending.add(asset.id)
                self._thumbnail_queue.put((asset.id, deepcopy(asset)))
                if self._thumbnail_thread is None or not self._thumbnail_thread.is_alive():
                    self._thumbnail_thread = threading.Thread(target=self._thumbnail_worker, name="MediaStudio-Thumbnails", daemon=True)
                    self._thumbnail_thread.start()
                if not self._thumbnail_poll_timer.isActive():
                    self._thumbnail_poll_timer.start()
            return _json({"asset_id": asset.id, "status": "pending"})
        except Exception as exc:
            return _json({"asset_id": None, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})

    def _thumbnail_worker(self) -> None:
        while True:
            task = self._thumbnail_queue.get()
            if task is None:
                return
            asset_id, asset = task
            try:
                path = generate_thumbnail(asset, self._thumbnail_cache_dir)
                self._thumbnail_results.put(("done", (asset_id, str(path), None)))
            except Exception as exc:
                code = getattr(exc, "code", "thumbnail_failed")
                self._thumbnail_results.put(("failed", (asset_id, None, f"{code}: {exc}")))

    def _poll_thumbnails(self) -> None:
        while True:
            try:
                kind, payload = self._thumbnail_results.get_nowait()
            except queue.Empty:
                break
            asset_id, path, error = payload
            self._thumbnail_pending.discard(asset_id)
            if kind == "done" and path:
                try:
                    data = thumbnail_data_url(Path(path))
                    self.thumbnailChanged.emit(_json({"asset_id": asset_id, "status": "ready", "data_url": data, "cached": False}))
                    continue
                except Exception as exc:
                    error = str(exc)
            self.thumbnailChanged.emit(_json({"asset_id": asset_id, "status": "failed", "error": error or "thumbnail failed"}))
        if not self._thumbnail_pending:
            self._thumbnail_poll_timer.stop()

    @Slot(str, result=str)
    def removeMediaAsset(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json() or self._formal_unavailable_json()
                if blocked is not None:
                    return blocked
            if self._import_busy:
                return _json({"ok": False, "code": "import_in_progress", "message": "wait for media probing to finish", "revision": self._revision})
            payload = json.loads(raw)
            if payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision, "message": "command base_revision does not match authoritative revision"})
            asset_id = payload.get("asset_id")
            if not isinstance(asset_id, str):
                raise MediaLibraryError("invalid_command", "asset_id must be a string")
            self._pause_playback()
            candidate, changed = remove_media_asset(self._project, asset_id)
            if not changed:
                return _json({"ok": True, "changed": False, "snapshot": self._snapshot})
            if self._preview_pipeline == "formal":
                return self._formal_propose(kind="remove_media", candidate=candidate, undo=[*self._undo_stack, deepcopy(self._project)][-100:], redo=[], playhead_frame=self._playhead_frame)
            if not self._commit_transaction(candidate, [*self._undo_stack, deepcopy(self._project)][-100:], [], self._playhead_frame):
                return _json({"ok": False, "code": "preview_failed", "message": self.preview_error or "preview failed", "revision": self._revision})
            return _json({"ok": True, "changed": True, "revision": self._revision, "snapshot": self._snapshot})
        except MediaLibraryError as exc:
            return _json({"ok": False, "code": exc.code, "message": str(exc), "revision": self._revision})
        except Exception as exc:
            return _json({"ok": False, "code": "library_failed", "message": str(exc), "revision": self._revision})

    @Slot(str, result=str)
    def relinkMediaAssetDialog(self, raw: str) -> str:
        if self._preview_pipeline == "formal":
            blocked = self._formal_busy_json()
            if blocked is not None:
                return blocked
        if self._import_busy or self._export_proc is not None:
            return _json({"ok": False, "code": "import_in_progress" if self._import_busy else "export_in_progress"})
        try:
            payload = json.loads(raw)
            asset_id = payload.get("asset_id") if isinstance(payload, dict) else None
            asset = next((a for a in self._project.media_assets if a.id == asset_id), None)
            if asset is None:
                return _json({"ok": False, "code": "asset_not_found", "message": "unknown media asset"})
            from PySide6.QtWidgets import QFileDialog
            base = self._project_path.parent if self._project_path is not None else Path(self._base_dir or Path.cwd())
            old = resolve_asset_path(asset, base)
            path, _ = QFileDialog.getOpenFileName(self.parent(), f"Locate media for {asset.name}", str(old.parent), "Video files (*.mp4 *.mov *.mkv *.avi *.m4v *.webm);;All files (*.*)")
            if not path:
                return _json({"ok": False, "code": "cancelled"})
            return self.relinkMediaAssetAt(_json({"asset_id": asset_id, "new_path": path, "base_revision": payload.get("base_revision")}))
        except Exception as exc:
            return _json({"ok": False, "code": "relink_failed", "message": str(exc)})

    @Slot(str, result=str)
    def relinkMediaAssetAt(self, raw: str) -> str:
        try:
            if self._preview_pipeline == "formal":
                blocked = self._formal_busy_json()
                if blocked is not None:
                    return blocked
            if self._import_busy or self._export_proc is not None:
                return _json({"ok": False, "code": "import_in_progress" if self._import_busy else "export_in_progress"})
            payload = json.loads(raw)
            if payload.get("base_revision") is not None and payload.get("base_revision") != self._revision:
                return _json({"ok": False, "code": "stale_revision", "revision": self._revision})
            self._pause_playback()
            candidate, updated = relink_media_asset(self._project, payload.get("asset_id"), payload.get("new_path"), probe_media)
            # Relink is a repair operation, not a creative history step: old snapshots may still reference missing media.
            if self._preview_pipeline == "formal":
                return self._formal_propose(kind="relink_media", candidate=candidate, undo=[], redo=[], playhead_frame=self._playhead_frame, allow_preview_failure=True, extras={"asset": updated.to_dict()})
            if not self._commit_transaction(candidate, [], [], self._playhead_frame, allow_preview_failure=True):
                return _json({"ok": False, "code": "relink_failed", "message": self.preview_error or "could not commit relink"})
            return _json({"ok": True, "changed": True, "asset": updated.to_dict(), "revision": self._revision, "snapshot": self._snapshot, "preview_error": self.preview_error})
        except MediaLibraryError as exc:
            return _json({"ok": False, "code": exc.code, "message": str(exc), "revision": self._revision})
        except Exception as exc:
            return _json({"ok": False, "code": "relink_failed", "message": str(exc), "revision": self._revision})

    @Slot(str, result=str)
    def revealMediaAsset(self, raw: str) -> str:
        try:
            payload = json.loads(raw)
            asset_id = payload.get("asset_id") if isinstance(payload, dict) else None
            asset = next((a for a in self._project.media_assets if a.id == asset_id), None)
            if asset is None:
                return _json({"ok": False, "code": "asset_not_found", "message": "unknown media asset"})
            path = Path(asset.path).expanduser().resolve()
            if not path.is_file():
                return _json({"ok": False, "code": "missing_file", "message": f"source file is missing: {path}"})
            if os.name == "nt":
                subprocess.Popen(["explorer", "/select,", str(path)])
            else:
                from PySide6.QtCore import QUrl
                from PySide6.QtGui import QDesktopServices
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
            return _json({"ok": True, "path": str(path)})
        except Exception as exc:
            return _json({"ok": False, "code": "reveal_failed", "message": str(exc)})

    def _emit_import(self) -> None:
        self.mediaImportChanged.emit(_json(dict(self._import_status)))

    @Slot(result=str)
    def getMediaImportStatus(self) -> str:
        return _json(self._import_status)

    @Slot(result=str)
    def chooseMediaFiles(self) -> str:
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress", "state": "probing"})
        from PySide6.QtWidgets import QFileDialog
        start = str(self._project_path.parent if self._project_path else Path.cwd())
        files, _ = QFileDialog.getOpenFileNames(
            self.parent(), "Import media into MediaStudio", start,
            "Video files (*.mp4 *.mov *.mkv *.avi *.m4v *.webm);;All files (*.*)",
        )
        if not files:
            return _json({"ok": False, "code": "cancelled", "state": self._import_status.get("state", "idle")})
        return self.importFiles(_json({"paths": files}))

    @Slot(str, result=str)
    def importFiles(self, raw: str) -> str:
        if self._import_busy:
            return _json({"ok": False, "code": "import_in_progress", "state": "probing"})
        try:
            payload = json.loads(raw)
            paths = payload.get("paths") if isinstance(payload, dict) else None
            if not isinstance(paths, list) or not paths or len(paths) > 200 or any(not isinstance(p, str) or not p.strip() for p in paths):
                raise ValueError("paths must be a non-empty list of at most 200 strings")
        except Exception as exc:
            return _json({"ok": False, "code": "invalid_command", "message": str(exc)})
        if self._import_thread is not None and self._import_thread.is_alive():
            return _json({"ok": False, "code": "import_in_progress", "state": "probing"})
        self._import_busy = True
        self._import_items = []
        self._import_total = len(paths)
        self._import_queue = queue.Queue()
        self._import_status = {"state": "probing", "completed": 0, "total": len(paths), "items": []}
        thread = threading.Thread(target=self._import_worker, args=(paths, self._import_path_base()), name="MediaStudio-Import", daemon=True)
        self._import_thread = thread
        self._import_poll_timer.start()
        self._emit_import()
        thread.start()
        return _json({"ok": True, "state": "probing", "total": len(paths), "status": self._import_status})

    def _import_path_base(self) -> Path:
        return self._project_path.parent if self._project_path else Path.cwd()

    def _import_worker(self, paths: list[str], base_dir: Path) -> None:
        """Runs on MediaStudio-Import thread: only subprocess/MLT probing + local copy."""
        working = deepcopy(self._project)
        items: list[dict[str, Any]] = []
        try:
            for index, supplied in enumerate(paths):
                raw_path = Path(supplied).expanduser()
                resolved = raw_path if raw_path.is_absolute() else base_dir / raw_path
                try:
                    report = import_media(working, [resolved], probe_media, base_dir=base_dir)
                    working = report.project
                    item = report.items[0].to_dict()
                except Exception as exc:
                    item = {"source_path": str(resolved), "status": "rejected", "ok": False, "code": "internal_import_error", "message": f"{type(exc).__name__}: {exc}", "asset_id": None, "probe": None}
                items.append(item)
                self._import_queue.put(("progress", (index + 1, item)))
            self._import_queue.put(("done", (working, items)))
        except Exception as exc:
            self._import_queue.put(("failed", f"{type(exc).__name__}: {exc}"))

    def _poll_import(self) -> None:
        while True:
            try:
                kind, payload = self._import_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                completed, item = payload
                self._import_items.append(item)
                self._import_status = {"state": "probing", "completed": completed, "total": self._import_total, "items": list(self._import_items)}
                self._emit_import()
            elif kind == "failed":
                self._import_poll_timer.stop()
                self._import_busy = False
                self._import_thread = None
                self._import_status = {"state": "failed", "completed": len(self._import_items), "total": self._import_total, "items": list(self._import_items), "code": "import_worker_failed", "message": payload}
                self._emit_import()
            elif kind == "done":
                working, items = payload
                self._import_poll_timer.stop()
                self._import_items = items
                adopted = False
                failure: str | None = None
                if working.to_json() != self._project.to_json():
                    self._pause_playback()
                    undo = [*self._undo_stack, deepcopy(self._project)]
                    if len(undo) > 100:
                        undo = undo[-100:]
                    counts = {key: sum(1 for item in items if item.get("status") == key) for key in ("imported", "duplicate", "rejected")}
                    if self._preview_pipeline == "formal":
                        accepted = json.loads(self._formal_propose(kind="import", candidate=working, undo=undo, redo=[], playhead_frame=self._playhead_frame, extras={"counts": counts}))
                        if accepted.get("ok"):
                            self._import_thread = None
                            if accepted.get("pending") is False:
                                # commit_without_preview() already emitted transactionFinished;
                                # _on_formal_transaction_finished finalized done/failed, adoption,
                                # counts, and emitted the final status. Re-entering probing here
                                # would wait forever for an event that already fired.
                                return
                            self._import_status = {"state": "probing", "completed": self._import_total, "total": self._import_total, "items": list(items), "counts": counts, "adopted": False, "revision": self._revision, "applying": True}
                            self._emit_import()
                            return
                        failure = accepted.get("message") or accepted.get("code") or "could not commit import transaction"
                        self._import_busy = False
                        self._import_thread = None
                        self._import_status = {"state": "failed", "completed": self._import_total, "total": self._import_total, "items": list(items), "counts": counts, "adopted": False, "revision": self._revision, "code": "import_apply_failed", "message": failure}
                        self._emit_import()
                        return
                    if self._commit_transaction(working, undo, [], self._playhead_frame):
                        adopted = True
                    else:
                        failure = self.preview_error or "could not compile preview after import"
                self._import_busy = False
                self._import_thread = None
                counts = {key: sum(1 for item in items if item.get("status") == key) for key in ("imported", "duplicate", "rejected")}
                self._import_status = {
                    "state": "failed" if failure else "done", "completed": self._import_total, "total": self._import_total,
                    "items": list(items), "counts": counts, "adopted": adopted, "revision": self._revision,
                    **({"code": "import_apply_failed", "message": failure} if failure else {}),
                }
                self._emit_import()
                return

    def _pcm_adapter_cancel_for_navigation(self) -> bool:
        """Invalidate old adapter audio intent before changing the playhead."""
        adapter = self._pcm_host_adapter
        if adapter is None:
            return True
        if (self._pcm_adapter_pending is None and self._pcm_adapter_active is None
                and self._playback_state != "playing"):
            return True
        try:
            adapter.pause("navigation")
        except Exception as exc:
            self._pcm_last_event = {"kind": "navigation_cancel_failed",
                                    "message": f"{type(exc).__name__}: {exc}"}
            self._emit_pcm_audio()
            return False
        self._playback_timer.stop()
        if self._playback_state == "playing":
            self._playback_state = "paused"
            self._emit_playback()
        self._pcm_adapter_pending = None
        self._pcm_adapter_active = None
        self._pcm_deferred_resume = False
        self._pcm_last_event = {"kind": "cancelled", "reason": "navigation"}
        self._emit_pcm_audio()
        return True

    @Slot(int)
    def set_playhead_frame(self, frame: int) -> None:
        """Read-only navigation: changes snapshot playhead + preview, never clips."""

        if not self._pcm_adapter_cancel_for_navigation():
            return
        if self._preview_pipeline == "formal":
            if self._pcm_controller is not None and (
                self._playback_state == "playing"
                or self._pcm_controller.state not in ("idle", "failed")
            ):
                return
            blocked = self._formal_busy_json()
            if blocked is not None:
                return
            c = self._preview_coordinator
            if c is None or c.state != TransactionState.IDLE:
                return
            try:
                snapshot = self._make_snapshot(self._project, int(frame), self._revision + 1)
            except TimelineSnapshotError:
                return
            if not c.revise_active(self._revision + 1):
                return
            self._revision += 1
            self._playhead_frame = snapshot["playhead_frame"]
            self._snapshot = snapshot
            self.snapshotChanged.emit(_json(snapshot))
            self._emit_formal_context()
            self._formal_request_preview()
            return
        try:
            snapshot = self._make_snapshot(self._project, int(frame), self._revision + 1)
        except TimelineSnapshotError:
            return
        self._revision += 1
        self._playhead_frame = snapshot["playhead_frame"]
        self._snapshot = snapshot
        self.snapshotChanged.emit(_json(snapshot))
        payload = self._render_payload(snapshot["playhead_frame"])
        if payload is not None:
            self._preview = payload
            self.previewChanged.emit(_json(payload))

    @property
    def current_snapshot(self) -> dict[str, Any]:
        return self._snapshot

    @property
    def session(self) -> MltProjectSession | None:
        return self._session

    def _render_payload(self, frame: int) -> dict[str, Any] | None:
        if self._preview_pipeline == "formal":
            raise RuntimeError("main-thread preview render is forbidden in formal preview mode")
        if self._session is None:
            return None
        try:
            packet = self._session.render(frame)
            image = QImage(packet.rgba, packet.width, packet.height, packet.width * 4, QImage.Format_RGBA8888).copy()
            buffer = QBuffer()
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            if not image.save(buffer, "PNG"):
                raise RuntimeError("QImage PNG encoding failed")
            encoded = base64.b64encode(bytes(buffer.data())).decode("ascii")
            buffer.close()
            return {
                "frame": packet.position,
                "data_url": "data:image/png;base64," + encoded,
                "width": packet.width,
                "height": packet.height,
            }
        except Exception as exc:
            self.preview_error = f"{type(exc).__name__}: {exc}"
            return None

    def close(self) -> None:
        self._autosave_timer.stop()
        self._playback_timer.stop()
        self._import_poll_timer.stop()
        self._thumbnail_poll_timer.stop()
        if self._thumbnail_thread is not None and self._thumbnail_thread.is_alive():
            self._thumbnail_queue.put(None)
            self._thumbnail_thread.join(timeout=2.0)
        self._export_poll_timer.stop()
        if self._export_proc is not None:
            try:
                if self._export_proc.poll() is None:
                    self._terminate_process_tree(self._export_proc)
                output = self._export_output
                if output is not None:
                    for partial in output.parent.glob(f".{output.stem}.*.partial.mp4"):
                        try:
                            partial.unlink()
                        except OSError:
                            pass
            except Exception:
                pass
            self._export_proc = None
        if self._export_tempdir is not None:
            try:
                self._export_tempdir.cleanup()
            except Exception:
                pass
            self._export_tempdir = None
        self._monitor_poll_timer.stop()
        self._monitor_pending_play = False
        if self._pcm_host_adapter is not None:
            adapter = self._pcm_host_adapter
            self._pcm_deferred_resume = False
            if not self._pcm_close_requested:
                self._pcm_close_requested = True
                self._pcm_adapter_pending = None
                self._pcm_adapter_active = None
            if not self._pcm_adapter_close_initiated:
                try:
                    adapter.close(timeout_s=20.0)
                except Exception as exc:
                    self._pcm_close_pending = True
                    self._pcm_last_event = {"kind": "adapter_close_failed",
                                            "message": f"{type(exc).__name__}: {exc}"}
                else:
                    self._pcm_adapter_close_initiated = True
                    self._pcm_close_pending = getattr(adapter, "phase", None) != "closed"
                    self._pcm_last_event = {"kind": "closing" if self._pcm_close_pending else "closed"}
                if not self._pcm_close_pending:
                    self._pcm_poll_timer.stop()
                    self.pcmCloseFinished.emit(True)
                elif not self._pcm_poll_timer.isActive():
                    self._pcm_poll_timer.start()
                self._emit_pcm_audio()
        elif self._pcm_controller is not None:
            self._pcm_deferred_resume = False
            if not self._pcm_close_requested:
                self._pcm_close_requested = True
                c = self._pcm_controller
                c.begin_close(timeout_s=20.0)
                self._pcm_close_pending = c.state != "closed"
                self._pcm_last_event = {"kind": "closing" if self._pcm_close_pending else "closed"}
                if self._pcm_close_pending:
                    # Poll timer was kept alive; Feeder terminal arrives through
                    # the normal main-thread poll path. Never wait/sleep here.
                    pass
                else:
                    self._pcm_poll_timer.stop()
                    self.pcmCloseFinished.emit(True)
                self._emit_pcm_audio()
        else:
            self._pcm_poll_timer.stop()
        self._stop_audio_proc()
        self._cancel_monitor_generation()
        if self._preview_pipeline == "formal":
            self._formal_closing = True
            self._import_completion_waiting = None
            c = self._preview_coordinator
            if c is not None:
                self._formal_closed_info = c.close()
            return
        if self._session is not None:
            self._session.close()
            self._session = None


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib API
        pass

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def _serve_dist(directory: Path) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    handler = partial(_QuietHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, name="MediaStudio-Timeline-HTTP", daemon=True)
    thread.start()
    port = server.server_address[1]
    return server, thread, f"http://127.0.0.1:{port}/index.html"


def _retire_http_server(server: ThreadingHTTPServer, server_thread: threading.Thread | None) -> threading.Thread:
    """Close the local UI server off the GUI thread and return its closer thread."""
    def retire() -> None:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        if server_thread is not None:
            try:
                server_thread.join(timeout=3.0)
            except Exception:
                pass
    closer = threading.Thread(target=retire, name="MediaStudio-Timeline-HTTP-Closer", daemon=False)
    closer.start()
    return closer


class TimelineWindow(QMainWindow):
    """Desktop shell: QWebEngineView + QWebChannel + local static asset server."""

    def __init__(
        self,
        project: Project,
        *,
        base_dir: str | Path | None = None,
        playhead_frame: int = 0,
        sequence_id: str | None = None,
        preview_width: int = 640,
        dev_url: str | None = None,
        render_preview: bool = True,
        project_path: str | Path | None = None,
        preview_pipeline: str = "formal",
        preview_encoder: str | None = None,
        pcm_decode_authorization: Any | None = None,
        pcm_placeholder_path: str | Path | None = None,
        pcm_stream_opener: Any | None = None,
        pcm_ffplay_factory: Any | None = None,
        pcm_worker_launch: Any | None = None,
        prompt_on_close: bool = False,
        width: int = 1440,
        height: int = 900,
    ) -> None:
        super().__init__()
        self.setWindowTitle("MediaStudio — Timeline · Phase 1.3.1")
        self.resize(width, height)
        self.setMinimumSize(1180, 760)
        self.view = QWebEngineView(self)
        self.setCentralWidget(self.view)
        self.view.page().setBackgroundColor(QColor("#07101b"))
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)

        self.host = TimelineHost(
            project,
            sequence_id=sequence_id,
            playhead_frame=playhead_frame,
            preview_width=preview_width,
            base_dir=base_dir,
            render_preview=render_preview,
            project_path=project_path,
            preview_pipeline=preview_pipeline,
            preview_encoder=preview_encoder,
            pcm_decode_authorization=pcm_decode_authorization,
            pcm_placeholder_path=pcm_placeholder_path,
            pcm_stream_opener=pcm_stream_opener,
            pcm_ffplay_factory=pcm_ffplay_factory,
            pcm_worker_launch=pcm_worker_launch,
            parent=self,
        )
        self.prompt_on_close = prompt_on_close
        self.channel = QWebChannel(self.view.page())
        self.channel.registerObject("mediastudio", self.host)
        self.view.page().setWebChannel(self.channel)

        self._server: ThreadingHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._http_closer_thread: threading.Thread | None = None
        if dev_url:
            url = QUrl(dev_url)
        else:
            dist = frontend_dist_dir()
            if not (dist / "index.html").is_file():
                raise FileNotFoundError(
                    f"Timeline frontend build not found at {dist}; run `npm install` and `npm run build` in frontend/."
                )
            self._server, self._server_thread, url = _serve_dist(dist)
        self.view.load(QUrl(url))
        self._closed = False
        self._pcm_close_waiting = False
        self._pcm_close_allow_accept = False

    def set_playhead_frame(self, frame: int) -> None:
        self.host.set_playhead_frame(frame)

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if self._pcm_close_waiting:
            event.ignore()
            return
        if self._pcm_close_allow_accept:
            self._pcm_close_allow_accept = False
            self._finalize_window_close(event)
            return
        if self._closed:
            super().closeEvent(event)
            return
        self._closed = True
        if self.prompt_on_close and not getattr(self, "_force_close", False) and self.host.is_dirty:
            from PySide6.QtWidgets import QMessageBox
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("MediaStudio — Unsaved changes")
            box.setText("This project has unsaved changes in memory.")
            box.setInformativeText("Save before closing? Discard keeps the autosave backup when available.")
            save = box.addButton("Save", QMessageBox.ButtonRole.AcceptRole)
            discard = box.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
            cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked is cancel or clicked is None:
                self._closed = False
                event.ignore()
                return
            if clicked is save:
                result = json.loads(self.host.saveProject(""))
                if not result.get("ok"):
                    QMessageBox.critical(self, "Save failed", str(result.get("message", "Could not save project")))
                    self._closed = False
                    event.ignore()
                    return
        self.host.close()
        if self.host._pcm_close_pending:
            # PCM cleanup is asynchronous. Keep the window/application event
            # loop alive until a confirmed terminal (or a timeout that keeps
            # responsibility) is delivered. Never pretend this close finished.
            self._closed = False
            self._pcm_close_waiting = True
            self.host.pcmCloseFinished.connect(self._on_pcm_close_finished)
            event.ignore()
            return
        self._finalize_window_close(event)

    def _on_pcm_close_finished(self, ok: bool) -> None:
        if not self._pcm_close_waiting:
            return
        try:
            self.host.pcmCloseFinished.disconnect(self._on_pcm_close_finished)
        except Exception:
            pass
        self._pcm_close_waiting = False
        if not ok:
            return
        self._closed = True
        self._pcm_close_allow_accept = True
        self.close()

    def _finalize_window_close(self, event: Any) -> None:
        if self._server is not None:
            server, server_thread = self._server, self._server_thread
            # shutdown() waits for serve_forever's poll iteration (up to 0.5 s).
            # Retire it off the GUI thread; non-daemon keeps process exit responsible.
            self._server = None
            self._server_thread = None
            self._http_closer_thread = _retire_http_server(server, server_thread)
        super().closeEvent(event)
