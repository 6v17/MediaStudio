from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from mediastudio.core.project import Project
from mediastudio.core.project_lifecycle import add_track, create_blank_project
from mediastudio.native_spike import NativeSpikeWindow


ROOT = Path(__file__).resolve().parents[1]
VIDEO_A = (ROOT / "samples" / "v1_base.mp4").resolve()
VIDEO_B = (ROOT / "samples" / "v2_pip.mp4").resolve()


def _wait(predicate, label: str, timeout: float = 30.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timeout waiting for {label}")


def _host_idle(window: NativeSpikeWindow) -> bool:
    c = window.host._preview_coordinator
    return c is not None and c.state.value == "idle" and c.activation_pending is None


def _blank_project(tmp_path: Path, name: str) -> tuple[Project, Path]:
    project = create_blank_project(name)
    project, _ = add_track(project, project.active_sequence_id, "video")
    path = tmp_path / f"{name}.project.json"
    project.save(path)
    return project, path


def _trail(window: NativeSpikeWindow) -> list[dict]:
    events: list[dict] = []
    window.host.mediaImportChanged.connect(lambda raw: events.append(json.loads(raw)))
    return events


def _wait_terminal(window: NativeSpikeWindow, label: str) -> None:
    _wait(lambda: (getattr(window, "last_import_status", {}) or {}).get("state") in ("done", "failed")
          and not window.host._import_busy and window.host._import_thread is None, label, 30)


def _select_asset(window: NativeSpikeWindow, asset_id: str) -> None:
    for row in range(window.asset_list.count()):
        item = window.asset_list.item(row)
        if item.data(Qt.ItemDataRole.UserRole) == asset_id:
            window.asset_list.setCurrentRow(row)
            QApplication.processEvents()
            assert window._selected_asset_id == asset_id
            return
    raise AssertionError(f"asset {asset_id} not found in Native list")


def _asset_id_by_basename(window: NativeSpikeWindow, basename: str) -> str:
    matches = [a for a in window.host._project.media_assets if Path(a.path).name == basename]
    assert len(matches) == 1, (basename, [(a.id, a.path) for a in window.host._project.media_assets])
    return matches[0].id


def _trim_transition(status: dict) -> dict:
    return {key: status.get(key) for key in
            ("state", "completed", "total", "adopted", "applying", "counts", "revision", "code", "message")
            if key in status}


def _terminal_record(window: NativeSpikeWindow, transitions: list[dict], scenario: str, *,
                     state: str = "done", adopted: bool = True, counts: dict[str, int],
                     revision: int, assets: int) -> dict:
    host = window.host
    final = dict(window.last_import_status)
    status = json.loads(host.getMediaImportStatus())
    snapshot = window._snapshot
    coord = host._preview_coordinator
    assert final == status
    assert final["state"] == state and final["adopted"] is adopted
    assert "applying" not in final
    assert final["counts"] == counts
    assert final["revision"] == revision == snapshot["revision"] == host.current_snapshot["revision"]
    assert len(snapshot["project"]["media_assets"]) == assets == len(host._project.media_assets)
    assert host._import_busy is False and host._import_thread is None
    assert host._formal_pending == {}
    assert _host_idle(window)
    assert coord.activation_pending is None
    assert window._is_importing() is False and window._edit_controls_blocked() is False
    assert window.import_button.isEnabled() is True
    assert window.import_status_label.isEnabled() is True
    if state == "done":
        assert final.get("code") is None
    else:
        assert final.get("code") == "import_apply_failed" and final.get("message")
    states = [item.get("state") for item in transitions]
    assert states and states[-1] == state
    last_terminal = max(i for i, value in enumerate(states) if value in ("done", "failed"))
    assert all(value == "probing" for value in states[:last_terminal])
    assert all(value not in ("probing", "applying") for value in states[last_terminal + 1:])
    if state == "done":
        assert any(item.get("state") == "done" and item.get("adopted") is True
                   for item in transitions) or adopted is False
    record = {
        "scenario": scenario,
        "transitions": [_trim_transition(item) for item in transitions],
        "terminal": _trim_transition(final),
        "counts": final["counts"],
        "assets": [{"id": a.id, "name": a.name, "kind": a.kind, "duration_frames": a.duration_frames}
                   for a in host._project.media_assets],
        "revision": snapshot["revision"],
        "snapshot_asset_count": len(snapshot["project"]["media_assets"]),
        "preview": {"coordinator_state": coord.state.value,
                    "has_active_session": coord.has_active_session,
                    "native_preview_image": window.preview_image is not None},
        "ui": {"is_importing": window._is_importing(),
               "edit_controls_blocked": window._edit_controls_blocked(),
               "import_button_enabled": window.import_button.isEnabled(),
               "save_button_enabled": window.save_button.isEnabled(),
               "play_button_enabled": window.play_button.isEnabled()},
        "formal_pending": list(host._formal_pending),
    }
    print("G82_SCENARIO_RECORD " + json.dumps(record, ensure_ascii=False), flush=True)
    return record


def _close(window: NativeSpikeWindow) -> None:
    window.close()
    QApplication.processEvents()


def test_g82_empty_project_single_video_import_reaches_terminal_done(qapp, tmp_path: Path) -> None:
    project, path = _blank_project(tmp_path, "g82-empty-single")
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    transitions = _trail(window)
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and _host_idle(window), "G82 empty single ready")
        window.import_paths([str(VIDEO_A)])
        _wait_terminal(window, "G82 empty single terminal")
        record = _terminal_record(window, transitions, "empty_single_video", counts={"imported": 1, "duplicate": 0, "rejected": 0},
                                  revision=2, assets=1)
        assert record["preview"]["coordinator_state"] == "idle"
        assert record["preview"]["has_active_session"] is False
        assert window.host._project.media_assets[0].kind == "video"
        assert [item["state"] for item in transitions] == ["probing", "probing", "done"]
        assert record["ui"]["save_button_enabled"] and record["ui"]["play_button_enabled"]
        _select_asset(window, window.host._project.media_assets[0].id)
        assert window.add_at_playhead_button.isEnabled() and window.append_button.isEnabled()
    finally:
        _close(window)


