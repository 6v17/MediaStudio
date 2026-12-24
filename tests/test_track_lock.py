"""G6.2 (first slice): authoritative Track.locked edit-permission semantics."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import time

from PySide6.QtCore import QEventLoop, QTimer
import pytest

from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.project import Project
from mediastudio.core.project_lifecycle import (
    ProjectLifecycleError, add_track, remove_track, set_track_locked,
)
from mediastudio.preview import TransactionState
from mediastudio.ui.timeline_window import TimelineHost

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"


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


def test_host_locked_track_rejections_do_not_change_revision_history_preview_or_snapshot(
        qapp, phase12_project: Project) -> None:
    host = TimelineHost(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320)
    try:
        snapshot0 = json.loads(host.getSnapshot())
        assert snapshot0["revision"] == 1 and snapshot0["history"]["undo_depth"] == 0
        locked = json.loads(host.setTrackLocked(json.dumps(
            {"track_id": "track_v2", "locked": True, "base_revision": 1})))
        assert locked["ok"] and locked["changed"] and locked["revision"] == 2
        assert _track(host._project, "track_v2").locked is True
        assert locked["snapshot"]["history"] == {
            "undo_depth": 1, "redo_depth": 0, "can_undo": True, "can_redo": False}
        baseline_snapshot = json.loads(host.getSnapshot())
        baseline_project = host._project.to_json()
        baseline_preview = host.getPreview()
        for command in _vim_commands():
            response = json.loads(host.applyClipEdit(json.dumps(
                {**command, "base_revision": 2, "playhead_frame": 75})))
            assert response["ok"] is False and response["code"] == "track_locked"
            assert response["revision"] == 2
            assert json.loads(host.getSnapshot()) == baseline_snapshot
            assert host._project.to_json() == baseline_project
            assert host.getPreview() == baseline_preview
            assert host.current_snapshot["history"] == baseline_snapshot["history"]
        remove = json.loads(host.removeTrack(json.dumps({"track_id": "track_v2", "base_revision": 2})))
        assert remove["ok"] is False and remove["code"] == "track_locked"
        assert json.loads(host.getSnapshot()) == baseline_snapshot
        same = json.loads(host.setTrackLocked(json.dumps(
            {"track_id": "track_v2", "locked": True, "base_revision": 2})))
        assert same["ok"] and same["changed"] is False and same["revision"] == 2
        assert json.loads(host.getSnapshot()) == baseline_snapshot

        undone = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undone["ok"] and undone["revision"] == 3
        assert _track(host._project, "track_v2").locked is False
        redone = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert redone["ok"] and redone["revision"] == 4
        assert _track(host._project, "track_v2").locked is True
        unlocked = json.loads(host.setTrackLocked(json.dumps(
            {"track_id": "track_v2", "locked": False, "base_revision": 4})))
        assert unlocked["ok"] and unlocked["changed"] and unlocked["revision"] == 5
        assert _track(host._project, "track_v2").locked is False
        moved = json.loads(host.applyClipEdit(json.dumps(
            {"type": "moveClip", "clipId": "clip_v2", "timelineStart": 90,
             "base_revision": 5, "playhead_frame": 75})))
        assert moved["ok"] and moved["changed"] and moved["revision"] == 6
        assert _clip(host._project, "clip_v2").timeline_start == 90
    finally:
        host.close()


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait(predicate, label: str, timeout: float = 20.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        _pump(10)
    raise AssertionError(f"timeout waiting for {label}")


def _wait_idle(host: TimelineHost, revision: int) -> None:
    _wait(lambda: host._preview_coordinator.state == TransactionState.IDLE
          and host._preview_coordinator.activation_pending is None
          and host.current_snapshot["revision"] == revision, f"formal idle revision {revision}")


def test_formal_host_track_lock_transaction_is_undoable_and_rejection_is_atomic(
        qapp, phase12_project: Project) -> None:
    host = TimelineHost(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75,
                        preview_width=320, preview_pipeline="formal")
    try:
        _wait(lambda: host._preview_coordinator is not None and host._preview_coordinator.worker_available,
              "formal worker ready")
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")), "initial formal preview")
        locked = json.loads(host.setTrackLocked(json.dumps(
            {"track_id": "track_v2", "locked": True, "base_revision": 1})))
        assert locked["ok"] and locked["accepted"] and locked["pending"] and locked["candidate_revision"] == 2
        _wait(lambda: host.current_snapshot["revision"] == 2, "formal lock committed")
        _wait_idle(host, 2)
        assert _track(host._project, "track_v2").locked is True
        baseline = json.loads(host.getSnapshot())
        blocked = json.loads(host.applyClipEdit(json.dumps(
            {"type": "moveClip", "clipId": "clip_v2", "timelineStart": 90,
             "base_revision": 2, "playhead_frame": 75})))
        assert blocked["ok"] is False and blocked["code"] == "track_locked" and blocked["revision"] == 2
        assert json.loads(host.getSnapshot()) == baseline
        assert _clip(host._project, "clip_v2").timeline_start == 30

        undo = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undo["ok"] and undo["accepted"] and undo["candidate_revision"] == 3
        _wait(lambda: host.current_snapshot["revision"] == 3, "formal undo lock committed")
        _wait_idle(host, 3)
        assert _track(host._project, "track_v2").locked is False
        redo = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert redo["ok"] and redo["accepted"] and redo["candidate_revision"] == 4
        _wait(lambda: host.current_snapshot["revision"] == 4, "formal redo lock committed")
        _wait_idle(host, 4)
        assert _track(host._project, "track_v2").locked is True

        unlocked = json.loads(host.setTrackLocked(json.dumps(
            {"track_id": "track_v2", "locked": False, "base_revision": 4})))
        assert unlocked["ok"] and unlocked["accepted"] and unlocked["candidate_revision"] == 5
        _wait(lambda: host.current_snapshot["revision"] == 5, "formal unlock committed")
        _wait_idle(host, 5)
        assert _track(host._project, "track_v2").locked is False
        moved = json.loads(host.applyClipEdit(json.dumps(
            {"type": "moveClip", "clipId": "clip_v2", "timelineStart": 90,
             "base_revision": 5, "playhead_frame": 75})))
        assert moved["ok"] and moved["accepted"] and moved["candidate_revision"] == 6
        _wait(lambda: host.current_snapshot["revision"] == 6, "formal edit after unlock committed")
        _wait_idle(host, 6)
        assert _clip(host._project, "clip_v2").timeline_start == 90
    finally:
        host.close()
