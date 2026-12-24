"""G6.3 stage 1: authoritative Track.enabled command and transaction semantics."""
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
    ProjectLifecycleError, set_track_enabled, set_track_locked,
)
from mediastudio.preview import TransactionState
from mediastudio.ui.timeline_window import TimelineHost

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"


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


def test_host_set_track_enabled_revision_history_same_value_and_locked_toggle(
        qapp, phase12_project: Project) -> None:
    host = TimelineHost(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320)
    try:
        assert host.current_snapshot["revision"] == 1
        locked = json.loads(host.setTrackLocked(json.dumps(
            {"track_id": "track_v3", "locked": True, "base_revision": 1})))
        assert locked["ok"] and locked["changed"] and locked["revision"] == 2
        disabled = json.loads(host.setTrackEnabled(json.dumps(
            {"track_id": "track_v3", "enabled": False, "base_revision": 2})))
        assert disabled["ok"] and disabled["changed"] and disabled["revision"] == 3
        assert _track(host._project, "track_v3").locked is True
        assert _track(host._project, "track_v3").enabled is False
        snap3 = json.loads(host.getSnapshot())
        assert snap3["history"] == {"undo_depth": 2, "redo_depth": 0, "can_undo": True, "can_redo": False}
        blocked = json.loads(host.applyClipEdit(json.dumps(
            {"type": "moveClip", "clipId": "clip_v3", "timelineStart": 180,
             "base_revision": 3, "playhead_frame": 75})))
        assert blocked["ok"] is False and blocked["code"] == "track_locked"
        assert json.loads(host.getSnapshot()) == snap3
        same = json.loads(host.setTrackEnabled(json.dumps(
            {"track_id": "track_v3", "enabled": False, "base_revision": 3})))
        assert same["ok"] and same["changed"] is False and same["revision"] == 3
        assert json.loads(host.getSnapshot()) == snap3
        undone = json.loads(host.undo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert undone["ok"] and undone["revision"] == 4
        assert _track(host._project, "track_v3").enabled is True
        assert _track(host._project, "track_v3").locked is True
        redone = json.loads(host.redo(json.dumps({"base_revision": 4, "playhead_frame": 75})))
        assert redone["ok"] and redone["revision"] == 5
        assert _track(host._project, "track_v3").enabled is False
        assert _track(host._project, "track_v3").locked is True
    finally:
        host.close()


def test_host_set_track_enabled_save_load_roundtrip(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    path = tmp_path / "enabled.project.json"
    phase12_project.save(path)
    host = TimelineHost(deepcopy(phase12_project), base_dir=BASE, project_path=path,
                        playhead_frame=75, preview_width=320)
    try:
        assert not host.is_dirty
        result = json.loads(host.setTrackEnabled(json.dumps(
            {"track_id": "track_v3", "enabled": False, "base_revision": 1})))
        assert result["ok"] and host.is_dirty
        saved = json.loads(host.saveProject(""))
        assert saved["ok"] and not host.is_dirty
        loaded = Project.load(path)
        assert _track(loaded, "track_v3").enabled is False
        assert _track(loaded, "track_v3").locked is False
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


def test_formal_host_set_track_enabled_transaction_undo_redo_and_preview_generation(
        qapp, phase12_project: Project) -> None:
    host = TimelineHost(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75,
                        preview_width=320, preview_pipeline="formal")
    try:
        _wait(lambda: host._preview_coordinator is not None and host._preview_coordinator.worker_available,
              "formal worker ready")
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")), "initial formal preview")
        response = json.loads(host.setTrackEnabled(json.dumps(
            {"track_id": "track_v3", "enabled": False, "base_revision": 1})))
        assert response["ok"] and response["accepted"] and response["pending"]
        assert response["candidate_revision"] == 2
        _wait(lambda: host.current_snapshot["revision"] == 2, "formal disable committed")
        _wait_idle(host, 2)
        _wait(lambda: json.loads(host.getPreview()).get("ticket", {}).get("generation") == 2,
              "formal preview generation 2 after disable")
        assert _track(host._project, "track_v3").enabled is False
        undone = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undone["ok"] and undone["accepted"] and undone["candidate_revision"] == 3
        _wait(lambda: host.current_snapshot["revision"] == 3, "formal undo enable committed")
        _wait_idle(host, 3)
        assert _track(host._project, "track_v3").enabled is True
        redone = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert redone["ok"] and redone["accepted"] and redone["candidate_revision"] == 4
        _wait(lambda: host.current_snapshot["revision"] == 4, "formal redo disable committed")
        _wait_idle(host, 4)
        assert _track(host._project, "track_v3").enabled is False
    finally:
        host.close()
