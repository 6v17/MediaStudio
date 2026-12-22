"""Phase 1.8.4-7A: structural eligibility/planner contracts; no builder or MLT renderer."""

from __future__ import annotations

import copy
from dataclasses import FrozenInstanceError, dataclass, fields, is_dataclass, replace
import json
from pathlib import Path

import pytest

from mediastudio.core.project import (
    Clip,
    FrameRate,
    MediaAsset,
    Project,
    ProjectSettings,
    Sequence,
    Track,
    TrackKind,
    Transition,
)
from mediastudio.engines.mlt.audio_export_plan import (
    MODEL_SHAPE_VERSION,
    PLANNER_SCHEMA,
    AudioExportMode,
    AudioExportPolicy,
    AudioExportReason,
    classify_audio_export,
    plan_audio_export,
)


FPS = FrameRate(30, 1)


def _audio_asset(asset_id: str = "asset_audio", *, path: str = "unused.wav", duration: int = 30) -> MediaAsset:
    return MediaAsset(id=asset_id, name="audio", path=path, duration_frames=duration, frame_rate=FPS, width=0, height=0, has_audio=True, kind="audio")


def _video_asset(asset_id: str = "asset_video", *, has_audio: bool = False, duration: int = 30) -> MediaAsset:
    return MediaAsset(id=asset_id, name="video", path="unused.mp4", duration_frames=duration, frame_rate=FPS, width=320, height=180, has_audio=has_audio, kind="video")


def _clip(asset_id: str, clip_id: str, *, start: int = 0, source_in: int = 0, source_out: int | None = None) -> Clip:
    return Clip(id=clip_id, asset_id=asset_id, timeline_start=start, source_in=source_in, source_out=source_out if source_out is not None else 30)


def _track(track_id: str, kind: TrackKind, *clips: Clip, enabled: bool = True) -> Track:
    return Track(id=track_id, name=track_id, kind=kind, clips=list(clips), enabled=enabled)


def _project(tracks: list[Track], assets: list[MediaAsset], *, sample_rate: int = 48_000, sequence_id: str = "seq_test") -> Project:
    sequence = Sequence(id=sequence_id, name="Planner fixture", frame_rate=FPS, width=1280, height=720, audio_sample_rate=sample_rate, tracks=tracks)
    return Project(id="project_test", name="Planner fixture", settings=ProjectSettings(frame_rate=FPS, audio_sample_rate=sample_rate), media_assets=assets, sequences=[sequence], active_sequence_id=sequence_id)


def _with_video(project: Project) -> Project:
    clone = copy.deepcopy(project)
    video = _video_asset()
    clone.media_assets.append(video)
    clone.sequences[0].tracks.append(_track("track_video", TrackKind.VIDEO, _clip("asset_video", "clip_video")))
    return clone


def test_s1_pure_audio_without_real_video_track_is_eligible():
    p = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset()])
    before = p.to_json()
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.S1_AUDIO_ONLY
    assert plan.reason is AudioExportReason.S1_PURE_AUDIO
    assert plan.audio_graph_eligible and not plan.video_placeholder_required
    assert plan.eligibility.issues == ()
    assert plan.enabled_audio_track_ids == ("track_audio",)
    assert plan.enabled_video_track_ids == ()
    assert plan.audio_asset_ids == ("asset_audio",)
    assert plan.video_asset_ids == ()
    assert plan.max_video_source_out is None
    assert plan.total_frames == 30 and (plan.fps_num, plan.fps_den) == (30, 1)
    assert plan.sample_rate == 48_000
    assert plan.runtime_preconditions == ("media_files_accessible", "decode_profile_authorized")
    assert plan.planner_schema == PLANNER_SCHEMA and plan.model_shape_version == MODEL_SHAPE_VERSION
    assert classify_audio_export(p) == plan.eligibility
    assert p.to_json() == before


def test_s1_ignores_empty_and_disabled_video_tracks_but_records_them():
    p = _project(
        [
            _track("track_video_empty", TrackKind.VIDEO),
            _track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio")),
            _track("track_video_disabled", TrackKind.VIDEO, _clip("asset_video", "clip_video"), enabled=False),
        ],
        [_audio_asset(), _video_asset()],
    )
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.S1_AUDIO_ONLY
    assert plan.enabled_video_track_ids == ()
    assert plan.ignored_video_track_ids == ("track_video_empty", "track_video_disabled")
    assert plan.video_asset_ids == ()
    assert plan.video_placeholder_required is False


