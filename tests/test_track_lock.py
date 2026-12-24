"""G6.2 (first slice): authoritative Track.locked edit-permission semantics."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.project import Project
from mediastudio.core.project_lifecycle import (
    ProjectLifecycleError, add_track, remove_track, set_track_locked,
)


def _clip(project: Project, clip_id: str):
    return next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == clip_id)


def _track(project: Project, track_id: str):
    return next(t for s in project.sequences for t in s.tracks if t.id == track_id)


def _locked_copy(project: Project) -> Project:
    draft = deepcopy(project)
    _track(draft, "track_v2").locked = True
    return draft


def _vim_commands() -> list[dict]:
    return [
        {"type": "moveClip", "clipId": "clip_v2", "timelineStart": 90},
        {"type": "trimClipStart", "clipId": "clip_v2", "timelineStart": 40},
        {"type": "trimClipEnd", "clipId": "clip_v2", "timelineEnd": 100},
        {"type": "deleteClip", "clipId": "clip_v2"},
        {"type": "splitClip", "clipId": "clip_v2", "atFrame": 90, "newClipId": "clip_v2_locked_split"},
        {"type": "addClip", "assetId": "asset_a1", "trackId": "track_v2", "timelineStart": 150,
         "newClipId": "clip_locked_add"},
    ]


@pytest.mark.parametrize("command", _vim_commands(), ids=lambda c: c["type"])
def test_locked_track_rejects_every_clip_edit_before_mutation(phase12_project: Project, command: dict) -> None:
    locked = _locked_copy(phase12_project)
    before = locked.to_json()
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(locked, "seq_p12", command)
    assert raised.value.code == "track_locked"
    assert locked.to_json() == before


def test_lock_is_per_track_and_does_not_block_other_track(phase12_project: Project) -> None:
    locked = _locked_copy(phase12_project)
    moved, changed = apply_clip_edit(
        locked, "seq_p12", {"type": "moveClip", "clipId": "clip_v3", "timelineStart": 180})
    assert changed is True and _clip(moved, "clip_v3").timeline_start == 180
    assert _track(moved, "track_v2").locked is True
    assert _clip(locked, "clip_v3").timeline_start == 60


def test_set_track_locked_is_validated_idempotent_and_does_not_mutate_input(phase12_project: Project) -> None:
    before = phase12_project.to_json()
    locked, changed = set_track_locked(phase12_project, "seq_p12", "track_v2", True)
    assert changed is True and _track(locked, "track_v2").locked is True
    assert _track(phase12_project, "track_v2").locked is False
    assert phase12_project.to_json() == before
    same, changed_again = set_track_locked(locked, "seq_p12", "track_v2", True)
    assert same is locked and changed_again is False
    unlocked, changed_back = set_track_locked(locked, "seq_p12", "track_v2", False)
    assert changed_back is True and _track(unlocked, "track_v2").locked is False
    for bad in (1, 0, "true", None):
        with pytest.raises(ProjectLifecycleError) as raised:
            set_track_locked(locked, "seq_p12", "track_v2", bad)
        assert raised.value.code == "invalid_command"
    with pytest.raises(ProjectLifecycleError) as raised:
        set_track_locked(locked, "seq_p12", "ghost", True)
    assert raised.value.code == "unknown_track"


def test_locked_state_roundtrips_through_project_json_and_saved_file(
        phase12_project: Project, tmp_path: Path) -> None:
    locked, _ = set_track_locked(phase12_project, "seq_p12", "track_v2", True)
    reloaded = Project.from_dict(json.loads(locked.to_json()))
    assert _track(reloaded, "track_v2").locked is True
    path = tmp_path / "locked.project.json"
    locked.save(path)
    disk = Project.load(path)
    assert _track(disk, "track_v2").locked is True
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(disk, "seq_p12", {"type": "moveClip", "clipId": "clip_v2", "timelineStart": 90})
    assert raised.value.code == "track_locked"


def test_remove_track_rejects_locked_track_even_when_empty(phase12_project: Project) -> None:
    draft = deepcopy(phase12_project)
    with pytest.raises(ProjectLifecycleError) as raised:
        remove_track(draft, "seq_p12", "track_v2")
    assert raised.value.code == "track_not_empty"
    draft, new_track_id = add_track(draft, "seq_p12", "video")
    locked, _ = set_track_locked(draft, "seq_p12", new_track_id, True)
    with pytest.raises(ProjectLifecycleError) as raised:
        remove_track(locked, "seq_p12", new_track_id)
    assert raised.value.code == "track_locked"
    unlocked, _ = set_track_locked(locked, "seq_p12", new_track_id, False)
    removed = remove_track(unlocked, "seq_p12", new_track_id)
    assert all(t.id != new_track_id for t in removed.sequences[0].tracks)
