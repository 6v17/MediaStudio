#!/usr/bin/env python3
"""G5.2.4 runner-account first-run data provisioning prototype.

Runs as the restricted runner after the installer has created only an empty
per-runner data root. Creates the per-runner data/cache/temp/WebEngine
profile/cache trees, verifies create/read/delete in every directory, and
verifies the installed Host root is not writable by the runner.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import traceback


def probe_directory(directory: Path) -> dict:
    result = {"path": str(directory), "exists": directory.is_dir()}
    p = directory / "g52_4_write_probe.tmp"
    try:
        data = b"g52.4 first-run write/read/delete"
        with p.open("xb") as f:
            f.write(data)
        equal = p.read_bytes() == data
        p.unlink()
        result.update({"created": True, "readback": equal, "deleted": not p.exists()})
    except BaseException as exc:
        result.update({"created": False, "error": repr(exc)})
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--install-root", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    install_root = args.install_root.resolve()
    data_root = args.data_root.resolve()
    report: dict = {
        "schema": "mediastudio.g52.4.first-run.v1",
        "install_root": str(install_root), "data_root": str(data_root),
        "checks": {}, "directories": {}, "failure": None, "all_checks_ok": False,
    }
    try:
        who = subprocess.run(["whoami"], capture_output=True, text=True, timeout=15).stdout.strip()
        sid_out = subprocess.run(["whoami.exe", "/user", "/fo", "csv"], capture_output=True, text=True, timeout=15).stdout
        found = re.findall(r"S-1-5-[0-9-]+", sid_out)
        report["account"] = who
        report["sid"] = found[-1] if found else None
        report["data_root_inside_install_root"] = data_root.is_relative_to(install_root) or install_root.is_relative_to(data_root)
        if report["data_root_inside_install_root"]:
            raise RuntimeError("runner data root must be outside the read-only install root")
        if not data_root.is_dir():
            raise RuntimeError(f"installer-provisioned data root is absent: {data_root}")
        names = ("data", "cache", "temp", "webengine_profile", "webengine_cache",
                 "LocalAppData", "RoamingAppData", "logs", "state", "out")
        for name in names:
            path = data_root / name
            path.mkdir(exist_ok=True)
            report["directories"][name] = probe_directory(path)
        report["tempfile_gettempdir"] = str(Path(os.environ.get("TEMP", "")).resolve()) if os.environ.get("TEMP") else None

        # A negative write attempt: the installed tree must remain read-only.
        install_probe = install_root / "g52_4_runner_write_probe.tmp"
        report["install_write_denied"] = False
        try:
            with install_probe.open("xb") as f:
                f.write(b"must fail")
            install_probe.unlink()
            report["install_write_denied"] = False
            report["install_write_error"] = "unexpectedly created a write probe in install root (removed)"
        except PermissionError as exc:
            report["install_write_denied"] = True
            report["install_write_error"] = repr(exc)
        except BaseException as exc:
            report["install_write_error"] = repr(exc)
        env_values = {
            "MEDIASTUDIO_DATA_ROOT": str(data_root / "data"),
            "MEDIASTUDIO_CACHE_DIR": str(data_root / "cache"),
            "MEDIASTUDIO_TEMP_DIR": str(data_root / "temp"),
            "MEDIASTUDIO_STATE_DIR": str(data_root / "state"),
            "MEDIASTUDIO_OUT_DIR": str(data_root / "out"),
            "LOCALAPPDATA": str(data_root / "LocalAppData"),
            "APPDATA": str(data_root / "RoamingAppData"),
            "TEMP": str(data_root / "temp"), "TMP": str(data_root / "temp"), "TMPDIR": str(data_root / "temp"),
            "QTWEBENGINE_CHROMIUM_FLAGS": f"--user-data-dir={data_root / 'webengine_profile'} --disk-cache-dir={data_root / 'webengine_cache'}",
        }
        (data_root / "launch-env.json").write_text(json.dumps(env_values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report["launch_env_file"] = str(data_root / "launch-env.json")
        report["launch_env"] = env_values
        checks = report["checks"]
        checks["ran_as_expected_runner_account"] = "pcm-runner" in who.lower()
        checks["data_root_outside_install_root"] = report["data_root_inside_install_root"] is False
        checks["all_first_run_directories_writable_readback_deleted"] = all(
            value.get("created") and value.get("readback") and value.get("deleted")
            for value in report["directories"].values())
        checks["install_root_write_denied"] = report["install_write_denied"] is True
        report["all_checks_ok"] = all(value is True for value in checks.values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-8000:]}
    args.result.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
