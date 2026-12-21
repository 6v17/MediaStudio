from __future__ import annotations
import json
from pathlib import Path
import pytest
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineHost


def _move(host, start=180, base=None, playhead=75):
    return json.loads(host.applyClipEdit(json.dumps({"type": "moveClip", "clipId": "clip_v3", "timelineStart": start, "base_revision": host.current_snapshot["revision"] if base is None else base, "playhead_frame": playhead})))


def test_atomic_save_autosave_dirty_and_reload(qapp, phase12_project: Project, tmp_path: Path) -> None:
    path = tmp_path / "demo.project.json"
    phase12_project.save(path)
    original_text = path.read_text(encoding="utf-8")
    host = TimelineHost(phase12_project, project_path=path, playhead_frame=75, preview_width=320)
    try:
        snap = json.loads(host.getSnapshot())
        assert snap["persistence"]["dirty"] is False and snap["persistence"]["save_available"] is True
        assert snap["persistence"]["file_name"] == path.name and snap["persistence"]["error"] is None
        assert not host.is_dirty
        result = _move(host)
        assert result["ok"] and host.is_dirty
        assert result["snapshot"]["persistence"]["dirty"] is True
        assert result["snapshot"]["persistence"]["autosave_status"] == "scheduled"
        # Explicit save has not happened: disk still has the original project.
        assert path.read_text(encoding="utf-8") == original_text
        host._autosave_now()
        autosave = Path(str(path) + ".autosave.json")
        assert autosave.is_file() and json.loads(host.getSnapshot())["persistence"]["autosave_status"] == "written"
        assert host.is_dirty and path.read_text(encoding="utf-8") == original_text
        recovered = json.loads(host.undo(json.dumps({"base_revision": host.current_snapshot["revision"], "playhead_frame": 75})))
        assert recovered["ok"] and not host.is_dirty  # undo back to disk baseline clears dirty
        host.redo(json.dumps({"base_revision": host.current_snapshot["revision"], "playhead_frame": 75}))
        assert host.is_dirty
        saved = json.loads(host.saveProject(""))
        assert saved["ok"] and not host.is_dirty and saved["snapshot"]["persistence"]["dirty"] is False
        assert autosave.exists() is False
        on_disk = Project.load(path, check_files=True)
        assert on_disk == host._project
        assert next(c for t in on_disk.sequences[0].tracks for c in t.clips if c.id == "clip_v3").timeline_start == 180
    finally:
        host.close()


def test_save_failure_keeps_disk_and_dirty_state(qapp, phase12_project: Project, tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "demo.project.json"
    phase12_project.save(path)
    original = path.read_bytes()
    host = TimelineHost(phase12_project, project_path=path, playhead_frame=75, preview_width=320)
    try:
        assert _move(host)["ok"] and host.is_dirty
        def deny(self, target):
            raise PermissionError("synthetic disk denied")
        monkeypatch.setattr(Project, "save", deny)
        response = json.loads(host.saveProject(""))
        assert response["ok"] is False and response["code"] == "save_failed" and "synthetic disk denied" in response["message"]
        assert host.is_dirty and host.current_snapshot["persistence"]["dirty"] is True
        assert "Save failed" in host.current_snapshot["persistence"]["error"]
        assert path.read_bytes() == original
        assert next(c for t in host._project.sequences[0].tracks for c in t.clips if c.id == "clip_v3").timeline_start == 180
    finally:
        host.close()


def test_atomic_replace_failure_cleans_temp_and_preserves_file(phase12_project: Project, tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "atomic.project.json"
    phase12_project.save(path)
    original = path.read_bytes()
    import os
    real_replace = os.replace
    def fail(src, dst):
        if Path(dst) == path:
            raise OSError("synthetic replace failure")
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="synthetic replace failure"):
        phase12_project.save(path)
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".*.tmp"))


def test_autosave_recovery_is_explicit_and_atomic(qapp, phase12_project: Project, tmp_path: Path) -> None:
    path = tmp_path / "recover.project.json"
    phase12_project.save(path)
    original_text = path.read_text(encoding="utf-8")
    first = TimelineHost(phase12_project, project_path=path, playhead_frame=75, preview_width=320)
    try:
        assert _move(first)["ok"]
        first._autosave_now()
        edited_json = first._project.to_json()
    finally:
        first.close()
    assert path.read_text(encoding="utf-8") == original_text  # autosave never overwrote user file
    second = TimelineHost(phase12_project, project_path=path, playhead_frame=75, preview_width=320)
    try:
        snap = json.loads(second.getSnapshot())
        assert snap["persistence"]["recovery_available"] is True and snap["persistence"]["dirty"] is False
        assert second._project.to_json() == original_text
        recovered = json.loads(second.recoverAutosave(json.dumps({"base_revision": 1})))
        assert recovered["ok"] and second._project.to_json() == edited_json
        assert second.is_dirty and second.current_snapshot["persistence"]["recovery_available"] is False
        assert recovered["snapshot"]["history"]["undo_depth"] == 1
        assert path.read_text(encoding="utf-8") == original_text
        assert json.loads(second.saveProject(""))["ok"]
        assert Path(str(path) + ".autosave.json").exists() is False
        assert second._project.to_json() == edited_json
    finally:
        second.close()
