from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import threading
import time

from mediastudio.core.media_engine import PlaybackState
from mediastudio.core.project import OverlaySettings, ProjectModel
from mediastudio.engines.mlt.adapter import MltMediaEngine


class Recorder:
    """Thread-safe EngineListener that records cross-thread callbacks."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.frames = []
        self.states = []
        self.infos = []
        self.exports = []
        self.errors = []
        self.callback_threads = set()

    def _enter(self) -> None:
        self.callback_threads.add(threading.current_thread().name)

    def on_frame(self, packet) -> None:
        with self.cond:
            self._enter()
            self.frames.append(packet)
            self.cond.notify_all()

    def on_state_changed(self, state, position) -> None:
        with self.cond:
            self._enter()
            self.states.append((state, position))
            self.cond.notify_all()

    def on_composition_loaded(self, info) -> None:
        with self.cond:
            self._enter()
            self.infos.append(info)
            self.cond.notify_all()

    def on_export_finished(self, result) -> None:
        with self.cond:
            self._enter()
            self.exports.append(result)
            self.cond.notify_all()

    def on_engine_error(self, message: str) -> None:
        with self.cond:
            self._enter()
            self.errors.append(message)
            self.cond.notify_all()

    def wait_for(self, predicate, timeout: float = 15.0) -> bool:
        with self.cond:
            return self.cond.wait_for(lambda: predicate(self), timeout=timeout)


def _ready(rec: Recorder, info_count: int = 1, timeout: float = 25.0) -> bool:
    return rec.wait_for(
        lambda r: (
            len(r.infos) >= info_count
            and len(r.frames) >= 1
            and len(r.states) >= 1
            and r.states[-1][0] == PlaybackState.PAUSED
        ),
        timeout,
    )


def test_worker_owns_mlt_play_pause_seek_overlay_stop_and_video_switch(
    project: ProjectModel,
) -> None:
    engine = MltMediaEngine()
    rec = Recorder()
    engine.set_listener(rec)
    try:
        engine.start(project)
        assert _ready(rec), (rec.errors, len(rec.infos), len(rec.frames), rec.states[-3:])
        assert rec.errors == []
        assert rec.callback_threads == {"MediaStudio-MLT"}
        info = rec.infos[-1]
        assert info.overlay is not None and info.total_frames == 240
        assert rec.frames[0].position == 0
        initial = rec.frames[0]

        engine.play()
        assert rec.wait_for(
            lambda r: any(s == PlaybackState.PLAYING for s, _ in r.states), 3.0
        )
        assert rec.wait_for(lambda r: r.frames[-1].position >= 10, 5.0), (
            "worker did not advance during play",
            rec.errors,
        )
        assert rec.states[-1][0] == PlaybackState.PLAYING
        positions = [p.position for p in rec.frames[-12:]]
        assert len(set(positions)) >= 5
        assert positions == sorted(positions)

        engine.pause()
        assert rec.wait_for(
            lambda r: r.states[-1][0] == PlaybackState.PAUSED, 3.0
        ), rec.errors
        paused_at = rec.frames[-1].position
        assert paused_at >= 10
        assert rec.states[-1][1] == paused_at
        count_paused = len(rec.frames)
        time.sleep(0.25)
        with rec.cond:
            assert len(rec.frames) == count_paused, "no frames should advance while paused"
            assert rec.states[-1][0] == PlaybackState.PAUSED

        engine.seek(137)
        assert rec.wait_for(
            lambda r: len(r.frames) > count_paused and r.frames[-1].position == 137,
            3.0,
        ), rec.errors
        seek_packet = rec.frames[-1]
        assert seek_packet.time_ms == round(137 * 1000 / 30)
        assert rec.states[-1][0] == PlaybackState.PAUSED

        # Update PIP parameters while paused: a new frame is returned at the
        # same position and its RGBA bytes really change.
        before = seek_packet.rgba
        n_before = len(rec.frames)
        engine.update_overlay(OverlaySettings(x=0.12, y=0.56, width=0.26, height=0.26, opacity=0.55))
        assert rec.wait_for(
            lambda r: len(r.frames) > n_before
            and r.frames[-1].position == 137
            and r.frames[-1].rgba != before,
            3.0,
        ), rec.errors
        assert rec.frames[-1].rgba != initial.rgba

        engine.stop()
        assert rec.wait_for(
            lambda r: r.states[-1][0] == PlaybackState.STOPPED
            and r.frames[-1].position == 0,
            3.0,
        ), rec.errors

        # Seek while playing must keep the clock running from the new position.
        engine.play()
        assert rec.wait_for(lambda r: r.frames[-1].position >= 4, 3.0), rec.errors
        engine.seek(180)
        assert rec.wait_for(
            lambda r: 180 <= r.frames[-1].position < 188, 3.0
        ), (rec.frames[-1].position, rec.errors)
        assert rec.states[-1][0] == PlaybackState.PLAYING

        # Switch clips while the old composition is playing. The old graph is
        # closed on the worker; the new composition starts paused at frame 0.
        second = ProjectModel(
            primary=str(Path(project.overlay).resolve()),
            overlay=None,
            title="pytest switched single clip",
        )
        engine.start(second)
        assert rec.wait_for(
            lambda r: len(r.infos) == 2
            and r.infos[-1].overlay is None
            and r.states[-1][0] == PlaybackState.PAUSED
            and r.frames[-1].position == 0,
            10.0,
        ), (rec.errors, len(rec.infos), rec.states[-3:], rec.frames[-1].position)
        assert rec.infos[-1].primary.path == second.primary
        assert rec.frames[-1].width == 960 and rec.frames[-1].height == 540
        assert rec.frames[-1].rgba != before
        assert rec.errors == []
        assert engine.worker_alive
        assert rec.callback_threads == {"MediaStudio-MLT"}
    finally:
        engine.close()
    assert not engine.worker_alive


def test_async_export_reports_success_and_restores_pause_frame(
    project: ProjectModel, tmp_path: Path
) -> None:
    engine = MltMediaEngine()
    rec = Recorder()
    engine.set_listener(rec)
    try:
        engine.start(project)
        assert _ready(rec), rec.errors
        first_rgba = rec.frames[0].rgba
        out = tmp_path / "engine_export.mp4"
        started = time.perf_counter()
        engine.export_video(str(out))
        assert time.perf_counter() - started < 0.1, "export_video must return promptly"
        assert rec.wait_for(lambda r: len(r.exports) == 1, 30.0), (
            rec.errors,
            len(rec.exports),
        )
        result = rec.exports[0]
        assert result.ok, result.error
        assert result.return_code == 0
        assert Path(result.path) == out.resolve()
        assert result.size_bytes == out.stat().st_size > 100_000
        assert result.elapsed_seconds > 0.2
        assert rec.errors == []
        # Export temporarily rewinds the tractor; the worker restores the
        # preview frame and keeps the paused position.
        assert rec.wait_for(lambda r: r.frames[-1].position == 0, 2.0)
        assert rec.frames[-1].rgba == first_rgba
        assert rec.states[-1][0] in {PlaybackState.PAUSED, PlaybackState.STOPPED}
    finally:
        engine.close()
    assert not engine.worker_alive


def test_corrupt_file_reports_error_and_worker_can_load_valid_video_again(
    project: ProjectModel, tmp_path: Path
) -> None:
    broken = tmp_path / "not_an_mp4.mp4"
    broken.write_bytes(b"not a media file at all")
    engine = MltMediaEngine()
    rec = Recorder()
    engine.set_listener(rec)
    try:
        engine.start(ProjectModel(primary=str(broken)))
        assert rec.wait_for(lambda r: len(r.errors) >= 1, 15.0)
        assert "加载合成失败" in rec.errors[-1]
        assert rec.wait_for(
            lambda r: r.states and r.states[-1][0] == PlaybackState.STOPPED, 3.0
        )
        assert rec.infos == [] and rec.frames == []
        assert engine.worker_alive, "a bad file must not kill the engine worker"

        engine.start(project)
        assert _ready(rec), (rec.errors, len(rec.infos), len(rec.frames))
        assert rec.errors and len(rec.infos) == 1 and rec.frames[0].position == 0
    finally:
        engine.close()
    assert not engine.worker_alive


def test_three_create_load_close_cycles_release_workers(project: ProjectModel) -> None:
    single = replace(project, overlay=None)
    for cycle in range(3):
        engine = MltMediaEngine()
        rec = Recorder()
        engine.set_listener(rec)
        engine.start(single)
        assert _ready(rec), (cycle, rec.errors)
        assert engine.worker_alive
        worker = engine._thread
        engine.close()
        assert not engine.worker_alive
        assert worker is not None and not worker.is_alive()
        assert rec.errors == []
        assert [state for state, _ in rec.states][-1] == PlaybackState.PAUSED

