#!/usr/bin/env python3
"""M2-RT-C1 real-video preview helper (installed wheel, no Qt/UI).

Loads a real H.264 project from the external fixture, compiles it through the
installed wheel's MltProjectCompiler, and pulls 30-fps-targeted RGBA frames
with MltProjectSession.render. It does not import MediaStudio source or start
any audio process; the C1 orchestrator runs it alone (baseline) and while the
already-validated S1 audio driver is playing (concurrent).
"""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import ctypes
from ctypes import wintypes
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import statistics
import sys
import time
import traceback


SCRIPT_START_NS = time.perf_counter_ns()
SCRIPT_CPU_START = time.process_time()
DEPLOY_ROOT = Path(__file__).resolve().parent
SITE_PACKAGES = Path(sys.prefix).resolve() / "Lib" / "site-packages"
DEFAULT_PROJECT = DEPLOY_ROOT / "fixtures" / "c1" / "bench_12s.project.json"
DEFAULT_ASSETS = DEPLOY_ROOT / "fixtures" / "c1" / "assets"
DEFAULT_OUT = DEPLOY_ROOT / "m2_rt_c1_preview_only.json"

# Imported only from the installed wheel. Do not insert repository src.
import mediastudio  # noqa: E402
import importlib.metadata as metadata  # noqa: E402
from mediastudio.core.project import Project  # noqa: E402
from mediastudio.engines.mlt.compiler import MltProjectCompiler  # noqa: E402


_psapi = ctypes.WinDLL("psapi", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
    ]


_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_kernel32.GetCurrentProcess.argtypes = []
_psapi.GetProcessMemoryInfo.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD
]
_psapi.GetProcessMemoryInfo.restype = wintypes.BOOL


def current_rss_mb() -> float | None:
    counters = _PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(counters)
    if not _psapi.GetProcessMemoryInfo(_kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return None
    return round(int(counters.WorkingSetSize) / 1_048_576.0, 3)


def percentile(sorted_values: list[float], p: float) -> float | None:
    if not sorted_values:
        return None
    pos = (len(sorted_values) - 1) * p
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(sorted_values[lo], 3)
    value = sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)
    return round(value, 3)


def stats(values: list[float]) -> dict | None:
    if not values:
        return None
    ordered = sorted(values)
    return {
        "count": len(values),
        "min": round(ordered[0], 3),
        "median": round(statistics.median(ordered), 3),
        "p95": percentile(ordered, 0.95),
        "max": round(ordered[-1], 3),
        "mean": round(sum(ordered) / len(ordered), 3),
    }


