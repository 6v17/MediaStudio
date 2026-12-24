"""G6.5.1: authoritative rigid-delta moveClips command and atomic Host transactions."""
from __future__ import annotations

from copy import deepcopy
import json
import time
from pathlib import Path

from PySide6.QtCore import QEventLoop, QTimer
import pytest

from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.project import Clip, ClipTransform, Project, ProjectValidationError
from mediastudio.preview import TransactionState
from mediastudio.ui.timeline_window import TimelineHost

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"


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


def _legacy_host(phase12_project: Project) -> TimelineHost:
    return TimelineHost(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320)


def test_legacy_host_move_clips_is_one_revision_one_undo_entry(qapp, phase12_project: Project) -> None:
    host = _legacy_host(phase12_project)
    ids = ["clip_v2", "clip_v3"]
    try:
        result = json.loads(host.applyClipEdit(json.dumps({
            "type": "moveClips", "clipIds": ids, "deltaFrames": 10, "base_revision": 1, "playhead_frame": 75,
        })))
        assert result["ok"] and result["changed"] and result["revision"] == 2
        assert _starts(host._project, ids) == [40, 70]
        assert host.current_snapshot["history"] == {
            "undo_depth": 1, "redo_depth": 0, "can_undo": True, "can_redo": False,
        }
        undo = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undo["ok"] and undo["revision"] == 3 and _starts(host._project, ids) == [30, 60]
        assert host.current_snapshot["history"]["undo_depth"] == 0
        assert host.current_snapshot["history"]["redo_depth"] == 1
        redo = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert redo["ok"] and redo["revision"] == 4 and _starts(host._project, ids) == [40, 70]
        assert host.current_snapshot["history"]["undo_depth"] == 1
        assert host.current_snapshot["history"]["redo_depth"] == 0
    finally:
        host.close()

    locked_project = deepcopy(phase12_project)
    _track(locked_project, "track_v3").locked = True
    locked_host = TimelineHost(locked_project, base_dir=BASE, playhead_frame=75, preview_width=320)
    try:
        before = locked_host.current_snapshot
        blocked = json.loads(locked_host.applyClipEdit(json.dumps({
            "type": "moveClips", "clipIds": ids, "deltaFrames": 5, "base_revision": 1, "playhead_frame": 75,
        })))
        assert blocked["ok"] is False and blocked["code"] == "track_locked" and blocked["revision"] == 1
        assert locked_host.current_snapshot == before
        assert _starts(locked_host._project, ids) == [30, 60]
    finally:
        locked_host.close()


def test_legacy_host_move_clips_collision_is_authoritative_and_atomic(qapp, phase12_project: Project) -> None:
    host = TimelineHost(_later_clips(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320)
    try:
        baseline = json.loads(host.getSnapshot())
        before_json = host._project.to_json()
        result = json.loads(host.applyClipEdit(json.dumps({
            "type": "moveClips", "clipIds": ["clip_v2", "late_a"], "deltaFrames": 15,
            "base_revision": 1, "playhead_frame": 75,
        })))
        assert result["ok"] is False and result["code"] == "clip_overlap" and result["revision"] == 1
        assert json.loads(host.getSnapshot()) == baseline
        assert host._project.to_json() == before_json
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


def _wait_formal_idle(host: TimelineHost, revision: int) -> None:
    _wait(lambda: host._preview_coordinator.state == TransactionState.IDLE
          and host._preview_coordinator.activation_pending is None and host._revision == revision,
          f"formal coordinator idle at revision {revision}")


def test_formal_host_move_clips_is_one_operation_revision_and_undo_redo(qapp, phase12_project: Project) -> None:
    ids = ["clip_v2", "clip_v3"]
    done: list[dict] = []
    host = TimelineHost(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320,
                        preview_pipeline="formal")
    host.projectCommandCompleted.connect(lambda raw: done.append(json.loads(raw)))
    try:
        _wait(lambda: host._preview_coordinator is not None and host._preview_coordinator.worker_available,
              "formal worker ready")
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")), "initial formal preview")
        result = json.loads(host.applyClipEdit(json.dumps({
            "type": "moveClips", "clipIds": ids, "deltaFrames": 10, "base_revision": 1, "playhead_frame": 75,
        })))
        assert result["ok"] and result["accepted"] and result["pending"]
        assert result["operation_id"] == 1 and result["candidate_revision"] == 2
        _wait(lambda: len(done) >= 1 and host._revision == 2, "formal moveClips commit")
        assert done[0]["kind"] == "clip_edit" and done[0]["status"] == "committed" and done[0]["revision"] == 2
        assert _starts(host._project, ids) == [40, 70]
        assert host.current_snapshot["history"] == {
            "undo_depth": 1, "redo_depth": 0, "can_undo": True, "can_redo": False,
        }
        _wait_formal_idle(host, 2)

        undo = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undo["ok"] and undo["accepted"] and undo["operation_id"] == 2 and undo["candidate_revision"] == 3
        _wait(lambda: len(done) >= 2 and host._revision == 3, "formal moveClips undo")
        assert done[1]["kind"] == "undo" and done[1]["status"] == "committed"
        assert _starts(host._project, ids) == [30, 60]
        assert host.current_snapshot["history"]["undo_depth"] == 0
        assert host.current_snapshot["history"]["redo_depth"] == 1
        _wait_formal_idle(host, 3)

        redo = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert redo["ok"] and redo["accepted"] and redo["operation_id"] == 3 and redo["candidate_revision"] == 4
        _wait(lambda: len(done) >= 3 and host._revision == 4, "formal moveClips redo")
        assert done[2]["kind"] == "redo" and done[2]["status"] == "committed"
        assert _starts(host._project, ids) == [40, 70]
        assert host.current_snapshot["history"]["undo_depth"] == 1
        assert host.current_snapshot["history"]["redo_depth"] == 0
        _wait_formal_idle(host, 4)
    finally:
        host.close()