def test_g82_empty_project_multiple_video_import_is_single_adopted_transaction(qapp, tmp_path: Path) -> None:
    project, path = _blank_project(tmp_path, "g82-empty-multi-video")
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    transitions = _trail(window)
    commands: list[dict] = []
    window.host.projectCommandCompleted.connect(lambda raw: commands.append(json.loads(raw)))
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and _host_idle(window), "G82 empty multi ready")
        window.import_paths([str(VIDEO_A), str(VIDEO_B)])
        _wait_terminal(window, "G82 empty multi terminal")
        record = _terminal_record(window, transitions, "empty_multiple_videos",
                                  counts={"imported": 2, "duplicate": 0, "rejected": 0}, revision=2, assets=2)
        assert {a.kind for a in window.host._project.media_assets} == {"video"}
        assert record["preview"]["has_active_session"] is False
        assert [c["kind"] for c in commands] == ["import"] and commands[0]["ok"] and commands[0]["changed"]
        assert len([item for item in transitions if item["state"] == "done"]) == 1
        for asset in window.host._project.media_assets:
            _select_asset(window, asset.id)
            assert window.add_at_playhead_button.isEnabled()
    finally:
        _close(window)


def test_g82_empty_project_mixed_video_audio_import_reaches_terminal_done(qapp, tmp_path: Path) -> None:
    wav = tmp_path / "g82-tone.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
         "-ar", "48000", "-ac", "2", str(wav)], check=True, timeout=30,
    )
    project, path = _blank_project(tmp_path, "g82-empty-mixed")
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    transitions = _trail(window)
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and _host_idle(window), "G82 empty mixed ready")
        window.import_paths([str(VIDEO_B), str(wav)])
        _wait_terminal(window, "G82 empty mixed terminal")
        record = _terminal_record(window, transitions, "empty_mixed_video_audio",
                                  counts={"imported": 2, "duplicate": 0, "rejected": 0}, revision=2, assets=2)
        assert {a.kind for a in window.host._project.media_assets} == {"video", "audio"}
        assert record["preview"]["has_active_session"] is False
        for asset in window.host._project.media_assets:
            _select_asset(window, asset.id)
            assert window.add_at_playhead_button.isEnabled()
    finally:
        _close(window)


