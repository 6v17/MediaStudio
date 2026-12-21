"""Phase 1.8.2 Step 3 — isolated real Qt window experiment.

Nothing here is imported by production TimelineHost/TimelineWindow/timeline_app.
The only preview path in this experiment is:
  Qt main clock -> PreviewSchedulerSpike -> QThread PreviewWorkerSpike (MLT)
  -> real WebChannel string signal -> separate experiment React page.
PNG/base64 transport is intentionally unchanged.
"""
from __future__ import annotations
import base64
from copy import deepcopy
from functools import partial
import hashlib
from http.server import ThreadingHTTPServer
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
from ..ui.timeline_window import _QuietHandler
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

    def __init__(self, project: Project, *, base_dir: str | Path, sequence_id: str | None = None, preview_width: int = 640, revision: int = 1, max_lag_frames: int | None = None, transport_mode: str = "data_url", png_encoder: str = "qt", frame_store: dict[int, bytes] | None = None, frame_lock: threading.Lock | None = None, frame_base_url: str | None = None, parent: QObject | None = None) -> None:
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
        if transport_mode not in ("data_url", "http_binary", "raw_rgba"):
            raise ValueError("transport_mode must be data_url, http_binary or raw_rgba")
        if png_encoder not in ("qt", "fast_zlib"):
            raise ValueError("png_encoder must be qt or fast_zlib")
        self.transport_mode = transport_mode
        self.png_encoder = png_encoder
        self._frame_store = frame_store if frame_store is not None else {}
        self._frame_lock = frame_lock or threading.Lock()
        self._frame_base_url = frame_base_url
        self._binary_results: dict[int, bytes] = {}
        self._records: dict[int, dict[str, Any]] = {}
        self._react_rejected: list[dict[str, Any]] = []
        self._react_duplicate_receives: list[dict[str, Any]] = []
        self._clock_ticks = 0
        self._clock_timer = QTimer(self)
        self._clock_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._clock_timer.setInterval(5)
        self._clock_timer.timeout.connect(self._tick)
        self.worker = PreviewWorkerSpike(self.project, base_dir=self.base_dir, sequence_id=self.sequence_id, preview_width=preview_width, include_data_url=transport_mode == "data_url", binary_transport=transport_mode == "http_binary", raw_rgba_transport=transport_mode == "raw_rgba", png_encoder=png_encoder)
        self.scheduler = PreviewSchedulerSpike(self._send_request, sequence_id=self.sequence_id, revision=revision, max_lag_frames=max_lag_frames, retain_results=False)
        self.worker.ready.connect(self._on_worker_ready)
        if transport_mode in ("http_binary", "raw_rgba"):
            self.worker.renderedBinary.connect(self._on_worker_rendered_binary)
        else:
            self.worker.rendered.connect(self._on_worker_rendered)
        self.worker.failed.connect(self._on_worker_failed)
        self.scheduler.accepted.connect(self._on_scheduler_accepted)
        self.scheduler.pauseSettled.connect(self._on_pause_settled)
        self.worker.start()
        verify_set = {max(0, min(self.total_frames - 1, int(self.total_frames * fraction))) for fraction in (0.25, 0.5, 0.75)}
        verify_set.add(self.total_frames - 1)
        self._verify_frames = verify_set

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

    @Slot(object)
    def _on_worker_rendered_binary(self, result: dict[str, Any]) -> None:
        active = self.scheduler.in_flight
        if active is None:
            return
        raw = result.pop("_png_bytes_data", None)
        if raw is None:
            raw = result.pop("_rgba_bytes_data", None)
        if not isinstance(raw, (bytes, bytearray)):
            self._worker_error = {"stage": "binary_transport", "message": "worker did not return frame bytes"}
            self.scheduler.on_backend_error(active.ticket(), "byte transport result had no frame bytes")
            return
        self._binary_results[active.job_id] = bytes(raw)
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
            "hash_ms": result.get("hash_ms"), "png_encode_ms": result.get("png_encode_ms"), "base64_ms": result.get("base64_ms"), "total_worker_ms": result.get("total_worker_ms"),
            "rgba_sha256": result.get("rgba_sha256"), "png_sha256_expected": result.get("png_sha256"),
            "png_bytes": result.get("png_bytes"), "base64_chars": result.get("base64_chars"),
            "worker_thread_id": result.get("worker_thread_id"),
            "frame": result.get("frame"), "width": result.get("width"), "height": result.get("height"),
        })
        verify = ticket["frame"] in self._verify_frames
        record["verify_pixels"] = verify
        if self.transport_mode in ("http_binary", "raw_rgba"):
            png = self._binary_results.pop(job_id, None)
            if png is None:
                self._worker_error = {"stage": "binary_transport", "message": "accepted frame has no stored PNG bytes"}
                return
            with self._frame_lock:
                self._frame_store[job_id] = png
                for old in sorted(self._frame_store)[:-8]:
                    self._frame_store.pop(old, None)
            if self._frame_base_url is None:
                raise RuntimeError("http_binary transport requires frame_base_url")
            if self.transport_mode == "raw_rgba":
                payload = {"ticket": ticket, "raw_url": f"{self._frame_base_url}/frame/{job_id}.rgba", "width": result["width"], "height": result["height"], "verify_pixels": verify}
                record["transport"] = "raw_rgba"
                record["http_raw_bytes"] = len(png)
            else:
                payload = {"ticket": ticket, "binary_url": f"{self._frame_base_url}/frame/{job_id}.png", "width": result["width"], "height": result["height"], "verify_pixels": verify}
                record["transport"] = "http_binary"
                record["http_png_bytes"] = len(png)
        else:
            data_url = result["data_url"]
            payload = {"ticket": ticket, "data_url": data_url, "width": result["width"], "height": result["height"], "verify_pixels": verify}
            record["transport"] = "data_url"
            record["data_url_chars"] = len(data_url)
            if verify:
                raw = base64.b64decode(data_url.split(",", 1)[1])
                record["main_decoded_png_sha256"] = hashlib.sha256(raw).hexdigest()
                record["data_url_matches_worker_png"] = record["main_decoded_png_sha256"] == result.get("png_sha256")
        self._last_emitted_payload = payload
        record["emitted_at"] = time.perf_counter()
        self.experimentFrameChanged.emit(json.dumps(payload))
        record["emit_returned_at"] = time.perf_counter()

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
        for key, value in data.items():
            if key.startswith("js_") and key not in record:
                record[key] = value

    @Slot(str)
    def reportReactRejected(self, raw: str) -> None:
        data = json.loads(raw)
        entry = {"ticket": data.get("ticket"), "reason": data.get("reason"), "context": self._context_payload()}
        self._react_rejected.append(entry)

    @Slot(str)
    def reportReactPixelHash(self, raw: str) -> None:
        data = json.loads(raw)
        ticket = data.get("ticket"); job_id = ticket.get("job_id") if isinstance(ticket, dict) else None
        record = self._records.get(job_id)
        if record is None:
            return
        if "rgba_sha256" in data:
            record["react_decoded_rgba_sha256"] = data.get("rgba_sha256")
            record["react_decoded_rgba_matches_worker"] = data.get("rgba_sha256") == record.get("rgba_sha256")
        if "fetched_png_sha256" in data:
            record["react_fetched_png_sha256"] = data.get("fetched_png_sha256")
            record["http_binary_matches_worker_png"] = data.get("fetched_png_sha256") == record.get("png_sha256_expected")
        if "fetched_raw_sha256" in data:
            record["react_fetched_raw_sha256"] = data.get("fetched_raw_sha256")
            record["http_raw_matches_worker_rgba"] = data.get("fetched_raw_sha256") == record.get("rgba_sha256")

    def inject_experiment_frame(self, payload: dict[str, Any]) -> None:
        """Test-only bypass of main-thread scheduler to exercise React's second gate."""
        self.experimentFrameChanged.emit(json.dumps(payload))

    def close_experiment(self) -> dict[str, Any]:
        if self._closed:
            return {"already_closed": True}
        self._closed = True
        self._clock_timer.stop()
        self.scheduler.close()
        info = self.worker.shutdown(8000)
        with self._frame_lock:
            self._frame_store.clear()
        return info

    def snapshot(self) -> dict[str, Any]:
        self._last_emitted_payload = None if self.transport_mode in ("http_binary", "raw_rgba") else self._last_emitted_payload
        return {"state": self._state, "frame": self._frame, "total_frames": self.total_frames, "transport_mode": self.transport_mode, "png_encoder": self.png_encoder, "worker_ready": self._worker_ready, "worker_error": self._worker_error, "worker_info": self._worker_info, "client_ready": self._client_ready, "scheduler": self.scheduler.snapshot(), "records": list(self._records.values()), "react_rejected": self._react_rejected, "react_duplicate_receives": self._react_duplicate_receives, "clock_ticks": self._clock_ticks, "last_emitted_payload": self._last_emitted_payload}


