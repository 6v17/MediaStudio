"""Export parameters: what may be asked for, how it reaches the encoder, and what comes out."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from mediastudio.core.export_settings import ExportSettings, ExportSettingsError
from mediastudio.core.media_engine import ExportResult, PlaybackState
from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import MltProjectCompiler, MltProjectSession
from mediastudio.engines.mlt.project_engine import MltProjectEngine

H264_DEFAULTS = {
    "format": "mp4", "vcodec": "libx264", "preset": "veryfast", "crf": "20", "pix_fmt": "yuv420p",
    "real_time": "-1", "movflags": "+faststart", "acodec": "aac", "ab": "192k", "ar": "48000",
}


class _Consumer:
    def __init__(self) -> None:
        self.settings: dict[str, str] = {}
        self.target = ""

    def is_valid(self) -> bool:
        return True

    def set(self, key: str, value) -> int:
        self.settings[key] = str(value)
        if key == "target":
            self.target = str(value)
        return 0

    def connect(self, _tractor) -> int:
        return 0

    def run(self) -> int:
        Path(self.target).write_bytes(b"\0" * 4096)
        return 0

    def stop(self) -> int:
        return 0


def _session(consumer: _Consumer, *, has_audio: bool = True, size: tuple[int, int] = (1280, 720)) -> MltProjectSession:
    return MltProjectSession(
        mlt=SimpleNamespace(Consumer=lambda _profile, _service: consumer), profile=object(),
        tractor=SimpleNamespace(set_speed=lambda _speed: None, seek=lambda _frame: None),
        info=SimpleNamespace(has_audio=has_audio, width=size[0], height=size[1]), audio_sample_rate=48_000, owned=[],
    )


def _consumer_settings(tmp_path: Path, settings: ExportSettings | None = None, **session_kwargs) -> dict[str, str]:
    consumer = _Consumer()
    _session(consumer, **session_kwargs).export(tmp_path / "out.mp4", settings)
    consumer.settings.pop("target")                     # the partial file name carries the process id
    return consumer.settings


def _short(project: Project) -> Project:
    """The demo with one video track cut to its first second."""
    sequence = project.sequences[0]
    video = next(track for track in sequence.tracks if track.kind.value == "video")
    video = replace(video, clips=[replace(video.clips[0], source_out=30)])
    return replace(project, sequences=[replace(sequence, tracks=[video])], active_sequence_id=sequence.id)


def _ffprobe(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        pytest.skip("ffprobe is required")
    raw = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "stream=codec_name,codec_type,width,height,bit_rate:format=duration", "-of", "json", str(path)],
        capture_output=True, check=True,
    ).stdout
    return {stream["codec_type"]: stream for stream in json.loads(raw.decode("utf-8"))["streams"]}


# -- the value object ----------------------------------------------------------
def test_defaults_are_the_settings_every_export_used_to_have(tmp_path: Path) -> None:
    assert _consumer_settings(tmp_path) == H264_DEFAULTS
    assert _consumer_settings(tmp_path, ExportSettings()) == H264_DEFAULTS


def test_settings_reach_the_encoder(tmp_path: Path) -> None:
    settings = ExportSettings(video_codec="libx265", preset="slow", crf=26, audio_bitrate_kbps=96, height=1080)
    assert _consumer_settings(tmp_path, settings) == {
        **H264_DEFAULTS, "vcodec": "libx265", "preset": "slow", "crf": "26", "ab": "96k", "width": "1920", "height": "1080",
    }
    # Only the height was given: the width follows the sequence's shape.
    assert _consumer_settings(tmp_path, ExportSettings(width=640))["height"] == "360"
    # Without an audio track nothing about audio is sent, whatever the bitrate.
    silent = _consumer_settings(tmp_path, ExportSettings(audio_bitrate_kbps=96), has_audio=False)
    assert silent["an"] == "1" and not {"acodec", "ab", "ar"} & set(silent)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("video_codec", "h264_qsv"),            # not installed everywhere, and where it is not, MLT crashes
        ("video_codec", "libx264 "),
        ("preset", "no_such_preset"),
        ("crf", 52),
        ("crf", -1),
        ("crf", 20.0),
        ("crf", True),
        ("audio_bitrate_kbps", 0),
        ("audio_bitrate_kbps", 8),
        ("width", 641),                          # odd sizes cannot be encoded, and MLT crashes on them
        ("height", 1079),
        ("width", -2),
    ],
)
def test_what_the_encoder_cannot_render_is_refused_before_mlt_sees_it(field: str, value) -> None:
    with pytest.raises(ExportSettingsError):
        ExportSettings(**{field: value})
    with pytest.raises(ExportSettingsError):
        ExportSettings.from_dict({field: value})


def test_output_size_follows_the_sequence_unless_told_otherwise() -> None:
    assert ExportSettings().output_size(1280, 720) == (1280, 720)
    assert ExportSettings(height=1080).output_size(1280, 720) == (1920, 1080)
    assert ExportSettings(width=640).output_size(1920, 1080) == (640, 360)
    assert ExportSettings(width=1920, height=1080).output_size(1280, 720) == (1920, 1080)
    assert ExportSettings(height=720).output_size(1920, 1080) == (1280, 720)
    with pytest.raises(ExportSettingsError, match="does not keep the shape"):
        ExportSettings(width=1080, height=1080).output_size(1280, 720)
    with pytest.raises(ExportSettingsError, match="at least 2 pixels"):
        ExportSettings(width=2).output_size(1280, 720)


def test_settings_read_from_json(tmp_path: Path) -> None:
    assert ExportSettings.from_dict({}) == ExportSettings()
    assert ExportSettings.from_dict({"video_codec": "libx265", "height": 1080}) == ExportSettings(video_codec="libx265", height=1080)
    assert ExportSettings.from_dict({"crf": 18}).to_dict() == {
        "video_codec": "libx264", "preset": "veryfast", "crf": 18, "audio_bitrate_kbps": 192, "width": 0, "height": 0,
    }
    with pytest.raises(ExportSettingsError, match="unknown field"):
        ExportSettings.from_dict({"codec": "libx265"})
    with pytest.raises(ExportSettingsError, match="expected an integer"):
        ExportSettings.from_dict({"crf": "20"})
    with pytest.raises(ExportSettingsError, match="expected an object"):
        ExportSettings.from_dict([{}])
    with pytest.raises(ExportSettingsError, match="width must be even"):
        ExportSettings.from_dict({"width": 641})

    good = tmp_path / "settings.json"
    good.write_text('{"video_codec": "libx265", "crf": 24}', encoding="utf-8-sig")     # as Windows editors save it
    assert ExportSettings.load(good) == ExportSettings(video_codec="libx265", crf=24)
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ExportSettingsError, match="cannot read export settings"):
        ExportSettings.load(broken)
    with pytest.raises(ExportSettingsError, match="cannot read export settings"):
        ExportSettings.load(tmp_path / "missing.json")


# -- real files ------------------------------------------------------------------
def test_exports_come_out_as_asked(phase12_project: Project, tmp_path: Path) -> None:
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required")
    compiler = MltProjectCompiler(preview_width=320)
    hevc = compiler.compile(_short(phase12_project))
    try:
        assert hevc.export(tmp_path / "hevc.mp4", ExportSettings(video_codec="libx265", crf=24)) == 0
    finally:
        hevc.close()
    small = compiler.compile(_short(phase12_project))
    try:
        assert small.export(tmp_path / "small.mp4", ExportSettings(height=360)) == 0
    finally:
        small.close()
    full = compiler.compile(phase12_project)
    try:
        assert full.export(tmp_path / "audio.mp4", ExportSettings(audio_bitrate_kbps=64)) == 0
    finally:
        full.close()

    assert _ffprobe(tmp_path / "hevc.mp4")["video"]["codec_name"] == "hevc"
    video = _ffprobe(tmp_path / "small.mp4")["video"]
    assert (int(video["width"]), int(video["height"])) == (640, 360)
    audio = _ffprobe(tmp_path / "audio.mp4")["audio"]
    assert 40_000 < int(audio["bit_rate"]) < 90_000


def test_export_worker_takes_the_parameters_from_a_file(repo_root: Path, tmp_path: Path) -> None:
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required")
    samples = repo_root / "samples" / "phase12"
    settings = tmp_path / "导出参数.json"
    settings.write_text(json.dumps({"video_codec": "libx265", "height": 360, "audio_bitrate_kbps": 64}), encoding="utf-8")
    output, status = tmp_path / "out.mp4", tmp_path / "status.json"
    command = [
        sys.executable, "-m", "mediastudio.export_worker", "--snapshot", str(samples / "phase12_demo.project.json"),
        "--base-dir", str(samples), "--sequence-id", "seq_phase12_demo", "--output", str(output),
        "--status", str(status), "--export-settings", str(settings),
    ]
    # Run from an unrelated directory: the worker must not depend on where it is started.
    done = subprocess.run(command, cwd=tmp_path, capture_output=True, timeout=180)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert json.loads(status.read_text(encoding="utf-8"))["stage"] == "done"
    streams = _ffprobe(output)
    assert streams["video"]["codec_name"] == "hevc"
    assert (int(streams["video"]["width"]), int(streams["video"]["height"])) == (640, 360)
    assert int(streams["audio"]["bit_rate"]) < 90_000

    settings.write_text('{"preset": "no_such_preset"}', encoding="utf-8")
    subprocess.run(command, cwd=tmp_path, capture_output=True, timeout=180)
    failed = json.loads(status.read_text(encoding="utf-8"))
    assert failed["stage"] == "failed" and failed["code"] == "export_settings_invalid"


class _Recorder:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.results: list[ExportResult] = []
        self.errors: list[str] = []

    def on_frame(self, _packet) -> None: ...
    def on_state_changed(self, _state: PlaybackState, _position: int) -> None: ...
    def on_composition_loaded(self, _info) -> None: ...
    def on_export_finished(self, result: ExportResult) -> None:
        self.results.append(result)
        self.event.set()

    def on_engine_error(self, message: str) -> None:
        self.errors.append(message)
        self.event.set()


def test_engine_exports_with_the_given_parameters(phase12_project: Project, tmp_path: Path) -> None:
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required")
    recorder = _Recorder()
    engine = MltProjectEngine(preview_width=160, sequence_id="seq_p12")
    engine.set_listener(recorder)
    engine.start(_short(phase12_project))
    try:
        engine.export_video(str(tmp_path / "engine.mp4"), settings=ExportSettings(video_codec="libx265", width=640))
        assert recorder.event.wait(60), "no export result within 60 s"
    finally:
        engine.close()
    assert not recorder.errors, recorder.errors
    [result] = recorder.results
    assert result.ok and result.size_bytes == (tmp_path / "engine.mp4").stat().st_size
    video = _ffprobe(tmp_path / "engine.mp4")["video"]
    assert (video["codec_name"], int(video["width"]), int(video["height"])) == ("hevc", 640, 360)
