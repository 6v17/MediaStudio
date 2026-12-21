from __future__ import annotations
import hashlib
import json
from pathlib import Path
import threading
import time
from PySide6.QtCore import QEventLoop, QTimer
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.experiments.preview_worker_spike import PreviewWorkerSpike


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait_for(events: list[tuple[str, dict]], kind: str, timeout: float = 25.0) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for event_kind, payload in events:
            if event_kind == "failed":
                raise AssertionError(f"spike worker failed: {payload}")
            if event_kind == kind:
                return payload
        _pump(20)
    raise AssertionError(f"spike timeout waiting for {kind}: {events}")


def test_worker_qthread_owns_mlt_session_pixels_match_main_baseline_and_closes_same_thread(qapp, phase12_project) -> None:
    root = Path(__file__).resolve().parents[1]
    main_thread = threading.get_native_id()
    events: list[tuple[str, dict]] = []
    callback_threads: list[int] = []
    spike = PreviewWorkerSpike(phase12_project, base_dir=str(root / "samples/phase12"), sequence_id=phase12_project.active_sequence_id, preview_width=640)
    spike.ready.connect(lambda raw: (events.append(("ready", json.loads(raw))), callback_threads.append(threading.get_native_id())))
    spike.rendered.connect(lambda raw: (events.append(("rendered", json.loads(raw))), callback_threads.append(threading.get_native_id())))
    spike.failed.connect(lambda raw: events.append(("failed", json.loads(raw))))
    spike.start()
    ready = _wait_for(events, "ready")
    assert ready["owner_thread_id"] != main_thread and ready["total_frames"] == 240 and (ready["preview_width"], ready["preview_height"]) == (640, 360)
    worker_frames = []
    for frame in (0, 75, 239):
        events.clear(); spike.request_frame(frame); result = _wait_for(events, "rendered")
        assert result["worker_thread_id"] == ready["owner_thread_id"] and result["frame"] == frame
        assert result["png_bytes"] > 0 and result["base64_chars"] > result["png_bytes"] and result["render_ms"] > 0 and result["encode_ms"] > 0
        worker_frames.append(result)
    closed = spike.shutdown(8000)
    assert closed["session_closed"] and closed["same_thread_as_create"] and closed["thread_finished"] and not closed["thread_running_after_wait"]
    assert closed["close_thread_id"] == closed["owner_thread_id"] == ready["owner_thread_id"]
    assert callback_threads == [main_thread] * len(callback_threads)
    # Correctness oracle: a main-thread baseline is created only after worker and its session are fully closed.
    baseline = MltProjectCompiler(preview_width=640).compile(phase12_project, sequence_id=phase12_project.active_sequence_id, base_dir=root / "samples/phase12")
    try:
        for result in worker_frames:
            packet = baseline.render(result["frame"])
            assert hashlib.sha256(packet.rgba).hexdigest() == result["rgba_sha256"]
            assert (packet.width, packet.height) == (result["width"], result["height"])
    finally:
        baseline.close()


def test_worker_repeated_create_render_close_lifecycle_has_no_surviving_thread_or_session(qapp, phase12_project) -> None:
    root = Path(__file__).resolve().parents[1]
    main_thread = threading.get_native_id()
    owner_threads = []
    for index in range(8):
        spike = PreviewWorkerSpike(phase12_project, base_dir=str(root / "samples/phase12"), sequence_id=phase12_project.active_sequence_id, preview_width=320)
        events: list[tuple[str, dict]] = []
        spike.ready.connect(lambda raw, events=events: events.append(("ready", json.loads(raw))))
        spike.rendered.connect(lambda raw, events=events: events.append(("rendered", json.loads(raw))))
        spike.failed.connect(lambda raw, events=events: events.append(("failed", json.loads(raw))))
        spike.start(); ready = _wait_for(events, "ready"); events.clear()
        frame = (index * 31) % 240; spike.request_frame(frame); rendered = _wait_for(events, "rendered")
        closed = spike.shutdown(8000)
        assert ready["owner_thread_id"] != main_thread and rendered["worker_thread_id"] == ready["owner_thread_id"]
        assert closed["session_closed"] and closed["same_thread_as_create"] and closed["close_thread_id"] == ready["owner_thread_id"]
        assert closed["thread_finished"] and not closed["thread_running_after_wait"]
        owner_threads.append(ready["owner_thread_id"])
    assert all(owner != main_thread for owner in owner_threads)
