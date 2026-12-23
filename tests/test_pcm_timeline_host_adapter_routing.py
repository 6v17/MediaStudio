"""G2: TimelineHost Play/Seek/Pause routes through an explicit PCMHostAdapter."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import json
import time
from types import SimpleNamespace

from mediastudio.playback.pcm_host_adapter import HostPCMCommand
from mediastudio.preview.coordinator import TransactionState
from mediastudio.ui.timeline_window import TimelineHost


BASE = Path(__file__).resolve().parents[1] / "samples" / "phase12"


class _FakeAdapter:
    def __init__(self, context_generation=7):
        self.context_generation = context_generation
        self.phase = "ready"
        self.closed = False
        self.commands = []
        self.events = []
        self.pause_calls = []
        self.retry_calls = 0
        self.close_calls = []
        self._request_id = 0
        self.begin_context_calls = []
        self.invalidate_context_calls = []

    def begin_context(self, project_snapshot, *, sequence_id=None, base_dir=None, placeholder_path=None):
        self.begin_context_calls.append({
            "project": project_snapshot, "sequence_id": sequence_id,
            "base_dir": base_dir, "placeholder_path": placeholder_path,
        })
        return self.context_generation

    def invalidate_context(self, reason="context_changed"):
        self.invalidate_context_calls.append(reason)
        return self.context_generation

    def snapshot(self):
        return {
            "backend": "experimental_production_pcm", "phase": self.phase,
            "closed": self.closed, "context_generation": self.context_generation,
            "current_context_generation": self.context_generation,
        }

    def poll(self):
        events, self.events = self.events, []
        return events

    def _command(self, kind, frame):
        self._request_id += 1
        request = HostPCMCommand(
            "audio_pending", self.context_generation, self._request_id, kind, frame,
            request_id=self._request_id,
        )
        self.commands.append(request)
        return request

    def request_play(self, frame):
        return self._command("play", frame)

    def request_seek(self, frame):
        return self._command("seek", frame)

    def pause(self, reason):
        self.pause_calls.append(reason)

    def push(self, kind, *, intent_generation=None, context_generation=None, token=None):
        if context_generation is None:
            context_generation = self.context_generation
        self.events.append(SimpleNamespace(
            kind=kind, intent_generation=intent_generation,
            context_generation=context_generation, token=token,
            permit_id=None, code=None, message=None,
        ))

    def close(self, timeout_s=20.0):
        self.close_calls.append(float(timeout_s))
        self.closed = True
        self.phase = "closed"
        return self.snapshot()

    def retry_cleanup(self):
        self.retry_calls += 1
        return False


class _FakeFormalCoordinator:
    def __init__(self):
        self.state = TransactionState.IDLE
        self.worker_available = True
        self.has_active_session = True
        self.activation_pending = None
        self.generation = 1
        self.revision = 0
        self.epoch = 0
        self.sequence_id = "seq"
        self.requested_frames = []
        self.advanced = []

    def snapshot(self):
        return {"active_operation_id": None}

    def advance_epoch(self, reason):
        self.epoch += 1
        self.advanced.append(reason)

    def request_frame(self, frame):
        self.requested_frames.append(frame)

    def close(self):
        self.state = TransactionState.CLOSING
        return {"closed": True}


class _DummySession:
    def close(self):
        pass


def _pump_until(qapp, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Qt event pump timeout")


def _formal_host(phase12_project, adapter, monkeypatch):
    monkeypatch.setattr(TimelineHost, "_start_formal_preview", lambda self: None)
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
    )
    coordinator = _FakeFormalCoordinator()
    host._preview_coordinator = coordinator
    host._render_preview_enabled = True
    return host, coordinator


def _legacy_host(phase12_project, adapter):
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="legacy",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
    )
    host._session = _DummySession()
    host._render_payload = lambda frame: None
    return host


def test_formal_play_only_current_context_and_intent_audio_ready_starts_the_original_video_handshake(
        qapp, phase12_project, monkeypatch):
    adapter = _FakeAdapter()
    host, coordinator = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        reply = json.loads(host.playbackCommand('{"action":"play"}'))
        assert reply["ok"] and reply["audio_pending"] is True
        command = adapter.commands[-1]
        assert command.kind == "play" and command.frame == 0
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        adapter.push("authorization_pending", intent_generation=command.intent_generation)
        adapter.push("audio_starting", intent_generation=command.intent_generation)
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "audio_starting")
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        adapter.push("audio_ready", intent_generation=command.intent_generation + 99)
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "audio_ready")
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        adapter.push("audio_ready", intent_generation=command.intent_generation,
                     context_generation=adapter.context_generation + 1)
        qapp.processEvents(); time.sleep(0.03); qapp.processEvents()
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._pcm_adapter_pending is not None
        adapter.push("audio_ready", intent_generation=command.intent_generation, token=123)
        _pump_until(qapp, lambda: host._playback_state == "playing")
        assert host._playback_timer.isActive()
        host._playback_timer.stop()
        assert host._pcm_adapter_pending is None
        assert host._pcm_adapter_active["intent_generation"] == command.intent_generation
        assert coordinator.advanced and coordinator.advanced[-1] == "play"
        assert host._monitor_proc is None and host._monitor_gen_proc is None
    finally:
        host.close()
        host._playback_timer.stop()


def test_pause_cancels_pending_intent_and_old_audio_ready_cannot_start_video(qapp, phase12_project, monkeypatch):
    adapter = _FakeAdapter()
    host, _ = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        host.playbackCommand('{"action":"play"}')
        pending = adapter.commands[-1]
        assert host._playback_state == "paused" and host._pcm_adapter_pending is not None
        paused = json.loads(host.playbackCommand('{"action":"pause"}'))
        assert paused["ok"] and adapter.pause_calls[-1] == "pause"
        assert host._pcm_adapter_pending is None and host._playback_state == "paused"
        assert host._pcm_last_event == {"kind": "cancelled", "reason": "pause"}
        adapter.push("audio_ready", intent_generation=pending.intent_generation)
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "audio_ready")
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        # The normal toggle control also pauses an audio-pending Play request.
        host.playbackCommand('{"action":"play"}')
        host.playbackCommand('{"action":"toggle"}')
        assert host._pcm_adapter_pending is None and host._playback_state == "paused"
        assert adapter.pause_calls[-1] == "pause"
        # Pause also cancels an already accepted/playing audio session.
        host.playbackCommand('{"action":"play"}')
        active = adapter.commands[-1]
        adapter.push("audio_ready", intent_generation=active.intent_generation)
        _pump_until(qapp, lambda: host._playback_state == "playing")
        host._playback_timer.stop()
        host.playbackCommand('{"action":"pause"}')
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._pcm_adapter_active is None and adapter.pause_calls[-1] == "pause"
        adapter.push("audio_ready", intent_generation=active.intent_generation)
        qapp.processEvents(); time.sleep(0.03); qapp.processEvents()
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
    finally:
        host.close()
        host._playback_timer.stop()


def test_seek_updates_playhead_and_only_replacement_epoch_audio_ready_resumes_video(
        qapp, phase12_project, monkeypatch):
    adapter = _FakeAdapter()
    host, _ = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        host.playbackCommand('{"action":"play"}')
        old = adapter.commands[-1]
        adapter.push("audio_ready", intent_generation=old.intent_generation)
        _pump_until(qapp, lambda: host._playback_state == "playing")
        host._playback_timer.stop()
        reply = json.loads(host.playbackCommand('{"action":"seek","frame":10}'))
        request = adapter.commands[-1]
        assert reply["ok"] and reply["audio_pending"] is True
        assert request.kind == "seek" and request.frame == 10 and host._playhead_frame == 10
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._pcm_adapter_pending["intent_generation"] == request.intent_generation
        adapter.push("audio_ready", intent_generation=old.intent_generation)
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "audio_ready")
        assert host._playback_state == "paused" and host._playhead_frame == 10
        adapter.push("audio_ready", intent_generation=request.intent_generation)
        _pump_until(qapp, lambda: host._playback_state == "playing")
        assert host._pcm_adapter_active["intent_generation"] == request.intent_generation
        assert host._playback_timer.isActive()
        host._playback_timer.stop()
    finally:
        host.close()
        host._playback_timer.stop()


def test_deferred_seek_cancels_audio_and_requests_fresh_play_from_applied_playhead(
        qapp, phase12_project, monkeypatch):
    adapter = _FakeAdapter()
    host, coordinator = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        host.playbackCommand('{"action":"play"}')
        first = adapter.commands[-1]
        adapter.push("audio_ready", intent_generation=first.intent_generation)
        _pump_until(qapp, lambda: host._playback_state == "playing")
        host._playback_timer.stop()
        coordinator.state = TransactionState.VALIDATING
        reply = json.loads(host.playbackCommand('{"action":"seek","frame":20}'))
        assert reply["ok"] and reply["deferred"] is True and reply["audio_pending"] is True
        assert host._formal_deferred_seek == 20 and host._pcm_deferred_resume is True
        assert host._playhead_frame == 20 and host._playback_state == "paused"
        assert not host._playback_timer.isActive()
        assert adapter.pause_calls[-1] == "deferred_seek"
        assert len(adapter.commands) == 1  # target audio waits for preview idle
        coordinator.state = TransactionState.IDLE
        host._formal_after_idle()
        resumed = adapter.commands[-1]
        assert resumed.kind == "play" and resumed.frame == 20
        assert host._pcm_adapter_pending["intent_generation"] == resumed.intent_generation
        assert host._playback_state == "paused"
        adapter.push("audio_ready", intent_generation=resumed.intent_generation)
        _pump_until(qapp, lambda: host._playback_state == "playing")
        assert host._pcm_adapter_active["intent_generation"] == resumed.intent_generation
        host._playback_timer.stop()
    finally:
        host.close()
        host._playback_timer.stop()


def test_adapter_audio_failure_clears_pending_and_never_falls_back_to_wav_or_starts_video(
        qapp, phase12_project, monkeypatch):
    adapter = _FakeAdapter()
    host, _ = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        host.playbackCommand('{"action":"play"}')
        command = adapter.commands[-1]
        adapter.push("audio_failed", intent_generation=command.intent_generation)
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "audio_failed")
        assert host._pcm_adapter_pending is None and host._playback_state == "paused"
        assert not host._playback_timer.isActive()
        assert host._monitor_proc is None and host._monitor_gen_proc is None
        assert host._monitor_pending_play is False
    finally:
        host.close()
        host._playback_timer.stop()


def test_legacy_preview_pipeline_also_routes_adapter_play_seek_pause(qapp, phase12_project):
    adapter = _FakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        host.playbackCommand('{"action":"play"}')
        first = adapter.commands[-1]
        assert first.kind == "play" and host._playback_state == "paused"
        adapter.push("audio_ready", intent_generation=first.intent_generation)
        _pump_until(qapp, lambda: host._playback_state == "playing")
        host._playback_timer.stop()
        reply = json.loads(host.playbackCommand('{"action":"seek","frame":10}'))
        seek = adapter.commands[-1]
        assert reply["audio_pending"] is True and seek.kind == "seek" and seek.frame == 10
        assert host._playhead_frame == 10 and host._playback_state == "paused"
        adapter.push("audio_ready", intent_generation=seek.intent_generation)
        _pump_until(qapp, lambda: host._playback_state == "playing")
        host._playback_timer.stop()
        host.playbackCommand('{"action":"pause"}')
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert adapter.pause_calls[-1] == "pause"
        assert host._pcm_adapter_active is None and host._pcm_adapter_pending is None
    finally:
        host.close()
        host._playback_timer.stop()
