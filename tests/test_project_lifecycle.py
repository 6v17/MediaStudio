from __future__ import annotations
from copy import deepcopy
import json
from pathlib import Path
import pytest
from mediastudio.core.project import Project, Sequence
from mediastudio.core.project_lifecycle import ProjectLifecycleError, activate_sequence, add_track, create_blank_project, create_sequence, remove_track
from mediastudio.ui.timeline_window import TimelineHost


def test_blank_project_sequence_track_pure_commands_and_protection(phase12_project) -> None:
    project = create_blank_project("My First Cut")
    assert (project.name, project.media_assets, len(project.sequences)) == ("My First Cut", [], 1)
    first = project.active_sequence
    assert first is not None and first.duration_frames == 0 and [(t.name, t.kind.value) for t in first.tracks] == [("V1", "video"), ("A1", "audio")]
    assert not any(t.clips for t in first.tracks)
    project2, seq2 = create_sequence(project)
    assert project2.active_sequence_id == seq2 and len(project2.sequences) == 2 and project2.sequences[1].name == "Sequence 02"
    back, changed = activate_sequence(project2, first.id)
    assert changed and back.active_sequence_id == first.id
    same, changed_again = activate_sequence(back, first.id)
    assert same is back and changed_again is False
    with pytest.raises(ProjectLifecycleError) as unknown:
        activate_sequence(project, "seq_missing")
    assert unknown.value.code == "unknown_sequence"
    added, vid = add_track(back, first.id, "video")
    seq = added.get_sequence(first.id); assert [t.name for t in seq.tracks] == ["V1", "A1", "V2"]
    added2, aid = add_track(added, first.id, "audio"); assert [t.name for t in added2.get_sequence(first.id).tracks] == ["V1", "A1", "V2", "A2"]
    removed = remove_track(added2, first.id, vid); assert len(removed.get_sequence(first.id).tracks) == 3
    with pytest.raises(ProjectLifecycleError) as badkind:
        add_track(added2, first.id, "fx")
    assert badkind.value.code == "invalid_track_kind"
    # Existing non-empty track is protected from accidental deletion; input unchanged.
    before = deepcopy(phase12_project)
    with pytest.raises(ProjectLifecycleError) as inuse:
        remove_track(phase12_project, "seq_p12", "track_v3")
    assert inuse.value.code == "track_not_empty" and "1 clip" in str(inuse.value)
    assert phase12_project == before
    # New empty sequence skeleton survives canonical JSON round-trip.
    out = create_blank_project("Roundtrip")
    text = json.dumps(out.to_dict())
    loaded = Project.from_dict(json.loads(text)); loaded.validate()
    assert loaded == out


