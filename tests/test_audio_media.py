from __future__ import annotations
from pathlib import Path
import subprocess
import pytest
from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.media_import import import_media
from mediastudio.core.media_library import missing_media_assets, relink_media_asset
from mediastudio.core.project import FrameRate, MediaAsset, Project
from mediastudio.core.project_lifecycle import create_blank_project
from mediastudio.engines.mlt.media_probe import probe_media


def _make_tone(tmp_path: Path, seconds: float = 1.5) -> Path:
    wav = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=330:duration={seconds}", "-c:a", "pcm_s16le", str(wav)], check=True)
    return wav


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
