#!/usr/bin/env python3
"""Prototype guard only: evaluate runtime deployment rights as the runner account."""
from __future__ import annotations

from datetime import datetime, timezone
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback


def main() -> int:
    install = Path(sys.argv[1])
    report_path = Path(sys.argv[2])
    report: dict = {
        "schema": "mediastudio.m2.runtime-deployment-guard-prototype.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "effective-rights guard prototype; NOT yet called by ProductionPCMAuthorizer.authorize()",
        "checks": {}, "failure": None, "all_checks_ok": False,
    }
    try:
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        os.environ["PYTHONNOUSERSITE"] = "1"
        os.environ["PYTHONUTF8"] = "1"
        os.environ["PATH"] = str(install / "bin") + os.pathsep + os.environ.get("PATH", "")
        who = subprocess.run(["whoami", "/user"], capture_output=True, text=True, timeout=10)
        report["whoami_user"] = who.stdout.strip()
        if "pcm-runner" not in who.stdout.lower():
            raise RuntimeError(f"guard child is not pcm-runner: {who.stdout}")
        from mediastudio.engines.mlt.pcm_runtime_identity import (
            capture_runtime_closure, check_runtime_deployment_readonly_for_current_user,
        )
        common = dict(
            python_executable=install / "python" / "python.exe",
            python_home=install / "python",
            site_packages=install / "python" / "Lib" / "site-packages",
            source_root=install / "src",
            ffprobe_path=install / "bin" / "ffprobe.exe",
        )
        t0 = time.perf_counter()
        good_closure = capture_runtime_closure(runtime_root=install / "runtime", **common)
        bad_closure = capture_runtime_closure(runtime_root=install / "bad_runtime", **common)
        report["capture_both_s"] = round(time.perf_counter() - t0, 3)
        report["closure_good"] = {"manifest_sha256": good_closure.manifest_sha256,
                                  "file_count": good_closure.file_count, "total_bytes": good_closure.total_bytes,
                                  "runtime_root": good_closure.runtime_root}
        report["closure_bad"] = {"manifest_sha256": bad_closure.manifest_sha256,
                                 "file_count": bad_closure.file_count, "total_bytes": bad_closure.total_bytes,
                                 "runtime_root": bad_closure.runtime_root}
        t0 = time.perf_counter()
        good = check_runtime_deployment_readonly_for_current_user(good_closure)
        report["good_check_s"] = round(time.perf_counter() - t0, 3)
        report["good"] = good.to_dict()
        t0 = time.perf_counter()
        bad = check_runtime_deployment_readonly_for_current_user(bad_closure)
        report["bad_check_s"] = round(time.perf_counter() - t0, 3)
        report["bad"] = bad.to_dict()
        report["checks"] = {
            "good_rx_tree_is_read_only_by_effective_rights": good.ok is True,
            "good_checked_files": good.checked_files > 0,
            "bad_modify_tree_is_rejected_by_effective_rights": bad.ok is False,
            "bad_reports_write_or_delete_permission": len(bad.violations) > 0 and any(
                v["right"].startswith(("file_write", "create", "delete", "write_dac", "write_owner"))
                for v in report["bad"]["violations"]),
            "bad_manifest_differs_from_good": bad_closure.manifest_sha256 != good_closure.manifest_sha256,
        }
        report["all_checks_ok"] = all(report["checks"].values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-5000:]}
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
