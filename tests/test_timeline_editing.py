from __future__ import annotations
import json
import pytest
from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.project import FrameRate, MediaAsset, Project
from mediastudio.ui.timeline_window import MltProjectCompiler, TimelineHost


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


def _blue_preview(host):
    from PySide6.QtGui import QImage
    import base64
    data = json.loads(host.getPreview())
    image = QImage.fromData(base64.b64decode(data["data_url"].split(",", 1)[1]), "PNG")
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    return color.red(), color.green(), color.blue()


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


def test_host_apply_undo_redo_are_authoritative_and_refresh_real_preview(qapp, phase12_project: Project) -> None:
    host = TimelineHost(phase12_project, playhead_frame=75, preview_width=320)
    try:
        r, g, b = _blue_preview(host)
        assert g > 140 and r < 90 and b < 120  # V3 green at frame75
        snap0 = json.loads(host.getSnapshot())
        assert snap0["revision"] == 1 and snap0["history"] == {"undo_depth": 0, "redo_depth": 0, "can_undo": False, "can_redo": False}
        result = json.loads(host.applyClipEdit(json.dumps({"type": "moveClip", "clipId": "clip_v3", "timelineStart": 180, "base_revision": 1, "playhead_frame": 75})))
        assert result["ok"] and result["changed"] and result["revision"] == 2
        assert result["snapshot"] == host.current_snapshot
        assert _clip(host._project, "clip_v3").timeline_start == 180
        assert result["snapshot"]["history"]["undo_depth"] == 1 and result["snapshot"]["history"]["redo_depth"] == 0
        r, g, b = _blue_preview(host)
        assert b > 200 and 80 < g < 140 and r < 70  # V3 moved away -> V2 blue now visible
        stale = json.loads(host.applyClipEdit(json.dumps({"type": "moveClip", "clipId": "clip_v3", "timelineStart": 60, "base_revision": 1})))
        assert not stale["ok"] and stale["code"] == "stale_revision" and host.current_snapshot["revision"] == 2
        undone = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undone["ok"] and undone["revision"] == 3 and _clip(host._project, "clip_v3").timeline_start == 60
        assert undone["snapshot"]["history"]["undo_depth"] == 0 and undone["snapshot"]["history"]["redo_depth"] == 1
        r, g, b = _blue_preview(host)
        assert g > 140 and r < 90 and b < 120
        redone = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert redone["ok"] and redone["revision"] == 4 and _clip(host._project, "clip_v3").timeline_start == 180
        assert redone["snapshot"]["history"]["undo_depth"] == 1 and redone["snapshot"]["history"]["redo_depth"] == 0
        nothing = json.loads(host.redo(json.dumps({"base_revision": 4})))
        assert not nothing["ok"] and nothing["code"] == "nothing_to_redo" and host.current_snapshot["revision"] == 4
    finally:
        host.close()


def test_preview_recompile_failure_rolls_back_project_history_and_revision(qapp, phase12_project: Project, monkeypatch) -> None:
    host = TimelineHost(phase12_project, playhead_frame=75, preview_width=320)
    try:
        before = host.getSnapshot()
        before_preview = host.getPreview()
        original = MltProjectCompiler.compile
        def fail(*args, **kwargs):
            raise RuntimeError("synthetic preview compile failure")
        monkeypatch.setattr(MltProjectCompiler, "compile", fail)
        response = json.loads(host.applyClipEdit(json.dumps({"type": "moveClip", "clipId": "clip_v3", "timelineStart": 180, "base_revision": 1, "playhead_frame": 75})))
        assert not response["ok"] and response["code"] == "preview_failed" and "synthetic preview compile failure" in response["message"]
        assert host.getSnapshot() == before and host.getPreview() == before_preview
        assert host.current_snapshot["revision"] == 1 and host.current_snapshot["history"]["undo_depth"] == 0
        assert _clip(host._project, "clip_v3").timeline_start == 60
        assert host.session is not None
        monkeypatch.setattr(MltProjectCompiler, "compile", original)
        ok = json.loads(host.applyClipEdit(json.dumps({"type": "moveClip", "clipId": "clip_v3", "timelineStart": 180, "base_revision": 1, "playhead_frame": 75})))
        assert ok["ok"] and ok["revision"] == 2 and _clip(host._project, "clip_v3").timeline_start == 180
    finally:
        host.close()


