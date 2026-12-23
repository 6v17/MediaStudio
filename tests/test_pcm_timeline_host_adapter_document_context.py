"""G3.3: Open/New adoption and Save As switch Host adapter context."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineHost

from test_pcm_timeline_host_adapter_context import _ContextFakeAdapter, _DummySession
from test_pcm_timeline_host_adapter_routing import _FakeFormalCoordinator


BASE = Path(__file__).resolve().parents[1] / "samples" / "phase12"


def _legacy_host(phase12_project, adapter):
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="legacy",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
    )
    host._session = _DummySession()
    host._render_payload = lambda frame: None
    return host


def _formal_host(phase12_project, adapter, monkeypatch):
    monkeypatch.setattr(TimelineHost, "_start_formal_preview", lambda self: None)
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
    )
    host._preview_coordinator = _FakeFormalCoordinator()
    host._render_preview_enabled = True
    return host


def _new_document(phase12_project, name):
    project = deepcopy(phase12_project)
    project.name = name
    return project


def test_legacy_adopt_document_switches_context_to_new_project_base_and_clears_deferred(
        qapp, phase12_project, tmp_path):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        new_project = _new_document(phase12_project, "adopted legacy document")
        new_path = tmp_path / "opened" / "new.project.json"
        host._formal_deferred_seek = 9
        host._pcm_deferred_resume = True
        result = json.loads(host._adopt_document(new_project, new_path))
        assert result["ok"] is True
        assert host._project is new_project and host._project_path == new_path
        assert host._base_dir == new_path.parent and host._revision == 1
        assert len(adapter.begin_context_calls) == 2
        call = adapter.begin_context_calls[-1]
        assert call["project"] is new_project
        assert call["sequence_id"] == host._sequence_id
        assert call["base_dir"] == str(new_path.parent)
        assert host._pcm_adapter_context_generation == 12
        assert host._pcm_last_event["reason"] == "adopt_document_legacy"
        assert host._formal_deferred_seek is None and host._pcm_deferred_resume is False
    finally:
        host.close()
        host._playback_timer.stop()


def test_formal_adopt_document_switches_context_and_clears_old_deferred_state(
        qapp, phase12_project, tmp_path, monkeypatch):
    adapter = _ContextFakeAdapter()
    host = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        new_project = _new_document(phase12_project, "adopted formal document")
        new_path = tmp_path / "formal_open" / "new.project.json"
        host._formal_deferred_seek = 7
        host._formal_deferred_save = {"kind": "save"}
        host._formal_pending[99] = {"kind": "old"}
        host._pcm_deferred_resume = True
        result = json.loads(host._adopt_document_formal(new_project, new_path))
        assert result["ok"] is True
        assert host._project is new_project and host._project_path == new_path
        assert host._base_dir == new_path.parent
        assert len(adapter.begin_context_calls) == 2
        call = adapter.begin_context_calls[-1]
        assert call["project"] is new_project
        assert call["sequence_id"] == host._sequence_id
        assert call["base_dir"] == str(new_path.parent)
        assert host._pcm_adapter_context_generation == 12
        assert host._pcm_last_event["reason"] == "adopt_document_formal"
        assert host._formal_deferred_seek is None
        assert host._formal_deferred_save is None and host._formal_pending == {}
        assert host._pcm_deferred_resume is False
    finally:
        host.close()
        host._playback_timer.stop()


def test_open_missing_file_does_not_switch_context_and_old_context_remains_playable(
        qapp, phase12_project, tmp_path):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        before_project = host._project
        response = json.loads(host.openProjectAt(json.dumps(
            {"path": str(tmp_path / "does-not-exist.project.json")})))
        assert response["ok"] is False and response["code"] == "project_not_found"
        assert len(adapter.begin_context_calls) == 1
        assert host._project is before_project
        assert host._pcm_adapter_context_generation == 11
        assert host._pcm_adapter_context_error is None
        r = json.loads(host.playbackCommand('{"action":"play"}'))
        assert r["ok"] is True and r["audio_pending"] is True
        assert adapter.request_play_calls == [0]
    finally:
        host.close()
        host._playback_timer.stop()


def test_document_validation_failure_does_not_switch_context_for_legacy_or_formal(
        qapp, phase12_project, tmp_path, monkeypatch):
    original_validate = Project.validate
    bad = _new_document(phase12_project, "invalid adopted document")

    def fail_bad_validate(self, *args, **kwargs):
        if self is bad:
            raise ValueError("simulated invalid new document")
        return original_validate(self, *args, **kwargs)

    monkeypatch.setattr(Project, "validate", fail_bad_validate)

    legacy_adapter = _ContextFakeAdapter()
    legacy_host = _legacy_host(phase12_project, legacy_adapter)
    try:
        old_project = legacy_host._project
        with pytest.raises(ValueError, match="simulated invalid new document"):
            legacy_host._adopt_document(bad, tmp_path / "bad-legacy.json")
        assert len(legacy_adapter.begin_context_calls) == 1
        assert legacy_host._project is old_project
        assert legacy_host._pcm_adapter_context_generation == 11
        assert legacy_host._pcm_adapter_context_error is None
        assert json.loads(legacy_host.playbackCommand('{"action":"play"}'))["audio_pending"] is True
    finally:
        legacy_host.close()
        legacy_host._playback_timer.stop()

    monkeypatch.setattr(Project, "validate", fail_bad_validate)
    formal_adapter = _ContextFakeAdapter()
    formal_host = _formal_host(phase12_project, formal_adapter, monkeypatch)
    try:
        old_project = formal_host._project
        with pytest.raises(ValueError, match="simulated invalid new document"):
            formal_host._adopt_document_formal(bad, tmp_path / "bad-formal.json")
        assert len(formal_adapter.begin_context_calls) == 1
        assert formal_host._project is old_project
        assert formal_host._pcm_adapter_context_generation == 11
        assert formal_host._pcm_adapter_context_error is None
    finally:
        formal_host.close()
        formal_host._playback_timer.stop()


def test_save_as_switches_context_and_second_save_with_same_json_still_switches(
        qapp, phase12_project, tmp_path):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        first_path = tmp_path / "save_as_one" / "project.json"
        first = json.loads(host.saveProjectAsAt(json.dumps({"path": str(first_path)})))
        assert first["ok"] is True
        assert host._project_path == first_path and host._base_dir == first_path.parent
        assert len(adapter.begin_context_calls) == 2
        assert adapter.begin_context_calls[-1]["base_dir"] == str(first_path.parent)
        assert host._pcm_last_event["reason"] == "save_as"
        assert host._pcm_adapter_context_generation == 12
        saved_json = host._project.to_json()
        second_path = tmp_path / "save_as_two" / "project.json"
        second = json.loads(host.saveProjectAsAt(json.dumps({"path": str(second_path)})))
        assert second["ok"] is True
        assert host._project.to_json() == saved_json  # JSON content is identical
        assert host._project_path == second_path and host._base_dir == second_path.parent
        assert len(adapter.begin_context_calls) == 3
        last = adapter.begin_context_calls[-1]
        assert last["project"].to_json() == saved_json
        assert last["base_dir"] == str(second_path.parent)
        assert host._pcm_last_event["reason"] == "save_as"
        assert host._pcm_adapter_context_generation == 13
    finally:
        host.close()
        host._playback_timer.stop()


def test_save_as_failure_does_not_switch_context_and_old_context_still_plays(
        qapp, phase12_project, tmp_path, monkeypatch):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        old_project = host._project
        old_base = host._base_dir
        old_path = host._project_path
        original_save = Project.save

        def fail_save(self, path):
            raise OSError("simulated disk full while saving as")

        monkeypatch.setattr(Project, "save", fail_save)
        target = tmp_path / "save_failure" / "project.json"
        result = json.loads(host.saveProjectAsAt(json.dumps({"path": str(target)})))
        assert result["ok"] is False and result["code"] == "save_as_failed"
        assert host._project is old_project and host._base_dir == old_base
        assert host._project_path == old_path
        assert len(adapter.begin_context_calls) == 1
        assert host._pcm_adapter_context_generation == 11
        assert host._pcm_adapter_context_error is None
        monkeypatch.setattr(Project, "save", original_save)
        response = json.loads(host.playbackCommand('{"action":"play"}'))
        assert response["ok"] is True and response["audio_pending"] is True
        assert adapter.request_play_calls == [0]
    finally:
        host.close()
        host._playback_timer.stop()
