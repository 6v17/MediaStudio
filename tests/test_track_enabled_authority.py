"""G6.3 stage 1: authoritative Track.enabled command and transaction semantics."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.project import Project
from mediastudio.core.project_lifecycle import (
    ProjectLifecycleError, set_track_enabled, set_track_locked,
)


def _track(project: Project, track_id: str):
    return next(t for s in project.sequences for t in s.tracks if t.id == track_id)


def test_set_track_enabled_validated_idempotent_and_persists(
        phase12_project: Project, tmp_path: Path) -> None:
    assert _track(phase12_project, "track_v3").enabled is True
    before = phase12_project.to_json()
    disabled, changed = set_track_enabled(phase12_project, "seq_p12", "track_v3", False)
    assert changed is True and _track(disabled, "track_v3").enabled is False
    assert _track(phase12_project, "track_v3").enabled is True
    assert phase12_project.to_json() == before
    same, changed_again = set_track_enabled(disabled, "seq_p12", "track_v3", False)
    assert same is disabled and changed_again is False
    restored, changed_back = set_track_enabled(disabled, "seq_p12", "track_v3", True)
    assert changed_back is True and _track(restored, "track_v3").enabled is True
    for bad in (1, 0, "false", None):
        with pytest.raises(ProjectLifecycleError) as raised:
            set_track_enabled(disabled, "seq_p12", "track_v3", bad)
        assert raised.value.code == "invalid_command"
    with pytest.raises(ProjectLifecycleError) as raised:
        set_track_enabled(disabled, "seq_p12", "ghost", False)
    assert raised.value.code == "unknown_track"
    with pytest.raises(ProjectLifecycleError) as raised:
        set_track_enabled(disabled, "ghost", "track_v3", False)
    assert raised.value.code == "unknown_sequence"
    reloaded = Project.from_dict(json.loads(disabled.to_json()))
    assert _track(reloaded, "track_v3").enabled is False
    path = tmp_path / "enabled.project.json"
    disabled.save(path)
    disk = Project.load(path)
    assert _track(disk, "track_v3").enabled is False


def test_enabled_toggle_is_orthogonal_to_locked(phase12_project: Project) -> None:
    locked, _ = set_track_locked(phase12_project, "seq_p12", "track_v2", True)
    disabled, changed = set_track_enabled(locked, "seq_p12", "track_v2", False)
    assert changed is True
    assert _track(disabled, "track_v2").locked is True
    assert _track(disabled, "track_v2").enabled is False
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(disabled, "seq_p12", {"type": "moveClip", "clipId": "clip_v2", "timelineStart": 90})
    assert raised.value.code == "track_locked"
    enabled_again, changed_again = set_track_enabled(disabled, "seq_p12", "track_v2", True)
    assert changed_again is True
    assert _track(enabled_again, "track_v2").locked is True
    assert _track(enabled_again, "track_v2").enabled is True
