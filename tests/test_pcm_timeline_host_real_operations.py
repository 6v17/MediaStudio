"""G4.2a: real TimelineHost Seek replacement and Pause/replay through real PCM."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import threading
import time

import pytest

from mediastudio.engines.mlt import pcm_authorization, pcm_stream
from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeDeploymentCheck
from mediastudio.playback.pcm_host_adapter import PCMHostAdapter
from mediastudio.ui.timeline_window import TimelineHost

from test_pcm_host_adapter_integration import _make_real_closure


BASE = Path(__file__).resolve().parents[1] / "samples" / "phase12"
PLACEHOLDER = Path(__file__).resolve().parents[1] / "samples" / "v1_base.mp4"


@pytest.fixture(scope="module")
def g42_real_closure(tmp_path_factory):
    return _make_real_closure(tmp_path_factory.mktemp("g42-real-closure"))


@pytest.fixture(autouse=True)
def allow_writable_g42_test_closure(monkeypatch):
    monkeypatch.setattr(
        pcm_authorization, "check_runtime_deployment_readonly_for_current_user",
        lambda c: RuntimeDeploymentCheck(True, c.file_count, 0, ()),
    )


def _wait_for(qapp, predicate, label, trace, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(
        f"timeout waiting for {label} after {timeout}s; trace="
        + json.dumps(trace, default=str, ensure_ascii=False)
    )


def _start_real_host(qapp, phase12_project, closure, trace, started):
    def elapsed():
        return round(time.perf_counter() - started, 3)

    authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
    adapter = PCMHostAdapter(authorizer)
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal",
        preview_width=160, render_preview=True, pcm_host_adapter=adapter,
        pcm_placeholder_path=PLACEHOLDER,
    )
    _wait_for(
        qapp,
        lambda: host._preview_coordinator is not None
        and host._preview_coordinator.worker_available
        and host._preview_coordinator.has_active_session,
        "real formal preview active", trace, 30,
    )
    _wait_for(
        qapp,
        lambda: adapter.phase == "ready" and adapter._current is not None
        and host._pcm_adapter_context_error is None,
        "real adapter context ready", trace, 60,
    )
    trace["times"]["context_ready"] = elapsed()
    return host, adapter, authorizer


def _start_real_host_legacy(qapp, phase12_project, closure, trace, started):
    authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
    authorize_calls = []
    original_authorize = authorizer.authorize

    def recording_authorize(project, **kwargs):
        authorize_calls.append(project.name)
        return original_authorize(project, **kwargs)

    authorizer.authorize = recording_authorize
    adapter = PCMHostAdapter(authorizer)
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="legacy",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
        pcm_placeholder_path=PLACEHOLDER,
    )
    host._session = SimpleNamespace(close=lambda: None)
    host._render_payload = lambda frame: None
    _wait_for(
        qapp,
        lambda: adapter.phase == "ready" and adapter._current is not None
        and host._pcm_adapter_context_error is None,
        "real legacy-host adapter context ready", trace, 60,
    )
    trace["times"]["context_a_ready"] = round(time.perf_counter() - started, 3)
    return host, adapter, authorizer, authorize_calls


def _observe_host(host, trace, started):
    def elapsed():
        return round(time.perf_counter() - started, 3)

    trace["pcm_events"] = []
    trace["begin_video_calls"] = []
    trace["adapter_events"] = []

    def on_pcm(raw):
        payload = json.loads(raw)
        last = payload.get("last_event") or {}
        trace["pcm_events"].append({
            "t": elapsed(), "kind": last.get("kind"),
            "active": payload.get("host_adapter_active"),
            "pending": payload.get("host_adapter_pending"),
            "video_state": payload.get("video_state"),
        })

    host.pcmAudioChanged.connect(on_pcm)
    original_handle_event = host._pcm_adapter_handle_event

    def observed_handle_event(event):
        trace["adapter_events"].append({
            "t": elapsed(), "kind": getattr(event, "kind", None),
            "context_generation": getattr(event, "context_generation", None),
            "intent_generation": getattr(event, "intent_generation", None),
        })
        return original_handle_event(event)

    host._pcm_adapter_handle_event = observed_handle_event
    original_begin = host._begin_video_playback

    def observed_begin():
        trace["begin_video_calls"].append({
            "t": elapsed(), "last_event": dict(host._pcm_last_event),
            "active": host._pcm_adapter_active,
            "pending": host._pcm_adapter_pending,
            "playback_state": host._playback_state,
        })
        return original_begin()

    host._begin_video_playback = observed_begin


def _wait_closed(qapp, host, adapter, completed, trace, timeout=25):
    if not host._pcm_close_requested:
        host.close()
    _wait_for(
        qapp,
        lambda: adapter.phase == "closed" and host._pcm_close_pending is False
        and not host._pcm_poll_timer.isActive(),
        "real Host close settled", trace, timeout,
    )
    assert completed == [True]


def _finally_close(qapp, host, adapter):
    if host is None:
        return
    if not host._pcm_close_requested:
        try:
            host.close()
        except Exception:
            pass
    deadline = time.monotonic() + 30
    retry_attempts = 0
    next_retry_at = 0.0
    if adapter is not None:
        while time.monotonic() < deadline and adapter.phase != "closed":
            qapp.processEvents()
            if (retry_attempts < 3 and host._pcm_close_requested and adapter.closed
                    and time.monotonic() >= next_retry_at):
                binding = adapter._retiring if adapter._retiring is not None else adapter._current
                if binding is not None:
                    try:
                        controller_state = binding.pipeline.playback.controller.state
                        if controller_state == "cleanup_failed":
                            retry_attempts += 1
                            next_retry_at = time.monotonic() + 0.5
                            host.retryPcmCleanup()
                    except Exception:
                        pass
            time.sleep(0.01)
    host._playback_timer.stop()
    if adapter is not None and adapter.phase != "closed":
        raise AssertionError(
            f"G4.2 teardown did not settle: adapter.phase={adapter.phase!r}, "
            f"retry_attempts={retry_attempts}, host_close_pending={host._pcm_close_pending}")


def test_g42a_real_host_seek_replaces_epoch_and_waits_for_real_old_cleanup(
        qapp, phase12_project, g42_real_closure):
    started = time.perf_counter()
    trace = {"times": {}}
    host = adapter = authorizer = None

    def elapsed():
        return round(time.perf_counter() - started, 3)

    try:
        host, adapter, authorizer = _start_real_host(
            qapp, phase12_project, g42_real_closure, trace, started)
        _observe_host(host, trace, started)
        completed = []
        host.pcmCloseFinished.connect(completed.append)
        binding = adapter._current
        pipeline = binding.pipeline
        grant = binding.grant
        controller = pipeline.playback.controller
        assert type(pipeline).__name__ == "_RealHostPipeline"

        play_reply = json.loads(host.playbackCommand('{"action":"play"}'))
        assert play_reply["ok"] is True and play_reply["audio_pending"] is True
        initial_pending = host._pcm_adapter_pending
        assert initial_pending is not None and initial_pending["kind"] == "play"
        _wait_for(
            qapp,
            lambda: host._playback_state == "playing"
            and host._pcm_adapter_active is not None
            and host._pcm_adapter_active["intent_generation"] == initial_pending["intent_generation"],
            "real initial play audio_ready and video start", trace, 45,
        )
        old_token = controller.token
        old_record = pipeline.playback._records[old_token]
        old_handle = old_record["handle"]
        old_proc = old_record.get("ffplay_proc")
        assert old_handle is not None and old_handle.worker_pid > 0
        assert old_proc is not None and old_proc.pid > 0 and old_proc.poll() is None
        assert old_record["released"] is False
        assert authorizer.snapshot(grant).active_epochs == 1
        assert len(trace["begin_video_calls"]) == 1

        seek_frame = 60
        trace["times"]["seek_command"] = elapsed()
        seek_reply = json.loads(host.playbackCommand(json.dumps(
            {"action": "seek", "frame": seek_frame})))
        assert seek_reply["ok"] is True and seek_reply["audio_pending"] is True
        seek_pending = host._pcm_adapter_pending
        assert seek_pending is not None and seek_pending["kind"] == "seek"
        assert seek_pending["frame"] == seek_frame
        assert seek_pending["intent_generation"] != initial_pending["intent_generation"]
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._playhead_frame == seek_frame
        # The seek command itself must not release the old Permit early.
        assert old_record["released"] is False
        assert authorizer.snapshot(grant).active_epochs == 1
        assert len(trace["begin_video_calls"]) == 1

        _wait_for(
            qapp,
            lambda: host._playback_state == "playing"
            and controller.token != old_token
            and host._pcm_adapter_active is not None
            and host._pcm_adapter_active["intent_generation"] == seek_pending["intent_generation"],
            "real seek replacement epoch ready and video started", trace, 45,
        )
        new_token = controller.token
        new_record = pipeline.playback._records[new_token]
        new_handle = new_record["handle"]
        new_proc = new_record.get("ffplay_proc")
        assert new_token != old_token and new_record is not old_record
        assert new_record["released"] is False
        assert new_handle is not None and new_handle.worker_pid > 0
        assert new_handle.worker_pid != old_handle.worker_pid
        assert new_proc is not None and new_proc.pid > 0 and new_proc.poll() is None
        # Before the new ready resumed video, the old real resources were
        # cleaned; Permit accounting still reflects exactly one active epoch.
        assert old_record["released"] is True
        assert old_handle.closed is True and not old_handle._lease.exists()
        assert old_proc.poll() is not None
        old_result = old_handle.result
        assert old_result is not None and old_result.worker_exited is True
        assert old_result.reader_exited is True and old_result.pipe_closed is True
        assert old_result.lease_cleanup_ok is True
        old_terminal = old_record.get("terminal_event") or {}
        assert old_terminal.get("cleanup_confirmed") is True
        assert authorizer.snapshot(grant).active_epochs == 1
        assert len(trace["begin_video_calls"]) == 2
        latest_begin = trace["begin_video_calls"][-1]
        assert latest_begin["last_event"]["kind"] == "audio_ready"
        assert latest_begin["active"]["intent_generation"] == seek_pending["intent_generation"]

        trace["times"]["close_after_seek"] = elapsed()
        host.close()
        _wait_closed(qapp, host, adapter, completed, trace)
        trace["times"]["closed"] = elapsed()
        assert old_record["released"] is True and new_record["released"] is True
        assert old_proc.poll() is not None and new_proc.poll() is not None
        assert old_handle.closed is True and new_handle.closed is True
        closed = authorizer.snapshot(grant)
        assert (closed.lifecycle, closed.active_epochs, closed.lock_count) == ("CLOSED", 0, 0)
        print("G4.2a seek trace=" + json.dumps(trace, default=str, ensure_ascii=False))
    except Exception as exc:
        raise AssertionError(
            "G4.2a seek trace=" + json.dumps(trace, default=str, ensure_ascii=False)
        ) from exc
    finally:
        _finally_close(qapp, host, adapter)


def test_g42a_real_host_pause_after_audio_starting_prevents_video_and_replay_makes_new_epoch(
        qapp, phase12_project, g42_real_closure):
    started = time.perf_counter()
    trace = {"times": {}}
    host = adapter = authorizer = None

    def elapsed():
        return round(time.perf_counter() - started, 3)

    try:
        host, adapter, authorizer = _start_real_host(
            qapp, phase12_project, g42_real_closure, trace, started)
        _observe_host(host, trace, started)
        completed = []
        host.pcmCloseFinished.connect(completed.append)
        binding = adapter._current
        pipeline = binding.pipeline
        grant = binding.grant
        controller = pipeline.playback.controller
        assert type(pipeline).__name__ == "_RealHostPipeline"

        trace["times"]["first_play_command"] = elapsed()
        reply = json.loads(host.playbackCommand('{"action":"play"}'))
        assert reply["ok"] is True and reply["audio_pending"] is True
        first_pending = host._pcm_adapter_pending
        assert first_pending is not None and host._playback_state == "paused"
        _wait_for(
            qapp,
            lambda: any(e["kind"] == "audio_starting" for e in trace["pcm_events"]),
            "real audio_starting before ready", trace, 45,
        )
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert trace["begin_video_calls"] == []
        assert not any(e["kind"] == "audio_ready" for e in trace["pcm_events"])
        old_token = controller.token
        old_record = pipeline.playback._records.get(old_token)
        assert old_record is not None and old_record.get("released") is False
        # audio_starting precedes Worker handle materialization. Wait for the
        # real Worker handle, but still require that no audio_ready arrived
        # before issuing Pause.
        _wait_for(
            qapp,
            lambda: old_record.get("handle") is not None
            and old_record["handle"].worker_pid > 0,
            "real Worker handle materialized before ready", trace, 10,
        )
        assert not any(e["kind"] == "audio_ready" for e in trace["pcm_events"])
        old_handle = old_record["handle"]
        old_proc = old_record.get("ffplay_proc")
        trace["times"]["pause_command"] = elapsed()
        paused = json.loads(host.playbackCommand('{"action":"pause"}'))
        assert paused["ok"] is True
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._pcm_adapter_pending is None and host._pcm_adapter_active is None
        # Pause invalidates the audio intent; the real Worker/Feeder cleanup
        # must still complete before this epoch is considered released.
        _wait_for(
            qapp,
            lambda: old_record.get("released") is True
            and authorizer.snapshot(grant).active_epochs == 0,
            "real cleanup after Pause during audio_starting", trace, 30,
        )
        assert old_record["released"] is True
        assert old_handle.closed is True and not old_handle._lease.exists()
        assert old_handle.result is not None and old_handle.result.worker_exited is True
        assert old_proc is None or old_proc.poll() is not None
        assert trace["begin_video_calls"] == []
        assert not any(e["kind"] == "audio_ready" for e in trace["pcm_events"])
        assert host._playback_state == "paused"
        # Adapter's late events for the cancelled intent must not have restored
        # video; the same context can now issue a fresh Play/epoch.
        trace["times"]["replay_command"] = elapsed()
        replay = json.loads(host.playbackCommand('{"action":"play"}'))
        assert replay["ok"] is True and replay["audio_pending"] is True
        second_pending = host._pcm_adapter_pending
        assert second_pending is not None
        assert second_pending["intent_generation"] != first_pending["intent_generation"]
        _wait_for(
            qapp,
            lambda: host._playback_state == "playing"
            and host._pcm_adapter_active is not None
            and host._pcm_adapter_active["intent_generation"] == second_pending["intent_generation"],
            "real replay audio_ready and video start", trace, 45,
        )
        assert len(trace["begin_video_calls"]) == 1
        begin = trace["begin_video_calls"][0]
        assert begin["last_event"]["kind"] == "audio_ready"
        assert begin["active"]["intent_generation"] == second_pending["intent_generation"]
        assert begin["playback_state"] == "paused"  # state transitions to playing inside original handshake
        new_token = controller.token
        new_record = pipeline.playback._records[new_token]
        new_handle = new_record["handle"]
        new_proc = new_record.get("ffplay_proc")
        assert new_token != old_token and new_record["released"] is False
        assert new_handle is not None and new_handle.worker_pid > 0
        assert new_handle.worker_pid != old_handle.worker_pid
        assert new_proc is not None and new_proc.pid > 0 and new_proc.poll() is None
        assert authorizer.snapshot(grant).active_epochs == 1
        # Pause again while this fresh epoch is actually playing; no late
        # ready may restart video and replay remains an explicit new request.
        trace["times"]["second_pause"] = elapsed()
        host.playbackCommand('{"action":"pause"}')
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._pcm_adapter_pending is None and host._pcm_adapter_active is None
        _wait_for(
            qapp,
            lambda: new_record.get("released") is True
            and authorizer.snapshot(grant).active_epochs == 0,
            "real cleanup after Pause while playing", trace, 30,
        )
        assert new_handle.closed is True and not new_handle._lease.exists()
        assert new_proc.poll() is not None
        assert len(trace["begin_video_calls"]) == 1
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        qapp.processEvents(); time.sleep(0.1); qapp.processEvents()
        assert host._playback_state == "paused"

        trace["times"]["close_after_pause"] = elapsed()
        host.close()
        _wait_closed(qapp, host, adapter, completed, trace)
        trace["times"]["closed"] = elapsed()
        closed = authorizer.snapshot(grant)
        assert (closed.lifecycle, closed.active_epochs, closed.lock_count) == ("CLOSED", 0, 0)
        assert old_record["released"] is True and new_record["released"] is True
        print("G4.2a pause/replay trace=" + json.dumps(trace, default=str, ensure_ascii=False))
    except Exception as exc:
        raise AssertionError(
            "G4.2a pause/replay trace=" + json.dumps(
                trace, default=str, ensure_ascii=False)
        ) from exc
    finally:
        _finally_close(qapp, host, adapter)


def test_g42b_real_host_close_cleanup_failure_keeps_ownership_and_recovers_on_retry(
        qapp, phase12_project, g42_real_closure, monkeypatch):
    started = time.perf_counter()
    trace = {"times": {}}
    host = adapter = authorizer = None
    fault = {"enabled": False, "attempts": 0}

    def elapsed():
        return round(time.perf_counter() - started, 3)

    try:
        host, adapter, authorizer = _start_real_host(
            qapp, phase12_project, g42_real_closure, trace, started)
        _observe_host(host, trace, started)
        completed = []
        host.pcmCloseFinished.connect(completed.append)
        binding = adapter._current
        pipeline = binding.pipeline
        grant = binding.grant
        playback = pipeline.playback
        controller = playback.controller
        assert type(pipeline).__name__ == "_RealHostPipeline"

        reply = json.loads(host.playbackCommand('{"action":"play"}'))
        assert reply["ok"] is True and reply["audio_pending"] is True
        _wait_for(
            qapp,
            lambda: host._playback_state == "playing"
            and host._pcm_adapter_active is not None,
            "real playing state before close", trace, 45,
        )
        trace["times"]["playing"] = elapsed()
        token = controller.token
        record = playback._records[token]
        handle = record["handle"]
        ffplay_proc = record.get("ffplay_proc")
        assert record["released"] is False and handle is not None
        assert ffplay_proc is not None and ffplay_proc.pid > 0
        assert ffplay_proc.poll() is None and handle.worker_pid > 0
        assert authorizer.snapshot(grant).active_epochs == 1
        lease = handle._lease.resolve()
        original_rmtree = pcm_stream.shutil.rmtree
        original_ffplay_pid = ffplay_proc.pid
        original_worker_pid = handle.worker_pid
        original_record_keys = tuple(playback._records)

        def flaky_rmtree(path, *args, **kwargs):
            if fault["enabled"] and Path(path).resolve() == lease:
                fault["attempts"] += 1
                raise OSError("injected real lease deletion failure inside Host close")
            return original_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(pcm_stream.shutil, "rmtree", flaky_rmtree)
        fault["enabled"] = True
        close_started = time.perf_counter()
        host.close()
        assert time.perf_counter() - close_started < 1.0  # Host close is non-blocking
        trace["times"]["close_requested"] = elapsed()
        assert host._pcm_close_requested is True and host._pcm_close_pending is True
        assert host._pcm_poll_timer.isActive() is True
        assert adapter.closed is True and adapter.phase == "closing"
        assert completed == []
        assert host._pcm_adapter_pending is None and host._pcm_adapter_active is None
        assert record["released"] is False
        _wait_for(
            qapp,
            lambda: playback.controller.state == "cleanup_failed"
            and record.get("cleanup_failed") is True
            and adapter.phase == "closing"
            and authorizer.snapshot(grant).lifecycle == "REVOKING",
            "real cleanup_failed during Host close", trace, 30,
        )
        trace["times"]["cleanup_failed"] = elapsed()
        trace["fault_attempts_before_retry"] = fault["attempts"]
        assert fault["attempts"] >= 1
        snapshot = authorizer.snapshot(grant)
        assert (snapshot.lifecycle, snapshot.active_epochs, snapshot.lock_count) == (
            "REVOKING", 1, 3)
        assert record["released"] is False
        assert handle._lease.exists()
        failed_result = handle.result
        assert failed_result is not None and failed_result.lease_cleanup_ok is False
        assert host._pcm_close_pending is True and host._pcm_poll_timer.isActive() is True
        assert completed == [] and adapter.closed is True
        # While closing/cleanup_failed, a new Play must not start another epoch.
        blocked_play = json.loads(host.playbackCommand('{"action":"play"}'))
        assert blocked_play["ok"] is False and blocked_play["code"] == "closing"
        assert tuple(playback._records) == original_record_keys
        assert host._pcm_adapter_pending is None and host._playback_state == "paused"
        assert not host._playback_timer.isActive()
        assert authorizer.snapshot(grant) == snapshot
        # Retry is explicit and only runs real cleanup; no replay/worker starts.
        fault["enabled"] = False
        trace["times"]["retry_command"] = elapsed()
        retried = json.loads(host.retryPcmCleanup())
        assert retried["ok"] is True
        assert adapter.closed is True and adapter.phase == "closing"
        assert completed == []
        _wait_for(
            qapp,
            lambda: adapter.phase == "closed" and host._pcm_close_pending is False
            and not host._pcm_poll_timer.isActive(),
            "real Host close after cleanup retry", trace, 25,
        )
        trace["times"]["closed"] = elapsed()
        assert completed == [True]
        assert record["released"] is True
        assert record.get("terminal_event", {}).get("cleanup_confirmed") is True
        recovery = handle.cleanup_recovery
        assert recovery is not None and recovery.confirmed is True
        assert handle.closed is True and not handle._lease.exists()
        result = handle.result
        assert result is not None and result.worker_exited is True
        assert result.worker_pid == original_worker_pid
        assert ffplay_proc.pid == original_ffplay_pid and ffplay_proc.poll() is not None
        closed_grant = authorizer.snapshot(grant)
        assert (closed_grant.lifecycle, closed_grant.active_epochs, closed_grant.lock_count) == (
            "CLOSED", 0, 0)
        # No duplicate close signal after the real terminal settled.
        qapp.processEvents(); time.sleep(0.1); qapp.processEvents()
        assert completed == [True]
        print("G4.2b close/failure/retry trace="
              + json.dumps(trace, default=str, ensure_ascii=False))
    except Exception as exc:
        raise AssertionError(
            "G4.2b close/failure trace=" + json.dumps(
                trace, default=str, ensure_ascii=False)
        ) from exc
    finally:
        fault["enabled"] = False
        _finally_close(qapp, host, adapter)


def test_g42c_real_host_a_b_c_context_switch_delays_old_cleanup_and_late_events_cannot_pollute_c(
        qapp, phase12_project, g42_real_closure, monkeypatch):
    started = time.perf_counter()
    trace = {"times": {}}
    host = adapter = authorizer = None
    gate = {"armed": False, "entered": threading.Event(),
            "release": threading.Event(), "calls": 0}

    def elapsed():
        return round(time.perf_counter() - started, 3)

    try:
        host, adapter, authorizer, authorize_calls = _start_real_host_legacy(
            qapp, phase12_project, g42_real_closure, trace, started)
        _observe_host(host, trace, started)
        completed = []
        host.pcmCloseFinished.connect(completed.append)
        binding_a = adapter._current
        pipeline_a = binding_a.pipeline
        grant_a = binding_a.grant
        controller_a = pipeline_a.playback.controller
        initial_name = host._project.name
        assert type(pipeline_a).__name__ == "_RealHostPipeline"
        assert authorize_calls == [initial_name]
        assert host._pcm_controller is None

        first_play = json.loads(host.playbackCommand('{"action":"play"}'))
        assert first_play["ok"] is True and first_play["audio_pending"] is True
        _wait_for(
            qapp,
            lambda: host._playback_state == "playing"
            and host._pcm_adapter_active is not None
            and host._pcm_adapter_active["context_generation"] == 1,
            "real context A playing", trace, 45,
        )
        trace["times"]["a_playing"] = elapsed()
        token_a = controller_a.token
        record_a = pipeline_a.playback._records[token_a]
        handle_a = record_a["handle"]
        ffplay_a = record_a.get("ffplay_proc")
        lease_a = handle_a._lease.resolve()
        assert record_a["released"] is False and handle_a.worker_pid > 0
        assert ffplay_a is not None and ffplay_a.poll() is None
        assert authorizer.snapshot(grant_a).active_epochs == 1
        assert len(trace["begin_video_calls"]) == 1
        assert len(trace["pcm_events"]) > 0

        original_rmtree = pcm_stream.shutil.rmtree

        def delayed_rmtree(path, *args, **kwargs):
            if gate["armed"] and Path(path).resolve() == lease_a:
                gate["calls"] += 1
                gate["entered"].set()
                gate["release"].wait(timeout=30)
            return original_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(pcm_stream.shutil, "rmtree", delayed_rmtree)
        gate["armed"] = True

        candidate_b = deepcopy(host._project); candidate_b.name = "G42c B"
        trace["times"]["commit_b"] = elapsed()
        assert host._commit_transaction(candidate_b, [], [], 0) is True
        assert host._pcm_adapter_context_generation == 2
        host._session = SimpleNamespace(close=lambda: None)
        _wait_for(
            qapp,
            lambda: gate["entered"].is_set()
            and authorizer.snapshot(grant_a).lifecycle == "REVOKING",
            "A real cleanup delayed at lease boundary after commit B", trace, 30,
        )
        trace["times"]["a_cleanup_delayed"] = elapsed()
        delayed_grant_a = authorizer.snapshot(grant_a)
        assert (delayed_grant_a.lifecycle, delayed_grant_a.active_epochs,
                delayed_grant_a.lock_count) == ("REVOKING", 1, 3)
        assert record_a["released"] is False and handle_a._lease.exists()
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert authorize_calls == [initial_name]  # B was not authorized
        assert adapter._current is None and adapter._retiring is not None

        # Commit the latest context C while A cleanup is still blocked.
        candidate_c = deepcopy(host._project); candidate_c.name = "G42c C"
        trace["times"]["commit_c"] = elapsed()
        assert host._commit_transaction(candidate_c, [], [], 0) is True
        assert host._pcm_adapter_context_generation == 3
        host._session = SimpleNamespace(close=lambda: None)
        assert gate["entered"].is_set() and not gate["release"].is_set()
        assert authorizer.snapshot(grant_a) == delayed_grant_a
        assert authorize_calls == [initial_name] and adapter._current is None
        assert adapter._retiring is not None
        assert len(trace["begin_video_calls"]) == 1

        # A pending Play is allowed for latest C, but cannot start video yet.
        c_play = json.loads(host.playbackCommand('{"action":"play"}'))
        assert c_play["ok"] is True and c_play["audio_pending"] is True
        pending_c = host._pcm_adapter_pending
        assert pending_c is not None and pending_c["context_generation"] == 3
        trace["times"]["c_play_pending"] = elapsed()
        blocked_until = time.monotonic() + 0.35
        while time.monotonic() < blocked_until:
            qapp.processEvents()
            time.sleep(0.01)
        # Old retiring context events cannot clear C's pending state or
        # start C/A video while A's real grant is still active.
        assert host._pcm_adapter_pending == pending_c
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._pcm_adapter_active is None
        assert len(trace["begin_video_calls"]) == 1
        assert authorize_calls == [initial_name]
        assert adapter._current is None
        assert authorizer.snapshot(grant_a) == delayed_grant_a
        assert not any(
            e["kind"] == "audio_ready" and e["t"] > trace["times"]["c_play_pending"]
            for e in trace["pcm_events"]
        )

        # Let the real cleanup complete. Only C may be authorized next.
        gate["armed"] = False
        gate["release"].set()
        trace["times"]["release_a_cleanup"] = elapsed()
        _wait_for(
            qapp,
            lambda: len(authorize_calls) >= 2
            and authorizer.snapshot(grant_a).lifecycle == "CLOSED"
            and authorizer.snapshot(grant_a).lock_count == 0,
            "real C authorize after A grant closed", trace, 60,
        )
        trace["times"]["c_authorize_started"] = elapsed()
        assert authorize_calls == [initial_name, "G42c C"]
        assert all(name != "G42c B" for name in authorize_calls)
        closed_a = authorizer.snapshot(grant_a)
        assert (closed_a.lifecycle, closed_a.active_epochs, closed_a.lock_count) == (
            "CLOSED", 0, 0)
        assert record_a["released"] is True and handle_a.closed is True
        assert not handle_a._lease.exists() and ffplay_a.poll() is not None

        _wait_for(
            qapp,
            lambda: host._playback_state == "playing"
            and host._pcm_adapter_active is not None
            and host._pcm_adapter_active["context_generation"] == 3,
            "C real audio_ready starts video after A cleanup", trace, 60,
        )
        trace["times"]["c_playing"] = elapsed()
        assert authorize_calls == [initial_name, "G42c C"]
        assert len(trace["begin_video_calls"]) == 2
        latest_begin = trace["begin_video_calls"][-1]
        assert latest_begin["last_event"]["kind"] == "audio_ready"
        assert latest_begin["active"]["context_generation"] == 3
        assert latest_begin["pending"] is None
        # The old A context generation=1 emits a late closed event after C's
        # Play pending is already established. That event is identity-tagged by
        # the real Adapter handler (not guessed from timing alone), and the Host
        # snapshot emitted after handling it must still retain the same C pending.
        c_pending_at = trace["times"]["c_play_pending"]
        c_playing_at = trace["times"]["c_playing"]
        old_closed_adapter = [
            e for e in trace["adapter_events"]
            if e["kind"] == "closed" and e["context_generation"] == 1
            and c_pending_at < e["t"] < c_playing_at
        ]
        old_closed_host = [
            e for e in trace["pcm_events"]
            if e["kind"] == "closed" and c_pending_at < e["t"] < c_playing_at
        ]
        assert old_closed_adapter and old_closed_host
        assert old_closed_adapter[-1]["t"] <= old_closed_host[-1]["t"]
        after_old_closed = old_closed_host[-1]
        assert after_old_closed["pending"] == pending_c
        assert after_old_closed["active"] is None
        assert after_old_closed["video_state"] == "paused"
        ready_contexts = [
            e["active"]["context_generation"] for e in trace["pcm_events"]
            if e["kind"] == "audio_ready" and e["active"] is not None
        ]
        assert 2 not in ready_contexts and ready_contexts[-1] == 3
        binding_c = adapter._current
        assert binding_c is not None and binding_c.context.generation == 3
        grant_c = binding_c.grant
        pipeline_c = binding_c.pipeline
        controller_c = pipeline_c.playback.controller
        record_c = pipeline_c.playback._records[controller_c.token]
        handle_c = record_c["handle"]
        ffplay_c = record_c.get("ffplay_proc")
        assert record_c["released"] is False and handle_c.worker_pid > 0
        assert handle_c.worker_pid != handle_a.worker_pid
        assert ffplay_c is not None and ffplay_c.poll() is None
        assert authorizer.snapshot(grant_c).active_epochs == 1
        assert authorizer.snapshot(grant_c).lifecycle == "OPEN"

        trace["times"]["close_after_c"] = elapsed()
        host.close()
        _wait_closed(qapp, host, adapter, completed, trace)
        trace["times"]["closed"] = elapsed()
        assert completed == [True]
        closed_c = authorizer.snapshot(grant_c)
        assert (closed_c.lifecycle, closed_c.active_epochs, closed_c.lock_count) == (
            "CLOSED", 0, 0)
        assert record_c["released"] is True and handle_c.closed is True
        assert ffplay_c.poll() is not None and not handle_c._lease.exists()
        print("G4.2c A-B-C trace=" + json.dumps(trace, default=str, ensure_ascii=False))
    except Exception as exc:
        raise AssertionError(
            "G4.2c A-B-C trace=" + json.dumps(trace, default=str, ensure_ascii=False)
        ) from exc
    finally:
        gate["armed"] = False
        gate["release"].set()
        _finally_close(qapp, host, adapter)
