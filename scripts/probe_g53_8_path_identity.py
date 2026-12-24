#!/usr/bin/env python3
"""G5.3.8 E05 path identity experiments (real installed root + disposable replica).

Read-only on the real installed Host. Destructive path operations are confined
to the explicitly supplied disposable replica/sandbox. Harness-only; production
code is not modified.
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
import shutil
import stat as stat_module
import subprocess
import sys
import time
import traceback


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD), ("ftCreationTime", FILETIME),
        ("ftLastAccessTime", FILETIME), ("ftLastWriteTime", FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD), ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD), ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD), ("nFileIndexLow", wintypes.DWORD),
    ]


class FILE_ID_INFO(ctypes.Structure):
    _fields_ = [("VolumeSerialNumber", ctypes.c_uint64), ("FileId", ctypes.c_ubyte * 16)]


class FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
    _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _k32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    k32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
    k32.GetFileInformationByHandle.restype = wintypes.BOOL
    k32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    return k32


def path_identity(path: Path) -> dict:
    k32 = _k32()
    p = Path(path)
    invalid = ctypes.c_void_p(-1).value
    try:
        resolved_path = str(p.resolve(strict=False))
    except OSError as exc:
        resolved_path = None
    result = {"path": str(p), "resolved_path": resolved_path, "opened": False}
    try:
        lstat = os.lstat(p)
        result["lstat_attributes_hex"] = hex(getattr(lstat, "st_file_attributes", 0))
        result["lstat_reparse_tag_hex"] = hex(getattr(lstat, "st_reparse_tag", 0))
        result["lstat_is_symlink"] = stat_module.S_ISLNK(lstat.st_mode)
        result["lstat_reparse_point"] = bool(getattr(lstat, "st_file_attributes", 0) & 0x400)
    except OSError as exc:
        result["lstat_error"] = repr(exc)
    try:
        handle = k32.CreateFileW(str(p), 0x00000080, 0x00000007, None, 3, 0x02000000, None)
    except OSError as exc:
        result["error"] = repr(exc)
        return result
    result["opened"] = bool(handle not in (None, 0, invalid))
    if not result["opened"]:
        result["error"] = f"CreateFileW={ctypes.get_last_error()}"
        return result
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        n = k32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        final = buffer.value if n else None
        result["final_path_by_handle"] = final
        if final:
            normalized = final[4:] if final.startswith("\\\\?\\") else final
            result["final_path_normalized"] = normalized
            result["final_equals_resolve"] = bool(
                os.path.normcase(str(Path(normalized).resolve(strict=False)))
                == os.path.normcase(result["resolved_path"])) if result["resolved_path"] else None
        info = BY_HANDLE_FILE_INFORMATION()
        if k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            result.update({
                "file_attributes_hex": hex(info.dwFileAttributes),
                "reparse_point": bool(info.dwFileAttributes & 0x400),
                "volume_serial": hex(info.dwVolumeSerialNumber),
                "file_index": f"{info.nFileIndexHigh:08x}{info.nFileIndexLow:08x}",
                "nlink": int(info.nNumberOfLinks),
                "size": (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow),
            })
        else:
            result["file_information_error"] = ctypes.get_last_error()
        file_id = FILE_ID_INFO()
        if k32.GetFileInformationByHandleEx(handle, 18, ctypes.byref(file_id), ctypes.sizeof(file_id)):
            result["file_id_info_volume"] = hex(file_id.VolumeSerialNumber)
            result["file_id_info_128"] = bytes(file_id.FileId).hex()
        tag = FILE_ATTRIBUTE_TAG_INFO()
        if k32.GetFileInformationByHandleEx(handle, 9, ctypes.byref(tag), ctypes.sizeof(tag)):
            result["reparse_tag_hex"] = hex(tag.ReparseTag)
            result["file_attributes_ex_hex"] = hex(tag.FileAttributes)
    finally:
        k32.CloseHandle(handle)
    # Also inspect the path itself without following the final reparse point.
    link_handle = k32.CreateFileW(str(p), 0x00000080, 0x00000007, None, 3, 0x02000000 | 0x00200000, None)
    if link_handle not in (None, 0, invalid):
        try:
            link_info = BY_HANDLE_FILE_INFORMATION()
            if k32.GetFileInformationByHandle(link_handle, ctypes.byref(link_info)):
                result["link_handle_attributes_hex"] = hex(link_info.dwFileAttributes)
                result["link_handle_reparse_point"] = bool(link_info.dwFileAttributes & 0x400)
            link_tag = FILE_ATTRIBUTE_TAG_INFO()
            if k32.GetFileInformationByHandleEx(link_handle, 9, ctypes.byref(link_tag), ctypes.sizeof(link_tag)):
                result["link_reparse_tag_hex"] = hex(link_tag.ReparseTag)
                result["link_file_attributes_ex_hex"] = hex(link_tag.FileAttributes)
            link_buffer = ctypes.create_unicode_buffer(32768)
            link_n = k32.GetFinalPathNameByHandleW(link_handle, link_buffer, len(link_buffer), 0)
            if link_n:
                result["link_final_path_by_handle"] = link_buffer.value
        finally:
            k32.CloseHandle(link_handle)
    if result.get("link_handle_reparse_point"):
        result["reparse_point"] = True
        if result.get("link_reparse_tag_hex"):
            result["reparse_tag_hex"] = result["link_reparse_tag_hex"]
    elif result.get("lstat_reparse_point"):
        result["reparse_point"] = True
    return result


def volume_info(path: Path) -> dict:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    anchor = Path(path).anchor
    drive_type = int(k32.GetDriveTypeW(anchor))
    name = ctypes.create_unicode_buffer(261)
    fs = ctypes.create_unicode_buffer(261)
    serial = wintypes.DWORD(); max_component = wintypes.DWORD(); flags = wintypes.DWORD()
    ok = bool(k32.GetVolumeInformationW(anchor, name, len(name), ctypes.byref(serial),
                                        ctypes.byref(max_component), ctypes.byref(flags), fs, len(fs)))
    return {"anchor": anchor, "drive_type": drive_type, "local_fixed": drive_type == 3,
            "volume_info_ok": ok, "file_system": fs.value if ok else None,
            "volume_serial": hex(serial.value) if ok else None,
            "is_unc": str(path).startswith("\\\\")}


def ancestors(path: Path) -> list[Path]:
    result = []
    cur = Path(path).resolve()
    while True:
        result.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--install-root", type=Path, required=True)
    parser.add_argument("--replica", type=Path, required=True)
    parser.add_argument("--sandbox", type=Path, required=True)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--artifact-manifest-sha256", required=True)
    args = parser.parse_args()
    install = args.install_root.resolve()
    replica = args.replica.resolve()
    sandbox = args.sandbox.resolve()
    stage = args.stage.resolve()
    out_dir = args.result.resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import probe_g53_2_real_runtime_scope as helpers

    started = datetime.now(timezone.utc).isoformat()
    t0 = time.perf_counter()
    report: dict = {
        "schema": "mediastudio.g53.exp.E05.v1",
        "experiment_id": "E05", "gap_ids": ["G53-05"],
        "code_commit": "a9cea8aaf26c1ed37a046f98897be9c0dccab892",
        "artifact_manifest_sha256": args.artifact_manifest_sha256,
        "started_utc": started,
        "environment": {
            "install_root": str(install), "replica": str(replica),
            "sandbox": str(sandbox), "stage": str(stage),
            "runner_account": os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", ""),
            "probe_pid": os.getpid(),
            "probe_token": helpers.process_integrity(os.getpid()),
        },
        "checks": {}, "real_root": {}, "replica": {}, "events": [], "failure": None,
    }

    def event(name: str, **fields) -> None:
        report["events"].append({
            "seq": len(report["events"]) + 1, "utc": datetime.now(timezone.utc).isoformat(),
            "monotonic_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "event": name, **fields,
        })

    def capture(label: str, path: Path) -> dict:
        from mediastudio.engines.mlt.pcm_worker_launch import PCMWorkerLaunch
        from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeClosureError
        nonlocal closure_objects
        start = time.perf_counter()
        result: dict = {"label": label, "input_path": str(path)}
        try:
            closure = capture_standalone_runtime_closure(path)
            closure_objects[label] = closure
            result.update({
                "accepted": True, "manifest_sha256": closure.manifest_sha256,
                "file_count": closure.file_count, "total_bytes": closure.total_bytes,
                "runtime_root": closure.runtime_root, "python_executable": closure.python_executable,
                "ffprobe_path": closure.ffprobe_path, "ffplay_path": closure.ffplay_path,
                "roots": [root.to_dict() for root in closure.roots],
                "capture_s": round(time.perf_counter() - start, 3),
            })
            try:
                launch = PCMWorkerLaunch.from_runtime_closure(closure)
                result["from_runtime_closure"] = {
                    "accepted": True, "deployment_root": str(launch.deployment_root),
                    "runtime_root": str(launch.runtime_root),
                    "python_executable": str(launch.python_executable),
                    "ffplay_path": str(launch.ffplay_path), "ffprobe_path": str(launch.ffprobe_path),
                }
            except Exception as exc:
                result["from_runtime_closure"] = {
                    "accepted": False, "error_type": type(exc).__name__,
                    "code": getattr(exc, "code", None), "message": str(exc)}
            return result
        except Exception as exc:
            result.update({
                "accepted": False, "error_type": type(exc).__name__,
                "code": getattr(exc, "code", None), "message": str(exc),
                "capture_s": round(time.perf_counter() - start, 3),
            })
        return result

    closure_objects: dict[str, object] = {}
    try:
        from mediastudio.engines.mlt.pcm_worker_launch import (
            PCMWorkerLaunch, capture_standalone_runtime_closure,
        )
        from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeClosureError
        if "pcm-runner" not in (subprocess.run(["whoami.exe"], capture_output=True, text=True).stdout or "").lower():
            raise RuntimeError("E05 probe must run as pcm-runner")
        report["environment"]["whoami"] = subprocess.run(["whoami.exe"], capture_output=True, text=True).stdout.strip()
        event("probe_started", token=report["environment"]["probe_token"])
        # ---------- Real installed root and ancestors: read-only metadata ----------
        real_ancestors = ancestors(install)
        real_metadata = []
        for component in real_ancestors:
            identity = path_identity(component)
            identity["volume"] = volume_info(component)
            real_metadata.append(identity)
        report["real_root"] = {
            "install_root_manifest": None, "ancestor_components": [str(p) for p in real_ancestors],
            "metadata": real_metadata,
            "any_reparse_in_path": any(m.get("reparse_point") for m in real_metadata),
            "any_unc_in_path": any(m.get("volume", {}).get("is_unc") for m in real_metadata),
            "any_non_local_fixed": any(not m.get("volume", {}).get("local_fixed") for m in real_metadata),
        }
        # ACL negative controls (no destructive operation on real root).
        k32 = _k32()
        write_mask = 0x2 | 0x4 | 0x10 | 0x100
        negative = {"write_probes": [], "create_attempts": 0, "create_success": 0}
        for target in (install, install.parent, install / "bin", install / "python",
                       install / "runtime", install / "python" / "python.exe",
                       install / "bin" / "ffprobe.exe"):
            try:
                is_dir = target.is_dir()
                flags = 0x02000000 if is_dir else 0
                invalid = ctypes.c_void_p(-1).value
                h = k32.CreateFileW(str(target), write_mask, 0x7, None, 3, flags, None)
                allowed = bool(h not in (None, 0, invalid))
                if allowed:
                    k32.CloseHandle(h)
                negative["write_probes"].append({"path": str(target), "allowed": allowed})
            except OSError:
                pass
        probe = install / f"g53_8_write_probe_{os.getpid()}.tmp"
        try:
            with probe.open("xb") as stream:
                stream.write(b"must be denied")
            negative["create_success"] += 1
            probe.unlink(missing_ok=True)
        except PermissionError:
            negative["create_attempts"] += 1
        except OSError:
            negative["create_attempts"] += 1
        report["real_root"]["acl_negative"] = negative
        report["real_root"]["install_root_manifest"] = None
        # Capture the real root once to record manifest + roots metadata (read-only).
        real_capture = capture("real_install", install)
        report["real_root"]["capture"] = real_capture
        report["real_root"]["closure_manifest_sha256"] = real_capture.get("manifest_sha256")
        report["checks"]["real_path_no_reparse_unc_local_fixed"] = (
            not report["real_root"]["any_reparse_in_path"]
            and not report["real_root"]["any_unc_in_path"]
            and not report["real_root"]["any_non_local_fixed"])
        report["checks"]["real_root_acl_negative_denied"] = (
            negative["create_attempts"] > 0 and negative["create_success"] == 0
            and all(not item["allowed"] for item in negative["write_probes"]))

        # ---------- Disposable replica: path identity experiments ----------
        rep = report["replica"]
        rep["initial_identity"] = path_identity(replica)
        rep["initial_metadata_root"] = path_identity(replica / "runtime")
        links = sandbox / "links"
        links.mkdir(exist_ok=True)
        work_file = replica / "python" / "Lib" / "site-packages" / "mediastudio" / "engines" / "mlt" / "pcm_stream_worker.py"
        original_worker_bytes = work_file.read_bytes()
        original_worker_sha = sha256(work_file)

        def make_junction(link: Path, target: Path) -> dict:
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.exists() or link.is_symlink():
                remove_junction(link)
            cp = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(target)],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
            return {"ok": cp.returncode == 0, "returncode": cp.returncode,
                    "stdout": cp.stdout.strip(), "stderr": cp.stderr.strip()}

        def remove_junction(link: Path) -> None:
            subprocess.run(["cmd.exe", "/c", "rmdir", str(link)], capture_output=True, text=True)

        # Baseline capture before any replica modification.
        baseline = capture("replica_pristine", replica)
        baseline_closure = closure_objects["replica_pristine"]
        baseline_manifest = baseline.get("manifest_sha256")
        rep["baseline"] = baseline

        # (1) Root junction -> same content, then different content.
        root_junction = links / "root_junction"
        make_result = make_junction(root_junction, replica)
        rep["root_junction"], rep["root_junction_same"] = make_result, None
        rep["root_junction_identity"] = path_identity(root_junction)
        rep["root_junction_same"] = capture("root_junction_same", root_junction)
        rep["root_junction_same"]["matches_baseline_manifest"] = (
            rep["root_junction_same"].get("manifest_sha256") == baseline_manifest)
        event("root_junction_same", accepted=rep["root_junction_same"].get("accepted"),
              manifest=rep["root_junction_same"].get("manifest_sha256"))
        if rep["root_junction_same"].get("accepted"):
            work_file.write_bytes(original_worker_bytes + b"\n# G53_8_E05_DIFFERENT_CONTENT\n")
            rep["root_junction_different_content_worker_sha"] = sha256(work_file)
            rep["root_junction_different"] = capture("root_junction_different", root_junction)
            event("root_junction_different", accepted=rep["root_junction_different"].get("accepted"),
                  manifest=rep["root_junction_different"].get("manifest_sha256"))
            work_file.write_bytes(original_worker_bytes)
        remove_junction(root_junction)

        # (2) Tree root junction: runtime is a junction to sibling runtime_real.
        runtime = replica / "runtime"
        runtime_real = replica / "runtime_real"
        rep["tree_root_junction"] = {"renamed_original": None, "restored": False}
        os.rename(runtime, runtime_real)
        rep["tree_root_junction"]["renamed_original"] = str(runtime_real)
        rep["tree_root_junction"]["junction_created"] = make_junction(runtime, runtime_real)
        rep["tree_root_junction"]["root_identity"] = path_identity(runtime)
        rep["tree_root_junction"]["same_content"] = capture("tree_root_junction_same", replica)
        event("tree_root_junction_same", accepted=rep["tree_root_junction"]["same_content"].get("accepted"),
              error_code=rep["tree_root_junction"]["same_content"].get("code"))
        if rep["tree_root_junction"]["same_content"].get("accepted"):
            runtime_file = runtime_real / "python" / "mlt7.py"
            if not runtime_file.is_file():
                runtime_file = next(p for p in runtime_real.rglob("*") if p.is_file() and p.stat().st_size < 100000)
            original_runtime_bytes = runtime_file.read_bytes()
            runtime_file.write_bytes(original_runtime_bytes + b"\n# G53_8_E05_RUNTIME_TREE_DIFF\n")
            rep["tree_root_junction"]["different_content_file"] = str(runtime_file)
            rep["tree_root_junction"]["different_content"] = capture("tree_root_junction_different", replica)
            runtime_file.write_bytes(original_runtime_bytes)
            event("tree_root_junction_different", accepted=rep["tree_root_junction"]["different_content"].get("accepted"))
        remove_junction(runtime)
        os.rename(runtime_real, runtime)
        rep["tree_root_junction"]["restored"] = True

        # (3) Ancestor junction: sandbox/links/ancestor_link -> sandbox.
        ancestor_link = links / "ancestor_link"
        make_result = make_junction(ancestor_link, sandbox)
        rep["ancestor_junction"] = {"created": make_result,
                                    "through_path": str(ancestor_link / replica.name),
                                    "identity": path_identity(ancestor_link)}
        rep["ancestor_junction"]["capture"] = capture("ancestor_junction", ancestor_link / replica.name)
        event("ancestor_junction", accepted=rep["ancestor_junction"]["capture"].get("accepted"))
        remove_junction(ancestor_link)

        # (4) Rename deployment root and swap to junction -> same content (stage), then moved changed.
        moved = sandbox / "replica_moved"
        rep["directory_swap"] = {}
        os.rename(replica, moved)
        rep["directory_swap"]["moved_to"] = str(moved)
        rep["directory_swap"]["same_content_junction"] = make_junction(replica, stage)
        try:
            baseline_closure.verify()
            rep["directory_swap"]["same_content_verify"] = {"accepted": True}
        except Exception as exc:
            rep["directory_swap"]["same_content_verify"] = {
                "accepted": False, "error_type": type(exc).__name__, "code": getattr(exc, "code", None)}
        try:
            launch_after_swap = PCMWorkerLaunch.from_runtime_closure(baseline_closure)
            rep["directory_swap"]["same_content_from_runtime_closure"] = {
                "accepted": True, "deployment_root": str(launch_after_swap.deployment_root),
                "runtime_root": str(launch_after_swap.runtime_root)}
        except Exception as exc:
            rep["directory_swap"]["same_content_from_runtime_closure"] = {
                "accepted": False, "error_type": type(exc).__name__, "code": getattr(exc, "code", None)}
        event("directory_swap_same_content", verify=rep["directory_swap"]["same_content_verify"])
        remove_junction(replica)
        moved_worker = moved / "python" / "Lib" / "site-packages" / "mediastudio" / "engines" / "mlt" / "pcm_stream_worker.py"
        original_moved_bytes = moved_worker.read_bytes()
        moved_worker.write_bytes(original_moved_bytes + b"\n# G53_8_E05_SWAP_DIFFERENT\n")
        rep["directory_swap"]["different_content_junction"] = make_junction(replica, moved)
        try:
            baseline_closure.verify()
            rep["directory_swap"]["different_content_verify"] = {"accepted": True}
        except Exception as exc:
            rep["directory_swap"]["different_content_verify"] = {
                "accepted": False, "error_type": type(exc).__name__, "code": getattr(exc, "code", None)}
        event("directory_swap_different_content", verify=rep["directory_swap"]["different_content_verify"])
        moved_worker.write_bytes(original_moved_bytes)
        remove_junction(replica)
        os.rename(moved, replica)

        # (5) Hardlink: same content, changed file identity, then modify through alias.
        rep["hardlink"] = {}
        hl_before = path_identity(work_file)
        rep["hardlink"]["before"] = hl_before
        sentinel = sandbox / "hardlink_same_content_sentinel.py"
        if sentinel.exists():
            sentinel.unlink()
        sentinel.write_bytes(original_worker_bytes)
        rep["hardlink"]["sentinel_before"] = path_identity(sentinel)
        work_file.unlink()
        os.link(sentinel, work_file)
        hl_after = path_identity(work_file)
        rep["hardlink"]["after"] = hl_after
        rep["hardlink"]["same_content_verify"] = None
        try:
            baseline_closure.verify()
            rep["hardlink"]["same_content_verify"] = {"accepted": True}
        except Exception as exc:
            rep["hardlink"]["same_content_verify"] = {
                "accepted": False, "error_type": type(exc).__name__, "code": getattr(exc, "code", None)}
        event("hardlink_same_content", before=hl_before.get("file_id_info_128"),
              after=hl_after.get("file_id_info_128"), verify=rep["hardlink"]["same_content_verify"])
        sentinel.write_bytes(sentinel.read_bytes() + b"\n# G53_8_E05_HARDLINK_ALIAS_CHANGED\n")
        try:
            baseline_closure.verify()
            rep["hardlink"]["alias_changed_verify"] = {"accepted": True}
        except Exception as exc:
            rep["hardlink"]["alias_changed_verify"] = {
                "accepted": False, "error_type": type(exc).__name__, "code": getattr(exc, "code", None)}
        # restore original target bytes and remove alias
        work_file.unlink(missing_ok=True)
        work_file.write_bytes(original_worker_bytes)
        sentinel.unlink(missing_ok=True)
        try:
            baseline_closure.verify()
            rep["hardlink"]["restored_verify"] = {"accepted": True}
        except Exception as exc:
            rep["hardlink"]["restored_verify"] = {
                "accepted": False, "error_type": type(exc).__name__, "code": getattr(exc, "code", None)}

        rep["final_identity_worker"] = path_identity(work_file)
        rep["final_identity_replica"] = path_identity(replica)
        rep["final_metadata_root"] = path_identity(replica / "runtime")
        rep["final_worker_sha_equals_original"] = sha256(work_file) == original_worker_sha
        rep["replica_restored_manifest_equals_baseline"] = (
            capture("replica_restored", replica).get("manifest_sha256") == baseline_manifest)
        checks = report["checks"]
        checks["root_junction_accepted"] = rep["root_junction_same"].get("accepted") is True
        checks["root_junction_different_content_accepted"] = rep.get("root_junction_different", {}).get("accepted") is True
        checks["tree_root_junction_accepted"] = rep["tree_root_junction"].get("same_content", {}).get("accepted") is True
        checks["ancestor_junction_accepted"] = rep["ancestor_junction"].get("capture", {}).get("accepted") is True
        checks["directory_swap_same_content_verify_accepted"] = (
            rep["directory_swap"].get("same_content_verify", {}).get("accepted") is True)
        checks["directory_swap_different_content_verify_rejected"] = (
            rep["directory_swap"].get("different_content_verify", {}).get("accepted") is False)
        checks["hardlink_same_content_verify_accepted"] = (
            rep["hardlink"].get("same_content_verify", {}).get("accepted") is True)
        checks["hardlink_alias_content_change_verify_rejected"] = (
            rep["hardlink"].get("alias_changed_verify", {}).get("accepted") is False)
        checks["hardlink_same_content_changed_file_id"] = (
            hl_before.get("file_id_info_128") != hl_after.get("file_id_info_128")
            and hl_after.get("nlink") == 2)
        checks["replica_restored_to_baseline"] = rep["replica_restored_manifest_equals_baseline"] is True
        report["mechanism_verdicts"] = {
            "real_install_path": "pass" if (checks["real_path_no_reparse_unc_local_fixed"]
                                            and checks["real_root_acl_negative_denied"]) else "fail",
            "root_junction": "gap_confirmed" if (checks["root_junction_accepted"]
                                                 and checks["root_junction_different_content_accepted"]) else "pass",
            "tree_root_junction": "gap_confirmed" if checks["tree_root_junction_accepted"] else "pass",
            "ancestor_junction": "gap_confirmed" if checks["ancestor_junction_accepted"] else "pass",
            "directory_swap_same_content": "gap_confirmed" if checks["directory_swap_same_content_verify_accepted"] else "pass",
            "hardlink_same_content": "gap_confirmed" if (
                checks["hardlink_same_content_verify_accepted"] and checks["hardlink_same_content_changed_file_id"]) else "pass",
            "directory_swap_different_content": "pass" if checks["directory_swap_different_content_verify_rejected"] else "fail",
            "hardlink_alias_changed_content": "pass" if checks["hardlink_alias_content_change_verify_rejected"] else "fail",
        }
        report["overall_verdict"] = "gap_confirmed" if any(
            v == "gap_confirmed" for v in report["mechanism_verdicts"].values()) else "pass"
        report["scope_gate_effect"] = "informational"
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc),
                             "traceback": traceback.format_exc()[-8000:]}
        report["overall_verdict"] = "fail"
        report["scope_gate_effect"] = "fail"
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    report["limitations"] = [
        "Real installed root was inspected read-only; all destructive junction/hardlink/rename operations were in the disposable replica/sandbox.",
        "No loader process was re-run after the path swaps; E02/E03 already established content swap loading, and this experiment records capture/verify/from_runtime_closure acceptance and resolved paths.",
        "Local fixed NTFS only; UNC/other filesystems are not generalized from this experiment.",
        "File IDs/nlink are recorded via Win32 handle APIs; manifest schema currently contains only root/path/size/sha256 and no persistent file ID.",
        "No production fix is included; no CI/full pytest claim.",
    ]
    args.result.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("failure") is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