def test_s2_requires_real_video_assets_and_reports_placeholder_metadata():
    p = _project(
        [
            _track("track_video", TrackKind.VIDEO, _clip("asset_video", "clip_video")),
            _track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio")),
        ],
        [_video_asset(has_audio=True), _audio_asset()],
    )
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.S2_VIDEO_PLACEHOLDER
    assert plan.reason is AudioExportReason.S2_REAL_VIDEO
    assert plan.audio_graph_eligible and plan.video_placeholder_required
    assert plan.enabled_audio_track_ids == ("track_audio",)
    assert plan.enabled_video_track_ids == ("track_video",)
    assert plan.video_asset_ids == ("asset_video",)
    assert plan.audio_asset_ids == ("asset_audio",)
    assert plan.max_video_source_out == 30
    assert plan.runtime_preconditions == ("media_files_accessible", "decode_profile_authorized", "video_placeholder_materializable")


def test_av_asset_is_retained_as_audio_source_but_not_a_required_audio_asset_rule_violation():
    p = _project(
        [
            _track("track_video", TrackKind.VIDEO, _clip("asset_av", "clip_video")),
            _track("track_audio", TrackKind.AUDIO, _clip("asset_av", "clip_audio")),
        ],
        [_video_asset("asset_av", has_audio=True)],
    )
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.S2_VIDEO_PLACEHOLDER
    assert plan.audio_asset_ids == ("asset_av",)
    assert plan.video_asset_ids == ("asset_av",)


@pytest.mark.parametrize("audio_track", [
    _track("track_audio_empty", TrackKind.AUDIO),
    _track("track_audio_disabled", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"), enabled=False),
    None,
])
def test_silent_when_no_enabled_nonempty_audio_track(audio_track):
    tracks = [_track("track_video", TrackKind.VIDEO, _clip("asset_video", "clip_video"))]
    if audio_track is not None:
        tracks.append(audio_track)
    p = _project(tracks, [_video_asset(), _audio_asset()])
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.SILENT
    assert plan.reason is AudioExportReason.SILENT_NO_AUDIO_TRACKS
    assert not plan.audio_graph_eligible and plan.eligibility.is_silent
    assert not plan.needs_legacy_fallback
    assert plan.runtime_preconditions == ()
    assert plan.enabled_audio_track_ids == ()
    # Silent has no audio graph even if video tracks exist; no placeholder is planned.
    assert plan.video_placeholder_required is False


def test_unsupported_enabled_video_track_with_audio_only_asset_is_explicit():
    p = _project(
        [
            _track("track_video", TrackKind.VIDEO, _clip("asset_audio", "bad_video_clip")),
            _track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio")),
        ],
        [_audio_asset()],
    )
    # Project.validate unexpectedly accepts this in the canonical model; planner must not.
    assert p.issues() == []
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.UNSUPPORTED
    assert plan.reason is AudioExportReason.UNSUPPORTED_VIDEO_TRACK_ASSET
    assert plan.needs_legacy_fallback and not plan.audio_graph_eligible
    assert any("tracks[0].clips[0]" in issue.path for issue in plan.eligibility.issues)
    assert plan.video_placeholder_required is False


def test_unsupported_sample_rate_falls_back_only_for_audible_plans():
    p = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset()], sample_rate=44_100)
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.UNSUPPORTED
    assert plan.reason is AudioExportReason.UNSUPPORTED_AUDIO_SAMPLE_RATE
    assert plan.needs_legacy_fallback and plan.audio_graph_eligible is False
    silent = _project([_track("track_video", TrackKind.VIDEO, _clip("asset_video", "clip_video"))], [_video_asset()], sample_rate=44_100)
    assert plan_audio_export(silent).mode is AudioExportMode.SILENT


