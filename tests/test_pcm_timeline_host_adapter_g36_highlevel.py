"""G3.6: high-level Host operations reach the authoritative context hooks once."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

from mediastudio.core.media_library import MediaLibraryError
import mediastudio.ui.timeline_window as timeline_window

from test_pcm_timeline_host_adapter_context import _ContextFakeAdapter
from test_pcm_timeline_host_adapter_context_commit import (
    _RejectingFormalCoordinator, _formal_host, _legacy_host,
)


def _assert_one_new_context(adapter, host, expected_count, expected_project_name):
    assert len(adapter.begin_context_calls) == expected_count
    assert host._pcm_adapter_context_generation == 10 + expected_count
    assert adapter.begin_context_calls[-1]["project"].name == expected_project_name
    assert host._pcm_last_event["reason"] in (
        "legacy_commit", "formal_commit", "adopt_document_legacy",
        "adopt_document_formal", "save_as")


def test_legacy_undo_and_redo_each_switch_context_exactly_once(qapp, phase12_project):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        undo_target = deepcopy(host._project); undo_target.name = "G36 undo target"
        current = deepcopy(host._project); current.name = "G36 redo target"
        host._project = current
        host._undo_stack = [undo_target]
        host._redo_stack = []
        undone = json.loads(host.undo(json.dumps({
            "base_revision": host._revision, "playhead_frame": 0})))
        assert undone["ok"] is True
        assert host._project.name == "G36 undo target"
        _assert_one_new_context(adapter, host, 2, "G36 undo target")
        redone = json.loads(host.redo(json.dumps({
            "base_revision": host._revision, "playhead_frame": 0})))
        assert redone["ok"] is True
        assert host._project.name == "G36 redo target"
        _assert_one_new_context(adapter, host, 3, "G36 redo target")
    finally:
        host.close()
        host._playback_timer.stop()


def test_formal_undo_uses_the_same_single_commit_hook(qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    host, _ = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        undo_target = deepcopy(host._project); undo_target.name = "G36 formal undo target"
        host._undo_stack = [undo_target]
        host._redo_stack = []
        undone = json.loads(host.undo(json.dumps({
            "base_revision": host._revision, "playhead_frame": 0})))
        assert undone["ok"] is True
        assert host._project.name == "G36 formal undo target"
        _assert_one_new_context(adapter, host, 2, "G36 formal undo target")
    finally:
        host.close()
        host._playback_timer.stop()


def test_legacy_import_success_switches_once_and_duplicate_probe_does_not(
        qapp, phase12_project):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        working = deepcopy(host._project); working.name = "G36 imported legacy"
        host._import_busy = True
        host._import_thread = object()
        host._import_total = 1
        host._import_queue.put(("done", (working, [{"status": "imported"}])))
        host._poll_import()
        assert host._project is working and host._import_busy is False
        assert host._import_status["adopted"] is True
        _assert_one_new_context(adapter, host, 2, "G36 imported legacy")
        # A duplicate import has no project JSON change: no commit, no switch.
        duplicate = deepcopy(host._project)
        host._import_busy = True
        host._import_thread = object()
        host._import_total = 1
        host._import_queue.put(("done", (duplicate, [{"status": "duplicate"}])))
        host._poll_import()
        assert len(adapter.begin_context_calls) == 2
        assert host._import_status["adopted"] is False
        assert host._project is working
    finally:
        host.close()
        host._playback_timer.stop()


def test_formal_import_success_switches_once_and_rejection_does_not_clear_context(
        qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    host, _ = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        working = deepcopy(host._project); working.name = "G36 imported formal"
        host._import_busy = True
        host._import_thread = object()
        host._import_total = 1
        host._import_queue.put(("done", (working, [{"status": "imported"}])))
        host._poll_import()
        assert host._project is working
        _assert_one_new_context(adapter, host, 2, "G36 imported formal")
        host._import_busy = False
    finally:
        host.close()
        host._playback_timer.stop()

    rejecting_adapter = _ContextFakeAdapter()
    rejecting_host, _ = _formal_host(
        phase12_project, rejecting_adapter, monkeypatch, _RejectingFormalCoordinator())
    try:
        old_project = rejecting_host._project
        rejected_candidate = deepcopy(old_project); rejected_candidate.name = "G36 rejected import"
        rejecting_host._import_busy = True
        rejecting_host._import_thread = object()
        rejecting_host._import_total = 1
        rejecting_host._import_queue.put(("done", (rejected_candidate, [{"status": "imported"}])))
        rejecting_host._poll_import()
        assert rejecting_host._project is old_project
        assert len(rejecting_adapter.begin_context_calls) == 1
        assert rejecting_host._import_status["state"] == "failed"
        assert rejecting_host._import_status["adopted"] is False
    finally:
        rejecting_host.close()
        rejecting_host._playback_timer.stop()


def test_import_worker_failure_does_not_switch_context(qapp, phase12_project):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        old = host._project
        host._import_busy = True
        host._import_total = 1
        host._import_queue.put(("failed", "simulated import worker cancellation"))
        host._poll_import()
        assert host._import_busy is False and host._import_status["state"] == "failed"
        assert host._project is old
        assert len(adapter.begin_context_calls) == 1
        assert host._pcm_adapter_context_generation == 11
        assert host._pcm_adapter_context_error is None
    finally:
        host.close()
        host._playback_timer.stop()


def test_relink_success_switches_once_and_relink_failure_keeps_old_context(
        qapp, phase12_project, monkeypatch, tmp_path):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        old_project = host._project
        old_asset_id = old_project.media_assets[0].id
        new_path = str(tmp_path / "relinked-media.wav")

        def successful_relink(project, asset_id, path, probe):
            candidate = deepcopy(project)
            asset = next(a for a in candidate.media_assets if a.id == asset_id)
            updated = replace(asset, path=str(path))
            candidate.media_assets[candidate.media_assets.index(asset)] = updated
            return candidate, updated

        monkeypatch.setattr(timeline_window, "relink_media_asset", successful_relink)
        reply = json.loads(host.relinkMediaAssetAt(json.dumps({
            "asset_id": old_asset_id, "new_path": new_path,
            "base_revision": host._revision,
        })))
        assert reply["ok"] is True
        assert host._project.media_assets[0].path == new_path
        _assert_one_new_context(adapter, host, 2, host._project.name)
        context_project = adapter.begin_context_calls[-1]["project"]
        assert context_project.media_assets[0].path == new_path
        # A failed relink (no authoritative commit) does not change context.
        previous_project = host._project
        previous_generation = host._pcm_adapter_context_generation

        def failed_relink(project, asset_id, path, probe):
            raise MediaLibraryError("probe_failed", "simulated relink failure")

        monkeypatch.setattr(timeline_window, "relink_media_asset", failed_relink)
        failed = json.loads(host.relinkMediaAssetAt(json.dumps({
            "asset_id": old_asset_id, "new_path": str(tmp_path / "bad.wav"),
            "base_revision": host._revision,
        })))
        assert failed["ok"] is False
        assert host._project is previous_project
        assert len(adapter.begin_context_calls) == 2
        assert host._pcm_adapter_context_generation == previous_generation
        assert host._pcm_adapter_context_error is None
    finally:
        host.close()
        host._playback_timer.stop()


def test_ordinary_save_same_path_does_not_switch_context_but_save_as_base_change_does(
        qapp, phase12_project, tmp_path):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        first_path = tmp_path / "save_as_base" / "project.json"
        saved_as = json.loads(host.saveProjectAsAt(json.dumps({"path": str(first_path)})))
        assert saved_as["ok"] is True
        assert len(adapter.begin_context_calls) == 2
        generation_after_save_as = host._pcm_adapter_context_generation
        saved = json.loads(host.saveProject())
        assert saved["ok"] is True
        assert host._project_path == first_path
        assert len(adapter.begin_context_calls) == 2
        assert host._pcm_adapter_context_generation == generation_after_save_as
    finally:
        host.close()
        host._playback_timer.stop()


def test_persistent_context_error_is_cleared_only_by_successful_new_context_and_not_failure(
        qapp, phase12_project):
    adapter = _ContextFakeAdapter()
    adapter.begin_error = RuntimeError("G36 initial context unavailable")
    host = _legacy_host(phase12_project, adapter)
    try:
        assert host._pcm_adapter_context_error is not None
        assert len(adapter.begin_context_calls) == 1
        # A rejected/no-op high-level undo must not clear the persistent error.
        failed_undo = json.loads(host.undo(json.dumps({
            "base_revision": host._revision, "playhead_frame": 0})))
        assert failed_undo["code"] == "nothing_to_undo"
        assert host._pcm_adapter_context_error is not None
        assert len(adapter.begin_context_calls) == 1
        # The next genuinely successful commit can prepare a new context and
        # only then clear the Host fault state.
        undo_target = deepcopy(host._project); undo_target.name = "G36 recovered undo target"
        host._undo_stack = [undo_target]
        host._redo_stack = []
        adapter.begin_error = None
        recovered = json.loads(host.undo(json.dumps({
            "base_revision": host._revision, "playhead_frame": 0})))
        assert recovered["ok"] is True
        assert host._pcm_adapter_context_error is None
        assert host._pcm_adapter_context_generation == 11
        assert len(adapter.begin_context_calls) == 2
        assert host._project.name == "G36 recovered undo target"
    finally:
        host.close()
        host._playback_timer.stop()