def load_preview_project(path: Path, assets_dir: Path) -> Project:
    loaded = Project.load(path, check_files=False)
    assets = []
    for asset in loaded.media_assets:
        candidate = assets_dir / Path(asset.path).name
        if not candidate.is_file():
            raise FileNotFoundError(f"external preview asset missing: {candidate}")
        assets.append(replace(asset, path=str(candidate)))
    project = replace(loaded, media_assets=assets)
    project.validate(check_files=True)
    return project


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M2-RT-C1 installed-wheel real-video preview helper")
    parser.add_argument("--project", type=Path, default=DEFAULT_PROJECT)
    parser.add_argument("--assets-dir", type=Path, default=DEFAULT_ASSETS)
    parser.add_argument("--preview-width", type=int, default=640)
    parser.add_argument("--frames", type=int, default=360)
    parser.add_argument("--target-fps", type=float, default=30.0)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    report: dict = {
        "schema": "mediastudio.m2_rt_c1.preview.v1",
        "purpose": "installed-wheel real-video MLT preview backend: seek -> get_frame -> get_image(RGBA)",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "script": {
            "path": str(Path(__file__).resolve()),
            "sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        },
        "pid": os.getpid(),
        "python_executable": sys.executable,
        "sys_prefix": sys.prefix,
        "python": sys.version,
        "platform": platform.platform(),
        "sys_path": list(sys.path),
        "mediastudio_file": str(Path(mediastudio.__file__).resolve()),
        "mediastudio_installed_in_venv": Path(mediastudio.__file__).resolve().is_relative_to(SITE_PACKAGES),
        "distribution_version": metadata.version("mediastudio"),
        "repo_src_in_sys_path": [p for p in sys.path if p and Path(p).resolve() == (DEPLOY_ROOT.parent / "MediaStudio" / "src").resolve()],
        "env_TEMP": os.environ.get("TEMP"),
        "env_TMP": os.environ.get("TMP"),
        "env_MEDIASTUDIO_RUNTIME_DIR": os.environ.get("MEDIASTUDIO_RUNTIME_DIR"),
        "env_PYTHONPATH": os.environ.get("PYTHONPATH"),
        "env_PYTHONHOME": os.environ.get("PYTHONHOME"),
        "cwd": os.getcwd(),
        "input": {
            "project_path": str(args.project.resolve()),
            "project_sha256": None,
            "assets_dir": str(args.assets_dir.resolve()),
            "preview_width_requested": args.preview_width,
            "target_fps": args.target_fps,
            "frames_requested": args.frames,
        },
        "scope": {
            "real_video_decode_and_render": True,
            "qt_webengine_react_ui_or_png_base64": False,
            "audio_device_underrun_or_av_sync": "not_measured",
            "formal_quality_threshold": False,
        },
    }
    if args.project.is_file():
        report["input"]["project_sha256"] = hashlib.sha256(args.project.read_bytes()).hexdigest()

    session = None
    session_closed = False
    failure = None
    frames: list[dict] = []
    unique_digests: set[str] = set()
    rss_samples: list[float] = []
    t0_ns = None
    compile_start_ns = None
    compile_end_ns = None
    loop_start_cpu = None
    loop_end_cpu = None
    final_cpu = None
    start_cpu = SCRIPT_CPU_START
    try:
        if args.preview_width <= 0 or args.preview_width % 2:
            raise ValueError("preview-width must be a positive even integer")
        if args.frames <= 0 or args.target_fps <= 0:
            raise ValueError("frames and target-fps must be positive")
        project = load_preview_project(args.project, args.assets_dir)
        sequence = project.active_sequence
        if sequence is None:
            raise RuntimeError("preview fixture has no active sequence")
        report["project"] = {
            "id": project.id,
            "sequence_id": sequence.id,
            "sequence_name": sequence.name,
            "width": sequence.width,
            "height": sequence.height,
            "duration_frames": sequence.duration_frames,
            "frame_rate": f"{sequence.frame_rate.num}/{sequence.frame_rate.den}",
            "tracks": [
                {"id": t.id, "kind": t.kind.value, "enabled": t.enabled, "clip_count": len(t.clips)}
                for t in sequence.tracks
            ],
            "assets": {a.id: a.path for a in project.media_assets},
        }
        rss_samples.append(current_rss_mb())
        compile_cpu_start = time.process_time()
        compile_start_ns = time.perf_counter_ns()
        session = MltProjectCompiler(preview_width=args.preview_width).compile(
            project, sequence_id=sequence.id, base_dir=args.project.parent
        )
        compile_end_ns = time.perf_counter_ns()
        compile_cpu_end = time.process_time()
        info = session.info
        report["compiled"] = info.to_dict()
        report["compile"] = {
            "wall_ms": round((compile_end_ns - compile_start_ns) / 1_000_000, 3),
            "cpu_s": round(compile_cpu_end - compile_cpu_start, 6),
        }
        expected_bytes = info.preview_width * info.preview_height * 4
        if info.total_frames < args.frames:
            raise RuntimeError(f"fixture has only {info.total_frames} frames; requested {args.frames}")
        period_ns_float = 1_000_000_000.0 / args.target_fps
        t0_ns = time.perf_counter_ns()
        loop_start_cpu = time.process_time()
        loop_start_ns = t0_ns
        for index in range(args.frames):
            target_ns = t0_ns + int(round(index * period_ns_float))
            while True:
                now_ns = time.perf_counter_ns()
                if now_ns >= target_ns:
                    break
                time.sleep(min((target_ns - now_ns) / 1_000_000_000.0, 0.002))
            start_ns = time.perf_counter_ns()
            packet = session.render(index)
            finish_ns = time.perf_counter_ns()
            if packet.position != index:
                raise RuntimeError(f"render position mismatch: {packet.position} != {index}")
            if packet.width != info.preview_width or packet.height != info.preview_height:
                raise RuntimeError(f"frame dimensions mismatch: {packet.width}x{packet.height} expected {info.preview_width}x{info.preview_height}")
            rgba = packet.rgba
            if len(rgba) != expected_bytes:
                raise RuntimeError(f"RGBA byte count mismatch: {len(rgba)} != {expected_bytes}")
            digest = hashlib.sha256(rgba).hexdigest()
            unique_digests.add(digest)
            next_target_ns = t0_ns + int(round((index + 1) * period_ns_float))
            frames.append({
                "index": index,
                "target_ns": target_ns,
                "start_ns": start_ns,
                "finish_ns": finish_ns,
                "target_offset_ms": round((target_ns - t0_ns) / 1_000_000, 3),
                "start_offset_ms": round((start_ns - t0_ns) / 1_000_000, 3),
                "finish_offset_ms": round((finish_ns - t0_ns) / 1_000_000, 3),
                "dispatch_minus_target_ms": round((start_ns - target_ns) / 1_000_000, 3),
                "finish_minus_target_ms": round((finish_ns - target_ns) / 1_000_000, 3),
                "render_wall_ms": round((finish_ns - start_ns) / 1_000_000, 3),
                "finish_after_next_target": finish_ns > next_target_ns,
                "rgba_sha256": digest,
            })
            rss = current_rss_mb()
            if rss is not None:
                rss_samples.append(rss)
        loop_end_cpu = time.process_time()
        loop_end_ns = time.perf_counter_ns()
        report["schedule"] = {
            "t0_perf_counter_ns": t0_ns,
            "target_fps": args.target_fps,
            "target_period_ms": round(period_ns_float / 1_000_000, 6),
            "target_duration_ms": round(args.frames * period_ns_float / 1_000_000, 3),
            "frames_rendered": len(frames),
            "all_requested_frames_rendered": len(frames) == args.frames,
            "loop_wall_s": round((loop_end_ns - t0_ns) / 1_000_000_000, 6),
            "effective_fps": round(len(frames) / ((loop_end_ns - t0_ns) / 1_000_000_000), 3) if frames else None,
            "render_wall_ms": stats([float(f["render_wall_ms"]) for f in frames]),
            "dispatch_minus_target_ms": stats([float(f["dispatch_minus_target_ms"]) for f in frames]),
            "finish_minus_target_ms": stats([float(f["finish_minus_target_ms"]) for f in frames]),
            "frames_started_after_target": sum(1 for f in frames if f["dispatch_minus_target_ms"] > 0),
            "frames_completed_after_next_target": sum(1 for f in frames if f["finish_after_next_target"]),
            "max_consecutive_start_after_target": None,
            "unique_rgba_sha256_count": len(unique_digests),
            "frames": frames,
        }
        run = 0
        longest = 0
        for f in frames:
            if f["dispatch_minus_target_ms"] > 0:
                run += 1
                longest = max(longest, run)
            else:
                run = 0
        report["schedule"]["max_consecutive_start_after_target"] = longest
        report["resources"] = {
            "cpu_seconds_process_start": round(start_cpu, 6),
            "cpu_seconds_after_loop": round(loop_end_cpu, 6),
            "cpu_seconds_final": None,
            "cpu_delta_total_s": None,
            "wall_s_total": round((time.perf_counter_ns() - SCRIPT_START_NS) / 1_000_000_000, 6),
            "cpu_delta_loop_s": round(loop_end_cpu - loop_start_cpu, 6) if loop_start_cpu is not None else None,
            "avg_one_core_percent_loop": round((loop_end_cpu - loop_start_cpu) / ((loop_end_ns - t0_ns) / 1_000_000_000) * 100, 3) if loop_start_cpu is not None and loop_end_ns > t0_ns else None,
            "rss_mb_start": rss_samples[0] if rss_samples else None,
            "rss_mb_peak_sampled": max(rss_samples) if rss_samples else None,
            "rss_mb_end": rss_samples[-1] if rss_samples else None,
            "rss_samples_count": len(rss_samples),
            "scope": "helper process only; excludes audio Worker/ffplay and orchestrator",
        }
    except BaseException as exc:
        failure = {
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": traceback.format_exc()[-6000:],
        }
    finally:
        if session is not None:
            try:
                session.close()
                session_closed = bool(session.closed)
            except BaseException as exc:
                failure = failure or {}
                failure["close_error"] = f"{type(exc).__name__}: {exc}"
        final_cpu = time.process_time()
        end_ns = time.perf_counter_ns()
        if "schedule" in report:
            report["schedule"]["rendered_frame_count"] = len(frames)
            report["schedule"]["loop_end_offset_ms"] = round((end_ns - t0_ns) / 1_000_000, 3)
        if "resources" in report:
            report["resources"].update({
                "cpu_seconds_final": round(final_cpu, 6),
                "cpu_delta_total_s": round(final_cpu - start_cpu, 6),
                "wall_s_total": round((end_ns - SCRIPT_START_NS) / 1_000_000_000, 6),
                "rss_mb_end": rss_samples[-1] if rss_samples else None,
                "rss_mb_peak_sampled": max(rss_samples) if rss_samples else None,
            })
        report["cleanup"] = {
            "session_present": session is not None,
            "session_closed": session_closed,
        }
        if failure is not None:
            report["partial_progress"] = {
                "frames_rendered_before_failure": len(frames),
                "t0_perf_counter_ns": t0_ns,
                "target_fps": args.target_fps,
                "target_period_ms": round(1_000_000_000.0 / args.target_fps / 1_000_000, 6) if args.target_fps > 0 else None,
                "frames": frames,
                "rss_samples_mb": rss_samples,
            }
        report["failure"] = failure
        report["ended_utc"] = datetime.now(timezone.utc).isoformat()
        report["all_frames_rendered"] = bool(failure is None and len(frames) == args.frames and session_closed)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        summary = {
            "out": str(args.out),
            "all_frames_rendered": report["all_frames_rendered"],
            "failure": failure,
            "schedule": {k: v for k, v in report.get("schedule", {}).items() if k != "frames"},
            "resources": report.get("resources"),
            "cleanup": report.get("cleanup"),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report.get("all_frames_rendered") else 1


if __name__ == "__main__":
    raise SystemExit(main())
