#!/usr/bin/env python3
"""G5.2.4.1 independent Windows ACL semantics probe (no production changes).

Run as the real Medium-integrity pcm-runner. Tests what the C:\ drive-root
write grant can actually do, queries effective rights on real install-path
ancestors without mutating them, and performs rename/delete/replace tests on
disposable same-ACL/integrity replica trees.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback


RIGHTS = {
    "add_file": 0x00000002, "add_subdirectory": 0x00000004,
    "write_extended_attributes": 0x00000010, "write_attributes": 0x00000100,
    "delete_child": 0x00000040, "delete": 0x00010000,
    "write_dac": 0x00040000, "write_owner": 0x00080000,
}


def token_integrity() -> dict:
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.argtypes = []
    h = wintypes.HANDLE()
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.OpenProcessToken.restype = wintypes.BOOL
    ok = adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(h))
    out = {"open_token_ok": bool(ok)}
    if not ok:
        return out
    n = wintypes.DWORD()
    adv.GetTokenInformation(h, 25, None, 0, ctypes.byref(n))
    buf = ctypes.create_string_buffer(n.value)
    ok = adv.GetTokenInformation(h, 25, buf, n.value, ctypes.byref(n))
    if ok:
        sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        s = ctypes.c_wchar_p()
        adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
        if adv.ConvertSidToStringSidW(sid, ctypes.byref(s)):
            out["integrity_sid"] = s.value
            k32.LocalFree(s)
    k32.CloseHandle(h)
    return out


def effective_rights(path: Path, right: int, is_dir: bool) -> str:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    handle = k32.CreateFileW(str(path), right, 0x7, None, 3, 0x02000000 if is_dir else 0x80, None)
    invalid = ctypes.c_void_p(-1).value
    if handle in (None, 0, invalid):
        err = ctypes.get_last_error()
        return "denied" if err == 5 else f"unknown:error={err}"
    k32.CloseHandle(handle)
    return "allowed"


def right_matrix(paths: list[Path]) -> dict:
    result = {}
    for path in paths:
        result[str(path)] = {name: effective_rights(path, right, True) for name, right in RIGHTS.items()}
    return result


def op(fn) -> dict:
    try:
        fn()
        return {"ok": True}
    except BaseException as exc:
        return {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}


def icacls(path: Path) -> list[str]:
    done = subprocess.run(["icacls", str(path)], capture_output=True, text=True, timeout=30, check=False)
    return [line.strip() for line in done.stdout.splitlines()[:14]]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    report = {
        "schema": "mediastudio.g52.4.1.acl-semantics.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "account": subprocess.run(["whoami"], capture_output=True, text=True).stdout.strip(),
        "groups": subprocess.run(["whoami", "/groups"], capture_output=True, text=True).stdout,
        "token": token_integrity(), "failure": None, "all_tests_executed": False,
    }
    try:
        group_lines = [line.strip() for line in report["groups"].splitlines() if "Mandatory Label" in line]
        report["integrity_label"] = group_lines
        if not any("Medium Mandatory" in line for line in group_lines):
            raise RuntimeError(f"probe must run as Medium pcm-runner; got {group_lines}")
        if "pcm-runner" not in report["account"].lower():
            raise RuntimeError("probe must run as pcm-runner")

        # A. Real C:\ operations: only new unique unrelated names are created.
        root = Path("C:\\")
        pid = os.getpid()
        f = root / f"MS5241_{pid}_unrelated_file.tmp"
        d = root / f"MS5241_{pid}_unrelated_dir"
        real_ops = {}
        def create_file():
            with f.open("xb") as stream:
                stream.write(b"g5241 probe")
        real_ops["unrelated_file_create"] = op(create_file)
        if f.exists():
            real_ops["unrelated_file_delete_direct"] = op(f.unlink)
            if f.exists():
                real_ops["unrelated_file_owner_grant"] = op(lambda: subprocess.run(
                    ["icacls", str(f), "/grant", "LIUV17\\pcm-runner:F", "/Q"], check=True,
                    capture_output=True, text=True, timeout=30))
                real_ops["unrelated_file_delete_after_owner_grant"] = op(f.unlink)
        real_ops["unrelated_dir_create"] = op(d.mkdir)
        if d.exists():
            child = d / "child.txt"
            real_ops["unrelated_dir_child_create"] = op(lambda: child.write_text("probe"))
            real_ops["unrelated_dir_child_delete"] = op(child.unlink)
            real_ops["unrelated_dir_delete_direct"] = op(d.rmdir)
            if d.exists():
                real_ops["unrelated_dir_owner_grant"] = op(lambda: subprocess.run(
                    ["icacls", str(d), "/grant", "LIUV17\\pcm-runner:F", "/Q"], check=True,
                    capture_output=True, text=True, timeout=30))
                real_ops["unrelated_dir_delete_after_owner_grant"] = op(d.rmdir)
        report["real_drive_root"] = {
            "path": str(root), "operations": real_ops,
            "leftover_file": f.exists(), "leftover_dir": d.exists(),
            "icacls_root": icacls(root), "icacls_created_file": icacls(f) if f.exists() else None,
        }

        # B. Effective-rights matrix on actual existing ancestors (no mutation).
        real_ancestors = [
            Path("C:\\"), Path("C:\\Users"), Path("C:\\Users\\liuye"),
            Path("C:\\Users\\liuye\\AppData"), Path("C:\\Users\\liuye\\AppData\\Local"),
            Path("C:\\Users\\liuye\\AppData\\Local\\Programs"),
            Path("C:\\ProgramData"),
        ]
        report["real_ancestor_rights"] = right_matrix([p for p in real_ancestors if p.exists()])

        # C. Same-ACL/integrity disposable replica tests.
        replica = Path(cfg["replica_root"])
        if not replica.is_dir():
            raise RuntimeError(f"replica root missing: {replica}")
        report["replica_root"] = str(replica)
        replica_details = {}
        for rel in ("warm_parent", "warm_parent/protected_component", "warm_parent/protected_empty",
                    "strong_parent", "strong_parent/protected_child", "strong_parent/protected_empty",
                    "target_delete_parent", "target_delete_parent/protected_child",
                    "combo_parent", "combo_parent/protected_child",
                    "dc_parent", "dc_parent/protected_child",
                    "target_delete_parent/protected_empty"):
            p = replica / rel
            if p.exists():
                replica_details[rel] = {"icacls": icacls(p)}
        report["replica_acl_samples"] = replica_details
        report["replica_rights"] = right_matrix([
            replica / "warm_parent", replica / "warm_parent/protected_component",
            replica / "strong_parent", replica / "strong_parent/protected_child",
            replica / "target_delete_parent", replica / "target_delete_parent/protected_child",
            replica / "combo_parent", replica / "combo_parent/protected_child",
            replica / "dc_parent", replica / "dc_parent/protected_child",
        ]) if replica.exists() else {}

        warm = replica / "warm_parent"
        warm_protected = warm / "protected_component"
        warm_empty = warm / "protected_empty"
        warm_unrelated_file = warm / f"MS5241_{pid}_unrelated.txt"
        warm_unrelated_dir = warm / f"MS5241_{pid}_unrelated_dir"
        warm_tests = {}
        warm_tests["create_unrelated_file"] = op(lambda: warm_unrelated_file.write_text("warm ancestor create"))
        warm_tests["create_unrelated_directory"] = op(warm_unrelated_dir.mkdir)
        warm_tests["rename_protected_component"] = op(lambda: os.rename(warm_protected, warm / "protected_component_moved"))
        warm_tests["delete_protected_empty"] = op(warm_empty.rmdir)
        warm_tests["create_same_name_while_protected_exists"] = op(lambda: warm_protected.mkdir())
        warm_tests["protected_marker_still_readable"] = op(lambda: (warm_protected / "marker.txt").read_text())
        warm_tests["protected_original_exists_after_attempts"] = warm_protected.is_dir()
        warm_tests["moved_name_exists_after_attempts"] = (warm / "protected_component_moved").exists()
        report["warm_ancestor_tests"] = warm_tests

        strong = replica / "strong_parent"
        strong_child = strong / "protected_child"
        strong_empty = strong / "protected_empty"
        strong_moved = strong / "moved_by_parent_delete_child"
        strong_tests = {}
        strong_tests["rename_protected_child"] = op(lambda: os.rename(strong_child, strong_moved))
        if strong_moved.is_dir():
            strong_tests["replacement_dir_create_at_original_name"] = op(strong_child.mkdir)
            if strong_child.is_dir():
                strong_tests["remove_replacement_dir"] = op(strong_child.rmdir)
            strong_tests["restore_original_component"] = op(lambda: os.rename(strong_moved, strong_child))
        strong_tests["delete_protected_empty"] = op(strong_empty.rmdir)
        report["strong_parent_tests"] = strong_tests

        target = replica / "target_delete_parent"
        target_child = target / "protected_child"
        target_moved = target / "moved_by_target_delete"
        target_tests = {}
        target_tests["rename_protected_child"] = op(lambda: os.rename(target_child, target_moved))
        if target_moved.is_dir():
            target_tests["restore_original_component"] = op(lambda: os.rename(target_moved, target_child))
        target_empty = target / "protected_empty"
        if target_empty.is_dir():
            target_tests["delete_protected_empty"] = op(target_empty.rmdir)
        report["target_delete_tests"] = target_tests

        combo = replica / "combo_parent"
        combo_child = combo / "protected_child"
        combo_moved = combo / "moved_by_create_plus_target_delete"
        combo_tests = {}
        if combo.is_dir() and combo_child.is_dir():
            combo_tests["rename_protected_child"] = op(lambda: os.rename(combo_child, combo_moved))
            if combo_moved.is_dir():
                combo_tests["restore_original_component"] = op(lambda: os.rename(combo_moved, combo_child))
            report["combo_parent_tests"] = combo_tests
        dc_parent = replica / "dc_parent"
        dc_child = dc_parent / "protected_child"
        dc_moved = dc_parent / "moved_by_parent_delete_child"
        dc_tests = {}
        if dc_parent.is_dir() and dc_child.is_dir():
            dc_tests["rename_protected_child"] = op(lambda: os.rename(dc_child, dc_moved))
            if dc_moved.is_dir():
                dc_tests["restore_original_component"] = op(lambda: os.rename(dc_moved, dc_child))
            report["dc_parent_tests"] = dc_tests
        report["all_tests_executed"] = True
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-6000:]}
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    Path(args.result).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("all_tests_executed") and not report.get("failure") else 1


if __name__ == "__main__":
    raise SystemExit(main())
