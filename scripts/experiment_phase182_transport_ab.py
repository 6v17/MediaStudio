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


def run_experiment(project_path: Path, total_frames: int, seconds: float, quick: bool, mode: str) -> dict:
    log(f"Step4 experiment mode={mode}: {seconds:.0f}s / {total_frames} frames / preview {PREVIEW_WIDTH}px")
    project = Project.load(project_path, check_files=True)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    show_started = time.perf_counter()
    w = PreviewExperimentWindow(project, base_dir=project_path.parent, preview_width=PREVIEW_WIDTH, transport_mode=mode, width=1280, height=780); w.show(); host = w.host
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
    end_time = time.perf_counter(); cpu_at_end = time.process_time(); sample(); hb.stop(); timer_sample.stop()
    pump(450)  # let diagnostic pixel-hash callbacks arrive after final display; not charged to playback wall/CPU snapshot readings above
    if not final_displayed: raise AssertionError(f"experiment did not settle/display last frame: state={host._state} frame={host._frame} pause={host.scheduler.pause_settled} dom={dom()}")
    dom_final = dom()
    screenshot_path = None
    if not quick:
        screenshot_path = ROOT / f"docs/evidence/phase182_step4_{mode}.png"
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
        "worker_hash_ms": summary(col(displayed, lambda r: r["hash_ms"])),
        "worker_png_encode_ms": summary(col(displayed, lambda r: r["png_encode_ms"])),
        "worker_base64_ms": summary(col(displayed, lambda r: r["base64_ms"])),
        "worker_total_render_to_encoded_ms": summary(col(displayed, lambda r: r["total_worker_ms"])),
        "worker_encode_ms_legacy_includes_hash_png_base64": summary(col(displayed, lambda r: r["encode_ms"])),
        "main_accept_to_emit_started_ms": summary(col(displayed, lambda r: (r["emitted_at"] - r["accepted_at"]) * 1000)),
        "main_emit_call_ms": summary(col(displayed, lambda r: (r["emit_returned_at"] - r["emitted_at"]) * 1000)),
        "main_accept_to_emit_returned_inclusive_ms": summary(col(displayed, lambda r: (r["emit_returned_at"] - r["accepted_at"]) * 1000)),
        "webchannel_emit_returned_to_react_receive_callback_ms": summary(col(displayed, lambda r: (r["react_received_at"] - r["emit_returned_at"]) * 1000)),
        "react_receive_to_decode_start_ms": summary(col(displayed, lambda r: r["js_decode_start_ms"] - r["js_received_ms"])),
        "react_image_decode_or_fetch_plus_decode_ms": summary(col(displayed, lambda r: r["js_decoded_ms"] - r["js_decode_start_ms"])),
        "react_decode_to_state_commit_ms": summary(col(displayed, lambda r: r["js_displayed_ms"] - r["js_decoded_ms"])),
        "react_receive_to_display_callback_ms": summary(col(displayed, lambda r: (r["react_displayed_at"] - r["react_received_at"]) * 1000)),
        "request_to_react_display_callback_ms": summary(col(displayed, lambda r: (r["react_displayed_at"] - r["requested_at"]) * 1000)),
        "request_to_main_accept_ms": summary(col(displayed, lambda r: (r["accepted_at"] - r["requested_at"]) * 1000)),
        "display_lag_clock_frames": summary(col(displayed, lambda r: r.get("clock_frame_at_display", 0) - r.get("frame", 0)), 2),
    }
    if mode == "http_binary":
        lat["react_http_fetch_arraybuffer_ms"] = summary(col(displayed, lambda r: r["js_bytes_received_ms"] - r["js_fetch_start_ms"]))
        lat["react_fetch_start_to_display_state_ms"] = summary(col(displayed, lambda r: r["js_displayed_ms"] - r["js_fetch_start_ms"]))
        lat["react_createimagebitmap_decode_only_ms"] = summary(col(displayed, lambda r: r["js_decoded_ms"] - r["js_decode_start_ms"]))
    else:
        lat["react_data_url_image_load_decode_ms"] = summary(col(displayed, lambda r: r["js_decoded_ms"] - r["js_decode_start_ms"]))
    pixel_records = [r for r in displayed if r.get("verify_pixels")]
    pixel_checks = []
    for r in pixel_records:
        check = {"frame": r["frame"], "transport": r.get("transport"), "rgba_match": r.get("react_decoded_rgba_matches_worker"), "client_rgba_sha256": r.get("react_decoded_rgba_sha256"), "worker_rgba_sha256": r.get("rgba_sha256")}
        if mode == "http_binary":
            check["binary_png_match"] = r.get("http_binary_matches_worker_png"); check["client_png_sha256"] = r.get("react_fetched_png_sha256")
        else:
            check["data_url_python_decoded_png_match"] = r.get("data_url_matches_worker_png")
        pixel_checks.append(check)
    heartbeat_play = [t for t in heartbeat if t0 <= t <= end_time]
    hb_gaps = [(b - a) * 1000 for a, b in zip(heartbeat_play, heartbeat_play[1:])]
    wall = end_time - t0; cpu_delta = cpu_at_end - cpu0; peak_rss = max([rss0["peak_working_set_mb"]] + [s["peak_working_set_mb"] for s in samples])
    sample_frames = [s["frame"] for s in samples]
    result = {
        "transport_mode": mode,
        "profile": {"sequence_width": 1920, "sequence_height": 1080, "fps": 30, "preview_width": PREVIEW_WIDTH, "preview_payload": {"width": records[-1].get("width"), "height": records[-1].get("height")}, "tracks": 2, "clips_total": 2 * ((total_frames + 239)//240)},
        "window_ready_seconds_including_first_webengine_render": round(ready_elapsed, 3),
        "playback": {"expected_seconds": round((total_frames - 1) / FPS, 3), "wall_seconds_request_to_final_react_display": round(wall, 3), "wall_minus_expected_ms": round((wall - (total_frames - 1) / FPS) * 1000, 2), "final_frame": host._frame, "final_dom": dom_final, "react_displayed_count": len(displayed), "main_accepted_count": len(accepted), "effective_react_displayed_fps": round((len(displayed)-1) / (displayed[-1]["react_displayed_at"] - displayed[0]["react_displayed_at"]), 3) if len(displayed)>1 else None, "main_accepted_per_second": round(len(accepted) / wall, 3), "displayed_interval_ms": summary([(b["react_displayed_at"] - a["react_displayed_at"]) * 1000 for a, b in zip(displayed, displayed[1:])]), "displayed_clock_lag_frames": summary(col(displayed, lambda r: r.get("clock_frame_at_display", 0) - r.get("frame", 0)), 2)},
        "gui_heartbeat_20ms_qtimer": {"ticks": len(heartbeat_play), "interval_ms": summary(hb_gaps)},
        "latency": lat,
        "pixel_integrity": {"checked": len(pixel_checks), "all_rgba_match": all(c.get("rgba_match") is True for c in pixel_checks), "all_binary_png_match": all(c.get("binary_png_match") is True for c in pixel_checks) if mode == "http_binary" else None, "all_data_url_python_png_match": all(c.get("data_url_python_decoded_png_match") is True for c in pixel_checks) if mode == "data_url" else None, "samples": pixel_checks},
        "scheduler": {"counters": snapshot["scheduler"]["counters"], "max_in_flight_observed": snapshot["scheduler"]["max_in_flight_observed"], "max_pending_latest_observed": snapshot["scheduler"]["max_pending_latest_observed"], "main_rejections": dict(Counter(r["reason"] for r in rejections)), "main_rejections_count": len(rejections), "react_rejections": dict(Counter(r["reason"] for r in react_rejected)), "react_rejections_count": len(react_rejected), "react_duplicate_receives": len(snapshot["react_duplicate_receives"]), "accepted_but_not_react_displayed": len(accepted) - len(displayed)},
        "resources": {"process_cpu_seconds_delta": round(cpu_delta, 3), "process_cpu_utilization_percent": round(cpu_delta / wall * 100, 1), "rss_start": rss0, "rss_peak_working_set_mb": peak_rss, "rss_samples_max_working_set_mb": max(s["working_set_mb"] for s in samples), "rss_samples": samples[::max(1, len(samples)//8)] if len(samples)>0 else [], "scope": "Host Python process only (main Qt thread + worker QThread); excludes QtWebEngine renderer/GPU child process and any ffplay. time.process_time includes all threads in this process."},
        "lifecycle": {"worker_info": host._worker_info, "main_thread_id": host.main_thread_id, "screenshot": str(screenshot_path.relative_to(ROOT)).replace("\\", "/") if screenshot_path else None},
    }
    w.close(); pump(350)
    closed = host.worker._worker.closed_info or {}
    result["lifecycle"].update({"host_closed": host._closed, "session_closed": closed.get("session_closed"), "same_thread_as_create": closed.get("same_thread_as_create"), "worker_thread_finished": host.worker._thread.isFinished(), "worker_thread_running": host.worker._thread.isRunning(), "scheduler_closed": host.scheduler.closed, "final_main_inflight": host.scheduler.in_flight is not None, "final_pending": host.scheduler.pending_latest is not None, "close_ms": closed.get("close_ms")})
    log(f"Experiment done wall={wall:.3f}s displayed={len(displayed)} fps={result['playback']['effective_react_displayed_fps']} heartbeat p95={result['gui_heartbeat_20ms_qtimer']['interval_ms']['p95']} max={result['gui_heartbeat_20ms_qtimer']['interval_ms']['max']} latency_p95={lat['request_to_react_display_callback_ms']['p95']}")
    return result


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--quick", action="store_true"); parser.add_argument("--seconds", type=int, default=0); parser.add_argument("--mode", choices=["data_url", "http_binary", "both"], default="both"); parser.add_argument("--resume", action="store_true"); args = parser.parse_args()
    quick = args.quick; seconds = args.seconds or (15 if quick else 300); frames = seconds * FPS
    modes = ["data_url", "http_binary"] if args.mode == "both" else [args.mode]
    if quick:
        path = SCRATCH / "step4_quick.project.json"; make_long_project(frames, path)
        for mode in modes:
            result = run_experiment(path, frames, seconds, True, mode)
            result["scope"] = {"schema": "mediastudio.phase182.transport-quick.v1", "quick": True, "transport_mode": mode}
            _write(SCRATCH / f"step4_{mode}_quick.json", result)
            log(f"QUICK {mode}: displayed={result['playback']['react_displayed_count']} fps={result['playback']['effective_react_displayed_fps']} heartbeat_max={result['gui_heartbeat_20ms_qtimer']['interval_ms']['max']} pixel_ok={result['pixel_integrity']['all_rgba_match']}")
        return 0
    path = ROOT / ".cache/phase181/projects/bench_300s.project.json"
    if not path.exists(): make_long_project(frames, path)
    results: dict[str, dict] = {}
    for mode in modes:
        out = ROOT / f"docs/evidence/phase182_step4_{mode}.json"
        if args.resume and out.exists():
            results[mode] = json.loads(out.read_text(encoding="utf-8")); log(f"RESUME {mode} from {out.relative_to(ROOT)}")
        else:
            results[mode] = run_experiment(path, frames, seconds, False, mode)
            results[mode]["scope"] = {"schema": "mediastudio.phase182.transport-mode.v1", "transport_mode": mode, "real_window": True, "same_project": True}
            _write(out, results[mode]); log(f"SAVED {mode} -> {out.relative_to(ROOT)}")
    for mode in ("data_url", "http_binary"):
        if mode not in results and (ROOT / f"docs/evidence/phase182_step4_{mode}.json").exists():
            results[mode] = json.loads((ROOT / f"docs/evidence/phase182_step4_{mode}.json").read_text(encoding="utf-8"))
    baseline = json.loads((ROOT / "docs/evidence/phase181_benchmark.json").read_text(encoding="utf-8"))["continuous_playback"]
    def signature(r: dict) -> dict:
        lat = r["latency"]; playback = r["playback"]
        return {
            "effective_react_displayed_fps": playback["effective_react_displayed_fps"], "main_accepted_count": playback["main_accepted_count"], "react_displayed_count": playback["react_displayed_count"], "clock_lag_frames_p95": playback["displayed_clock_lag_frames"]["p95"], "clock_lag_frames_max": playback["displayed_clock_lag_frames"]["max"],
            "heartbeat_ms": r["gui_heartbeat_20ms_qtimer"]["interval_ms"],
            "request_to_react_display_ms": lat["request_to_react_display_callback_ms"], "request_to_main_accept_ms": lat["request_to_main_accept_ms"], "worker_render_ms": lat["worker_render_ms"], "worker_hash_ms": lat["worker_hash_ms"], "worker_png_encode_ms": lat["worker_png_encode_ms"], "worker_base64_ms": lat["worker_base64_ms"], "worker_total_ms": lat["worker_total_render_to_encoded_ms"],
            "webchannel_emit_call_ms": lat["main_emit_call_ms"], "webchannel_after_emit_to_react_receive_callback_ms": lat["webchannel_emit_returned_to_react_receive_callback_ms"],
            "react_decode_or_fetch_decode_ms": lat.get("react_createimagebitmap_decode_only_ms", lat.get("react_data_url_image_load_decode_ms")), "react_http_fetch_ms": lat.get("react_http_fetch_arraybuffer_ms"), "react_receive_to_display_callback_ms": lat["react_receive_to_display_callback_ms"],
            "cpu_seconds": r["resources"]["process_cpu_seconds_delta"], "cpu_percent_one_core": r["resources"]["process_cpu_utilization_percent"], "rss_peak_mb": r["resources"]["rss_peak_working_set_mb"],
            "scheduler": r["scheduler"], "pixel_integrity": r["pixel_integrity"], "lifecycle": r["lifecycle"], "wall_seconds": playback["wall_seconds_request_to_final_react_display"],
        }
    report = {
        "schema": "mediastudio.phase182.transport-ab.v1", "status": "complete" if len(results) == 2 else "partial", "scope": {"phase": "1.8.2 Step4", "goal": "retain QThread+Scheduler; isolate render vs PNG encode vs base64 vs WebChannel vs React decode; compare PNG data URL vs local HTTP binary PNG; same 300s benchmark", "production_touched": False, "png_base64_not_optimized": True, "audio_1_8_3_not_touched": True},
        "modes": {mode: signature(r) for mode, r in results.items()},
        "comparison_binary_vs_data_url": {
            "heartbeat_p95_ms": {"data_url": results["data_url"]["gui_heartbeat_20ms_qtimer"]["interval_ms"]["p95"], "http_binary": results["http_binary"]["gui_heartbeat_20ms_qtimer"]["interval_ms"]["p95"]},
            "effective_fps": {"data_url": results["data_url"]["playback"]["effective_react_displayed_fps"], "http_binary": results["http_binary"]["playback"]["effective_react_displayed_fps"]},
            "request_to_react_display_p95_ms": {"data_url": results["data_url"]["latency"]["request_to_react_display_callback_ms"]["p95"], "http_binary": results["http_binary"]["latency"]["request_to_react_display_callback_ms"]["p95"]},
            "request_to_react_display_mean_ms": {"data_url": results["data_url"]["latency"]["request_to_react_display_callback_ms"]["mean"], "http_binary": results["http_binary"]["latency"]["request_to_react_display_callback_ms"]["mean"]},
            "worker_base64_mean_ms": {"data_url": results["data_url"]["latency"]["worker_base64_ms"]["mean"], "http_binary": results["http_binary"]["latency"]["worker_base64_ms"]["mean"]},
            "webchannel_emit_to_react_receive_p95_ms": {"data_url": results["data_url"]["latency"]["webchannel_emit_returned_to_react_receive_callback_ms"]["p95"], "http_binary": results["http_binary"]["latency"]["webchannel_emit_returned_to_react_receive_callback_ms"]["p95"]},
            "react_decode_mean_ms": {"data_url": results["data_url"]["latency"].get("react_data_url_image_load_decode_ms", {}).get("mean"), "http_binary": results["http_binary"]["latency"].get("react_createimagebitmap_decode_only_ms", {}).get("mean")},
            "http_fetch_mean_ms": {"http_binary": results["http_binary"]["latency"].get("react_http_fetch_arraybuffer_ms", {}).get("mean")},
            "cpu_percent_one_core": {"data_url": results["data_url"]["resources"]["process_cpu_utilization_percent"], "http_binary": results["http_binary"]["resources"]["process_cpu_utilization_percent"]},
            "rss_peak_mb": {"data_url": results["data_url"]["resources"]["rss_peak_working_set_mb"], "http_binary": results["http_binary"]["resources"]["rss_peak_working_set_mb"]},
        },
        "baseline_phase181_production_main_thread": {"effective_fps": baseline["video_clock"]["effective_fps"], "heartbeat_p95_ms": baseline["gui_heartbeat"]["interval_ms"]["p95"], "heartbeat_max_ms": baseline["gui_heartbeat"]["interval_ms"]["max"], "note": "Stored Phase181 production baseline; main-thread sync preview + audio monitor path; lacks CPU/RSS."},
        "limitations": ["PNG/base64 worker logic intentionally unchanged except granular timing and optional binary byte return; both transport modes use same QThread worker/scheduler/session.", "http_binary is local loopback HTTP PNG bytes fetched/decoded by React createImageBitmap; this is not a production transport decision, just a controlled alternative.", "PNG byte hash + decoded RGBA hash checked only on deterministic sampled frames (25%,50%,75%,last), not every frame; normal display/order tokens cover all frames.", "CPU/RSS host Python process only; excludes QtWebEngine renderer/GPU child process; both modes measured with same script on same machine sequential.", "Experiment window has no audio playback; production baseline includes audio path; CPU/RSS baseline still not instrumented.", "Results are single ordered runs, not multiple-run variance or physical monitor latency."],
    }
    out = ROOT / "docs/evidence/phase182_transport_ab.json"; _write(out, report); log(f"COMPLETE {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
