#!/usr/bin/env python3
"""Phase 1.8.2 Step 3 — isolated real window worker preview experiment vs Phase 1.8.1 baseline."""
from __future__ import annotations
import argparse
from collections import Counter
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.experiments.preview_window import PreviewExperimentWindow
from benchmark_phase181 import make_long_project

SCRATCH = ROOT / ".cache/phase182_step3"; SCRATCH.mkdir(parents=True, exist_ok=True)
PREVIEW_WIDTH = 640; FPS = 30


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def summary(values: list[float], digits: int = 3) -> dict:
    if not values: return {"count": 0, "min": None, "mean": None, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(values)
    def percentile(p: float) -> float:
        return ordered[min(len(ordered)-1, max(0, int(round((len(ordered)-1)*p))))]
    return {"count": len(values), "min": round(min(values), digits), "mean": round(statistics.mean(values), digits), "p50": round(percentile(.5), digits), "p95": round(percentile(.95), digits), "p99": round(percentile(.99), digits), "max": round(max(values), digits)}


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


def rss_bytes() -> dict:
    counters = PROCESS_MEMORY_COUNTERS(); counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
    function = ctypes.windll.kernel32.K32GetProcessMemoryInfo
    function.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
    function.restype = wintypes.BOOL
    ok = function(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
    if not ok:
        raise OSError("K32GetProcessMemoryInfo failed")
    return {"working_set_mb": round(counters.WorkingSetSize / 1048576, 2), "peak_working_set_mb": round(counters.PeakWorkingSetSize / 1048576, 2)}


def run_experiment(project_path: Path, total_frames: int, seconds: float, quick: bool) -> dict:
    log(f"Experiment real window: {seconds:.0f}s / {total_frames} frames / preview {PREVIEW_WIDTH}px")
    project = Project.load(project_path, check_files=True)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    show_started = time.perf_counter()
    w = PreviewExperimentWindow(project, base_dir=project_path.parent, preview_width=PREVIEW_WIDTH, width=1280, height=780); w.show(); host = w.host
    def dom() -> dict:
        loop = QEventLoop(); out = {}
        def done(value): out["v"] = value; loop.quit()
        w.view.page().runJavaScript("JSON.stringify(document.querySelector('.experiment-root')?.dataset||{})", done)
        QTimer.singleShot(2500, loop.quit); loop.exec()
        try: return json.loads(out.get("v") or "{}")
        except Exception: return {}
    end = time.monotonic() + 35
    while time.monotonic() < end and not (host._client_ready and host._worker_ready and dom().get("uiReady") == "true"):
        pump(60)
    if host._worker_error or not host._client_ready or not host._worker_ready:
        raise AssertionError(f"experiment window not ready: client={host._client_ready} worker={host._worker_ready} err={host._worker_error}")
    ready_elapsed = time.perf_counter() - show_started
    pump(700)  # warm up Chromium composite; not charged to playback
    heartbeat: list[float] = []; samples: list[dict] = []
    hb = QTimer(); hb.setInterval(20); hb.timeout.connect(lambda: heartbeat.append(time.perf_counter())); hb.start()
    cpu0 = time.process_time(); rss0 = rss_bytes(); t0 = time.perf_counter()
    def sample() -> None:
        now = time.perf_counter()
        samples.append({"t": now - t0, "cpu_s": time.process_time() - cpu0, **rss_bytes(), "frame": host._frame})
    timer_sample = QTimer(); timer_sample.setInterval(250); timer_sample.timeout.connect(sample); timer_sample.start()
    response = host.play(); assert response["ok"], response
    timeout = max(20, seconds + 30); end_wait = time.monotonic() + timeout
    final_displayed = False
    while time.monotonic() < end_wait:
        if host._state == "paused" and host._frame == total_frames - 1 and host.scheduler.pause_settled:
            final_displayed = any(record.get("frame") == total_frames - 1 and "react_displayed_at" in record for record in host._records.values())
            if final_displayed: break
        pump(80)
    end_time = time.perf_counter(); sample(); hb.stop(); timer_sample.stop()
    if not final_displayed: raise AssertionError(f"experiment did not settle/display last frame: state={host._state} frame={host._frame} pause={host.scheduler.pause_settled} dom={dom()}")
    dom_final = dom()
    screenshot_path = None
    if not quick:
        screenshot_path = ROOT / "docs/evidence/phase182_experiment_window.png"
        if not w.grab().save(str(screenshot_path), "PNG"): raise AssertionError("experiment screenshot failed")
    snapshot = host.snapshot(); records = snapshot["records"]
    displayed = sorted([r for r in records if "react_displayed_at" in r], key=lambda r: r["react_displayed_at"])
    accepted = sorted([r for r in records if "accepted_at" in r], key=lambda r: r["accepted_at"])
    rejections = list(snapshot["scheduler"]["rejections"]); react_rejected = list(snapshot["react_rejected"])
    def col(rows: list[dict], fn) -> list[float]:
        return [float(fn(r)) for r in rows]
    lat = {
        "request_to_dispatch_ms": summary(col(displayed, lambda r: (r["dispatched_at"] - r["requested_at"]) * 1000)),
        "dispatch_to_main_accept_ms": summary(col(displayed, lambda r: (r["accepted_at"] - r["dispatched_at"]) * 1000)),
        "worker_render_ms": summary(col(displayed, lambda r: r["render_ms"])),
        "worker_encode_ms": summary(col(displayed, lambda r: r["encode_ms"])),
        "main_accept_to_emit_inclusive_ms": summary(col(displayed, lambda r: (r["emitted_at"] - r["accepted_at"]) * 1000)),
        "emit_to_react_receive_inclusive_callback_ms": summary(col(displayed, lambda r: (r["react_received_at"] - r["emitted_at"]) * 1000)),
        "react_receive_to_display_callback_ms": summary(col(displayed, lambda r: (r["react_displayed_at"] - r["react_received_at"]) * 1000)),
        "request_to_react_display_callback_ms": summary(col(displayed, lambda r: (r["react_displayed_at"] - r["requested_at"]) * 1000)),
        "request_to_main_accept_ms": summary(col(displayed, lambda r: (r["accepted_at"] - r["requested_at"]) * 1000)),
        "display_lag_clock_frames": summary(col(displayed, lambda r: r.get("clock_frame_at_display", 0) - r.get("frame", 0)), 2),
    }
    heartbeat_play = [t for t in heartbeat if t0 <= t <= end_time]
    hb_gaps = [(b - a) * 1000 for a, b in zip(heartbeat_play, heartbeat_play[1:])]
    wall = end_time - t0; cpu_delta = time.process_time() - cpu0; peak_rss = max([rss0["peak_working_set_mb"]] + [s["peak_working_set_mb"] for s in samples])
    sample_frames = [s["frame"] for s in samples]
    result = {
        "profile": {"sequence_width": 1920, "sequence_height": 1080, "fps": 30, "preview_width": PREVIEW_WIDTH, "preview_payload": {"width": records[-1].get("width"), "height": records[-1].get("height")}, "tracks": 2, "clips_total": 2 * ((total_frames + 239)//240)},
        "window_ready_seconds_including_first_webengine_render": round(ready_elapsed, 3),
        "playback": {"expected_seconds": round((total_frames - 1) / FPS, 3), "wall_seconds_request_to_final_react_display": round(wall, 3), "wall_minus_expected_ms": round((wall - (total_frames - 1) / FPS) * 1000, 2), "final_frame": host._frame, "final_dom": dom_final, "react_displayed_count": len(displayed), "main_accepted_count": len(accepted), "effective_react_displayed_fps": round((len(displayed)-1) / (displayed[-1]["react_displayed_at"] - displayed[0]["react_displayed_at"]), 3) if len(displayed)>1 else None, "main_accepted_per_second": round(len(accepted) / wall, 3), "displayed_interval_ms": summary([(b["react_displayed_at"] - a["react_displayed_at"]) * 1000 for a, b in zip(displayed, displayed[1:])]), "displayed_clock_lag_frames": summary(col(displayed, lambda r: r.get("clock_frame_at_display", 0) - r.get("frame", 0)), 2)},
        "gui_heartbeat_20ms_qtimer": {"ticks": len(heartbeat_play), "interval_ms": summary(hb_gaps)},
        "latency": lat,
        "scheduler": {"counters": snapshot["scheduler"]["counters"], "max_in_flight_observed": snapshot["scheduler"]["max_in_flight_observed"], "max_pending_latest_observed": snapshot["scheduler"]["max_pending_latest_observed"], "main_rejections": dict(Counter(r["reason"] for r in rejections)), "main_rejections_count": len(rejections), "react_rejections": dict(Counter(r["reason"] for r in react_rejected)), "react_rejections_count": len(react_rejected), "react_duplicate_receives": len(snapshot["react_duplicate_receives"]), "accepted_but_not_react_displayed": len(accepted) - len(displayed)},
        "resources": {"process_cpu_seconds_delta": round(cpu_delta, 3), "process_cpu_utilization_percent": round(cpu_delta / wall * 100, 1), "rss_start": rss0, "rss_peak_working_set_mb": peak_rss, "rss_samples_max_working_set_mb": max(s["working_set_mb"] for s in samples), "rss_samples": samples[::max(1, len(samples)//8)] if len(samples)>0 else [], "scope": "Host Python process only (main Qt thread + worker QThread); excludes QtWebEngine renderer/GPU child process and any ffplay. time.process_time includes all threads in this process."},
        "lifecycle": {"worker_info": host._worker_info, "main_thread_id": host.main_thread_id, "screenshot": str(screenshot_path.relative_to(ROOT)).replace("\\", "/") if screenshot_path else None},
    }
    w.close(); pump(350)
    closed = host.worker._worker.closed_info or {}
    result["lifecycle"].update({"host_closed": host._closed, "session_closed": closed.get("session_closed"), "same_thread_as_create": closed.get("same_thread_as_create"), "worker_thread_finished": host.worker._thread.isFinished(), "worker_thread_running": host.worker._thread.isRunning(), "scheduler_closed": host.scheduler.closed, "final_main_inflight": host.scheduler.in_flight is not None, "final_pending": host.scheduler.pending_latest is not None, "close_ms": closed.get("close_ms")})
    log(f"Experiment done wall={wall:.3f}s displayed={len(displayed)} fps={result['playback']['effective_react_displayed_fps']} heartbeat p95={result['gui_heartbeat_20ms_qtimer']['interval_ms']['p95']} max={result['gui_heartbeat_20ms_qtimer']['interval_ms']['max']} latency_p95={lat['request_to_react_display_callback_ms']['p95']}")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--quick", action="store_true"); parser.add_argument("--seconds", type=int, default=0); args = parser.parse_args()
    quick = args.quick; seconds = args.seconds or (15 if quick else 300); frames = seconds * FPS
    if quick:
        path = SCRATCH / "quick.project.json"; make_long_project(frames, path); out = SCRATCH / "quick_result.json"
    else:
        path = ROOT / ".cache/phase181/projects/bench_300s.project.json"
        if not path.exists(): make_long_project(frames, path)
        out = ROOT / "docs/evidence/phase182_window_ab.json"
    result = run_experiment(path, frames, seconds, quick)
    if not quick:
        baseline_path = ROOT / "docs/evidence/phase181_benchmark.json"; baseline = json.loads(baseline_path.read_text(encoding="utf-8"))["continuous_playback"]
        result["baseline_phase181"] = {"source": "docs/evidence/phase181_benchmark.json", "profile": baseline["profile"], "effective_preview_fps": baseline["video_clock"]["effective_fps"], "preview_signals": baseline["video_clock"]["preview_signals"], "expected_signals": baseline["video_clock"]["expected_signals"], "preview_interval_ms": baseline["video_clock"]["interval_ms"], "gui_heartbeat_interval_ms": baseline["gui_heartbeat"]["interval_ms"], "gui_heartbeat_ticks": baseline["gui_heartbeat"]["ticks"], "nominal_av_skew": {k: v for k, v in baseline["nominal_av_schedule"].items() if k not in ("samples", "model")}, "wall_seconds_from_video_start": baseline["natural_end"]["wall_seconds_from_video_start"], "wall_minus_expected_ms": baseline["natural_end"]["wall_minus_expected_ms"], "note": "Phase181 baseline is production main-thread sync preview with ffplay audio path unchanged; stored same-machine run. It lacks process CPU/RSS instrumentation."}
        result["comparison"] = {
            "effective_preview_fps": {"baseline": baseline["video_clock"]["effective_fps"], "experiment_react_displayed": result["playback"]["effective_react_displayed_fps"]},
            "gui_heartbeat_p95_ms": {"baseline": baseline["gui_heartbeat"]["interval_ms"]["p95"], "experiment": result["gui_heartbeat_20ms_qtimer"]["interval_ms"]["p95"]},
            "gui_heartbeat_max_ms": {"baseline": baseline["gui_heartbeat"]["interval_ms"]["max"], "experiment": result["gui_heartbeat_20ms_qtimer"]["interval_ms"]["max"]},
            "preview_updates": {"baseline_signals": baseline["video_clock"]["preview_signals"], "baseline_expected": baseline["video_clock"]["expected_signals"], "experiment_react_displayed": result["playback"]["react_displayed_count"], "experiment_main_accepted": result["playback"]["main_accepted_count"]},
            "cpu_rss": {"experiment_host_process_only": result["resources"], "baseline": "not instrumented in phase181 report; no direct numerical CPU/RSS comparison claimed"},
        }
        result["scope"] = {"schema": "mediastudio.phase182.window-ab.v1", "status": "complete", "experiment_path": "independent Qt window + experiment React page + QThread MLT worker + PreviewSchedulerSpike; real WebChannel PNG data URL format unchanged", "not_changed": ["production TimelineHost playback", "production TimelineWindow/App/React", "PNG/base64 transport", "audio monitor/ffplay/PCM preparation 1.8.3"], "limitations": ["Experiment window has no audio playback/monitor (production baseline included warm audio monitor path); comparison isolates preview experiment but baseline carries audio poll/ffplay overhead.", "CPU/RSS are host Python process only; excludes QtWebEngine renderer/GPU child processes.", "React display callback is taken in requestAnimationFrame after img.onload/decode/state update; not a photodiode/physical monitor measurement.", "Phase181 baseline is stored same-machine result, not rerun concurrently.", "Quick mode not written to final docs evidence."]}
    out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"COMPLETE {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
