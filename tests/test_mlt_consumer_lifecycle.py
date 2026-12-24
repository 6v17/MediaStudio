"""Monitor/export consumer must explicitly stop() before its SWIG destructor."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from mediastudio.engines.mlt.compiler import MltProjectSession, ProjectCompileError


class _FakeConsumer:
    def __init__(self, props: dict, events: list[str], run_code: int) -> None:
        self.props = props
        self.events = events
        self.run_code = run_code
        self.target = ""

    def is_valid(self) -> bool:
        return True

    def set(self, key: str, value) -> int:
        self.props[key] = value
        if key == "target":
            self.target = str(value)
        return 0

    def connect(self, _tractor) -> int:
        self.events.append("connect")
        return 0

    def run(self) -> int:
        self.events.append("run")
        Path(self.target).write_bytes(b"x" * 128)
        return self.run_code

    def stop(self) -> int:
        self.events.append("stop")
        return 0

    def __del__(self) -> None:
        self.events.append("del")


class _FakeMlt:
    def __init__(self, events: list[str], run_code: int = 0) -> None:
        self.events = events
        self.run_code = run_code

    def Consumer(self, _profile, _service: str):
        return _FakeConsumer({}, self.events, self.run_code)


class _FakeTractor:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def set_speed(self, _speed: float) -> None:
        self.events.append("speed")

    def seek(self, _frame: int) -> None:
        self.events.append("seek")


def _session(events: list[str], run_code: int = 0) -> MltProjectSession:
    return MltProjectSession(
        mlt=_FakeMlt(events, run_code), profile=object(), tractor=_FakeTractor(events),
        info=SimpleNamespace(has_audio=True, width=1280, height=720, total_frames=240), audio_sample_rate=48000, owned=[],
    )


def test_export_audio_wav_stops_consumer_before_swig_destructor(tmp_path: Path) -> None:
    events: list[str] = []
    session = _session(events)
    session.export_audio_wav(tmp_path / "monitor.wav")
    assert events == ["speed", "seek", "connect", "run", "stop", "del"]
    assert (tmp_path / "monitor.wav").is_file()


def test_export_mp4_stops_consumer_before_swig_destructor(tmp_path: Path) -> None:
    events: list[str] = []
    session = _session(events)
    session.export(tmp_path / "export.mp4")
    assert events == ["speed", "seek", "connect", "run", "stop", "del"]
    assert (tmp_path / "export.mp4").is_file()


def test_failed_consumer_run_still_stops_before_destructor(tmp_path: Path) -> None:
    events: list[str] = []
    session = _session(events, run_code=7)
    with pytest.raises(ProjectCompileError, match="MLT audio monitor export returned 7"):
        session.export_audio_wav(tmp_path / "failed.wav")
    assert events == ["speed", "seek", "connect", "run", "stop", "del"]
    assert not (tmp_path / "failed.wav").exists()
