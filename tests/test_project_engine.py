"""Phase 1.2: asynchronous playback/Seek/export of canonical Projects."""

from __future__ import annotations

import copy
from pathlib import Path
import shutil
import subprocess
import threading
import time

import numpy as np
import pytest

from mediastudio.core.media_engine import ExportResult, FramePacket, PlaybackState
from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import CompiledProjectInfo
from mediastudio.engines.mlt.project_engine import MltProjectEngine


class Recorder:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.frames: list[FramePacket] = []
        self.frame_threads: list[str] = []
        self.infos: list[CompiledProjectInfo] = []
        self.states: list[tuple[PlaybackState, int]] = []
        self.exports: list[ExportResult] = []
        self.errors: list[str] = []

    def _notify(self) -> None:
        self.cond.notify_all()

    def on_frame(self, packet: FramePacket) -> None:
        with self.cond:
            self.frames.append(packet)
            self.frame_threads.append(threading.current_thread().name)
            self._notify()

    def on_composition_loaded(self, info: CompiledProjectInfo) -> None:
        with self.cond:
            self.infos.append(info)
            self._notify()

    def on_state_changed(self, state: PlaybackState, position: int) -> None:
        with self.cond:
            self.states.append((state, position))
            self._notify()

    def on_export_finished(self, result: ExportResult) -> None:
        with self.cond:
            self.exports.append(result)
            self._notify()

    def on_engine_error(self, message: str) -> None:
        with self.cond:
            self.errors.append(message)
            self._notify()

    def wait(self, predicate, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        with self.cond:
            while not predicate():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"timed out; frames={len(self.frames)} states={self.states[-3:]} "
                        f"errors={self.errors} exports={self.exports}"
                    )
                self.cond.wait(min(remaining, 0.1))

    @property
    def last_frame(self) -> FramePacket:
        with self.cond:
            return self.frames[-1]

    @property
    def last_state(self) -> tuple[PlaybackState, int]:
        with self.cond:
            return self.states[-1]


def _rgb(packet: FramePacket) -> tuple[float, float, float]:
    image = np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4)
    h, w = image.shape[:2]
    r, g, b = image[int(h * 0.35) : int(h * 0.65), int(w * 0.40) : int(w * 0.60), :3].mean(axis=(0, 1))
    return float(r), float(g), float(b)


def _expected_rgb(packet: FramePacket, color: str) -> None:
    r, g, b = _rgb(packet)
    if color == "base":
        assert 0 < r < 40 and 30 < g < 105 and 60 < b < 140, (r, g, b)
    elif color == "blue":
        assert b > 200 and 80 < g < 140 and r < 70, (r, g, b)
    elif color == "green":
        assert g > 140 and r < 90 and b < 120, (r, g, b)
    elif color == "black":
        assert (r, g, b) == (0.0, 0.0, 0.0), (r, g, b)
    else:
        raise AssertionError(color)


def _new_engine() -> MltProjectEngine:
    return MltProjectEngine(preview_width=480)


def test_engine_loads_compiled_info_plays_pauses_seeks_and_stops(
    phase12_project: Project,
) -> None:
    engine = _new_engine()
    rec = Recorder()
    engine.set_listener(rec)
    try:
        engine.start(phase12_project)
        rec.wait(lambda: bool(rec.infos) and bool(rec.frames) and rec.states[-1][0] == PlaybackState.PAUSED)
        info = rec.infos[0]
        assert isinstance(info, CompiledProjectInfo)
        assert (info.sequence_id, info.total_frames) == ("seq_p12", 240)
        assert (info.preview_width, info.preview_height) == (480, 270)
        assert info.audio_track_count == 2 and info.audio_mix_transition_count == 1
        assert rec.last_frame.position == 0 and (rec.last_frame.width, rec.last_frame.height) == (480, 270)
        _expected_rgb(rec.last_frame, "base")
        assert rec.errors == []
        assert all(name == "MediaStudio-MLT-Project" for name in rec.frame_threads)

        engine.play()
        rec.wait(lambda: rec.last_state[0] == PlaybackState.PLAYING and rec.last_frame.position >= 7)
        assert rec.last_frame.fps_num == 30 and rec.last_frame.fps_den == 1

        engine.pause()
        rec.wait(lambda: rec.last_state[0] == PlaybackState.PAUSED)
        count_after_pause = len(rec.frames)
        paused_position = rec.last_frame.position
        time.sleep(0.15)
        assert len(rec.frames) == count_after_pause
        assert rec.last_frame.position == paused_position

        for position, color in ((59, "blue"), (60, "green"), (120, "blue"), (150, "base"), (239, "base"), (0, "base")):
            engine.seek(position)
            rec.wait(lambda p=position: rec.last_frame.position == p)
            _expected_rgb(rec.last_frame, color)

        # Seeking while playing keeps the wall-clock playback running.
        engine.seek(30)
        rec.wait(lambda: rec.last_frame.position == 30)
        engine.play()
        rec.wait(lambda: rec.last_state[0] == PlaybackState.PLAYING and rec.last_frame.position >= 32)
        engine.seek(180)
        rec.wait(lambda: rec.last_frame.position >= 180)
        rec.wait(lambda: rec.last_frame.position > 180)
        assert rec.last_state[0] == PlaybackState.PLAYING

        engine.stop()
        rec.wait(lambda: rec.last_state == (PlaybackState.STOPPED, 0))
        rec.wait(lambda: rec.last_frame.position == 0)
        assert rec.errors == []
    finally:
        engine.close()
    assert not engine.worker_alive


