#!/usr/bin/env python3
"""G5.2.4 non-elevated per-user Host installer prototype.

Installs a verified Host build manifest into the installer account's
%LOCALAPPDATA%\\Programs\\MediaStudio\\HostRuntime, sets installer-maintained
read-only-runner ACL, verifies Medium (not Low) integrity, and pre-creates a
per-runner ProgramData data root for first-run provisioning.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import traceback


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_g52_2_host_artifact as artifact_builder  # noqa: E402


SYSTEM_SID = "*S-1-5-18"
ADMINS_SID = "*S-1-5-32-544"


def run(args: list[str], timeout: float = 240.0) -> subprocess.CompletedProcess:
    done = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"command failed rc={done.returncode}: {args}\n{done.stdout[-1000:]}\n{done.stderr[-1000:]}")
    return done


def current_sid() -> str:
    done = run(["whoami.exe", "/user", "/fo", "csv"])
    found = re.findall(r"S-1-5-[0-9-]+", done.stdout)
    if not found:
        raise RuntimeError("cannot parse current account SID")
    return found[-1]


def runner_sid_from_account(account: str) -> str:
    ps = r"([System.Security.Principal.NTAccount]::new('" + account.replace("'", "''") + r"')).Translate([System.Security.Principal.SecurityIdentifier]).Value"
    done = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=30)
    found = re.findall(r"S-1-5-[0-9-]+", done.stdout)
    if not found:
        raise RuntimeError(f"cannot translate runner account to SID: {account}")
    return found[-1]


def icacls_has_low(root: Path) -> tuple[bool, str]:
    done = run(["icacls.exe", str(root), "/T", "/C", "/Q"], timeout=120)
    return ("Mandatory Label\\Low Mandatory Level" in done.stdout), done.stdout


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--expected-manifest-sha", required=True)
    parser.add_argument("--install-root", type=Path, required=True)
    parser.add_argument("--runner-account", default="pcm-runner")
    parser.add_argument("--runner-sid")
    parser.add_argument("--installer-sid")
    parser.add_argument("--installer-account")
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    report: dict = {
        "schema": "mediastudio.g52.4.host-install.v1",
        "artifact": str(args.artifact.resolve()), "install_root": str(args.install_root.resolve()),
        "runner_account": args.runner_account, "data_root": str(args.data_root.resolve()),
        "checks": {}, "failure": None, "all_checks_ok": False,
    }
    try:
        artifact = args.artifact.resolve()
        install_root = args.install_root.resolve()
        data_root = args.data_root.resolve()
        installer_sid = args.installer_sid or current_sid()
        runner_sid = args.runner_sid or runner_sid_from_account(args.runner_account)
        installer_account = args.installer_account or subprocess.run(["whoami"], capture_output=True, text=True).stdout.strip()
        report.update({
            "installer_account": installer_account, "installer_sid": installer_sid,
            "runner_sid": runner_sid,
            "install_root_under_installer_localappdata": install_root.is_relative_to(Path(os.environ["LOCALAPPDATA"]).resolve()),
            "data_root_inside_install_root": data_root.is_relative_to(install_root) or install_root.is_relative_to(data_root),
        })
        if args.install_root.exists():
            raise RuntimeError(f"install root already exists: {install_root}")
        if data_root.exists():
            raise RuntimeError(f"runner data root already exists: {data_root}")
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        source_manifest = artifact_builder.build_manifest(artifact)
        report["source_manifest"] = {
            "manifest_sha256": source_manifest["manifest_sha256"],
            "file_count": source_manifest["file_count"], "total_bytes": source_manifest["total_bytes"],
        }
        if (source_manifest["manifest_sha256"] != args.expected_manifest_sha
                or manifest.get("manifest_sha256") != args.expected_manifest_sha
                or manifest.get("file_count") != source_manifest["file_count"]
                or manifest.get("total_bytes") != source_manifest["total_bytes"]):
            raise RuntimeError("source artifact/manifest does not match expected manifest identity")
        if list(artifact.rglob("__pycache__")) or list(artifact.rglob("*.pyc")) or list(artifact.rglob("*.pyo")):
            raise RuntimeError("source artifact contains pycache")

        # Create install root and copy bytes. Security descriptors are then
        # rebuilt from the installer-owned root ACL, never inherited from the
        # development .cache source artifact.
        install_root.mkdir(parents=True)
        for child in artifact.iterdir():
            target = install_root / child.name
            if child.is_dir():
                shutil.copytree(child, target, copy_function=shutil.copy2)
            else:
                shutil.copy2(child, target)

        run(["icacls.exe", str(install_root), "/inheritance:r", "/grant:r",
             f"{SYSTEM_SID}:(OI)(CI)F", f"{ADMINS_SID}:(OI)(CI)F",
             f"*{installer_sid}:(OI)(CI)F", f"*{runner_sid}:(OI)(CI)RX"])
        for child_name in ("python", "runtime", "bin"):
            child = install_root / child_name
            if child.exists():
                run(["icacls.exe", str(child), "/reset", "/T", "/C", "/Q"], timeout=180)
        # Make the integrity label explicit and verify the WHOLE installed
        # tree, not only the root, before accepting the install.
        run(["icacls.exe", str(install_root), "/setintegritylevel", "Medium", "/T", "/C", "/Q"], timeout=180)
        installed_low, _ = icacls_has_low(install_root)
        report["install_low_mandatory_label_absent"] = not installed_low

        installed_manifest = artifact_builder.build_manifest(install_root)
        report["installed_manifest"] = {
            "manifest_sha256": installed_manifest["manifest_sha256"],
            "file_count": installed_manifest["file_count"], "total_bytes": installed_manifest["total_bytes"],
        }
        if installed_manifest["manifest_sha256"] != args.expected_manifest_sha:
            raise RuntimeError("installed tree manifest differs from expected")
        if list(install_root.rglob("__pycache__")) or list(install_root.rglob("*.pyc")):
            raise RuntimeError("installed tree contains pycache")

        # Provision only the empty per-runner data ROOT. First-run (as runner)
        # creates data/cache/temp/WebEngine-profile contents beneath it.
        data_root.mkdir(parents=True)
        # Restrict the newly created shared parents so one runner cannot create
        # siblings or tamper with other runners' roots. Preserve existing
        # ProgramData ancestors untouched.
        for parent in (data_root.parent.parent, data_root.parent):
            if parent.exists():
                run(["icacls.exe", str(parent), "/inheritance:r", "/grant:r",
                     f"{SYSTEM_SID}:(OI)(CI)F", f"{ADMINS_SID}:(OI)(CI)F",
                     f"*{installer_sid}:(OI)(CI)F", f"*{runner_sid}:(OI)(CI)RX"])
        run(["icacls.exe", str(data_root), "/inheritance:r", "/grant:r",
             f"{SYSTEM_SID}:(OI)(CI)F", f"{ADMINS_SID}:(OI)(CI)F",
             f"*{installer_sid}:(OI)(CI)F", f"*{runner_sid}:(OI)(CI)M"])
        label_run = subprocess.run(
            ["icacls.exe", str(data_root), "/setintegritylevel", "(OI)(CI)Low", "/Q"],
            capture_output=True, text=True, timeout=30, check=False)
        report["data_root_label_command_rc"] = label_run.returncode
        data_acl = run(["icacls.exe", str(data_root)]).stdout
        report["data_root_acl"] = data_acl
        report["data_root_label_low"] = "Low Mandatory Level" in data_acl
        report["data_root_empty_at_install"] = not any(data_root.iterdir())
        install_acl = run(["icacls.exe", str(install_root)]).stdout
        report["install_root_acl"] = install_acl
        report["install_root_acl_has_low_label"] = "Low Mandatory Level" in install_acl
        report["checks"] = {
            "source_manifest_expected": source_manifest["manifest_sha256"] == args.expected_manifest_sha,
            "install_manifest_expected": installed_manifest["manifest_sha256"] == args.expected_manifest_sha,
            "install_no_low_mandatory_label": not installed_low,
            "data_root_low_mandatory_label": report["data_root_label_low"],
            "data_root_empty_at_install": report["data_root_empty_at_install"],
            "install_root_not_inside_data_root": not report["data_root_inside_install_root"],
        }
        report["all_checks_ok"] = all(value is True for value in report["checks"].values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-8000:]}
    args.result.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
