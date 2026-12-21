"""Phase 1.8.3-A Batch 2: formal Host transaction/persistence coordination tests."""
from __future__ import annotations
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import threading
import time

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
import pytest

from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import MltProjectSession
from mediastudio.preview import TransactionState
from mediastudio.ui.timeline_window import TimelineHost

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"
INPUTS = [0, 25, 50, 75, 320, 450, 525, 600, 680, 780, 890, 1020]
OUTPUTS = [0, 0, 12, 75, 120, 240, 360, 480, 600, 720, 890, 1100]


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait(predicate, label: str, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        _pump(10)
    raise AssertionError(f"timeout waiting for {label}")


def _clip(project: Project, cid: str = "clip_v3"):
    return next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == cid)


def _formal_host(project: Project, **kwargs) -> tuple[TimelineHost, dict[str, list]]:
    events = {"done": [], "frames": [], "snapshots": [], "playback": [], "imports": []}
    kwargs = dict(kwargs)
    base = kwargs.pop("base_dir", BASE)
    host = TimelineHost(deepcopy(project), base_dir=base, playhead_frame=75, preview_width=320, preview_pipeline="formal", **kwargs)
    host.projectCommandCompleted.connect(lambda raw: events["done"].append(json.loads(raw)))
    host.previewChanged.connect(lambda raw: events["frames"].append(json.loads(raw)))
    host.snapshotChanged.connect(lambda raw: events["snapshots"].append(json.loads(raw)))
    host.playbackChanged.connect(lambda raw: events["playback"].append(json.loads(raw)))
    host.mediaImportChanged.connect(lambda raw: events["imports"].append(json.loads(raw)))
    return host, events


def _ready(host: TimelineHost, events: dict[str, list] | None = None) -> None:
    _wait(lambda: host._preview_coordinator is not None and host._preview_coordinator.worker_available, "formal worker ready")
    if host._render_preview_enabled and host._project.get_sequence(host._sequence_id).duration_frames > 0:
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")), "initial formal preview frame")


def _wait_idle(host: TimelineHost, revision: int | None = None) -> None:
    _wait(lambda: host._preview_coordinator.state == TransactionState.IDLE and host._preview_coordinator.activation_pending is None and (revision is None or host._revision == revision), "formal coordinator idle")


def _edit(host: TimelineHost, start: int = 180, revision: int | None = None) -> dict:
    return json.loads(host.applyClipEdit(json.dumps({"type": "moveClip", "clipId": "clip_v3", "timelineStart": start, "base_revision": host._revision if revision is None else revision, "playhead_frame": 75})))


def _missing_copy(project: Project, asset_id: str, path: Path) -> Project:
    draft = deepcopy(project)
    draft.media_assets = [replace(asset, path=str(path)) if asset.id == asset_id else asset for asset in draft.media_assets]
    return draft


def test_formal_host_initial_preview_is_worker_only_and_old_engine_is_explicit(qapp, phase12_project: Project) -> None:
    main_tid = threading.get_native_id(); threads: list[int] = []
    original = MltProjectSession.render
    def observed(self, position, width=None, height=None):
        threads.append(threading.get_native_id())
        return original(self, position, width, height)
    original_render = MltProjectSession.render
    MltProjectSession.render = observed
    host, events = _formal_host(phase12_project)
    try:
        _ready(host, events)
        assert host._session is None and host.session is None and host.current_snapshot["revision"] == 1
        preview = json.loads(host.getPreview())
        assert preview["ticket"]["generation"] == 1 and preview["ticket"]["revision"] == 1 and preview["ticket"]["frame"] == 75 and preview["data_url"].startswith("data:image/png;base64,")
        assert threads and all(tid != main_tid for tid in threads)
        state = json.loads(host.getPreviewPipelineState())
        assert state["pipeline"] == "formal" and state["coordinator"]["worker_available"]
        with pytest.raises(RuntimeError):
            host._render_payload(75)
        assert _edit(host, 180, 1)["ok"]
        _wait(lambda: len(events["done"]) == 1 and host._revision == 2, "formal edit with render-thread observation")
        _wait_idle(host, 2)
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")) and json.loads(host.getPreview())["ticket"]["generation"] == 2, "formal edit new preview with render-thread observation")
        assert len(threads) >= 3 and all(tid != main_tid for tid in threads)
    finally:
        MltProjectSession.render = original_render
        host.close()
    info = host._formal_closed_info
    assert info["thread_finished"] is True and info["sessions_created"] == info["sessions_closed"] == 2 and info["live_sessions"] == 0 and info["max_live_sessions"] == 2 and info["same_thread_as_create"] is True