def test_engine_async_export_after_seek_to_eof_has_audio_and_restores_frame(
    phase12_project: Project, tmp_path: Path
) -> None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        pytest.skip("ffprobe is required")
    engine = _new_engine()
    rec = Recorder()
    engine.set_listener(rec)
    out = tmp_path / "phase12_engine_export.mp4"
    try:
        engine.start(phase12_project)
        rec.wait(lambda: bool(rec.infos) and bool(rec.frames))
        for position in (60, 120, 30, 239):
            engine.seek(position)
            rec.wait(lambda p=position: rec.last_frame.position == p)
        before_export = len(rec.frames)
        started = time.perf_counter()
        engine.export_video(str(out))
        assert time.perf_counter() - started < 0.5  # dispatch is asynchronous, not the encode
        rec.wait(lambda: len(rec.exports) == 1, timeout=30)
        result = rec.exports[0]
        assert result.ok and result.return_code == 0 and result.error is None
        assert result.path == str(out) and result.size_bytes == out.stat().st_size and result.size_bytes > 300_000
        assert rec.errors == []
        # Preview is restored to the pre-export position after the worker export.
        rec.wait(lambda: len(rec.frames) > before_export and rec.last_frame.position == 239)
        assert rec.last_state[0] == PlaybackState.PAUSED
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "stream=codec_type,codec_name:format=duration", "-of", "json", str(out)],
            capture_output=True, text=True, check=True,
        )
        import json
        data = json.loads(probe.stdout)
        assert {(s["codec_type"], s["codec_name"]) for s in data["streams"]} == {("video", "h264"), ("audio", "aac")}
        assert float(data["format"]["duration"]) == pytest.approx(8.0, abs=0.05)
    finally:
        engine.close()
    assert not engine.worker_alive


def test_engine_reports_compile_error_and_recovers_with_valid_project(
    phase12_project: Project,
) -> None:
    invalid = copy.deepcopy(phase12_project)
    invalid.sequences[0].tracks = []
    engine = _new_engine()
    rec = Recorder()
    engine.set_listener(rec)
    try:
        engine.start(invalid)
        rec.wait(lambda: bool(rec.errors) and bool(rec.states) and rec.states[-1][0] == PlaybackState.STOPPED)
        assert "canonical project compile failed" in rec.errors[0].lower()
        assert "no clips" in rec.errors[0]
        assert rec.states[-1][0] == PlaybackState.STOPPED
        assert engine.worker_alive  # error must not kill the worker thread

        engine.start(phase12_project)
        rec.wait(lambda: bool(rec.infos) and bool(rec.frames) and rec.states[-1][0] == PlaybackState.PAUSED)
        assert rec.infos[-1].total_frames == 240
        _expected_rgb(rec.last_frame, "base")
    finally:
        engine.close()


def test_canonical_engine_does_not_accept_legacy_overlay_mutation(
    phase12_project: Project,
) -> None:
    engine = _new_engine()
    try:
        with pytest.raises(NotImplementedError, match="no editable PIP/transform"):
            engine.update_overlay(object())
    finally:
        engine.close()
