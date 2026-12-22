#!/usr/bin/env python3
"""Phase 1.8.3 resource-stability tail: repeated production open/play/close in one process.

No product functionality/architecture is changed here. Each round creates the
production formal TimelineWindow, opens the canonical long project, plays it to
natural end, closes it, then samples host RSS after Qt deferred deletion.
"""
from __future__ import annotations
import argparse
import ctypes
from ctypes import wintypes
import gc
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
from mediastudio.core.project_lifecycle import create_blank_project
from mediastudio.ui.timeline_window import TimelineWindow


class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


def rss_mb() -> float:
    c = PMC(); c.cb = ctypes.sizeof(PMC); fn = ctypes.windll.kernel32.K32GetProcessMemoryInfo
    fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]; fn.restype = wintypes.BOOL
    if not fn(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(c), c.cb): raise OSError("K32GetProcessMemoryInfo failed")
    return round(c.WorkingSetSize / 1048576, 2)


def pid_alive(pid: int) -> bool:
    if os.name != "nt": return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, int(pid))
    if not handle: return False
    code = ctypes.c_ulong(0)
    try:
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code)); return code.value == 259
    finally:
        kernel32.CloseHandle(handle)


def pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def summary(values: list[float]) -> dict:
    if not values: return {"count": 0, "mean": None, "p95": None, "max": None}
    ordered = sorted(values); pc = lambda p: ordered[min(len(ordered)-1, max(0, int(round((len(ordered)-1)*p))))]
    return {"count": len(values), "mean": round(statistics.mean(values), 3), "p95": round(pc(.95), 3), "max": round(max(values), 3)}


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--rounds", type=int, default=6); parser.add_argument("--project", default=".cache/phase181/projects/bench_30s.project.json"); parser.add_argument("--output", default="docs/evidence/phase183_resource_stability.json"); parser.add_argument("--settle-ms", type=int, default=1200); args = parser.parse_args()
    app = QApplication.instance() or QApplication(sys.argv[:1])
    project_path = (ROOT / args.project).resolve()
    if not project_path.is_file(): raise FileNotFoundError(project_path)
    process_baseline = rss_mb(); gc.collect(); process_baseline = rss_mb()
    rounds: list[dict] = []
    for round_index in range(1, args.rounds + 1):
        blank = create_blank_project(f"Resource stability round {round_index}")
        window = TimelineWindow(blank, base_dir=project_path.parent, preview_width=640, width=1440, height=900)
        h = window.host; opened_closed: list[dict] = []; acks: list[dict] = []; heartbeat: list[float] = []; frames_meta: list[dict] = []
        old_blank = h._preview_coordinator
        if old_blank is not None: old_blank.closed.connect(lambda info: opened_closed.append(dict(info)))
        def on_displayed(raw): acks.append(json.loads(raw))
        h.previewDisplayed.connect(on_displayed)
        started = time.perf_counter()
        try:
            window.show()
            # Explicitly exercise production Open on every round (blank Worker -> project Worker).
            open_started = time.perf_counter()
            opened = json.loads(h.openProjectAt(json.dumps({"path": str(project_path)})))
            if not opened.get("ok"): raise AssertionError(f"open failed: {opened}")
            open_wall = time.perf_counter() - open_started
            # Only retain tiny metadata, never the frame data URL.
            h.previewChanged.connect(lambda raw: frames_meta.append({k: v for k, v in json.loads(raw).items() if k not in ("data_url", "rgba_sha256", "png_sha256")}))
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline and not (h._preview_coordinator.worker_available and h._formal_displayed_count >= 1 and h._preview is not None): pump(25)
            if h._preview is None: raise AssertionError(f"round {round_index} initial preview missing: {h.getPreviewPipelineState()}")
            ready_wall = time.perf_counter() - started
            rss_open = rss_mb(); pump(450)
            hb = QTimer(); hb.setInterval(20); hb.timeout.connect(lambda: heartbeat.append(time.perf_counter())); hb.start()
            cpu0 = time.process_time(); rss_play_start = rss_mb(); play_at = time.perf_counter()
            response = json.loads(h.playbackCommand(json.dumps({"action": "play"})))
            if not response.get("ok"): raise AssertionError(f"play failed: {response}")
            end_wait = time.monotonic() + 120
            while time.monotonic() < end_wait and h._playback_state != "playing": pump(10)
            if h._playback_state != "playing": raise AssertionError(f"audio did not start: {h.getAudioMonitorStatus()}")
            t0 = h._playback_started_at or time.perf_counter(); audio_wait = t0 - play_at
            total = h._project.get_sequence(h._sequence_id).duration_frames; last = total - 1
            ffplay_pid = h._monitor_proc.pid if h._monitor_proc is not None else None
            end_play = time.monotonic() + total / 30.0 + 30; final_ack = False
            while time.monotonic() < end_play:
                if h._playback_state == "paused" and h._playhead_frame == last:
                    final_ack = any(a.get("ticket", {}).get("frame") == last and a.get("ticket", {}).get("epoch") == h._preview_coordinator.epoch for a in acks)
                    if final_ack: break
                pump(15)
            end_time = time.perf_counter(); cpu_end = time.process_time(); hb.stop()
            if not final_ack: raise AssertionError(f"round {round_index} did not reach natural-end final React ack")
            pump(350)
            play_acks = [a for a in acks if a.get("host_ack_at", 0) >= t0]
            fps = (len(play_acks)-1) / (play_acks[-1]["host_ack_at"] - play_acks[0]["host_ack_at"]) if len(play_acks) > 1 else None
            hb_gaps = [(b-a)*1000 for a,b in zip(heartbeat, heartbeat[1:])]
            cpu_delta = cpu_end - cpu0; wall = end_time - t0
            rss_before_close = rss_mb()
            ffplay_alive_before_close_check = pid_alive(ffplay_pid) if ffplay_pid else None
            audio_status = h.getAudioMonitorStatus()
            window.close(); pump(350)
            current_info = dict(h._formal_closed_info or {})
            session_clean = bool(current_info.get("thread_finished") and not current_info.get("thread_running_after_wait") and current_info.get("live_sessions") == 0 and current_info.get("sessions_created") == current_info.get("sessions_closed") and current_info.get("same_thread_as_create"))
            opened_clean = bool(opened_closed) and bool(opened_closed[-1].get("thread_finished") and opened_closed[-1].get("live_sessions") == 0 and opened_closed[-1].get("sessions_created") == opened_closed[-1].get("sessions_closed"))
            ffplay_alive_after_close = pid_alive(ffplay_pid) if ffplay_pid else None
            rss_immediate = rss_mb()
            # Destroy the window and let Qt deferred deletion / WebEngine teardown settle.
            window.deleteLater(); h = None; window = None; pump(250); gc.collect(); pump(max(100, args.settle_ms - 250)); gc.collect()
            rss_settled = rss_mb()
            round_data = {
                "round": round_index, "project": project_path.name, "total_frames": total, "open_call_wall_s": round(open_wall, 3), "window_ready_and_initial_display_s": round(ready_wall, 3),
                "rss_before_window_mb": None if round_index == 1 else rounds[-1]["rss_after_close_settled_mb"], "rss_after_open_mb": rss_open, "rss_play_start_mb": rss_play_start,
                "rss_before_close_mb": rss_before_close, "rss_after_close_immediate_mb": rss_immediate, "rss_after_close_settled_mb": rss_settled,
                "playback": {"wall_s": round(wall, 3), "final_frame": last, "acks": len(play_acks), "fps": round(fps, 3) if fps else None, "audio_wait_s": round(audio_wait, 3), "audio_status": audio_status},
                "heartbeat_20ms": summary(hb_gaps), "cpu_seconds": round(cpu_delta, 3), "cpu_percent_one_core": round(cpu_delta / wall * 100, 1) if wall > 0 else None,
                "ffplay_pid": ffplay_pid, "ffplay_alive_after_final_ack_350ms": ffplay_alive_before_close_check, "ffplay_alive_after_window_close": ffplay_alive_after_close,
                "worker_current_project": {k: current_info.get(k) for k in ("thread_finished", "thread_running_after_wait", "sessions_created", "sessions_closed", "live_sessions", "max_live_sessions", "same_thread_as_create", "close_errors", "thread_violations")},
                "worker_blank_before_open": [{k: info.get(k) for k in ("thread_finished", "sessions_created", "sessions_closed", "live_sessions", "same_thread_as_create")} for info in opened_closed],
                "cleanup": {"current_project_worker_session_clean": session_clean, "blank_worker_closed_clean": opened_clean, "ffplay_exited": (ffplay_pid is None) or (ffplay_alive_after_close is False)},
            }
            # Audio status must be read before dropping h; patch dict with actual status captured earlier is handled next round script version.
            rounds.append(round_data)
            print(json.dumps({"round": round_index, "rss_after_open": rss_open, "rss_peak_play_start": rss_play_start, "rss_before_close": rss_before_close, "rss_after_close": rss_immediate, "rss_settled": rss_settled, "fps": round_data["playback"]["fps"], "hb_p95": round_data["heartbeat_20ms"]["p95"], "cpu_percent": round_data["cpu_percent_one_core"], "ffplay_pid": ffplay_pid, "ffplay_alive_after_close": ffplay_alive_after_close, "cleanup": round_data["cleanup"]}, ensure_ascii=False), flush=True)
        except Exception:
            try:
                if window is not None and not getattr(window, "_closed", False): window.close(); pump(250)
            except Exception: pass
            raise
    after_values = [r["rss_after_close_settled_mb"] for r in rounds]
    deltas = [after_values[i] - after_values[i-1] for i in range(1, len(after_values))]
    last3 = after_values[-3:] if len(after_values) >= 3 else after_values
    tail_range = max(last3) - min(last3) if last3 else None
    report = {
        "schema": "mediastudio.phase183.resource-stability.v1", "status": "complete", "rounds_requested": args.rounds,
        "same_process_pid": os.getpid(), "process_baseline_before_first_window_mb": process_baseline, "project": project_path.name, "round_duration_target_s": 30,
        "rounds": rounds, "rss_after_close_settled_mb_series": after_values, "rss_after_close_delta_mb_series": deltas,
        "rss_tail_last3_min_max_range_mb": round(tail_range, 3) if tail_range is not None else None,
        "rss_tail_last3_mean_mb": round(statistics.mean(last3), 3) if last3 else None,
        "rss_tail_monotonic_increase_last3": all(b > a for a, b in zip(last3, last3[1:])) if len(last3) > 1 else None,
        "worker_session_clean_all_rounds": all(r["cleanup"]["current_project_worker_session_clean"] and r["cleanup"]["blank_worker_closed_clean"] for r in rounds),
        "ffplay_exited_all_rounds": all(r["cleanup"]["ffplay_exited"] for r in rounds),
        "cpu_percent_series": [r["cpu_percent_one_core"] for r in rounds],
        "fps_series": [r["playback"]["fps"] for r in rounds],
        "limitations": ["Host Python process Working Set; excludes separate QtWebEngine renderer/GPU/ffplay processes from RSS/CPU.", "Each round creates a new production TimelineWindow instance in the same process; same class/config, not the same QWidget after close (closed widgets are destroyed).", "RSS may include native allocator/QtWebEngine caches and is sampled after settle; plateau judgement is descriptive, not proof of every native allocation.", "30s warm-PCM project per round; does not test cold PCM preparation or multi-hour drift.", "py process CPU includes main+worker/WebEngine browser-process work depending Qt process model, excludes separate child processes."],
    }
    output = ROOT / args.output; output.parent.mkdir(parents=True, exist_ok=True); output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"series": after_values, "deltas": deltas, "tail_range": report["rss_tail_last3_min_max_range_mb"], "tail_mean": report["rss_tail_last3_mean_mb"], "clean_all": report["worker_session_clean_all_rounds"], "ffplay_exit": report["ffplay_exited_all_rounds"], "output": str(output)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
