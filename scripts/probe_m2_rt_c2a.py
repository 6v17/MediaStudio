#!/usr/bin/env python3
"""M2-RT-C2A: source-venv real TimelineWindow preview, baseline and S1 concurrent.

Parent orchestrator (no Qt imported) runs A then B in separate fresh UI child
processes. The UI child uses the production Qt/WebEngine/React path and a
video-only copy of bench_12s (no old WAV/ffplay audio monitor). The concurrent
phase launches the archived installed-state S1 audio driver separately, waits
for its real ffplay PID, then runs the same UI preview while audio is alive.
Measured display acknowledgement is requestAnimationFrame JSON after React's
image.onload/state commit, not physical photons. No production source changes.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import traceback


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
from stage_s_resource_sampler import query_process  # noqa: E402


ARCHIVED_BENCH_PROJECT = ROOT / "scripts" / "installed_probes" / "fixtures" / "c1" / "bench_12s.project.json"
ARCHIVED_S1_DRIVER = ROOT / "scripts" / "installed_probes" / "m2_rt_s1_wheel_probe.py"
EVIDENCE_DIR = ROOT / "docs" / "evidence"
BASELINE_OUT = EVIDENCE_DIR / "m2_rt_c2a_preview_only.json"
CONCURRENT_UI_OUT = EVIDENCE_DIR / "m2_rt_c2a_concurrent_ui.json"
CONCURRENT_AUDIO_OUT = EVIDENCE_DIR / "m2_rt_c2a_audio_concurrent.json"
RESULT_OUT = EVIDENCE_DIR / "m2_rt_c2a_result.json"

# Fixed options shared by A and B. No numeric performance pass/fail thresholds.
PREVIEW_WIDTH = 640
WINDOW_WIDTH = 1440
WINDOW_HEIGHT = 900
PREVIEW_PIPELINE = "formal"
PREVIEW_ENCODER = "fast_zlib"
EXPECTED_FRAMES = 360
TARGET_FPS = 30.0
UI_START_TIMEOUT_S = 45.0
UI_PLAY_TIMEOUT_S = 35.0
UI_CLOSE_TIMEOUT_S = 15.0
UI_CHILD_TIMEOUT_S = 90.0
SAMPLE_INTERVAL_S = 0.2
FFPLAY_DETECT_STABLE_S = 1.0
AUDIO_DETECT_TIMEOUT_S = 20.0
AUDIO_TIMEOUT_S = 70.0
INITIAL_SETTLE_PUMP_MS = 350
POST_END_PUMP_MS = 350

PROCESS_START_NS = time.perf_counter_ns()


# ---------------------------------------------------------------------------
# Parent-only Windows process/resource observation (no PySide imports).
# ---------------------------------------------------------------------------

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


_kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
_kernel32.Process32FirstW.restype = wintypes.BOOL
_kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
_kernel32.Process32NextW.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.GetProcessTimes.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
]
_kernel32.GetProcessTimes.restype = wintypes.BOOL


def process_creation_100ns(pid: int) -> int | None:
    """Creation timestamp (100 ns ticks) for robust owner filtering.

    Toolhelp's ppid is just a numeric creator PID. If that PID was reused, an
    unrelated older process can appear to be a child. A real child cannot be
    older than the sampled deployment root process.
    """
    handle = _kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return None
    try:
        created = wintypes.FILETIME(); exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME(); user = wintypes.FILETIME()
        if not _kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
    finally:
        _kernel32.CloseHandle(handle)


def snapshot_processes() -> list[dict]:
    snapshot = _kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snapshot in (None, 0, ctypes.c_void_p(-1).value):
        return []
    rows = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            rows.append({"pid": int(entry.th32ProcessID), "ppid": int(entry.th32ParentProcessID), "name": entry.szExeFile})
            ok = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    return rows


def descendant_rows(root_pid: int, snapshot: list[dict]) -> list[dict]:
    by_parent: dict[int, list[dict]] = {}
    by_pid = {}
    for row in snapshot:
        by_parent.setdefault(row["ppid"], []).append(row)
        by_pid[row["pid"]] = row
    result = []
    seen = set()
    queue = [root_pid]
    while queue:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        row = by_pid.get(pid) or {"pid": pid, "ppid": None, "name": "unknown"}
        result.append(row)
        queue.extend(child["pid"] for child in by_parent.get(pid, []))
    return result


def take_resource_sample(roots: dict[str, int], t0_ns: int) -> dict:
    snapshot = snapshot_processes()
    now_ns = time.perf_counter_ns()
    rows = []
    excluded = []
    for group, root_pid in roots.items():
        if root_pid is None:
            continue
        root_created = process_creation_100ns(root_pid)
        for row in descendant_rows(root_pid, snapshot):
            created = process_creation_100ns(row["pid"])
            if root_created is not None and created is not None and created < root_created:
                excluded.append({
                    "group": group, "pid": row["pid"], "ppid": row["ppid"], "name": row["name"],
                    "creation_100ns": created, "root_creation_100ns": root_created,
                    "reason": "created_before_root: numeric ppid collision / PID reuse, not attributed",
                })
                continue
            info = query_process(row["pid"])
            rows.append({
                "group": group, "pid": row["pid"], "ppid": row["ppid"], "name": row["name"],
                "creation_100ns": created,
                "cpu_seconds": None if info is None else info["cpu_seconds"],
                "rss_mb": None if info is None else info["rss_mb"],
                "peak_rss_mb": None if info is None else info["peak_rss_mb"],
                "os_threads": None if info is None else info["os_threads"],
                "exited": None if info is None else info["exited"],
                "query_ok": info is not None,
            })
    return {"t_ns": now_ns, "offset_ms": round((now_ns - t0_ns) / 1_000_000, 3), "processes": rows, "excluded_ppid_collision": excluded}


def summarize_resource_samples(samples: list[dict], group: str | None = None) -> dict:
    selected = []
    for sample in samples:
        for row in sample["processes"]:
            if group is None or row["group"] == group:
                selected.append((sample["t_ns"], row))
    per_pid: dict[int, dict] = {}
    for t_ns, row in selected:
        rec = per_pid.setdefault(row["pid"], {
            "pid": row["pid"], "name": row["name"], "group": row["group"],
            "first_t_ns": t_ns, "last_t_ns": t_ns, "first_cpu_seconds": row["cpu_seconds"],
            "last_cpu_seconds": row["cpu_seconds"], "rss_mb_peak": row["rss_mb"], "peak_rss_mb_os": row["peak_rss_mb"],
            "samples": 0, "query_failures": 0,
        })
        rec["last_t_ns"] = t_ns
        rec["samples"] += 1
        if row["cpu_seconds"] is None:
            rec["query_failures"] += 1
        else:
            if rec["first_cpu_seconds"] is None:
                rec["first_cpu_seconds"] = row["cpu_seconds"]
            rec["last_cpu_seconds"] = row["cpu_seconds"]
        if row["rss_mb"] is not None and (rec["rss_mb_peak"] is None or row["rss_mb"] > rec["rss_mb_peak"]):
            rec["rss_mb_peak"] = row["rss_mb"]
        if row["peak_rss_mb"] is not None and (rec["peak_rss_mb_os"] is None or row["peak_rss_mb"] > rec["peak_rss_mb_os"]):
            rec["peak_rss_mb_os"] = row["peak_rss_mb"]
    rows = []
    for rec in per_pid.values():
        rows.append({
            **rec,
            "first_offset_ms": round((rec["first_t_ns"] - samples[0]["t_ns"]) / 1_000_000, 3) if samples else None,
            "last_offset_ms": round((rec["last_t_ns"] - samples[0]["t_ns"]) / 1_000_000, 3) if samples else None,
            "observed_lifetime_ms": round((rec["last_t_ns"] - rec["first_t_ns"]) / 1_000_000, 3),
        })
    by_name: dict[str, dict] = {}
    for rec in rows:
        name_key = rec["name"].lower()
        agg = by_name.setdefault(name_key, {"name": rec["name"], "processes": 0, "peak_summed_rss_mb": 0.0, "cpu_seconds_sum_overlap_unaware": 0.0, "query_failures": 0})
        agg["processes"] += 1
        agg["peak_summed_rss_mb"] = round(agg["peak_summed_rss_mb"] + (rec["rss_mb_peak"] or 0.0), 3)
        agg["query_failures"] += rec["query_failures"]
    return {
        "sample_count": len(samples),
        "scope": "read-only sampled OS process tree; sums by name are gross sampled working-set observations, not system total or exact peak",
        "processes": rows,
        "observed_names": sorted({r["name"] for r in rows}),
        "query_failure_count": sum(1 for _, row in selected if not row["query_ok"]),
    }


def wait_and_monitor(proc: subprocess.Popen[bytes], roots: dict[str, int], timeout_s: float) -> dict:
    t0_ns = time.perf_counter_ns()
    samples = []
    timed_out = False
    while True:
        now = time.perf_counter_ns()
        samples.append(take_resource_sample(roots, t0_ns))
        if proc.poll() is not None:
            break
        if now - t0_ns >= int(timeout_s * 1e9):
            timed_out = True
            proc.kill()
            break
        time.sleep(SAMPLE_INTERVAL_S)
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)
        timed_out = True
    return {"samples": samples, "timed_out": timed_out, "elapsed_wall_s": round((time.perf_counter_ns() - t0_ns) / 1e9, 6)}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def summarize(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "min": None, "mean": None, "p50": None, "p95": None, "max": None}
    ordered = sorted(values)
    def pc(p: float) -> float:
        return ordered[min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))]
    return {
        "count": len(values), "min": round(ordered[0], 3), "mean": round(statistics.mean(ordered), 3),
        "p50": round(pc(0.5), 3), "p95": round(pc(0.95), 3), "max": round(ordered[-1], 3),
    }


# ---------------------------------------------------------------------------
# UI child process: imports PySide6 only in this branch.
# ---------------------------------------------------------------------------

def _load_video_only_project():
    from mediastudio.core.project import Project, TrackKind
    if not ARCHIVED_BENCH_PROJECT.is_file():
        raise FileNotFoundError(ARCHIVED_BENCH_PROJECT)
    loaded = Project.load(ARCHIVED_BENCH_PROJECT, check_files=True)
    removed = []
    sequences = []
    for seq in loaded.sequences:
        kept = []
        for track in seq.tracks:
            if track.kind == TrackKind.AUDIO:
                removed.append({"sequence_id": seq.id, "track_id": track.id})
            else:
                kept.append(track)
        sequences.append(replace(seq, tracks=kept))
    revised = replace(loaded, id=f"{loaded.id}_c2a_video_only", sequences=sequences)
    revised.validate(check_files=True)
    if revised.active_sequence is None:
        raise RuntimeError("video-only project has no active sequence")
    if any(t.kind == TrackKind.AUDIO for t in revised.active_sequence.tracks):
        raise RuntimeError("video-only project still has an audio track")
    return loaded, revised, removed


def ui_child_main(phase: str, out_path: Path) -> int:
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
    from PySide6.QtCore import Qt, QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication
    from mediastudio.core.project import TrackKind
    import mediastudio
    from mediastudio.ui.timeline_window import TimelineWindow

    entry_ns = time.perf_counter_ns()
    report: dict = {
        "schema": "mediastudio.m2_rt_c2a.ui.v1",
        "phase": phase,
        "purpose": "source .venv production TimelineWindow formal preview; video-only project to exclude old WAV audio",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "phase_process": phase,
        "python_executable": sys.executable,
        "python": sys.version,
        "pid": os.getpid(),
        "sys_path": list(sys.path),
        "mediastudio_file": str(Path(mediastudio.__file__).resolve()),
        "mediastudio_from_repo_src": Path(mediastudio.__file__).resolve().is_relative_to((ROOT / "src").resolve()),
        "repo_root": str(ROOT),
        "cwd": os.getcwd(),
        "platform": platform.platform(),
        "qtwengine_chromium_flags": os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS"),
        "env_TEMP": os.environ.get("TEMP"),
        "env_TMP": os.environ.get("TMP"),
        "env_MEDIASTUDIO_RUNTIME_DIR": os.environ.get("MEDIASTUDIO_RUNTIME_DIR"),
        "env_PYTHONPATH": os.environ.get("PYTHONPATH"),
        "process_start_ns": PROCESS_START_NS,
        "ui_entry_ns": entry_ns,
        "config": {
            "preview_width": PREVIEW_WIDTH, "window_width": WINDOW_WIDTH, "window_height": WINDOW_HEIGHT,
            "preview_pipeline": PREVIEW_PIPELINE, "preview_encoder": PREVIEW_ENCODER,
            "expected_frames": EXPECTED_FRAMES, "target_fps": TARGET_FPS,
            "initial_settle_pump_ms": INITIAL_SETTLE_PUMP_MS, "post_end_pump_ms": POST_END_PUMP_MS,
        },
        "project_input": {
            "archived_bench_project": str(ARCHIVED_BENCH_PROJECT),
            "archived_bench_project_sha256": sha256_file(ARCHIVED_BENCH_PROJECT),
        },
        "scope": {
            "real_qt_webengine_react_timeline_window": True,
            "source_venv_not_installed_wheel": True,
            "video_only_project_old_audio_suppressed": True,
            "physical_display_or_photodiode": "not_measured",
            "audio_device_underrun_or_av_sync": "not_measured",
            "formal_quality_threshold": False,
        },
    }
    window = None
    host = None
    failure = None
    changed: list[dict] = []
    displayed: list[dict] = []
    heartbeats: list[int] = []
    playback_events: list[dict] = []
    dom_state: dict = {}
    pipeline_initial = None
    pipeline_snapshot_pre_close = None
    closed_info = None
    timestamps: dict[str, int] = {}
    metrics: dict = {}
    app = None
    hb = None
    final_ack = None
    first_play_ack = None
    final_state_before_close = None
    final_frame_before_close = None
    old_audio_before = old_audio_after = None
    sample_rss_start = None
    sample_rss_end = None
    report["self_resources"] = {}

    # Reuse the repository's existing Win32 self-RSS helper pattern.
    class PMC(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    def self_rss_mb() -> float | None:
        try:
            c = PMC(); c.cb = ctypes.sizeof(PMC)
            fn = ctypes.windll.kernel32.K32GetProcessMemoryInfo
            fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]; fn.restype = wintypes.BOOL
            if not fn(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(c), c.cb):
                return None
            return round(c.WorkingSetSize / 1_048_576.0, 3)
        except Exception:
            return None

    def pump(ms: int) -> None:
        loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()

    try:
        oracle = None
        from mediastudio.core.project import Project
        original_project, video_project, removed_tracks = _load_video_only_project()
        report["project_input"].update({
            "original_project_sha256": sha256_file(ARCHIVED_BENCH_PROJECT),
            "removed_tracks_for_audio_suppression": removed_tracks,
            "video_only_project_sha256": hashlib.sha256(video_project.to_json().encode("utf-8")).hexdigest(),
            "video_only_assets": {a.id: a.path for a in video_project.media_assets},
            "original_tracks": [{"id": t.id, "kind": t.kind.value} for t in original_project.active_sequence.tracks],
            "video_only_tracks": [{"id": t.id, "kind": t.kind.value} for t in video_project.active_sequence.tracks],
        })
        with tempfile.TemporaryDirectory(prefix=f"m2-rt-c2a-{phase}-", dir=str(ROOT / ".cache")) as tmp:
            project_path = Path(tmp) / "bench_12s_video_only.project.json"
            project_path.write_text(video_project.to_json(), encoding="utf-8")
            report["project_input"]["ephemeral_video_only_project_path"] = str(project_path)
            report["project_input"]["ephemeral_video_only_project_file_sha256"] = sha256_file(project_path)
            timestamps["app_create_start_ns"] = time.perf_counter_ns()
            QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
            app = QApplication.instance() or QApplication([sys.argv[0]])
            app.setApplicationName("MediaStudio M2 RT-C2A Probe")
            timestamps["app_created_ns"] = time.perf_counter_ns()
            timestamps["window_ctor_start_ns"] = time.perf_counter_ns()
            window = TimelineWindow(
                video_project,
                base_dir=project_path.parent,
                playhead_frame=0,
                preview_width=PREVIEW_WIDTH,
                width=WINDOW_WIDTH,
                height=WINDOW_HEIGHT,
                render_preview=True,
                project_path=project_path,
                preview_pipeline=PREVIEW_PIPELINE,
                preview_encoder=PREVIEW_ENCODER,
                prompt_on_close=False,
            )
            host = window.host
            timestamps["window_created_ns"] = time.perf_counter_ns()
            sample_rss_start = self_rss_mb()
            report["self_resources"] = {"cpu_seconds_at_entry": round(time.process_time(), 6), "rss_mb_at_window_created": sample_rss_start}

            def on_changed(raw: str) -> None:
                received_ns = time.perf_counter_ns()
                try:
                    item = json.loads(raw)
                    item.pop("data_url", None)
                    item["_recv_ns"] = received_ns
                    item["_raw_json_chars"] = len(raw)
                    changed.append(item)
                except Exception as exc:
                    changed.append({"parse_error": f"{type(exc).__name__}: {exc}", "_recv_ns": received_ns})

            def on_displayed(raw: str) -> None:
                received_ns = time.perf_counter_ns()
                try:
                    displayed.append({"recv_ns": received_ns, "ack": json.loads(raw)})
                except Exception as exc:
                    displayed.append({"recv_ns": received_ns, "parse_error": f"{type(exc).__name__}: {exc}"})

            host.previewChanged.connect(on_changed)
            host.previewDisplayed.connect(on_displayed)
            host.playbackChanged.connect(lambda raw: playback_events.append({"recv_ns": time.perf_counter_ns(), "payload": json.loads(raw)}))

            hb = QTimer(); hb.setInterval(20); hb.timeout.connect(lambda: heartbeats.append(time.perf_counter_ns())); hb.start()
            timestamps["show_called_ns"] = time.perf_counter_ns()
            window.show()
            deadline = time.monotonic() + UI_START_TIMEOUT_S
            while time.monotonic() < deadline:
                pump(20)
                if host._preview_coordinator is not None and host._preview_coordinator.worker_available and host._formal_displayed_count >= 1 and host._formal_last_displayed:
                    break
            if not host._formal_displayed_count:
                raise TimeoutError("no formal React rAF acknowledgement for initial preview")
            timestamps["initial_formal_ack_host_ns"] = int(round(float(displayed[0]["ack"]["host_ack_at"]) * 1_000_000_000))
            timestamps["initial_ready_observed_ns"] = time.perf_counter_ns()
            pipeline = json.loads(host.getPreviewPipelineState()) if isinstance(host.getPreviewPipelineState(), str) else host.getPreviewPipelineState()
            pipeline_initial = pipeline
            if pipeline.get("pipeline") != "formal" or pipeline.get("preview_encoder") != PREVIEW_ENCODER:
                raise RuntimeError(f"unexpected preview pipeline/encoder: {pipeline}")
            old_audio_before = host.getAudioMonitorStatus()
            pump(INITIAL_SETTLE_PUMP_MS)
            timestamps["play_request_ns"] = time.perf_counter_ns()
            play_response = json.loads(host.playbackCommand(json.dumps({"action": "play"})))
            report["play_command_response"] = play_response
            if not play_response.get("ok"):
                raise RuntimeError(f"playbackCommand play failed: {play_response}")
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and host._playback_state != "playing":
                pump(10)
            if host._playback_state != "playing":
                raise TimeoutError(f"video playback did not enter playing: state={host._playback_state} audio={old_audio_before}")
            timestamps["playback_started_observed_ns"] = time.perf_counter_ns()
            if host._playback_started_at is None:
                raise RuntimeError("host._playback_started_at is missing")
            t0_ns = int(round(float(host._playback_started_at) * 1_000_000_000))
            timestamps["playback_started_host_ns"] = t0_ns
            co = host._preview_coordinator
            playback_epoch = co.epoch
            total_frames = video_project.get_sequence(host._sequence_id).duration_frames
            last_frame = total_frames - 1

            deadline = time.monotonic() + UI_START_TIMEOUT_S
            while time.monotonic() < deadline:
                candidates = [d for d in displayed if float(d["ack"].get("host_ack_at", 0)) >= t0_ns / 1e9]
                if candidates:
                    first_play_ack = candidates[0]
                    break
                pump(5)
            if first_play_ack is None:
                raise TimeoutError("no React rAF acknowledgement after Play")
            timestamps["first_play_ack_recv_ns"] = first_play_ack["recv_ns"]

            end_deadline = time.monotonic() + UI_PLAY_TIMEOUT_S
            while time.monotonic() < end_deadline:
                # The host may advance epoch when playback stops, so the final
                # frame ack legitimately belongs to a newer epoch than the
                # epoch observed at Play. Select by post-Play time/frame, not
                # by the starting epoch alone.
                candidates = [
                    d for d in displayed
                    if float(d["ack"].get("host_ack_at", 0)) >= t0_ns / 1e9
                    and d["ack"].get("ticket", {}).get("frame") == last_frame
                ]
                if host._playback_state == "paused" and host._playhead_frame == last_frame and candidates:
                    final_ack = candidates[-1]
                    break
                pump(15)
            if final_ack is None:
                raise TimeoutError(f"natural playback end/final React ack missing: state={host._playback_state} frame={host._playhead_frame} last_ack={host._formal_last_displayed}")
            timestamps["playback_end_ack_host_ns"] = int(round(float(final_ack["ack"]["host_ack_at"]) * 1_000_000_000))
            timestamps["playback_end_observed_ns"] = time.perf_counter_ns()
            hb.stop()
            final_state_before_close = host._playback_state
            final_frame_before_close = host._playhead_frame
            old_audio_after = host.getAudioMonitorStatus()
            pipeline_snapshot_pre_close = co.snapshot() if co is not None else None
            metrics["frame_counters_pre_close"] = pipeline_snapshot_pre_close
            report["coordinator_snapshot_pre_close"] = pipeline_snapshot_pre_close
            pump(POST_END_PUMP_MS)
            loop = QEventLoop(); dom_out = {}
            def _dom_done(value):
                dom_out["value"] = value
                loop.quit()
            window.view.page().runJavaScript("JSON.stringify(document.querySelector('.app-shell')?.dataset||{})", _dom_done)
            QTimer.singleShot(3000, loop.quit)
            loop.exec()
            try:
                dom_state = json.loads(dom_out.get("value") or "{}")
            except Exception:
                dom_state = {"value": dom_out.get("value")}
            report["dom_dataset"] = dom_state
            timestamps["dom_snapshot_done_ns"] = time.perf_counter_ns()
            # Closing the production window cancels timers and joins the worker thread.
            window.close()
            close_deadline = time.monotonic() + UI_CLOSE_TIMEOUT_S
            while time.monotonic() < close_deadline:
                pump(50)
                if getattr(host, "_formal_closed_info", None) is not None:
                    break
            closed_info = getattr(host, "_formal_closed_info", None)
            timestamps["close_observed_ns"] = time.perf_counter_ns()
            sample_rss_end = self_rss_mb()
    except BaseException as exc:
        failure = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-8000:]}
    finally:
        if hb is not None:
            try:
                hb.stop()
            except Exception:
                pass
        if window is not None:
            try:
                if not getattr(window, "_closed", True):
                    window.close()
                if host is not None and getattr(host, "_formal_closed_info", None) is None:
                    for _ in range(20):
                        pump(50)
                        if getattr(host, "_formal_closed_info", None) is not None:
                            break
                if closed_info is None and host is not None:
                    closed_info = getattr(host, "_formal_closed_info", None)
            except BaseException as cleanup_exc:
                report["ui_cleanup_error"] = f"{type(cleanup_exc).__name__}: {cleanup_exc}"
        if host is not None:
            if final_state_before_close is None:
                final_state_before_close = getattr(host, "_playback_state", None)
            if final_frame_before_close is None:
                final_frame_before_close = getattr(host, "_playhead_frame", None)
            if pipeline_snapshot_pre_close is None:
                try:
                    co_now = getattr(host, "_preview_coordinator", None)
                    if co_now is not None:
                        pipeline_snapshot_pre_close = co_now.snapshot()
                except BaseException as snap_exc:
                    report["coordinator_snapshot_error"] = f"{type(snap_exc).__name__}: {snap_exc}"
        end_ns = time.perf_counter_ns()
        report["ended_utc"] = datetime.now(timezone.utc).isoformat()
        report["failure"] = failure
        report["timestamps"] = timestamps
        report["old_audio_monitor_status_before_play"] = old_audio_before
        report["old_audio_monitor_status_after_play"] = old_audio_after
        report["playback_final_before_close"] = {"state": final_state_before_close, "frame": final_frame_before_close}
        report["pipeline_initial"] = pipeline_initial
        report["coordinator_snapshot_pre_close"] = pipeline_snapshot_pre_close
        report["observed_preview_changed"] = changed
        report["observed_preview_displayed"] = displayed
        report["observed_counts"] = {"preview_changed": len(changed), "react_ack": len(displayed), "heartbeat_ticks": len(heartbeats)}
        report["cleanup"] = {
            "formal_closed_info": closed_info,
            "host_session_is_none": None if host is None else getattr(host, "_session", "missing") is None,
            "host_old_audio_monitor_proc_is_none": None if host is None else getattr(host, "_monitor_proc", "missing") is None,
            "host_old_audio_monitor_gen_proc_is_none": None if host is None else getattr(host, "_monitor_gen_proc", "missing") is None,
        }
        report["self_resources"].update({
            "cpu_seconds_at_end_before_exit": round(time.process_time(), 6),
            "cpu_seconds_delta": round(time.process_time() - report["self_resources"].get("cpu_seconds_at_entry", 0), 6) if failure is None or True else None,
            "rss_mb_at_end": sample_rss_end,
            "rss_mb_peak_from_parent_sampling": "reported by parent process-tree sampler",
            "wall_s_from_process_start": round((end_ns - PROCESS_START_NS) / 1e9, 6),
            "scope": "UI child main Python process includes main and preview QThread, excludes QtWebEngine child processes",
        })
        report["timestamps"]["end_ns"] = end_ns
        # ---- derived per-frame/ack metrics ----
        play_start_ns = timestamps.get("playback_started_host_ns")
        if (
            play_start_ns is not None and first_play_ack is not None and final_ack is not None
            and "playback_end_ack_host_ns" in timestamps
        ):
            play_acks = [d for d in displayed if float(d["ack"].get("host_ack_at", 0)) >= play_start_ns / 1e9]
            changed_play = [c for c in changed if c.get("_recv_ns", 0) >= play_start_ns]
            by_job = {c.get("ticket", {}).get("job_id"): c for c in changed_play}
            acks = []
            latencies = []
            emit_to_ack = []
            request_to_changed = []
            ack_to_job = []
            worker_minus = []
            for item in play_acks:
                ack = item["ack"]; ticket = ack.get("ticket", {}); job = ticket.get("job_id")
                acks.append({
                    "recv_ns": item["recv_ns"], "host_ack_at": ack.get("host_ack_at"),
                    "host_ack_offset_ms": round((float(ack.get("host_ack_at", 0)) * 1e9 - play_start_ns) / 1e6, 3),
                    "ticket": ticket, "js_displayed_ms": ack.get("js_displayed_ms"),
                    "clock_frame": ack.get("clock_frame"), "clock_lag_frames": ack.get("clock_lag_frames"),
                })
                requested_at = ticket.get("requested_at")
                if requested_at is not None:
                    latencies.append((float(ack["host_ack_at"]) - float(requested_at)) * 1000.0)
                c = by_job.get(job)
                if c is not None:
                    ack_to_job.append(job)
                    emit_to_ack.append((float(ack["host_ack_at"]) * 1e9 - c["_recv_ns"]) / 1e6)
                    if requested_at is not None:
                        request_to_changed.append((c["_recv_ns"] - float(requested_at) * 1e9) / 1e6)
                    if c.get("worker_total_ms") is not None and requested_at is not None:
                        worker_minus.append((float(ack["host_ack_at"]) - float(requested_at)) * 1000.0 - float(c["worker_total_ms"]))
            ack_times_s = [float(a["host_ack_at"]) for a in acks]
            ack_gaps = [(b - a) * 1000.0 for a, b in zip(ack_times_s, ack_times_s[1:])]
            eff_fps = (len(ack_times_s) - 1) / (ack_times_s[-1] - ack_times_s[0]) if len(ack_times_s) > 1 else None
            worker_fields = {
                "render_ms": [float(c.get("render_ms")) for c in changed_play if c.get("render_ms") is not None],
                "png_encode_ms": [float(c.get("png_encode_ms")) for c in changed_play if c.get("png_encode_ms") is not None],
                "base64_ms": [float(c.get("base64_ms")) for c in changed_play if c.get("base64_ms") is not None],
                "worker_total_ms": [float(c.get("worker_total_ms")) for c in changed_play if c.get("worker_total_ms") is not None],
            }
            hb_play = [t for t in heartbeats if play_start_ns <= t <= timestamps.get("playback_end_observed_ns", t)]
            hb_gaps = [(b - a) / 1e6 for a, b in zip(hb_play, hb_play[1:])]
            report["playback"] = {
                "total_frames": total_frames, "last_frame": last_frame, "epoch": playback_epoch,
                "epochs_observed_in_playback_acks": sorted({int(a["ticket"]["epoch"]) for a in acks if a.get("ticket", {}).get("epoch") is not None}),
                "host_formal_displayed_count_observed": None if host is None else getattr(host, "_formal_displayed_count", None),
                "previewChanged_count_playback": len(changed_play),
                "react_ack_count_playback": len(acks),
                "changed_jobs_without_ack": sorted(set(c.get("ticket", {}).get("job_id") for c in changed_play) - set(ack_to_job)),
                "changed_frames_without_ack": sorted({
                    int(c["ticket"]["frame"]) for c in changed_play
                    if c.get("ticket", {}).get("job_id") not in set(ack_to_job)
                    and c.get("ticket", {}).get("frame") is not None
                }),
                "effective_react_ack_fps_from_ack_intervals": round(eff_fps, 3) if eff_fps is not None else None,
                "ack_interval_ms": summarize(ack_gaps),
                "request_to_react_ack_ms": summarize(latencies),
                "host_changed_recv_to_react_ack_ms": summarize(emit_to_ack),
                "request_to_host_changed_recv_ms": summarize(request_to_changed),
                "request_to_react_ack_minus_worker_total_ms": summarize(worker_minus),
                "worker_requested_reported_ms": {k: summarize(v) for k, v in worker_fields.items()},
                "clock_lag_frames": summarize([float(a["clock_lag_frames"]) for a in acks if a.get("clock_lag_frames") is not None]),
                "frames_started": sorted({int(a["ticket"]["frame"]) for a in acks}),
                "displayed_acks": acks,
                "preview_changed": [
                    {k: v for k, v in c.items() if k != "data_url"} for c in changed_play
                ],
            }
            report["gui_heartbeat_20ms"] = {"ticks": len(hb_play), "interval_ms": summarize(hb_gaps)}
            report["timing_ms"] = {
                "process_entry_to_show": round((timestamps["show_called_ns"] - entry_ns) / 1e6, 3),
                "show_to_first_formal_ack": round((timestamps["initial_formal_ack_host_ns"] - timestamps["show_called_ns"]) / 1e6, 3),
                "process_entry_to_first_formal_ack": round((timestamps["initial_formal_ack_host_ns"] - entry_ns) / 1e6, 3),
                "settle_pump_before_play": INITIAL_SETTLE_PUMP_MS,
                "play_command_to_first_play_ack": round((float(first_play_ack["ack"]["host_ack_at"]) * 1e9 - timestamps["play_request_ns"]) / 1e6, 3),
                "play_request_to_first_play_ack_observed": round((timestamps["first_play_ack_recv_ns"] - timestamps["play_request_ns"]) / 1e6, 3) if "first_play_ack_recv_ns" in timestamps else None,
                "first_play_ack_to_playback_end_ack": round((timestamps["playback_end_ack_host_ns"] - float(first_play_ack["ack"]["host_ack_at"]) * 1e9) / 1e6, 3),
                "playback_started_to_first_play_ack": round((float(first_play_ack["ack"]["host_ack_at"]) * 1e9 - t0_ns) / 1e6, 3),
                "play_request_to_playback_end_ack": round((timestamps["playback_end_ack_host_ns"] - timestamps["play_request_ns"]) / 1e6, 3),
                "first_play_ack_to_end_observed": round((timestamps["playback_end_observed_ns"] - float(first_play_ack["ack"]["host_ack_at"]) * 1e9) / 1e6, 3),
                "playback_target_duration_ms": round(last_frame / TARGET_FPS * 1000.0, 3),
                "playback_end_ack_minus_target_ms": round((timestamps["playback_end_ack_host_ns"] - timestamps["play_request_ns"]) / 1e6 - last_frame / TARGET_FPS * 1000.0, 3),
                "post_end_pump_ms": POST_END_PUMP_MS,
            }
            report["timestamps"]["first_play_ack_host_ns"] = int(round(float(first_play_ack["ack"]["host_ack_at"]) * 1e9))
        # timestamps for cross-process overlap (these are all perf_counter_ns from same system clock)
        report["preview_playback_complete"] = bool(
            failure is None and final_ack is not None and timestamps.get("playback_end_ack_host_ns") is not None
        )
    args_out = out_path
    args_out.parent.mkdir(parents=True, exist_ok=True)
    args_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "phase": phase, "out": str(out_path), "failure": failure,
        "timing_ms": report.get("timing_ms"), "playback": {k: v for k, v in report.get("playback", {}).items() if k not in ("displayed_acks", "preview_changed")},
        "gui_heartbeat_20ms": report.get("gui_heartbeat_20ms"), "cleanup": report.get("cleanup"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report.get("preview_playback_complete") else 1


# ---------------------------------------------------------------------------
# Parent orchestrator.
# ---------------------------------------------------------------------------

def _ui_command(phase: str, out_path: Path) -> list[str]:
    return [sys.executable, str(Path(__file__).resolve()), "--ui-child", phase, "--ui-out", str(out_path)]


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except BaseException:
        return None


def _ffplay_pids() -> set[int]:
    return {r["pid"] for r in snapshot_processes() if r["name"].lower() == "ffplay.exe"}


def ui_metrics(report: dict | None) -> dict | None:
    if not report:
        return None
    playback = {
        k: v for k, v in report.get("playback", {}).items()
        if k not in ("displayed_acks", "preview_changed", "frames_started")
    }
    return {
        "preview_playback_complete": report.get("preview_playback_complete"),
        "failure": report.get("failure"),
        "pipeline_initial": report.get("pipeline_initial"),
        "timing_ms": report.get("timing_ms"),
        "playback": playback,
        "gui_heartbeat_20ms": report.get("gui_heartbeat_20ms"),
        "coordinator_snapshot_pre_close": report.get("coordinator_snapshot_pre_close"),
        "dom_dataset": report.get("dom_dataset"),
        "old_audio_monitor_status_before_play": report.get("old_audio_monitor_status_before_play"),
        "old_audio_monitor_status_after_play": report.get("old_audio_monitor_status_after_play"),
        "cleanup": report.get("cleanup"),
        "self_resources": report.get("self_resources"),
    }


def numeric_delta(before, after):
    if isinstance(before, (int, float)) and not isinstance(before, bool) and isinstance(after, (int, float)) and not isinstance(after, bool):
        return round(after - before, 6)
    if isinstance(before, dict) and isinstance(after, dict):
        out = {}
        for key in sorted(set(before) & set(after)):
            value = numeric_delta(before[key], after[key])
            if value is not None:
                out[key] = value
        return out or None
    return None


def parent_main(phase: str, args) -> int:
    env = os.environ.copy()
    started_ns = time.perf_counter_ns()
    started_utc = datetime.now(timezone.utc).isoformat()
    final: dict = {
        "schema": "mediastudio.m2_rt_c2a.v1",
        "purpose": "A: source .venv real production TimelineWindow preview-only; B: same preview during archived installed-state S1 audio playback",
        "scope": {
            "source_venv_ui_not_installed_wheel_ui": True,
            "video_only_project_old_wav_audio_suppressed": True,
            "physical_display_or_photodiode": "not_measured",
            "audio_device_underrun_or_av_sync": "not_measured",
            "formal_threshold_or_pass": False,
            "paired_single_runs_not_stability": True,
        },
        "started_utc": started_utc,
        "orchestrator": {
            "script": str(Path(__file__).resolve()), "sha256": sha256_file(Path(__file__).resolve()),
            "python_executable": sys.executable, "python": sys.version, "pid": os.getpid(),
            "platform": platform.platform(), "cpu_count": os.cpu_count(), "cwd": os.getcwd(),
            "env_TEMP": env.get("TEMP"), "env_TMP": env.get("TMP"),
            "env_MEDIASTUDIO_RUNTIME_DIR": env.get("MEDIASTUDIO_RUNTIME_DIR"), "env_PYTHONPATH": env.get("PYTHONPATH"),
        },
        "configuration": {
            "archived_bench_project": str(ARCHIVED_BENCH_PROJECT), "archived_bench_project_sha256": sha256_file(ARCHIVED_BENCH_PROJECT),
            "s1_driver": str(ARCHIVED_S1_DRIVER), "s1_driver_sha256": sha256_file(ARCHIVED_S1_DRIVER),
            "preview_width": PREVIEW_WIDTH, "window_width": WINDOW_WIDTH, "window_height": WINDOW_HEIGHT,
            "preview_pipeline": PREVIEW_PIPELINE, "preview_encoder": PREVIEW_ENCODER,
            "expected_frames": EXPECTED_FRAMES, "target_fps": TARGET_FPS,
            "installed_python": str(Path(args.installed_python).resolve()) if args.installed_python else None,
            "installed_python_exists": bool(args.installed_python and Path(args.installed_python).is_file()),
        },
        "checks": {},
        "failure": None,
    }

    def spawn_ui(ui_phase: str, out_path: Path) -> tuple[subprocess.Popen, object, object]:
        stdout_file = tempfile.TemporaryFile()
        stderr_file = tempfile.TemporaryFile()
        proc = subprocess.Popen(
            _ui_command(ui_phase, out_path), cwd=str(ROOT), env=env,
            stdin=subprocess.DEVNULL, stdout=stdout_file, stderr=stderr_file,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc, stdout_file, stderr_file

    def finish_log(stream) -> str:
        try:
            stream.seek(0)
            txt = stream.read().decode("utf-8", errors="replace")
            stream.close()
            return txt[-5000:]
        except BaseException:
            return ""

    ui_proc = stdout_file = stderr_file = None
    audio_proc = audio_out_file = audio_err_file = None
    baseline = concurrent_ui = audio_report = None
    baseline_monitor = concurrent_monitor = None
    detection = {"existing_ffplay_pids_before_audio": [], "stable_new_ffplay_pids": [], "transient_ignored": [], "observed_candidates": []}
    timestamps: dict[str, int] = {}
    baseline_stdout = baseline_stderr = concurrent_ui_stdout = concurrent_ui_stderr = ""
    audio_stdout = audio_stderr = ""
    ui_rc = audio_rc = None
    try:
        # ---------- A: preview-only fresh UI child ----------
        for p in (BASELINE_OUT, CONCURRENT_UI_OUT, CONCURRENT_AUDIO_OUT, RESULT_OUT):
            if p.exists():
                raise FileExistsError(f"refusing to overwrite existing evidence: {p}")
        timestamps["baseline_ui_spawn_ns"] = time.perf_counter_ns()
        ui_proc, stdout_file, stderr_file = spawn_ui("baseline", BASELINE_OUT)
        baseline_monitor = wait_and_monitor(ui_proc, {"ui": ui_proc.pid}, UI_CHILD_TIMEOUT_S)
        ui_rc = ui_proc.returncode
        timestamps["baseline_ui_exit_ns"] = time.perf_counter_ns()
        baseline_stdout = finish_log(stdout_file); baseline_stderr = finish_log(stderr_file)
        baseline = _read_json(BASELINE_OUT)
        final["baseline"] = {
            "path": str(BASELINE_OUT), "sha256": sha256_file(BASELINE_OUT) if BASELINE_OUT.is_file() else None,
            "ui_returncode": ui_rc, "ui_stdout_tail": baseline_stdout, "ui_stderr_tail": baseline_stderr,
            "ui": baseline,
            "resource_monitor_timed_out": baseline_monitor["timed_out"],
            "resource_wall_s": baseline_monitor["elapsed_wall_s"],
            "resource_summary": summarize_resource_samples(baseline_monitor["samples"]),
            "resource_samples": baseline_monitor["samples"],
        }
        if baseline is None or not baseline.get("preview_playback_complete") or ui_rc != 0:
            raise RuntimeError(f"preview-only baseline failed: ui_rc={ui_rc} report_failure={None if baseline is None else baseline.get('failure')}")
        # baseline must not have started old WAV ffplay/monitor
        if not baseline.get("cleanup", {}).get("host_old_audio_monitor_proc_is_none", False):
            raise RuntimeError("preview-only baseline started the old audio monitor unexpectedly")

        # ---------- B: audio driver + fresh UI child ----------
        if not args.installed_python or not Path(args.installed_python).is_file():
            raise FileNotFoundError("--installed-python must point to the installed-state venv python for S1 audio")
        existing = sorted(_ffplay_pids())
        detection["existing_ffplay_pids_before_audio"] = existing
        timestamps["audio_spawn_ns"] = time.perf_counter_ns()
        audio_out_file = tempfile.TemporaryFile(); audio_err_file = tempfile.TemporaryFile()
        audio_proc = subprocess.Popen(
            [str(Path(args.installed_python)), str(ARCHIVED_S1_DRIVER), "--out", str(CONCURRENT_AUDIO_OUT)],
            cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL, stdout=audio_out_file, stderr=audio_err_file,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        first_seen: dict[int, int] = {}
        seen_candidates: set[int] = set()
        ignored: set[int] = set()
        stable_ns = int(FFPLAY_DETECT_STABLE_S * 1e9)
        deadline = timestamps["audio_spawn_ns"] + int(AUDIO_DETECT_TIMEOUT_S * 1e9)
        stable_pids: list[int] = []
        while True:
            now = time.perf_counter_ns()
            if audio_proc.poll() is not None:
                break
            current = _ffplay_pids()
            for pid in sorted(current - set(existing)):
                if pid not in first_seen and pid not in ignored:
                    first_seen[pid] = now
                    seen_candidates.add(pid)
            for pid in list(first_seen):
                if pid not in current:
                    ignored.add(pid)
                    del first_seen[pid]
            stable_pids = sorted(pid for pid, seen in first_seen.items() if now - seen >= stable_ns)
            if stable_pids:
                detection["stable_new_ffplay_pids"] = stable_pids
                detection["first_seen_offsets_ms"] = {str(pid): round((first_seen[pid] - timestamps["audio_spawn_ns"]) / 1e6, 3) for pid in stable_pids}
                timestamps["ffplay_first_seen_ns"] = first_seen[stable_pids[0]]
                timestamps["ffplay_detected_stable_ns"] = now
                break
            if now >= deadline:
                break
            time.sleep(0.01)
        detection["observed_candidates"] = sorted(seen_candidates)
        detection["transient_ignored"] = sorted(ignored)
        detection["stable_required_alive_ms"] = FFPLAY_DETECT_STABLE_S * 1000.0
        if not stable_pids:
            raise TimeoutError("did not detect a real ffplay from S1 within timeout")
        ffplay_pid = stable_pids[0]
        # Fresh UI child for B, while actual audio ffplay is alive.
        timestamps["concurrent_ui_spawn_ns"] = time.perf_counter_ns()
        ui_proc, stdout_file, stderr_file = spawn_ui("concurrent", CONCURRENT_UI_OUT)
        # Monitor both UI and audio trees until the UI child exits, also track ffplay lifetime.
        monitor_t0_ns = time.perf_counter_ns()
        samples = []
        ffplay_last_seen_ns = timestamps["ffplay_first_seen_ns"]
        ui_timed_out = False
        while True:
            now = time.perf_counter_ns()
            samples.append(take_resource_sample({"ui": ui_proc.pid, "audio": audio_proc.pid}, monitor_t0_ns))
            if ffplay_pid in _ffplay_pids():
                ffplay_last_seen_ns = now
            if ui_proc.poll() is not None:
                break
            if now - monitor_t0_ns >= int(UI_CHILD_TIMEOUT_S * 1e9):
                ui_timed_out = True
                ui_proc.kill()
                break
            time.sleep(SAMPLE_INTERVAL_S)
        try:
            ui_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ui_proc.kill(); ui_proc.wait(timeout=5); ui_timed_out = True
        ui_rc = ui_proc.returncode
        timestamps["concurrent_ui_exit_ns"] = time.perf_counter_ns()
        concurrent_ui_stdout = finish_log(stdout_file); concurrent_ui_stderr = finish_log(stderr_file)
        audio_alive_when_ui_exited = audio_proc.poll() is None
        concurrent_monitor = {"samples": samples, "timed_out": ui_timed_out, "elapsed_wall_s": round((time.perf_counter_ns() - monitor_t0_ns) / 1e9, 6)}
        concurrent_ui = _read_json(CONCURRENT_UI_OUT)
        # Wait for audio participant to finish (it normally outlives the 12 s preview).
        try:
            audio_proc.wait(timeout=AUDIO_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            audio_proc.kill(); audio_proc.wait(timeout=5)
        audio_rc = audio_proc.returncode
        timestamps["audio_exit_ns"] = time.perf_counter_ns()
        audio_stdout = finish_log(audio_out_file); audio_stderr = finish_log(audio_err_file)
        audio_report = _read_json(CONCURRENT_AUDIO_OUT)
        audio_ffplay_pid = (audio_report or {}).get("ffplay", {}).get("pid")
        audio_ffplay_declared_ok = bool(audio_ffplay_pid is not None and ffplay_pid == audio_ffplay_pid)
        # Stage timestamps from the UI child are perf_counter_ns in this same boot.
        ui_ts = (concurrent_ui or {}).get("timestamps", {})
        play_start_abs = ui_ts.get("playback_started_host_ns")
        play_end_ack_abs = ui_ts.get("playback_end_ack_host_ns")
        actual_overlap_ns = None
        if play_start_abs and play_end_ack_abs:
            overlap_start = max(play_start_abs, timestamps["ffplay_first_seen_ns"])
            overlap_end = min(play_end_ack_abs, ffplay_last_seen_ns)
            actual_overlap_ns = max(0, overlap_end - overlap_start)
        final["concurrent"] = {
            "ui_path": str(CONCURRENT_UI_OUT),
            "ui_sha256": sha256_file(CONCURRENT_UI_OUT) if CONCURRENT_UI_OUT.is_file() else None,
            "audio_path": str(CONCURRENT_AUDIO_OUT),
            "audio_sha256": sha256_file(CONCURRENT_AUDIO_OUT) if CONCURRENT_AUDIO_OUT.is_file() else None,
            "ui_returncode": ui_rc, "audio_returncode": audio_rc,
            "ui_stdout_tail": concurrent_ui_stdout, "ui_stderr_tail": concurrent_ui_stderr,
            "audio_stdout_tail": audio_stdout, "audio_stderr_tail": audio_stderr,
            "ui": concurrent_ui,
            "audio": audio_report,
            "old_audio_monitor_proc_is_none_during_ui": (concurrent_ui or {}).get("cleanup", {}).get("host_old_audio_monitor_proc_is_none"),
            "detection": detection, "actual_ffplay_pid_from_audio_report": audio_ffplay_pid,
            "detected_pid_matches_audio_report": audio_ffplay_declared_ok,
            "audio_alive_when_ui_child_exited": audio_alive_when_ui_exited,
            "ui_playback_start_abs_ns": play_start_abs, "ui_playback_end_ack_abs_ns": play_end_ack_abs,
            "ffplay_first_seen_abs_ns": timestamps["ffplay_first_seen_ns"],
            "ffplay_last_seen_by_monitor_abs_ns": ffplay_last_seen_ns,
            "ui_playback_start_after_ffplay_first_seen_ms": round((play_start_abs - timestamps["ffplay_first_seen_ns"]) / 1e6, 3) if play_start_abs else None,
            "ffplay_last_seen_after_ui_playback_end_ack_ms": round((ffplay_last_seen_ns - play_end_ack_abs) / 1e6, 3) if play_end_ack_abs else None,
            "overlap_ms": None if actual_overlap_ns is None else round(actual_overlap_ns / 1e6, 3),
            "ui_playback_fits_inside_observed_ffplay_lifetime": bool(play_start_abs and play_end_ack_abs and timestamps["ffplay_first_seen_ns"] <= play_start_abs and play_end_ack_abs <= ffplay_last_seen_ns),
            "resource_monitor_timed_out": concurrent_monitor["timed_out"],
            "resource_wall_s": concurrent_monitor["elapsed_wall_s"],
            "resource_summary": summarize_resource_samples(concurrent_monitor["samples"]),
            "resource_summary_by_group": {g: summarize_resource_samples(concurrent_monitor["samples"], g) for g in ("ui", "audio")},
            "resource_samples": concurrent_monitor["samples"],
        }
        final["timing_ms"] = {
            "baseline_ui_process_wall": round((timestamps["baseline_ui_exit_ns"] - timestamps["baseline_ui_spawn_ns"]) / 1e6, 3),
            "concurrent_audio_spawn_to_ffplay_first_seen": round((timestamps["ffplay_first_seen_ns"] - timestamps["audio_spawn_ns"]) / 1e6, 3),
            "concurrent_audio_spawn_to_ffplay_stable": round((timestamps["ffplay_detected_stable_ns"] - timestamps["audio_spawn_ns"]) / 1e6, 3),
            "concurrent_ffplay_stable_to_ui_spawn": round((timestamps["concurrent_ui_spawn_ns"] - timestamps["ffplay_detected_stable_ns"]) / 1e6, 3),
            "concurrent_audio_spawn_to_ui_spawn": round((timestamps["concurrent_ui_spawn_ns"] - timestamps["audio_spawn_ns"]) / 1e6, 3),
            "concurrent_ui_process_wall": round((timestamps["concurrent_ui_exit_ns"] - timestamps["concurrent_ui_spawn_ns"]) / 1e6, 3),
            "concurrent_audio_process_wall": round((timestamps["audio_exit_ns"] - timestamps["audio_spawn_ns"]) / 1e6, 3),
            "concurrent_ui_exit_before_audio_exit_ms": round((timestamps["audio_exit_ns"] - timestamps["concurrent_ui_exit_ns"]) / 1e6, 3),
        }
        baseline_metrics = ui_metrics(baseline)
        concurrent_ui_metrics = ui_metrics(concurrent_ui)
        if baseline_metrics is not None:
            final["baseline_ui_metrics"] = baseline_metrics
        if concurrent_ui_metrics is not None:
            final["concurrent_ui_metrics"] = concurrent_ui_metrics
        if baseline_metrics is not None and concurrent_ui_metrics is not None:
            final["comparison"] = {}
            for section in (
                "timing_ms", "playback", "gui_heartbeat_20ms",
                "self_resources", "coordinator_snapshot_pre_close",
            ):
                delta = numeric_delta(baseline_metrics.get(section), concurrent_ui_metrics.get(section))
                if delta is not None:
                    final["comparison"][section] = delta
            # Resource samples are kept as separate summaries; do not claim a
            # machine-total. Raw per-process rows remain under resource_summary.
        # ---------- checks and report assembly ----------
        ui_checks = baseline.get("preview_playback_complete") is True and ui_rc == 0
        conc_ui = concurrent_ui or {}
        audio_checks = audio_report is not None and audio_report.get("all_probe_checks_ok") is True
        final["checks"] = {
            "baseline_ui_success": ui_checks,
            "baseline_formal_fast_zlib": (baseline or {}).get("pipeline_initial", {}).get("pipeline") == "formal" and (baseline or {}).get("pipeline_initial", {}).get("preview_encoder") == PREVIEW_ENCODER,
            "baseline_old_audio_monitor_not_started": (baseline or {}).get("cleanup", {}).get("host_old_audio_monitor_proc_is_none") is True,
            "concurrent_ui_success": conc_ui.get("preview_playback_complete") is True and ui_rc == 0,
            "concurrent_formal_fast_zlib": conc_ui.get("pipeline_initial", {}).get("pipeline") == "formal" and conc_ui.get("pipeline_initial", {}).get("preview_encoder") == PREVIEW_ENCODER,
            "concurrent_old_audio_monitor_not_started": conc_ui.get("cleanup", {}).get("host_old_audio_monitor_proc_is_none") is True,
            "audio_driver_returncode_zero": audio_rc == 0,
            "audio_all_checks_ok": audio_checks,
            "audio_detected_pid_matches_report": bool(audio_ffplay_declared_ok),
            "audio_alive_when_ui_child_exited": audio_alive_when_ui_exited is True,
            "ui_playback_fits_inside_observed_ffplay_lifetime": bool(final["concurrent"]["ui_playback_fits_inside_observed_ffplay_lifetime"]),
            "no_ffplay_after": sorted(_ffplay_pids()) == [],
            "no_failure": final.get("failure") is None,
            "no_ui_cleanup_missing": ((baseline or {}).get("cleanup", {}).get("formal_closed_info") or {}).get("thread_finished") is True and ((conc_ui or {}).get("cleanup", {}).get("formal_closed_info") or {}).get("thread_finished") is True,
        }
    except BaseException as exc:
        final["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-8000:]}
        for name, proc in (("ui_child", ui_proc), ("audio_driver", audio_proc)):
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill(); proc.wait(timeout=5)
                except BaseException:
                    pass
        if ui_proc is not None and ui_rc is None:
            ui_rc = ui_proc.poll()
        if audio_proc is not None and audio_rc is None:
            audio_rc = audio_proc.poll()
    finally:
        if stdout_file is not None and not stdout_file.closed:
            try: stdout_file.close()
            except BaseException: pass
        if stderr_file is not None and not stderr_file.closed:
            try: stderr_file.close()
            except BaseException: pass
        if audio_out_file is not None and not audio_out_file.closed:
            try: audio_out_file.close()
            except BaseException: pass
        if audio_err_file is not None and not audio_err_file.closed:
            try: audio_err_file.close()
            except BaseException: pass
    # Make sure partially collected evidence is readable even after a failure.
    if baseline is None and BASELINE_OUT.is_file():
        baseline = _read_json(BASELINE_OUT)
    if concurrent_ui is None and CONCURRENT_UI_OUT.is_file():
        concurrent_ui = _read_json(CONCURRENT_UI_OUT)
    if audio_report is None and CONCURRENT_AUDIO_OUT.is_file():
        audio_report = _read_json(CONCURRENT_AUDIO_OUT)
    if "baseline" not in final and baseline is not None:
        final["baseline"] = {"path": str(BASELINE_OUT), "sha256": sha256_file(BASELINE_OUT), "ui_returncode": ui_rc, "ui": baseline}
    if "concurrent" not in final:
        final["concurrent"] = {
            "ui_path": str(CONCURRENT_UI_OUT), "audio_path": str(CONCURRENT_AUDIO_OUT),
            "ui_returncode": ui_rc, "audio_returncode": audio_rc,
            "ui": concurrent_ui, "audio": audio_report,
        }
    # Remove duplicated embedded raw UI/audio payloads from the summary while retaining paths+hash+summary metrics.
    final["all_c2a_checks_ok"] = bool(final.get("checks") and all(final["checks"].values()) and final.get("failure") is None)
    final["ended_utc"] = datetime.now(timezone.utc).isoformat()
    final["raw_evidence"] = {p.name: {"path": str(p), "sha256": sha256_file(p), "bytes": p.stat().st_size} for p in (BASELINE_OUT, CONCURRENT_UI_OUT, CONCURRENT_AUDIO_OUT) if p.is_file()}
    RESULT_OUT.write_text(json.dumps(final, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"out": str(RESULT_OUT), "all_c2a_checks_ok": final["all_c2a_checks_ok"], "failed": [k for k, v in final.get("checks", {}).items() if not v], "failure": final.get("failure"), "timing_ms": final.get("timing_ms")}, ensure_ascii=False, indent=2))
    return 0 if final["all_c2a_checks_ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M2-RT-C2A baseline/concurrent real TimelineWindow probe")
    parser.add_argument("--ui-child", choices=("baseline", "concurrent"), default=None, help=argparse.SUPPRESS)
    parser.add_argument("--ui-out", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--phase", choices=("all", "baseline", "concurrent"), default="all")
    parser.add_argument("--installed-python", type=Path, default=None, help="installed-state venv python for archived S1 audio driver")
    parser.add_argument("--installed-venv", type=Path, default=None, help="installed-state venv directory; derived python if --installed-python omitted")
    args = parser.parse_args(argv)
    if args.ui_child is not None:
        if args.ui_out is None:
            parser.error("--ui-out is required for internal UI child mode")
        return ui_child_main(args.ui_child, args.ui_out)
    if args.installed_python is None and args.installed_venv is not None:
        args.installed_python = args.installed_venv / "Scripts" / "python.exe"
    # This phase supports the approved paired A -> B sequence only; separate phases exist for diagnostics.
    if args.phase != "all":
        parser.error("approved C2A probe is a paired preview-only A then concurrent B run; use no --phase")
    return parent_main("all", args)


if __name__ == "__main__":
    raise SystemExit(main())
