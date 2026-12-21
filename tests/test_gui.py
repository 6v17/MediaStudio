from __future__ import annotations

from pathlib import Path
import time

from PySide6.QtCore import QTimer

from mediastudio.core.media_engine import PlaybackState
from mediastudio.core.project import OverlaySettings, ProjectModel
from mediastudio.ui.main_window import MainWindow, format_time


def qt_wait(app, predicate, timeout: float = 15.0) -> bool:
    end = time.perf_counter() + timeout
    while time.perf_counter() < end:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.004)
    app.processEvents()
    return bool(predicate())


def ready_window(app, window: MainWindow, timeout: float = 20.0) -> None:
    window.show()
    assert qt_wait(
        app,
        lambda: window.loaded
        and window.last_packet is not None
        and window.state == PlaybackState.PAUSED,
        timeout,
    ), (window.last_error, window.loaded, window.state)


def test_window_play_pause_scrub_overlay_export_and_close(
    qapp, project: ProjectModel, tmp_path: Path
) -> None:
    window = MainWindow(project)
    engine = window.engine
    ready_window(qapp, window)
    try:
        info = window.info
        assert info is not None and info.overlay is not None
        image = window.preview_widget.current_image()
        assert image is not None and (image.width(), image.height()) == (960, 540)
        assert window.last_packet is not None and window.last_packet.position == 0
        initial_rgba = window.last_packet.rgba
        assert window.timeline_slider.minimum() == 0
        assert window.timeline_slider.maximum() == 239
        assert window.time_label.text() == "00:00.000 / 00:08.000"
        assert window.btn_play.isEnabled() and not window.btn_pause.isEnabled()
        assert window.btn_stop.isEnabled() and window.btn_export.isEnabled()
        assert window._overlay_box.isEnabled()
        assert "7.43.0" not in window.runtime_label.text()
        assert "7.42.0" in window.runtime_label.text()
        assert window.runtime_label.text().count("7.42.0") >= 2
        assert "affine" in window.runtime_label.text()

        # Resizing only changes the presentation surface; the same RGBA frame
        # stays intact and is scaled with aspect ratio by PreviewWidget.
        window.resize(1100, 720)
        qapp.processEvents()
        small = window.preview_widget.size()
        window.resize(1480, 900)
        qapp.processEvents()
        large = window.preview_widget.size()
        assert large.width() > small.width() and large.height() > small.height()
        assert window.preview_widget.current_image().size() == image.size()

        window.btn_play.click()
        assert qt_wait(
            qapp,
            lambda: window.state == PlaybackState.PLAYING
            and window.last_packet is not None
            and window.last_packet.position >= 8,
            5.0,
        ), window.last_error
        assert not window.btn_play.isEnabled() and window.btn_pause.isEnabled()
        assert window.last_packet.position > 0
        assert window.last_packet.rgba != initial_rgba
        expected_clock = (
            f"{format_time(window.last_packet.time_ms)} / {format_time(window.last_packet.duration_ms)}"
        )
        assert window.time_label.text() == expected_clock
        assert window.timeline_slider.value() == window.last_packet.position

        window.btn_pause.click()
        assert qt_wait(
            qapp,
            lambda: window.state == PlaybackState.PAUSED
            and window.btn_play.isEnabled()
            and not window.btn_pause.isEnabled(),
            3.0,
        ), window.last_error
        paused_at = window.last_packet.position
        assert paused_at >= 8
        # Let the event loop run; paused means no further preview changes.
        end = time.perf_counter() + 0.25
        while time.perf_counter() < end:
            qapp.processEvents()
            time.sleep(0.01)
        assert window.last_packet.position == paused_at

        # Exercise every PIP slider through the same signal path as a user.
        for key, value in (
            ("x", 12),
            ("y", 56),
            ("width", 26),
            ("height", 26),
            ("opacity", 55),
        ):
            before = window.last_packet.rgba
            window._overlay_sliders[key].setValue(value)
            assert qt_wait(qapp, lambda b=before: window.last_packet.rgba != b, 4.0), (
                key,
                window.last_error,
            )
            assert window._overlay_values[key].text() == f"{value}%"
        settings = window._overlay_settings
        assert settings.x == 0.12 and settings.y == 0.56
        assert settings.width == 0.26 and settings.height == 0.26
        assert settings.opacity == 0.55
        assert window.last_packet.position == paused_at

        # Scrub while paused using the actual QSlider press/move/release path.
        window.timeline_slider.setSliderDown(True)
        window.timeline_slider.setValue(120)
        assert qt_wait(
            qapp,
            lambda: window.last_packet.position == 120,
            4.0,
        ), (window.last_packet.position, window.last_error)
        assert window.state == PlaybackState.PAUSED
        window.timeline_slider.setSliderDown(False)
        qapp.processEvents()
        assert window.timeline_slider.value() == 120
        assert window.time_label.text() == "00:04.000 / 00:08.000"

        # Export through the GUI method that the button calls after QFileDialog.
        out = tmp_path / "gui_export.mp4"
        ticks: list[float] = []
        timer = QTimer()
        timer.setInterval(50)
        timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
        timer.start()
        assert window.start_export(out) is True
        assert window.exporting
        assert not window.btn_play.isEnabled() and not window.btn_export.isEnabled()
        assert not window.timeline_slider.isEnabled()
        started = time.perf_counter()
        process_slices: list[float] = []
        while window.exporting and time.perf_counter() - started < 30.0:
            slice_start = time.perf_counter()
            qapp.processEvents()
            process_slices.append(time.perf_counter() - slice_start)
            time.sleep(0.01)
        timer.stop()
        elapsed = time.perf_counter() - started
        assert not window.exporting, "GUI never received the export result"
        assert window.last_error is None
        assert out.is_file() and out.stat().st_size > 100_000
        assert "导出完成" in window.message_label.text()
        assert "gui_export.mp4" in window.message_label.text()
        assert window.btn_play.isEnabled() and window.btn_export.isEnabled()
        assert window.timeline_slider.isEnabled()
        # The 8-second 720p export takes seconds; the Python/Qt event loop must
        # keep getting control throughout, proving it was not a blocking call.
        assert elapsed > 0.25
        assert len(process_slices) > 20
        assert max(process_slices) < 0.25
        assert len(ticks) >= 3
        assert window.info.total_frames == 240
    finally:
        window.close()
        qapp.processEvents()
    assert engine is not None and not engine.worker_alive


