"""Formal encoder adapter pixel/rollback tests (Phase 1.8.3-B)."""
from __future__ import annotations
import base64
from copy import deepcopy
import hashlib
import json
import time
from pathlib import Path

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QImage
import pytest

from mediastudio.core.project import Project
from mediastudio.preview.encoder import SUPPORTED_ENCODERS, encode_png_fast_rgba, encode_png_qt_rgba, encode_preview_png, validate_encoder_name
from mediastudio.ui.timeline_window import TimelineHost

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"


def _synthetic_rgba(width=96, height=40) -> bytes:
    data = bytearray()
    for y in range(height):
        for x in range(width):
            data.extend(((x * 3 + y * 5) % 256, (x * 7 + y * 2) % 256, (x + y * 11) % 256, 255))
    return bytes(data)


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait(predicate, label: str, timeout=15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate(): return
        _pump(10)
    raise AssertionError(f"timeout waiting for {label}")


def test_fast_and_qt_png_adapters_decode_to_identical_rgba_pixels() -> None:
    rgba = _synthetic_rgba(); width = 96; height = 40
    assert SUPPORTED_ENCODERS == ("qt", "fast_zlib") and validate_encoder_name("fast_zlib") == "fast_zlib"
    qt_png = encode_png_qt_rgba(rgba, width, height)
    fast_png = encode_png_fast_rgba(rgba, width, height, 1)
    assert qt_png != fast_png and qt_png.startswith(b"\x89PNG\r\n\x1a\n") and fast_png.startswith(b"\x89PNG\r\n\x1a\n")
    for encoded in (qt_png, fast_png):
        image = QImage.fromData(encoded, "PNG")
        assert not image.isNull() and (image.width(), image.height()) == (width, height)
        converted = image.convertToFormat(QImage.Format_RGBA8888)
        decoded = bytes(converted.constBits())
        assert decoded == rgba and hashlib.sha256(decoded).hexdigest() == hashlib.sha256(rgba).hexdigest()
    assert encode_preview_png(rgba, width, height, "fast_zlib") == fast_png
    assert encode_preview_png(rgba, width, height, "qt") == qt_png
    for bad in (("other", lambda: validate_encoder_name("other")), ("bad width", lambda: encode_png_fast_rgba(rgba, 0, height)), ("bad length", lambda: encode_png_fast_rgba(rgba[:-1], width, height)), ("bad level", lambda: encode_png_fast_rgba(rgba, width, height, 10))):
        with pytest.raises(ValueError):
            bad[1]()
    with pytest.raises(ValueError):
        encode_png_qt_rgba(rgba[:-1], width, height)


def _host(project: Project, encoder: str) -> tuple[TimelineHost, list[dict]]:
    host = TimelineHost(deepcopy(project), base_dir=BASE, playhead_frame=75, preview_width=320, preview_pipeline="formal", preview_encoder=encoder)
    frames: list[dict] = []
    host.previewChanged.connect(lambda raw: frames.append(json.loads(raw)))
    _wait(lambda: bool(frames) and bool(frames[-1].get("ticket")), f"{encoder} formal initial frame")
    return host, frames


def test_formal_host_encoder_selection_pixels_equal_and_explicit_qt_rollback(qapp, phase12_project: Project) -> None:
    fast_host, fast_frames = _host(phase12_project, "fast_zlib")
    try:
        assert fast_host._preview_encoder == "fast_zlib" and fast_frames[-1].get("encoder") == "fast_zlib"
        assert json.loads(fast_host.getPreviewPipelineState())["preview_encoder"] == "fast_zlib" and json.loads(fast_host.getPreview())["encoder"] == "fast_zlib"
        fast_png = base64.b64decode(fast_frames[-1]["data_url"].split(",", 1)[1]); fast_sha = hashlib.sha256(fast_png).hexdigest()
    finally:
        fast_host.close()
    qt_host, qt_frames = _host(phase12_project, "qt")
    try:
        assert qt_host._preview_encoder == "qt" and qt_frames[-1].get("encoder") == "qt"
        assert json.loads(qt_host.getPreview())["encoder"] == "qt"
        qt_png = base64.b64decode(qt_frames[-1]["data_url"].split(",", 1)[1]); qt_sha = hashlib.sha256(qt_png).hexdigest()
    finally:
        qt_host.close()
    assert fast_sha != qt_sha and fast_png != qt_png
    fast_image = QImage.fromData(fast_png, "PNG").convertToFormat(QImage.Format_RGBA8888)
    qt_image = QImage.fromData(qt_png, "PNG").convertToFormat(QImage.Format_RGBA8888)
    assert bytes(fast_image.constBits()) == bytes(qt_image.constBits())
    assert hashlib.sha256(bytes(fast_image.constBits())).hexdigest() == fast_frames[-1]["rgba_sha256"] == qt_frames[-1]["rgba_sha256"]
    assert fast_host._formal_closed_info["thread_finished"] and qt_host._formal_closed_info["thread_finished"]
    assert fast_host._formal_closed_info["live_sessions"] == qt_host._formal_closed_info["live_sessions"] == 0
