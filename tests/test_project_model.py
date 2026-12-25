"""Phase 1.1 contract tests for the canonical, MLT-independent project model."""

from __future__ import annotations

import copy
from dataclasses import replace
from fractions import Fraction
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from mediastudio.core.project import (
    CURRENT_SCHEMA_VERSION,
    Clip,
    ClipAudio,
    ClipTransform,
    FrameRate,
    MediaAsset,
    Project,
    ProjectFormatError,
    ProjectSettings,
    ProjectValidationError,
    Sequence,
    Track,
    TrackKind,
    Transition,
)


@pytest.fixture
def sample_project(primary_video: Path) -> Project:
    fps = FrameRate(30, 1)
    asset_v1 = MediaAsset(
        id="asset_v1",
        name="V1 Base",
        path=str(primary_video),
        duration_frames=240,
        frame_rate=fps,
        width=1280,
        height=720,
        has_audio=True,
    )
    asset_v2 = MediaAsset(
        id="asset_v2",
        name="V2 Overlay",
        path=str(primary_video),
        duration_frames=150,
        frame_rate=fps,
        width=1280,
        height=720,
        has_audio=False,
    )
    clip_a = Clip(
        id="clip_a", asset_id="asset_v1", timeline_start=0, source_in=0, source_out=120, name="Opening"
    )
    clip_b = Clip(
        id="clip_b", asset_id="asset_v1", timeline_start=120, source_in=130, source_out=240, name="Second"
    )
    clip_c = Clip(
        id="clip_c", asset_id="asset_v2", timeline_start=30, source_in=0, source_out=90, name="Overlay"
    )
    clip_d = Clip(
        id="clip_d", asset_id="asset_v1", timeline_start=0, source_in=10, source_out=110, name="Dialogue"
    )
    sequence = Sequence(
        id="sequence_main",
        name="Main Cut",
        frame_rate=fps,
        width=1280,
        height=720,
        audio_sample_rate=48_000,
        tracks=[
            Track(id="track_v1", name="V1", kind=TrackKind.VIDEO, clips=[clip_a, clip_b]),
            Track(id="track_v2", name="V2", kind=TrackKind.VIDEO, clips=[clip_c]),
            Track(id="track_a1", name="A1", kind=TrackKind.AUDIO, clips=[clip_d]),
        ],
        transitions=[
            Transition(
                id="transition_ab",
                from_clip_id="clip_a",
                to_clip_id="clip_b",
                kind="dissolve",
                duration_frames=10,
            )
        ],
    )
    return Project(
        id="project_demo",
        name="Phase 1.1 Demo",
        settings=ProjectSettings(width=1280, height=720, frame_rate=fps, audio_sample_rate=48_000),
        media_assets=[asset_v1, asset_v2],
        sequences=[sequence],
        active_sequence_id="sequence_main",
    )


def test_rational_frame_rate_is_exact_and_normalised() -> None:
    assert FrameRate(60, 2) == FrameRate(30, 1)
    assert FrameRate(60, 2).num == 30 and FrameRate(60, 2).den == 1
    ntsc = FrameRate(30_000, 1001)
    assert str(ntsc) == "30000/1001"
    assert ntsc.fps == pytest.approx(29.97002997)
    assert ntsc.seconds_for_frames(30_000) == Fraction(1001, 1)
    assert FrameRate(30, 1).seconds_for_frames(45) == Fraction(3, 2)
    assert FrameRate.from_dict(ntsc.to_dict()) == ntsc
    for bad in ((0, 1), (-30, 1), (30, 0), (30.0, 1), (True, 1), (30, "1")):
        with pytest.raises(ValueError):
            FrameRate(*bad)