def test_host_new_blank_sequences_add_remove_tracks_undo_and_open_saveas(qapp, phase12_project, tmp_path: Path) -> None:
    old_path = tmp_path / "old.project.json"; phase12_project.save(old_path)
    host = TimelineHost(phase12_project, project_path=old_path, playhead_frame=75, preview_width=240)
    try:
        # Non-empty track removal refused before any state change.
        refused = json.loads(host.removeTrack(json.dumps({"track_id": "track_v3", "base_revision": 1})))
        assert refused["code"] == "track_not_empty" and host.current_snapshot["revision"] == 1
        added = json.loads(host.addTrack(json.dumps({"kind": "video", "base_revision": 1})))
        assert added["ok"] and added["revision"] == 2 and added["snapshot"]["history"]["undo_depth"] == 1
        assert [t.name for t in host._project.sequences[0].tracks] == ["V1", "V2", "V3", "A1", "A2", "V4"]
        undone = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undone["ok"] and len(host._project.sequences[0].tracks) == 5
        redone = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert redone["ok"] and len(host._project.sequences[0].tracks) == 6
        removed = json.loads(host.removeTrack(json.dumps({"track_id": added["track_id"], "base_revision": 4})))
        assert removed["ok"] and len(host._project.sequences[0].tracks) == 5
        # New project: actual blank saved file, empty preview is valid, not a preview error.
        new_path = tmp_path / "fresh" / "MyFirstCut.project.json"
        created = json.loads(host.newProjectAt(json.dumps({"path": str(new_path)})))
        assert created["ok"] and new_path.is_file() and created["preview_error"] is None
        assert host.current_snapshot["revision"] == 1 and host.is_dirty is False
        assert len(host._project.media_assets) == 0 and len(host._project.sequences) == 1
        assert host.current_snapshot["project"]["sequences"][0]["tracks"][0]["name"] == "V1"
        assert host.session is None and json.loads(host.getPreview())["frame"] is None
        assert host.current_snapshot["persistence"]["error"] is None and host.current_snapshot["persistence"]["file_name"] == new_path.name
        first_seq = host._sequence_id
        made = json.loads(host.createSequence(json.dumps({"base_revision": 1})))
        assert made["ok"] and made["revision"] == 2 and len(host._project.sequences) == 2 and host._sequence_id == made["sequence_id"] != first_seq
        assert host.current_snapshot["history"]["can_undo"] is False
        assert host._project.active_sequence_id == made["sequence_id"]
        switched = json.loads(host.selectSequence(json.dumps({"sequence_id": first_seq, "base_revision": 2})))
        assert switched["ok"] and host._sequence_id == first_seq and host.current_snapshot["revision"] == 3
        track_added = json.loads(host.addTrack(json.dumps({"kind": "audio", "base_revision": 3})))
        assert track_added["ok"] and host._project.get_sequence(first_seq).audio_tracks[-1].name == "A2"
        track_removed = json.loads(host.removeTrack(json.dumps({"track_id": track_added["track_id"], "base_revision": 4})))
        assert track_removed["ok"] and [t.name for t in host._project.get_sequence(first_seq).tracks] == ["V1", "A1"]
        assert json.loads(host.saveProject(""))["ok"]
        on_disk = Project.load(new_path, check_files=True)
        assert [s.name for s in on_disk.sequences] == ["Sequence 01", "Sequence 02"] and len(on_disk.media_assets) == 0
        # Open original demo -> timeline/assets/preview return; stale history is cleared.
        opened = json.loads(host.openProjectAt(json.dumps({"path": str(old_path)})))
        assert opened["ok"] and host._revision == 1 and len(host._project.media_assets) == 3 and host.current_snapshot["history"]["undo_depth"] == 0
        assert host.session is not None and json.loads(host.getPreview())["frame"] == 0
        # Save As from original sample with relative paths into another directory normalizes refs and writes cleanly.
        sample_host = TimelineHost(Project.load(Path(__file__).resolve().parents[1] / "samples/phase12/phase12_demo.project.json", check_files=True), project_path=Path(__file__).resolve().parents[1] / "samples/phase12/phase12_demo.project.json", playhead_frame=75, preview_width=240)
        try:
            target = tmp_path / "saved-as" / "Portable.project.json"
            saved = json.loads(sample_host.saveProjectAsAt(json.dumps({"path": str(target)})))
            assert saved["ok"] and target.is_file() and sample_host.is_dirty is False
            assert sample_host._project_path == target.resolve() and sample_host.current_snapshot["persistence"]["file_name"] == target.name
            reloaded = Project.load(target, check_files=True)
            assert len(reloaded.media_assets) == 3 and all(Path(a.path).is_absolute() for a in reloaded.media_assets)
            assert json.loads(sample_host.undo(json.dumps({"base_revision": 1, "playhead_frame": 75})))["code"] == "nothing_to_undo"
        finally:
            sample_host.close()
        bad = json.loads(host.openProjectAt(json.dumps({"path": str(tmp_path / "missing.project.json")})))
        assert bad["ok"] is False and bad["code"] == "project_not_found" and host._project_path == old_path
    finally:
        host.close()
