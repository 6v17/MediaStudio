"""TimelineHost opt-in PCM lifecycle integration, using the real formal coordinator."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import time

from PySide6.QtCore import QEventLoop, QTimer

from mediastudio.playback import PCMOpenedStream
from mediastudio.preview.coordinator import TransactionState
from mediastudio.ui.timeline_window import TimelineHost
from test_pcm_playback_feeder import FakeHandle, FakeProc


ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples" / "phase12"


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait(predicate, label: str, timeout: float = 20.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        _pump(10)
    raise AssertionError(f"timeout waiting for {label}")


def test_host_default_is_legacy_wav_without_pcm_controller(qapp, phase12_project):
    host = TimelineHost(deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal", preview_width=160)
    try:
        assert host._pcm_controller is None
        assert json.loads(host.getPcmAudioState()) == {"backend": "legacy_wav", "state": "disabled"}
    finally:
        host.close()


def test_pcm_play_waits_for_ready_then_pause_cancels_and_never_starts_old_wav(qapp, phase12_project):
    payload = b"\x05\x00\x06\x00" * 20000
    handle = FakeHandle(payload, block=True)
    handle.reader.buffered_bytes = 96000
    procs = []
    frames = []

    def opener(frame, context):
        frames.append((frame, context["revision"], context["sequence_id"]))
        return PCMOpenedStream(handle, len(payload))

    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal", preview_width=160,
        pcm_stream_opener=opener, pcm_ffplay_factory=lambda: procs.append(FakeProc()) or procs[-1],
    )
    try:
        _wait(lambda: host._preview_coordinator is not None and host._preview_coordinator.worker_available and host._preview_coordinator.has_active_session, "formal preview active")
        response = json.loads(host.playbackCommand('{"action":"play"}'))
        assert response["ok"] and response["audio_pending"] and host._playback_state == "paused"
        _wait(lambda: host._playback_state == "playing" and host._pcm_controller is not None and host._pcm_controller.state == "playing", "PCM ready then video playing")
        assert frames and frames[0][0] == 0 and len(frames) == 1
        assert host._monitor_proc is None and host._monitor_gen_proc is None
        assert host._playback_timer.isActive()
        paused = json.loads(host.playbackCommand('{"action":"pause"}'))
        assert paused["ok"] and host._playback_state == "paused" and not host._playback_timer.isActive()
        _wait(lambda: host._pcm_controller.state == "idle" and host._pcm_controller._active is None, "PCM cancel cleanup")
        assert handle.stop_requested and handle.stop_calls >= 1 and handle.close_calls >= 1
        assert procs and procs[0].killed
        # No automatic fallback: pausing/cancelling never launched old WAV monitor or a second opener.
        assert host._monitor_proc is None and host._monitor_gen_proc is None and len(frames) == 1
    finally:
        host.close()


def test_pcm_failure_does_not_auto_fallback_or_start_video(qapp, phase12_project):
    calls = []

    def opener(frame, context):
        calls.append(frame)
        raise PermissionError("fixture has no production authorization")

    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal", preview_width=160,
        pcm_stream_opener=opener, pcm_ffplay_factory=lambda: (_ for _ in ()).throw(AssertionError("ffplay must not start")),
    )
    try:
        _wait(lambda: host._preview_coordinator is not None and host._preview_coordinator.worker_available and host._preview_coordinator.has_active_session, "formal preview active")
        response = json.loads(host.playbackCommand('{"action":"play"}'))
        assert response["ok"] and response["audio_pending"]
        _wait(lambda: host._pcm_controller is not None and host._pcm_controller.state == "failed", "PCM failure visible")
        assert host._pcm_controller.error and "authorization" in host._pcm_controller.error
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert calls == [0] and host._monitor_proc is None and host._monitor_gen_proc is None
        state = json.loads(host.getPcmAudioState())
        assert state["state"] == "failed" and state["last_event"]["kind"] == "failed"
    finally:
        host.close()


def _pcm_host(project, handles, calls, procs):
    def opener(frame, context):
        index = len(calls)
        calls.append((frame, context["revision"]))
        return PCMOpenedStream(handles[index], handles[index].payload_bytes)
    host = TimelineHost(
        deepcopy(project), base_dir=BASE, preview_pipeline="formal", preview_width=160,
        pcm_stream_opener=opener, pcm_ffplay_factory=lambda: procs.append(FakeProc()) or procs[-1],
    )
    _wait(lambda: host._preview_coordinator is not None and host._preview_coordinator.worker_available and host._preview_coordinator.has_active_session, "formal preview active")
    return host


def _blocked_handles(n, size=80000):
    handles = []
    for _ in range(n):
        h = FakeHandle(b"\x05\x00\x06\x00" * (size // 4), block=True)
        h.reader.buffered_bytes = 96000
        handles.append(h)
    return handles


def test_immediate_seek_invalidates_old_epoch_and_resumes_only_after_new_ready(qapp, phase12_project):
    handles = _blocked_handles(2); calls = []; procs = []
    host = _pcm_host(phase12_project, handles, calls, procs)
    try:
        assert json.loads(host.playbackCommand('{"action":"play"}'))["audio_pending"]
        _wait(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing", "first PCM ready")
        host._playback_timer.stop()  # make the assertion independent of elapsed wall time
        reply = json.loads(host.playbackCommand('{"action":"seek","frame":10}'))
        assert reply["ok"] and reply["audio_pending"] and host._playback_state == "paused"
        _wait(lambda: host._playback_state == "playing" and host._pcm_controller.frame == 10 and host._pcm_controller.state == "playing", "new epoch ready after old cleanup")
        assert calls == [(0, 1), (10, 1)] and len(procs) == 2
        assert handles[0].stop_requested and handles[0].stop_calls >= 1 and handles[0].close_calls >= 1
        assert procs[0].killed and host._playhead_frame >= 10
        assert host._playback_timer.isActive()
    finally:
        host.close()


def test_deferred_seek_cancels_old_audio_then_starts_new_epoch_only_from_applied_playhead(qapp, phase12_project):
    handles = _blocked_handles(2); calls = []; procs = []
    host = _pcm_host(phase12_project, handles, calls, procs)
    try:
        host.playbackCommand('{"action":"play"}')
        _wait(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing", "first PCM ready")
        host._playback_timer.stop()
        coordinator = host._preview_coordinator
        coordinator._state = TransactionState.VALIDATING  # force the real deferred branch
        reply = json.loads(host.playbackCommand('{"action":"seek","frame":20}'))
        assert reply["ok"] and reply["deferred"] is True and host._pcm_deferred_resume is True
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert len(calls) == 1  # no new epoch while preview transaction is still busy
        _wait(lambda: host._pcm_controller.state == "idle" and host._pcm_controller._active is None, "old audio cleanup during deferred seek")
        assert handles[0].stop_requested
        coordinator._state = TransactionState.IDLE
        host._formal_after_idle()
        _wait(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing" and host._pcm_controller.frame == 20, "deferred target applied then PCM ready")
        assert calls == [(0, 1), (20, 1)] and host._playhead_frame >= 20
    finally:
        host.close()


def test_natural_end_enters_interruptible_drain_not_kill_then_play_starts_fresh(qapp, phase12_project):
    handles = _blocked_handles(2); calls = []; procs = []
    host = _pcm_host(phase12_project, handles, calls, procs)
    try:
        host.playbackCommand('{"action":"play"}')
        _wait(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing", "first PCM ready")
        host._playback_timer.stop()
        total = host._project.get_sequence(host._sequence_id).duration_frames
        host._playback_state = "playing"
        host._playhead_frame = total - 2
        host._due = time.perf_counter() - 1.0
        host._formal_playback_tick()
        assert host._playback_state == "paused" and host._playhead_frame == total - 1
        assert host._pcm_controller.state == "draining" and not handles[0].stop_requested and not procs[0].killed
        # New Play interrupts the drain and creates a fresh epoch after old cleanup.
        reply = json.loads(host.playbackCommand('{"action":"play"}'))
        assert reply["ok"] and reply["audio_pending"] and host._playhead_frame == 0
        _wait(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing", "fresh epoch after interrupting drain")
        assert calls == [(0, 1), (0, 1)]
        assert handles[0].stop_requested and handles[0].close_calls >= 1 and procs[0].killed
    finally:
        host.close()