def test_formal_host_async_clip_edit_pending_busy_then_undo_redo(qapp, phase12_project: Project) -> None:
    host, events = _formal_host(phase12_project)
    try:
        _ready(host, events)
        first = _edit(host, 180, 1)
        assert first["ok"] and first["accepted"] and first["pending"] and first["operation_id"] == 1 and first["candidate_revision"] == 2
        busy = _edit(host, 60, 1)
        assert not busy["ok"] and busy["code"] == "transaction_busy" and host.current_snapshot["revision"] == 1 and _clip(host._project).timeline_start == 60
        _wait(lambda: len(events["done"]) >= 1, "first formal edit completion")
        assert events["done"][0]["status"] == "committed" and events["done"][0]["revision"] == 2 and events["done"][0]["kind"] == "clip_edit"
        assert host.current_snapshot["revision"] == 2 and host.current_snapshot["history"] == {"undo_depth": 1, "redo_depth": 0, "can_undo": True, "can_redo": False} and _clip(host._project).timeline_start == 180
        _wait_idle(host, 2)
        _wait(lambda: any(frame.get("ticket", {}).get("generation") == 2 and frame.get("ticket", {}).get("revision") == 2 for frame in events["frames"]), "committed generation2 frame")
        undo = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undo["ok"] and undo["accepted"] and undo["operation_id"] == 2 and undo["candidate_revision"] == 3
        blocked_redo = json.loads(host.redo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert not blocked_redo["ok"] and blocked_redo["code"] == "transaction_busy" and host.current_snapshot["history"]["undo_depth"] == 1
        _wait(lambda: len(events["done"]) >= 2, "formal undo completion")
        assert events["done"][1]["status"] == "committed" and events["done"][1]["revision"] == 3 and events["done"][1]["kind"] == "undo"
        assert _clip(host._project).timeline_start == 60 and host.current_snapshot["history"] == {"undo_depth": 0, "redo_depth": 1, "can_undo": False, "can_redo": True}
        _wait_idle(host, 3)
        redo = json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))
        assert redo["ok"] and redo["accepted"] and redo["candidate_revision"] == 4
        _wait(lambda: len(events["done"]) >= 3, "formal redo completion")
        assert events["done"][2]["status"] == "committed" and events["done"][2]["revision"] == 4
        assert _clip(host._project).timeline_start == 180 and host.current_snapshot["history"]["undo_depth"] == 1 and host.current_snapshot["history"]["redo_depth"] == 0
        _wait_idle(host, 4)
    finally:
        host.close()
    info = host._formal_closed_info
    assert info["sessions_created"] == info["sessions_closed"] == 4 and info["live_sessions"] == 0 and info["max_live_sessions"] == 2 and info["activations"] == 3


def test_formal_host_worker_validation_failure_and_host_callback_failure_are_atomic(qapp, phase12_project: Project, monkeypatch) -> None:
    host, events = _formal_host(phase12_project)
    original = MltProjectSession.render
    try:
        _ready(host, events)
        before_preview = json.loads(host.getPreview()); before_snapshot = json.loads(host.getSnapshot())
        monkeypatch.setattr(MltProjectSession, "render", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("synthetic formal validation render failure")))
        accepted = _edit(host, 180, 1)
        assert accepted["ok"] and accepted["pending"]
        _wait(lambda: len(events["done"]) >= 1, "formal validation rejection")
        rejected = events["done"][0]
        assert not rejected["ok"] and rejected["status"] == "rejected" and rejected["code"] == "preview_failed" and rejected["revision"] == 1
        assert host._project.to_json() == phase12_project.to_json() and host.current_snapshot["revision"] == 1
        assert host.current_snapshot["history"] == {"undo_depth": 0, "redo_depth": 0, "can_undo": False, "can_redo": False}
        assert json.loads(host.getPreview()) == before_preview and json.loads(host.getSnapshot()) == before_snapshot
        monkeypatch.setattr(MltProjectSession, "render", original)
        _wait_idle(host, 1)
        assert _edit(host, 180, 1)["ok"]
        _wait(lambda: len(events["done"]) >= 2 and host.current_snapshot["revision"] == 2, "retry after restore")
        _wait_idle(host, 2)
        # Commit handler exception: validated candidate is discarded, Host tuple untouched.
        before_fail = json.loads(host.getSnapshot()); before_preview_fail = json.loads(host.getPreview())
        def fail_commit(descriptor, meta):
            raise RuntimeError("synthetic formal host commit callback failure")
        monkeypatch.setattr(host, "_formal_commit_from_descriptor", fail_commit)
        assert _edit(host, 60, 2)["ok"]
        _wait(lambda: len(events["done"]) >= 3, "formal commit callback failure")
        failed = events["done"][-1]
        assert not failed["ok"] and failed["code"] == "commit_failed" and failed["revision"] == 2
        assert json.loads(host.getSnapshot()) == before_fail and json.loads(host.getPreview()) == before_preview_fail and _clip(host._project).timeline_start == 180
        _wait_idle(host, 2)
    finally:
        monkeypatch.setattr(MltProjectSession, "render", original)
        host.close()
    assert host._formal_closed_info["sessions_created"] == host._formal_closed_info["sessions_closed"] and host._formal_closed_info["live_sessions"] == 0


