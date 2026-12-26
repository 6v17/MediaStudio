"""ClipTransform validation and the command that sets it."""
from __future__ import annotations

from copy import deepcopy

import pytest

from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.project import ClipTransform, Project, ProjectValidationError
from mediastudio.core.project_lifecycle import set_track_enabled, set_track_locked

QUARTER = ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)


def _clip(project: Project, clip_id: str):
    return next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == clip_id)


def _track(project: Project, track_id: str):
    return next(t for s in project.sequences for t in s.tracks if t.id == track_id)


def test_single_transformed_clip_over_opaque_lower_is_valid(phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = QUARTER
    assert project.issues() == []
    assert project.validate() is None


def test_transformed_clips_may_be_on_screen_together(phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = QUARTER
    _clip(project, "clip_v3").transform = QUARTER
    assert project.issues() == []
    assert project.validate() is None


def test_a_gap_below_a_transform_is_valid(phase12_project: Project) -> None:
    gap_v1 = deepcopy(phase12_project)
    v1_clip = _track(gap_v1, "track_v1").clips[0]
    v1_clip.timeline_start = 200
    v1_clip.source_in = 0
    v1_clip.source_out = 30
    _clip(gap_v1, "clip_v2").transform = QUARTER
    assert gap_v1.issues() == []  # the transformed clip sits over the black background there

    gap_v2 = deepcopy(phase12_project)
    _track(gap_v2, "track_v2").clips[0].source_out = 30
    _clip(gap_v2, "clip_v3").transform = QUARTER
    assert gap_v2.issues() == []


def test_a_disabled_track_is_no_layer_but_keeps_its_data(phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = QUARTER
    _clip(project, "clip_v3").transform = QUARTER
    assert project.issues() == []
    _track(project, "track_v3").enabled = False
    assert project.issues() == []  # the enabled plan has only V2's transform
    assert _clip(project, "clip_v3").transform == QUARTER  # data retained while disabled
    project, _changed = set_track_enabled(project, "seq_p12", "track_v3", True)
    assert project.issues() == []

    only_v3 = deepcopy(phase12_project)
    _clip(only_v3, "clip_v3").transform = QUARTER
    _track(only_v3, "track_v2").enabled = False
    assert only_v3.issues() == []


def test_audio_clip_transform_is_rejected(phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_a1").transform = QUARTER
    with pytest.raises(ProjectValidationError) as raised:
        project.validate()
    assert raised.value.code == "transform_video_only"
    _track(project, "track_a1").enabled = False
    assert project.issues() == []  # disabled audio track data is retained/ignored
    assert _clip(project, "clip_a1").transform == QUARTER


def test_manual_json_cannot_bypass_validation(phase12_project: Project) -> None:
    raw = deepcopy(phase12_project.to_dict())
    raw["sequences"][0]["tracks"][1]["clips"][0]["transform"] = QUARTER.to_dict()
    raw["sequences"][0]["tracks"][2]["clips"][0]["transform"] = {
        "x": 0.25, "y": 0.25, "width": 1.5, "height": 0.5,
    }
    with pytest.raises(ProjectValidationError) as raised:
        Project.from_dict(raw)
    assert raised.value.code == "transform_invalid"


def test_set_clip_transform_is_authoritative_and_preserves_input(phase12_project: Project) -> None:
    command = {"type": "setClipTransform", "clipId": "clip_v2", "transform": QUARTER.to_dict()}
    candidate, changed = apply_clip_edit(phase12_project, "seq_p12", command)
    assert changed is True and _clip(candidate, "clip_v2").transform == QUARTER
    assert _clip(phase12_project, "clip_v2").transform == ClipTransform()
    same, changed_again = apply_clip_edit(candidate, "seq_p12", command)
    assert changed_again is False and same is candidate

    locked, _ = set_track_locked(deepcopy(phase12_project), "seq_p12", "track_v2", True)
    before = locked.to_json()
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(locked, "seq_p12", command)
    assert raised.value.code == "track_locked"
    assert locked.to_json() == before

    before = phase12_project.to_json()
    with pytest.raises(ProjectValidationError) as raised:
        apply_clip_edit(phase12_project, "seq_p12", {
            "type": "setClipTransform", "clipId": "clip_v2",
            "transform": {"x": 0.25, "y": 0.25, "width": 1.5, "height": 0.5},
        })
    assert raised.value.code == "transform_invalid"
    assert phase12_project.to_json() == before

    # A second transformed clip on the track above is allowed; the input stays as it was.
    both = deepcopy(phase12_project)
    _clip(both, "clip_v3").transform = QUARTER
    candidate, changed = apply_clip_edit(both, "seq_p12", command)
    assert changed is True and _clip(candidate, "clip_v2").transform == QUARTER
    candidate.validate()
    assert _clip(both, "clip_v2").transform == ClipTransform()
