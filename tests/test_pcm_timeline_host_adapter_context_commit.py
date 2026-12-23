"""G3.2: only authoritative Formal/Legacy commits switch Host adapter context."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import threading

from mediastudio.preview.contracts import ValidatedCandidate
from mediastudio.ui.timeline_window import TimelineHost
import mediastudio.ui.timeline_window as timeline_window

from test_pcm_timeline_host_adapter_context import _ContextFakeAdapter, _DummySession
from test_pcm_timeline_host_adapter_routing import _FakeFormalCoordinator


BASE = Path(__file__).resolve().parents[1] / "samples" / "phase12"


class _AcceptingFormalCoordinator(_FakeFormalCoordinator):
    def propose_transaction(self, raw, *, base_revision, sequence_id, validation_frame,
                            commit_handler, allow_preview_failure=False):
        self.accepted_proposal = {
            "base_revision": base_revision, "sequence_id": sequence_id,
            "validation_frame": validation_frame,
            "allow_preview_failure": allow_preview_failure,
        }
        descriptor = ValidatedCandidate(
            operation_id=51, base_revision=base_revision,
            candidate_revision=base_revision + 1, generation=self.generation,
            sequence_id=sequence_id, validation_frame=validation_frame,
            worker_thread_id=threading.get_ident(), validation_render_ms=0.0,
            validation_total_ms=0.0,
        )
        commit_handler(descriptor)
        return {"ok": True, "pending": False, "operation_id": 51, "status": "committed",
                "base_revision": base_revision, "candidate_revision": base_revision + 1,
                "generation": self.generation}

    def commit_without_preview(self, commit_handler, sequence_id):
        descriptor = ValidatedCandidate(
            operation_id=52, base_revision=0, candidate_revision=1,
            generation=self.generation, sequence_id=sequence_id,
            validation_frame=0, worker_thread_id=threading.get_ident(),
            validation_render_ms=0.0, validation_total_ms=0.0,
            preview_failed=True, preview_error="repairable formal preview failure",
        )
        commit_handler(descriptor)
        return {"ok": True, "pending": False, "operation_id": 52, "status": "committed",
                "base_revision": 0, "candidate_revision": 1, "generation": self.generation}


class _RejectingFormalCoordinator(_FakeFormalCoordinator):
    def propose_transaction(self, raw, *, base_revision, sequence_id, validation_frame,
                            commit_handler, allow_preview_failure=False):
        self.rejected_candidate = True
        return {"ok": False, "code": "candidate_validation_failed",
                "message": "simulated candidate rejection", "revision": base_revision}


def _formal_host(phase12_project, adapter, monkeypatch, coordinator=None):
    monkeypatch.setattr(TimelineHost, "_start_formal_preview", lambda self: None)
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
    )
    host._preview_coordinator = coordinator or _AcceptingFormalCoordinator()
    host._render_preview_enabled = True
    return host, host._preview_coordinator


def _legacy_host(phase12_project, adapter):
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="legacy",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
    )
    host._session = _DummySession()
    host._render_payload = lambda frame: None
    return host


def test_formal_authoritative_commit_calls_begin_context_once_for_committed_candidate(
        qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    host, coordinator = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        assert len(adapter.begin_context_calls) == 1  # initial context from G3.1
        candidate = deepcopy(host._project); candidate.name = "formal committed candidate"
        result = json.loads(host._formal_propose(
            kind="clip_edit", candidate=candidate, undo=[], redo=[], playhead_frame=5,
        ))
        assert result["ok"] is True and result["accepted"] is True
        assert len(adapter.begin_context_calls) == 2
        commit_call = adapter.begin_context_calls[-1]
        assert commit_call["project"] is candidate
        assert commit_call["project"].name == "formal committed candidate"
        assert commit_call["sequence_id"] == coordinator.accepted_proposal["sequence_id"]
        assert commit_call["base_dir"] == host._formal_base_dir()
        assert host._project is candidate and host._playhead_frame == 5
        assert host._pcm_adapter_context_generation == 12
        assert host._pcm_adapter_context_error is None
        assert host._pcm_last_event["reason"] == "formal_commit"
        assert host._formal_pending[51]["committed"] is True
    finally:
        host.close()
        host._playback_timer.stop()


def test_formal_candidate_rejection_does_not_call_context_helper_or_clear_failure(
        qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    host, coordinator = _formal_host(
        phase12_project, adapter, monkeypatch, _RejectingFormalCoordinator())
    try:
        candidate = deepcopy(host._project); candidate.name = "rejected candidate"
        result = json.loads(host._formal_propose(
            kind="clip_edit", candidate=candidate, undo=[], redo=[], playhead_frame=0,
        ))
        assert result["ok"] is False
        assert coordinator.rejected_candidate is True
        assert len(adapter.begin_context_calls) == 1
        assert host._project is not candidate
        assert host._pcm_adapter_context_generation == 11
        assert host._pcm_adapter_context_error is None
        # Now make the existing context error persistent, then verify a rejected
        # formal transaction does not clear it or retry begin_context.
        adapter.begin_error = RuntimeError("context unavailable")
        host._pcm_adapter_context_changed("force_failure")
        assert host._pcm_adapter_context_error is not None
        assert len(adapter.begin_context_calls) == 2
        rejected_again = json.loads(host._formal_propose(
            kind="clip_edit", candidate=deepcopy(host._project), undo=[], redo=[],
            playhead_frame=0,
        ))
        assert rejected_again["ok"] is False
        assert host._pcm_adapter_context_error is not None
        assert len(adapter.begin_context_calls) == 2
    finally:
        host.close()
        host._playback_timer.stop()


def test_formal_commit_without_preview_still_switches_context(qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    host, _ = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        host._render_preview_enabled = False
        candidate = deepcopy(host._project); candidate.name = "formal preview-failed commit"
        result = json.loads(host._formal_propose(
            kind="relink_media", candidate=candidate, undo=[], redo=[],
            playhead_frame=0, allow_preview_failure=True,
        ))
        assert result["ok"] is True and result["accepted"] is True
        assert host._project is candidate
        assert len(adapter.begin_context_calls) == 2
        assert adapter.begin_context_calls[-1]["project"] is candidate
        assert host._pcm_adapter_context_generation == 12
        assert host._pcm_last_event["reason"] == "formal_commit"
    finally:
        host.close()
        host._playback_timer.stop()


def test_legacy_authoritative_commit_calls_begin_context_once_for_committed_candidate(
        qapp, phase12_project):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        assert len(adapter.begin_context_calls) == 1
        candidate = deepcopy(host._project); candidate.name = "legacy committed candidate"
        before_revision = host._revision
        assert host._commit_transaction(candidate, [], [], 0) is True
        assert len(adapter.begin_context_calls) == 2
        commit_call = adapter.begin_context_calls[-1]
        assert commit_call["project"] is candidate
        assert commit_call["sequence_id"] == host._sequence_id
        assert commit_call["base_dir"] == host._formal_base_dir()
        assert host._project is candidate and host._revision == before_revision + 1
        assert host._pcm_adapter_context_generation == 12
        assert host._pcm_adapter_context_error is None
        assert host._pcm_last_event["reason"] == "legacy_commit"
    finally:
        host.close()
        host._playback_timer.stop()


def test_legacy_compile_failure_does_not_switch_or_clear_old_context(qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    host._render_preview_enabled = True
    try:
        class _FailingCompiler:
            def __init__(self, **kwargs):
                pass

            def compile(self, *args, **kwargs):
                raise RuntimeError("simulated legacy preview compile failure")

        monkeypatch.setattr(timeline_window, "MltProjectCompiler", _FailingCompiler)
        old_project = host._project
        candidate = deepcopy(old_project); candidate.name = "must not be committed"
        assert host._commit_transaction(candidate, [], [], 0) is False
        assert len(adapter.begin_context_calls) == 1
        assert host._project is old_project
        assert host._pcm_adapter_context_generation == 11
        assert host._pcm_adapter_context_error is None
        assert "simulated legacy preview compile failure" in host.preview_error
        # The old context is still usable after a rejected/failed commit attempt.
        response = json.loads(host.playbackCommand('{"action":"play"}'))
        assert response["ok"] is True and response["audio_pending"] is True
        assert adapter.request_play_calls == [0]
    finally:
        host.close()
        host._playback_timer.stop()


def test_legacy_allow_preview_failure_still_switches_context_when_commit_succeeds(
        qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    host._render_preview_enabled = True
    try:
        class _FailingCompiler:
            def __init__(self, **kwargs):
                pass

            def compile(self, *args, **kwargs):
                raise RuntimeError("repairable preview failure")

        monkeypatch.setattr(timeline_window, "MltProjectCompiler", _FailingCompiler)
        candidate = deepcopy(host._project); candidate.name = "committed despite preview failure"
        assert host._commit_transaction(candidate, [], [], 0, allow_preview_failure=True) is True
        assert host._project is candidate
        assert len(adapter.begin_context_calls) == 2
        assert adapter.begin_context_calls[-1]["project"] is candidate
        assert host._pcm_adapter_context_generation == 12
        assert host._pcm_last_event["reason"] == "legacy_commit"
    finally:
        host.close()
        host._playback_timer.stop()


def test_failed_legacy_commit_preserves_persistent_context_error(qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    adapter.begin_error = RuntimeError("initial context unavailable")
    host = _legacy_host(phase12_project, adapter)
    host._render_preview_enabled = True
    try:
        assert host._pcm_adapter_context_error is not None
        initial_error = dict(host._pcm_adapter_context_error)
        assert len(adapter.begin_context_calls) == 1

        class _FailingCompiler:
            def __init__(self, **kwargs):
                pass

            def compile(self, *args, **kwargs):
                raise RuntimeError("failed candidate must not clear context error")

        monkeypatch.setattr(timeline_window, "MltProjectCompiler", _FailingCompiler)
        assert host._commit_transaction(deepcopy(host._project), [], [], 0) is False
        assert host._pcm_adapter_context_error == initial_error
        assert len(adapter.begin_context_calls) == 1
        assert host._pcm_adapter_context_generation is None
    finally:
        host.close()
        host._playback_timer.stop()