def test_track_count_policy_is_conservative_and_explicitly_overridable():
    audio_tracks = [_track(f"ta{i}", TrackKind.AUDIO, _clip("asset_audio", f"ca{i}")) for i in range(4)]
    p = _project(audio_tracks, [_audio_asset()])
    plan = plan_audio_export(p)
    assert plan.reason is AudioExportReason.UNSUPPORTED_AUDIO_TRACK_COUNT
    assert plan.needs_legacy_fallback
    widened = plan_audio_export(p, policy=AudioExportPolicy(max_audio_tracks=4))
    assert widened.mode is AudioExportMode.S1_AUDIO_ONLY
    assert len(widened.enabled_audio_track_ids) == 4

    video_tracks = [_track(f"tv{i}", TrackKind.VIDEO, _clip("asset_video", f"cv{i}")) for i in range(4)]
    q = _project(video_tracks + [_track("ta", TrackKind.AUDIO, _clip("asset_audio", "ca"))], [_video_asset(), _audio_asset()])
    assert plan_audio_export(q).reason is AudioExportReason.UNSUPPORTED_VIDEO_TRACK_COUNT
    assert plan_audio_export(q, policy=AudioExportPolicy(max_video_tracks=4)).mode is AudioExportMode.S2_VIDEO_PLACEHOLDER


def test_invalid_project_is_rejected_not_repaired():
    p = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset()])
    p.sequences[0].tracks[0].clips[0].asset_id = "asset_missing"
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.UNSUPPORTED
    assert plan.reason is AudioExportReason.INVALID_PROJECT
    assert plan.needs_legacy_fallback and plan.eligibility.issues
    assert "asset_missing" in " ".join(issue.message for issue in plan.eligibility.issues)
    pure_video_audio_track = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_video_only", "clip_audio"))], [_video_asset("asset_video_only")])
    assert plan_audio_export(pure_video_audio_track).reason is AudioExportReason.INVALID_PROJECT


def test_schema_version_and_sequence_selection_are_explicit_reason_codes():
    base = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "ca"))], [_audio_asset()])
    old = copy.deepcopy(base)
    old.schema_version = 999
    plan = plan_audio_export(old)
    assert plan.reason is AudioExportReason.UNSUPPORTED_SCHEMA_VERSION
    assert plan.source_digest is None  # rejected before any serialization
    assert plan_audio_export(base, sequence_id="seq_missing").reason is AudioExportReason.SEQUENCE_NOT_FOUND
    no_sequences = copy.deepcopy(base)
    no_sequences.sequences.clear()
    no_sequences.active_sequence_id = None
    assert plan_audio_export(no_sequences).reason is AudioExportReason.NO_SEQUENCES
    multi = copy.deepcopy(base)
    second = copy.deepcopy(multi.sequences[0])
    second.id = "seq_second"
    second.name = "Other"
    for track in second.tracks:
        track.id = "second_" + track.id
        for clip in track.clips:
            clip.id = "second_" + clip.id
    multi.sequences.append(second)
    multi.active_sequence_id = None
    assert plan_audio_export(multi).reason is AudioExportReason.SEQUENCE_SELECTION_REQUIRED
    chosen = plan_audio_export(multi, sequence_id="seq_second")
    assert chosen.mode is AudioExportMode.S1_AUDIO_ONLY
    assert chosen.sequence_id == "seq_second" and chosen.sequence_name == "Other"
    active = copy.deepcopy(multi)
    active.active_sequence_id = "seq_test"
    assert plan_audio_export(active).sequence_id == "seq_test"


def test_unknown_model_shape_fails_closed_without_mutation_or_renderer_import():
    p = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset()])
    @dataclass
    class FutureClip(Clip):
        speed: float = 1.0
    original = p.sequences[0].tracks[0].clips[0]
    p.sequences[0].tracks[0].clips[0] = FutureClip(**vars(original), speed=2.0)
    before = p.to_json()
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.UNSUPPORTED
    assert plan.reason is AudioExportReason.UNSUPPORTED_MODEL_SHAPE
    assert any("FutureClip" in issue.message for issue in plan.eligibility.issues)
    assert plan.source_digest is None and plan.audio_graph_eligible is False
    assert p.to_json() == before
    wrong = plan_audio_export(object())  # runtime boundary: never mutate/guess a non-Project shape
    assert wrong.reason is AudioExportReason.UNSUPPORTED_MODEL_SHAPE
    assert wrong.eligibility.issues[0].path == "project"


