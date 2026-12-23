#!/usr/bin/env python3
"""M2-RT-C1 orchestrator: preview-only then preview concurrent with M2-RT-S1.

The preview participant is the external installed-wheel MLT renderer helper
(real H.264 assets, no Qt/UI). The audio participant is the already-validated
M2-RT-S1 driver run unchanged as a separate process. This script only launches
and observes them; it does not optimize scheduling or change production code.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
import traceback


DEPLOY_ROOT = Path(__file__).resolve().parent
INSTALLED_PYTHON = DEPLOY_ROOT / "venv" / "Scripts" / "python.exe"
PREVIEW_HELPER = DEPLOY_ROOT / "c1_preview_helper.py"
S1_DRIVER = DEPLOY_ROOT / "m2_rt_s1_wheel_probe.py"
PROJECT_PATH = DEPLOY_ROOT / "fixtures" / "c1" / "bench_12s.project.json"
ASSETS_DIR = DEPLOY_ROOT / "fixtures" / "c1" / "assets"
BASELINE_OUT = DEPLOY_ROOT / "m2_rt_c1_preview_only.json"
PREVIEW_CONCURRENT_OUT = DEPLOY_ROOT / "m2_rt_c1_preview_concurrent.json"
AUDIO_CONCURRENT_OUT = DEPLOY_ROOT / "m2_rt_c1_audio_concurrent.json"
FINAL_OUT = DEPLOY_ROOT / "m2_rt_c1_result.json"
PREVIEW_WIDTH = 640
FRAMES = 360
TARGET_FPS = 30.0
FFPLAY_DETECT_TIMEOUT_S = 20.0
FFPLAY_DETECT_STABLE_S = 1.0
PREVIEW_TIMEOUT_S = 60.0
AUDIO_TIMEOUT_S = 75.0


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


_kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
_kernel32.Process32FirstW.restype = wintypes.BOOL
_kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
_kernel32.Process32NextW.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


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
            rows.append({"pid": int(entry.th32ProcessID), "name": entry.szExeFile})
            ok = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    return rows


def ffplay_pids() -> set[int]:
    return {row["pid"] for row in snapshot_processes() if row["name"].lower() == "ffplay.exe"}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json_if_present(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except BaseException:
        return None


def preview_command(out_path: Path) -> list[str]:
    return [
        str(INSTALLED_PYTHON), str(PREVIEW_HELPER),
        "--project", str(PROJECT_PATH), "--assets-dir", str(ASSETS_DIR),
        "--preview-width", str(PREVIEW_WIDTH), "--frames", str(FRAMES),
        "--target-fps", str(TARGET_FPS), "--out", str(out_path),
    ]


def preview_metrics(report: dict) -> dict:
    schedule = report.get("schedule", {})
    resources = report.get("resources", {})
    compile_ = report.get("compile", {})
    keys_schedule = (
        "frames_rendered", "all_requested_frames_rendered", "target_fps", "target_period_ms",
        "target_duration_ms", "loop_wall_s", "effective_fps", "render_wall_ms",
        "dispatch_minus_target_ms", "finish_minus_target_ms", "frames_started_after_target",
        "frames_completed_after_next_target", "max_consecutive_start_after_target",
        "unique_rgba_sha256_count",
    )
    frames = schedule.get("frames", [])
    target_fps = schedule.get("target_fps")
    t0_ns = schedule.get("t0_perf_counter_ns")
    started_after_next = 0
    max_consecutive_started_after_next = 0
    max_consecutive_finished_after_next = 0
    if frames and target_fps and t0_ns:
        period_ns = 1_000_000_000.0 / target_fps
        run_start_after = 0
        run_finish_after = 0
        for frame in frames:
            index = int(frame["index"])
            next_target_ns = t0_ns + int(round((index + 1) * period_ns))
            if int(frame["start_ns"]) > next_target_ns:
                started_after_next += 1
                run_start_after += 1
                max_consecutive_started_after_next = max(max_consecutive_started_after_next, run_start_after)
            else:
                run_start_after = 0
            if frame.get("finish_after_next_target"):
                run_finish_after += 1
                max_consecutive_finished_after_next = max(max_consecutive_finished_after_next, run_finish_after)
            else:
                run_finish_after = 0
    keys_resources = (
        "cpu_delta_total_s", "cpu_delta_loop_s", "avg_one_core_percent_loop",
        "wall_s_total", "rss_mb_start", "rss_mb_peak_sampled", "rss_mb_end", "rss_samples_count",
    )
    return {
        "all_frames_rendered": report.get("all_frames_rendered"),
        "failure": report.get("failure"),
        "session_closed": report.get("cleanup", {}).get("session_closed"),
        "compile_wall_ms": compile_.get("wall_ms"),
        "compile_cpu_s": compile_.get("cpu_s"),
        "schedule": {
            **{k: schedule.get(k) for k in keys_schedule},
            "frames_started_after_next_target": started_after_next if frames else None,
            "max_consecutive_start_after_next_target": max_consecutive_started_after_next if frames else None,
            "max_consecutive_finish_after_next_target": max_consecutive_finished_after_next if frames else None,
            "started_after_target_note": "target is earliest release time; any positive dispatch delay is counted, not a missed frame",
        },
        "resources": {k: resources.get(k) for k in keys_resources},
    }


def numeric_delta(before, after):
    if isinstance(before, (int, float)) and not isinstance(before, bool) and isinstance(after, (int, float)) and not isinstance(after, bool):
        return round(after - before, 6)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M2-RT-C1 preview-only/concurrent orchestrator")
    parser.add_argument("--phase", choices=("preview-only", "concurrent"), required=True)
    parser.add_argument("--baseline", type=Path, default=BASELINE_OUT)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    env = os.environ.copy()
    base_info = {
        "schema": "mediastudio.m2_rt_c1.v1",
        "purpose": "preview-only vs real S1 audio playback + real-video MLT preview concurrency",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "python_executable": sys.executable,
        "python": sys.version,
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "cwd": os.getcwd(),
        "env_TEMP": env.get("TEMP"),
        "env_TMP": env.get("TMP"),
        "env_MEDIASTUDIO_RUNTIME_DIR": env.get("MEDIASTUDIO_RUNTIME_DIR"),
        "env_PYTHONPATH": env.get("PYTHONPATH"),
        "orchestrator_script": {"path": str(Path(__file__).resolve()), "sha256": sha256_file(Path(__file__).resolve())},
        "preview_helper": {"path": str(PREVIEW_HELPER.resolve()), "sha256": sha256_file(PREVIEW_HELPER)},
        "audio_s1_driver": {"path": str(S1_DRIVER.resolve()), "sha256": sha256_file(S1_DRIVER)},
        "configuration": {
            "project": str(PROJECT_PATH.resolve()), "project_sha256": sha256_file(PROJECT_PATH),
            "assets": {p.name: {"path": str(p.resolve()), "sha256": sha256_file(p), "size_bytes": p.stat().st_size} for p in sorted(ASSETS_DIR.glob("*")) if p.is_file()},
            "preview_width_requested": PREVIEW_WIDTH, "frames": FRAMES, "target_fps": TARGET_FPS,
        },
        "scope": {
            "real_mlt_video_decode_and_rgba_render": True,
            "production_qt_webengine_react_ui": False,
            "formal_quality_threshold": False,
            "device_underrun_or_av_sync": "not_measured",
            "note": "Only preview helper CPU/RSS has a same-run baseline. Audio integrity is checked; audio CPU/RSS baseline was not collected in S1.",
        },
    }

    if args.phase == "preview-only":
        out = args.out or BASELINE_OUT
        helper_stdout = helper_stderr = None
        helper_pid = helper_rc = None
        launch_error = None
        started = time.perf_counter_ns()
        try:
            helper = subprocess.Popen(
                preview_command(out), cwd=str(DEPLOY_ROOT), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            helper_pid = helper.pid
            helper_stdout, helper_stderr = helper.communicate(timeout=PREVIEW_TIMEOUT_S)
            helper_rc = helper.returncode
        except BaseException as exc:
            launch_error = f"{type(exc).__name__}: {exc}"
            try:
                if "helper" in locals() and helper.poll() is None:
                    helper.kill()
                    helper.wait(timeout=5)
                    helper_rc = helper.returncode
            except BaseException:
                pass
        elapsed = (time.perf_counter_ns() - started) / 1_000_000_000
        helper_report = read_json_if_present(out)
        result = {
            **base_info,
            "phase": "preview-only",
            "output": str(out),
            "helper": {
                "pid": helper_pid, "returncode": helper_rc, "elapsed_wall_s": round(elapsed, 6),
                "stdout_tail": (helper_stdout or b"").decode("utf-8", errors="replace")[-4000:],
                "stderr_tail": (helper_stderr or b"").decode("utf-8", errors="replace")[-4000:],
                "launch_error": launch_error,
            },
            "helper_report": helper_report,
            "all_c1_phase_checks_ok": bool(helper_report and helper_report.get("all_frames_rendered") is True and helper_rc == 0 and launch_error is None),
        }
        # Preserve the helper's full raw report at --out. When --out is custom,
        # the helper writes there directly; this return code gates the phase.
        print(json.dumps({
            "phase": "preview-only", "output": str(out), "all_c1_phase_checks_ok": result["all_c1_phase_checks_ok"],
            "helper_rc": helper_rc, "elapsed_wall_s": round(elapsed, 6),
            "metrics": preview_metrics(helper_report) if helper_report else None,
        }, ensure_ascii=False, indent=2))
        return 0 if result["all_c1_phase_checks_ok"] else 1

    # concurrent phase
    baseline = read_json_if_present(args.baseline)
    final = {
        **base_info,
        "phase": "concurrent",
        "baseline_path": str(args.baseline.resolve()),
        "baseline_summary": preview_metrics(baseline) if baseline else None,
        "baseline_sha256": sha256_file(args.baseline) if args.baseline.is_file() else None,
        "concurrent_preview_path": str(PREVIEW_CONCURRENT_OUT),
        "audio_result_path": str(AUDIO_CONCURRENT_OUT),
        "checks": {},
        "failure": None,
    }
    audio_proc = preview_proc = None
    audio_stdout = audio_stderr = preview_stdout = preview_stderr = b""
    audio_rc = preview_rc = None
    preview_timed_out = audio_timed_out = False
    detection = {"existing_ffplay_pids_before_audio": None, "new_ffplay_pids": [], "detected": False}
    timestamps = {}
    try:
        if not baseline or not baseline.get("all_frames_rendered"):
            raise RuntimeError("valid preview-only baseline JSON is required before the concurrent phase")
        if not INSTALLED_PYTHON.is_file():
            raise FileNotFoundError(str(INSTALLED_PYTHON))
        existing = sorted(ffplay_pids())
        detection["existing_ffplay_pids_before_audio"] = existing
        timestamps["audio_spawn_ns"] = time.perf_counter_ns()
        audio_proc = subprocess.Popen(
            [str(INSTALLED_PYTHON), str(S1_DRIVER), "--out", str(AUDIO_CONCURRENT_OUT)],
            cwd=str(DEPLOY_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        deadline = timestamps["audio_spawn_ns"] + int(FFPLAY_DETECT_TIMEOUT_S * 1_000_000_000)
        first_seen: dict[int, int] = {}
        seen_candidates: set[int] = set()
        transient_ignored: set[int] = set()
        stable_ns = int(FFPLAY_DETECT_STABLE_S * 1_000_000_000)
        while True:
            now = time.perf_counter_ns()
            if audio_proc.poll() is not None:
                break
            current = ffplay_pids()
            for pid in sorted(current - set(existing)):
                if pid not in first_seen and pid not in transient_ignored:
                    first_seen[pid] = now
                    seen_candidates.add(pid)
            for pid in list(first_seen):
                if pid not in current:
                    transient_ignored.add(pid)
                    del first_seen[pid]
            stable = sorted(pid for pid, seen_at in first_seen.items() if now - seen_at >= stable_ns)
            if stable:
                detection["new_ffplay_pids"] = stable
                detection["first_seen_offsets_ms"] = {
                    str(pid): round((first_seen[pid] - timestamps["audio_spawn_ns"]) / 1_000_000, 3)
                    for pid in stable
                }
                detection["detected"] = True
                timestamps["ffplay_first_seen_ns"] = first_seen[stable[0]]
                timestamps["ffplay_detected_ns"] = now
                break
            if now >= deadline:
                break
            time.sleep(0.01)
        detection["observed_new_ffplay_pids"] = sorted(seen_candidates)
        detection["transient_ffplay_pids_ignored"] = sorted(transient_ignored)
        detection["stable_required_alive_ms"] = FFPLAY_DETECT_STABLE_S * 1000.0
        if not detection["detected"]:
            raise RuntimeError("ffplay was not detected from the S1 audio driver within timeout")
        preview_proc = subprocess.Popen(
            preview_command(PREVIEW_CONCURRENT_OUT), cwd=str(DEPLOY_ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        timestamps["preview_spawn_ns"] = time.perf_counter_ns()
        try:
            preview_stdout, preview_stderr = preview_proc.communicate(timeout=PREVIEW_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            preview_timed_out = True
            preview_proc.kill()
            preview_stdout, preview_stderr = preview_proc.communicate(timeout=10)
        preview_rc = preview_proc.returncode
        timestamps["preview_exit_ns"] = time.perf_counter_ns()
        final["audio_still_alive_when_preview_exited"] = audio_proc.poll() is None
        try:
            audio_stdout, audio_stderr = audio_proc.communicate(timeout=AUDIO_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            audio_timed_out = True
            audio_proc.kill()
            audio_stdout, audio_stderr = audio_proc.communicate(timeout=10)
        audio_rc = audio_proc.returncode
        timestamps["audio_exit_ns"] = time.perf_counter_ns()
        final["after_processes"] = {
            "ffplay_pids_remaining_after": sorted(ffplay_pids()),
            "preview_helper_exited": preview_proc.poll() is not None,
            "audio_driver_exited": audio_proc.poll() is not None,
        }
    except BaseException as exc:
        final["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-8000:]}
        for name, proc in (("preview_helper", preview_proc), ("audio_driver", audio_proc)):
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except BaseException:
                    pass
        if audio_proc is not None and audio_proc.poll() is not None and not audio_stdout and audio_proc.stdout is not None:
            try:
                audio_stdout, audio_stderr = audio_proc.communicate(timeout=5)
            except BaseException:
                pass
        if preview_proc is not None and preview_proc.poll() is not None and not preview_stdout and preview_proc.stdout is not None:
            try:
                preview_stdout, preview_stderr = preview_proc.communicate(timeout=5)
            except BaseException:
                pass
        if audio_rc is None and audio_proc is not None:
            audio_rc = audio_proc.poll()
        if preview_rc is None and preview_proc is not None:
            preview_rc = preview_proc.poll()

    baseline_metrics = preview_metrics(baseline) if baseline else None
    concurrent_report = read_json_if_present(PREVIEW_CONCURRENT_OUT)
    audio_report = read_json_if_present(AUDIO_CONCURRENT_OUT)
    concurrent_metrics = preview_metrics(concurrent_report) if concurrent_report else None
    detected_ffplay_pids = detection.get("new_ffplay_pids") or []
    audio_report_ffplay_pid = (audio_report or {}).get("ffplay", {}).get("pid")
    detected_pid_matches_audio = bool(audio_report_ffplay_pid is not None and detected_ffplay_pids == [audio_report_ffplay_pid])

    deltas = {}
    if baseline_metrics and concurrent_metrics:
        for section in ("schedule", "resources"):
            b = baseline_metrics.get(section, {})
            c = concurrent_metrics.get(section, {})
            d = {}
            for key in sorted(set(b) | set(c)):
                if isinstance(b.get(key), (int, float)) and isinstance(c.get(key), (int, float)) and not isinstance(b.get(key), bool) and not isinstance(c.get(key), bool):
                    d[key] = numeric_delta(b[key], c[key])
                elif isinstance(b.get(key), dict) and isinstance(c.get(key), dict):
                    if key == "render_wall_ms" or key in ("dispatch_minus_target_ms", "finish_minus_target_ms"):
                        d[key] = {sub: numeric_delta(b[key].get(sub), c[key].get(sub)) for sub in ("median", "p95", "max")}
            deltas[section] = d
    audio_timing = audio_report.get("timing_ms", {}) if audio_report else {}
    audio_actual = audio_report.get("actual", {}) if audio_report else {}
    baseline_helper_ok = baseline is not None and baseline.get("script", {}).get("sha256") == base_info["preview_helper"]["sha256"]
    baseline_input_ok = bool(
        baseline is not None
        and baseline.get("input", {}).get("project_sha256") == base_info["configuration"]["project_sha256"]
        and baseline.get("input", {}).get("preview_width_requested") == PREVIEW_WIDTH
        and baseline.get("input", {}).get("frames_requested") == FRAMES
        and baseline.get("input", {}).get("target_fps") == TARGET_FPS
    )
    concurrent_helper_ok = bool(
        concurrent_report is not None
        and concurrent_report.get("script", {}).get("sha256") == base_info["preview_helper"]["sha256"]
    )
    concurrent_input_ok = bool(
        concurrent_report is not None
        and concurrent_report.get("input", {}).get("project_sha256") == base_info["configuration"]["project_sha256"]
        and concurrent_report.get("input", {}).get("preview_width_requested") == PREVIEW_WIDTH
        and concurrent_report.get("input", {}).get("frames_requested") == FRAMES
        and concurrent_report.get("input", {}).get("target_fps") == TARGET_FPS
    )
    final.update({
        "detection": detection,
        "detected_ffplay_pid_matches_audio_report": detected_ffplay_pids == [audio_report_ffplay_pid],
        "audio_report_ffplay_pid": audio_report_ffplay_pid,
        "timing_ms": {
            "audio_spawn_to_ffplay_detected": round((timestamps.get("ffplay_detected_ns", 0) - timestamps.get("audio_spawn_ns", 0)) / 1_000_000, 3) if timestamps.get("ffplay_detected_ns") else None,
            "audio_spawn_to_ffplay_first_seen": round((timestamps.get("ffplay_first_seen_ns", 0) - timestamps.get("audio_spawn_ns", 0)) / 1_000_000, 3) if timestamps.get("ffplay_first_seen_ns") else None,
            "audio_spawn_to_preview_spawn": round((timestamps.get("preview_spawn_ns", 0) - timestamps.get("audio_spawn_ns", 0)) / 1_000_000, 3) if timestamps.get("preview_spawn_ns") else None,
            "preview_wall_s": round((timestamps.get("preview_exit_ns", 0) - timestamps.get("preview_spawn_ns", 0)) / 1_000_000_000, 6) if timestamps.get("preview_spawn_ns") and timestamps.get("preview_exit_ns") else None,
            "audio_wall_s": round((timestamps.get("audio_exit_ns", 0) - timestamps.get("audio_spawn_ns", 0)) / 1_000_000_000, 6) if timestamps.get("audio_exit_ns") else None,
        },
        "baseline_metrics": baseline_metrics,
        "concurrent_metrics": concurrent_metrics,
        "comparison": {
            "delta_concurrent_minus_baseline": deltas,
            "audio_bytes_read": audio_actual.get("bytes_read_from_reader"),
            "audio_payload_bytes_written": audio_actual.get("payload_bytes_written_to_ffplay_stdin"),
            "audio_sha256": audio_actual.get("actual_pcm_sha256"),
            "audio_oracle_sha256": audio_actual.get("oracle_sha256"),
            "audio_all_probe_checks_ok": audio_report.get("all_probe_checks_ok") if audio_report else None,
            "audio_ffplay_returncode": audio_report.get("ffplay_exit", {}).get("returncode") if audio_report else None,
            "audio_timing_ms": {k: audio_timing.get(k) for k in (
                "start_call_to_handle_return", "prebuffer_wait_s", "ffplay_wall_s", "start_call_to_ffplay_exit",
            )},
        },
        "checks": {
            "valid_preview_only_baseline": baseline_metrics is not None and baseline_metrics.get("all_frames_rendered") is True,
            "baseline_uses_same_preview_helper": baseline_helper_ok,
            "baseline_input_matches": baseline_input_ok,
            "ffplay_detected_during_audio_run": detection.get("detected") is True,
            "detected_ffplay_pid_matches_audio_report": detected_pid_matches_audio,
            "preview_helper_returncode_zero": preview_rc == 0,
            "preview_no_timeout": preview_timed_out is False,
            "preview_all_frames_rendered": concurrent_metrics is not None and concurrent_metrics.get("all_frames_rendered") is True,
            "preview_session_closed": concurrent_metrics is not None and concurrent_metrics.get("session_closed") is True,
            "preview_real_frames_vary": concurrent_metrics is not None and (concurrent_metrics.get("schedule", {}).get("unique_rgba_sha256_count") or 0) > 1,
            "concurrent_uses_same_preview_helper": concurrent_helper_ok,
            "concurrent_input_matches": concurrent_input_ok,
            "audio_driver_returncode_zero": audio_rc == 0,
            "audio_no_timeout": audio_timed_out is False,
            "audio_all_checks_ok": audio_report is not None and audio_report.get("all_probe_checks_ok") is True,
            "audio_bytes_equal_expected": audio_actual.get("bytes_read_from_reader") == 5_760_000 and audio_actual.get("payload_bytes_written_to_ffplay_stdin") == 5_760_000,
            "audio_sha_matches": bool(audio_actual.get("actual_pcm_sha256")) and audio_actual.get("actual_pcm_sha256") == audio_actual.get("oracle_sha256"),
            "audio_ffplay_returncode_zero": (audio_report or {}).get("ffplay_exit", {}).get("returncode") == 0,
            "audio_still_alive_when_preview_exited": final.get("audio_still_alive_when_preview_exited") is True,
            "no_ffplay_processes_remaining": sorted(ffplay_pids()) == [],
            "no_failure": final.get("failure") is None,
        },
        "process_exit": {
            "preview_returncode": preview_rc, "preview_timed_out": preview_timed_out,
            "audio_driver_returncode": audio_rc, "audio_timed_out": audio_timed_out,
            "audio_still_alive_when_preview_exited": final.get("audio_still_alive_when_preview_exited"),
            "preview_stdout_tail": preview_stdout.decode("utf-8", errors="replace")[-4000:],
            "preview_stderr_tail": preview_stderr.decode("utf-8", errors="replace")[-4000:],
            "audio_stdout_tail": audio_stdout.decode("utf-8", errors="replace")[-4000:],
            "audio_stderr_tail": audio_stderr.decode("utf-8", errors="replace")[-4000:],
        },
    })
    final["all_c1_checks_ok"] = bool(final["checks"] and all(final["checks"].values()))
    final["ended_utc"] = datetime.now(timezone.utc).isoformat()
    final["raw_paths"] = {
        "preview_only": str(args.baseline.resolve()),
        "concurrent_preview": str(PREVIEW_CONCURRENT_OUT),
        "concurrent_audio": str(AUDIO_CONCURRENT_OUT),
    }
    final["raw_sha256"] = {
        "preview_only": final["baseline_sha256"],
        "concurrent_preview": sha256_file(PREVIEW_CONCURRENT_OUT) if PREVIEW_CONCURRENT_OUT.is_file() else None,
        "concurrent_audio": sha256_file(AUDIO_CONCURRENT_OUT) if AUDIO_CONCURRENT_OUT.is_file() else None,
    }
    out = args.out or FINAL_OUT
    out.write_text(json.dumps(final, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "out": str(out), "all_c1_checks_ok": final["all_c1_checks_ok"],
        "checks_false": [k for k, v in final["checks"].items() if not v],
        "failure": final.get("failure"), "timing_ms": final.get("timing_ms"),
        "baseline": baseline_metrics, "concurrent": concurrent_metrics,
        "comparison": final.get("comparison"),
        "process_exit_rc": {"preview": preview_rc, "audio": audio_rc},
    }, ensure_ascii=False, indent=2))
    return 0 if final["all_c1_checks_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