def test_formal_undo_and_redo_failure_do_not_pop_or_swap_history_stacks(qapp, phase12_project: Project, monkeypatch) -> None:
    host, events = _formal_host(phase12_project)
    original = MltProjectSession.render
    try:
        _ready(host, events)
        assert _edit(host, 180, 1)["ok"]
        _wait(lambda: len(events["done"]) == 1, "initial edit commit"); _wait_idle(host, 2)
        assert host.current_snapshot["history"] == {"undo_depth": 1, "redo_depth": 0, "can_undo": True, "can_redo": False}
        monkeypatch.setattr(MltProjectSession, "render", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("synthetic undo validation failure")))
        accepted = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert accepted["ok"] and accepted["pending"]
        _wait(lambda: len(events["done"]) == 2, "undo rejected")
        assert events["done"][-1]["status"] == "rejected" and events["done"][-1]["revision"] == 2
        assert host.current_snapshot["revision"] == 2 and host.current_snapshot["history"]["undo_depth"] == 1 and host.current_snapshot["history"]["redo_depth"] == 0 and _clip(host._project).timeline_start == 180
        monkeypatch.setattr(MltProjectSession, "render", original); _wait_idle(host, 2)
        assert json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))["ok"]
        _wait(lambda: len(events["done"]) == 3, "undo success"); _wait_idle(host, 3)
        assert _clip(host._project).timeline_start == 60 and host.current_snapshot["history"]["undo_depth"] == 0 and host.current_snapshot["history"]["redo_depth"] == 1
        monkeypatch.setattr(MltProjectSession, "render", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("synthetic redo validation failure")))
        assert json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))["ok"]
        _wait(lambda: len(events["done"]) == 4, "redo rejected")
        assert events["done"][-1]["status"] == "rejected" and host.current_snapshot["revision"] == 3 and host.current_snapshot["history"]["undo_depth"] == 0 and host.current_snapshot["history"]["redo_depth"] == 1 and _clip(host._project).timeline_start == 60
        monkeypatch.setattr(MltProjectSession, "render", original); _wait_idle(host, 3)
        assert json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))["ok"]
        _wait(lambda: len(events["done"]) == 5, "redo success"); _wait_idle(host, 4)
        assert _clip(host._project).timeline_start == 180 and host.current_snapshot["history"]["undo_depth"] == 1 and host.current_snapshot["history"]["redo_depth"] == 0
    finally:
        monkeypatch.setattr(MltProjectSession, "render", original); host.close()