def test_plan_is_immutable_value_without_project_or_list_references_and_digest_is_stable():
    p = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset()])
    snapshot = copy.deepcopy(p)
    before_hash = hash(p.to_json())
    first = plan_audio_export(p)
    second = plan_audio_export(p)
    assert first == second and hash(first) == hash(second)
    assert first.source_digest and len(first.source_digest) == 64
    assert first.plan_id and len(first.plan_id) == 64 and first.plan_id != first.source_digest
    assert p.to_json() == snapshot.to_json() and hash(p.to_json()) == before_hash
    assert p == snapshot and p.to_dict() == snapshot.to_dict()
    with pytest.raises(FrozenInstanceError):
        first.mode  # type: ignore[misc]
        first.mode = AudioExportMode.SILENT  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        first.eligibility.mode = AudioExportMode.SILENT  # type: ignore[misc]
    # Value plan contains no Project object or mutable list/tuple element reference to the input.
    for item in fields(first):
        value = getattr(first, item.name)
        assert not isinstance(value, Project)
        if isinstance(value, tuple):
            assert all(isinstance(element, str) for element in value)
    serialized = first.to_dict()
    serialized["enabled_audio_track_ids"].append("MUTATED")  # type: ignore[union-attr]
    assert first.enabled_audio_track_ids == ("track_audio",)
    assert json.loads(json.dumps(first.to_dict()))["eligibility"]["mode"] == "s1_audio_only"
    changed = copy.deepcopy(p)
    changed.name = "Different content"
    assert plan_audio_export(changed).source_digest != first.source_digest
    assert plan_audio_export(changed).plan_id != first.plan_id


def test_structural_plan_is_not_decode_profile_authorization():
    # Unknown/lossy codecs cannot be authorized from model fields alone. 7A
    # deliberately returns a structural S1 plus an explicit runtime precondition.
    p = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset(path="unknown_profile.m4a")])
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.S1_AUDIO_ONLY
    assert "decode_profile_authorized" in plan.runtime_preconditions
    assert plan.to_dict()["runtime_preconditions"] == ["media_files_accessible", "decode_profile_authorized"]


def test_policy_normalizes_to_real_frozenset_and_validates_track_limits():
    rates = [48_000, 44_100]
    policy = AudioExportPolicy(allowed_sample_rates=rates, max_audio_tracks=4, max_video_tracks=5)
    rates.append(96_000)  # caller's mutable list cannot mutate the policy
    assert isinstance(policy.allowed_sample_rates, frozenset)
    assert policy.allowed_sample_rates == frozenset({48_000, 44_100})
    assert hash(policy)
    with pytest.raises(FrozenInstanceError):
        policy.allowed_sample_rates.add(96_000) if hasattr(policy.allowed_sample_rates, "add") else None
        policy.max_audio_tracks = 10  # type: ignore[misc]
    for bad_rates in ([], set(), {0}, {-1}, {48_000.0}, {True}, {"48000"}, "48000"):
        with pytest.raises((TypeError, ValueError)):
            AudioExportPolicy(allowed_sample_rates=bad_rates)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        AudioExportPolicy(allowed_sample_rates=None)  # type: ignore[arg-type]
    for name in ("max_audio_tracks", "max_video_tracks"):
        for bad in (0, -1, -100):
            with pytest.raises(ValueError):
                AudioExportPolicy(**{name: bad})
        for bad in (True, 1.5, "3", None):
            with pytest.raises(TypeError):
                AudioExportPolicy(**{name: bad})


def test_plan_stores_policy_snapshot_and_plan_id_changes_when_policy_changes():
    p = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset()])
    default = plan_audio_export(p)
    widened = plan_audio_export(p, policy=AudioExportPolicy(allowed_sample_rates=[48_000, 44_100], max_audio_tracks=7))
    assert default.mode is widened.mode is AudioExportMode.S1_AUDIO_ONLY
    assert default.source_digest == widened.source_digest
    assert default.policy.allowed_sample_rates == frozenset({48_000})
    assert widened.policy.allowed_sample_rates == frozenset({48_000, 44_100})
    assert widened.policy.max_audio_tracks == 7
    assert isinstance(widened.policy.allowed_sample_rates, frozenset)
    assert widened.plan_id != default.plan_id
    assert widened.to_dict()["policy"] == {"allowed_sample_rates": [44_100, 48_000], "max_audio_tracks": 7, "max_video_tracks": 3}
    assert plan_audio_export(p, policy=default.policy).plan_id == default.plan_id


