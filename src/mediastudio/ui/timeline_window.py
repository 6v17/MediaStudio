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
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
from typing import Any

from PySide6.QtCore import QBuffer, QIODevice, QObject, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QImage
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QMainWindow

from ..core.project import Project
from ..engines.mlt.compiler import MltProjectCompiler, MltProjectSession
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
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        project.validate()
        selected = select_sequence_id(project, sequence_id)
        self._project = project
        self._sequence_id = selected
        self._revision = revision
        self._snapshot = build_timeline_snapshot(
            project, sequence_id=selected, playhead_frame=playhead_frame, revision=revision
        )
        self._preview: dict[str, Any] | None = None
        self.preview_error: str | None = None
        self._session: MltProjectSession | None = None
        if render_preview:
            try:
                self._session = MltProjectCompiler(preview_width=preview_width).compile(
                    project, sequence_id=selected, base_dir=base_dir
                )
                self._preview = self._render_payload(self._snapshot["playhead_frame"])
            except Exception as exc:  # timeline remains usable as pure data view
                self.preview_error = f"{type(exc).__name__}: {exc}"
                self._session = None
                self._preview = None

    @Slot(result=str)
    def getSnapshot(self) -> str:
        return _json(self._snapshot)

    @Slot(result=str)
    def getPreview(self) -> str:
        if self._preview is None:
            return _json({"frame": None, "data_url": "", "width": 0, "height": 0})
        return _json(self._preview)

    @Slot(int)
    def set_playhead_frame(self, frame: int) -> None:
        """Read-only navigation: changes snapshot playhead + preview, never clips."""

        try:
            snapshot = build_timeline_snapshot(
                self._project,
                sequence_id=self._sequence_id,
                playhead_frame=int(frame),
                revision=self._revision + 1,
            )
        except TimelineSnapshotError:
            return
        self._revision += 1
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
            parent=self,
        )
        self.channel = QWebChannel(self.view.page())
        self.channel.registerObject("mediastudio", self.host)
        self.view.page().setWebChannel(self.channel)

        self._server: ThreadingHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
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

    def set_playhead_frame(self, frame: int) -> None:
        self.host.set_playhead_frame(frame)

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if self._closed:
            super().closeEvent(event)
            return
        self._closed = True
        self.host.close()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            if self._server_thread is not None:
                self._server_thread.join(timeout=3.0)
            self._server = None
        super().closeEvent(event)