def test_g82_existing_content_project_import_stays_async_done_and_preview_works(qapp, phase12_project: Project,
                                                                              tmp_path: Path) -> None:
    path = tmp_path / "g82-existing-content.project.json"
    project = deepcopy(phase12_project)
    project.save(path)
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=75, preview_width=320)
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and window.preview_image is not None and _host_idle(window),
              "G82 existing ready")
        transitions = _trail(window)
        before_clip_ids = {c["id"] for s in window._snapshot["project"]["sequences"] for t in s["tracks"] for c in t["clips"]}
        baseline_pixel = window.preview_image.pixelColor(160, 90).name()
        # VIDEO_A is already in phase12 by the same path and is therefore a duplicate;
        # import the same new material used by the empty-project cases instead.
        window.import_paths([str(VIDEO_B)])
        _wait_terminal(window, "G82 existing terminal")
        record = _terminal_record(window, transitions, "existing_content_import",
                                  counts={"imported": 1, "duplicate": 0, "rejected": 0}, revision=2, assets=4)
        assert record["preview"]["coordinator_state"] == "idle" and record["preview"]["has_active_session"] is True
        # Async path was actually exercised: it publishes applying=true probing, then a terminal with applying removed.
        assert any(item.get("state") == "probing" and item.get("applying") is True for item in transitions)
        assert transitions[-1].get("state") == "done" and "applying" not in transitions[-1]
        after_clip_ids = {c["id"] for s in window._snapshot["project"]["sequences"] for t in s["tracks"] for c in t["clips"]}
        assert after_clip_ids == before_clip_ids
        _wait(lambda: (window._preview_payload or {}).get("ticket", {}).get("revision") == 2
              and window.preview_image is not None, "G82 existing preview revision2")
        assert window.preview_image.pixelColor(160, 90).name() == baseline_pixel
    finally:
        _close(window)


def test_g82_empty_project_duplicate_batch_and_duplicate_reimport(qapp, tmp_path: Path) -> None:
    project, path = _blank_project(tmp_path, "g82-empty-duplicate")
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    transitions = _trail(window)
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and _host_idle(window), "G82 duplicates ready")
        window.import_paths([str(VIDEO_A), str(VIDEO_A)])
        _wait_terminal(window, "G82 duplicate batch terminal")
        _terminal_record(window, transitions, "empty_duplicate_batch",
                         counts={"imported": 1, "duplicate": 1, "rejected": 0}, revision=2, assets=1)
        assert [item["state"] for item in transitions] == ["probing", "probing", "probing", "done"]
        # Reimport an already adopted asset: done without a new revision/transaction.
        second_start = len(transitions)
        window.import_paths([str(VIDEO_A)])
        _wait_terminal(window, "G82 duplicate reimport terminal")
        second = transitions[second_start:]
        _terminal_record(window, second, "empty_duplicate_reimport", adopted=False,
                         counts={"imported": 0, "duplicate": 1, "rejected": 0}, revision=2, assets=1)
        assert [item["state"] for item in second] == ["probing", "probing", "done"]
        assert window.host.current_snapshot["history"]["undo_depth"] == 1
    finally:
        _close(window)


def test_g82_empty_project_rejected_import_can_be_retried(qapp, tmp_path: Path) -> None:
    project, path = _blank_project(tmp_path, "g82-empty-rejected-retry")
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    transitions = _trail(window)
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and _host_idle(window), "G82 rejected retry ready")
        missing = tmp_path / "g82-missing.mp4"
        window.import_paths([str(missing)])
        _wait_terminal(window, "G82 rejected terminal")
        first = _terminal_record(window, transitions, "empty_rejected_import", adopted=False,
                                 counts={"imported": 0, "duplicate": 0, "rejected": 1}, revision=1, assets=0)
        assert first["formal_pending"] == [] and len(window.host._project.media_assets) == 0
        assert window.import_button.isEnabled() and not window._edit_controls_blocked()
        second_start = len(transitions)
        window.import_paths([str(VIDEO_A)])
        _wait_terminal(window, "G82 rejected retry terminal")
        _terminal_record(window, transitions[second_start:], "empty_retry_after_rejected",
                         counts={"imported": 1, "duplicate": 0, "rejected": 0}, revision=2, assets=1)
    finally:
        _close(window)


