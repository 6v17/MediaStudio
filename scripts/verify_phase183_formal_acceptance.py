#!/usr/bin/env python3
"""Phase 1.8.3-C: production TimelineWindow + React formal pipeline acceptance."""
from __future__ import annotations
import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow


class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


def rss_mb() -> float:
    c = PMC(); c.cb = ctypes.sizeof(PMC); fn = ctypes.windll.kernel32.K32GetProcessMemoryInfo
    fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]; fn.restype = wintypes.BOOL
    if not fn(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(c), c.cb): raise OSError("K32GetProcessMemoryInfo failed")
    return round(c.WorkingSetSize / 1048576, 2)


def pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def summary(values: list[float]) -> dict:
    if not values: return {"count": 0, "mean": None, "p50": None, "p95": None, "p99": None, "max": None, "min": None}
    ordered = sorted(values)
    def pc(p): return ordered[min(len(ordered)-1, max(0, int(round((len(ordered)-1)*p))))]
    return {"count": len(values), "min": round(min(values), 3), "mean": round(statistics.mean(values), 3), "p50": round(pc(.5), 3), "p95": round(pc(.95), 3), "p99": round(pc(.99), 3), "max": round(max(values), 3)}


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--quick", action="store_true"); args = parser.parse_args()
    quick = args.quick
    project_path = ROOT / (".cache/phase181/projects/bench_12s.project.json" if quick else ".cache/phase181/projects/bench_300s.project.json")
    if not project_path.is_file(): raise FileNotFoundError(project_path)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    project = Project.load(project_path, check_files=True)
    w = TimelineWindow(project, base_dir=project_path.parent, project_path=project_path, playhead_frame=0, preview_width=640, width=1440, height=900); h = w.host
    changed: list[tuple[float, dict]] = []; displayed: list[dict] = []; playback: list[dict] = []; desktop_state: dict = {}
    def on_changed(raw):
        frame = json.loads(raw)
        # Measurement must not retain ~9000 PNG/base64 payloads in Python: only
        # metadata is needed for latency/worker stats. Dropping data_url keeps
        # acceptance RSS representative of the product rather than the harness.
        frame.pop("data_url", None)
        changed.append((time.perf_counter(), frame))
    def on_displayed(raw):
        displayed.append(json.loads(raw))
    h.previewChanged.connect(on_changed); h.previewDisplayed.connect(on_displayed); h.playbackChanged.connect(lambda raw: playback.append(json.loads(raw)))
    heartbeat: list[float] = []; samples: list[dict] = []
    hb = QTimer(); hb.setInterval(20); hb.timeout.connect(lambda: heartbeat.append(time.perf_counter()))
    try:
        w.show(); started = time.perf_counter()
        # Wait for the real React app, first formal ticket and rAF display acknowledgement.
        end = time.monotonic() + 40
        while time.monotonic() < end and not (h._preview_coordinator.worker_available and h._formal_displayed_count >= 1 and h._formal_last_displayed):
            pump(25)
        if h._formal_displayed_count < 1: raise AssertionError(f"production React did not display initial formal frame: {h.getPreviewPipelineState()}")
        ready_seconds = time.perf_counter() - started
        pipeline = json.loads(h.getPreviewPipelineState())
        assert pipeline["pipeline"] == "formal" and pipeline["preview_encoder"] == "fast_zlib", pipeline
        pump(500)
        hb.start()
        play_requested = time.perf_counter()
        play_response = json.loads(h.playbackCommand(json.dumps({"action": "play"})))
        if not play_response.get("ok"): raise AssertionError(f"play failed: {play_response}")
        end_wait = time.monotonic() + 150
        while time.monotonic() < end_wait and h._playback_state != "playing": pump(10)
        if h._playback_state != "playing": raise AssertionError(f"audio preparation did not yield playing: {h.getAudioMonitorStatus()}")
        t0 = h._playback_started_at or time.perf_counter(); audio_wait = t0 - play_requested
        cpu0 = time.process_time(); rss0 = rss_mb(); total = project.get_sequence(h._sequence_id).duration_frames; last = total - 1
        def sample():
            now = time.perf_counter(); samples.append({"t": round(now - t0, 3), "working_set_mb": rss_mb(), "cpu_s": round(time.process_time() - cpu0, 3), "frame": h._playhead_frame})
        timer_sample = QTimer(); timer_sample.setInterval(250); timer_sample.timeout.connect(sample); timer_sample.start()
        end_play = time.monotonic() + (total / 30.0) + 45
        final_ack = False
        while time.monotonic() < end_play:
            if h._playback_state == "paused" and h._playhead_frame == last:
                final_ack = any(a.get("ticket", {}).get("frame") == last and a.get("ticket", {}).get("epoch") == h._preview_coordinator.epoch for a in displayed)
                if final_ack: break
            pump(15)
        end_time = time.perf_counter(); cpu_end = time.process_time(); sample(); hb.stop(); timer_sample.stop()
        if not final_ack: raise AssertionError(f"natural end/final React display missing: state={h._playback_state} frame={h._playhead_frame} last_ack={h._formal_last_displayed}")
        pump(350)
        # Snapshot DOM acceptance attrs once; display count comes from real rAF acks.
        loop = QEventLoop(); dom_out = {}
        def done(v): dom_out["v"] = v; loop.quit()
        w.view.page().runJavaScript("JSON.stringify(document.querySelector('.app-shell')?.dataset||{})", done); QTimer.singleShot(3000, loop.quit); loop.exec()
        desktop_state = json.loads(dom_out.get("v") or "{}")
        pub = [(ts, f) for ts, f in changed if ts >= t0]
        acks = [a for a in displayed if a.get("host_ack_at", 0) >= t0]
        emit_at = {f.get("ticket", {}).get("job_id"): ts for ts, f in pub if f.get("ticket")}
        ack_times = [a["host_ack_at"] for a in acks]
        fps = (len(acks)-1) / (ack_times[-1]-ack_times[0]) if len(acks) > 1 else None
        lat = [(a["host_ack_at"] - a["ticket"]["requested_at"]) * 1000 for a in acks if a["ticket"].get("requested_at", 0) > 0]
        emit_lat = [(a["host_ack_at"] - emit_at[a["ticket"]["job_id"]]) * 1000 for a in acks if a["ticket"]["job_id"] in emit_at]
        ack_gaps = [(b-a)*1000 for a,b in zip(ack_times, ack_times[1:])]
        hb_play = [t for t in heartbeat if t0 <= t <= end_time]
        hb_gaps = [(b-a)*1000 for a,b in zip(hb_play, hb_play[1:])]
        wall = end_time - t0; expected = last / 30.0; cpu_delta = cpu_end - cpu0
        latency = summary(lat); heartbeat_s = summary(hb_gaps); ack_gap_s = summary(ack_gaps)
        lag = [float(a.get("clock_lag_frames", 0)) for a in acks]
        lag_s = summary(lag)
        frame_metrics = {"worker_render_ms": summary([float(f.get("render_ms", 0)) for _, f in pub]), "worker_png_encode_ms": summary([float(f.get("png_encode_ms", 0)) for _, f in pub]), "worker_base64_ms": summary([float(f.get("base64_ms", 0)) for _, f in pub]), "worker_total_ms": summary([float(f.get("worker_total_ms", 0)) for _, f in pub])}
        gates = {
            "effective_display_fps_ge_29": fps is not None and fps >= 29.0,
            "heartbeat_p95_le_25ms": heartbeat_s["p95"] is not None and heartbeat_s["p95"] <= 25.0,
            "heartbeat_max_le_50ms": heartbeat_s["max"] is not None and heartbeat_s["max"] <= 50.0,
            "request_to_React_ack_mean_le_40ms": latency["mean"] is not None and latency["mean"] <= 40.0,
            "request_to_React_ack_p95_le_50ms": latency["p95"] is not None and latency["p95"] <= 50.0,
            "clock_lag_p95_le_2frames": lag_s["p95"] is not None and lag_s["p95"] <= 2.0,
            "clock_lag_max_le_4frames": lag_s["max"] is not None and lag_s["max"] <= 4.0,
            "React_rejected_zero": int(desktop_state.get("previewRejected", "0") or 0) == 0,
            "natural_end_last_frame_displayed": bool(final_ack and h._playhead_frame == last and h._playback_state == "paused"),
        }
        screenshot = None
        if not quick:
            screenshot = ROOT / "docs/evidence/phase183_formal_acceptance.png"
            if not w.grab().save(str(screenshot), "PNG"): raise AssertionError("acceptance screenshot failed")
        report = {
            "schema": "mediastudio.phase183.formal-acceptance.v1", "quick": quick, "status": "quick_preflight" if quick else "complete",
            "profile": {"project": project_path.name, "width": 1280, "height": 720, "fps": 30, "total_frames": total, "preview_width": 640, "encoder": "fast_zlib", "sequence_tracks": len(project.get_sequence(h._sequence_id).tracks)},
            "pipeline": pipeline, "window_ready_and_initial_display_s": round(ready_seconds, 3), "audio_wait_before_video_start_s": round(audio_wait, 3), "audio_status_at_end": h.getAudioMonitorStatus(),
            "playback": {"wall_seconds": round(wall, 3), "expected_last_frame_seconds": round(expected, 3), "wall_minus_expected_ms": round((wall-expected)*1000, 2), "final_frame": h._playhead_frame, "final_state": h._playback_state, "previewChanged_notifications": len(pub), "React_displayed_acks": len(acks), "effective_React_display_fps": round(fps, 3) if fps is not None else None, "ack_interval_ms": ack_gap_s, "clock_lag_frames": lag_s, "dom_state": desktop_state},
            "gui_heartbeat_20ms": {"ticks": len(hb_play), "interval_ms": heartbeat_s}, "latency": {"request_to_React_display_ack_ms": latency, "Host_emit_to_React_display_ack_ms": summary(emit_lat)},
            "worker_metrics_from_emitted_frames": frame_metrics, "resources_host_only": {"cpu_seconds": round(cpu_delta, 3), "cpu_percent_one_core": round(cpu_delta/wall*100, 1), "rss_start_mb": rss0, "rss_peak_sampled_mb": max([rss0]+[s["working_set_mb"] for s in samples]), "rss_end_mb": samples[-1]["working_set_mb"], "scope": "Host Python process main+worker; excludes QtWebEngine renderer/GPU children and ffplay process", "samples": samples[::max(1, len(samples)//10)]},
            "gates_proposed": gates, "all_proposed_gates_pass": all(gates.values()), "proposed_thresholds": {"fps_ge": 29.0, "heartbeat_p95_le": 25.0, "heartbeat_max_le": 50.0, "latency_mean_le": 40.0, "latency_p95_le": 50.0, "lag_p95_le_frames": 2.0, "lag_max_le_frames": 4.0},
            "limitations": ["Warm existing PCM cache used; cold 5-minute PCM first-play wait is separate and not fixed.", "React display ack is rAF after image.onload/state commit, not physical monitor/photodiode latency.", "Host CPU/RSS excludes QtWebEngine renderer/GPU and ffplay OS process.", "Proposed thresholds are acceptance targets; quick run is not final acceptance."],
        }
        if screenshot: report["screenshot"] = str(screenshot.relative_to(ROOT)).replace("\\", "/")
        w.close(); pump(350)
        info = h._formal_closed_info or {}; report["cleanup"] = {"thread_finished": info.get("thread_finished"), "thread_running": info.get("thread_running_after_wait"), "sessions_created": info.get("sessions_created"), "sessions_closed": info.get("sessions_closed"), "live_sessions": info.get("live_sessions"), "max_live_sessions": info.get("max_live_sessions"), "same_thread_as_create": info.get("same_thread_as_create"), "rss_after_close_mb": rss_mb(), "host_session_is_none": h._session is None}
        out = ROOT / (".cache/phase183_formal_acceptance_quick.json" if quick else "docs/evidence/phase183_formal_acceptance.json")
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"fps": report["playback"]["effective_React_display_fps"], "acks": len(acks), "changed": len(pub), "wall": wall, "heartbeat": heartbeat_s, "latency": latency, "lag": lag_s, "cpu_percent": report["resources_host_only"]["cpu_percent_one_core"], "rss_peak": report["resources_host_only"]["rss_peak_sampled_mb"], "gates": gates, "all_pass": report["all_proposed_gates_pass"], "out": str(out)}, ensure_ascii=False, indent=2))
        return 0
    finally:
        if w is not None and not w._closed:
            w.close(); pump(250)


if __name__ == "__main__":
    raise SystemExit(main())
