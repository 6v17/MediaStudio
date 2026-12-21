from __future__ import annotations
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import re
import pytest
from PySide6.QtGui import QImage
from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.media_import import import_media
from mediastudio.core.media_library import missing_media_assets, relink_media_asset
from mediastudio.core.project import FrameRate, MediaAsset, Project, ProjectSettings
from mediastudio.core.project_lifecycle import create_blank_project
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.engines.mlt.media_probe import probe_media
from mediastudio.ui.timeline_window import TimelineHost


def _make_tone(tmp_path: Path, seconds: float = 1.5) -> Path:
    wav = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=330:duration={seconds}", "-c:a", "pcm_s16le", str(wav)], check=True)
    return wav


def _probe_json(path: Path) -> dict:
    return json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


def test_audio_only_probe_import_canonical_json_and_relink(tmp_path: Path) -> None:
    wav = _make_tone(tmp_path)
    probed = probe_media(wav)
    assert probed.kind == "audio" and probed.supported and probed.audio_codec == "pcm_s16le" and probed.audio_sample_rate == 44100 and probed.audio_channels == 1
    project = create_blank_project("Audio first")
    imported = import_media(project, [wav], probe_media, id_factory=lambda: "asset_tone")
    asset = imported.project.media_assets[0]
    assert (asset.kind, asset.width, asset.height, asset.has_audio, asset.duration_frames) == ("audio", 0, 0, True, 45)
    assert asset.frame_rate == imported.project.settings.frame_rate
    assert "kind" in asset.to_dict() and asset.to_dict()["kind"] == "audio"
    # Existing video JSON shape stays byte-for-byte compatible (no kind key required).
    legacy_video = MediaAsset(id="asset_video", name="V", path="v.mp4", duration_frames=240, frame_rate=FrameRate(30, 1), width=1280, height=720)
    assert "kind" not in legacy_video.to_dict() and MediaAsset.from_dict(legacy_video.to_dict()) == legacy_video
    path = tmp_path / "audio.project.json"; imported.project.save(path)
    loaded = Project.load(path, check_files=True)
    assert loaded == imported.project and loaded.media_assets[0].to_dict()["kind"] == "audio"
    # Audio-only assets cannot be put on video tracks; audio track requires and accepts them.
    seq = loaded.active_sequence
    with pytest.raises(EditCommandError) as wrong_track:
        apply_clip_edit(loaded, seq.id, {"type": "addClip", "assetId": "asset_tone", "trackId": seq.tracks[0].id, "timelineStart": 0, "newClipId": "clip_bad_video"})
    assert wrong_track.value.code == "video_track_without_video"
    with pytest.raises(EditCommandError) as old_video_on_audio:
        apply_clip_edit(loaded, seq.id, {"type": "addClip", "assetId": "asset_tone", "trackId": seq.tracks[1].id, "timelineStart": -1, "newClipId": "negative"})
    assert old_video_on_audio.value.code == "invalid_frame"
    placed, changed = apply_clip_edit(loaded, seq.id, {"type": "addClip", "assetId": "asset_tone", "trackId": seq.tracks[1].id, "timelineStart": 0, "newClipId": "clip_tone"})
    assert changed and placed.get_sequence(seq.id).duration_frames == 45
    assert placed.active_sequence.audio_tracks[0].clips[0].source_out == 45
    # Missing audio source is detectable and relink uses audio duration under the stored project grid.
    moved = tmp_path / "tone_moved.wav"; wav.rename(moved)
    missing = imported.project
    assert len(missing_media_assets(missing, tmp_path)) == 1
    relinked, updated = relink_media_asset(missing, "asset_tone", moved, probe_media)
    assert updated.kind == "audio" and updated.duration_frames == 45 and missing_media_assets(relinked, tmp_path) == []


def test_audio_only_sequence_real_mlt_black_preview_mix_and_mp4_export(tmp_path: Path) -> None:
    wav = _make_tone(tmp_path)
    project = import_media(create_blank_project("Audio render"), [wav], probe_media, id_factory=lambda: "asset_tone").project
    seq = project.active_sequence
    project, _ = apply_clip_edit(project, seq.id, {"type": "addClip", "assetId": "asset_tone", "trackId": seq.audio_tracks[0].id, "timelineStart": 0, "newClipId": "clip_tone"})
    path = tmp_path / "audio.project.json"; project.save(path)
    loaded = Project.load(path, check_files=True)
    session = MltProjectCompiler(preview_width=320).compile(loaded)
    try:
        assert session.info.total_frames == 45 and session.info.has_audio is True
        packet = session.render(20)
        assert (packet.width, packet.height) == (320, 180)
        r, g, b, a = packet.rgba[:4]
        assert (r, g, b, a) == (0, 0, 0, 255)  # real black video base for audio-only sequence
        out = tmp_path / "audio_only.mp4"
        assert session.export(out) == 0
        probe = _probe_json(out)
        codecs = {s["codec_type"]: s["codec_name"] for s in probe["streams"]}
        assert codecs == {"video": "h264", "audio": "aac"} and abs(float(probe["format"]["duration"]) - 1.5) < 0.15
        analysis = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(out), "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        match = re.search(r"mean_volume: ([-\d.]+) dB", analysis.stderr)
        assert match and float(match.group(1)) > -40.0, analysis.stderr[-800:]
    finally:
        session.close()
    host = TimelineHost(loaded, project_path=path, playhead_frame=10, preview_width=240)
    try:
        assert host.current_snapshot["media_health"]["count"] == 0 and host.session is not None
        loaded_preview = json.loads(host.getPreview()); assert loaded_preview["frame"] == 10 and loaded_preview["data_url"].startswith("data:image/png;base64,")
    finally:
        host.close()