def test_g82_empty_project_apply_failure_clears_busy_and_retries(qapp, tmp_path: Path) -> None:
    project, path = _blank_project(tmp_path, "g82-empty-apply-failure")
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    transitions = _trail(window)
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and _host_idle(window), "G82 apply failure ready")
        window.import_paths([str(VIDEO_A)])
        _wait_terminal(window, "G82 pre-failure import")
        _terminal_record(window, transitions, "empty_before_apply_failure",
                         counts={"imported": 1, "duplicate": 0, "rejected": 0}, revision=2, assets=1)
        # Simulate the formal proposal rejecting the worker's candidate once.
        real_propose = window.host._formal_propose
        calls = {"n": 0}

        def reject_once(*args, **kwargs):
            calls["n"] += 1
            window.host._formal_propose = real_propose
            return json.dumps({"ok": False, "code": "import_apply_failed",
                               "message": "synthetic import apply failure for retry test"})

        window.host._formal_propose = reject_once
        second_start = len(transitions)
        window.import_paths([str(VIDEO_B)])
        _wait_terminal(window, "G82 apply failure terminal")
        failed = _terminal_record(window, transitions[second_start:], "empty_import_apply_failure",
                                  state="failed", adopted=False,
                                  counts={"imported": 1, "duplicate": 0, "rejected": 0}, revision=2, assets=1)
        assert calls["n"] == 1
        assert failed["terminal"]["message"] == "synthetic import apply failure for retry test"
        assert len(window.host._project.media_assets) == 1
        assert window.import_button.isEnabled() and not window._edit_controls_blocked()
        # No production hook was added: retry goes through the restored real proposal path.
        third_start = len(transitions)
        window.import_paths([str(VIDEO_B)])
        _wait_terminal(window, "G82 apply failure retry terminal")
        _terminal_record(window, transitions[third_start:], "empty_retry_after_apply_failure",
                         counts={"imported": 1, "duplicate": 0, "rejected": 0}, revision=3, assets=2)
    finally:
        _close(window)


def test_g82_empty_import_done_can_immediately_add_append_save_and_play(qapp, tmp_path: Path) -> None:
    project, path = _blank_project(tmp_path, "g82-empty-immediate-actions")
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    timeline = window.timeline
    transitions = _trail(window)
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and _host_idle(window), "G82 immediate actions ready")
        window.import_paths([str(VIDEO_A), str(VIDEO_B)])
        _wait_terminal(window, "G82 immediate import terminal")
        _terminal_record(window, transitions, "empty_then_immediate_add_append_save_play",
                         counts={"imported": 2, "duplicate": 0, "rejected": 0}, revision=2, assets=2)
        # No extra idle wait: terminal done was published only after activation settled.
        assert window.import_button.isEnabled() and window.save_button.isEnabled() and window.play_button.isEnabled()
        video_a = _asset_id_by_basename(window, "v1_base.mp4")
        video_b = _asset_id_by_basename(window, "v2_pip.mp4")

        _select_asset(window, video_a)
        assert window.add_at_playhead_button.isEnabled()
        window.add_at_playhead_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == 3
              and _host_idle(window) and not timeline.is_busy and timeline.total_frames() == 240,
              "G82 immediate Add commit")
        _wait(lambda: window.preview_image is not None
              and (window._preview_payload or {}).get("ticket", {}).get("revision") == 3,
              "G82 immediate Add preview")
        assert sum(len(t["clips"]) for t in window._snapshot["project"]["sequences"][0]["tracks"]) == 1

        _select_asset(window, video_b)
        assert window.append_button.isEnabled() and window._append_plan and window._append_plan.get("ok")
        window.append_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == 4
              and _host_idle(window) and not timeline.is_busy and timeline.total_frames() == 480,
              "G82 immediate Append commit")
        assert sum(len(t["clips"]) for t in window._snapshot["project"]["sequences"][0]["tracks"]) == 2

        window.save_button.click()
        _wait(lambda: window.host.current_snapshot["persistence"]["dirty"] is False
              and "Saved" in window.footer_status.text(), "G82 immediate Save")
        on_disk = Project.load(path, check_files=True)
        assert len(on_disk.media_assets) == 2 and on_disk.active_sequence.duration_frames == 480
        assert sum(len(t.clips) for t in on_disk.active_sequence.tracks) == 2

        before_play_rev = window.host.current_snapshot["revision"]
        assert window.play_button.isEnabled() and not window._edit_controls_blocked()
        window.play_button.click()
        _wait(lambda: window._playback.get("state") == "playing" and not window._playback_waiting
              and timeline.is_edit_locked, "G82 immediate Play starts")
        _wait(lambda: int(json.loads(window.host.getPlayback())["frame"]) >= 3, "G82 immediate Play advances")
        window.play_button.click()
        _wait(lambda: window._playback.get("state") == "paused" and not timeline.is_edit_locked
              and not window._is_playback_active(), "G82 immediate Pause")
        assert window.host.current_snapshot["revision"] == before_play_rev == 4
        print("G82_IMMEDIATE_ACTIONS " + json.dumps({
            "add": "committed rev3", "append": "committed rev4", "save": "dirty false, disk loaded2 assets/2 clips/480f",
            "play": "playing and advanced, pause restored, revision unchanged4"}, ensure_ascii=False), flush=True)
    finally:
        _close(window)