def test_formal_empty_sequence_commit_without_session_then_undo_restores_worker_preview(qapp, phase12_project: Project) -> None:
    single = deepcopy(phase12_project)
    single.sequences[0].tracks = [t for t in single.sequences[0].tracks if t.id == "track_v3"]
    host, events = _formal_host(single)
    try:
        _ready(host, events)
        assert json.loads(host.getPreview())["frame"] == 75
        deleted = json.loads(host.applyClipEdit(json.dumps({"type": "deleteClip", "clipId": "clip_v3", "base_revision": 1, "playhead_frame": 75})))
        assert deleted["ok"] and deleted["accepted"] and deleted["pending"] is False  # empty context commits synchronously, activation closes old Worker Session
        _wait(lambda: len(events["done"]) == 1, "empty-sequence commit")
        assert events["done"][0]["status"] == "committed" and events["done"][0]["revision"] == 2
        assert host._project.get_sequence(host._sequence_id).duration_frames == 0 and host.preview_error is None
        assert json.loads(host.getPreview())["frame"] is None
        assert any(frame.get("frame") is None and frame.get("revision") == 2 for frame in events["frames"])
        _wait_idle(host, 2)
        assert host._preview_coordinator.has_active_session is False and host._preview_coordinator.state == TransactionState.IDLE
        undone = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 0})))
        assert undone["ok"] and undone["accepted"] and undone["candidate_revision"] == 3
        _wait(lambda: len(events["done"]) == 2, "undo from empty committed")
        assert events["done"][1]["status"] == "committed" and host.current_snapshot["revision"] == 3 and host._project.get_sequence(host._sequence_id).duration_frames == 120
        _wait_idle(host, 3)
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")) and json.loads(host.getPreview())["ticket"]["generation"] == 3, "undo-restored preview frame")
        assert host.preview_error is None and json.loads(host.getPreview())["frame"] == 0
    finally:
        host.close()
    info = host._formal_closed_info
    assert info["sessions_created"] == info["sessions_closed"] and info["live_sessions"] == 0 and info["max_live_sessions"] == 1 and info["thread_finished"] and info["same_thread_as_create"]


def test_formal_render_preview_false_commits_without_any_session(qapp, phase12_project: Project) -> None:
    host, events = _formal_host(phase12_project, render_preview=False)
    try:
        _wait(lambda: host._preview_coordinator.worker_available, "no-preview formal worker ready")
        assert host._session is None and host._preview_coordinator.has_active_session is False
        assert _edit(host, 180, 1)["ok"]
        _wait(lambda: len(events["done"]) == 1, "no-preview edit completion")
        assert events["done"][0]["status"] == "committed" and host.current_snapshot["revision"] == 2 and _clip(host._project).timeline_start == 180
        assert host.preview_error is None and json.loads(host.getPreview())["frame"] is None
        assert all(not frame.get("ticket") for frame in events["frames"])
        _wait_idle(host, 2)
    finally:
        host.close()
    info = host._formal_closed_info
    assert info["sessions_created"] == info["sessions_closed"] == 0 and info["live_sessions"] == 0 and info["thread_finished"] is True


def test_formal_pending_seek_coalesces_pause_allowed_play_rejected_and_transaction_applies_latest(qapp, phase12_project: Project) -> None:
    host, events = _formal_host(phase12_project)
    try:
        _ready(host, events)
        assert _edit(host, 180, 1)["ok"]
        rejected_play = json.loads(host.playbackCommand(json.dumps({"action": "play"})))
        assert not rejected_play["ok"] and rejected_play["code"] == "transaction_busy"
        pause = json.loads(host.playbackCommand(json.dumps({"action": "pause"})))
        assert pause["ok"] and pause["playback"]["state"] == "paused"
        latest = json.loads(host.playbackCommand(json.dumps({"action": "seek", "frame": 50})))
        assert latest["ok"] and latest.get("deferred") is True and latest["playback"]["frame"] == 50
        assert host._formal_deferred_seek == 50 and host._revision == 1 and host._project.to_json() == phase12_project.to_json()
        _wait(lambda: len(events["done"]) == 1, "seek-committed edit")
        _wait_idle(host, 2)
        _wait(lambda: host._formal_deferred_seek is None and host._playhead_frame == 50, "deferred seek applied after activation")
        assert host.current_snapshot["playhead_frame"] == 50
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")) and json.loads(host.getPreview())["ticket"]["generation"] == 2 and json.loads(host.getPreview())["frame"] == 50, "new generation frame at coalesced seek")
    finally:
        host.close()


