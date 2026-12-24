"""G6.4c: authoritative narrow-transform validation, command semantics, fail-closed gate."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.project import ClipTransform, Project, ProjectValidationError
from mediastudio.core.project_lifecycle import set_track_enabled, set_track_locked
from mediastudio.engines.mlt.compiler import MltProjectCompiler, ProjectCompileError
from mediastudio.ui.timeline_window import TimelineHost

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"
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


def test_overlapping_transforms_are_rejected(phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = QUARTER
    _clip(project, "clip_v3").transform = QUARTER
    with pytest.raises(ProjectValidationError) as raised:
        project.validate()
    assert raised.value.code == "transform_overlap"
    assert any(issue.startswith("transform_overlap:") for issue in raised.value.issues)


def test_lower_layer_gap_rejects_transform(phase12_project: Project) -> None:
    gap_v1 = deepcopy(phase12_project)
    v1_clip = _track(gap_v1, "track_v1").clips[0]
    v1_clip.timeline_start = 200
    v1_clip.source_in = 0
    v1_clip.source_out = 30
    _clip(gap_v1, "clip_v2").transform = QUARTER
    with pytest.raises(ProjectValidationError) as raised:
        gap_v1.validate()
    assert raised.value.code == "transform_lower_layer_not_opaque"
    assert "track_v1" in str(raised.value)

    gap_v2 = deepcopy(phase12_project)
    _track(gap_v2, "track_v2").clips[0].source_out = 30
    _clip(gap_v2, "clip_v3").transform = QUARTER
    with pytest.raises(ProjectValidationError) as raised:
        gap_v2.validate()
    assert raised.value.code == "transform_lower_layer_not_opaque"
    assert "track_v2" in str(raised.value)


def test_disabled_tracks_are_excluded_from_current_plan_but_data_is_retained(
        phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = QUARTER
    _clip(project, "clip_v3").transform = QUARTER
    with pytest.raises(ProjectValidationError):
        project.validate()
    _track(project, "track_v3").enabled = False
    assert project.issues() == []  # current enabled plan has only V2 transform
    assert _clip(project, "clip_v3").transform == QUARTER  # data retained while disabled
    with pytest.raises(ProjectValidationError) as raised:
        set_track_enabled(project, "seq_p12", "track_v3", True)
    assert raised.value.code == "transform_overlap"

    # Disabling the transformed lower/middle track must not use it as current lower layer.
    only_v3 = deepcopy(phase12_project)
    _clip(only_v3, "clip_v3").transform = QUARTER
    _track(only_v3, "track_v2").enabled = False
    assert only_v3.issues() == []  # enabled video list is [V1, V3]; V1 fully covers [60,120)
    _clip(only_v3, "clip_v2").transform = QUARTER
    assert only_v3.issues() == []  # disabled V2's transform data is ignored for current plan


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
    raw["sequences"][0]["tracks"][2]["clips"][0]["transform"] = QUARTER.to_dict()
    with pytest.raises(ProjectValidationError) as raised:
        Project.from_dict(raw)
    assert raised.value.code == "transform_overlap"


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

    overlap_project = deepcopy(phase12_project)
    _clip(overlap_project, "clip_v3").transform = QUARTER
    before = overlap_project.to_json()
    with pytest.raises(ProjectValidationError) as raised:
        apply_clip_edit(overlap_project, "seq_p12", command)
    assert raised.value.code == "transform_overlap"
    assert overlap_project.to_json() == before
    assert _clip(overlap_project, "clip_v2").transform == ClipTransform()

    gap_project = deepcopy(phase12_project)
    v1_clip = _track(gap_project, "track_v1").clips[0]
    v1_clip.timeline_start = 200; v1_clip.source_in = 0; v1_clip.source_out = 30
    before = gap_project.to_json()
    with pytest.raises(ProjectValidationError) as raised:
        apply_clip_edit(gap_project, "seq_p12", command)
    assert raised.value.code == "transform_lower_layer_not_opaque"
    assert gap_project.to_json() == before


def test_host_transform_rejections_are_atomic_and_compiler_gate_is_fail_closed(
        qapp, phase12_project: Project) -> None:
    host = TimelineHost(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320)
    try:
        baseline = json.loads(host.getSnapshot())
        baseline_preview = host.getPreview()

        def command(transform, revision):
            return json.loads(host.applyClipEdit(json.dumps({
                "type": "setClipTransform", "clipId": "clip_v2", "transform": transform,
                "base_revision": revision, "playhead_frame": 75,
            })))

        invalid = command({"x": 0.25, "y": 0.25, "width": 1.5, "height": 0.5}, 1)
        assert invalid["ok"] is False and invalid["code"] == "transform_invalid" and invalid["revision"] == 1
        assert json.loads(host.getSnapshot()) == baseline and host.getPreview() == baseline_preview

        valid_until_g64d = command(QUARTER.to_dict(), 1)
        assert valid_until_g64d["ok"] is False and valid_until_g64d["code"] == "preview_failed"
        assert "clip_transform_not_implemented" in valid_until_g64d["message"]
        assert json.loads(host.getSnapshot()) == baseline and host.getPreview() == baseline_preview
        assert host.current_snapshot["history"] == {"undo_depth": 0, "redo_depth": 0, "can_undo": False, "can_redo": False}

        locked = json.loads(host.setTrackLocked(json.dumps(
            {"track_id": "track_v2", "locked": True, "base_revision": 1})))
        assert locked["ok"] and locked["revision"] == 2
        locked_snapshot = json.loads(host.getSnapshot())
        locked_preview = host.getPreview()
        blocked = command(QUARTER.to_dict(), 2)
        assert blocked["ok"] is False and blocked["code"] == "track_locked" and blocked["revision"] == 2
        assert json.loads(host.getSnapshot()) == locked_snapshot and host.getPreview() == locked_preview
    finally:
        host.close()


def test_compiler_fails_closed_for_enabled_transform_until_g64d(phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = QUARTER
    project.validate()
    with pytest.raises(ProjectCompileError, match="clip_transform_not_implemented"):
        MltProjectCompiler(preview_width=320).compile(project, base_dir=BASE)

    # Transform data on a disabled track is preserved but does not enter the current graph.
    _track(project, "track_v2").enabled = False
    project.validate()
    session = MltProjectCompiler(preview_width=320).compile(project, base_dir=BASE)
    session.close()
