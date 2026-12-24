from __future__ import annotations
import pytest
from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.project import Project


def _clip(project, cid):
    return next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == cid)


def test_python_authoritative_commands_match_frame_semantics(phase12_project: Project) -> None:
    moved, changed = apply_clip_edit(phase12_project, "seq_p12", {"type": "moveClip", "clipId": "clip_v2", "timelineStart": 90})
    assert changed and _clip(moved, "clip_v2").timeline_start == 90
    assert (_clip(moved, "clip_v2").source_in, _clip(moved, "clip_v2").source_out) == (0, 120)
    assert _clip(phase12_project, "clip_v2").timeline_start == 30
    assert apply_clip_edit(phase12_project, "seq_p12", {"type": "moveClip", "clipId": "clip_v2", "timelineStart": 30})[1] is False
    left, _ = apply_clip_edit(phase12_project, "seq_p12", {"type": "trimClipStart", "clipId": "clip_v2", "timelineStart": 50})
    assert (_clip(left, "clip_v2").timeline_start, _clip(left, "clip_v2").source_in, _clip(left, "clip_v2").source_out) == (50, 20, 120)
    right, _ = apply_clip_edit(phase12_project, "seq_p12", {"type": "trimClipEnd", "clipId": "clip_v2", "timelineEnd": 100})
    assert (_clip(right, "clip_v2").timeline_start, _clip(right, "clip_v2").source_in, _clip(right, "clip_v2").source_out) == (30, 0, 70)
    extended, _ = apply_clip_edit(phase12_project, "seq_p12", {"type": "trimClipEnd", "clipId": "clip_v2", "timelineEnd": 999})
    assert _clip(extended, "clip_v2").source_out == 240
    with pytest.raises(EditCommandError):
        apply_clip_edit(phase12_project, "seq_p12", {"type": "deleteClipX", "clipId": "clip_v2"})
    with pytest.raises(EditCommandError):
        apply_clip_edit(phase12_project, "seq_p12", {"type": "moveClip", "clipId": "ghost", "timelineStart": 0})


def test_python_delete_lift_ripple_and_split_match_frontend_semantics(phase12_project: Project) -> None:
    # Lift: clip_v3 [60,120) removed; later clip stays at 180 on same track.
    import copy
    p = copy.deepcopy(phase12_project)
    v3 = next(t for t in p.sequences[0].tracks if t.id == "track_v3")
    from mediastudio.core.project import Clip
    v3.clips.append(Clip(id="later", asset_id="asset_a1", timeline_start=180, source_in=0, source_out=40))
    lifted, changed = apply_clip_edit(p, "seq_p12", {"type": "deleteClip", "clipId": "clip_v3"})
    assert changed and [c.id for c in next(t for t in lifted.sequences[0].tracks if t.id == "track_v3").clips] == ["later"]
    assert next(c for t in lifted.sequences[0].tracks if t.id == "track_v3" for c in t.clips if c.id == "later").timeline_start == 180
    rippled, _ = apply_clip_edit(p, "seq_p12", {"type": "deleteClip", "clipId": "clip_v3", "mode": "ripple"})
    assert next(c for t in rippled.sequences[0].tracks if t.id == "track_v3" for c in t.clips if c.id == "later").timeline_start == 120
    # Split exact integer frame; timeline/source ranges stay contiguous.
    split, _ = apply_clip_edit(phase12_project, "seq_p12", {"type": "splitClip", "clipId": "clip_v2", "atFrame": 90, "newClipId": "clip_v2_right"})
    clips = next(t for t in split.sequences[0].tracks if t.id == "track_v2").clips
    assert [(c.id, c.timeline_start, c.source_in, c.source_out) for c in clips] == [("clip_v2", 30, 0, 60), ("clip_v2_right", 90, 60, 120)]
    assert _clip(split, "clip_v2_right").timeline_start + _clip(split, "clip_v2_right").source_out - _clip(split, "clip_v2_right").source_in == 150
    for bad in ({"atFrame": 30, "newClipId": "x"}, {"atFrame": 150, "newClipId": "x"}, {"atFrame": 90, "newClipId": "clip_v1"}):
        assert apply_clip_edit(phase12_project, "seq_p12", {"type": "splitClip", "clipId": "clip_v2", **bad})[1] is False
    with pytest.raises(EditCommandError):
        apply_clip_edit(phase12_project, "seq_p12", {"type": "deleteClip", "clipId": "clip_v2", "mode": "explode"})