def test_canonical_project_roundtrip_and_derived_time(sample_project: Project, tmp_path: Path) -> None:
    project = sample_project
    assert project.issues() == []
    sequence = project.active_sequence
    assert sequence is not None and sequence.id == "sequence_main"
    assert [track.name for track in sequence.video_tracks] == ["V1", "V2"]
    assert [track.name for track in sequence.audio_tracks] == ["A1"]
    assert sequence.duration_frames == 230
    assert sequence.seconds_for_frame(120) == Fraction(4, 1)
    clip_a, clip_b = sequence.get_track("track_v1").clips
    assert (clip_a.source_duration_frames, clip_a.timeline_end) == (120, 120)
    assert (clip_b.source_duration_frames, clip_b.timeline_end) == (110, 230)
    assert project.get_asset("asset_v1").duration_seconds == Fraction(8, 1)
    assert project.get_asset("asset_v1") is project.media_assets[0]

    raw = project.to_json()
    assert list(json.loads(raw)) == [
        "schema_version", "id", "name", "settings", "active_sequence_id", "media_assets", "sequences",
    ]
    assert raw.lstrip().startswith("{") and "<mlt" not in raw and "<tractor" not in raw
    loaded = Project.from_dict(json.loads(raw))
    assert loaded == project
    assert loaded.to_json() == raw
    out = tmp_path / "phase1-project.json"
    project.save(out)
    assert Project.load(out) == project
    # Sequence duration is derived, never persisted as a redundant field.
    assert "duration_frames" not in json.loads(raw)["sequences"][0]
    assert Sequence(name="Empty", frame_rate=FrameRate(30, 1)).duration_frames == 0


def test_move_and_trim_semantics_on_two_separate_frame_axes(sample_project: Project) -> None:
    original = sample_project.sequences[0].get_track("track_v1").clips[0]
    assert original.timeline_start == 0 and original.source_in == 0 and original.source_out == 120
    # Move: only the Sequence-frame placement changes.
    moved = replace(original, timeline_start=50)
    assert (moved.timeline_start, moved.source_in, moved.source_out, moved.timeline_end) == (50, 0, 120, 170)
    # Trim the left edge in place by 10 frames: advance both source_in and the
    # placement so the right edge (timeline_end=120) stays put.
    left_trimmed = replace(original, timeline_start=10, source_in=10)
    assert (
        left_trimmed.timeline_start,
        left_trimmed.source_in,
        left_trimmed.source_out,
        left_trimmed.timeline_end,
    ) == (10, 10, 120, 120)
    # Trim the right edge: only exclusive source_out changes.
    right_trimmed = replace(original, source_out=90)
    assert (
        right_trimmed.timeline_start,
        right_trimmed.source_in,
        right_trimmed.source_out,
        right_trimmed.timeline_end,
    ) == (0, 0, 90, 90)


def test_check_files_is_optional_and_resolves_relative_to_project_dir(
    sample_project: Project, repo_root: Path, tmp_path: Path
) -> None:
    sample_project.validate(check_files=True, base_dir=repo_root)
    sample_project.media_assets[0] = replace(sample_project.media_assets[0], path=str(tmp_path / "gone.mp4"))
    with pytest.raises(ProjectValidationError, match="media_missing"):
        sample_project.validate(check_files=True, base_dir=repo_root)
    # Pure data validation (the default) does not touch the filesystem.
    assert sample_project.issues() == []
    sample_project.media_assets[0] = replace(sample_project.media_assets[0], path="samples/v1_base.mp4")
    sample_project.validate(check_files=True, base_dir=repo_root)


def _raw(sample_project: Project) -> dict:
    return copy.deepcopy(sample_project.to_dict())


