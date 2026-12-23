"""G4.1: real TimelineHost through the real default PCM Host adapter pipeline."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import time

import pytest

from mediastudio.engines.mlt import pcm_authorization
from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeDeploymentCheck
from mediastudio.playback.pcm_host_adapter import PCMHostAdapter
from mediastudio.ui.timeline_window import TimelineHost

from test_pcm_host_adapter_integration import _make_real_closure


BASE = Path(__file__).resolve().parents[1] / "samples" / "phase12"
PLACEHOLDER = Path(__file__).resolve().parents[1] / "samples" / "v1_base.mp4"


@pytest.fixture(scope="module")
def g41_real_closure(tmp_path_factory):
    return _make_real_closure(tmp_path_factory.mktemp("g41-real-closure"))


@pytest.fixture(autouse=True)
def allow_writable_g41_test_closure(monkeypatch):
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


def _pcm_event_record(payload):
    last = payload.get("last_event") or {}
    return {
        "kind": last.get("kind"),
        "phase": payload.get("phase"),
        "video_state": payload.get("video_state"),
        "host_adapter_pending": payload.get("host_adapter_pending"),
        "host_adapter_active": payload.get("host_adapter_active"),
    }


def test_g41_real_timeline_host_real_default_pcm_pipeline_happy_path(
        qapp, phase12_project, g41_real_closure):
    trace = {"times": {}, "pcm_events": [], "playback_transitions": [],
             "begin_video_calls": []}
    started = time.perf_counter()
    host = None
    adapter = None
    authorizer = None

    def elapsed():
        return round(time.perf_counter() - started, 3)

    try:
        authorizer = ProductionPCMAuthorizer(runtime_closure=g41_real_closure)
        adapter = PCMHostAdapter(authorizer)
        trace["times"]["construct_start"] = elapsed()
        host = TimelineHost(
            deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal",
            preview_width=160, render_preview=True, pcm_host_adapter=adapter,
            pcm_placeholder_path=PLACEHOLDER,
        )
        trace["times"]["constructed"] = elapsed()
        completed = []
        host.pcmCloseFinished.connect(completed.append)
        assert host._pcm_controller is None
        assert host._pcm_host_adapter is adapter
        assert host._pcm_poll_timer.isActive()
        assert host._pcm_adapter_context_error is None
        assert adapter.phase == "grant_authorizing"

        _wait_for(
            qapp,
            lambda: host._preview_coordinator is not None
            and host._preview_coordinator.worker_available
            and host._preview_coordinator.has_active_session,
            "real formal preview active", trace, 30,
        )
        trace["times"]["preview_ready"] = elapsed()
        _wait_for(
            qapp,
            lambda: adapter.phase == "ready" and adapter._current is not None
            and host._pcm_adapter_context_error is None,
            "real adapter initial context ready", trace, 60,
        )
        trace["times"]["context_ready"] = elapsed()
        binding = adapter._current
        pipeline = binding.pipeline
        grant = binding.grant
        assert type(pipeline).__name__ == "_RealHostPipeline"
        assert pipeline.context.generation == host._pcm_adapter_context_generation
        assert adapter.grant_digest == binding.project_digest == authorizer.snapshot(grant).project_digest
        assert adapter.heavy_phase == "idle"
        initial_grant = authorizer.snapshot(grant)
        assert initial_grant.lifecycle == "OPEN" and initial_grant.active_epochs == 0
        # S2 binds two audio assets plus the video-only placeholder.
        assert initial_grant.lock_count == 3

        def on_pcm(raw):
            record = _pcm_event_record(json.loads(raw))
            record["t"] = elapsed()
            trace["pcm_events"].append(record)

        last_transition = [None]

        def on_playback(raw):
            payload = json.loads(raw)
            state = payload.get("state")
            if state != last_transition[0]:
                last_transition[0] = state
                trace["playback_transitions"].append(
                    {"t": elapsed(), "state": state, "frame": payload.get("frame")})

        host.pcmAudioChanged.connect(on_pcm)
        host.playbackChanged.connect(on_playback)
        original_begin_video = host._begin_video_playback

        def observed_begin_video():
            trace["begin_video_calls"].append({
                "t": elapsed(), "last_event": dict(host._pcm_last_event),
                "active": host._pcm_adapter_active,
                "pending": host._pcm_adapter_pending,
            })
            return original_begin_video()

        host._begin_video_playback = observed_begin_video

        trace["times"]["play_command"] = elapsed()
        reply = json.loads(host.playbackCommand('{"action":"play"}'))
        assert reply["ok"] is True and reply["audio_pending"] is True
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        pending = host._pcm_adapter_pending
        assert pending is not None and pending["frame"] == 0
        assert host._pcm_adapter_active is None
        assert reply["intent_generation"] == pending["intent_generation"]
        assert reply["context_generation"] == host._pcm_adapter_context_generation
        assert host._monitor_proc is None and host._monitor_gen_proc is None
        assert trace["begin_video_calls"] == []

        _wait_for(
            qapp,
            lambda: any(e["kind"] == "audio_ready" for e in trace["pcm_events"]),
            "real audio_ready", trace, 45,
        )
        trace["times"]["audio_ready_observed"] = elapsed()
        starting = [e for e in trace["pcm_events"] if e["kind"] == "audio_starting"]
        ready = [e for e in trace["pcm_events"] if e["kind"] == "audio_ready"]
        assert starting and all(e["video_state"] == "paused" for e in starting)
        assert ready
        ready_record = ready[-1]
        assert ready_record["host_adapter_active"]["intent_generation"] == pending["intent_generation"]
        assert ready_record["host_adapter_active"]["context_generation"] == pending["context_generation"]
        assert ready_record["host_adapter_pending"] is None
        assert trace["begin_video_calls"] and len(trace["begin_video_calls"]) == 1
        begin_call = trace["begin_video_calls"][0]
        assert begin_call["last_event"]["kind"] == "audio_ready"
        assert begin_call["active"]["intent_generation"] == pending["intent_generation"]
        assert host._playback_state == "playing" and host._playback_timer.isActive()
        assert host._pcm_adapter_pending is None
        assert host._pcm_adapter_active["intent_generation"] == pending["intent_generation"]
        assert trace["playback_transitions"][-1]["state"] == "playing"
        assert host._pcm_controller is None and host._monitor_proc is None

        controller = pipeline.playback.controller
        token = controller.token
        record = pipeline.playback._records[token]
        handle = record["handle"]
        assert record["released"] is False and handle is not None
        assert handle.worker_pid > 0
        assert record["ffplay_started"] is True
        ffplay_proc = record.get("ffplay_proc")
        assert ffplay_proc is not None and ffplay_proc.pid > 0
        assert pipeline.state == "audio_ready"
        assert authorizer.snapshot(grant).active_epochs == 1

        _wait_for(
            qapp,
            lambda: any(e["kind"] == "audio_completed" for e in trace["pcm_events"])
            and host._playback_state == "paused" and not host._playback_timer.isActive()
            and record.get("released") is True
            and pipeline.state == "completed"
            and authorizer.snapshot(grant).active_epochs == 0,
            "real natural completion and cleanup", trace, 45,
        )
        trace["times"]["audio_completed_natural_end"] = elapsed()
        terminal = record.get("terminal_event") or {}
        result = handle.result
        assert terminal.get("cleanup_confirmed") is True
        assert record["released"] is True
        assert result is not None and result.worker_exited is True
        assert result.worker_cleanup_verified is True
        assert result.worker_returncode == 0
        assert result.reader_exited is True and result.pipe_closed is True
        assert result.lease_cleanup_ok is True
        assert handle.closed is True and not handle._lease.exists()
        assert ffplay_proc.poll() is not None  # explicit ffplay PID exit, not just flag
        natural = authorizer.snapshot(grant)
        assert (natural.lifecycle, natural.active_epochs, natural.lock_count) == ("OPEN", 0, 3)
        assert host._pcm_adapter_active is None
        assert trace["playback_transitions"][-1]["state"] == "paused"
        assert trace["times"]["play_command"] < trace["times"]["audio_ready_observed"]
        assert trace["times"]["audio_ready_observed"] < trace["times"]["audio_completed_natural_end"]

        trace["times"]["host_close_start"] = elapsed()
        host.close()
        _wait_for(
            qapp,
            lambda: adapter.phase == "closed" and host._pcm_close_pending is False
            and not host._pcm_poll_timer.isActive(),
            "real Host close settled", trace, 25,
        )
        trace["times"]["closed"] = elapsed()
        assert completed == [True]
        closed = authorizer.snapshot(grant)
        assert (closed.lifecycle, closed.active_epochs, closed.lock_count) == ("CLOSED", 0, 0)
        assert record["released"] is True and record.get("release_blocked") is None
        assert not handle._lease.exists() and handle.closed is True
        assert ffplay_proc.poll() is not None
        print("G4.1 trace=" + json.dumps(trace, default=str, ensure_ascii=False))
    except Exception as exc:
        # Include the ordered observations in the pytest failure message.
        raise AssertionError(
            "G4.1 trace=" + json.dumps(trace, default=str, ensure_ascii=False)
        ) from exc
    finally:
        if host is not None:
            if not host._pcm_close_requested:
                try:
                    host.close()
                except Exception:
                    pass
            deadline = time.monotonic() + 30
            if adapter is not None:
                while time.monotonic() < deadline and adapter.phase != "closed":
                    qapp.processEvents()
                    time.sleep(0.01)
            host._playback_timer.stop()
