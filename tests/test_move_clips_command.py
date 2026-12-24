"""Authoritative rigid-delta moveClips command."""
from __future__ import annotations

from copy import deepcopy

import pytest

from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.project import Clip, ClipTransform, Project, ProjectValidationError


def _clip(project: Project, clip_id: str):
    return next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == clip_id)


def _track(project: Project, track_id: str):
    return next(t for s in project.sequences for t in s.tracks if t.id == track_id)


def _later_clips(project: Project) -> Project:
    project = deepcopy(project)
    track = _track(project, "track_v2")
    track.clips.append(Clip(id="late_a", name="", asset_id="asset_a1", timeline_start=170, source_in=0, source_out=30))
    track.clips.append(Clip(id="late_b", name="", asset_id="asset_a1", timeline_start=210, source_in=30, source_out=50))
    project.validate()
    return project


def _starts(project: Project, ids: list[str]) -> list[int]:
    return [_clip(project, clip_id).timeline_start for clip_id in ids]


def test_move_clips_requires_two_distinct_ids_and_integer_delta(phase12_project: Project) -> None:
    for clip_ids in ([], ["clip_v2"], ["clip_v2", "clip_v2"], ["clip_v2", ""]):
        with pytest.raises(EditCommandError) as raised:
            apply_clip_edit(phase12_project, "seq_p12", {"type": "moveClips", "clipIds": clip_ids, "deltaFrames": 10})
        assert raised.value.code == "invalid_command"
    for delta in (None, 1.5, True, "10"):
        with pytest.raises(EditCommandError) as raised:
            apply_clip_edit(phase12_project, "seq_p12", {
                "type": "moveClips", "clipIds": ["clip_v2", "clip_v3"], "deltaFrames": delta,
            })
        assert raised.value.code == "invalid_command"
    before = phase12_project.to_json()
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(phase12_project, "seq_p12", {
            "type": "moveClips", "clipIds": ["clip_v2", "missing"], "deltaFrames": 10,
        })
    assert raised.value.code == "unknown_clip"
    same, changed = apply_clip_edit(phase12_project, "seq_p12", {
        "type": "moveClips", "clipIds": ["clip_v2", "clip_v3"], "deltaFrames": 0,
    })
    assert changed is False and same is phase12_project
    assert phase12_project.to_json() == before


def test_move_clips_moves_cross_track_and_same_track_groups_without_other_changes(phase12_project: Project) -> None:
    ids = ["clip_v2", "clip_v3", "clip_a2"]
    before = phase12_project.to_json()
    moved, changed = apply_clip_edit(phase12_project, "seq_p12", {
        "type": "moveClips", "clipIds": ids, "deltaFrames": 10,
    })
    assert changed is True and phase12_project.to_json() == before
    assert _starts(moved, ids) == [40, 70, 40]
    for cid in ids:
        before_clip, after_clip = _clip(phase12_project, cid), _clip(moved, cid)
        assert (after_clip.source_in, after_clip.source_out, after_clip.asset_id, after_clip.transform) == (
            before_clip.source_in, before_clip.source_out, before_clip.asset_id, before_clip.transform)
    assert _track(moved, "track_v2").enabled is _track(phase12_project, "track_v2").enabled

    structured = _later_clips(phase12_project)
    moved_same, changed_same = apply_clip_edit(structured, "seq_p12", {
        "type": "moveClips", "clipIds": ["late_a", "late_b"], "deltaFrames": 5,
    })
    assert changed_same is True
    assert _starts(moved_same, ["late_a", "late_b"]) == [175, 215]
    assert _clip(moved_same, "late_b").timeline_start - _clip(moved_same, "late_a").timeline_start == 40
    assert _starts(moved_same, ["clip_v2"]) == [30]


def test_move_clips_negative_target_or_overlap_rejects_entire_batch(phase12_project: Project) -> None:
    before = phase12_project.to_json()
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(phase12_project, "seq_p12", {
            "type": "moveClips", "clipIds": ["clip_v2", "clip_v3"], "deltaFrames": -40,
        })
    assert raised.value.code == "invalid_frame"
    assert phase12_project.to_json() == before
    assert _starts(phase12_project, ["clip_v2", "clip_v3"]) == [30, 60]

    structured = _later_clips(phase12_project)
    before = structured.to_json()
    with pytest.raises(ProjectValidationError) as raised:
        apply_clip_edit(structured, "seq_p12", {
            "type": "moveClips", "clipIds": ["clip_v2", "late_a"], "deltaFrames": 15,
        })
    assert raised.value.code == "clip_overlap"
    assert structured.to_json() == before
    assert _starts(structured, ["clip_v2", "late_a", "late_b"]) == [30, 170, 210]


def test_move_clips_locked_member_rejects_all_and_disabled_track_is_editable(phase12_project: Project) -> None:
    locked = deepcopy(phase12_project)
    _track(locked, "track_v3").locked = True
    before = locked.to_json()
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(locked, "seq_p12", {
            "type": "moveClips", "clipIds": ["clip_v2", "clip_v3"], "deltaFrames": 10,
        })
    assert raised.value.code == "track_locked"
    assert locked.to_json() == before
    assert _starts(locked, ["clip_v2", "clip_v3"]) == [30, 60]

    disabled = deepcopy(phase12_project)
    _track(disabled, "track_v2").enabled = False
    _track(disabled, "track_a1").enabled = False
    moved, changed = apply_clip_edit(disabled, "seq_p12", {
        "type": "moveClips", "clipIds": ["clip_v2", "clip_a1"], "deltaFrames": 10,
    })
    assert changed is True
    assert _starts(moved, ["clip_v2", "clip_a1"]) == [40, 10]
    assert _track(moved, "track_v2").enabled is False and _track(moved, "track_a1").enabled is False
    moved.validate()


def test_move_clips_cannot_bypass_transform_validator(phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)
    project.validate()
    before = project.to_json()
    with pytest.raises(ProjectValidationError) as raised:
        apply_clip_edit(project, "seq_p12", {
            "type": "moveClips", "clipIds": ["clip_v1", "clip_a1"], "deltaFrames": 100,
        })
    assert raised.value.code == "transform_lower_layer_not_opaque"
    assert project.to_json() == before
    assert _starts(project, ["clip_v1", "clip_a1"]) == [0, 0]


def test_move_clips_delta0_locked_requires_permission_and_unlocked_is_noop(phase12_project: Project) -> None:
    command = {"type": "moveClips", "clipIds": ["clip_v2", "clip_v3"], "deltaFrames": 0}
    same, changed = apply_clip_edit(phase12_project, "seq_p12", command)
    assert changed is False and same is phase12_project
    locked = deepcopy(phase12_project)
    _track(locked, "track_v3").locked = True
    before = locked.to_json()
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(locked, "seq_p12", command)
    assert raised.value.code == "track_locked" and locked.to_json() == before