def test_json_format_rejects_wrong_version_bad_types_and_unknown_fields(sample_project: Project) -> None:
    wrong_version = _raw(sample_project)
    wrong_version["schema_version"] = 2
    with pytest.raises(ProjectFormatError, match="unsupported version 2"):
        Project.from_dict(wrong_version)
    float_frames = _raw(sample_project)
    float_frames["sequences"][0]["tracks"][0]["clips"][0]["timeline_start"] = 1.5
    with pytest.raises(ProjectFormatError, match=r"timeline_start: expected an integer"):
        Project.from_dict(float_frames)
    missing_field = _raw(sample_project)
    del missing_field["sequences"][0]["tracks"][0]["clips"][0]["source_out"]
    with pytest.raises(ProjectFormatError, match="missing required field.*source_out"):
        Project.from_dict(missing_field)
    unknown_field = _raw(sample_project)
    unknown_field["sequences"][0]["tracks"][0]["clips"][0]["speed"] = 2.0
    with pytest.raises(ProjectFormatError, match="unknown field.*speed"):
        Project.from_dict(unknown_field)


def test_a_document_carries_every_field_and_says_its_version_once(sample_project: Project) -> None:
    document = _raw(sample_project)
    clip = document["sequences"][0]["tracks"][0]["clips"][0]
    # A field does not disappear because it holds a default.
    assert clip["transform"] == ClipTransform().to_dict() and clip["audio"] == ClipAudio().to_dict()
    assert document["media_assets"][0]["kind"] == "video"
    assert document["sequences"][0]["subtitles"] == []
    # Nor may one be left out.
    at = r"project\.sequences\[0\]\.tracks\[0\]\.clips\[0\]"
    for field in ("transform", "audio", "name"):
        without = _raw(sample_project)
        del without["sequences"][0]["tracks"][0]["clips"][0][field]
        with pytest.raises(ProjectFormatError, match=at + r": missing required field.*" + field):
            Project.from_dict(without)
    for field in ("volume", "fade_in_frames", "fade_out_frames"):
        without = _raw(sample_project)
        del without["sequences"][0]["tracks"][0]["clips"][0]["audio"][field]
        with pytest.raises(ProjectFormatError, match=at + r"\.audio: missing required field.*" + field):
            Project.from_dict(without)
    without = _raw(sample_project)
    del without["media_assets"][0]["kind"]
    with pytest.raises(ProjectFormatError, match=r"media_assets\[0\]: missing required field.*kind"):
        Project.from_dict(without)
    # The version is said once: the second marker documents once carried is an unknown field now.
    with pytest.raises(ProjectFormatError, match="project: unknown field.*schema"):
        Project.from_dict({**_raw(sample_project), "schema": "mediastudio.project"})
def _replace_asset(p: Project, index: int, **changes) -> None:
    p.media_assets[index] = replace(p.media_assets[index], **changes)


def _duplicate_asset_id(p: Project) -> None:
    _replace_asset(p, 1, id="asset_v1")


def _asset_fps_mismatch(p: Project) -> None:
    _replace_asset(p, 0, frame_rate=FrameRate(25, 1))


def _asset_bad_duration(p: Project) -> None:
    _replace_asset(p, 0, duration_frames=0)


def _clip_overlap(p: Project) -> None:
    p.sequences[0].tracks[0].clips[1].timeline_start = 110


def _clip_unsorted(p: Project) -> None:
    p.sequences[0].tracks[0].clips.reverse()


def _duplicate_transition(p: Project) -> None:
    seq = p.sequences[0]
    seq.transitions.append(replace(seq.transitions[0], id="transition_dup"))