def test_formal_save_is_deferred_until_commit_and_autosave_never_writes_candidate(qapp, phase12_project: Project, tmp_path: Path) -> None:
    host, events = _formal_host(phase12_project)
    try:
        _ready(host, events)
        path = tmp_path / "portable" / "formal-save.project.json"
        saved_as = json.loads(host.saveProjectAsAt(json.dumps({"path": str(path)})))
        assert saved_as["ok"] and path.is_file() and _clip(Project.load(path, check_files=True)).timeline_start == 60
        assert _edit(host, 180, 1)["ok"]
        deferred = json.loads(host.saveProject(""))
        assert deferred["ok"] and deferred.get("deferred") is True and deferred["code"] == "save_deferred"
        # While the candidate is pending the real project file still contains the last committed state.
        assert _clip(Project.load(path, check_files=True)).timeline_start == 60
        _wait(lambda: len(events["done"]) >= 2, "edit plus deferred save completion")
        assert any(item.get("kind") == "save" and item.get("deferred") is True and item.get("ok") is True for item in events["done"])
        _wait_idle(host, 2)
        assert _clip(Project.load(path, check_files=True)).timeline_start == 180 and host.is_dirty is False
        # Autosave timer/direct call during the next pending edit must not serialize its candidate.
        assert _edit(host, 60, 2)["ok"]
        autosave = Path(str(path) + ".autosave.json")
        host._autosave_now()
        assert not autosave.exists()
        _wait(lambda: len([x for x in events["done"] if x.get("kind") == "clip_edit"]) >= 2, "second edit commit")
        _wait_idle(host, 3)
        host._autosave_now()
        assert autosave.is_file() and _clip(Project.load(autosave, check_files=True)).timeline_start == 60
        assert host.current_snapshot["persistence"]["autosave_status"] == "written" and host.current_snapshot["revision"] == 3
    finally:
        host.close()


def test_formal_open_new_pending_rejected_and_preview_build_failure_still_adopts_new_document(qapp, phase12_project: Project, tmp_path: Path) -> None:
    host, events = _formal_host(phase12_project)
    try:
        _ready(host, events)
        assert _edit(host, 180, 1)["ok"]
        new_path = tmp_path / "must-not-exist" / "new.project.json"
        rejected_new = json.loads(host.newProjectAt(json.dumps({"path": str(new_path)})))
        assert not rejected_new["ok"] and rejected_new["code"] == "transaction_busy" and not new_path.exists()
        rejected_open = json.loads(host.openProjectAt(json.dumps({"path": str(BASE / "phase12_demo.project.json")})))
        assert not rejected_open["ok"] and rejected_open["code"] == "transaction_busy" and host._project.to_json() == phase12_project.to_json()
        _wait(lambda: len(events["done"]) == 1, "pre-open edit commit"); _wait_idle(host, 2)
        missing = _missing_copy(phase12_project, "asset_a1", tmp_path / "gone_a1.mp4")
        missing_path = tmp_path / "missing-preview.project.json"; missing.save(missing_path)
        opened = json.loads(host.openProjectAt(json.dumps({"path": str(missing_path)})))
        assert opened["ok"] and host._project_path == missing_path.resolve() and host.current_snapshot["revision"] == 1 and host._project.id == missing.id
        _wait(lambda: host._preview_coordinator.state == TransactionState.WORKER_ERROR and host.preview_error is not None and bool(json.loads(host.getSnapshot())["persistence"]["error"]), "adopted document reports async preview build failure")
        assert json.loads(host.getPreview())["frame"] is None and host.current_snapshot["media_health"]["count"] == 1 and host._revision == 1
        # Explicit Open of a valid file rebuilds Worker; this is not automatically replaying a failed transaction.
        reopened = json.loads(host.openProjectAt(json.dumps({"path": str(BASE / "phase12_demo.project.json")})))
        assert reopened["ok"] and host._project_path == (BASE / "phase12_demo.project.json").resolve()
        _ready(host, events)
        assert host.preview_error is None and json.loads(host.getPreview())["ticket"]["generation"] == 1
    finally:
        host.close()


