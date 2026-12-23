"""G3.4: read-only navigation is guarded only in explicit Adapter mode."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import time

from mediastudio.ui.timeline_window import TimelineHost

from test_pcm_timeline_host_adapter_context import _ContextFakeAdapter, _DummySession
from test_pcm_timeline_host_adapter_routing import _FakeFormalCoordinator


BASE = Path(__file__).resolve().parents[1] / "samples" / "phase12"


class _NavigationCoordinator(_FakeFormalCoordinator):
    def revise_active(self, revision):
        self.revision = revision
        return True


def _formal_host(phase12_project, adapter, monkeypatch):
    monkeypatch.setattr(TimelineHost, "_start_formal_preview", lambda self: None)
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
    )
    host._preview_coordinator = _NavigationCoordinator()
    host._render_preview_enabled = True
    return host, host._preview_coordinator


def _legacy_host(phase12_project, adapter=None):
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="legacy",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
    )
    if adapter is not None:
        host._session = _DummySession()
        host._render_payload = lambda frame: None
    return host


def _pump_until(qapp, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Qt event pump timeout")


def _start_adapter_play_to_ready(qapp, host, adapter, expected_frame):
    result = json.loads(host.playbackCommand('{"action":"play"}'))
    assert result["ok"] is True and result["audio_pending"] is True
    pending = host._pcm_adapter_pending
    assert pending is not None and pending["frame"] == expected_frame
    adapter.push("audio_ready", intent_generation=pending["intent_generation"],
                 context_generation=pending["context_generation"])
    _pump_until(qapp, lambda: host._playback_state == "playing")
    host._playback_timer.stop()
    return pending


def test_formal_adapter_navigation_cancels_pending_or_playing_audio_and_keeps_context_identity(
        qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    host, coordinator = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        revision0 = host._revision
        host.set_playhead_frame(5)
        assert host._playhead_frame == 5 and host._revision == revision0 + 1
        assert len(adapter.begin_context_calls) == 1
        assert host._pcm_adapter_context_generation == 11
        assert adapter.invalidate_context_calls == []
        revision_idle = host._revision
        # Pending intent is invalidated before navigation; this is not a
        # project context change.
        result = json.loads(host.playbackCommand('{"action":"play"}'))
        assert result["audio_pending"] is True and host._pcm_adapter_pending is not None
        host.set_playhead_frame(10)
        assert host._playhead_frame == 10 and host._revision == revision_idle + 1
        assert host._pcm_adapter_pending is None and host._playback_state == "paused"
        assert adapter.pause_calls[-1] == "navigation"
        assert not host._playback_timer.isActive()
        assert len(adapter.begin_context_calls) == 1
        # Playing (active audio) is also cancelled before the playhead moves.
        result = json.loads(host.playbackCommand('{"action":"play"}'))
        pending = host._pcm_adapter_pending
        assert result["audio_pending"] is True and pending is not None and pending["frame"] == 10
        adapter.push("audio_ready", intent_generation=pending["intent_generation"],
                     context_generation=pending["context_generation"])
        _pump_until(qapp, lambda: host._playback_state == "playing")
        host._playback_timer.stop()
        revision_playing = host._revision
        host.set_playhead_frame(12)
        assert host._playhead_frame == 12 and host._revision == revision_playing + 1
        assert host._pcm_adapter_active is None and host._playback_state == "paused"
        assert not host._playback_timer.isActive()
        assert adapter.pause_calls[-1] == "navigation"
        assert len(adapter.begin_context_calls) == 1
        # Idle navigation remains allowed and never starts begin_context or
        # changes context generation.
        revision_after_cancel = host._revision
        host.set_playhead_frame(15)
        assert host._playhead_frame == 15 and host._revision == revision_after_cancel + 1
        assert len(adapter.begin_context_calls) == 1
        assert host._pcm_adapter_context_generation == 11
        assert adapter.invalidate_context_calls == []
        assert coordinator.advanced  # normal play/preview epoch path still ran
    finally:
        host.close()
        host._playback_timer.stop()


def test_legacy_preview_adapter_navigation_cancels_pending_and_playing_then_allows_idle(
        qapp, phase12_project):
    adapter = _ContextFakeAdapter()
    host = _legacy_host(phase12_project, adapter)
    try:
        revision0 = host._revision
        host.set_playhead_frame(3)
        assert host._playhead_frame == 3 and host._revision == revision0 + 1
        assert len(adapter.begin_context_calls) == 1
        assert host._pcm_adapter_context_generation == 11
        _start_adapter_play_to_ready(qapp, host, adapter, expected_frame=3)
        revision_playing = host._revision
        host.set_playhead_frame(9)
        assert host._playhead_frame == 9 and host._revision == revision_playing + 1
        assert host._playback_state == "paused" and host._pcm_adapter_active is None
        assert not host._playback_timer.isActive()
        assert adapter.pause_calls[-1] == "navigation"
        assert len(adapter.begin_context_calls) == 1
        assert host._pcm_adapter_context_generation == 11
        # A pending intent is also invalidated before navigation.
        result = json.loads(host.playbackCommand('{"action":"play"}'))
        assert result["audio_pending"] is True and host._pcm_adapter_pending is not None
        revision_pending = host._revision
        host.set_playhead_frame(10)
        assert host._playhead_frame == 10 and host._revision == revision_pending + 1
        assert host._pcm_adapter_pending is None and host._playback_state == "paused"
        assert adapter.pause_calls[-1] == "navigation"
        assert len(adapter.begin_context_calls) == 1
        assert host._pcm_adapter_context_generation == 11
    finally:
        host.close()
        host._playback_timer.stop()


def test_adapter_pause_failure_during_navigation_blocks_playhead_change(qapp, phase12_project, monkeypatch):
    adapter = _ContextFakeAdapter()
    host, _ = _formal_host(phase12_project, adapter, monkeypatch)
    try:
        host.set_playhead_frame(5)
        host.playbackCommand('{"action":"play"}')
        before_frame, before_revision = host._playhead_frame, host._revision
        before_pending = host._pcm_adapter_pending
        adapter.pause_error = RuntimeError("injected navigation pause failure")
        host.set_playhead_frame(20)
        assert host._playhead_frame == before_frame and host._revision == before_revision
        assert host._pcm_adapter_pending is before_pending
        assert host._playback_state == "paused"
        assert host._pcm_last_event["kind"] == "navigation_cancel_failed"
        assert "injected navigation pause failure" in host._pcm_last_event["message"]
        assert len(adapter.begin_context_calls) == 1
        assert host._pcm_adapter_context_generation == 11
    finally:
        host.close()
        host._playback_timer.stop()


def test_default_legacy_wav_host_navigation_path_is_unchanged(qapp, phase12_project):
    host = _legacy_host(phase12_project, adapter=None)
    try:
        assert host._pcm_host_adapter is None and host._pcm_controller is None
        before = host._revision
        host.set_playhead_frame(4)
        assert host._playhead_frame == 4 and host._revision == before + 1
        assert host._pcm_poll_timer.isActive() is False
    finally:
        host.close()