def test_single_video_window_is_usable_and_has_no_overlay_track(qapp, primary_video: Path) -> None:
    project = ProjectModel(primary=str(primary_video), overlay=None)
    window = MainWindow(project)
    engine = window.engine
    ready_window(qapp, window)
    try:
        assert window.info is not None and window.info.overlay is None
        assert window.panel_title.text() == "单视频 · V1"
        assert not window._overlay_box.isEnabled()
        assert all(label.text() == "—" for label in window._overlay_values.values())
        assert "V1" in window.runtime_label.text()
        assert "V2  " not in window.runtime_label.text()
        first = window.last_packet.rgba
        window.btn_play.click()
        assert qt_wait(
            qapp,
            lambda: window.last_packet.position >= 4 and window.last_packet.rgba != first,
            4.0,
        ), window.last_error
        assert window.state == PlaybackState.PLAYING
        window.btn_stop.click()
        assert qt_wait(
            qapp,
            lambda: window.state == PlaybackState.STOPPED
            and window.last_packet.position == 0
            and window.btn_play.isEnabled(),
            3.0,
        ), window.last_error
    finally:
        window.close()
        qapp.processEvents()
    assert engine is not None and not engine.worker_alive


def test_corrupt_file_surfaces_error_without_crashing_gui(
    qapp, tmp_path: Path
) -> None:
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"still not video")
    window = MainWindow(ProjectModel(primary=str(bad)))
    engine = window.engine
    try:
        window.show()
        assert qt_wait(qapp, lambda: window.last_error is not None, 15.0)
        assert "加载合成失败" in window.last_error
        assert not window.loaded
        assert not window.btn_play.isEnabled()
        assert not window.btn_export.isEnabled()
        assert "引擎错误" in window.state_pill.text()
        assert not window.preview_widget.isVisible() or window.preview_widget.current_image() is None
    finally:
        window.close()
        qapp.processEvents()
    assert engine is not None and not engine.worker_alive
