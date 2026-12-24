#!/usr/bin/env python3
"""G5.3.2 real installed-runtime scope-limited experiments E01/E04/E08.

This is a harness-only probe. It does not modify production source or
production authorization behavior. It instruments the already-installed
runtime in-process to record verify/Popen timelines, process trees, loaded
module paths, ffprobe environment/cwd, Worker import traces and sentinel
load attempts. The same process also performs real permission-negative probes
against the read-only installed Host root.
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
import re
import shutil
import struct
import sys
import threading
import time
import traceback


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


# Toolhelp32 ---------------------------------------------------------------
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD), ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wintypes.DWORD), ("hModule", ctypes.c_void_p),
        ("szModule", wintypes.WCHAR * 256), ("szExePath", wintypes.WCHAR * 260),
    ]


def snapshot_modules(pid: int) -> tuple[list[str], str | None]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    k32.Module32FirstW.restype = wintypes.BOOL
    k32.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    k32.Module32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
    invalid = ctypes.c_void_p(-1).value
    if snap in (None, 0, invalid):
        return [], f"snapshot_error={ctypes.get_last_error()}"
    try:
        entry = MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        paths: list[str] = []
        if not k32.Module32FirstW(snap, ctypes.byref(entry)):
            return [], f"first_error={ctypes.get_last_error()}"
        while True:
            if entry.szExePath:
                paths.append(str(entry.szExePath))
            if not k32.Module32NextW(snap, ctypes.byref(entry)):
                break
        return paths, None
    finally:
        k32.CloseHandle(snap)


def process_integrity(pid: int) -> dict:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    proc = k32.OpenProcess(0x1000, False, pid)
    if not proc:
        return {"error": f"OpenProcess={ctypes.get_last_error()}"}
    try:
        token = wintypes.HANDLE()
        if not adv.OpenProcessToken(proc, 0x0008, ctypes.byref(token)):
            return {"error": f"OpenProcessToken={ctypes.get_last_error()}"}
        try:
            n = wintypes.DWORD()
            adv.GetTokenInformation(token, 25, None, 0, ctypes.byref(n))
            buf = ctypes.create_string_buffer(n.value)
            if not adv.GetTokenInformation(token, 25, buf, n.value, ctypes.byref(n)):
                return {"error": f"GetTokenInformation={ctypes.get_last_error()}"}
            sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
            text = ctypes.c_wchar_p()
            if adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
                value = text.value
                k32.LocalFree(text)
                return {"integrity_sid": value}
            return {"error": f"ConvertSidToStringSid={ctypes.get_last_error()}"}
        finally:
            k32.CloseHandle(token)
    finally:
        k32.CloseHandle(proc)


TH32CS_SNAPPROCESS = 0x00000002


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


def snapshot_processes() -> list[dict]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    invalid = ctypes.c_void_p(-1).value
    if snap in (None, 0, invalid):
        raise OSError(f"CreateToolhelp32Snapshot(process) failed={ctypes.get_last_error()}")
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        result = []
        if not k32.Process32FirstW(snap, ctypes.byref(entry)):
            return result
        while True:
            result.append({
                "pid": int(entry.th32ProcessID),
                "ppid": int(entry.th32ParentProcessID),
                "exe": str(entry.szExeFile),
            })
            if not k32.Process32NextW(snap, ctypes.byref(entry)):
                break
        return result
    finally:
        k32.CloseHandle(snap)


def read_process_peb_details(pid: int) -> dict:
    """Read x64 PEB of a same-user child while it is still alive."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.ReadProcessMemory.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    k32.ReadProcessMemory.restype = wintypes.BOOL
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    class PROCESS_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("Reserved1", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p),
            ("Reserved2", ctypes.c_void_p * 2), ("UniqueProcessId", ctypes.c_void_p),
            ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ]

    proc = k32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not proc:
        return {"ok": False, "error": f"OpenProcess={ctypes.get_last_error()}"}
    try:
        def read(address: int, size: int) -> bytes:
            buffer = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t()
            if not k32.ReadProcessMemory(proc, ctypes.c_void_p(address), buffer, size, ctypes.byref(got)):
                raise OSError(f"ReadProcessMemory={ctypes.get_last_error()}")
            return buffer.raw[:got.value]

        def read_pointer(address: int) -> int:
            return struct.unpack("<Q", read(address, 8))[0]

        def read_unicode_string(address: int) -> str:
            header = read(address, 16)
            length = struct.unpack_from("<H", header, 0)[0]
            buffer = struct.unpack_from("<Q", header, 8)[0]
            if not length or not buffer:
                return ""
            return read(buffer, length).decode("utf-16-le", errors="replace")

        pbi = PROCESS_BASIC_INFORMATION()
        returned = wintypes.ULONG()
        status = ntdll.NtQueryInformationProcess(proc, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(returned))
        if status != 0:
            return {"ok": False, "error": f"NtQueryInformationProcess={status:#x}"}
        if not pbi.PebBaseAddress:
            return {"ok": False, "error": "empty_peb_base_address"}
        parameters = read_pointer(int(pbi.PebBaseAddress) + 0x20)
        if not parameters:
            return {"ok": False, "error": "empty_process_parameters"}
        commandline = read_unicode_string(parameters + 0x70)
        cwd = read_unicode_string(parameters + 0x38)
        image_path = read_unicode_string(parameters + 0x60)
        env_ptr = read_pointer(parameters + 0x80)
        environment: dict[str, str] = {}
        environment_error = None
        if env_ptr:
            try:
                raw = bytearray()
                position = env_ptr
                for _ in range(128):
                    chunk = read(position, 8192)
                    raw.extend(chunk)
                    if raw.endswith(b"\x00\x00\x00\x00"):
                        break
                    position += len(chunk)
                text = bytes(raw).decode("utf-16-le", errors="replace")
                for item in text.split("\x00"):
                    if item and not item.startswith("=") and "=" in item:
                        key, value = item.split("=", 1)
                        environment[key] = value
            except Exception as exc:
                environment_error = repr(exc)
        return {
            "ok": True, "commandline": commandline, "cwd": cwd,
            "image_path": image_path, "environment": environment,
            "environment_error": environment_error,
        }
    except Exception as exc:
        return {"ok": False, "error": repr(exc)}
    finally:
        k32.CloseHandle(proc)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--install-root", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--scenario", choices=("s1", "s2"), default="s1")
    args = parser.parse_args()
    install = args.install_root.resolve()
    data_root = args.data_root.resolve()
    work_dir = args.work_dir.resolve()
    out_dir = args.result.resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)
    writable_cwd = Path.cwd().resolve()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import probe_g52_standalone_acl_child as acl_helper

    # ---- live state / helpers ------------------------------------------------
    state_lock = threading.Lock()
    events: list[dict] = []
    processes: list[dict] = []
    module_records: dict[int, dict] = {}
    monitors: list[tuple[dict, threading.Event, threading.Thread]] = []
    sentinels: list[dict] = []
    lease_sentinels: list[dict] = []
    descendant_state = {
        "stop": threading.Event(), "thread": None, "watch_worker_pids": set(), "records": [],
    }
    verbose_copy = {"bytes": 0, "sha256": None, "path": None}
    t0 = time.perf_counter()

    def now_utc() -> str:
        return datetime.now(timezone.utc).isoformat()

    def event(event_name: str, **fields) -> None:
        with state_lock:
            events.append({
                "seq": len(events) + 1, "utc": now_utc(),
                "monotonic_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "event": event_name, **fields,
            })

    def classify(path: str) -> str:
        try:
            p = Path(path).resolve()
        except OSError:
            return "other"
        candidates = [("install_closure", install), ("os_trusted", windows_root),
                      ("runner_writable", data_root), ("runner_writable", writable_cwd)]
        for label, root in candidates:
            try:
                if p.is_relative_to(root):
                    return label
            except Exception:
                pass
        return "other"

    def hash_file_cached(path: str) -> str | None:
        try:
            return sha256(Path(path))
        except OSError:
            return None

    def start_monitor(pid: int, kind: str, proc) -> None:
        record = {"pid": pid, "kind": kind, "paths": set(), "samples": 0, "errors": []}
        module_records[pid] = record
        initial_paths, initial_error = snapshot_modules(pid)
        if initial_error:
            record["errors"].append(initial_error)
        else:
            record["paths"].update(initial_paths)
            record["samples"] += 1
        stop = threading.Event()
        def run():
            # extremely early snapshot is also taken synchronously by Popen wrapper
            while True:
                if stop.is_set() or proc.poll() is not None:
                    break
                paths, err = snapshot_modules(pid)
                if err:
                    record["errors"].append(err)
                else:
                    record["paths"].update(paths)
                    record["samples"] += 1
                time.sleep(0.004)
        thread = threading.Thread(target=run, name=f"g532-modmon-{pid}", daemon=True)
        monitors.append((record, stop, thread))
        thread.start()

    def seed_sentinels(directory: Path, tag: str) -> list[dict]:
        directory.mkdir(parents=True, exist_ok=True)
        names = ("sitecustomize.py", "usercustomize.py", "mlt7.py", "mediastudio.py",
                 "avutil-59.dll", "mlt_core.dll", "Qt6Core.dll", "_ctypes.pyd")
        made = []
        for name in names:
            path = directory / name
            if path.exists():
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                if data.startswith(b"G53_2_SENTINEL"):
                    made.append({"path": str(path), "sha256": hashlib.sha256(data).hexdigest(),
                                 "tag": tag, "preexisting": True})
                continue
            payload = f"G53_2_SENTINEL {tag} {name} {os.getpid()}\n".encode()
            try:
                with path.open("xb") as stream:
                    stream.write(payload)
                made.append({"path": str(path), "sha256": hashlib.sha256(payload).hexdigest(), "tag": tag})
            except OSError as exc:
                made.append({"path": str(path), "error": repr(exc), "tag": tag})
        return made

    def start_process_tree_monitor() -> None:
        def run_monitor():
            active: dict[int, dict] = {}
            seen: set[int] = set()
            while not descendant_state["stop"].is_set():
                try:
                    current = snapshot_processes()
                except Exception:
                    time.sleep(0.005)
                    continue
                by_pid = {entry["pid"]: entry for entry in current}
                for entry in current:
                    if (entry["exe"].lower() == "ffprobe.exe"
                            and entry["ppid"] in descendant_state["watch_worker_pids"]
                            and entry["pid"] not in seen):
                        seen.add(entry["pid"])
                        record = {
                            "kind": "worker_ffprobe", "pid": entry["pid"], "ppid": entry["ppid"],
                            "exe": entry["exe"],
                            "detected_monotonic_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                            "paths": set(), "samples": 0, "errors": [],
                            "peb_attempts": 0, "peb_ok": False, "peb": {},
                            "token": process_integrity(entry["pid"]),
                            "discovery": "child_of_monitored_worker_pid",
                        }
                        with state_lock:
                            descendant_state["records"].append(record)
                        active[entry["pid"]] = record
                for pid, record in list(active.items()):
                    if pid not in by_pid:
                        active.pop(pid, None)
                        continue
                    paths, err = snapshot_modules(pid)
                    if err:
                        record["errors"].append(err)
                    else:
                        record["paths"].update(paths)
                        record["samples"] += 1
                    if not record["peb_ok"]:
                        record["peb_attempts"] += 1
                        detail = read_process_peb_details(pid)
                        if detail.get("ok"):
                            record["peb"] = detail
                            record["peb_ok"] = True
                        else:
                            record["peb_last_error"] = detail.get("error")
                time.sleep(0.002)
        thread = threading.Thread(target=run_monitor, name="g536-descendant-monitor", daemon=True)
        descendant_state["thread"] = thread
        thread.start()

    def finalize_descendant_records() -> list[dict]:
        for record in descendant_state["records"]:
            if record.get("finalized"):
                continue
            paths = sorted(record.get("paths", set()))
            record["module_count"] = len(paths)
            record["modules"] = [
                {"path": p, "expected_class": classify(p), "sha256": hash_file_cached(p)}
                for p in paths
            ]
            record["runner_writable_modules"] = [
                m for m in record["modules"] if m["expected_class"] == "runner_writable"]
            record["other_modules"] = [
                m for m in record["modules"] if m["expected_class"] == "other"]
            record["unexpected_modules"] = [
                m for m in record["modules"] if m["expected_class"] not in ("install_closure", "os_trusted")]
            record.pop("paths", None)
            record["finalized"] = True
        return descendant_state["records"]

    def permission_sample(pid: int, sample_index: int) -> dict:
        k32 = acl_helper._k32()
        targets = [
            install, install.parent, install / "bin", install / "python",
            install / "runtime", install / "python" / "Lib",
            install / "python" / "Lib" / "site-packages",
            install / "bin" / "ffplay.exe", install / "bin" / "ffprobe.exe",
            install / "python" / "python.exe",
            install / "python" / "Lib" / "site-packages" / "mediastudio",
        ]
        write_mask = 0x2 | 0x4 | 0x10 | 0x100
        allowed = []
        for target in targets:
            try:
                if not target.exists():
                    continue
                is_dir = target.is_dir()
            except OSError:
                continue
            rights = [("write_attrs_data", write_mask), ("delete", 0x10000),
                      ("write_dac", 0x40000), ("write_owner", 0x80000)]
            if is_dir:
                rights.append(("delete_child", 0x40))
            for name, mask in rights:
                if acl_helper._access_open(k32, target, mask, 0x02000000 if is_dir else 0):
                    allowed.append({"path": str(target), "right": name})
        probe = install / f"g53_2_runner_write_probe_{os.getpid()}_{sample_index}.tmp"
        created = False
        try:
            with probe.open("xb") as stream:
                stream.write(b"must be denied by read-only install root")
            created = True
            try:
                probe.unlink()
            except OSError:
                pass
        except PermissionError:
            pass
        except OSError as exc:
            allowed.append({"path": str(probe), "right": f"create_error:{type(exc).__name__}"})
        return {"allowed": allowed, "create_attempted": True, "create_allowed": created}

    report: dict = {
        "schema": "mediastudio.g53.2.real-scope-experiments.v1",
        "started_utc": now_utc(),
        "install_root": str(install), "data_root": str(data_root),
        "work_dir": str(work_dir), "writable_cwd": str(writable_cwd),
        "account": None, "token": None, "initial_environment": {
            k: os.environ.get(k) for k in ("USERNAME", "USERDOMAIN", "USERPROFILE", "LOCALAPPDATA",
                                           "APPDATA", "TEMP", "TMP", "TMPDIR", "PATH", "PYTHONPATH",
                                           "PYTHONHOME", "MEDIASTUDIO_RUNTIME_DIR",
                                           "QT_QPA_PLATFORM", "QT_QPA_FONTDIR")},
        "instrumentation": {
            "production_code_modified": False,
            "runtimeclosure_verify_wrapper": False,
            "pcmworkerlaunch_wrappers": False,
            "subprocess_popen_wrapper": False,
            "worker_verbose_flag_added_by_harness": False,
            "worker_stderr_copy_before_cleanup": False,
        },
        "failure": None, "checks": {}, "all_checks_ok": False,
    }
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.OpenProcessToken.restype = wintypes.BOOL
    windows_root = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
    hproc = wintypes.HANDLE()
    token_info: dict = {}
    if adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(hproc)):
        n = wintypes.DWORD()
        adv.GetTokenInformation(hproc, 25, None, 0, ctypes.byref(n))
        buf = ctypes.create_string_buffer(n.value)
        if adv.GetTokenInformation(hproc, 25, buf, n.value, ctypes.byref(n)):
            sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
            text = ctypes.c_wchar_p()
            adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
            if adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
                token_info["integrity_sid"] = text.value
                k32.LocalFree(text)
        k32.CloseHandle(hproc)
    report["token"] = token_info
    report["account"] = os.environ.get("USERNAME")
    report["whoami"] = None
    try:
        import subprocess as _subprocess_before_patch
        report["whoami"] = _subprocess_before_patch.run(["whoami.exe"], capture_output=True, text=True).stdout.strip()
    except Exception:
        pass

    original_verify = None
    original_worker_command = None
    original_release = None
    original_popen = None
    pm_stop = threading.Event()
    pm_thread = None
    pm_state = {"samples": 0, "allowed": [], "create_attempts": 0, "create_success": 0, "errors": []}
    try:
        report["whoami_user_csv"] = __import__("subprocess").run(
            ["whoami.exe", "/user", "/fo", "csv"], capture_output=True, text=True).stdout.strip()
        if "pcm-runner" not in report["whoami"].lower():
            raise RuntimeError("probe must run as pcm-runner")
        if token_info.get("integrity_sid") != "S-1-16-8192":
            raise RuntimeError(f"probe must run at Medium integrity, got {token_info}")

        from mediastudio.engines.mlt.pcm_runtime_identity import (
            RuntimeClosure, check_runtime_deployment_readonly_for_current_user,
        )
        from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
        from mediastudio.engines.mlt.pcm_worker_launch import (
            PCMWorkerLaunch, capture_standalone_runtime_closure,
        )
        from mediastudio.playback.pcm_production import ProductionPCMPlayback
        import mediastudio.engines.mlt.pcm_stream as pcm_stream

        capture_s = time.perf_counter()
        closure = capture_standalone_runtime_closure(install)
        report["closure"] = {
            "manifest_sha256": closure.manifest_sha256, "file_count": closure.file_count,
            "total_bytes": closure.total_bytes,
            "capture_s": round(time.perf_counter() - capture_s, 3),
        }
        report["permission_negative"] = {}
        before_audit = check_runtime_deployment_readonly_for_current_user(closure).to_dict()
        report["permission_negative"]["production_audit_before"] = before_audit
        report["permission_negative"]["manual_audit_before"] = acl_helper._manual_audit(install)
        # Seed benign sentinels in every runner-writable area relevant to E08/E04.
        for d, tag in ((data_root / "temp", "data_temp"), (data_root / "out", "data_out"),
                       (data_root / "LocalAppData", "localappdata"),
                       (data_root / "webengine_profile", "webengine_profile"),
                       (data_root / "webengine_cache", "webengine_cache"),
                       (writable_cwd, "writable_cwd")):
            sentinels.extend(seed_sentinels(d, tag))

        # Instrumentation: no production source edits; all wrappers restore/exit with process.
        report["instrumentation"]["runtimeclosure_verify_wrapper"] = True
        original_verify = RuntimeClosure.verify
        def timed_verify(self):
            event("closure_verify_begin", manifest_sha256=self.manifest_sha256)
            start = time.perf_counter()
            try:
                result = original_verify(self)
            except BaseException as exc:
                event("closure_verify_raised", duration_ms=round((time.perf_counter() - start) * 1000.0, 3),
                      error=type(exc).__name__)
                raise
            event("closure_verify_end", duration_ms=round((time.perf_counter() - start) * 1000.0, 3))
            return result
        RuntimeClosure.verify = timed_verify
        report["instrumentation"]["pcmworkerlaunch_wrappers"] = True
        original_from = PCMWorkerLaunch.from_runtime_closure.__func__
        def traced_from(cls, closure_arg):
            event("from_runtime_closure_begin")
            try:
                return original_from(cls, closure_arg)
            finally:
                event("from_runtime_closure_end")
        PCMWorkerLaunch.from_runtime_closure = classmethod(traced_from)
        original_verify_current = PCMWorkerLaunch.verify_current
        def traced_verify_current(self):
            event("verify_current_begin")
            try:
                return original_verify_current(self)
            finally:
                event("verify_current_end")
        PCMWorkerLaunch.verify_current = traced_verify_current

        original_worker_command = pcm_stream._worker_command
        def verbose_worker_command(worker_launch, lease):
            cmd = list(original_worker_command(worker_launch, lease))
            if "-v" not in cmd:
                idx = cmd.index("-m")
                cmd = cmd[:idx] + ["-v"] + cmd[idx:]
            return cmd
        pcm_stream._worker_command = verbose_worker_command
        report["instrumentation"]["worker_verbose_flag_added_by_harness"] = True

        original_release = pcm_stream.PCMStreamHandle._release_resources
        worker_verbose_log = out_dir / "worker_import_verbose.log"
        def copy_stderr_before_release(handle_self, *a, **k):
            try:
                p = handle_self._stderr_path
                if p.exists():
                    data = p.read_bytes()
                    if len(data) >= verbose_copy["bytes"]:
                        worker_verbose_log.write_bytes(data)
                        verbose_copy.update({"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                                             "path": str(worker_verbose_log)})
            except Exception as exc:
                event("worker_stderr_copy_error", error=repr(exc))
            return original_release(handle_self, *a, **k)
        pcm_stream.PCMStreamHandle._release_resources = copy_stderr_before_release
        report["instrumentation"]["worker_stderr_copy_before_cleanup"] = True

        report["instrumentation"]["subprocess_popen_wrapper"] = True
        original_popen = __import__("subprocess").Popen
        def traced_popen(*popenargs, **kwargs):
            command = popenargs[0] if popenargs else kwargs.get("args", [])
            if isinstance(command, (str, bytes, os.PathLike)):
                command = [os.fspath(command)]
            command = [str(x) for x in command]
            exe = command[0] if command else ""
            name = Path(exe).name.lower()
            joined = " ".join(command).lower()
            if "pcm_stream_worker" in joined:
                kind = "worker"
            elif name == "ffplay.exe":
                kind = "ffplay"
            elif name == "ffprobe.exe":
                kind = "ffprobe"
            else:
                kind = "other"
            if kind == "worker":
                try:
                    lease_index = command.index("--lease")
                    lease_path = Path(command[lease_index + 1])
                    lease_sentinels.extend(seed_sentinels(lease_path, "worker_lease"))
                except Exception as exc:
                    event("worker_lease_sentinel_error", error=repr(exc))
            env_arg = kwargs.get("env")
            env_map = env_arg if env_arg is not None else os.environ
            env_keys_wanted = (
                "PATH", "TEMP", "TMP", "TMPDIR", "PATHEXT", "COMSPEC", "PYTHONPATH",
                "PYTHONHOME", "MEDIASTUDIO_RUNTIME_DIR", "USERNAME", "USERDOMAIN",
                "USERPROFILE", "LOCALAPPDATA", "APPDATA", "QT_QPA_PLATFORM",
                "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE")
            env_subset = {}
            for wanted in env_keys_wanted:
                value = env_map.get(wanted)
                if value is None:
                    value = next((v for key, v in env_map.items()
                                  if str(key).lower() == wanted.lower()), None)
                env_subset[wanted] = value
            cwd = kwargs.get("cwd") or os.getcwd()
            event("popen_begin", kind=kind, executable=exe, command=command,
                  cwd=str(cwd), inherits_env=env_arg is None, inherits_cwd=kwargs.get("cwd") is None)
            start = time.perf_counter()
            proc = original_popen(*popenargs, **kwargs)
            event("popen_returned", kind=kind, pid=proc.pid,
                  duration_ms=round((time.perf_counter() - start) * 1000.0, 3))
            rec = {
                "kind": kind, "pid": proc.pid, "ppid": os.getpid(),
                "command": command, "exe": exe, "cwd": str(cwd),
                "env_subset": env_subset, "inherits_env": env_arg is None,
                "inherits_cwd": kwargs.get("cwd") is None,
                "token": process_integrity(proc.pid),
            }
            with state_lock:
                processes.append(rec)
            if kind == "worker":
                descendant_state["watch_worker_pids"].add(proc.pid)
            start_monitor(proc.pid, kind, proc)
            return proc
        __import__("subprocess").Popen = traced_popen

        def perm_monitor():
            idx = 0
            while not pm_stop.is_set():
                try:
                    sample = permission_sample(os.getpid(), idx)
                    pm_state["samples"] += 1
                    if sample["create_attempted"]:
                        pm_state["create_attempts"] += 1
                    if sample["create_allowed"]:
                        pm_state["create_success"] += 1
                    if sample["allowed"]:
                        for item in sample["allowed"]:
                            if len(pm_state["allowed"]) < 20 and item not in pm_state["allowed"]:
                                pm_state["allowed"].append(item)
                except Exception as exc:
                    if len(pm_state["errors"]) < 5:
                        pm_state["errors"].append(repr(exc))
                idx += 1
                time.sleep(0.05)
        pm_thread = threading.Thread(target=perm_monitor, name="g532-perm-monitor", daemon=True)
        pm_thread.start()

        report["scenario"] = args.scenario
        base_dir = data_root / "temp"
        placeholder = None
        if args.scenario == "s2":
            from dataclasses import replace
            from mediastudio.core.project import Project
            s2_root = data_root / "temp" / "s2_samples"
            phase12_dir = s2_root / "phase12"
            project_json = phase12_dir / "phase12_demo.project.json"
            if not project_json.is_file():
                raise RuntimeError(f"S2 demo project is missing: {project_json}")
            project = Project.load(project_json, check_files=False)
            project = Project(**{
                **project.__dict__,
                "media_assets": [
                    replace(asset, path=str((phase12_dir / asset.path).resolve()))
                    for asset in project.media_assets
                ],
            })
            base_dir = phase12_dir
            placeholder = (s2_root / "v1_base.mp4").resolve()
            if not placeholder.is_file():
                raise RuntimeError(f"S2 placeholder is missing: {placeholder}")
        else:
            project, wav = acl_helper._write_project_assets(base_dir)
        authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
        if args.scenario == "s2":
            decision = authorizer.authorize(project, base_dir=base_dir, placeholder_path=placeholder)
        else:
            decision = authorizer.authorize(project, base_dir=base_dir)
        report["authorize"] = {"allowed": getattr(decision, "allowed", False),
                                "denial": getattr(getattr(decision, "denial", None), "to_dict", lambda: None)()}
        if not decision.allowed:
            raise RuntimeError(f"authorization denied: {decision.denial}")
        if args.scenario == "s2":
            session = ProductionPCMPlayback(
                authorizer, decision.grant, project, base_dir=base_dir, placeholder_path=placeholder)
        else:
            session = ProductionPCMPlayback(authorizer, decision.grant, project, base_dir=base_dir)
        playback = {}
        try:
            if args.scenario == "s2":
                start_process_tree_monitor()
            session.request_play(0)
            deadline = time.monotonic() + 90.0
            saw_playing = False
            while time.monotonic() < deadline:
                session.poll()
                if session.controller.state == "playing":
                    saw_playing = True
                if saw_playing and authorizer.snapshot(decision.grant).active_epochs == 0:
                    break
                time.sleep(0.01)
            snap = authorizer.snapshot(decision.grant)
            token = int(session.controller.token)
            rec = session._records.get(token) or {}
            handle = rec.get("handle")
            ffplay = rec.get("ffplay_proc")
            terminal = rec.get("terminal_event") or {}
            result = handle.result if handle is not None else None
            playback = {
                "saw_playing": saw_playing, "controller_state": session.controller.state,
                "active_epochs": snap.active_epochs, "activity": snap.activity, "lifecycle": snap.lifecycle,
                "terminal_kind": rec.get("terminal_kind"), "terminal_cleanup_confirmed": terminal.get("cleanup_confirmed"),
                "permit_released": rec.get("released") is True, "cleanup_failed": rec.get("cleanup_failed", False),
                "worker_pid": getattr(handle, "worker_pid", None), "ffplay_pid": getattr(ffplay, "pid", None),
                "ffplay_returncode": None if ffplay is None else ffplay.poll(),
                "handle_closed": bool(handle is not None and handle.closed),
                "lease_removed": bool(handle is not None and not handle._lease.exists()),
                "handle_result": None if result is None else {
                    "state": result.state.value, "outcome": result.outcome.value,
                    "worker_returncode": result.worker_returncode,
                    "worker_cleanup_verified": result.worker_cleanup_verified,
                    "expected_pcm_bytes": result.expected_pcm_bytes,
                    "delivered_pcm_bytes": result.delivered_pcm_bytes,
                    "consumed_pcm_bytes": result.consumed_pcm_bytes,
                },
            }
            if not saw_playing or snap.active_epochs != 0 or rec.get("terminal_kind") != "completed" or rec.get("released") is not True:
                raise RuntimeError(f"PCM playback did not complete: {playback}")
            authorizer.revoke(decision.grant, reason="G5.3.2/6 real scope experiment complete")
        finally:
            try:
                session.close(timeout=10)
            except Exception:
                pass
            try:
                if authorizer.snapshot(decision.grant).lifecycle != "CLOSED":
                    authorizer.revoke(decision.grant, reason="G5.3.2/6 teardown")
            except Exception:
                pass
        report["playback"] = playback
        authorizer_revoked = True

        # stop permission monitor and module monitors
        pm_stop.set()
        if pm_thread is not None:
            pm_thread.join(2)
        for rec, stop, th in monitors:
            stop.set()
            th.join(2)
        descendant_state["stop"].set()
        if descendant_state["thread"] is not None:
            descendant_state["thread"].join(2)
        for rec in module_records.values():
            paths = sorted(rec["paths"])
            rec["module_count"] = len(paths)
            rec["modules"] = [
                {"path": p, "expected_class": classify(p), "sha256": hash_file_cached(p)}
                for p in paths
            ]
            rec.pop("paths", None)
            rec["runner_writable_modules"] = [m for m in rec["modules"] if m["expected_class"] == "runner_writable"]
            rec["other_modules"] = [m for m in rec["modules"] if m["expected_class"] == "other"]
        report["processes"] = [
            {**p, "modules": module_records.get(p["pid"], {})} for p in processes
        ]
        report["permission_negative"]["monitor"] = pm_state
        report["permission_negative"]["production_audit_after"] = check_runtime_deployment_readonly_for_current_user(closure).to_dict()
        report["permission_negative"]["manual_audit_after"] = acl_helper._manual_audit(install)
        closure_after = capture_standalone_runtime_closure(install)
        report["closure_after"] = {
            "manifest_sha256": closure_after.manifest_sha256,
            "file_count": closure_after.file_count, "total_bytes": closure_after.total_bytes,
            "changed": closure_after.manifest_sha256 != closure.manifest_sha256,
        }
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-8000:]}
    finally:
        pm_stop.set()
        if pm_thread is not None:
            pm_thread.join(2)
        for rec, stop, th in monitors:
            stop.set()
            th.join(2)
        descendant_state["stop"].set()
        if descendant_state["thread"] is not None and descendant_state["thread"].is_alive():
            descendant_state["thread"].join(2)
        # restore instrumentation in this process (if any was installed)
        try:
            if original_verify is not None:
                RuntimeClosure.verify = original_verify
            if original_popen is not None:
                __import__("subprocess").Popen = original_popen
            if original_worker_command is not None:
                pcm_stream._worker_command = original_worker_command
            if original_release is not None:
                pcm_stream.PCMStreamHandle._release_resources = original_release
        except Exception:
            pass

    # Ensure unfinalized module records / processes are still reported on failure.
    if "processes" not in report:
        for rec in module_records.values():
            paths = sorted(rec.get("paths", set()))
            rec["module_count"] = len(paths)
            rec["modules"] = [{"path": p, "expected_class": classify(p), "sha256": hash_file_cached(p)} for p in paths]
            rec.pop("paths", None)
            rec["runner_writable_modules"] = [m for m in rec["modules"] if m["expected_class"] == "runner_writable"]
            rec["other_modules"] = [m for m in rec["modules"] if m["expected_class"] == "other"]
        report["processes"] = [{**p, "modules": module_records.get(p["pid"], {})} for p in processes]

    report["worker_spawned_ffprobe"] = finalize_descendant_records()

    # Worker import verbose log analysis
    worker_verbose = {"log_path": verbose_copy["path"], "bytes": verbose_copy["bytes"],
                      "sha256": verbose_copy["sha256"], "import_paths": [], "watched_lines": []}
    watched = []
    if verbose_copy["path"]:
        try:
            text = Path(verbose_copy["path"]).read_text(encoding="utf-8", errors="replace")
            paths = sorted(set(re.findall(r"(?i)([A-Za-z]:\\[^\r\n'\"<>|]+?\.(?:py|pyc|pyd|dll))", text)))
            worker_verbose["import_paths"] = [{"path": p, "expected_class": classify(p)} for p in paths]
            sentinel_paths = {
                os.path.normcase(str(Path(item["path"]).resolve()))
                for item in (*sentinels, *lease_sentinels) if "path" in item}
            for line in text.splitlines():
                lowered = line.lower()
                if "g53_2_sentinel" in lowered or any(path in lowered for path in sentinel_paths):
                    watched.append(line[:800])
        except Exception as exc:
            worker_verbose["error"] = repr(exc)
    worker_verbose["watched_lines"] = watched[:100]
    worker_verbose["runner_writable_import_paths"] = [
        p for p in worker_verbose["import_paths"] if p["expected_class"] == "runner_writable"]
    worker_verbose["unexpected_import_paths"] = [
        p for p in worker_verbose["import_paths"] if p["expected_class"] not in ("install_closure", "os_trusted")]
    report["worker_import_verbose"] = worker_verbose
    report["sentinels"] = {"seeded": sentinels, "lease_injected": lease_sentinels}
    report["events"] = events
    report["timeline"] = {}
    try:
        popens = [(i, e) for i, e in enumerate(events) if e.get("event") == "popen_begin"]
        gaps = []
        for i, popen_event in popens:
            previous = [e for e in events[:i] if e.get("event") == "closure_verify_end"]
            if previous:
                last = previous[-1]
                gaps.append({
                    "kind": popen_event.get("kind"), "executable": popen_event.get("executable"),
                    "popen_begin_ms": popen_event.get("monotonic_ms"),
                    "last_closure_verify_end_ms": last.get("monotonic_ms"),
                    "verify_to_popen_ms": round(popen_event["monotonic_ms"] - last["monotonic_ms"], 3),
                })
        report["timeline"] = {
            "gap_list": gaps,
            "closure_verify_calls": [
                {"seq": e["seq"], "start_monotonic_ms": e["monotonic_ms"],
                 "duration_ms": e.get("duration_ms")}
                for e in events if e.get("event") == "closure_verify_end"],
            "from_runtime_closure_count": sum(1 for e in events if e.get("event") == "from_runtime_closure_begin"),
            "verify_current_count": sum(1 for e in events if e.get("event") == "verify_current_begin"),
            "popen_begin": [e for _i, e in popens],
        }
    except BaseException as exc:
        report["timeline"] = {"error": repr(exc)}

    # Summaries and scope-limited gate checks
    try:
        procs = report.get("processes", [])
        kinds = {k: [p for p in procs if p["kind"] == k] for k in ("worker", "ffprobe", "ffplay")}
        all_mods = [m for p in procs for m in p.get("modules", {}).get("modules", [])]
        desc_records = report.get("worker_spawned_ffprobe", [])
        desc_mods = [m for record in desc_records for m in record.get("modules", [])]
        all_mods = [*all_mods, *desc_mods]
        sentinel_path_set = {
            os.path.normcase(str(Path(item["path"]).resolve()))
            for item in (*sentinels, *lease_sentinels) if "path" in item}
        sentinel_module_hits = [
            m for m in all_mods
            if os.path.normcase(str(Path(m["path"]).resolve())) in sentinel_path_set]
        writable_modules = [m for m in all_mods if m["expected_class"] == "runner_writable"]
        other_modules = [m for m in all_mods if m["expected_class"] == "other"]
        ffprobe_writable = [m for p in kinds["ffprobe"] for m in p.get("modules", {}).get("runner_writable_modules", [])]
        worker_writable = [m for p in kinds["worker"] for m in p.get("modules", {}).get("runner_writable_modules", [])]
        ffplay_writable = [m for p in kinds["ffplay"] for m in p.get("modules", {}).get("runner_writable_modules", [])]
        report["e04_summary"] = {
            "ffprobe_invocations": len(kinds["ffprobe"]),
            "ffprobe_pids": [p["pid"] for p in kinds["ffprobe"]],
            "ffprobe_inherits_env": [p["inherits_env"] for p in kinds["ffprobe"]],
            "ffprobe_inherits_cwd": [p["inherits_cwd"] for p in kinds["ffprobe"]],
            "ffprobe_cwds": [p["cwd"] for p in kinds["ffprobe"]],
            "ffprobe_env_keys": [
                sorted(k for k, v in p["env_subset"].items() if v is not None)
                for p in kinds["ffprobe"]],
            "ffprobe_path_env": [p["env_subset"].get("PATH") for p in kinds["ffprobe"]],
            "ffprobe_writable_modules": ffprobe_writable,
            "ffprobe_module_counts": [p.get("modules", {}).get("module_count", 0) for p in kinds["ffprobe"]],
        }
        report["e08_summary"] = {
            "worker_invocations": len(kinds["worker"]), "ffplay_invocations": len(kinds["ffplay"]),
            "ffprobe_invocations": len(kinds["ffprobe"]),
            "worker_writable_modules": worker_writable, "ffplay_writable_modules": ffplay_writable,
            "ffprobe_writable_modules": ffprobe_writable,
            "all_loaded_module_count": len(all_mods), "runner_writable_loaded": writable_modules,
            "other_loaded": other_modules,
            "worker_verbose_bytes": verbose_copy["bytes"],
            "worker_import_count": len(worker_verbose["import_paths"]),
            "worker_import_writable": worker_verbose["runner_writable_import_paths"],
            "worker_import_unexpected": worker_verbose["unexpected_import_paths"],
            "sentinel_watched_lines": watched[:10],
        }
        s2_records = []
        for record in desc_records:
            peb = record.get("peb") or {}
            environment = peb.get("environment") or {}
            s2_records.append({
                "pid": record.get("pid"), "ppid": record.get("ppid"),
                "exe": record.get("exe"), "discovery": record.get("discovery"),
                "token": record.get("token"),
                "peb_ok": record.get("peb_ok") is True,
                "peb_attempts": record.get("peb_attempts"),
                "peb_last_error": record.get("peb_last_error"),
                "image_path": peb.get("image_path"),
                "commandline": peb.get("commandline"),
                "cwd": peb.get("cwd"),
                "environment": environment,
                "env_keys": sorted(environment),
                "module_count": record.get("module_count", 0),
                "module_samples": record.get("samples"),
                "runner_writable_modules": record.get("runner_writable_modules", []),
                "unexpected_modules": record.get("unexpected_modules", []),
            })
        report["s2_summary"] = {
            "scenario": args.scenario,
            "worker_spawned_ffprobe_count": len(desc_records),
            "worker_spawned_ffprobe": s2_records,
        }
        perm = report.get("permission_negative", {})
        mon = perm.get("monitor", {})
        report["e01_summary"] = {
            "production_audit_before_ok": perm.get("production_audit_before", {}).get("ok") is True,
            "production_audit_after_ok": perm.get("production_audit_after", {}).get("ok") is True,
            "production_audit_before_violations": perm.get("production_audit_before", {}).get("violations"),
            "production_audit_after_violations": perm.get("production_audit_after", {}).get("violations"),
            "manual_audit_before_all_denied": perm.get("manual_audit_before", {}).get("all_write_denied") is True,
            "manual_audit_after_all_denied": perm.get("manual_audit_after", {}).get("all_write_denied") is True,
            "monitor_samples": mon.get("samples", 0),
            "monitor_create_attempts": mon.get("create_attempts", 0),
            "monitor_create_success": mon.get("create_success", 0),
            "monitor_allowed": mon.get("allowed", []),
            "monitor_errors": mon.get("errors", []),
            "manifest_unchanged": report.get("closure_after", {}).get("changed") is False,
        }
        report["checks"] = {
            "ran_as_medium_pcm_runner": report.get("token", {}).get("integrity_sid") == "S-1-16-8192"
                and "pcm-runner" in (report.get("whoami") or "").lower(),
            "closure_unchanged_during_experiment": report.get("closure_after", {}).get("changed") is False
                and report.get("closure_after", {}).get("manifest_sha256") == report.get("closure", {}).get("manifest_sha256"),
            "permission_audit_before_after_ok": report["e01_summary"]["production_audit_before_ok"]
                and report["e01_summary"]["production_audit_after_ok"],
            "manual_tree_audit_before_after_denied": report["e01_summary"]["manual_audit_before_all_denied"]
                and report["e01_summary"]["manual_audit_after_all_denied"],
            "permission_monitor_no_allowed": report["e01_summary"]["monitor_samples"] > 0
                and report["e01_summary"]["monitor_create_attempts"] > 0
                and report["e01_summary"]["monitor_create_success"] == 0
                and report["e01_summary"]["monitor_allowed"] == []
                and report["e01_summary"]["monitor_errors"] == [],
            "authorize_allowed": report.get("authorize", {}).get("allowed") is True,
            "playback_completed_naturally": report.get("playback", {}).get("terminal_kind") == "completed"
                and report.get("playback", {}).get("terminal_cleanup_confirmed") is True
                and report.get("playback", {}).get("permit_released") is True
                and report.get("playback", {}).get("ffplay_returncode") == 0
                and report.get("playback", {}).get("handle_closed") is True
                and report.get("playback", {}).get("lease_removed") is True,
            "ffprobe_invocations_observed_and_modules": len(kinds["ffprobe"]) >= 1
                and all(p.get("modules", {}).get("module_count", 0) > 0 for p in kinds["ffprobe"]),
            "worker_ffplay_invocations_observed_and_modules": len(kinds["worker"]) == 1 and len(kinds["ffplay"]) == 1
                and all(p.get("modules", {}).get("module_count", 0) > 0 for p in kinds["worker"] + kinds["ffplay"]),
            "ffprobe_no_runner_writable_modules": not ffprobe_writable,
            "ffprobe_explicit_minimal_contract": (
                len(kinds["ffprobe"]) >= 1
                and all(p["inherits_env"] is False for p in kinds["ffprobe"])
                and all(p["inherits_cwd"] is False for p in kinds["ffprobe"])
                and all(Path(p["cwd"]).resolve() == (install / "bin").resolve() for p in kinds["ffprobe"])
                and all(
                    {k for k, v in p["env_subset"].items() if v is not None}
                    == {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH"}
                    and Path(p["env_subset"]["PATH"]).resolve() == (windows_root / "System32").resolve()
                    for p in kinds["ffprobe"])
            ),
            "expected_pcm_bytes_for_scenario": (
                (report.get("playback", {}).get("handle_result") or {}).get("expected_pcm_bytes")
                == (1536000 if args.scenario == "s2" else 192000)
                and (report.get("playback", {}).get("handle_result") or {}).get("consumed_pcm_bytes")
                == (1536000 if args.scenario == "s2" else 192000)
            ),
            "worker_ffplay_no_runner_writable_modules": not worker_writable and not ffplay_writable,
            "no_runner_writable_or_other_modules": not writable_modules and not other_modules,
            "worker_verbose_captured_and_nonempty": verbose_copy["bytes"] > 0 and len(worker_verbose["import_paths"]) > 0,
            "worker_imports_no_runner_writable_or_unexpected": not worker_verbose["runner_writable_import_paths"]
                and not worker_verbose["unexpected_import_paths"],
            "no_sentinel_import_or_module_loaded": not watched and not sentinel_module_hits,
            "timeline_captured": len(report.get("events", [])) > 0
                and report.get("timeline", {}).get("verify_current_count", 0) >= 1
                and len(report.get("timeline", {}).get("gap_list", [])) == len(kinds["ffprobe"]) + 2,
        }
        if args.scenario == "s2":
            def explicit_s2_record(record: dict) -> bool:
                environment = record.get("environment") or {}
                image_path = record.get("image_path") or ""
                cwd = record.get("cwd") or ""
                path_value = environment.get("Path") or ""
                return bool(
                    record.get("peb_ok") is True
                    and image_path and Path(image_path).resolve() == (install / "bin" / "ffprobe.exe").resolve()
                    and cwd and Path(cwd).resolve() == (install / "bin").resolve()
                    and set(environment) == {"SystemRoot", "WINDIR", "SystemDrive", "Path"}
                    and path_value and Path(path_value).resolve() == (windows_root / "System32").resolve()
                )
            report["checks"].update({
                "s2_worker_placeholder_ffprobe_observed_once": len(desc_records) == 1,
                "s2_worker_placeholder_ffprobe_explicit_bound_contract": (
                    len(desc_records) == 1 and all(explicit_s2_record(r) for r in s2_records)),
                "s2_worker_placeholder_ffprobe_no_writable_or_unexpected_modules": (
                    len(desc_records) == 1
                    and all(r.get("module_count", 0) > 0 for r in desc_records)
                    and not any(r.get("runner_writable_modules") for r in desc_records)
                    and not any(r.get("unexpected_modules") for r in desc_records)),
            })
        report["all_checks_ok"] = all(report["checks"].values())
    except BaseException as exc:
        report["summary_failure"] = repr(exc) + "\n" + traceback.format_exc()[-2000:]
        report["all_checks_ok"] = False
    report["ended_utc"] = now_utc()
    args.result.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("all_checks_ok") and not report.get("failure") else 1


if __name__ == "__main__":
    raise SystemExit(main())
