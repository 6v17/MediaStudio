#!/usr/bin/env python3
"""Phase 0.1 environment gate: require one aligned, hash-sealed MLT 7.42.0 stack.

Exit status is 0 only when:
  * Windows x64 + CPython 3.11 or 3.12 + PySide6 are importable;
  * mlt7 imports, Factory.init succeeds, and the required services exist;
  * the binding's compile-time version, runtime API version, manifest version
    and melt.exe version are all the pinned 7.42.0;
  * every critical runtime/binding artifact matches its SHA-256 in
    .runtime/runtime-manifest.json.

Use --json for machine-readable evidence.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def collect() -> dict:
    from importlib.metadata import version

    from mediastudio.engines.mlt.runtime import RuntimeLayout, runtime_info

    layout = RuntimeLayout.default()
    info = runtime_info()
    report = info.to_dict()
    report["ok"] = info.ok
    try:
        report["pyside6_version"] = version("PySide6-Essentials")
    except Exception:
        try:
            from PySide6 import __version__ as pyside_version

            report["pyside6_version"] = str(pyside_version)
        except Exception as exc:  # pragma: no cover - environment dependent
            report["pyside6_version"] = f"unavailable: {exc}"

    files: dict[str, dict] = {}
    for label, path in (
        ("mlt_core_dll", layout.bin_dir / "libmlt-7.dll"),
        ("mltpp_dll", layout.bin_dir / "libmlt++-7.dll"),
        ("mlt_cli", layout.bin_dir / "melt.exe"),
        ("avformat_module", layout.modules_dir / "libmltavformat.dll"),
        ("core_module", layout.modules_dir / "libmltcore.dll"),
        ("plus_module", layout.modules_dir / "libmltplus.dll"),
        ("bindings_proxy", layout.python_dir / "mlt7.py"),
        ("bindings_native", layout.python_dir / "_mlt7.pyd"),
    ):
        files[label] = {
            "path": str(path),
            "exists": path.is_file(),
            "size_bytes": path.stat().st_size if path.is_file() else None,
        }
    report["files"] = files

    cli_version_ok = False
    try:
        result = subprocess.run(
            [str(layout.bin_dir / "melt.exe"), "-version"],
            cwd=str(layout.bin_dir),
            capture_output=True,
            timeout=15,
        )
        first_line = (result.stdout or result.stderr).decode("utf-8", errors="replace").splitlines()
        report["melt_cli_version_output"] = first_line[0].strip() if first_line else ""
        report["melt_cli_returncode"] = result.returncode
        cli_version_ok = (
            result.returncode == 0
            and report["melt_cli_version_output"] == f"melt.exe {info.runtime_version}"
        )
    except Exception as exc:
        report["melt_cli_version_output"] = f"unavailable: {exc}"
        report["melt_cli_returncode"] = None
    if not cli_version_ok:
        report["missing_requirements"].append(
            "version:melt-cli="
            f"{report.get('melt_cli_version_output', '')!r}, expected 'melt.exe {info.runtime_version}'"
        )
    report["ok"] = bool(info.ok and cli_version_ok)
    report["hashed_artifacts_verified"] = len(info.verified_artifact_hashes)
    report["version_note"] = (
        "MLT 7.42.0 only: MSYS2 UCRT64 runtime package "
        "mingw-w64-ucrt-x86_64-mlt 7.42.0-3 (built from the official MLT 7.42.0 release source) "
        "+ SWIG/MLT++ binding compiled locally from the same official 7.42.0 source. "
        "Version equality and all manifest SHA-256 hashes are enforced."
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit one JSON object only")
    args = parser.parse_args(argv)
    try:
        report = collect()
    except Exception as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"[FAIL] {type(exc).__name__}: {exc}")
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "OK" if report.get("ok") else "FAIL"
        print(f"MediaStudio Phase 0.1 / aligned MLT environment gate: [{status}]")
        print(f"  Platform             : {report['platform']} {report['machine']}")
        print(f"  Python               : {report['python_version']} x64 @ {report['python_executable']}")
        print(f"  PySide6              : {report.get('pyside6_version', 'unknown')}")
        print(f"  Binding (mlt7)       : {report['binding_path']}")
        print(f"  Binding build header : {report['binding_header_version']}")
        print(f"  Runtime libmlt API   : {report['runtime_version']}")
        print(f"  Manifest version     : {report['declared_mlt_version']}")
        print(f"  melt.exe -version    : {report.get('melt_cli_version_output', '')}")
        print(f"  Versions aligned     : {report['versions_aligned']}")
        print(f"  Runtime package      : {report['runtime_package_version']}")
        print(f"  Sealed artifacts OK  : {report['hashed_artifacts_verified']} SHA-256 hashes verified")
        print(f"  Staged MLT runtime   : {report['mlt_dir']}")
        print(f"  Isolated MLT modules : {report['modules_dir']}")
        print(f"  MLT_DATA             : {report['data_dir']}")
        print(f"  Services registered  : {report['service_counts']}")
        print("  Required services:")
        for name, present in report["required_services"].items():
            print(f"    [{'OK' if present else 'MISSING'}] {name}")
        if report["missing_requirements"]:
            print("  Gate failures: " + ", ".join(report["missing_requirements"]))
        print("  Note: " + report["version_note"])
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
