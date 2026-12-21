from __future__ import annotations
import json
from pathlib import Path
import shutil
import time
import pytest
from PySide6.QtCore import QEventLoop, QTimer
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineHost
import mediastudio.ui.timeline_window as window_module


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def test_qt_file_dialog_background_probe_feedback_authority_autosave_save_and_undo(qapp, phase12_project: Project, tmp_path: Path, monkeypatch) -> None:
    source = Path(__file__).resolve().parents[1] / "samples/phase12/a1_blue_440.mp4"
    imported_file = tmp_path / "my new clip.mp4"
    shutil.copy2(source, imported_file)
    missing = tmp_path / "missing.mp4"
    project_path = tmp_path / "library.project.json"
    phase12_project.save(project_path)
    original_text = project_path.read_text(encoding="utf-8")
    host = TimelineHost(phase12_project, project_path=project_path, playhead_frame=75, preview_width=320)
    events: list[dict] = []
    host.mediaImportChanged.connect(lambda raw: events.append(json.loads(raw)))
    from PySide6.QtWidgets import QFileDialog
    dialog_calls: list[tuple] = []
    answers = [[], [str(imported_file), str(imported_file), str(missing)]]
    def fake_dialog(*args, **kwargs):
        dialog_calls.append((args, kwargs)); return answers[len(dialog_calls) - 1], "Video files"
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", staticmethod(fake_dialog))
    real_probe = window_module.probe_media
    def slow_probe(path):
        time.sleep(0.45)
        return real_probe(path)
    monkeypatch.setattr(window_module, "probe_media", slow_probe)
    ticks: list[float] = []
    timer = QTimer(); timer.setInterval(15); timer.timeout.connect(lambda: ticks.append(time.perf_counter())); timer.start()
    try:
        cancelled = json.loads(host.chooseMediaFiles())
        assert cancelled["ok"] is False and cancelled["code"] == "cancelled"
        assert dialog_calls and "*.mp4" in dialog_calls[0][0][3]
        started = time.perf_counter()
        accepted = json.loads(host.chooseMediaFiles())
        elapsed = time.perf_counter() - started
        assert accepted["ok"] is True and accepted["state"] == "probing" and accepted["total"] == 3
        assert elapsed < 0.35, f"file probing blocked the GUI call for {elapsed:.3f}s"
        assert host._import_thread is not None and host._import_thread.name == "MediaStudio-Import"
        assert host._import_thread.is_alive()
        # Main-thread edits/save are refused while background probe owns a copy.
        busy_edit = json.loads(host.applyClipEdit(json.dumps({"type": "moveClip", "clipId": "clip_v3", "timelineStart": 180, "base_revision": 1})))
        assert busy_edit["code"] == "import_in_progress"
        busy_save = json.loads(host.saveProject(""))
        assert busy_save["code"] == "import_in_progress" and project_path.read_text(encoding="utf-8") == original_text
        deadline = time.monotonic() + 12
        while (host._import_busy or not events or events[-1]["state"] == "probing") and time.monotonic() < deadline:
            _pump(40)
        assert events[-1]["state"] == "done", events
        assert host._import_busy is False and host._import_thread is None
        assert len(ticks) >= 5, "Qt main event loop should keep ticking while probe worker sleeps"
        final = events[-1]
        assert final["total"] == 3 and final["completed"] == 3 and final["adopted"] is True and final["revision"] == 2
        assert final["counts"] == {"imported": 1, "duplicate": 1, "rejected": 1}
        assert [item["status"] for item in final["items"]] == ["imported", "duplicate", "rejected"]
        assert final["items"][1]["code"] == "duplicate_path" and final["items"][2]["code"] == "missing_file"
        assert any(event["state"] == "probing" and event["completed"] >= 1 for event in events[:-1])
        new_asset_id = final["items"][0]["asset_id"]
        assert new_asset_id.startswith("asset_")
        assert len(host._project.media_assets) == 4 and host._project.media_assets[-1].id == new_asset_id
        new_asset = host._project.media_assets[-1]
        assert (new_asset.name, new_asset.duration_frames, new_asset.width, new_asset.height, new_asset.has_audio) == ("my new clip", 240, 320, 180, True)
        assert new_asset.path == str(imported_file.resolve())
        assert len([c for t in host._project.sequences[0].tracks for c in t.clips]) == 5  # no timeline clips created
        assert host.current_snapshot["persistence"]["dirty"] is True
        assert host.current_snapshot["persistence"]["autosave_status"] == "scheduled"
        # Autosave backup includes the new library entry; main file still untouched before Save.
        autosave = Path(str(project_path) + ".autosave.json")
        deadline = time.monotonic() + 5
        while not autosave.is_file() and time.monotonic() < deadline:
            _pump(100)
        assert autosave.is_file() and len(Project.load(autosave, check_files=True).media_assets) == 4
        assert project_path.read_text(encoding="utf-8") == original_text
        # Import is an undoable authoritative transaction; redo restores library addition.
        undone = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undone["ok"] and len(host._project.media_assets) == 3 and host.is_dirty is False
        redone = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert redone["ok"] and len(host._project.media_assets) == 4
        assert json.loads(host.saveProject(""))["ok"]
        saved = Project.load(project_path, check_files=True)
        assert len(saved.media_assets) == 4 and saved.media_assets[-1].id == new_asset_id
        assert host.is_dirty is False and not autosave.exists()
    finally:
        timer.stop(); monkeypatch.setattr(window_module, "probe_media", real_probe); host.close()


def test_import_command_validation_and_busy_cancel(qapp, phase12_project: Project, tmp_path: Path) -> None:
    host = TimelineHost(phase12_project, project_path=tmp_path / "p.json", playhead_frame=75, preview_width=240)
    try:
        assert json.loads(host.importFiles("not-json"))["code"] == "invalid_command"
        assert json.loads(host.importFiles(json.dumps({"paths": []})))["code"] == "invalid_command"
        assert json.loads(host.importFiles(json.dumps({"paths": [1]})))["code"] == "invalid_command"
        # A real but missing path goes to the worker and reports structured rejection without changing revision.
        response = json.loads(host.importFiles(json.dumps({"paths": [str(tmp_path / "none.mp4")]})))
        assert response["ok"] is True and response["state"] == "probing"
        deadline = time.monotonic() + 5
        while host._import_busy and time.monotonic() < deadline:
            _pump(40)
        status = json.loads(host.getMediaImportStatus())
        assert status["state"] == "done" and status["adopted"] is False and status["revision"] == 1
        assert status["items"][0]["code"] == "missing_file" and status["counts"] == {"imported": 0, "duplicate": 0, "rejected": 1}
        assert host.current_snapshot["revision"] == 1 and host.is_dirty is False
    finally:
        host.close()
