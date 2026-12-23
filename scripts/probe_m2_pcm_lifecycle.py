#!/usr/bin/env python3
"""M2 source-env product-lifecycle probe: real TimelineWindow + real S2 PCM/ffplay.

Explicit fixture-scoped authorization only; this is not an installed-wheel UI
or production-profile-verifier acceptance. It exercises Play, Pause, paused
Seek, playing Seek, and asynchronous Close while recording GUI heartbeat gaps.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import time
import traceback


ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples" / "phase12"
PROJECT_PATH = BASE / "phase12_demo.project.json"
PLACEHOLDER = ROOT / "samples" / "v1_base.mp4"
OUT = ROOT / "docs" / "evidence" / "m2_pcm_lifecycle_result.json"

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_k32.GetExitCodeProcess.restype = wintypes.BOOL
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    handle = _k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(_k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        _k32.CloseHandle(handle)


def _summary(values):
    if not values:
        return {"count": 0, "min": None, "p50": None, "p95": None, "max": None, "mean": None}
    ordered = sorted(values)
    return {"count": len(ordered), "min": round(ordered[0], 3),
            "p50": round(ordered[len(ordered)//2], 3),
            "p95": round(ordered[min(len(ordered)-1, int(round((len(ordered)-1)*0.95)))], 3),
            "max": round(ordered[-1], 3), "mean": round(statistics.mean(ordered), 3)}


def _handle_facts(handle, feeder=None):
    if handle is None:
        return None
    result = getattr(handle, "result", None)
    proc = getattr(handle, "_proc", None)
    return {
        "worker_pid": getattr(handle, "worker_pid", None),
        "state": getattr(getattr(handle, "state", None), "value", None),
        "closed": bool(getattr(handle, "closed", False)),
        "lease_exists": bool(handle._lease.exists()),
        "worker_poll": None if proc is None else proc.poll(),
        "reader_thread_alive": bool(getattr(handle, "_reader_thread", None) and handle._reader_thread.is_alive()),
        "coord_thread_alive": bool(getattr(handle, "_coord_thread", None) and handle._coord_thread.is_alive()),
        "result": None if result is None else {
            "state": getattr(result.state, "value", result.state), "outcome": getattr(result.outcome, "value", result.outcome),
            "worker_exited": result.worker_exited, "worker_returncode": result.worker_returncode,
            "reader_exited": result.reader_exited, "pipe_closed": result.pipe_closed,
            "lease_cleanup_ok": result.lease_cleanup_ok, "cleanup_error": result.cleanup_error,
        },
        "ffplay": None if feeder is None or getattr(feeder, "_proc", None) is None else {
            "pid": feeder._proc.pid, "poll": feeder._proc.poll(),
        },
    }


def main() -> int:
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
    from PySide6.QtCore import QEventLoop, QTimer, Qt
    from PySide6.QtWidgets import QApplication
    from mediastudio.core.project import Project
    from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
    from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization
    from mediastudio.ui.timeline_window import TimelineWindow

    report = {
        "schema": "mediastudio.m2_pcm_lifecycle.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "scope": {
            "source_venv_real_timelinewindow": True, "installed_wheel_ui": False,
            "explicit_fixture_scoped_authorization": True, "production_profile_verifier": False,
            "real_s2_pcm_worker_and_handle": True, "real_ffplay_pipe": True,
            "physical_display_or_acoustics": "not_measured",
        },
        "project": str(PROJECT_PATH), "placeholder": str(PLACEHOLDER),
        "environment": {"python": sys.executable, "platform": platform.platform(), "pid": os.getpid(),
                        "TEMP": os.environ.get("TEMP"), "TMP": os.environ.get("TMP"),
                        "MEDIASTUDIO_RUNTIME_DIR": os.environ.get("MEDIASTUDIO_RUNTIME_DIR")},
        "phases": {}, "checks": {}, "failure": None,
    }
    window = host = None
    handles = []
    heartbeat = []
    events = []
    try:
        project = Project.load(PROJECT_PATH, check_files=True)
        sequence = project.active_sequence
        plan = plan_audio_export(project, sequence_id=sequence.id, base_dir=BASE, check_files=True)
        if plan.mode.value != "s2_video_placeholder" or not plan.audio_graph_eligible:
            raise RuntimeError(f"expected eligible S2 video-placeholder plan, got {plan.mode.value}/{plan.reason.value}")
        authorization = AudioDecodeAuthorization(plan.plan_id, ("pcm_s16le",),
                                                  "M2 source TimelineWindow lifecycle probe; fixture-scoped plan authorization, not production verifier")
        report["plan"] = {"mode": plan.mode.value, "reason": plan.reason.value, "plan_id": plan.plan_id,
                          "total_frames": plan.total_frames, "fps_num": plan.fps_num, "fps_den": plan.fps_den, "sample_rate": plan.sample_rate}
        report["authorization"] = {"plan_id": authorization.plan_id, "profiles": list(authorization.profiles),
                                   "basis": authorization.basis, "fixture_scoped": True, "production_profile_verifier": False}
        QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
        app = QApplication.instance() or QApplication([sys.argv[0]])
        pump = lambda ms: (lambda loop: (QTimer.singleShot(ms, loop.quit), loop.exec()))(QEventLoop())
        hb = QTimer(); hb.setInterval(20); hb.timeout.connect(lambda: heartbeat.append(time.perf_counter_ns())); hb.start()
        window = TimelineWindow(deepcopy(project), base_dir=BASE, project_path=PROJECT_PATH, playhead_frame=0,
                                preview_width=640, width=1280, height=800, preview_pipeline="formal",
                                pcm_decode_authorization=authorization, pcm_placeholder_path=PLACEHOLDER,
                                prompt_on_close=False)
        host = window.host
        host.pcmAudioChanged.connect(lambda raw: events.append({"wall_ns": time.perf_counter_ns(), "payload": json.loads(raw)}))
        close_finished_signals = []
        host.pcmCloseFinished.connect(lambda ok: close_finished_signals.append((time.perf_counter_ns(), bool(ok))))
        t_show = time.perf_counter_ns(); window.show()
        report["window"] = {"preview_pipeline": host._preview_pipeline, "preview_encoder": host._preview_encoder,
                            "pcm_enabled": host._pcm_controller is not None, "width": window.width(), "height": window.height()}

        def wait_until(pred, label, timeout=45.0):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if pred(): return
                pump(10)
            raise TimeoutError(f"timeout waiting for {label}; pcm={host._pcm_controller.snapshot() if host else None}; playback={host._playback_state if host else None}")

        wait_until(lambda: host._preview_coordinator is not None and host._preview_coordinator.worker_available and host._preview_coordinator.has_active_session and host._formal_displayed_count >= 1, "first preview ack")
        t_ready = time.perf_counter_ns()
        report["phases"]["startup"] = {"show_to_preview_ack_ms": round((t_ready - t_show) / 1e6, 3)}

        def command(action, **extra):
            t0 = time.perf_counter_ns()
            raw = host.playbackCommand(json.dumps({"action": action, **extra}))
            return json.loads(raw), t0, time.perf_counter_ns()

        # ---- Play: real start_pcm_stream establishes a fresh S2 worker/reader/handle and ffplay ----
        t_play = time.perf_counter_ns()
        reply, call0, call1 = command("play")
        if not (reply.get("ok") and reply.get("audio_pending")):
            raise RuntimeError(f"Play did not enter PCM pending: {reply}")
        wait_until(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing" and host._pcm_controller._active is not None and host._pcm_controller._active._proc is not None, "real PCM ready and video playing", 45)
        t_playing = time.perf_counter_ns()
        feeder1 = host._pcm_controller._active; handle1 = feeder1._handle; handles.append(handle1)
        report["phases"]["play"] = {"call_ms": round((call1-call0)/1e6,3), "play_to_playing_ms": round((t_playing-t_play)/1e6,3),
                                    "command": reply, "handle": _handle_facts(handle1, feeder1)}
        # let actual audio/video run briefly, then Pause
        pump(700)
        pre_pause = _handle_facts(handle1, feeder1)
        t_pause_call_start = time.perf_counter_ns()
        reply, call0, call1 = command("pause")
        t_pause_call = time.perf_counter_ns()
        wait_until(lambda: host._pcm_controller.state == "idle" and host._pcm_controller._active is None, "Pause PCM cleanup", 30)
        t_pause_done = time.perf_counter_ns()
        report["phases"]["pause"] = {"call_ms": round((call1-call0)/1e6,3), "cleanup_after_call_ms": round((t_pause_done-t_pause_call)/1e6,3),
                                      "before": pre_pause, "after": _handle_facts(handle1, feeder1),
                                      "playback_state": host._playback_state, "timer_active": host._playback_timer.isActive()}
        pause_worker_alive = _pid_alive(pre_pause["worker_pid"])
        pause_ffplay_alive = _pid_alive(pre_pause["ffplay"]["pid"])
        report["phases"]["pause"]["pid_alive_after"] = {"worker": pause_worker_alive, "ffplay": pause_ffplay_alive}
        if not (handle1.closed and not handle1._lease.exists() and handle1._proc.poll() is not None and not pause_worker_alive and not pause_ffplay_alive and not handle1._reader_thread.is_alive() and not handle1._coord_thread.is_alive()):
            raise RuntimeError("Pause did not fully clean real PCM/ffplay resources")

        # ---- paused Seek must not create a PCM epoch ----
        reply, call0, call1 = command("seek", frame=120)
        pump(120)
        report["phases"]["paused_seek"] = {"frame": host._playhead_frame, "reply": reply, "pcm_state": host._pcm_controller.state,
                                           "pcm_active": host._pcm_controller._active is not None, "playback_state": host._playback_state,
                                           "timer_active": host._playback_timer.isActive()}
        if host._playhead_frame != 120 or host._pcm_controller._active is not None or host._playback_state != "paused":
            raise RuntimeError("paused Seek created PCM or changed paused state")

        # ---- Play from 120, then playing Seek to 60: old epoch must clean before new becomes active ----
        reply, call0, call1 = command("play")
        wait_until(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing" and host._pcm_controller._active is not None and host._pcm_controller._active._proc is not None, "second PCM epoch playing", 45)
        feeder2 = host._pcm_controller._active; handle2 = feeder2._handle; handles.append(handle2)
        report["phases"]["second_play"] = {"statement": reply, "handle": _handle_facts(handle2, feeder2), "frame_after_ready": host._playhead_frame}
        pump(500)
        reply, call0, call1 = command("seek", frame=60)
        t_seek = time.perf_counter_ns()
        report["phases"]["playing_seek"] = {"call_ms": round((call1-call0)/1e6,3), "reply": reply,
                                            "state_after_call": host._pcm_controller.state, "playback_after_call": host._playback_state}
        wait_until(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing" and host._pcm_controller.frame == 60 and host._pcm_controller._active is not None and host._pcm_controller._active._handle is not handle2, "new epoch after playing Seek", 45)
        feeder3 = host._pcm_controller._active; handle3 = feeder3._handle; handles.append(handle3)
        report["phases"]["playing_seek"]["after"] = {"frame": host._pcm_controller.frame, "handle": _handle_facts(handle3, feeder3),
                                                     "previous_handle": _handle_facts(handle2, feeder2),
                                                     "seek_to_new_playing_ms": round((time.perf_counter_ns()-t_seek)/1e6,3)}
        prev_worker2 = report["phases"]["second_play"]["handle"]["worker_pid"]
        prev_ffplay2 = report["phases"]["second_play"]["handle"]["ffplay"]["pid"]
        seek_old_alive = {"worker": _pid_alive(prev_worker2), "ffplay": _pid_alive(prev_ffplay2)}
        report["phases"]["playing_seek"]["old_pid_alive_after"] = seek_old_alive
        if not (handle2.closed and not handle2._lease.exists() and handle2._proc.poll() is not None and not seek_old_alive["worker"] and not seek_old_alive["ffplay"]):
            raise RuntimeError("playing Seek left old real resources")

        # ---- Close while real PCM is playing: call must return promptly, window stays closing until cleanup confirmed ----
        pump(400)
        before_close_facts = _handle_facts(handle3, feeder3)
        server_timing = {}
        close_server_ref = window._server
        server_thread_ref = window._server_thread
        if window._server is not None:
            _orig_shutdown = window._server.shutdown
            _orig_server_close = window._server.server_close
            def _timed_shutdown():
                _t = time.perf_counter_ns(); _orig_shutdown(); server_timing["shutdown_ms"] = round((time.perf_counter_ns()-_t)/1e6, 3)
            def _timed_server_close():
                _t = time.perf_counter_ns(); _orig_server_close(); server_timing["server_close_ms"] = round((time.perf_counter_ns()-_t)/1e6, 3)
            window._server.shutdown = _timed_shutdown
            window._server.server_close = _timed_server_close
        t_close0 = time.perf_counter_ns()
        window.close()
        t_close_call = time.perf_counter_ns()
        after_call = {"window_pcm_close_waiting": window._pcm_close_waiting,
                      "host_pcm_close_pending": host._pcm_close_pending,
                      "pcm_state": host._pcm_controller.state, "window_closed_flag": window._closed,
                      "pcm_handle_before_close": before_close_facts,
                      "pcm_handle_after_call": _handle_facts(handle3, feeder3)}
        wait_until(lambda: host._pcm_controller.state == "closed" and not host._pcm_close_pending and not window._pcm_close_waiting and window._closed, "asynchronous window Close completion", 45)
        t_close_done = time.perf_counter_ns()
        closer_ref = window._http_closer_thread
        end = time.monotonic() + 10
        while closer_ref is not None and closer_ref.is_alive() and time.monotonic() < end:
            pump(10)
        t_server_lifecycle_done = time.perf_counter_ns()
        report["phases"]["close"] = {"call_ms": round((t_close_call-t_close0)/1e6,3), "call_to_closed_ms": round((t_close_done-t_close0)/1e6,3),
                                     "after_call": after_call, "after": _handle_facts(handle3, feeder3),
                                     "window_visible": window.isVisible(), "pcm_timer_active": host._pcm_poll_timer.isActive(),
                                     "host_formal_closed": bool(host._formal_closed_info and host._formal_closed_info.get("thread_finished")),
                                     "http_closer_thread": None if closer_ref is None else closer_ref.name,
                                     "http_closer_alive_after_wait": None if closer_ref is None else closer_ref.is_alive(),
                                     "http_server_thread_alive_after_wait": None if server_thread_ref is None else server_thread_ref.is_alive(),
                                     "server_lifecycle_done_offset_ms": round((t_server_lifecycle_done-t_close0)/1e6,3)}
        report["phases"]["close"]["timeline_ms_from_close_call"] = {
            "close_call_return": round((t_close_call-t_close0)/1e6,3),
            "pcm_close_finished_signal": round((close_finished_signals[0][0]-t_close0)/1e6,3) if close_finished_signals else None,
            "closed_observed": round((t_close_done-t_close0)/1e6,3),
            "signal_to_closed_observed": round((t_close_done-close_finished_signals[0][0])/1e6,3) if close_finished_signals else None,
        }
        report["phases"]["close"]["server_timing"] = server_timing
        close_worker3 = after_call["pcm_handle_before_close"]["worker_pid"]
        close_ffplay3 = after_call["pcm_handle_before_close"]["ffplay"]["pid"]
        close_alive = {"worker": _pid_alive(close_worker3), "ffplay": _pid_alive(close_ffplay3)}
        report["phases"]["close"]["pid_alive_after"] = close_alive
        if not (handle3.closed and not handle3._lease.exists() and handle3._proc.poll() is not None and not close_alive["worker"] and not close_alive["ffplay"] and not handle3._reader_thread.is_alive() and not handle3._coord_thread.is_alive()):
            raise RuntimeError("Close did not fully clean final real PCM/ffplay resources")

        hb_gaps = [(b-a)/1e6 for a,b in zip(heartbeat, heartbeat[1:])]
        def gaps_between(a,b):
            return [(y-x)/1e6 for x,y in zip(heartbeat,heartbeat[1:]) if x>=a and y<=b]
        report["gui_heartbeat_20ms"] = {"all": _summary(hb_gaps),
            "pause_cleanup": _summary(gaps_between(t_pause_call_start, t_pause_done)),
            "close_wait": _summary(gaps_between(t_close0, t_close_done)),
            "max_gap_ms": max(hb_gaps) if hb_gaps else None,
            "scope": "GUI main-thread QTimer liveness; not proof of frame paint or display latency"}
        hb_origin = heartbeat[0]
        slowest = sorted((((b-a)/1e6, (a-hb_origin)/1e6, (b-hb_origin)/1e6) for a,b in zip(heartbeat,heartbeat[1:])), reverse=True)[:5]
        report["gui_heartbeat_20ms"]["slowest_gaps"] = [
            {"gap_ms": round(g,3), "start_offset_ms": round(a,3), "end_offset_ms": round(b,3)} for g,a,b in slowest
        ]
        report["gui_heartbeat_20ms"]["moment_markers_offset_ms"] = {
            "pause_call": round((t_pause_call_start-hb_origin)/1e6,3),
            "pause_done": round((t_pause_done-hb_origin)/1e6,3),
            "close_call": round((t_close0-hb_origin)/1e6,3),
            "close_call_return": round((t_close_call-hb_origin)/1e6,3),
            "pcm_close_finished_signal": round((close_finished_signals[0][0]-hb_origin)/1e6,3) if close_finished_signals else None,
            "close_done": round((t_close_done-hb_origin)/1e6,3),
        }
        report["checks"] = {
            "play_real_pcm_playing": report["phases"]["play"]["handle"]["state"] in ("streaming", "source_eof", "completed"),
            "pause_call_under_100ms": report["phases"]["pause"]["call_ms"] < 100,
            "pause_cleanup_confirmed": True,
            "paused_seek_no_pcm": report["phases"]["paused_seek"]["pcm_active"] is False,
            "playing_seek_created_new_epoch": report["phases"]["playing_seek"]["after"]["frame"] == 60,
            "close_call_under_250ms": report["phases"]["close"]["call_ms"] < 250,
            "close_was_async": after_call["host_pcm_close_pending"] is True and after_call["window_closed_flag"] is False,
            "close_final_resources_cleaned": True,
            "http_server_retired_off_gui": closer_ref is not None and not closer_ref.is_alive() and (server_thread_ref is None or not server_thread_ref.is_alive()),
            "all_handles_closed": all(h.closed and not h._lease.exists() for h in handles),
            "all_handles_released": all(h._proc.poll() is not None for h in handles),
            "window_heartbeat_observed": len(heartbeat) > 20,
        }
        report["all_checks_ok"] = all(report["checks"].values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-6000:]}
        report["all_checks_ok"] = False
    finally:
        if window is not None:
            try:
                if not window._closed and not window._pcm_close_waiting and window.isVisible():
                    window.close()
                if host is not None:
                    end = time.monotonic() + 30
                    while time.monotonic() < end and (getattr(window, "_pcm_close_waiting", False) or (host._pcm_controller is not None and host._pcm_controller.state not in ("closed", "idle", "failed", "cleanup_failed"))):
                        loop=QEventLoop(); QTimer.singleShot(20, loop.quit); loop.exec()
            except BaseException as exc:
                report["teardown_error"] = f"{type(exc).__name__}: {exc}"
        report["ended_utc"] = datetime.now(timezone.utc).isoformat()
        report["handles_after"] = [_handle_facts(h) for h in handles]
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"out": str(OUT), "all_checks_ok": report.get("all_checks_ok"), "failure": report.get("failure"),
                          "checks": report.get("checks"), "phases": {k: {kk: vv for kk,vv in v.items() if kk in ("call_ms","cleanup_after_call_ms","play_to_playing_ms","call_to_closed_ms","state_after_call")} for k,v in report.get("phases",{}).items()},
                          "heartbeat": report.get("gui_heartbeat_20ms")}, ensure_ascii=False, indent=2))
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
