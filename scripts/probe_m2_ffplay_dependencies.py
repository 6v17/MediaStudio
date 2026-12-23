#!/usr/bin/env python3
"""Evidence: the pinned ffplay.exe is self-contained except for Windows DLLs."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import time
import traceback


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "evidence" / "m2_ffplay_dependencies.json"


def pe_imports(path: Path) -> dict:
    data = path.read_bytes()
    if data[:2] != b"MZ":
        raise ValueError("not MZ")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError("not PE")
    machine, sections, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", data, pe + 4)
    opt = pe + 24
    magic = struct.unpack_from("<H", data, opt)[0]
    plus = magic == 0x20B
    directories = opt + (112 if plus else 96)
    import_rva, import_bytes = struct.unpack_from("<II", data, directories + 8)
    section_table = opt + opt_size
    section_map = []
    for index in range(sections):
        off = section_table + index * 40
        name = data[off:off + 8].rstrip(b"\0").decode("ascii", "replace")
        vsize, va, raw_size, raw_ptr = struct.unpack_from("<IIII", data, off + 8)
        section_map.append((name, va, vsize, raw_size, raw_ptr))

    def rva_to_offset(rva: int) -> int:
        for _, va, vsize, raw_size, raw_ptr in section_map:
            if va <= rva < va + max(vsize, raw_size):
                return raw_ptr + rva - va
        raise ValueError(f"RVA {rva:#x} is not mapped")

    def at(rva: int) -> str:
        off = rva_to_offset(rva)
        return data[off:data.index(b"\0", off)].decode("ascii", "replace")

    imports = []
    off = rva_to_offset(import_rva)
    while True:
        original, stamp, forwarder, name_rva, first = struct.unpack_from("<IIIII", data, off)
        if not any((original, stamp, forwarder, name_rva, first)):
            break
        imports.append(at(name_rva))
        off += 20
    return {
        "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
        "machine_hex": hex(machine), "pe32_plus": plus,
        "import_directory_rva": import_rva, "import_directory_bytes": import_bytes,
        "imports": sorted(set(imports), key=str.lower), "section_names": [s[0] for s in section_map],
    }


def _system_dll(name: str, system_dir: Path) -> bool:
    lower = name.lower()
    if lower.startswith(("api-ms-win-", "ext-ms-win-")):
        return True
    return (system_dir / lower).is_file()


def main() -> int:
    report: dict = {
        "schema": "mediastudio.m2.ffplay-dependency-closure.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "pinned ffplay PE import table + actual modules loaded while ffplay is waiting on PCM stdin",
        "checks": {}, "failure": None, "all_checks_ok": False,
    }
    try:
        ffplay = Path(shutil.which("ffplay")).resolve()
        report["ffplay_path"] = str(ffplay)
        report["ffplay_dir_dlls"] = sorted(p.name for p in ffplay.parent.glob("*.dll"))
        pe = pe_imports(ffplay)
        report["pe"] = pe
        system_dir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        report["system32"] = str(system_dir)
        non_system = [name for name in pe["imports"] if not _system_dll(name, system_dir)]
        report["non_system_pe_imports"] = non_system
        # Start a real ffplay waiting for PCM on stdin, inspect its loaded modules,
        # then terminate only this probe's process.
        ps = (
            "$psi=New-Object Diagnostics.ProcessStartInfo; $psi.FileName=$env:M2_FFPLAY; "
            "$psi.Arguments='-hide_banner -loglevel quiet -nodisp -autoexit -i pipe:0'; "
            "$psi.UseShellExecute=$false; $psi.RedirectStandardInput=$true; "
            "$psi.RedirectStandardOutput=$true; $psi.RedirectStandardError=$true; $psi.CreateNoWindow=$true; "
            "$p=[Diagnostics.Process]::Start($psi); Start-Sleep -Milliseconds 900; $p.Refresh(); "
            "$p.Modules | ForEach-Object { $_.FileName }; $p.Kill(); $p.WaitForExit()"
        )
        env = os.environ.copy(); env["M2_FFPLAY"] = str(ffplay)
        done = subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env,
                              capture_output=True, text=True, timeout=30)
        if done.returncode != 0:
            raise RuntimeError(f"loading ffplay modules failed: {done.stderr[:500]}")
        modules = [line.strip() for line in done.stdout.splitlines() if line.strip()]
        report["loaded_module_count"] = len(modules)
        report["loaded_modules"] = modules
        windows_prefix = str(Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()).lower() + os.sep
        report["loaded_non_windows_modules"] = [m for m in modules if not m.lower().startswith(windows_prefix)]
        report["loaded_non_system_extra_modules"] = [m for m in report["loaded_non_windows_modules"]
                                                     if os.path.normcase(m) != os.path.normcase(str(ffplay))]
        report["checks"] = {
            "ffplay_path_from_path": os.path.normcase(str(Path(shutil.which("ffplay")).resolve())) == os.path.normcase(str(ffplay)),
            "pe_imports_are_all_windows_system": not non_system,
            "ffplay_dir_has_no_bundled_dlls": report["ffplay_dir_dlls"] == [],
            "loaded_non_windows_only_ffplay_exe": report["loaded_non_windows_modules"] == [str(ffplay)],
            "loaded_non_system_extra_dlls_empty": report["loaded_non_system_extra_modules"] == [],
            "actual_loaded_modules_observed": len(modules) > 5,
        }
        report["all_checks_ok"] = all(report["checks"].values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-5000:]}
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report.get(k) for k in ("ffplay_path", "checks", "failure", "all_checks_ok",
                                                 "non_system_pe_imports", "ffplay_dir_dlls",
                                                 "loaded_non_windows_modules")}, ensure_ascii=False, indent=2))
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
