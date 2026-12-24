from __future__ import annotations

from copy import deepcopy

from mediastudio.core.project import Project
from mediastudio.native_placement import plan_asset_placement, validate_add_clip


def _project_dict(project: Project) -> dict:
    return project.to_dict()


def _track(project: dict, track_id: str) -> dict:
    return next(t for t in project["sequences"][0]["tracks"] if t["id"] == track_id)


def test_python_planner_matches_g67_playhead_and_append_cases(phase12_project: Project) -> None:
    project = _project_dict(phase12_project)
    seq = phase12_project.active_sequence.id
    assert plan_asset_placement(project, seq, "asset_a2", 150, "playhead", "__plan__") == {
        "ok": True, "trackId": "track_v2", "trackName": "V2", "timelineStart": 150, "durationFrames": 240,
    }
    full = plan_asset_placement(project, seq, "asset_a2", 75, "playhead", "__plan__")
    assert full["ok"] is False and full["code"] == "clip_overlap"
    assert plan_asset_placement(project, seq, "asset_a2", 0, "append", "__plan__") == {
        "ok": True, "trackId": "track_v1", "trackName": "V1", "timelineStart": 240, "durationFrames": 240,
    }


def test_python_planner_locked_disabled_audio_and_error_parity(phase12_project: Project) -> None:
    project = _project_dict(phase12_project)
    seq = phase12_project.active_sequence.id
    _track(project, "track_v1")["locked"] = True
    locked_one = plan_asset_placement(project, seq, "asset_a2", 0, "append", "__plan__")
    assert locked_one["ok"] and locked_one["trackId"] == "track_v2" and locked_one["timelineStart"] == 240
    for track_id in ("track_v2", "track_v3"):
        _track(project, track_id)["locked"] = True
    all_locked = plan_asset_placement(project, seq, "asset_a2", 0, "append", "__plan__")
    assert all_locked["ok"] is False and all_locked["code"] == "track_locked"

    disabled = _project_dict(phase12_project)
    _track(disabled, "track_v1")["enabled"] = False
    assert plan_asset_placement(disabled, seq, "asset_a2", 0, "append", "__plan__")["trackId"] == "track_v1"

    audio_project = deepcopy(_project_dict(phase12_project))
    base = next(a for a in audio_project["media_assets"] if a["id"] == "asset_a1")
    audio_project["media_assets"].append({**base, "id": "asset_audio_only", "name": "Audio only", "kind": "audio"})
    audio = plan_asset_placement(audio_project, seq, "asset_audio_only", 0, "append", "__plan__")
    assert audio["ok"] and audio["trackId"] == "track_a1" and audio["timelineStart"] == 240

    bad_id = validate_add_clip(_project_dict(phase12_project), seq, "asset_a2", "track_v2", 150, "clip_v1")
    assert bad_id["ok"] is False and bad_id["code"] == "duplicate_clip_id"
    bad_frame = validate_add_clip(_project_dict(phase12_project), seq, "asset_a2", "track_v2", -1, "__plan__")
    assert bad_frame["ok"] is False and bad_frame["code"] == "invalid_frame"