@pytest.mark.parametrize(
    ("mutator", "expected_code"),
    [
        pytest.param(_duplicate_asset_id, "duplicate_id", id="duplicate-asset-id"),
        pytest.param(_asset_fps_mismatch, "frame_rate_mismatch", id="asset-fps-must-match-sequence"),
        pytest.param(_asset_bad_duration, "media_assets[0].duration_frames", id="asset-duration-positive"),
        pytest.param(lambda p: setattr(p.sequences[0].tracks[0].clips[0], "asset_id", "asset_missing"), "references unknown asset", id="clip-unknown-asset"),
        pytest.param(lambda p: setattr(p.sequences[0].tracks[0].clips[0], "source_out", 241), "exceeds asset.duration_frames", id="source-out-bounds"),
        pytest.param(lambda p: setattr(p.sequences[0].tracks[0].clips[0], "source_out", 0), "exclusive and must be > source_in", id="source-out-exclusive"),
        pytest.param(lambda p: setattr(p.sequences[0].tracks[0].clips[0], "source_in", -1), "source_in: must be >= 0", id="negative-source-in"),
        pytest.param(lambda p: setattr(p.sequences[0].tracks[0].clips[0], "timeline_start", -1), "timeline_start: must be >= 0", id="negative-timeline-start"),
        pytest.param(_clip_overlap, "clip_overlap", id="same-track-overlap"),
        pytest.param(_clip_unsorted, "clip_order", id="clips-must-be-sorted"),
        pytest.param(lambda p: setattr(p.sequences[0].tracks[2].clips[0], "asset_id", "asset_v2"), "audio_track_without_audio", id="audio-track-needs-audio"),
        pytest.param(lambda p: setattr(p.sequences[0].tracks[2], "id", "track_v1"), "duplicate_id", id="duplicate-track-id"),
        pytest.param(lambda p: setattr(p.sequences[0].tracks[1].clips[0], "id", "clip_a"), "duplicate_id", id="duplicate-clip-id"),
        pytest.param(lambda p: setattr(p, "active_sequence_id", "sequence_missing"), "active_sequence_id", id="active-sequence-must-exist"),
        pytest.param(lambda p: setattr(p.sequences[0], "width", 1279), "positive even integer", id="sequence-even-dimensions"),
        pytest.param(lambda p: setattr(p.sequences[0], "audio_sample_rate", 0), "audio_sample_rate", id="sample-rate-positive"),
        pytest.param(lambda p: setattr(p, "settings", replace(p.settings, width=0)), "settings.width", id="project-settings-valid"),
        pytest.param(lambda p: setattr(p.sequences[0].transitions[0], "from_clip_id", "missing"), "references unknown clip", id="transition-unknown-clip"),
        pytest.param(lambda p: setattr(p.sequences[0].transitions[0], "to_clip_id", "clip_c"), "transition_track", id="transition-same-track"),
        pytest.param(lambda p: setattr(p.sequences[0].tracks[0].clips[1], "timeline_start", 130), "transition_not_adjacent", id="transition-adjacent-clips"),
        pytest.param(lambda p: setattr(p.sequences[0].transitions[0], "duration_frames", 111), "exceeds shorter adjacent clip length", id="transition-duration-bounded"),
        pytest.param(_duplicate_transition, "transition_duplicate", id="transition-pair-unique"),
    ],
)
def test_model_rejects_ambiguous_or_invalid_timeline(
    sample_project: Project, mutator, expected_code: str
) -> None:
    broken = copy.deepcopy(sample_project)
    mutator(broken)
    issues = broken.issues()
    assert any(expected_code in issue for issue in issues), (expected_code, issues)
    with pytest.raises(ProjectValidationError):
        broken.validate()


def test_model_import_does_not_load_mlt_or_qt() -> None:
    root = Path(__file__).resolve().parents[1]
    code = (
        "import sys; import mediastudio.core.project as p; "
        "assert p.CURRENT_SCHEMA_VERSION == 1; "
        "assert 'mlt7' not in sys.modules and 'PySide6' not in sys.modules; print('independent')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
    )
    assert result.stdout.strip() == "independent"


def test_checked_in_example_is_canonical_and_resolves_its_fixture_files(repo_root: Path) -> None:
    path = repo_root / "docs" / "project-model.example.json"
    project = Project.load(path, check_files=True)
    assert project.schema_version == CURRENT_SCHEMA_VERSION
    sequence = project.active_sequence
    assert sequence is not None
    assert sequence.id == "sequence_main" and sequence.duration_frames == 240
    assert [track.kind for track in sequence.tracks] == [TrackKind.VIDEO, TrackKind.VIDEO, TrackKind.AUDIO]
    assert sequence.transitions[0].from_clip_id == "clip_intro"