def test_g82_empty_project_two_consecutive_imports_leave_no_old_probing_or_applying(qapp, tmp_path: Path) -> None:
    project, path = _blank_project(tmp_path, "g82-empty-consecutive")
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    transitions = _trail(window)
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and _host_idle(window), "G82 consecutive ready")
        window.import_paths([str(VIDEO_A)])
        _wait_terminal(window, "G82 consecutive round1 terminal")
        first = _terminal_record(window, transitions, "empty_consecutive_round1",
                                 counts={"imported": 1, "duplicate": 0, "rejected": 0}, revision=2, assets=1)
        assert [item["state"] for item in transitions] == ["probing", "probing", "done"]
        round2_start = len(transitions)
        window.import_paths([str(VIDEO_B)])
        _wait_terminal(window, "G82 consecutive round2 terminal")
        second_events = transitions[round2_start:]
        second = _terminal_record(window, second_events, "empty_consecutive_round2",
                                  counts={"imported": 1, "duplicate": 0, "rejected": 0}, revision=3, assets=2)
        assert [item["state"] for item in second_events] == ["probing", "probing", "done"]
        assert [item["state"] for item in transitions].count("done") == 2
        assert first["revision"] == 2 and second["revision"] == 3
        assert not any("applying" in item for item in second_events)
        assert window.host.current_snapshot["history"]["undo_depth"] == 2
        _select_asset(window, _asset_id_by_basename(window, "v2_pip.mp4"))
        assert window.add_at_playhead_button.isEnabled() and not window._edit_controls_blocked()
    finally:
        _close(window)