def test_host_split_delete_ripple_and_deleting_last_clip_emit_null_preview_undoable(qapp, phase12_project: Project) -> None:
    import copy
    host = TimelineHost(phase12_project, playhead_frame=90, preview_width=320)
    try:
        split = json.loads(host.applyClipEdit(json.dumps({"type": "splitClip", "clipId": "clip_v2", "atFrame": 90, "newClipId": "clip_v2_right", "base_revision": 1, "playhead_frame": 90})))
        assert split["ok"] and split["snapshot"]["revision"] == 2
        clips = next(t for t in host._project.sequences[0].tracks if t.id == "track_v2").clips
        assert [(c.id, c.timeline_start, c.source_in, c.source_out) for c in clips] == [("clip_v2", 30, 0, 60), ("clip_v2_right", 90, 60, 120)]
        # Ripple delete first half: right half closes gap to start at30.
        rip = json.loads(host.applyClipEdit(json.dumps({"type": "deleteClip", "clipId": "clip_v2", "mode": "ripple", "base_revision": 2, "playhead_frame": 90})))
        assert rip["ok"] and rip["snapshot"]["revision"] == 3
        right = next(t for t in host._project.sequences[0].tracks if t.id == "track_v2").clips[0]
        assert (right.id, right.timeline_start, right.source_in, right.source_out) == ("clip_v2_right", 30, 60, 120)
        undone = json.loads(host.undo(json.dumps({"base_revision": 3, "playhead_frame": 90})))
        assert undone["ok"] and len(next(t for t in host._project.sequences[0].tracks if t.id == "track_v2").clips) == 2
        # Project containing one clip: deleting it is valid and publishes explicit null preview.
        single = copy.deepcopy(phase12_project)
        single.sequences[0].tracks = [t for t in single.sequences[0].tracks if t.id == "track_v3"]
        empty_host = TimelineHost(single, playhead_frame=75, preview_width=320)
        try:
            assert json.loads(empty_host.getPreview())["frame"] == 75
            deleted = json.loads(empty_host.applyClipEdit(json.dumps({"type": "deleteClip", "clipId": "clip_v3", "base_revision": 1})))
            assert deleted["ok"] and deleted["snapshot"]["revision"] == 2
            assert empty_host._project.sequences[0].duration_frames == 0
            assert empty_host.session is None and json.loads(empty_host.getPreview())["frame"] is None
            assert deleted["snapshot"]["playhead_frame"] == 0 and deleted["snapshot"]["history"]["undo_depth"] == 1
            assert json.loads(empty_host.playbackCommand(json.dumps({"action": "play"})))["code"] == "no_preview"
            restored = json.loads(empty_host.undo(json.dumps({"base_revision": 2, "playhead_frame": 0})))
            assert restored["ok"] and empty_host.session is not None
            assert empty_host._project.sequences[0].duration_frames == 120
            assert json.loads(empty_host.getPreview())["frame"] == 0
        finally:
            empty_host.close()
    finally:
        host.close()


def test_add_asset_clip_validation_reuse_preview_undo_redo_and_duplicate_id(qapp, phase12_project: Project) -> None:
    import copy
    # Pure authoritative validation: overlap, wrong track audio, fps mismatch, duplicate id.
    with pytest.raises(EditCommandError) as overlap:
        apply_clip_edit(phase12_project, "seq_p12", {"type": "addClip", "assetId": "asset_a1", "trackId": "track_v3", "timelineStart": 50, "newClipId": "new"})
    assert overlap.value.code == "clip_overlap"
    with pytest.raises(EditCommandError) as audio:
        apply_clip_edit(phase12_project, "seq_p12", {"type": "addClip", "assetId": "asset_v1", "trackId": "track_a1", "timelineStart": 240, "newClipId": "new"})
    assert audio.value.code == "audio_track_without_audio"
    with pytest.raises(EditCommandError) as duplicate:
        apply_clip_edit(phase12_project, "seq_p12", {"type": "addClip", "assetId": "asset_a1", "trackId": "track_v3", "timelineStart": 150, "newClipId": "clip_v1"})
    assert duplicate.value.code == "duplicate_clip_id"
    wrong_fps = copy.deepcopy(phase12_project)
    wrong_fps.media_assets.append(MediaAsset(id="asset_25fps", name="25", path=wrong_fps.media_assets[0].path, duration_frames=200, frame_rate=FrameRate(25, 1), width=1280, height=720))
    with pytest.raises(EditCommandError) as fps:
        apply_clip_edit(wrong_fps, "seq_p12", {"type": "addClip", "assetId": "asset_25fps", "trackId": "track_v3", "timelineStart": 150, "newClipId": "new"})
    assert fps.value.code == "frame_rate_mismatch"
    # Add same asset already used by clip_v2/A1 as a new independent full-length V3 clip at150.
    host = TimelineHost(phase12_project, playhead_frame=200, preview_width=320)
    try:
        before = _blue_preview(host)
        # frame200 original is dark V1; after adding blue asset on top V3 from150..390 real preview becomes blue.
        result = json.loads(host.applyClipEdit(json.dumps({"type": "addClip", "assetId": "asset_a1", "trackId": "track_v3", "timelineStart": 150, "newClipId": "clip_reuse", "base_revision": 1, "playhead_frame": 200})))
        assert result["ok"] and result["revision"] == 2 and result["snapshot"]["history"]["undo_depth"] == 1
        added = next(c for t in host._project.sequences[0].tracks if t.id == "track_v3" for c in t.clips if c.id == "clip_reuse")
        assert (added.asset_id, added.timeline_start, added.source_in, added.source_out) == ("asset_a1", 150, 0, 240)
        assert next(t for t in host._project.sequences[0].tracks if t.id == "track_v2").clips[0].timeline_start == 30  # other use untouched
        r, g, b = _blue_preview(host); assert b > 180 and g > 80 and r < 80, (r, g, b)
        undone = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 200})))
        assert undone["ok"] and not any(c.id == "clip_reuse" for t in host._project.sequences[0].tracks for c in t.clips)
        r, g, b = _blue_preview(host); assert b < 160 and g < 120, (r, g, b)
        redone = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 200})))
        assert redone["ok"] and any(c.id == "clip_reuse" for t in host._project.sequences[0].tracks for c in t.clips)
        r, g, b = _blue_preview(host); assert b > 180 and g > 80 and r < 80, (r, g, b)
        rejected = json.loads(host.applyClipEdit(json.dumps({"type": "addClip", "assetId": "asset_v1", "trackId": "track_a2", "timelineStart": 150, "newClipId": "bad_audio", "base_revision": host.current_snapshot["revision"]})))
        assert not rejected["ok"] and rejected["code"] == "audio_track_without_audio" and host.current_snapshot["revision"] == 4
    finally:
        host.close()
