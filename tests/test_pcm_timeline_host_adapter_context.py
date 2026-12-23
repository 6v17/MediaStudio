"""G3.1: Host adapter context preparation, initial context and fail-closed state."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from mediastudio.playback.pcm_host_adapter import HostPCMCommand
from mediastudio.ui.timeline_window import TimelineHost


BASE = Path(__file__).resolve().parents[1] / "samples" / "phase12"


class _DummySession:
    def close(self):
        pass


class _ContextFakeAdapter:
    def __init__(self, *, context_generation=10):
        self.context_generation = context_generation
        self.phase = "ready"
        self.closed = False
        self.begin_error = None
        self.invalidate_error = None
        self.begin_context_calls = []
        self.invalidate_context_calls = []
        self.request_play_calls = []
        self.request_seek_calls = []
        self.pause_calls = []
        self.pause_error = None
        self.events = []
        self._request_id = 0

    def snapshot(self):
        return {
            "backend": "experimental_production_pcm", "phase": self.phase,
            "closed": self.closed, "context_generation": self.context_generation,
        }

    def begin_context(self, project_snapshot, *, sequence_id=None, base_dir=None, placeholder_path=None):
        self.begin_context_calls.append({
            "project": project_snapshot, "sequence_id": sequence_id,
            "base_dir": base_dir, "placeholder_path": placeholder_path,
        })
        if self.begin_error is not None:
            raise self.begin_error
        self.context_generation += 1
        return self.context_generation

    def invalidate_context(self, reason="context_changed"):
        self.invalidate_context_calls.append(reason)
        if self.invalidate_error is not None:
            raise self.invalidate_error
        return self.context_generation

    def request_play(self, frame):
        self.request_play_calls.append(frame)
        self._request_id += 1
        return HostPCMCommand(
            "audio_pending", self.context_generation, self._request_id, "play", frame,
            request_id=self._request_id,
        )

    def request_seek(self, frame):
        self.request_seek_calls.append(frame)
        self._request_id += 1
        return HostPCMCommand(
            "audio_pending", self.context_generation, self._request_id, "seek", frame,
            request_id=self._request_id,
        )

    def pause(self, reason):
        self.pause_calls.append(reason)
        if self.pause_error is not None:
            raise self.pause_error

    def push(self, kind, *, intent_generation=None, context_generation=None):
        self.events.append(SimpleNamespace(
            kind=kind, intent_generation=intent_generation,
            context_generation=self.context_generation if context_generation is None else context_generation,
            token=None, permit_id=None, code=None, message=None,
        ))

    def poll(self):
        events, self.events = self.events, []
        return events

    def close(self, timeout_s=20.0):
        self.closed = True
        self.phase = "closed"
        return self.snapshot()

    def retry_cleanup(self):
        return False


def _pump_until(qapp, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Qt event pump timeout")


def _legacy_host(phase12_project, adapter, placeholder=None):
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="legacy",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
        pcm_placeholder_path=placeholder,
    )
    host._session = _DummySession()
    host._render_payload = lambda frame: None
    return host


def test_host_construction_calls_initial_begin_context_once_with_initial_project_and_binding(
        qapp, phase12_project):
    adapter = _ContextFakeAdapter()
    placeholder = "assets/placeholder.png"
    host = _legacy_host(phase12_project, adapter, placeholder=placeholder)
    try:
        assert len(adapter.begin_context_calls) == 1
        call = adapter.begin_context_calls[0]
        assert call["project"].to_json() == host._project.to_json()
        assert call["sequence_id"] == host._sequence_id
        assert call["base_dir"] == host._formal_base_dir()
        assert call["placeholder_path"] == placeholder
        assert host._pcm_adapter_context_generation == 11
        assert host._pcm_adapter_context_error is None
        assert host._pcm_last_event == {"kind": "context_requested", "reason": "initial",
                                        "generation": 11}
        # Polling the adapter does not create another context.
        _pump_until(qapp, lambda: host._pcm_poll_timer.isActive())
        qapp.processEvents(); time.sleep(0.03); qapp.processEvents()
        assert len(adapter.begin_context_calls) == 1
    finally:
        host.close()
        host._playback_timer.stop()


def test_initial_begin_context_failure_is_fail_closed_and_does_not_escape_constructor(
        qapp, phase12_project):
    adapter = _ContextFakeAdapter()
    adapter.begin_error = RuntimeError("canonicalization exploded")
    adapter.invalidate_error = OSError("invalidate also exploded")
    host = _legacy_host(phase12_project, adapter)
    try:
        error = host._pcm_adapter_context_error
        assert error is not None and error["code"] == "pcm_context_unavailable"
        assert "canonicalization exploded" in error["message"]
        assert error["reason"] == "initial"
        assert "invalidate also exploded" in error["invalidate_message"]
        assert adapter.invalidate_context_calls == ["context_prepare_failed:initial"]
        assert host._pcm_adapter_context_generation is None
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._pcm_adapter_pending is None and host._pcm_adapter_active is None
        response = json.loads(host.playbackCommand('{"action":"play"}'))
        assert response["ok"] is False and response["code"] == "pcm_context_unavailable"
        assert adapter.request_play_calls == [] and len(adapter.begin_context_calls) == 1
        assert host._monitor_proc is None and host._monitor_gen_proc is None
        # Failure persists until a later begin_context actually succeeds.
        assert json.loads(host.playbackCommand('{"action":"play"}'))["code"] == "pcm_context_unavailable"
        assert adapter.request_play_calls == []
        adapter.begin_error = None
        adapter.invalidate_error = None
        assert host._pcm_adapter_context_changed("manual_retry") is True
        assert host._pcm_adapter_context_error is None
        assert host._pcm_adapter_context_generation == 11
        assert len(adapter.begin_context_calls) == 2
        retried = json.loads(host.playbackCommand('{"action":"play"}'))
        assert retried["ok"] is True and retried["audio_pending"] is True
        assert adapter.request_play_calls == [0]
    finally:
        host.close()
        host._playback_timer.stop()


def test_context_helper_stops_video_clears_active_and_pending_and_old_ready_cannot_restart(
        qapp, phase12_project):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        host.playbackCommand('{"action":"play"}')
        first = adapter.request_play_calls and host._pcm_adapter_pending
        assert first is not None
        adapter.push("audio_ready", intent_generation=first["intent_generation"])
        _pump_until(qapp, lambda: host._playback_state == "playing")
        host._playback_timer.stop()
        old_generation = first["context_generation"]
        assert host._pcm_adapter_active is not None
        assert host._pcm_adapter_context_changed("commit_test") is True
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._pcm_adapter_pending is None and host._pcm_adapter_active is None
        assert host._pcm_adapter_context_generation == 12
        assert len(adapter.begin_context_calls) == 2
        adapter.push("audio_ready", intent_generation=first["intent_generation"],
                     context_generation=old_generation)
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "audio_ready")
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        # A pending request is also cleared before any ready arrives.
        host.playbackCommand('{"action":"play"}')
        assert host._pcm_adapter_pending is not None
        pending_generation = host._pcm_adapter_pending["context_generation"]
        pending_intent = host._pcm_adapter_pending["intent_generation"]
        assert host._pcm_adapter_context_changed("second_commit") is True
        assert host._pcm_adapter_pending is None and host._playback_state == "paused"
        adapter.push("audio_ready", intent_generation=pending_intent,
                     context_generation=pending_generation)
        qapp.processEvents(); time.sleep(0.03); qapp.processEvents()
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
    finally:
        host.close()
        host._playback_timer.stop()