def test_g82_committed_import_activation_worker_failure_keeps_commit_reports_error_and_recovers(
        qapp, tmp_path: Path) -> None:
    project, path = _blank_project(tmp_path, "g82-activation-worker-failure")
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    host = window.host
    transitions: list[dict] = []
    injected: list[str] = []
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and _host_idle(window), "G82 activation failure ready")
        host.mediaImportChanged.connect(lambda raw: transitions.append(json.loads(raw)))

        def fail_worker_during_activation(raw: str) -> None:
            event = json.loads(raw)
            if event.get("kind") == "import" and event.get("ok") and not injected:
                injected.append("activation-worker-failed")
                # Fault injection through the real Worker->Coordinator->Host signal
                # path, after the transaction has committed but while activation is
                # still pending. No production hook or architecture change.
                host._preview_coordinator._worker.workerFailed.emit({
                    "stage": "activate_candidate", "code": "worker_protocol_error",
                    "message": "synthetic preview activation failure",
                })

        host.projectCommandCompleted.connect(fail_worker_during_activation)
        window.import_paths([str(VIDEO_A)])
        _wait_terminal(window, "G82 activation failure terminal")
        assert injected == ["activation-worker-failed"]
        final = dict(window.last_import_status)
        coord = host._preview_coordinator
        assert final["state"] == "done" and final["adopted"] is True
        assert final["counts"] == {"imported": 1, "duplicate": 0, "rejected": 0}
        assert "applying" not in final and final["revision"] == 2
        assert len(host._project.media_assets) == 1 and len(window._snapshot["project"]["media_assets"]) == 1
        assert host._project.media_assets[0].kind == "video"
        assert host.current_snapshot["revision"] == 2 and window._snapshot["revision"] == 2
        # Import is no longer busy/pending even though the preview pipeline failed.
        assert host._import_busy is False and host._import_thread is None and host._formal_pending == {}
        assert window._is_importing() is False and window.import_button.isEnabled() is True
        # The failure is reported, preview is not falsely presented as usable.
        assert coord.state.value == "worker_error" and coord.worker_available is False
        assert coord.activation_pending is None
        assert host.preview_error and "PreviewWorker:" in host.preview_error
        assert "synthetic preview activation failure" in host.preview_error
        assert "synthetic preview activation failure" in (window._snapshot["persistence"].get("error") or "")
        preview_context = json.loads(host.getPreviewPipelineState())["coordinator"]
        assert preview_context["state"] == "worker_error" and preview_context["worker_available"] is False
        assert window.preview_image is None and window._preview_payload is None
        assert window.preview_label.text() == "Preview unavailable"
        assert window.footer_status.text().startswith("Preview error:")
        assert "synthetic preview activation failure" in window.footer_status.text()
        print("G82_SCENARIO_RECORD " + json.dumps({
            "scenario": "committed_import_activation_worker_failure",
            "terminal": _trim_transition(final),
            "assets": [{"id": a.id, "name": a.name, "kind": a.kind} for a in host._project.media_assets],
            "revision": host.current_snapshot["revision"],
            "preview": {"coordinator_state": coord.state.value, "worker_available": coord.worker_available,
                        "host_preview_error": host.preview_error,
                        "snapshot_persistence_error": window._snapshot["persistence"].get("error"),
                        "native_preview_image": window.preview_image is not None,
                        "native_preview_label": window.preview_label.text(),
                        "footer": window.footer_status.text()},
            "ui": {"is_importing": window._is_importing(),
                   "import_button_enabled": window.import_button.isEnabled()},
        }, ensure_ascii=False), flush=True)

        # Explicit recovery path: persist the already committed project, reopen it
        # to rebuild the formal preview Worker, then open a valid renderable project.
        saved = json.loads(host.saveProject(""))
        assert saved["ok"] and saved["snapshot"]["revision"] == 2
        assert len(host._project.media_assets) == 1
        reopened = json.loads(host.openProjectAt(json.dumps({"path": str(path)})))
        assert reopened["ok"] and reopened["snapshot"]["revision"] == 1
        assert len(host._project.media_assets) == 1
        old_coordinator = coord
        _wait(lambda: host._preview_coordinator is not old_coordinator
              and host._preview_coordinator is not None
              and host._preview_coordinator.worker_available
              and host._preview_coordinator.state.value == "idle"
              and host.preview_error is None,
              "G82 reopened committed project rebuilds preview pipeline")
        assert window.footer_status.text() == "Preview worker ready"
        assert "Preview error" not in (window._snapshot["persistence"].get("error") or "")
        assert host.current_snapshot["revision"] == 1 and len(host._project.media_assets) == 1
        valid = ROOT / "samples" / "phase12" / "phase12_demo.project.json"
        recovered = json.loads(host.openProjectAt(json.dumps({"path": str(valid)})))
        assert recovered["ok"]
        _wait(lambda: host.preview_error is None and host._preview_coordinator is not None
              and host._preview_coordinator.worker_available and window.preview_image is not None
              and (window._preview_payload or {}).get("data_url"),
              "G82 valid project restores real preview frame")
        assert "Preview error" not in window.footer_status.text()
        print("G82_RECOVERY " + json.dumps({
            "same_committed_project_reopened": "assets1 retained; new coordinator available/idle; preview_error None",
            "valid_project_open": "new preview frame available; footer no error",
        }, ensure_ascii=False), flush=True)
    finally:
        _close(window)
