"""Phase 1.8.2 Step 1 — isolated MLT QThread ownership spike.

This module is an experiment, not a preview pipeline. It is NOT imported by
TimelineHost/TimelineWindow/timeline_app. The only ownership rule exercised is:
all MLT session work (factory init, compile, render, PNG encode, close) happens
inside one dedicated QThread. Main thread only sends a plain JSON Project
snapshot + frame numbers and receives JSON findings.
"""
from __future__ import annotations
import base64
import hashlib
import json
import struct
import threading
import time
from typing import Any
import zlib

from PySide6.QtCore import QBuffer, QIODevice, QObject, QThread, Signal, Slot
from PySide6.QtGui import QImage

from ..core.project import Project
from ..engines.mlt.compiler import MltProjectCompiler
from ..engines.mlt.runtime import initialize_mlt, RuntimeLayout


def encode_png_fast_rgba(rgba: bytes, width: int, height: int, level: int = 1) -> bytes:
    """Minimal RGBA8 PNG: filter-none rows + zlib compression (standard library only)."""
    if len(rgba) != width * height * 4:
        raise ValueError("RGBA byte length does not match width*height*4")
    stride = width * 4
    scanlines = b"".join(b"\x00" + rgba[y * stride:(y + 1) * stride] for y in range(height))
    compressed = zlib.compress(scanlines, level)
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")


class _Worker(QObject):
    ready = Signal(str)
    rendered = Signal(str)
    renderedObject = Signal(object)
    failed = Signal(str)

    def __init__(self, snapshot_json: str, base_dir: str, sequence_id: str, preview_width: int, layout: RuntimeLayout | None, include_data_url: bool = False, binary_transport: bool = False, raw_rgba_transport: bool = False, png_encoder: str = "qt") -> None:
        super().__init__()
        self._snapshot_json = snapshot_json
        self._base_dir = base_dir
        self._sequence_id = sequence_id
        self._preview_width = preview_width
        self._layout = layout
        self._include_data_url = include_data_url
        self._binary_transport = binary_transport
        self._raw_rgba_transport = raw_rgba_transport
        self._png_encoder = png_encoder
        self._session = None
        self._owner_thread_id: int | None = None
        self._closed = False
        self.closed_info: dict[str, Any] | None = None

    @Slot()
    def initialize(self) -> None:
        """Runs in the worker thread; creates the only session owned by this object."""
        self._owner_thread_id = threading.get_native_id()
        try:
            init_started = time.perf_counter_ns()
            initialize_mlt(self._layout)
            init_ms = (time.perf_counter_ns() - init_started) / 1e6
            compile_started = time.perf_counter_ns()
            project = Project.from_dict(json.loads(self._snapshot_json))
            project.validate(check_files=True, base_dir=self._base_dir)
            compiler = MltProjectCompiler(preview_width=self._preview_width, layout=self._layout)
            session = compiler.compile(project, sequence_id=self._sequence_id, base_dir=self._base_dir)
            compile_ms = (time.perf_counter_ns() - compile_started) / 1e6
            self._session = session
            info = session.info
            payload = {
                "owner_thread_id": self._owner_thread_id,
                "python_thread_name": threading.current_thread().name,
                "init_ms": round(init_ms, 3),
                "compile_ms": round(compile_ms, 3),
                "total_frames": info.total_frames,
                "preview_width": info.preview_width,
                "preview_height": info.preview_height,
                "sequence_id": info.sequence_id,
                "has_audio": info.has_audio,
            }
            self.ready.emit(json.dumps(payload))
        except Exception as exc:
            self.failed.emit(json.dumps({"stage": "initialize", "message": f"{type(exc).__name__}: {exc}", "thread_id": threading.get_native_id()}))

    @Slot(int)
    def render(self, frame: int) -> None:
        """Perform MLT render + RGBA hash + PNG encode/base64 entirely in worker."""
        if self._closed or self._session is None:
            self.failed.emit(json.dumps({"stage": "render", "message": "render requested before ready or after close", "thread_id": threading.get_native_id()}))
            return
        if threading.get_native_id() != self._owner_thread_id:
            self.failed.emit(json.dumps({"stage": "render", "message": "thread ownership violation", "thread_id": threading.get_native_id()}))
            return
        try:
            t0 = time.perf_counter_ns()
            packet = self._session.render(frame)
            t1 = time.perf_counter_ns()
            rgba_hash = hashlib.sha256(packet.rgba).hexdigest()
            t_after_hash = time.perf_counter_ns()
            if self._raw_rgba_transport:
                payload = {
                    "frame": packet.position, "width": packet.width, "height": packet.height,
                    "rgba_sha256": rgba_hash, "raw_bytes": len(packet.rgba),
                    "render_ms": (t1 - t0) / 1e6, "hash_ms": (t_after_hash - t1) / 1e6,
                    "png_encode_ms": 0.0, "base64_ms": 0.0, "encode_ms": 0.0,
                    "total_worker_ms": (t_after_hash - t0) / 1e6,
                    "worker_thread_id": threading.get_native_id(), "worker_thread_name": threading.current_thread().name,
                    "_rgba_bytes_data": packet.rgba,
                }
                self.renderedObject.emit(payload)
                return
            t_png_start = time.perf_counter_ns()
            if self._png_encoder == "fast_zlib":
                png = encode_png_fast_rgba(packet.rgba, packet.width, packet.height, 1)
            else:
                image = QImage(packet.rgba, packet.width, packet.height, packet.width * 4, QImage.Format_RGBA8888).copy()
                buffer = QBuffer()
                buffer.open(QIODevice.OpenModeFlag.WriteOnly)
                if not image.save(buffer, "PNG"):
                    raise RuntimeError("QImage PNG encoding failed")
                png = bytes(buffer.data())
                buffer.close()
            t_png_end = time.perf_counter_ns()
            encoded = "" if self._binary_transport else base64.b64encode(png).decode("ascii")
            t2 = time.perf_counter_ns()
            payload = {
                "frame": packet.position,
                "width": packet.width,
                "height": packet.height,
                "rgba_sha256": rgba_hash,
                "png_sha256": hashlib.sha256(png).hexdigest(),
                "png_bytes": len(png),
                "base64_chars": len(encoded),
                "render_ms": (t1 - t0) / 1e6,
                "hash_ms": (t_after_hash - t1) / 1e6,
                "png_encode_ms": (t_png_end - t_png_start) / 1e6,
                "base64_ms": (t2 - t_png_end) / 1e6,
                "encode_ms": (t2 - t1) / 1e6,
                "total_worker_ms": (t2 - t0) / 1e6,
                "worker_thread_id": threading.get_native_id(),
                "worker_thread_name": threading.current_thread().name,
            }
            if self._binary_transport:
                payload["_png_bytes_data"] = png
                self.renderedObject.emit(payload)
                return
            if self._include_data_url:
                payload["data_url"] = "data:image/png;base64," + encoded
            self.rendered.emit(json.dumps(payload))
        except Exception as exc:
            self.failed.emit(json.dumps({"stage": "render", "message": f"{type(exc).__name__}: {exc}", "thread_id": threading.get_native_id()}))

    @Slot()
    def shutdown(self) -> None:
        """Close the session in the same worker thread that created it, then exit its event loop."""
        try:
            session = self._session
            already_closed = bool(session.closed) if session is not None else None
            closed_ok = False
            close_ms = 0.0
            if session is not None and not session.closed:
                started = time.perf_counter_ns()
                session.close()
                close_ms = (time.perf_counter_ns() - started) / 1e6
                closed_ok = bool(session.closed)
            elif session is not None:
                closed_ok = bool(session.closed)
            self._session = None
            self._closed = True
            self.closed_info = {
                "session_present": session is not None,
                "session_closed": closed_ok,
                "was_already_closed": already_closed,
                "close_ms": round(close_ms, 3),
                "close_thread_id": threading.get_native_id(),
                "owner_thread_id": self._owner_thread_id,
                "same_thread_as_create": threading.get_native_id() == self._owner_thread_id if self._owner_thread_id is not None else None,
            }
        finally:
            QThread.currentThread().quit()