def test_formal_relink_allow_preview_failure_commits_repair_then_explicit_rebuild_restores_preview(qapp, phase12_project: Project, tmp_path: Path) -> None:
    replacement = BASE / "a2_green_660.mp4"; v1 = ROOT / "samples/v1_base.mp4"
    two = _missing_copy(_missing_copy(phase12_project, "asset_a1", tmp_path / "gone_a1.mp4"), "asset_v1", tmp_path / "gone_v1.mp4")
    path = tmp_path / "two_missing.project.json"; two.save(path)
    host, events = _formal_host(two, project_path=path)
    try:
        _wait(lambda: host._preview_coordinator.state == TransactionState.WORKER_ERROR and host.preview_error is not None, "missing-media Worker error")
        assert host.current_snapshot["media_health"]["count"] == 2
        old_coordinator = host._preview_coordinator
        first = json.loads(host.relinkMediaAssetAt(json.dumps({"asset_id": "asset_a1", "new_path": str(replacement), "base_revision": 1})))
        assert first["ok"] and first["accepted"] and first["pending"] is False  # repair commits synchronously when Worker was already unavailable
        _wait(lambda: len(events["done"]) == 1, "relink allow-preview-failure completion")
        assert events["done"][0]["status"] == "committed" and events["done"][0]["revision"] == 2
        assert host.current_snapshot["media_health"]["count"] == 1 and host.preview_error is not None and json.loads(host.getPreview())["frame"] is None
        _wait(lambda: host._preview_coordinator is not None and host._preview_coordinator is not old_coordinator and host._revision == 2 and host._project.get_asset("asset_a1").path == str(replacement.resolve()), "repair committed and fresh Worker explicitly rebuilt despite other missing asset")
        # The rebuilt Worker fails initialization on the remaining missing asset, but authority stays committed.
        _wait(lambda: json.loads(host.getPreviewPipelineState())["coordinator"]["state"] == "worker_error", "rebuilt worker reports remaining missing asset")
        second = json.loads(host.relinkMediaAssetAt(json.dumps({"asset_id": "asset_v1", "new_path": str(v1), "base_revision": 2})))
        assert second["ok"] and second["accepted"]
        _wait(lambda: len(events["done"]) == 2, "second relink completion")
        assert events["done"][1]["status"] == "committed" and host._revision == 3 and host.current_snapshot["media_health"]["count"] == 0
        _wait(lambda: host.preview_error is None and bool(json.loads(host.getPreview()).get("ticket")) and host._preview_coordinator is not None and host._preview_coordinator.worker_available, "explicit rebuild restores real preview")
        assert host.current_snapshot["revision"] == 3 and host.current_snapshot["history"]["can_undo"] is False
    finally:
        host.close()


def test_formal_sequence_and_track_commands_use_same_async_coordinator(qapp, phase12_project: Project) -> None:
    host, events = _formal_host(phase12_project)
    original_seq = host._sequence_id
    try:
        _ready(host, events)
        added = json.loads(host.addTrack(json.dumps({"kind": "video", "base_revision": 1})))
        assert added["ok"] and added["accepted"] and added["pending"] and added["candidate_revision"] == 2
        _wait(lambda: len(events["done"]) == 1, "formal addTrack completion")
        done = events["done"][0]
        assert done["status"] == "committed" and done["revision"] == 2 and done["track_id"] == host._project.sequences[0].tracks[-1].id
        _wait_idle(host, 2)
        assert [t.name for t in host._project.sequences[0].tracks] == ["V1", "V2", "V3", "A1", "A2", "V4"]
        assert json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))["ok"]
        _wait(lambda: len(events["done"]) == 2, "formal structural undo"); _wait_idle(host, 3)
        assert len(host._project.sequences[0].tracks) == 5 and host.current_snapshot["history"]["undo_depth"] == 0 and host.current_snapshot["history"]["redo_depth"] == 1
        assert json.loads(host.redo(json.dumps({"base_revision": 3, "playhead_frame": 75})))["ok"]
        _wait(lambda: len(events["done"]) == 3, "formal structural redo"); _wait_idle(host, 4)
        assert len(host._project.sequences[0].tracks) == 6
        created = json.loads(host.createSequence(json.dumps({"name": "Formal Insert", "base_revision": 4})))
        assert created["ok"] and created["accepted"] and created["pending"] is False and created["candidate_revision"] == 5
        _wait(lambda: len(events["done"]) == 4, "formal createSequence empty context completion")
        assert events["done"][3]["status"] == "committed" and events["done"][3]["sequence_id"] == created["sequence_id"]
        _wait_idle(host, 5)
        assert host._sequence_id == created["sequence_id"] != original_seq and host._project.get_sequence(host._sequence_id).duration_frames == 0
        assert host._preview_coordinator.has_active_session is False and json.loads(host.getPreview())["frame"] is None
        switched = json.loads(host.selectSequence(json.dumps({"sequence_id": original_seq, "base_revision": 5})))
        assert switched["ok"] and switched["accepted"] and switched["pending"] and switched["candidate_revision"] == 6
        _wait(lambda: len(events["done"]) == 5, "formal selectSequence completion")
        assert events["done"][4]["status"] == "committed" and events["done"][4]["revision"] == 6
        _wait_idle(host, 6)
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")) and json.loads(host.getPreview())["ticket"]["generation"] == 6, "selectSequence real preview restored from no-session Worker")
        assert host._sequence_id == original_seq and host.current_snapshot["history"]["undo_depth"] == 0 and host.current_snapshot["history"]["redo_depth"] == 0
    finally:
        host.close()
    assert host._formal_closed_info["sessions_created"] == host._formal_closed_info["sessions_closed"] and host._formal_closed_info["live_sessions"] == 0


