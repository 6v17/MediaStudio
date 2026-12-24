#!/usr/bin/env python3
"""Repeatable G6.0 baseline acceptance for the existing editing loop.

Run from the repository root:
    .venv/Scripts/python.exe -B scripts/verify_g6_0_baseline.py

The command rebuilds the checked-in frontend dist, requires that the rebuild
leaves frontend/src and frontend/dist clean relative to HEAD, runs the frontend
vitest tests, and runs the existing Python baseline tests for editing,
formal preview, persistence, import/library/relink and MP4 export.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
PYTEST_TARGETS = [
    "tests/test_timeline_editing.py",
    "tests/test_track_lock.py",
    "tests/test_track_enabled_authority.py",
    "tests/test_track_enabled_media_semantics.py",
    "tests/test_clip_transform_schema.py",
    "tests/test_clip_transform_validation.py",
    "tests/test_clip_transform_compiler.py",
    "tests/test_clip_transform_worker_acceptance.py",
    "tests/test_move_clips_command.py",
    "tests/test_edit_workflow_acceptance.py",
    "tests/test_native_placement.py",
    "tests/test_native_ui_spike.py",
    "tests/test_g82_empty_import_lifecycle.py",
    "tests/test_g83_native_export.py",
    "tests/test_runtime.py",
    "tests/test_mlt_consumer_lifecycle.py",
    "tests/test_timeline_snapshot.py",
    "tests/test_project_persistence.py",
    "tests/test_formal_timeline_window.py",
    "tests/test_preview_host_transactions.py",
    "tests/test_desktop_export.py",
    "tests/test_desktop_import.py",
    "tests/test_media_library.py",
    "tests/test_media_relink.py",
    "tests/test_media_import.py",
    "tests/test_project_compiler.py",
    "tests/test_audio_monitor.py",
    "tests/test_preview_worker_foundation.py",
]
FEATURE_COVERAGE = {
    "import_and_library": "test_desktop_import.py, test_media_import.py, test_media_library.py, test_media_relink.py",
    "drop_add_clip": "editor.test.ts, test_timeline_editing.py",
    "move_trim_split_delete_undo": "editor.test.ts, test_timeline_editing.py",
    "formal_preview": "test_formal_timeline_window.py, test_preview_host_transactions.py, test_preview_worker_foundation.py",
    "audio_monitor": "test_audio_monitor.py, test_project_compiler.py",
    "save_reopen_recovery": "test_project_persistence.py, test_preview_host_transactions.py",
    "mp4_export": "test_desktop_export.py, test_project_compiler.py",
    "track_lock_edit_permission": "test_track_lock.py, editor.test.ts, test_formal_timeline_window.py",
    "track_enabled_media_presentation": "test_track_enabled_authority.py, test_track_enabled_media_semantics.py, editor.test.ts, test_formal_timeline_window.py",
    "clip_transform_schema_and_validator": "test_clip_transform_schema.py, test_clip_transform_validation.py, editor.test.ts",
    "clip_transform_compiler_graph": "test_clip_transform_compiler.py",
    "clip_transform_worker_acceptance": "test_clip_transform_worker_acceptance.py",
    "move_clips_authoritative_command": "test_move_clips_command.py",
    "clip_multiselect_group_move": "editor.test.ts, test_move_clips_command.py, test_formal_timeline_window.py",
    "real_edit_workflow_acceptance": "test_edit_workflow_acceptance.py, test_desktop_import.py, test_desktop_export.py",
    "asset_library_add_at_playhead_append": "editor.test.ts, test_formal_timeline_window.py",
    "native_ui_spike": "test_native_ui_spike.py",
    "empty_project_import_lifecycle": "test_g82_empty_import_lifecycle.py",
    "native_export_closure": "test_g83_native_export.py",
    "native_asset_placement": "test_native_placement.py, test_native_ui_spike.py",
    "runtime_affine_dependency": "test_runtime.py",
    "mlt_consumer_stop_before_swig_delete": "test_mlt_consumer_lifecycle.py",
}


def run_command(name: str, argv: list[str], cwd: Path, timeout: int) -> dict:
    started = time.perf_counter()
    process = subprocess.run(argv, cwd=str(cwd), timeout=timeout)
    return {"name": name, "argv": argv, "cwd": str(cwd), "returncode": process.returncode,
            "elapsed_s": round(time.perf_counter() - started, 3)}


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True)


def dist_hashes() -> dict[str, dict[str, str | int]]:
    files = sorted(path for path in (FRONTEND / "dist").rglob("*") if path.is_file())
    result = {}
    for path in files:
        result[path.relative_to(FRONTEND / "dist").as_posix()] = {
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "bytes": path.stat().st_size,
        }
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, default=None,
                        help="optional JSON report path")
    args = parser.parse_args()
    started_utc = datetime.now(timezone.utc).isoformat()
    npm = "npm.cmd" if os.name == "nt" else "npm"
    baseline = git("rev-parse", "HEAD")
    status_before = git("status", "--porcelain")
    report: dict = {
        "schema": "mediastudio.g6.0.baseline-acceptance.v1",
        "started_utc": started_utc,
        "git_head": baseline.stdout.strip(),
        "status_before": status_before.stdout.splitlines(),
        "feature_coverage": FEATURE_COVERAGE,
        "pytest_targets": PYTEST_TARGETS,
        "commands": [],
        "checks": {},
    }
    try:
        build = run_command("frontend-build", [npm, "run", "build"], FRONTEND, 240)
        report["commands"].append(build)
        report["frontend_dist_after_build"] = dist_hashes()
        report["status_after_build"] = git("status", "--porcelain", "--",
                                            "frontend/src", "frontend/dist").stdout.splitlines()
        report["checks"]["frontend_build"] = build["returncode"] == 0
        report["checks"]["frontend_build_dist_matches_tracked"] = (
            build["returncode"] == 0 and not report["status_after_build"])
        frontend_test = run_command("frontend-vitest", [npm, "test"], FRONTEND, 180)
        report["commands"].append(frontend_test)
        report["checks"]["frontend_vitest"] = frontend_test["returncode"] == 0
        python_test = run_command(
            "python-baseline-pytest",
            [sys.executable, "-B", "-m", "pytest", *PYTEST_TARGETS, "-q"],
            ROOT, 600,
        )
        report["commands"].append(python_test)
        report["checks"]["python_baseline_pytest"] = python_test["returncode"] == 0
        report["all_checks_ok"] = all(report["checks"].values())
    except BaseException as exc:
        report["all_checks_ok"] = False
        report["failure"] = f"{type(exc).__name__}: {exc}"
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    report["git_status_after"] = git("status", "--porcelain").stdout.splitlines()
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
    print(json.dumps({"all_checks_ok": report.get("all_checks_ok"),
                      "checks": report.get("checks"),
                      "failure": report.get("failure")}, ensure_ascii=False))
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
