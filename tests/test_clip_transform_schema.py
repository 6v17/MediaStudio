"""G6.4b: frozen minimal ClipTransform schema, migration, and edit preservation."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from mediastudio.core.editing import apply_clip_edit
from mediastudio.core.project import (
    CURRENT_SCHEMA_VERSION,
    ClipTransform,
    Project,
    ProjectFormatError,
    ProjectValidationError,
)

ROOT = Path(__file__).resolve().parents[1]
QUARTER = ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)
IDENTITY = ClipTransform()


def _clip(project: Project, clip_id: str):
    return next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == clip_id)


def test_old_clip_without_transform_migrates_to_full_frame_identity(phase12_project: Project) -> None:
    assert CURRENT_SCHEMA_VERSION == 1
    raw = deepcopy(phase12_project.to_dict())
    count = 0
    for sequence in raw["sequences"]:
        for track in sequence["tracks"]:
            for clip in track["clips"]:
                del clip["transform"]
                count += 1
    assert count == 5
    loaded = Project.from_dict(raw)
    assert all(c.transform == IDENTITY for s in loaded.sequences for t in s.tracks for c in t.clips)
    assert all("transform" in c.to_dict() for s in loaded.sequences for t in s.tracks for c in t.clips)
    old_file = Project.load(ROOT / "samples/phase12/phase12_demo.project.json")
    assert all(c.transform == IDENTITY for s in old_file.sequences for t in s.tracks for c in t.clips)


def test_default_identity_is_emitted_and_nonidentity_roundtrips(
        phase12_project: Project, tmp_path: Path) -> None:
    project = deepcopy(phase12_project)
    clip = _clip(project, "clip_v2")
    assert clip.transform == IDENTITY
    assert clip.to_dict()["transform"] == {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}
    clip.transform = QUARTER
    project.validate()
    raw = json.loads(project.to_json())
    assert raw["sequences"][0]["tracks"][1]["clips"][0]["transform"] == {
        "x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5}
    loaded = Project.from_dict(raw)
    assert loaded == project and _clip(loaded, "clip_v2").transform == QUARTER
    path = tmp_path / "transform.project.json"
    project.save(path)
    assert _clip(Project.load(path), "clip_v2").transform == QUARTER


@pytest.mark.parametrize("mutation,match", [
    (lambda t: t.pop("width"), "missing required field"),
    (lambda t: t.update(opacity=1.0), "unknown field.*opacity"),
    (lambda t: t.update(rotation=0.0), "unknown field.*rotation"),
    (lambda t: t.update(x=True), "transform.x: expected a finite number"),
    (lambda t: t.update(y=None), "transform.y: expected a finite number"),
    (lambda t: t.update(width="0.5"), "transform.width: expected a finite number"),
])
def test_transform_json_contract_rejects_missing_unknown_and_bad_types(
        phase12_project: Project, mutation, match: str) -> None:
    raw = deepcopy(phase12_project.to_dict())
    transform = raw["sequences"][0]["tracks"][1]["clips"][0]["transform"]
    mutation(transform)
    with pytest.raises(ProjectFormatError, match=match):
        Project.from_dict(raw)


def test_transform_json_rejects_nonfinite_values(phase12_project: Project) -> None:
    for key in ("x", "y", "width", "height"):
        for value in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ProjectFormatError, match=rf"transform\.{key}: expected a finite number"):
                ClipTransform.from_dict({"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0, key: value})


@pytest.mark.parametrize("transform", [
    ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5),
    ClipTransform(x=0.1, y=0.2, width=0.9, height=0.8),
    ClipTransform(x=0.0, y=0.0, width=1.0, height=1.0),
])
def test_geometry_accepts_in_canvas_rectangles(phase12_project: Project, transform: ClipTransform) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = transform
    assert project.issues() == []
    assert _clip(project, "clip_v2").transform == transform  # no clamping or rounding


@pytest.mark.parametrize("transform", [
    ClipTransform(x=-0.1, y=0.0, width=0.5, height=0.5),
    ClipTransform(x=0.0, y=-0.1, width=0.5, height=0.5),
    ClipTransform(x=0.0, y=0.0, width=0.0, height=0.5),
    ClipTransform(x=0.0, y=0.0, width=0.5, height=0.0),
    ClipTransform(x=0.0, y=0.0, width=1.2, height=0.5),
    ClipTransform(x=0.0, y=0.0, width=0.5, height=1.2),
    ClipTransform(x=0.6, y=0.0, width=0.5, height=0.5),
    ClipTransform(x=0.0, y=0.6, width=0.5, height=0.5),
    ClipTransform(x=0.0, y=0.0, width=float("nan"), height=0.5),
])
def test_geometry_rejects_out_of_bounds_and_nonfinite_values(
        phase12_project: Project, transform: ClipTransform) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = transform
    with pytest.raises(ProjectValidationError) as raised:
        project.validate()
    assert raised.value.code == "transform_invalid"
    assert any(issue.startswith("transform_invalid:") for issue in raised.value.issues)


def test_geometry_raw_json_invalid_is_rejected_with_transform_invalid(phase12_project: Project) -> None:
    raw = deepcopy(phase12_project.to_dict())
    raw["sequences"][0]["tracks"][1]["clips"][0]["transform"]["width"] = 1.5
    with pytest.raises(ProjectValidationError) as raised:
        Project.from_dict(raw)
    assert raised.value.code == "transform_invalid"


def test_geometry_uses_small_float_tolerance_without_clamping(phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    near = ClipTransform(x=0.1, y=0.2, width=0.9000000000005, height=0.8000000000005)
    _clip(project, "clip_v2").transform = near
    assert project.issues() == []
    assert _clip(project, "clip_v2").transform == near
    assert _clip(project, "clip_v2").transform.to_dict() == near.to_dict()
    over = ClipTransform(x=0.1, y=0.2, width=0.9000001, height=0.8)
    _clip(project, "clip_v2").transform = over
    with pytest.raises(ProjectValidationError) as raised:
        project.validate()
    assert raised.value.code == "transform_invalid"


def test_split_copies_transform_and_add_clip_uses_identity(phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = QUARTER
    before = project.to_json()
    split, changed = apply_clip_edit(project, "seq_p12", {
        "type": "splitClip", "clipId": "clip_v2", "atFrame": 90, "newClipId": "clip_v2_transform_right",
    })
    assert changed and project.to_json() == before
    assert _clip(split, "clip_v2").transform == QUARTER
    assert _clip(split, "clip_v2_transform_right").transform == QUARTER
    added, changed_add = apply_clip_edit(split, "seq_p12", {
        "type": "addClip", "assetId": "asset_a1", "trackId": "track_v2",
        "timelineStart": 150, "newClipId": "clip_added_transform_identity",
    })
    assert changed_add
    assert _clip(added, "clip_added_transform_identity").transform == IDENTITY