def test_formal_recovery_is_transactional_and_explicit(qapp, phase12_project: Project, tmp_path: Path) -> None:
    project_path = tmp_path / "recovery.project.json"
    first, first_events = _formal_host(phase12_project)
    try:
        _ready(first, first_events)
        saved = json.loads(first.saveProjectAsAt(json.dumps({"path": str(project_path)})))
        assert saved["ok"] and _clip(Project.load(project_path, check_files=True)).timeline_start == 60
        assert _edit(first, 180, 1)["ok"]
        _wait(lambda: len(first_events["done"]) == 1, "recovery source edit"); _wait_idle(first, 2)
        first._autosave_now()
        autosave = Path(str(project_path) + ".autosave.json")
        assert autosave.is_file() and _clip(Project.load(autosave, check_files=True)).timeline_start == 180
    finally:
        first.close()
    second, events = _formal_host(Project.load(project_path, check_files=True), project_path=project_path, base_dir=project_path.parent)
    try:
        _ready(second, events)
        assert second.current_snapshot["persistence"]["recovery_available"] is True and _clip(second._project).timeline_start == 60
        before = json.loads(second.getSnapshot())
        accepted = json.loads(second.recoverAutosave(json.dumps({"base_revision": 1})))
        assert accepted["ok"] and accepted["accepted"] and accepted["pending"] and accepted["candidate_revision"] == 2
        _wait(lambda: len(events["done"]) == 1, "formal recovery completion")
        assert events["done"][0]["status"] == "committed" and second.current_snapshot["revision"] == 2 and _clip(second._project).timeline_start == 180
        assert second._recovery_project is None and second.current_snapshot["history"]["undo_depth"] == 1
        _wait_idle(second, 2)
        _wait(lambda: bool(json.loads(second.getPreview()).get("ticket")) and json.loads(second.getPreview())["ticket"]["generation"] == 2, "recovered project preview")
        assert second.current_snapshot["revision"] == 2 and before["revision"] == 1
    finally:
        second.close()


def test_formal_background_import_adoption_waits_for_transaction_and_stays_undoable(qapp, phase12_project: Project, tmp_path: Path) -> None:
    import shutil
    source = BASE / "a1_blue_440.mp4"; imported_file = tmp_path / "formal imported clip.mp4"
    shutil.copy2(source, imported_file)
    project_path = tmp_path / "import.project.json"
    host, events = _formal_host(phase12_project, project_path=None)
    # Save As first makes all referenced paths absolute so a tmp project can compile.
    try:
        _ready(host, events)
        assert json.loads(host.saveProjectAsAt(json.dumps({"path": str(project_path)})))["ok"]
        started = json.loads(host.importFiles(json.dumps({"paths": [str(imported_file), str(imported_file), str(tmp_path / "missing.mp4")]})))
        assert started["ok"] and started["state"] == "probing"
        blocked = json.loads(host.applyClipEdit(json.dumps({"type": "moveClip", "clipId": "clip_v3", "timelineStart": 180, "base_revision": 1, "playhead_frame": 75})))
        assert blocked["code"] == "import_in_progress"
        _wait(lambda: len(events["done"]) == 1 and not host._import_busy, "formal import adoption/completion")
        final = events["imports"][-1]
        assert final["state"] == "done" and final["adopted"] is True and final["revision"] == 2 and final["counts"] == {"imported": 1, "duplicate": 1, "rejected": 1}
        assert events["done"][0]["status"] == "committed" and events["done"][0]["kind"] == "import"
        assert len(host._project.media_assets) == 4 and host.current_snapshot["revision"] == 2 and host.current_snapshot["history"]["undo_depth"] == 1
        _wait_idle(host, 2)
        assert json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))["ok"]
        _wait(lambda: len(events["done"]) == 2, "formal import undo"); _wait_idle(host, 3)
        assert len(host._project.media_assets) == 3 and host._project.to_json() == phase12_project.to_json()
    finally:
        host.close()


