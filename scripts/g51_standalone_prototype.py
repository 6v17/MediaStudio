#!/usr/bin/env python3
"""G5.1 deployment decision prototype: build and probe a standalone runtime.

This is test/evidence tooling only. It does not change the production worker
launcher or PCM authorization code. Large prototype artifacts live under
.cache; the JSON evidence and per-file manifest are written to docs/evidence.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid


REPO = Path(__file__).resolve().parents[1]
CACHE = REPO / ".cache"
DEFAULT_ROOT = CACHE / "g5_1_standalone_runtime"
DEFAULT_EVIDENCE = REPO / "docs" / "evidence" / "m2_g5_1_standalone_prototype.json"
DEFAULT_MANIFEST = REPO / "docs" / "evidence" / "m2_g5_1_standalone_manifest.json"
PROBE_SOURCE = REPO / "scripts" / "g51_standalone_load_probe.py"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def canonical_digest(value) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def safe_clean(path: Path, *, expected_parent: Path) -> None:
    resolved = path.resolve()
    if resolved.parent != expected_parent.resolve():
        raise RuntimeError(f"refusing to clean unexpected path: {resolved}")
    if resolved.exists():
        shutil.rmtree(resolved)


def copy_base_python(base: Path, target: Path) -> None:
    def ignore(directory, names):
        current = Path(directory).resolve()
        ignored = {n for n in names if n == "__pycache__" or n.endswith((".pyc", ".pyo"))}
        if current == base:
            ignored.update(n for n in names if n in {
                "Doc", "Tools", "include", "libs", "Scripts", "tcl", "NEWS.txt", "LICENSE.txt",
            })
        if current == base / "Lib":
            ignored.update(n for n in names if n in {
                "site-packages", "test", "idlelib", "tkinter", "turtledemo", "ensurepip",
                "venv", "lib2to3", "pydoc_data", "msitools",
            })
        return ignored

    shutil.copytree(base, target, ignore=ignore, symlinks=False)


def ignore_caches(directory, names):
    return {n for n in names if n == "__pycache__" or n.endswith((".pyc", ".pyo"))}


def run_checked(command: list[str], *, cwd: Path, env: dict[str, str] | None = None,
                timeout: float = 180.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, cwd=str(cwd), env=env, capture_output=True, text=True,
        timeout=timeout, check=True,
    )


def build_wheel(wheel_dir: Path) -> tuple[Path, dict]:
    safe_clean(wheel_dir, expected_parent=CACHE)
    wheel_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_INDEX"] = "1"
    pip_temp = CACHE / "g5_1_standalone_pip_temp"
    safe_clean(pip_temp, expected_parent=CACHE)
    pip_temp.mkdir(parents=True, exist_ok=True)
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(pip_temp)
    proc = run_checked(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation",
         "--disable-pip-version-check", "--no-index",
         "--wheel-dir", str(wheel_dir), str(REPO)],
        cwd=REPO, env=env, timeout=240,
    )
    wheels = sorted(wheel_dir.glob("mediastudio-*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(f"expected one MediaStudio wheel, found: {wheels}; output={proc.stdout[-1000:]}")
    wheel = wheels[0]
    return wheel, {"path": str(wheel), "sha256": sha256(wheel), "size": wheel.stat().st_size}


def install_wheel(wheel: Path, site_dir: Path, python: Path) -> dict:
    site_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_INDEX"] = "1"
    pip_temp = CACHE / "g5_1_standalone_pip_temp"
    pip_temp.mkdir(parents=True, exist_ok=True)
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(pip_temp)
    proc = run_checked(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--no-compile",
         "--disable-pip-version-check", "--no-index",
         "--target", str(site_dir), str(wheel)],
        cwd=REPO, env=env, timeout=240,
    )
    metadata = list(site_dir.glob("mediastudio-*.dist-info/METADATA"))
    if len(metadata) != 1:
        raise RuntimeError(f"expected one installed MediaStudio dist-info, found {metadata}")
    installed_version = None
    for line in metadata[0].read_text(encoding="utf-8").splitlines():
        if line.startswith("Version: "):
            installed_version = line.split(":", 1)[1].strip()
    if installed_version is None:
        raise RuntimeError("installed METADATA has no Version")
    source_version = json.loads(run_checked(
        [str(python),
         "-I", "-B", "-c",
         "import json,mediastudio; print(json.dumps({'version':mediastudio.__version__}))"],
        cwd=REPO, timeout=30,
    ).stdout)["version"]
    return {"installed_version": installed_version, "installed_metadata": str(metadata[0]),
            "source_version": source_version, "pip_stdout_tail": proc.stdout[-1500:]}


def build_manifest(root: Path) -> dict:
    files = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel == "deployment-manifest.json":
            continue
        if path.is_symlink():
            raise RuntimeError(f"prototype contains symlink/reparse point: {path}")
        if path.is_dir():
            if path.name == "__pycache__":
                raise RuntimeError(f"prototype contains pycache: {path}")
            continue
        if path.suffix.lower() in (".pyc", ".pyo"):
            raise RuntimeError(f"prototype contains bytecode cache file: {path}")
        if not path.is_file():
            continue
        files.append({
            "path": rel, "root": rel.split("/", 1)[0],
            "size": path.stat().st_size, "sha256": sha256(path),
        })
    files.sort(key=lambda item: item["path"])
    identity = {"schema": "mediastudio.g51.standalone-manifest-files.v1", "files": files}
    manifest = {
        "schema": "mediastudio.g51.standalone-deployment-manifest.v1",
        "artifact": "MediaStudio standalone Python deployment prototype",
        "package_version": "0.33.0a0",
        "roots": ["python", "runtime", "bin", "tools", "probe_fixtures"],
        "file_count": len(files),
        "total_bytes": sum(item["size"] for item in files),
        "manifest_sha256": canonical_digest(identity),
        "files": files,
    }
    return manifest


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def clean_env(root: Path, scratch: Path) -> dict[str, str]:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    temp = scratch / "tmp"
    temp.mkdir(parents=True, exist_ok=True)
    return {
        "SystemRoot": system_root,
        "WINDIR": os.environ.get("WINDIR", system_root),
        "SystemDrive": os.environ.get("SystemDrive", "C:"),
        "COMSPEC": os.environ.get("COMSPEC", str(Path(system_root) / "System32" / "cmd.exe")),
        "PATHEXT": os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
        "Path": str(root / "bin")
                + os.pathsep + str(root / "runtime" / "mlt-7.42.0" / "bin")
                + os.pathsep + str(Path(system_root) / "System32"),
        "TEMP": str(temp),
        "TMP": str(temp),
        "MEDIASTUDIO_RUNTIME_DIR": str(root / "runtime"),
    }


def make_poison(poison: Path, *, include_native_poison: bool = True) -> None:
    shutil.rmtree(poison, ignore_errors=True)
    poison.mkdir(parents=True)
    marker = repr(str((poison / "markers.txt").resolve()))
    sitecustomize = (
        "from pathlib import Path\n"
        f"p = Path({marker})\n"
        "with p.open('a', encoding='utf-8') as f: f.write('sitecustomize\\n')\n"
    )
    usercustomize = (
        "from pathlib import Path\n"
        f"p = Path({marker})\n"
        "with p.open('a', encoding='utf-8') as f: f.write('usercustomize\\n')\n"
    )
    (poison / "sitecustomize.py").write_text(sitecustomize, encoding="utf-8")
    pkg = poison / "mediastudio"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from pathlib import Path\n"
        f"p = Path({marker})\n"
        "with p.open('a', encoding='utf-8') as f: f.write('poison_mediastudio\\n')\n",
        encoding="utf-8",
    )
    userbase = poison / "userbase"
    user_site = userbase / "Python311" / "site-packages"
    user_site.mkdir(parents=True)
    (user_site / "usercustomize.py").write_text(usercustomize, encoding="utf-8")
    if include_native_poison:
        # Invalid PE files with names of real native dependencies: if the writable
        # cwd or PATH wins loader search, actual MLT initialization will be affected.
        for name in ("libmlt-7.dll", "avcodec-63.dll"):
            (poison / name).write_bytes(b"MZ-G51-POISON-NOT-A-REAL-DLL")


def probe_summary(raw: dict) -> dict:
    if raw.get("schema") != "mediastudio.g5.1.standalone-load-probe.v1":
        return {"ok": False, "error": "not a probe result", "raw_keys": sorted(raw)}
    result = {k: raw.get(k) for k in (
        "ok", "error_type", "message", "flags", "enable_user_site", "sys_path",
        "outside_sys_path", "mediastudio_file", "mediastudio_version",
        "s1", "s2", "all_python_under_root", "all_native_under_root_or_windows",
        "all_sys_path_under_root",
    )}
    result["python_module_count"] = len(raw.get("python_modules", []))
    result["python_modules"] = raw.get("python_modules", [])
    result["outside_python_modules"] = raw.get("outside_python_modules", [])
    native = raw.get("native_modules") or raw.get("s2_native_modules") or []
    result["native_module_count"] = len(native)
    result["native_modules"] = native
    result["outside_native_modules"] = raw.get("outside_native_modules", [])
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--manifest-evidence", type=Path, default=DEFAULT_MANIFEST)
    args = parser.parse_args()
    started = time.perf_counter()
    root = args.root.resolve()
    safe_clean(root, expected_parent=CACHE)
    root.mkdir(parents=True)
    scratch = CACHE / "g5_1_standalone_scratch"
    poison = CACHE / "g5_1_standalone_poison"
    safe_clean(scratch, expected_parent=CACHE)
    scratch.mkdir(parents=True)
    wheel_dir = CACHE / "g5_1_standalone_wheels"

    base = Path(sys.base_prefix).resolve()
    copy_base_python(base, root / "python")
    shutil.copytree(REPO / ".runtime", root / "runtime", ignore=ignore_caches, symlinks=False)
    (root / "bin").mkdir()
    ffplay = Path(shutil.which("ffplay") or "").resolve()
    ffprobe = Path(shutil.which("ffprobe") or "").resolve()
    for tool in (ffplay, ffprobe):
        if not tool.is_file():
            raise RuntimeError(f"tool missing: {tool}")
        shutil.copy2(tool, root / "bin" / tool.name)
    fixture = REPO / "samples" / "v1_base.mp4"
    (root / "probe_fixtures").mkdir()
    shutil.copy2(fixture, root / "probe_fixtures" / fixture.name)
    (root / "tools").mkdir()
    shutil.copy2(PROBE_SOURCE, root / "tools" / "g51_load_probe.py")

    wheel, wheel_info = build_wheel(wheel_dir)
    install_info = install_wheel(
        wheel, root / "python" / "Lib" / "site-packages", root / "python" / "python.exe")
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject_version = pyproject["project"]["version"]
    version_consistent = (
        install_info["installed_version"] == pyproject_version
        == install_info["source_version"] == "0.33.0a0"
    )
    for pyc in root.rglob("*.pyc"):
        raise RuntimeError(f"unexpected pyc after install: {pyc}")

    manifest = build_manifest(root)
    write_json(root / "deployment-manifest.json", manifest)
    write_json(args.manifest_evidence, manifest)

    python = root / "python" / "python.exe"
    probe = root / "tools" / "g51_load_probe.py"
    make_poison(poison)
    poison_python_only = CACHE / "g5_1_standalone_poison_python_only"
    make_poison(poison_python_only, include_native_poison=False)
    safe_env = clean_env(root, scratch)
    poison_env = dict(safe_env)
    poison_env.update({
        "PYTHONPATH": str(poison),
        "PYTHONHOME": str(poison / "userbase"),
        "PYTHONUSERBASE": str(poison / "userbase"),
        "PYTHONNOUSERSITE": "",
    })
    poison_env_python_only = dict(poison_env)
    poison_env_python_only["PYTHONPATH"] = str(poison_python_only)
    poison_env_python_only["PYTHONUSERBASE"] = str(poison_python_only / "userbase")
    probes = {}
    for name, cwd, env in (
        ("clean_cwd_clean_env", root, safe_env),
        ("safe_cwd_hostile_python_env", root, poison_env),
        ("hostile_cwd_and_python_env", poison, poison_env),
        ("hostile_cwd_python_only_no_dll_poison", poison_python_only,
         poison_env_python_only),
    ):
        raw_path = scratch / f"{name}.json"
        for poison_dir in (poison, poison_python_only):
            (poison_dir / "markers.txt").unlink(missing_ok=True)
        cmd = [str(python), "-I", "-B", str(probe),
               "--root", str(root), "--runtime-root", str(root / "runtime"),
               "--fixture-video", str(root / "probe_fixtures" / fixture.name),
               "--scratch", str(scratch / name), "--out", str(raw_path)]
        t = time.perf_counter()
        completed = subprocess.run(
            cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
            timeout=120, check=False,
        )
        raw = {}
        if raw_path.is_file():
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
        marker_files = [
            d / "markers.txt" for d in (poison, poison_python_only)
            if (d / "markers.txt").exists()
        ]
        markers = "\n".join(
            p.read_text(encoding="utf-8").strip()
            for p in marker_files if p.read_text(encoding="utf-8").strip()
        )
        probes[name] = {
            "returncode": completed.returncode,
            "elapsed_s": round(time.perf_counter() - t, 3),
            "cwd": "deployment_root" if cwd == root else "hostile_writable_dir",
            "stdout_tail": completed.stdout[-500:],
            "stderr_tail": completed.stderr[-1500:],
            "poison_markers": markers.splitlines(),
            "result": probe_summary(raw),
        }

    # Rehash the artifact to prove probes did not change the manifest closure.
    after = build_manifest(root)
    root_unchanged = after["manifest_sha256"] == manifest["manifest_sha256"]
    manifest_file = root / "deployment-manifest.json"
    evidence = {
        "schema": "mediastudio.g5.1.standalone-prototype.v1",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "G5.1 minimal deployment prototype; no production launcher/authorizer change",
        "architecture_decision": "bundle a standalone Python runtime and installed package inside one deployment root; launch isolated (-I -B) from a trusted deployment cwd with a clean env; keep the writable lease as a data directory only",
        "source": {
            "repo": str(REPO), "pyproject_version": pyproject_version,
            "builder_sha256": sha256(Path(__file__).resolve()),
            "load_probe_sha256": sha256(PROBE_SOURCE),
        },
        "build": {
            "base_python_prefix": str(base), "wheel": wheel_info,
            "installed": install_info, "version_consistent": version_consistent,
        },
        "deployment_root": str(root),
        "artifact_manifest": {
            "schema": manifest["schema"], "file_count": manifest["file_count"],
            "total_bytes": manifest["total_bytes"], "manifest_sha256": manifest["manifest_sha256"],
            "manifest_file_sha256": sha256(manifest_file),
            "manifest_evidence_path": str(args.manifest_evidence),
            "root_counts": {
                r: sum(1 for f in manifest["files"] if f["root"] == r)
                for r in manifest["roots"]
            },
        },
        "probes": probes,
        "root_unchanged_after_probes": root_unchanged,
        "checks": {
            "version_consistent": version_consistent,
            "no_pycache_in_manifest": all("__pycache__" not in f["path"] for f in manifest["files"]),
            "clean_probe_ok": probes["clean_cwd_clean_env"]["returncode"] == 0
                and probes["clean_cwd_clean_env"]["result"].get("ok") is True,
            "safe_cwd_hostile_env_python_isolated": probes["safe_cwd_hostile_python_env"]["returncode"] == 0
                and probes["safe_cwd_hostile_python_env"]["result"].get("ok") is True,
            "safe_probe_markers_absent": not probes["clean_cwd_clean_env"]["poison_markers"]
                and not probes["safe_cwd_hostile_python_env"]["poison_markers"],
            "safe_probe_python_origins_in_root": probes["clean_cwd_clean_env"]["result"].get("all_python_under_root") is True,
            "safe_probe_native_origins_in_root_or_windows": probes["clean_cwd_clean_env"]["result"].get("all_native_under_root_or_windows") is True,
            "safe_probe_sys_path_in_root": probes["clean_cwd_clean_env"]["result"].get("all_sys_path_under_root") is True,
            "root_unchanged_after_probes": root_unchanged,
        },
        "hostile_cwd_observation": {
            "returncode": probes["hostile_cwd_and_python_env"]["returncode"],
            "poison_markers": probes["hostile_cwd_and_python_env"]["poison_markers"],
            "native_outside": probes["hostile_cwd_and_python_env"]["result"].get("outside_native_modules"),
        },
        "elapsed_s": round(time.perf_counter() - started, 3),
    }
    evidence["checks"]["hostile_cwd_python_markers_absent"] = not probes["hostile_cwd_and_python_env"]["poison_markers"]
    evidence["checks"]["hostile_cwd_without_native_poison_python_isolated"] = (
        probes["hostile_cwd_python_only_no_dll_poison"]["returncode"] == 0
        and probes["hostile_cwd_python_only_no_dll_poison"]["result"].get("ok") is True
        and not probes["hostile_cwd_python_only_no_dll_poison"]["poison_markers"]
    )
    evidence["checks"]["hostile_cwd_native_poison_affected_loader"] = (
        probes["hostile_cwd_and_python_env"]["returncode"] != 0
    )
    # The safe launcher intentionally never runs with a writable hostile cwd.
    # Its native-loader isolation is reported separately from Python -I behavior.
    write_json(args.evidence, evidence)
    print(json.dumps({
        "evidence": str(args.evidence), "manifest": str(args.manifest_evidence),
        "checks": evidence["checks"], "probes": {
            k: {"rc": v["returncode"], "elapsed_s": v["elapsed_s"],
                "ok": v["result"].get("ok"), "markers": v["poison_markers"],
                "outside_sys_path": v["result"].get("outside_sys_path"),
                "outside_native": v["result"].get("outside_native_modules"),
                "stderr_tail": v["stderr_tail"][-400:]}
            for k, v in probes.items()
        },
    }, ensure_ascii=False, indent=2))
    # All checks describing the safe bundled-runtime launcher must pass.
    required = ["version_consistent", "no_pycache_in_manifest", "clean_probe_ok",
                "safe_cwd_hostile_env_python_isolated", "safe_probe_markers_absent",
                "safe_probe_python_origins_in_root",
                "safe_probe_native_origins_in_root_or_windows",
                "safe_probe_sys_path_in_root", "root_unchanged_after_probes",
                "hostile_cwd_without_native_poison_python_isolated",
                "hostile_cwd_native_poison_affected_loader"]
    return 0 if all(evidence["checks"].get(k) is True for k in required) else 1


if __name__ == "__main__":
    raise SystemExit(main())
