#!/usr/bin/env python3
"""M2 real TimelineWindow PCM natural-EOF/drain, replay, and continuous-Seek probe."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import time
import traceback


ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples" / "phase12"
PROJECT_PATH = BASE / "phase12_demo.project.json"
PLACEHOLDER = ROOT / "samples" / "v1_base.mp4"
OUT = ROOT / "docs" / "evidence" / "m2_pcm_natural_result.json"

# Import pure helpers from the accepted lifecycle probe (no side effects at import).
sys.path.insert(0, str(ROOT / "scripts"))
from probe_m2_pcm_lifecycle import _handle_facts, _pid_alive, _summary  # noqa: E402


def main() -> int:
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
    from PySide6.QtCore import QEventLoop, QTimer, Qt
    from PySide6.QtWidgets import QApplication
    from mediastudio.core.project import Project
    from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
    from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization
    from mediastudio.ui.timeline_window import TimelineWindow

    report = {
        "schema": "mediastudio.m2_pcm_natural.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "scope": {
            "source_venv_real_timelinewindow": True, "installed_wheel_ui": False,
            "explicit_fixture_scoped_authorization": True, "production_profile_verifier": False,
            "real_s2_pcm_worker_handle_ffplay": True, "physical_display_or_acoustics": "not_measured",
        },
        "project": str(PROJECT_PATH), "placeholder": str(PLACEHOLDER),
        "environment": {"python": sys.executable, "platform": platform.platform(), "pid": os.getpid(),
                        "TEMP": os.environ.get("TEMP"), "TMP": os.environ.get("TMP"),
                        "MEDIASTUDIO_RUNTIME_DIR": os.environ.get("MEDIASTUDIO_RUNTIME_DIR")},
        "phases": {}, "checks": {}, "failure": None,
    }
    window = host = None
    opened = []
    epochs = []
    heartbeat = []
    try:
        project = Project.load(PROJECT_PATH, check_files=True)
        sequence = project.active_sequence
        plan = plan_audio_export(project, sequence_id=sequence.id, base_dir=BASE, check_files=True)
        if plan.mode.value != "s2_video_placeholder" or not plan.audio_graph_eligible:
            raise RuntimeError(f"expected eligible S2 video-placeholder plan, got {plan.mode.value}/{plan.reason.value}")
        authorization = AudioDecodeAuthorization(plan.plan_id, ("pcm_s16le",),
                                                  "M2 natural EOF/drain/replay/seek probe; fixture-scoped plan authorization, not production verifier")
        report["plan"] = {"mode": plan.mode.value, "reason": plan.reason.value, "plan_id": plan.plan_id,
                          "total_frames": plan.total_frames, "fps_num": plan.fps_num, "fps_den": plan.fps_den, "sample_rate": plan.sample_rate}
        report["authorization"] = {"plan_id": plan.plan_id, "fixture_scoped": True, "production_profile_verifier": False}
        QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
        app = QApplication.instance() or QApplication([sys.argv[0]])
        pump = lambda ms: (lambda loop: (QTimer.singleShot(ms, loop.quit), loop.exec()))(QEventLoop())
        hb = QTimer(); hb.setInterval(20); hb.timeout.connect(lambda: heartbeat.append(time.perf_counter_ns())); hb.start()
        window = TimelineWindow(deepcopy(project), base_dir=BASE, project_path=PROJECT_PATH, playhead_frame=0,
                                preview_width=640, width=1280, height=800, preview_pipeline="formal",
                                pcm_decode_authorization=authorization, pcm_placeholder_path=PLACEHOLDER,
                                prompt_on_close=False)
        host = window.host
        w0 = window.width(); h0 = window.height()

        # Trace every real handle created by all epochs, including epochs superseded before ready.
        original_opener = host._pcm_controller._opener
        original_new_feeder = host._pcm_controller._new_feeder
        import threading
        opened_lock = threading.Lock()
        def tracked_new_feeder(token, frame, context):
            feeder = original_new_feeder(token, frame, context)
            record = {"token": token, "frame": frame, "feeder": feeder, "handle": None,
                      "ffplay_proc": None, "ffplay_pid": None}
            epochs.append(record)
            original_ffplay_factory = feeder._ffplay_factory
            def tracked_ffplay_factory(original=original_ffplay_factory, rec=record, owner=feeder):
                proc = original()
                rec["ffplay_proc"] = proc
                rec["ffplay_pid"] = getattr(proc, "pid", None)
                rec["handle"] = owner._handle
                return proc
            feeder._ffplay_factory = tracked_ffplay_factory
            return feeder
        host._pcm_controller._new_feeder = tracked_new_feeder
        def tracked_opener(frame, context):
            result = original_opener(frame, context)
            with opened_lock:
                opened.append({"wall_ns": time.perf_counter_ns(), "frame": int(frame), "handle": result.handle})
            for rec in reversed(epochs):
                if rec["handle"] is None and rec["frame"] == int(frame):
                    rec["handle"] = result.handle
                    break
            return result
        host._pcm_controller._opener = tracked_opener
        t_show = time.perf_counter_ns(); window.show()

        def wait_until(pred, label, timeout=45.0):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if pred(): return
                pump(10)
            raise TimeoutError(f"timeout waiting for {label}; pcm={host._pcm_controller.snapshot() if host else None}; playback={host._playback_state if host else None}; frame={host._playhead_frame if host else None}")

        def command(action, **extra):
            t0 = time.perf_counter_ns()
            raw = host.playbackCommand(json.dumps({"action": action, **extra}))
            return json.loads(raw), t0, time.perf_counter_ns()

        wait_until(lambda: host._preview_coordinator is not None and host._preview_coordinator.worker_available and host._preview_coordinator.has_active_session and host._formal_displayed_count >= 1, "initial preview ack")
        report["phases"]["startup"] = {"show_to_preview_ack_ms": round((time.perf_counter_ns()-t_show)/1e6, 3)}
        report["window"] = {"preview_width": host._preview_width, "width": w0, "height": h0,
                            "pcm_enabled": host._pcm_controller is not None}

        # ---- Play through the real timeline to natural last frame/EOF ----
        reply, c0, c1 = command("play")
        t_play = time.perf_counter_ns()
        if not (reply.get("ok") and reply.get("audio_pending")):
            raise RuntimeError(f"initial Play did not start PCM pending: {reply}")
        wait_until(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing" and host._pcm_controller._active is not None and host._pcm_controller._active._proc is not None, "initial real PCM playing")
        report["phases"]["play"] = {"call_ms": round((c1-c0)/1e6,3), "play_to_playing_ms": round((time.perf_counter_ns()-t_play)/1e6,3),
                                    "reply": reply, "handle_at_ready": _handle_facts(opened[0]["handle"], host._pcm_controller._active)}
        first_handle = opened[0]["handle"]
        first_feeder = host._pcm_controller._active
        first_mpid = getattr(first_feeder._proc, "pid", None)
        first_wpid = first_handle.worker_pid
        state_log = []
        last_key = None
        t_wall0 = time.perf_counter_ns()
        video_end = None
        end = time.monotonic() + 25
        while time.monotonic() < end:
            key = (host._playback_state, host._pcm_controller.state)
            if key != last_key:
                state_log.append({"offset_ms": round((time.perf_counter_ns()-t_wall0)/1e6,3),
                                  "playback": key[0], "pcm": key[1], "frame": host._playhead_frame})
                last_key = key
            if host._playback_state == "paused" and host._playhead_frame >= plan.total_frames - 1:
                if video_end is None:
                    video_end = {"offset_ms": round((time.perf_counter_ns()-t_wall0)/1e6,3),
                                 "pcm_state": host._pcm_controller.state,
                                 "pcm_active": host._pcm_controller._active is not None,
                                 "handle": _handle_facts(first_handle, first_feeder)}
                if host._pcm_controller.state == "idle" and host._pcm_controller._active is None:
                    break
            pump(10)
        else:
            raise TimeoutError(f"natural playback/drain did not finish: playback={host._playback_state} frame={host._playhead_frame} pcm={host._pcm_controller.snapshot()} log={state_log[-8:]}")
        t_natural_done = time.perf_counter_ns()
        natural_frame_ok = host._playhead_frame == plan.total_frames - 1
        report["phases"]["natural_end"] = {"state_log": state_log, "video_end": video_end,
                                           "total_from_playing_ms": round((t_natural_done-t_play)/1e6,3),
                                           "pcm_state_end": host._pcm_controller.state,
                                           "video_state_end": host._playback_state,
                                           "frame_end": host._playhead_frame,
                                           "handle_end": _handle_facts(first_handle, first_feeder),
                                           "pid_alive_end": {"worker": _pid_alive(first_wpid), "ffplay": _pid_alive(first_mpid)}}
        first_result = first_handle.result
        if first_result is None:
            raise RuntimeError("natural playback ended without a PCM result")
        report["phases"]["natural_end"]["result_ledger"] = {
            "state": first_result.state.value, "outcome": first_result.outcome.value,
            "expected_pcm_bytes": first_result.expected_pcm_bytes, "delivered_pcm_bytes": first_result.delivered_pcm_bytes,
            "consumed_pcm_bytes": first_result.consumed_pcm_bytes, "discarded_buffer_bytes": first_result.discarded_buffer_bytes,
            "worker_exited": first_result.worker_exited, "reader_exited": first_result.reader_exited,
            "pipe_closed": first_result.pipe_closed, "lease_cleanup_ok": first_result.lease_cleanup_ok,
            "cleanup_error": first_result.cleanup_error,
        }
        if not (first_handle.closed and not first_handle._lease.exists() and _pid_alive(first_wpid) is False and _pid_alive(first_mpid) is False):
            raise RuntimeError("natural playback left real resources")
        if first_result.state.value != "completed" or first_result.delivered_pcm_bytes != first_result.expected_pcm_bytes or first_result.consumed_pcm_bytes != first_result.expected_pcm_bytes:
            raise RuntimeError("natural PCM playback did not complete exact ledger")

        # ---- Play again from the natural-end paused state; this must rewind and use a fresh epoch ----
        reply, c0, c1 = command("play")
        t_replay = time.perf_counter_ns()
        wait_until(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing" and host._pcm_controller._active is not None and host._pcm_controller._active._handle is not first_handle, "replay fresh epoch playing", 45)
        replay_feeder = host._pcm_controller._active; replay_handle = replay_feeder._handle
        report["phases"]["replay"] = {"call_ms": round((c1-c0)/1e6,3), "call_to_playing_ms": round((time.perf_counter_ns()-t_replay)/1e6,3),
                                      "reply": reply, "rewound_frame_from_reply": reply.get("playback", {}).get("frame"),
                                      "frame_observed_after_ready": host._playhead_frame,
                                      "handle": _handle_facts(replay_handle, replay_feeder),
                                      "new_handle_vs_first": replay_handle is not first_handle}

        # ---- Sequential playing Seek to30, then a rapid burst of playing Seeks ----
        seek_results = []
        reply, c0, c1 = command("seek", frame=30)
        t_s = time.perf_counter_ns()
        seek_results.append({"requested": 30, "call_ms": round((c1-c0)/1e6,3), "reply": reply, "state_after_call": host._pcm_controller.state})
        wait_until(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing" and host._pcm_controller.frame == 30 and host._pcm_controller._active is not None, "playing Seek target30", 45)
        seek_results[-1]["settle_ms"] = round((time.perf_counter_ns()-t_s)/1e6,3)
        seek_results[-1]["settled_handle"] = _handle_facts(host._pcm_controller._active._handle, host._pcm_controller._active)
        for target in (90, 150, 180):
            reply, c0, c1 = command("seek", frame=target)
            seek_results.append({"requested": target, "call_ms": round((c1-c0)/1e6,3), "reply": reply,
                                 "state_after_call": host._pcm_controller.state, "frame_after_call": host._playhead_frame})
            pump(25)  # intentionally issue next Seek during switching/starting
        t_last_seek = time.perf_counter_ns()
        wait_until(lambda: host._playback_state == "playing" and host._pcm_controller.state == "playing" and host._pcm_controller.frame == 180 and host._pcm_controller._active is not None, "rapid Seek burst settles at180", 45)
        final_feeder = host._pcm_controller._active; final_handle = final_feeder._handle
        report["phases"]["continuous_seek"] = {"requests": seek_results,
                                               "final_frame": host._pcm_controller.frame,
                                               "final_token": host._pcm_controller.token,
                                               "final_handle": _handle_facts(final_handle, final_feeder),
                                               "burst_to_final_playing_ms": round((time.perf_counter_ns()-t_last_seek)/1e6,3),
                                               "handles_created": len(opened), "opened_frames": [o["frame"] for o in opened]}
        final_wpid = final_handle.worker_pid; final_mpid = getattr(final_feeder._proc, "pid", None)
        # Every older opened handle must already be closed and have no live process/lease.
        older = [o["handle"] for o in opened if o["handle"] is not final_handle]
        older_bad = [{"worker_pid": h.worker_pid, "closed": h.closed, "lease_exists": h._lease.exists(),
                      "worker_poll": None if h._proc is None else h._proc.poll(),
                      "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive()}
                     for h in older if not (h.closed and not h._lease.exists() and h._proc is not None and h._proc.poll() is not None and not h._reader_thread.is_alive() and not h._coord_thread.is_alive())]
        report["phases"]["continuous_seek"]["older_unclean"] = older_bad
        if older_bad:
            raise RuntimeError(f"older Seek epochs left resources: {older_bad}")
        if final_handle is replay_handle:
            raise RuntimeError("continuous Seek did not create a new PCM epoch")

        epoch_evidence = []
        for rec in epochs:
            handle = rec["handle"]
            proc = rec["ffplay_proc"]
            pid = rec["ffplay_pid"]
            epoch_evidence.append({
                "token": rec["token"], "frame": rec["frame"],
                "worker_pid": None if handle is None else handle.worker_pid,
                "ffplay_pid": pid,
                "ffplay_process_poll": None if proc is None else proc.poll(),
                "ffplay_pid_alive_now": _pid_alive(pid),
                "handle_closed": None if handle is None else bool(handle.closed),
                "handle_lease_exists": None if handle is None else handle._lease.exists(),
                "handle_worker_poll": None if handle is None or handle._proc is None else handle._proc.poll(),
                "handle_reader_alive": None if handle is None else handle._reader_thread.is_alive(),
                "handle_coord_alive": None if handle is None else handle._coord_thread.is_alive(),
            })
        report["epochs_before_close"] = epoch_evidence

        # ---- Close while the last Seek epoch is playing; all opened epochs must finish cleanly ----
        t_close0 = time.perf_counter_ns(); window.close(); t_close_call = time.perf_counter_ns()
        wait_until(lambda: host._pcm_controller.state == "closed" and host._pcm_controller._active is None and window._closed and not window._pcm_close_waiting, "final async Close", 45)
        closer = window._http_closer_thread
        end = time.monotonic() + 10
        while closer is not None and closer.is_alive() and time.monotonic() < end: pump(10)
        t_closed = time.perf_counter_ns()
        report["phases"]["close"] = {"call_ms": round((t_close_call-t_close0)/1e6,3),
                                     "call_to_closed_ms": round((t_closed-t_close0)/1e6,3),
                                     "http_closer_done": closer is not None and not closer.is_alive(),
                                     "handles_average_after": _handle_facts(final_handle, final_feeder)}
        final_epoch_evidence = []
        final_epoch_live = []
        for rec in epochs:
            proc = rec["ffplay_proc"]; pid = rec["ffplay_pid"]
            handle = rec["handle"]
            final_epoch_evidence.append({"token": rec["token"], "frame": rec["frame"],
                "ffplay_started": proc is not None, "ffplay_pid": pid,
                "ffplay_process_poll": None if proc is None else proc.poll(),
                "ffplay_pid_alive": _pid_alive(pid),
                "worker_pid": None if handle is None else handle.worker_pid,
                "handle_closed": None if handle is None else bool(handle.closed),
                "handle_lease_exists": None if handle is None else handle._lease.exists(),
                "handle_worker_poll": None if handle is None or handle._proc is None else handle._proc.poll(),
                "handle_reader_alive": None if handle is None else handle._reader_thread.is_alive(),
                "handle_coord_alive": None if handle is None else handle._coord_thread.is_alive()})
            if proc is not None and proc.poll() is None:
                final_epoch_live.append({"token": rec["token"], "frame": rec["frame"], "ffplay_pid": pid, "reason": "popen.poll is None"})
            if _pid_alive(pid):
                final_epoch_live.append({"token": rec["token"], "frame": rec["frame"], "ffplay_pid": pid, "reason": "PID still alive"})
        report["final_epoch_ffplay_live"] = final_epoch_live
        report["epochs"] = final_epoch_evidence
        hb_gaps = [(b-a)/1e6 for a,b in zip(heartbeat, heartbeat[1:])]
        report["gui_heartbeat_20ms"] = {"all": _summary(hb_gaps), "close_call_window": _summary([(y-x)/1e6 for x,y in zip(heartbeat,heartbeat[1:]) if x>=t_close0 and y<=t_closed])}
        report["checks"] = {
            "natural_reached_last_frame": natural_frame_ok,
            "natural_completed_exact_audio": first_result.state.value == "completed" and first_result.expected_pcm_bytes == first_result.delivered_pcm_bytes == first_result.consumed_pcm_bytes,
            "natural_handle_cleaned": first_handle.closed and not first_handle._lease.exists(),
            "natural_worker_ffplay_gone": not _pid_alive(first_wpid) and not _pid_alive(first_mpid),
            "replay_used_fresh_handle": replay_handle is not first_handle and report["phases"]["replay"]["rewound_frame_from_reply"] == 0,
            "sequential_seek_reached30": any(s.get("settled_handle") is not None and s["requested"] == 30 for s in seek_results),
            "rapid_seek_converged180": host._pcm_controller.frame == 180 and final_handle is not replay_handle and final_handle is not first_handle,
            "older_handles_all_cleaned": not older_bad,
            "final_close_clean": final_handle.closed and not final_handle._lease.exists() and not _pid_alive(final_wpid) and not _pid_alive(final_mpid),
            "all_opened_handles_closed": all(o["handle"].closed and not o["handle"]._lease.exists() for o in opened),
            "all_epoch_ffplay_pids_recorded": len(epochs) > 0 and all(r["ffplay_pid"] is not None and r["ffplay_process_poll"] is not None for r in final_epoch_evidence if r["ffplay_started"]),
            "all_epoch_ffplay_exited": not final_epoch_live and all(not r["ffplay_pid_alive"] for r in final_epoch_evidence if r["ffplay_started"]),
            "epochs_without_ffplay_handles_cleaned": all(r["handle_closed"] is True and r["handle_lease_exists"] is False and r["handle_worker_poll"] is not None and not r["handle_reader_alive"] and not r["handle_coord_alive"] for r in final_epoch_evidence if not r["ffplay_started"] and r["worker_pid"] is not None),
            "epoch_count_matches_opened_handles": len(epochs) == len(opened),
            "heartbeat_observed": len(heartbeat) > 20 and len(hb_gaps) > 0,
        }
        report["all_checks_ok"] = all(report["checks"].values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-7000:]}
        report["all_checks_ok"] = False
    finally:
        if window is not None:
            try:
                if not window._closed and window.isVisible():
                    window.close()
                end = time.monotonic()+20
                while time.monotonic()<end and (getattr(window,"_pcm_close_waiting",False) or (host is not None and host._pcm_controller is not None and host._pcm_controller.state not in ("closed","idle","failed","cleanup_failed"))):
                    loop=QEventLoop(); QTimer.singleShot(20, loop.quit); loop.exec()
            except BaseException as exc:
                report["teardown_error"] = f"{type(exc).__name__}: {exc}"
        report["ended_utc"] = datetime.now(timezone.utc).isoformat()
        report["opened_after"] = [_handle_facts(o["handle"]) for o in opened]
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"out": str(OUT), "all_checks_ok": report.get("all_checks_ok"), "failure": report.get("failure"),
                          "checks": report.get("checks"),
                          "natural_end": {k:v for k,v in report.get("phases",{}).get("natural_end",{}).items() if k not in ("state_log","handle_end")},
                          "replay": report.get("phases",{}).get("replay",{}).get("call_to_playing_ms"),
                          "continuous_seek": {k:v for k,v in report.get("phases",{}).get("continuous_seek",{}).items() if k not in ("requests",)},
                          "close": report.get("phases",{}).get("close"), "heartbeat": report.get("gui_heartbeat_20ms")}, ensure_ascii=False, indent=2))
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
