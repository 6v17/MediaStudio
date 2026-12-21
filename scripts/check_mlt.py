#!/usr/bin/env python3
"""Phase 0 environment gate: inspect the real Windows MLT + mlt7 runtime.

Exit status is 0 only when the runtime, native binding, factory and required
services (avformat producer/consumer, brightness filter, affine transition)
are all usable.  Use --json for machine-readable evidence.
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

    files = {}
    for label, path in (
        ("mlt_core_dll", layout.shotcut_dir / "libmlt-7.dll"),
        ("mlt_cli", layout.shotcut_dir / "melt.exe"),
        ("avformat_module", layout.modules_dir / "libmltavformat.dll"),
        ("core_module", layout.modules_dir / "libmltcore.dll"),
        ("plus_module", layout.modules_dir / "libmltplus.dll"),
        ("bindings_proxy", layout.python_dir / "mlt7.py"),
        ("bindings_native", layout.python_dir / "_mlt7.pyd"),
    ):
        files[label] = {"path": str(path), "exists": path.is_file(), "size_bytes": path.stat().st_size if path.is_file() else None}
    report["files"] = files

    try:
        result = subprocess.run(
            [str(layout.shotcut_dir / "melt.exe"), "-version"],
            cwd=str(layout.shotcut_dir),
            capture_output=True,
            timeout=15,
        )
        first_line = (result.stdout or result.stderr).decode("utf-8", errors="replace").splitlines()
        report["melt_cli_version_output"] = first_line[0].strip() if first_line else ""
        report["melt_cli_returncode"] = result.returncode
    except Exception as exc:
        report["melt_cli_version_output"] = f"unavailable: {exc}"
    report["version_note"] = (
        "Local SWIG binding generated from MLT 7.42.0 headers/MLT++ source; "
        "native libmlt runtime and modules come from Shotcut 26.11.15 (MLT 7.43.0)."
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
        print(f"MediaStudio Phase 0 / MLT environment gate: [{status}]")
        print(f"  Platform            : {report['platform']} {report['machine']}")
        print(f"  Python              : {report['python_version']} x64 @ {report['python_executable']}")
        print(f"  PySide6             : {report.get('pyside6_version', 'unknown')}")
        print(f"  Binding (mlt7)      : {report['binding_path']}")
        print(f"  Binding build header: {report['binding_header_version']}")
        print(f"  Runtime libmlt API  : {report['runtime_version']}")
        print(f"  melt.exe -version   : {report.get('melt_cli_version_output', '')}")
        print(f"  Shotcut runtime     : {report['shotcut_dir']}")
        print(f"  Isolated MLT modules: {report['modules_dir']}")
        print(f"  MLT_DATA            : {report['data_dir']}")
        print(f"  Services registered : {report['service_counts']}")
        print("  Required services:")
        for name, present in report["required_services"].items():
            print(f"    [{'OK' if present else 'MISSING'}] {name}")
        if report["missing_requirements"]:
            print("  Missing requirements: " + ", ".join(report["missing_requirements"]))
        print("  Note: " + report["version_note"])
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