def test_policy_override_is_explicitly_traced_for_nondefault_sample_rate_and_tracks():
    p44 = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset()], sample_rate=44_100)
    assert plan_audio_export(p44).reason is AudioExportReason.UNSUPPORTED_AUDIO_SAMPLE_RATE
    custom = AudioExportPolicy(allowed_sample_rates={44_100})
    widened = plan_audio_export(p44, policy=custom)
    assert widened.mode is AudioExportMode.S1_AUDIO_ONLY
    assert widened.policy is custom and widened.policy.allowed_sample_rates == frozenset({44_100})
    assert widened.to_dict()["policy"]["allowed_sample_rates"] == [44_100]


def test_bad_field_value_is_rejected_by_validation_without_trying_to_serialize():
    p = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset()])
    bad_name = object()
    p.name = bad_name  # field shape is valid; its value is not JSON serializable
    assert p.issues()  # content validation catches it before any digest attempt
    with pytest.raises(TypeError):
        p.to_json()
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.UNSUPPORTED
    assert plan.reason is AudioExportReason.INVALID_PROJECT
    assert plan.needs_legacy_fallback and not plan.audio_graph_eligible
    assert plan.source_digest is None
    assert plan.eligibility.issues[0].code == "invalid_project"
    assert plan.eligibility.issues[0].path == "project.name"
    # Same deterministic rejection and no attempted Project repair/mutation.
    assert plan_audio_export(p) == plan
    assert p.name is bad_name
    assert plan.policy == AudioExportPolicy()


def test_serialization_failure_after_validation_returns_explicit_unsupported_without_raising(monkeypatch):
    p = _project([_track("track_audio", TrackKind.AUDIO, _clip("asset_audio", "clip_audio"))], [_audio_asset()])
    assert p.issues() == []
    def broken_to_json():
        return object()  # shape/content validation passed, serializer produced an invalid value
    monkeypatch.setattr(p, "to_json", broken_to_json)
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.UNSUPPORTED
    assert plan.reason is AudioExportReason.UNSUPPORTED_PROJECT_SERIALIZATION
    assert plan.needs_legacy_fallback and not plan.audio_graph_eligible
    assert plan.source_digest is None
    issue = plan.eligibility.issues[0]
    assert issue.code == "unsupported_project_serialization" and issue.path == "project"
    assert "TypeError" in issue.message and "object" in issue.message
    assert plan_audio_export(p) == plan
    assert plan.policy == AudioExportPolicy()


def test_reserved_transitions_are_recorded_as_ignored_not_as_audio_support():
    p = _project(
        [
            _track(
                "track_audio",
                TrackKind.AUDIO,
                _clip("asset_audio", "clip_left", start=0, source_in=0, source_out=15),
                _clip("asset_audio", "clip_right", start=15, source_in=0, source_out=15),
            )
        ],
        [_audio_asset()],
    )
    p.sequences[0].transitions.append(Transition(id="transition_reserved", from_clip_id="clip_left", to_clip_id="clip_right", kind="dissolve", duration_frames=2))
    plan = plan_audio_export(p)
    assert plan.mode is AudioExportMode.S1_AUDIO_ONLY
    assert plan.ignored_transition_ids == ("transition_reserved",)
    assert plan.to_dict()["ignored_transition_ids"] == ["transition_reserved"]


def test_real_phase12_project_check_files_and_all_fields_are_readonly(phase12_project, repo_root: Path):
    p = phase12_project
    before = p.to_json()
    plan = plan_audio_export(p, check_files=True, base_dir=repo_root / "samples" / "phase12")
    assert plan.mode is AudioExportMode.S2_VIDEO_PLACEHOLDER
    assert plan.enabled_audio_track_ids == ("track_a1", "track_a2")
    assert plan.enabled_video_track_ids == ("track_v1", "track_v2", "track_v3")
    assert plan.audio_asset_ids == ("asset_a1", "asset_a2")
    assert plan.video_asset_ids == ("asset_v1", "asset_a1", "asset_a2")
    assert plan.max_video_source_out == 240
    assert plan.files_checked is True
    assert plan.runtime_preconditions == ("decode_profile_authorized", "video_placeholder_materializable")
    assert p.to_json() == before