def test_formal_close_pending_transaction_cancels_without_authority_mutation(qapp, phase12_project: Project) -> None:
    host, events = _formal_host(phase12_project)
    _ready(host, events)
    accepted = _edit(host, 180, 1)
    assert accepted["ok"] and accepted["pending"]
    host.close()
    assert host.current_snapshot["revision"] == 1 and _clip(host._project).timeline_start == 60
    cancelled = [item for item in events["done"] if item.get("status") == "cancelled"]
    assert len(cancelled) == 1 and cancelled[0]["operation_id"] == accepted["operation_id"]
    assert host._formal_closed_info["thread_finished"] is True and host._formal_closed_info["live_sessions"] == 0 and host._formal_closed_info["sessions_created"] == host._formal_closed_info["sessions_closed"]


def test_formal_playback_clock_tick_pause_and_natural_end_use_scheduler_without_main_render(qapp, phase12_project: Project) -> None:
    host, events = _formal_host(phase12_project)
    main_tid = threading.get_native_id()
    try:
        _ready(host, events)
        total = host._project.get_sequence(host._sequence_id).duration_frames
        paused_seek = json.loads(host.playbackCommand(json.dumps({"action": "seek", "frame": min(20, total - 2)})))
        assert paused_seek["ok"] and paused_seek["playback"]["state"] == "paused"
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")) and json.loads(host.getPreview())["frame"] == min(20, total - 2), "formal paused seek settled frame")
        started = json.loads(host.playbackCommand(json.dumps({"action": "play"})))
        assert started["ok"]
        if started["playback"]["state"] != "playing":
            assert started.get("audio_pending") is True
            _wait(lambda: host._playback_state == "playing", "formal video clock begins after existing audio preparation", 15)
        _pump(420)
        assert host._playback_state == "playing" and host._playhead_frame > 20
        assert any(item.get("state") == "playing" for item in events["playback"])
        assert host._revision == 1 and host._preview_coordinator.activation_pending is None
        playing_frames = [frame for frame in events["frames"] if frame.get("ticket", {}).get("generation") == 1 and frame.get("ticket", {}).get("epoch") == host._preview_coordinator.epoch]
        playing_numbers = [frame["ticket"]["frame"] for frame in playing_frames]
        assert len(playing_numbers) >= 2 and playing_numbers[0] == 20 and all(frame > 20 for frame in playing_numbers[1:])
        assert playing_numbers == sorted(playing_numbers) and len(playing_numbers) == len(set(playing_numbers))
        paused = json.loads(host.playbackCommand(json.dumps({"action": "pause"})))
        assert paused["ok"] and paused["playback"]["state"] == "paused"
        frozen = host._playhead_frame
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")) and json.loads(host.getPreview())["frame"] == frozen and json.loads(host.getPreview())["ticket"]["epoch"] == json.loads(host.getPreviewPipelineState())["coordinator"]["epoch"], "formal pause freeze frame settled in new epoch")
        assert host.current_snapshot["revision"] == 1 and host._preview_coordinator.state == TransactionState.IDLE
        # Natural end from near-tail: playing must emit preview through the same Scheduler and pause on last frame.
        tail = max(0, total - 5)
        assert json.loads(host.playbackCommand(json.dumps({"action": "seek", "frame": tail})))["ok"]
        _wait(lambda: json.loads(host.getPreview()).get("frame") == tail, "tail paused preview")
        assert json.loads(host.playbackCommand(json.dumps({"action": "play"})))["ok"]
        _wait(lambda: host._playback_state == "paused" and host._playhead_frame == total - 1, "formal natural end paused", 8)
        _wait(lambda: bool(json.loads(host.getPreview()).get("ticket")) and json.loads(host.getPreview())["frame"] == total - 1 and json.loads(host.getPreview())["ticket"]["epoch"] == host._preview_coordinator.epoch, "natural end final frame settled")
        state = json.loads(host.getPreviewPipelineState())["coordinator"]
        assert state["state"] == "idle" and state["counters"]["pending_overwritten"] + state["counters"]["frames_accepted"] > 0
        assert state["jobs_in_flight"] == 0 and state["pending_latest_frame"] is None
        assert host._session is None
    finally:
        host.close()
    assert host._formal_closed_info["thread_finished"] is True and host._formal_closed_info["live_sessions"] == 0
