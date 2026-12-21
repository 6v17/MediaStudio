"""Phase 1.8.2 Step 3 — isolated real Qt window experiment.

Nothing here is imported by production TimelineHost/TimelineWindow/timeline_app.
The only preview path in this experiment is:
  Qt main clock -> PreviewSchedulerSpike -> QThread PreviewWorkerSpike (MLT)
  -> real WebChannel string signal -> separate experiment React page.
PNG/base64 transport is intentionally unchanged.
"""
from __future__ import annotations
from copy import deepcopy
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any

from PySide6.QtCore import QObject, QTimer, QUrl, Signal, Slot, Qt
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QMainWindow

from ..core.project import Project
from ..ui.timeline_window import _serve_dist
from .preview_scheduler_spike import PreviewRequest, PreviewSchedulerSpike
from .preview_worker_spike import PreviewWorkerSpike


def experiment_dist_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "experiments" / "phase182_preview_window" / "dist"


class PreviewExperimentHost(QObject):
    experimentContextChanged = Signal(str)
    experimentFrameChanged = Signal(str)
    experimentPauseSettled = Signal(str)
    experimentPlaybackChanged = Signal(str)
    workerReady = Signal(str)
    workerError = Signal(str)
    clientReady = Signal()

    def __init__(self, project: Project, *, base_dir: str | Path, sequence_id: str | None = None, preview_width: int = 640, revision: int = 1, max_lag_frames: int | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.project = deepcopy(project)
        self.project.validate()
        self.base_dir = str(Path(base_dir).resolve())
        self.sequence_id = sequence_id or self.project.active_sequence_id
        if self.sequence_id is None:
            raise ValueError("experiment requires an active sequence")
        self.sequence = self.project.get_sequence(self.sequence_id)
        self.total_frames = self.sequence.duration_frames
        if self.total_frames <= 0:
            raise ValueError("experiment requires a non-empty sequence")
        self.fps_num, self.fps_den = self.sequence.frame_rate.num, self.sequence.frame_rate.den
        self.revision = revision
        self.preview_width = preview_width
        self.main_thread_id = threading.get_native_id()
        self._state = "paused"
        self._frame = 0
        self._due = 0.0
        self._worker_ready = False
        self._worker_info: dict[str, Any] = {}
        self._worker_error: dict[str, Any] | None = None
        self._client_ready = False
        self._closed = False
        self._last_emitted_payload: dict[str, Any] | None = None
        self._records: dict[int, dict[str, Any]] = {}
        self._react_rejected: list[dict[str, Any]] = []
        self._react_duplicate_receives: list[dict[str, Any]] = []
        self._clock_ticks = 0
        self._clock_timer = QTimer(self)
        self._clock_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._clock_timer.setInterval(5)
        self._clock_timer.timeout.connect(self._tick)
        self.worker = PreviewWorkerSpike(self.project, base_dir=self.base_dir, sequence_id=self.sequence_id, preview_width=preview_width, include_data_url=True)
        self.scheduler = PreviewSchedulerSpike(self._send_request, sequence_id=self.sequence_id, revision=revision, max_lag_frames=max_lag_frames, retain_results=False)
        self.worker.ready.connect(self._on_worker_ready)
        self.worker.rendered.connect(self._on_worker_rendered)
        self.worker.failed.connect(self._on_worker_failed)
        self.scheduler.accepted.connect(self._on_scheduler_accepted)
        self.scheduler.pauseSettled.connect(self._on_pause_settled)
        self.worker.start()

    # -- worker/scheduler glue (main thread only) ---------------------------
    def _send_request(self, request: PreviewRequest) -> None:
        record = self._records.setdefault(request.job_id, {})
        record["ticket"] = request.ticket()
        record["requested_at"] = request.requested_at
        record["dispatched_at"] = time.perf_counter()
        self.worker.request_frame(request.frame)

    @Slot(str)
    def _on_worker_ready(self, raw: str) -> None:
        self._worker_info = json.loads(raw)
        self._worker_ready = True
        self.workerReady.emit(raw)

    @Slot(str)
    def _on_worker_failed(self, raw: str) -> None:
        self._worker_error = json.loads(raw)
        self.workerError.emit(raw)

    @Slot(str)
    def _on_worker_rendered(self, raw: str) -> None:
        active = self.scheduler.in_flight
        if active is None:
            return
        result = json.loads(raw)
        self.scheduler.on_result(active.ticket(), result)

    @Slot(str)
    def _on_scheduler_accepted(self, raw: str) -> None:
        envelope = json.loads(raw)
        ticket = envelope["ticket"]; result = envelope["result"]; job_id = ticket["job_id"]
        accepted_at = time.perf_counter()
        record = self._records[job_id]
        record.update({
            "accepted_at": accepted_at,
            "render_ms": result.get("render_ms"), "encode_ms": result.get("encode_ms"),
            "png_bytes": result.get("png_bytes"), "base64_chars": result.get("base64_chars"),
            "worker_thread_id": result.get("worker_thread_id"),
            "frame": result.get("frame"), "width": result.get("width"), "height": result.get("height"),
        })
        payload = {"ticket": ticket, "data_url": result["data_url"], "width": result["width"], "height": result["height"]}
        self._last_emitted_payload = payload
        record["emitted_at"] = time.perf_counter()
        self.experimentFrameChanged.emit(json.dumps(payload))

    @Slot(str)
    def _on_pause_settled(self, raw: str) -> None:
        self.experimentPauseSettled.emit(raw)

    # -- real Qt clock / experiment state -----------------------------------
    def _context_payload(self) -> dict[str, Any]:
        return {"generation": self.scheduler.generation, "sequence_id": self.sequence_id, "revision": self.revision, "epoch": self.scheduler.epoch, "mode": self.scheduler.mode}

    def _emit_context(self) -> None:
        self.experimentContextChanged.emit(json.dumps(self._context_payload()))

    def _emit_playback(self) -> None:
        self.experimentPlaybackChanged.emit(json.dumps({"state": self._state, "frame": self._frame, "total_frames": self.total_frames, "fps_num": self.fps_num, "fps_den": self.fps_den}))

    def play(self) -> dict[str, Any]:
        if not self._worker_ready:
            return {"ok": False, "code": "worker_not_ready", "error": self._worker_error}
        if self._state == "playing":
            return {"ok": True, "state": self._state}
        if self._frame >= self.total_frames - 1:
            self._frame = 0
        self._state = "playing"
        self.scheduler.begin_play(self._frame)
        self._emit_context()
        now = time.perf_counter()
        self._due = now + self.fps_den / self.fps_num
        self._clock_timer.start()
        self._emit_playback()
        return {"ok": True, "state": self._state, "frame": self._frame}

    def _tick(self) -> None:
        if self._state != "playing":
            return
        now = time.perf_counter()
        if now < self._due:
            return
        period = self.fps_den / self.fps_num
        steps = max(1, int((now - self._due) / period) + 1)
        frame = min(self.total_frames - 1, self._frame + steps)
        self._due += steps * period
        self._clock_ticks += 1
        self._frame = frame
        if frame >= self.total_frames - 1:
            self._clock_timer.stop()
            self._state = "paused"
            self.scheduler.pause(frame)
            self._emit_context()
            self._emit_playback()
        else:
            self.scheduler.tick(frame)
            self._emit_playback()

    def pause(self) -> dict[str, Any]:
        if self._state == "playing":
            self._clock_timer.stop()
            self._state = "paused"
            self.scheduler.pause(self._frame)
            self._emit_context()
            self._emit_playback()
        return {"ok": True, "state": self._state, "frame": self._frame, "pause_settled": self.scheduler.pause_settled}

    def seek(self, frame: int) -> dict[str, Any]:
        if not isinstance(frame, int) or isinstance(frame, bool) or frame < 0:
            raise ValueError("frame must be a non-negative integer")
        frame = min(self.total_frames - 1, frame)
        self._frame = frame
        self.scheduler.seek(frame)
        self._emit_context()
        if self._state == "playing":
            self._due = time.perf_counter() + self.fps_den / self.fps_num
        self._emit_playback()
        return {"ok": True, "state": self._state, "frame": self._frame}

    # -- WebChannel methods for the experiment React page -------------------
    @Slot(result=str)
    def getExperimentContext(self) -> str:
        return json.dumps(self._context_payload())

    @Slot(str)
    def reportClientReady(self, raw: str) -> None:
        self._client_ready = True
        self.clientReady.emit()

    @Slot(str)
    def reportReactReceived(self, raw: str) -> None:
        data = json.loads(raw); ticket = data["ticket"]; job_id = ticket["job_id"]
        record = self._records.get(job_id)
        if record is None:
            return
        if "react_received_at" not in record:
            record["react_received_at"] = time.perf_counter()
            record["react_received_on_main_thread"] = threading.get_native_id() == self.main_thread_id
        else:
            self._react_duplicate_receives.append({"job_id": job_id, "epoch": ticket.get("epoch"), "frame": ticket.get("frame")})

    @Slot(str)
    def reportReactDisplayed(self, raw: str) -> None:
        data = json.loads(raw); ticket = data["ticket"]; job_id = ticket["job_id"]
        record = self._records.get(job_id)
        if record is None or "react_displayed_at" in record:
            return
        record["react_displayed_at"] = time.perf_counter()
        record["react_displayed_on_main_thread"] = threading.get_native_id() == self.main_thread_id
        record["js_displayed_ms"] = data.get("js_displayed_ms"); record["js_received_ms"] = data.get("js_received_ms")
        record["clock_frame_at_display"] = self._frame

    @Slot(str)
    def reportReactRejected(self, raw: str) -> None:
        data = json.loads(raw)
        entry = {"ticket": data.get("ticket"), "reason": data.get("reason"), "context": self._context_payload()}
        self._react_rejected.append(entry)

    def inject_experiment_frame(self, payload: dict[str, Any]) -> None:
        """Test-only bypass of main-thread scheduler to exercise React's second gate."""
        self.experimentFrameChanged.emit(json.dumps(payload))

    def close_experiment(self) -> dict[str, Any]:
        if self._closed:
            return {"already_closed": True}
        self._closed = True
        self._clock_timer.stop()
        self.scheduler.close()
        return self.worker.shutdown(8000)

    def snapshot(self) -> dict[str, Any]:
        return {"state": self._state, "frame": self._frame, "total_frames": self.total_frames, "worker_ready": self._worker_ready, "worker_error": self._worker_error, "worker_info": self._worker_info, "client_ready": self._client_ready, "scheduler": self.scheduler.snapshot(), "records": list(self._records.values()), "react_rejected": self._react_rejected, "react_duplicate_receives": self._react_duplicate_receives, "clock_ticks": self._clock_ticks, "last_emitted_payload": self._last_emitted_payload}


class PreviewExperimentWindow(QMainWindow):
    def __init__(self, project: Project, *, base_dir: str | Path, sequence_id: str | None = None, preview_width: int = 640, revision: int = 1, max_lag_frames: int | None = None, width: int = 1280, height: int = 780) -> None:
        super().__init__()
        self.setWindowTitle("MediaStudio — Phase 1.8.2 Preview Experiment")
        self.resize(width, height)
        self.view = QWebEngineView(self)
        self.setCentralWidget(self.view)
        self.host = PreviewExperimentHost(project, base_dir=base_dir, sequence_id=sequence_id, preview_width=preview_width, revision=revision, max_lag_frames=max_lag_frames, parent=self)
        self.channel = QWebChannel(self.view.page())
        self.channel.registerObject("mediastudio", self.host)
        self.view.page().setWebChannel(self.channel)
        dist = experiment_dist_dir()
        if not (dist / "experiment-preview.html").is_file():
            raise FileNotFoundError(f"Experiment React build missing at {dist}; run npm run build:experiment in frontend/")
        self._server, self._server_thread, url = _serve_dist(dist)
        # _serve_dist returns the index.html URL; the experiment HTML is explicit.
        self.view.load(QUrl(url.rsplit("/", 1)[0] + "/experiment-preview.html"))
        self._closed = False

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        if self._closed:
            super().closeEvent(event); return
        self._closed = True
        self.host.close_experiment()
        if self._server is not None:
            self._server.shutdown(); self._server.server_close()
            if self._server_thread is not None:
                self._server_thread.join(timeout=3.0)
            self._server = None
        super().closeEvent(event)