class PreviewWorkerSpike(QObject):
    """Main-thread handle for an isolated worker thread. Not a production preview pipeline."""
    ready = Signal(str)
    rendered = Signal(str)
    failed = Signal(str)
    renderedBinary = Signal(object)
    _renderRequested = Signal(int)
    _shutdownRequested = Signal()

    def __init__(self, project: Project, *, base_dir: str, sequence_id: str, preview_width: int = 640, layout: RuntimeLayout | None = None, include_data_url: bool = False, binary_transport: bool = False, raw_rgba_transport: bool = False, png_encoder: str = "qt", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.main_thread_id: int = threading.get_native_id()
        self.snapshot_json = json.dumps(project.to_dict())  # plain data only; no MLT objects cross threads
        self._thread = QThread()
        self._thread.setObjectName("MediaStudio-PreviewWorkerSpike")
        self._worker = _Worker(self.snapshot_json, base_dir, sequence_id, preview_width, layout, include_data_url, binary_transport, raw_rgba_transport, png_encoder)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.initialize)
        self._renderRequested.connect(self._worker.render)
        self._shutdownRequested.connect(self._worker.shutdown)
        self._worker.ready.connect(self.ready)
        self._worker.rendered.connect(self.rendered)
        self._worker.failed.connect(self.failed)
        self._worker.renderedObject.connect(self.renderedBinary)
        self._started = False

    def start(self) -> None:
        if self._started:
            raise RuntimeError("spike already started")
        self._started = True
        self._thread.start()

    def request_frame(self, frame: int) -> None:
        if not self._thread.isRunning():
            raise RuntimeError("spike worker thread is not running")
        self._renderRequested.emit(int(frame))

    def shutdown(self, timeout_ms: int = 8000) -> dict[str, Any]:
        """Ask worker to close its own MLT session, then wait for its QThread to finish."""
        if self._started and self._thread.isRunning():
            self._shutdownRequested.emit()
            finished = self._thread.wait(timeout_ms)
            if not finished:
                raise TimeoutError("preview spike worker did not exit in time (thread deliberately not terminated)")
        info = self._worker.closed_info or {"session_present": self._worker._session is not None, "session_closed": False, "close_thread_id": None, "same_thread_as_create": False}
        info = dict(info)
        info["thread_finished"] = self._thread.isFinished()
        info["thread_running_after_wait"] = self._thread.isRunning()
        info["main_thread_id"] = self.main_thread_id
        return info