def _serve_experiment_bundle(dist: Path, frame_store: dict[int, bytes], frame_lock: threading.Lock):
    class ExperimentHandler(_QuietHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path.startswith("/frame/") and (path.endswith(".png") or path.endswith(".rgba")):
                is_png = path.endswith(".png")
                try:
                    job_id = int(path[len("/frame/"):(-4 if is_png else -5)])
                except ValueError:
                    job_id = -1
                with frame_lock:
                    png = frame_store.get(job_id)
                if png is None:
                    self.send_error(404, "Experiment frame not available")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png" if is_png else "application/octet-stream")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
                return
            super().do_GET()
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(ExperimentHandler, directory=str(dist)))
    thread = threading.Thread(target=server.serve_forever, name="MediaStudio-Experiment-HTTP", daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_address[1]}"


class PreviewExperimentWindow(QMainWindow):
    def __init__(self, project: Project, *, base_dir: str | Path, sequence_id: str | None = None, preview_width: int = 640, revision: int = 1, max_lag_frames: int | None = None, transport_mode: str = "data_url", png_encoder: str = "qt", width: int = 1280, height: int = 780) -> None:
        super().__init__()
        self.setWindowTitle("MediaStudio — Phase 1.8.2 Preview Experiment")
        self.resize(width, height)
        self.view = QWebEngineView(self)
        self.setCentralWidget(self.view)
        dist = experiment_dist_dir()
        if not (dist / "experiment-preview.html").is_file():
            raise FileNotFoundError(f"Experiment React build missing at {dist}; run npm run build:experiment in frontend/")
        self._frame_store: dict[int, bytes] = {}
        self._frame_lock = threading.Lock()
        self._server, self._server_thread, base_url = _serve_experiment_bundle(dist, self._frame_store, self._frame_lock)
        self.host = PreviewExperimentHost(project, base_dir=base_dir, sequence_id=sequence_id, preview_width=preview_width, revision=revision, max_lag_frames=max_lag_frames, transport_mode=transport_mode, png_encoder=png_encoder, frame_store=self._frame_store, frame_lock=self._frame_lock, frame_base_url=base_url, parent=self)
        self.channel = QWebChannel(self.view.page())
        self.channel.registerObject("mediastudio", self.host)
        self.view.page().setWebChannel(self.channel)
        self.view.load(QUrl(base_url + "/experiment-preview.html"))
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
