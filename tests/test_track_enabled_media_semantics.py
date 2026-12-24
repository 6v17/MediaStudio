"""G6.3 stage 3: real MLT media semantics for Track.enabled."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import wave

import numpy as np
import pytest

from mediastudio.core.project import ProjectValidationError
from mediastudio.engines.mlt.compiler import MltProjectCompiler, ProjectCompileError
from mediastudio.ui.timeline_window import TimelineHost

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"


def _track(project, track_id):
    return next(t for s in project.sequences for t in s.tracks if t.id == track_id)


def _compile(project):
    return MltProjectCompiler(preview_width=320).compile(project)


def _center_rgb(session, frame: int = 75) -> tuple[int, int, int]:
    packet = session.render(frame, width=64, height=36)
    image = np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4)
    return tuple(int(v) for v in image[packet.height // 2, packet.width // 2, :3])


def _is_blue(rgb: tuple[int, int, int]) -> bool:
    r, g, b = rgb
    return b > 200 and 80 < g < 140 and r < 70


def _is_green(rgb: tuple[int, int, int]) -> bool:
    r, g, b = rgb
    return g > 140 and r < 90 and b < 120


def test_disabled_video_track_is_excluded_from_composition_and_exposes_lower_layer(
        phase12_project) -> None:
    baseline = deepcopy(phase12_project)
    session = _compile(baseline)
    try:
        assert _is_green(_center_rgb(session, 75))
        assert [t.track_id for t in session.info.tracks] == [
            "track_a1", "track_a2", "track_v1", "track_v2", "track_v3"]
    finally:
        session.close()

    disabled = deepcopy(phase12_project)
    _track(disabled, "track_v3").enabled = False
    session = _compile(disabled)
    try:
        assert _is_blue(_center_rgb(session, 75))
        assert [t.track_id for t in session.info.tracks] == [
            "track_a1", "track_a2", "track_v1", "track_v2"]
        assert "track_v3" in session.info.disabled_or_empty_track_ids
        assert session.info.total_frames == 240 and session.info.has_audio
    finally:
        session.close()

    all_video_disabled = deepcopy(phase12_project)
    for track_id in ("track_v1", "track_v2", "track_v3"):
        _track(all_video_disabled, track_id).enabled = False
    session = _compile(all_video_disabled)
    try:
        assert _center_rgb(session, 75) == (0, 0, 0)
        assert [t.kind for t in session.info.tracks] == ["audio", "audio"]
        assert session.info.total_frames == 240
    finally:
        session.close()


def _analyze_wav(path: Path) -> dict[str, float]:
    with wave.open(str(path), "rb") as wav:
        channels = wav.getnchannels()
        rate = wav.getframerate()
        raw = wav.readframes(wav.getnframes())
    audio = np.frombuffer(raw, dtype="<i2").reshape(-1, channels)[:, 0].astype(float)
    spectrum = np.abs(np.fft.rfft(audio))
    freqs = np.fft.rfftfreq(len(audio), 1.0 / rate)
    def band_peak(target: float) -> float:
        band = spectrum[(freqs >= target - 5) & (freqs <= target + 5)]
        return float(band.max())
    return {
        "peak440": band_peak(440.0),
        "peak660": band_peak(660.0),
        "rms": float(np.sqrt(np.mean(audio * audio))),
    }


def _export_wav(project, path: Path) -> None:
    session = _compile(project)
    try:
        session.export_audio_wav(path)
    finally:
        session.close()


def test_disabled_audio_tracks_removed_from_main_audio_mix(phase12_project, tmp_path: Path) -> None:
    baseline = deepcopy(phase12_project)
    path = tmp_path / "baseline.wav"
    _export_wav(baseline, path)
    analysis = _analyze_wav(path)
    assert analysis["peak440"] > 10_000_000 and analysis["peak660"] > 10_000_000

    without_a1 = deepcopy(phase12_project)
    _track(without_a1, "track_a1").enabled = False
    session = _compile(without_a1)
    try:
        assert session.info.audio_track_count == 1
        assert [t.track_id for t in session.info.tracks if t.kind == "audio"] == ["track_a2"]
        assert session.info.audio_mix_transition_count == 0 and session.info.has_audio
        path = tmp_path / "without_a1.wav"
        session.export_audio_wav(path)
    finally:
        session.close()
    analysis = _analyze_wav(path)
    assert analysis["peak660"] > 10_000_000
    assert analysis["peak440"] < analysis["peak660"] * 0.05

    without_a2 = deepcopy(phase12_project)
    _track(without_a2, "track_a2").enabled = False
    session = _compile(without_a2)
    try:
        assert [t.track_id for t in session.info.tracks if t.kind == "audio"] == ["track_a1"]
        path = tmp_path / "without_a2.wav"
        session.export_audio_wav(path)
    finally:
        session.close()
    analysis = _analyze_wav(path)
    assert analysis["peak440"] > 10_000_000
    assert analysis["peak660"] < analysis["peak440"] * 0.05


def test_all_audio_disabled_rejects_wav_and_exports_mp4_without_audio_stream(
        phase12_project, tmp_path: Path) -> None:
    project = deepcopy(phase12_project)
    for track in project.active_sequence.audio_tracks:
        track.enabled = False
    session = _compile(project)
    try:
        assert session.info.has_audio is False
        assert session.info.audio_track_count == 0 and session.info.audio_mix_transition_count == 0
        assert [t.kind for t in session.info.tracks] == ["video", "video", "video"]
        wav = tmp_path / "should_not_exist.wav"
        with pytest.raises(ProjectCompileError, match="no enabled audio tracks"):
            session.export_audio_wav(wav)
        assert not wav.exists()
        mp4 = tmp_path / "audio_disabled.mp4"
        assert session.export(mp4) == 0
    finally:
        session.close()
    ffprobe = shutil.which("ffprobe")
    assert ffprobe
    probe = subprocess.run([ffprobe, "-v", "error", "-show_streams", "-of", "json", str(mp4)],
                           capture_output=True, text=True, check=True)
    streams = json.loads(probe.stdout)["streams"]
    assert [stream["codec_type"] for stream in streams] == ["video"]
    assert [stream["codec_name"] for stream in streams] == ["h264"]


def test_disabled_track_missing_media_still_fails_closed(phase12_project, tmp_path: Path) -> None:
    project = deepcopy(phase12_project)
    _track(project, "track_v3").enabled = False
    missing = tmp_path / "removed_a2.mp4"
    project.media_assets = [
        replace(asset, path=str(missing)) if asset.id == "asset_a2" else asset
        for asset in project.media_assets
    ]
    with pytest.raises(ProjectValidationError) as raised:
        _compile(project)
    assert "media_missing" in str(raised.value)
    assert not missing.exists()


def test_host_all_audio_disabled_is_silent_and_video_still_plays(qapp, phase12_project) -> None:
    host = TimelineHost(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=240)
    try:
        assert host._monitor_has_audio() is True
        original_key = host._monitor_key()
        for track_id in ("track_a1", "track_a2"):
            response = json.loads(host.setTrackEnabled(json.dumps(
                {"track_id": track_id, "enabled": False,
                 "base_revision": host.current_snapshot["revision"]})))
            assert response["ok"] and response["changed"]
            assert json.loads(host.getAudioMonitorStatus())["state"] == "idle"
        assert host._monitor_has_audio() is False
        assert host._monitor_key() != original_key
        assert host._monitor_proc is None and host._monitor_gen_proc is None
        started = json.loads(host.playbackCommand(json.dumps({"action": "play"})))
        assert started["ok"]
        assert json.loads(host.getPlayback())["state"] == "playing"
        status = json.loads(host.getAudioMonitorStatus())
        assert status["state"] == "silent"
        assert host._monitor_proc is None and host._monitor_gen_proc is None
        host.playbackCommand(json.dumps({"action": "pause"}))
    finally:
        host.close()
