"""G1: TimelineHost owns, polls and asynchronously closes a PCMHostAdapter."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from mediastudio.core.project import (
    FrameRate, Project, ProjectSettings, Sequence,
)
from mediastudio.ui.timeline_window import TimelineHost


def _empty_project() -> Project:
    seq = Sequence(id="seq", name="empty", frame_rate=FrameRate(30, 1), width=320, height=180,
                   audio_sample_rate=48_000, tracks=[])
    return Project(id="project", name="host adapter lifecycle",
                   settings=ProjectSettings(frame_rate=FrameRate(30, 1), audio_sample_rate=48_000),
                   media_assets=[], sequences=[seq], active_sequence_id="seq")


class _FakeHostAdapter:
    def __init__(self, *, close_mode="immediate"):
        self.owner_thread = threading.get_ident()
        self.phase = "idle"
        self.closed = False
        self.close_mode = close_mode
        self.events = []
        self.poll_calls = 0
        self.poll_threads = []
        self.close_calls = []
        self.close_threads = []
        self.close_failures = 0
        self.close_attempts = 0
        self.begin_context_calls = []
        self.invalidate_context_calls = []
        self.retry_calls = 0
        self.retry_result = True
        self.poll_error = None

    def push(self, kind):
        self.events.append(SimpleNamespace(kind=kind))

    def begin_context(self, project_snapshot, *, sequence_id=None, base_dir=None, placeholder_path=None):
        self.begin_context_calls.append({
            "project": project_snapshot, "sequence_id": sequence_id,
            "base_dir": base_dir, "placeholder_path": placeholder_path,
        })
        return 1

    def invalidate_context(self, reason="context_changed"):
        self.invalidate_context_calls.append(reason)
        return 1

    def snapshot(self):
        return {
            "backend": "experimental_production_pcm", "closed": self.closed,
            "phase": self.phase, "context_generation": 1, "retry_calls": self.retry_calls,
        }

    def poll(self):
        self.poll_threads.append(threading.get_ident())
        self.poll_calls += 1
        if self.poll_error is not None:
            error, self.poll_error = self.poll_error, None
            raise error
        events, self.events = self.events, []
        return events

    def close(self, timeout_s=20.0):
        self.close_threads.append(threading.get_ident())
        self.close_attempts += 1
        if self.close_failures > 0:
            self.close_failures -= 1
            raise RuntimeError("injected adapter close failure")
        self.close_calls.append(float(timeout_s))
        self.closed = True
        self.phase = "closed" if self.close_mode == "immediate" else "closing"
        return self.snapshot()

    def finish_close(self):
        self.phase = "closed"
        self.push("closed")

    def retry_cleanup(self):
        self.retry_calls += 1
        if self.retry_result:
            self.phase = "cleanup_retrying"
        return self.retry_result


def _pump_until(qapp, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Qt event pump timeout")


def test_host_owns_adapter_uses_existing_poll_timer_and_never_starts_video_from_audio_ready(qapp, tmp_path):
    adapter = _FakeHostAdapter(close_mode="immediate")
    host = TimelineHost(_empty_project(), base_dir=tmp_path, render_preview=False,
                        pcm_host_adapter=adapter)
    finished = []
    host.pcmCloseFinished.connect(finished.append)
    try:
        assert host._pcm_controller is None and host._pcm_host_adapter is adapter
        assert host._pcm_poll_timer.isActive() and host._pcm_poll_timer.interval() == 20
        _pump_until(qapp, lambda: len(adapter.poll_threads) >= 2)
        assert all(ident == threading.get_ident() for ident in adapter.poll_threads)
        adapter.push("audio_ready")
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "audio_ready")
        assert host._playback_state != "playing"
        assert host._playback_timer.isActive() is False
        payload = json.loads(host.getPcmAudioState())
        assert payload["backend"] == "experimental_production_pcm"
        assert payload["phase"] == "idle" and payload["last_event"]["kind"] == "audio_ready"
        assert json.loads(host.retryPcmCleanup())["ok"] is True
        assert adapter.retry_calls == 1 and host._pcm_last_event["kind"] == "cleanup_retrying"
        host.close()
        assert adapter.close_calls == [20.0]
        assert adapter.close_threads == [threading.get_ident()]
        assert host._pcm_close_pending is False
        assert host._pcm_poll_timer.isActive() is False
        assert finished == [True]
    finally:
        host.close()


def test_host_adapter_close_is_nonblocking_and_waits_for_adapter_closed_phase(qapp, tmp_path):
    adapter = _FakeHostAdapter(close_mode="deferred")
    host = TimelineHost(_empty_project(), base_dir=tmp_path, render_preview=False,
                        pcm_host_adapter=adapter)
    finished = []
    host.pcmCloseFinished.connect(finished.append)
    try:
        start = time.perf_counter()
        host.close()
        assert time.perf_counter() - start < 0.5
        assert adapter.closed is True and adapter.phase == "closing"
        assert adapter.close_calls == [20.0]
        assert host._pcm_close_pending is True and host._pcm_poll_timer.isActive() is True
        assert finished == []
        # Even while pending, Host continues polling and never blocks on cleanup.
        polls_before = adapter.poll_calls
        _pump_until(qapp, lambda: adapter.poll_calls > polls_before)
        assert host._pcm_close_pending is True and finished == []
        adapter.finish_close()
        _pump_until(qapp, lambda: finished == [True])
        assert host._pcm_close_pending is False and host._pcm_poll_timer.isActive() is False
        assert adapter.phase == "closed"
        # Another Host.close does not call adapter.close again or emit a second signal.
        host.close()
        qapp.processEvents()
        assert adapter.close_calls == [20.0] and finished == [True]
    finally:
        host.close()


def test_host_adapter_is_mutually_exclusive_with_legacy_pcm_injections(qapp, tmp_path):
    adapter = _FakeHostAdapter()
    with pytest.raises(ValueError):
        TimelineHost(_empty_project(), base_dir=tmp_path, render_preview=False,
                     pcm_host_adapter=adapter, pcm_stream_opener=lambda frame, context: None)
    with pytest.raises(ValueError):
        TimelineHost(_empty_project(), base_dir=tmp_path, render_preview=False,
                     pcm_host_adapter=adapter, pcm_decode_authorization=object())
    assert adapter.poll_calls == 0 and adapter.close_calls == []


def test_default_host_has_no_adapter_and_keeps_legacy_disabled_path(qapp, tmp_path):
    host = TimelineHost(_empty_project(), base_dir=tmp_path, render_preview=False)
    try:
        assert host._pcm_host_adapter is None and host._pcm_controller is None
        assert host._pcm_poll_timer.isActive() is False
        payload = json.loads(host.getPcmAudioState())
        assert payload == {"backend": "legacy_wav", "state": "disabled"}
    finally:
        host.close()


def test_host_adapter_poll_exception_is_recorded_and_close_can_still_finish(qapp, tmp_path):
    adapter = _FakeHostAdapter(close_mode="immediate")
    host = TimelineHost(_empty_project(), base_dir=tmp_path, render_preview=False,
                        pcm_host_adapter=adapter)
    try:
        adapter.poll_error = RuntimeError("injected fake adapter poll failure")
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "adapter_poll_failed")
        assert host._pcm_poll_timer.isActive() is True
        host.close()
        assert host._pcm_close_pending is False and host._pcm_poll_timer.isActive() is False
        assert adapter.close_calls == [20.0]
    finally:
        host.close()


def test_host_adapter_close_exception_can_be_retried_by_next_host_close(qapp, tmp_path):
    adapter = _FakeHostAdapter(close_mode="deferred")
    adapter.close_failures = 1
    host = TimelineHost(_empty_project(), base_dir=tmp_path, render_preview=False,
                        pcm_host_adapter=adapter)
    finished = []
    host.pcmCloseFinished.connect(finished.append)
    try:
        host.close()
        assert adapter.close_attempts == 1 and adapter.close_calls == []
        assert host._pcm_close_requested is True
        assert host._pcm_adapter_close_initiated is False
        assert host._pcm_close_pending is True and host._pcm_poll_timer.isActive() is True
        assert host._pcm_last_event["kind"] == "adapter_close_failed"
        assert finished == []
        # A failed close is not final: the next Host.close retries adapter.close().
        host.close()
        assert adapter.close_attempts == 2 and adapter.close_calls == [20.0]
        assert host._pcm_adapter_close_initiated is True
        assert adapter.phase == "closing" and host._pcm_close_pending is True
        assert host._pcm_poll_timer.isActive() is True and finished == []
        # Once successfully initiated, further Host.close calls are idempotent.
        host.close()
        assert adapter.close_attempts == 2 and finished == []
        adapter.finish_close()
        _pump_until(qapp, lambda: finished == [True])
        assert host._pcm_close_pending is False and host._pcm_poll_timer.isActive() is False
        host.close()
        qapp.processEvents()
        assert adapter.close_attempts == 2 and finished == [True]
    finally:
        # Ensure no timer or fake adapter is left running if an assertion failed.
        if adapter.close_failures == 0 and not adapter.closed:
            adapter.close_mode = "immediate"
        host.close()
