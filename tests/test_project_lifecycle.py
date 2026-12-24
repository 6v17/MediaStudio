from __future__ import annotations
from copy import deepcopy
import json
import pytest
from mediastudio.core.project import Project
from mediastudio.core.project_lifecycle import ProjectLifecycleError, activate_sequence, add_track, create_blank_project, create_sequence, remove_track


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
