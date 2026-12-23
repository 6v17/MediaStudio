#!/usr/bin/env python3
"""G5.2.2 reproducible Host runtime artifact builder (Windows x64).

Builds a complete Host root from explicit verified inputs:
  * selected CPython 3.11.9 base-prefix tree
  * patched/current MediaStudio source wheel
  * pinned PySide6/shiboken6 wheels
  * MLT 7.42.0 runtime tree
  * pinned ffplay/ffprobe

The builder never falls back to .cache or the active venv for runtime files.
All paths are explicit arguments and all inputs are checked against the lock
before installation. This is a build/preflight tool, not a formal installer.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as importlib_metadata
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
import urllib.request


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import g51_standalone_prototype as proto  # noqa: E402


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def canonical_sha(value) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def tree_manifest(root: Path) -> dict:
    files = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix.lower() in (".pyc", ".pyo"):
            raise RuntimeError(f"cache file unexpectedly present in input tree: {path}")
        rel = path.relative_to(root).as_posix()
        files.append({"path": rel, "size": path.stat().st_size, "sha256": sha256(path)})
    files.sort(key=lambda item: item["path"])
    return {
        "file_count": len(files), "total_bytes": sum(item["size"] for item in files),
        "tree_sha256": canonical_sha(files),
    }


def source_tree_manifest(repo: Path) -> dict:
    """Hash the files that feed the MediaStudio wheel/metadata."""
    files = []
    for fixed in ("pyproject.toml", "README.md"):
        path = repo / fixed
        if path.is_file():
            files.append(path)
    for path in sorted((repo / "src" / "mediastudio").rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix.lower() in (".pyc", ".pyo"):
            continue
        files.append(path)
    entries = []
    for path in files:
        entries.append({
            "path": path.relative_to(repo).as_posix(),
            "size": path.stat().st_size, "sha256": sha256(path),
        })
    entries.sort(key=lambda item: item["path"])
    return {
        "file_count": len(entries), "total_bytes": sum(item["size"] for item in entries),
        "tree_sha256": canonical_sha(entries),
    }


def verify_tree(root: Path, expected: dict, label: str) -> None:
    actual = tree_manifest(root)
    for key in ("file_count", "total_bytes", "tree_sha256"):
        if actual[key] != expected[key]:
            raise RuntimeError(f"{label} input mismatch for {key}: expected {expected[key]}, got {actual[key]}")


def run_pip(args: list[str], *, env_extra: dict[str, str], timeout: float = 300.0) -> str:
    env = os.environ.copy()
    env.update(env_extra)
    completed = subprocess.run(
        [sys.executable, "-m", "pip", *args], capture_output=True, text=True,
        env=env, timeout=timeout, check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"pip failed rc={completed.returncode}: {args}\n"
            f"stdout={completed.stdout[-2000:]}\nstderr={completed.stderr[-2000:]}")
    return completed.stdout


def install_wheel_staged(wheel: Path, site: Path, temp_root: Path, env_extra: dict[str, str]) -> None:
    """Install a wheel into an empty staging dir, then move its files into site.

    pip's ``--target`` refuses/overwrites a pre-existing ``bin`` directory;
    PySide console entry points and MediaStudio entry points must coexist.
    Merging staged file trees preserves both and fails closed on any conflict.
    """
    stage = temp_root / ("stage_" + hashlib.sha256(wheel.name.encode()).hexdigest()[:12])
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir()
    run_pip(["install", "--disable-pip-version-check", "--no-index", "--no-deps", "--no-compile",
             "--target", str(stage), str(wheel)], env_extra=env_extra)
    for path in stage.rglob("*"):
        if path.is_dir():
            continue
        destination = site / path.relative_to(stage)
        if destination.exists():
            if not destination.is_file() or sha256(destination) != sha256(path):
                raise RuntimeError(f"wheel staging file conflict: {destination}")
            path.unlink()
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, destination)
    shutil.rmtree(stage)


def normalize_mediastudio_dist_info(site: Path) -> None:
    """Remove pip's ephemeral local-path direct_url metadata for reproducibility.

    pip records the random temp wheel path in direct_url.json and hashes that
    file inside RECORD. Neither is part of the built wheel/distribution; an
    index-installed wheel has no direct_url.json. Removing it and its RECORD
    line makes independently built roots byte-identical while the source
    wheel's hash remains recorded in the build report.
    """
    dists = list(site.glob("mediastudio-*.dist-info"))
    if len(dists) != 1:
        raise RuntimeError(f"expected one mediastudio dist-info, got {dists}")
    dist = dists[0]
    direct = dist / "direct_url.json"
    if direct.exists():
        try:
            value = json.loads(direct.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(f"cannot parse pip direct_url metadata: {exc}") from exc
        if value.get("dir_info", {}).get("editable") is True:
            raise RuntimeError("unexpected editable direct_url metadata")
        direct.unlink()
    record = dist / "RECORD"
    lines = [
        line for line in record.read_text(encoding="utf-8").splitlines()
        if not line.startswith("mediastudio-0.33.0a0.dist-info/direct_url.json,")
    ]
    record.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def check_no_cache_or_editable(root: Path) -> dict:
    pyc = list(root.rglob("*.pyc")) + list(root.rglob("*.pyo"))
    cache = list(root.rglob("__pycache__"))
    editable = [
        p for p in root.rglob("*") if p.is_file() and (
            "__editable__" in p.name.lower()
            or p.name.lower().endswith(".pth")
            or p.name == "direct_url.json")
    ]
    # direct_url.json is present for some wheels? Treat only editable/assertion files as violations.
    editable_bad = [p for p in editable if "__editable__" in p.name.lower() or p.name.lower().endswith(".pth")]
    for p in list(root.rglob("direct_url.json")):
        try:
            value = json.loads(p.read_text(encoding="utf-8"))
            if value.get("dir_info", {}).get("editable") is True:
                editable_bad.append(p)
        except Exception:
            pass
    if pyc or cache or editable_bad:
        raise RuntimeError(f"artifact hygiene failed: pyc={pyc[:3]} cache={cache[:3]} editable={editable_bad[:3]}")
    return {"pycache_dirs": 0, "pyc_files": 0, "editable_artifacts": 0}


def build_manifest(root: Path) -> dict:
    files = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if "__pycache__" in path.parts or path.suffix.lower() in (".pyc", ".pyo"):
            raise RuntimeError(f"artifact contains cache: {path}")
        lst = path.lstat()
        if stat.S_ISLNK(lst.st_mode) or getattr(lst, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            raise RuntimeError(f"artifact contains symlink/reparse: {path}")
        files.append({
            "path": rel, "root": rel.split("/", 1)[0],
            "size": path.stat().st_size, "sha256": sha256(path),
        })
    files.sort(key=lambda item: item["path"])
    identity = {"schema": "mediastudio.g52.2.host-artifact-files.v1", "files": files}
    return {
        "schema": "mediastudio.g52.2.host-build-manifest.v1",
        "artifact": "MediaStudio full Host standalone runtime",
        "project_version": "0.33.0a0",
        "file_count": len(files), "total_bytes": sum(item["size"] for item in files),
        "manifest_sha256": canonical_sha(identity), "files": files,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--python-home", type=Path, required=True)
    parser.add_argument("--mlt-runtime", type=Path, required=True)
    parser.add_argument("--ffmpeg-bin", type=Path, required=True)
    parser.add_argument("--wheel-dir", type=Path, required=True)
    parser.add_argument("--manifest-out", type=Path, required=True)
    parser.add_argument("--report-out", type=Path, required=True)
    args = parser.parse_args()
    started = time.perf_counter()
    lock_path = args.lock.resolve()
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    out = args.out.resolve()
    if out.exists():
        raise RuntimeError(f"output root already exists (build must start clean): {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    started_clean = False
    report: dict = {
        "schema": "mediastudio.g52.2.host-build-report.v1",
        "started_epoch": time.time(), "out": str(out),
        "lock": str(lock_path), "lock_sha256": sha256(lock_path),
        "checks": {},
    }
    try:
        out.mkdir()
        started_clean = True
        pyproject_version = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        if pyproject_version != lock["version"] or pyproject_version != lock["mediastudio"]["version"]:
            raise RuntimeError(f"project version does not match lock: {pyproject_version}")
        source_tree = source_tree_manifest(REPO)
        locked_source = lock["mediastudio"]["source_tree"]
        for key in ("file_count", "total_bytes", "tree_sha256"):
            if source_tree[key] != locked_source[key]:
                raise RuntimeError(
                    f"MediaStudio source tree mismatch for {key}: expected {locked_source[key]}, got {source_tree[key]}")
        toolchain = {}
        for package in ("pip", "setuptools", "wheel"):
            toolchain[package] = importlib_metadata.version(package)
        for package, version in toolchain.items():
            if version != lock["build_toolchain"][package]:
                raise RuntimeError(
                    f"build toolchain mismatch for {package}: expected {lock['build_toolchain'][package]}, got {version}")
        git_head_run = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO), capture_output=True, text=True, timeout=20, check=False)
        git_head = git_head_run.stdout.strip() if git_head_run.returncode == 0 else None
        source_dirty_run = subprocess.run(
            ["git", "status", "--porcelain", "--", "pyproject.toml", "README.md", "src/mediastudio"],
            cwd=str(REPO), capture_output=True, text=True, timeout=20, check=False)
        source_dirty = bool(source_dirty_run.stdout.strip())
        report["source_identity"] = {
            **source_tree, "locked_git_commit": lock["mediastudio"]["source_git_commit"],
            "git_head_at_build": git_head, "source_inputs_dirty": source_dirty,
            "build_toolchain": toolchain, "build_backend": lock["build_toolchain"]["build_backend"],
        }
        report["build_toolchain"] = toolchain

        # 1. Base Python selected snapshot. Verify the copied selected tree.
        proto.copy_base_python(args.python_home.resolve(), out / "python")
        verify_tree(out / "python", lock["python_runtime"], "python_runtime")

        # 2. MLT runtime tree (caches excluded by prototype's copy rule).
        shutil.copytree(args.mlt_runtime.resolve(), out / "runtime", ignore=proto.ignore_caches)
        verify_tree(out / "runtime", lock["mlt_runtime"], "mlt_runtime")

        # 3. ffplay/ffprobe executable bytes.
        (out / "bin").mkdir()
        for tool in lock["ffmpeg"]["tools"]:
            source = args.ffmpeg_bin.resolve() / tool["name"]
            if not source.is_file() or source.stat().st_size != tool["size"] or sha256(source) != tool["sha256"]:
                raise RuntimeError(f"ffmpeg tool mismatch: {tool['name']}")
            shutil.copy2(source, out / "bin" / tool["name"])

        site = out / "python" / "Lib" / "site-packages"
        site.mkdir(parents=True, exist_ok=True)
        pip_temp = Path(tempfile.mkdtemp(prefix="g52_2_pip_temp_", dir=str(out.parent)))
        pip_env_extra = {
            "TEMP": str(pip_temp), "TMP": str(pip_temp), "TMPDIR": str(pip_temp),
            "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INDEX": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "SOURCE_DATE_EPOCH": str(lock["source_date_epoch"]),
        }

        # 4. Verify pinned wheels before installing; install PySide first, then MediaStudio.
        wheel_paths = {}
        for item in lock["wheels"]:
            wheel = args.wheel_dir.resolve() / item["filename"]
            if not wheel.is_file():
                # Missing wheels are fetched from the lock's pinned PyPI URL,
                # then verified byte-for-byte before use.
                args.wheel_dir.resolve().mkdir(parents=True, exist_ok=True)
                partial = wheel.with_suffix(wheel.suffix + ".part")
                try:
                    with urllib.request.urlopen(item["url"], timeout=60) as response, partial.open("wb") as sink:
                        shutil.copyfileobj(response, sink)
                    if partial.stat().st_size != item["size"] or sha256(partial) != item["sha256"]:
                        raise RuntimeError(f"downloaded wheel hash/size mismatch: {item['filename']}")
                    os.replace(partial, wheel)
                finally:
                    if partial.exists():
                        partial.unlink()
            if not wheel.is_file() or wheel.stat().st_size != item["size"] or sha256(wheel) != item["sha256"]:
                raise RuntimeError(f"wheel input mismatch: {item['filename']}")
            wheel_paths[item["package"]] = wheel
        for item in lock["wheels"]:
            install_wheel_staged(wheel_paths[item["package"]], site, pip_temp, pip_env_extra)

        wheel_dir = pip_temp / "built_wheels"
        wheel_dir.mkdir()
        run_pip(["wheel", "--no-deps", "--no-build-isolation", "--no-index", "--disable-pip-version-check",
                 "--wheel-dir", str(wheel_dir), str(REPO)], env_extra=pip_env_extra)
        wheels = list(wheel_dir.glob("mediastudio-*.whl"))
        if len(wheels) != 1:
            raise RuntimeError(f"expected one built MediaStudio wheel, got {wheels}")
        media_wheel = wheels[0]
        if not media_wheel.name.startswith(f"mediastudio-{lock['version']}-"):
            raise RuntimeError(f"built wheel version mismatch: {media_wheel.name}")
        media_wheel_hash = sha256(media_wheel)
        install_wheel_staged(media_wheel, site, pip_temp, pip_env_extra)
        normalize_mediastudio_dist_info(site)
        if not (site / "bin" / "mediastudio-timeline.exe").is_file() or not (site / "bin" / "mediastudio.exe").is_file():
            raise RuntimeError("MediaStudio console entry points were not installed")

        hygiene = check_no_cache_or_editable(out)

        # 5. Verify installed versions through the built interpreter itself.
        version_code = (
            "import importlib.metadata as m, json, sys; import mediastudio; "
            "print(json.dumps({'mediastudio': m.version('mediastudio'), 'source_version': mediastudio.__version__, "
            "'PySide6-Essentials': m.version('PySide6-Essentials'), 'PySide6-Addons': m.version('PySide6-Addons'), "
            "'PySide6-WebEngine': m.version('PySide6-WebEngine'), 'shiboken6': m.version('shiboken6'), "
            "'python': sys.version.split()[0]}, sort_keys=True))"
        )
        version_env = os.environ.copy()
        version_env["PYTHONDONTWRITEBYTECODE"] = "1"
        version_run = subprocess.run(
            [str(out / "python" / "python.exe"), "-I", "-B", "-c", version_code],
            capture_output=True, text=True, env=version_env, timeout=60, check=False,
        )
        if version_run.returncode != 0:
            raise RuntimeError(f"built interpreter version check failed: {version_run.stderr[-2000:]}")
        versions = json.loads(version_run.stdout.strip().splitlines()[-1])
        expected_versions = {
            "mediastudio": lock["version"], "source_version": lock["version"],
            "python": lock["python_runtime"]["version"],
            **{item["package"]: item["version"] for item in lock["wheels"]},
        }
        if versions != expected_versions:
            raise RuntimeError(f"installed versions mismatch: {versions} != {expected_versions}")

        # 6. Verify public standalone closure extraction and verification.
        sys.path.insert(0, str(REPO / "src"))
        from mediastudio.engines.mlt.pcm_worker_launch import capture_standalone_runtime_closure
        closure = capture_standalone_runtime_closure(out)
        closure.verify()

        # 7. Full relative manifest (does not depend on absolute output path).
        manifest = build_manifest(out)
        args.manifest_out.resolve().parent.mkdir(parents=True, exist_ok=True)
        args.manifest_out.resolve().write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manifest_file_sha = sha256(args.manifest_out.resolve())
        report.update({
            "artifact": {
                "out": str(out), "file_count": manifest["file_count"],
                "total_bytes": manifest["total_bytes"], "manifest_sha256": manifest["manifest_sha256"],
                "manifest_file": str(args.manifest_out.resolve()), "manifest_file_sha256": manifest_file_sha,
                "closure_manifest_sha256": closure.manifest_sha256,
                "closure_file_count": closure.file_count, "closure_total_bytes": closure.total_bytes,
                "closure_runtime_root": closure.runtime_root,
                "closure_python_executable": closure.python_executable,
                "source_media_wheel_sha256": media_wheel_hash,
                "source_media_wheel_size": media_wheel.stat().st_size,
            },
            "versions": versions,
            "inputs": {"python_home": str(args.python_home.resolve()), "mlt_runtime": str(args.mlt_runtime.resolve()),
                        "ffmpeg_bin": str(args.ffmpeg_bin.resolve()), "wheel_dir": str(args.wheel_dir.resolve())},
            "hygiene": hygiene,
            "elapsed_s": round(time.perf_counter() - started, 3),
        })
        checks = report["checks"]
        checks["python_input_locked"] = True
        checks["mediastudio_source_tree_locked"] = source_tree == {
            key: locked_source[key] for key in ("file_count", "total_bytes", "tree_sha256")}
        checks["build_toolchain_locked"] = toolchain == {
            key: lock["build_toolchain"][key] for key in ("pip", "setuptools", "wheel")}
        checks["source_inputs_clean_at_build"] = source_dirty is False
        checks["mlt_runtime_input_locked"] = True
        checks["ffplay_ffprobe_inputs_locked"] = True
        checks["pyside_wheels_locked_and_installed"] = True
        checks["versions_consistent"] = versions == expected_versions
        checks["no_pycache_pyc_pyo"] = hygiene == {"pycache_dirs": 0, "pyc_files": 0, "editable_artifacts": 0}
        checks["no_editable_install"] = True
        checks["manifest_generated"] = manifest["file_count"] > 0
        report["all_checks_ok"] = all(value is True for value in checks.values())
        args.report_out.resolve().parent.mkdir(parents=True, exist_ok=True)
        args.report_out.resolve().write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({
            "out": str(out), "all_checks_ok": report["all_checks_ok"],
            "file_count": manifest["file_count"], "total_bytes": manifest["total_bytes"],
            "manifest_sha256": manifest["manifest_sha256"], "closure_manifest_sha256": closure.manifest_sha256,
            "versions": versions, "media_wheel_sha256": media_wheel_hash,
            "elapsed_s": report["elapsed_s"],
        }, ensure_ascii=False, indent=2))
        shutil.rmtree(pip_temp, ignore_errors=True)
        return 0 if report["all_checks_ok"] else 1
    except BaseException as exc:
        traceback.print_exc()
        if started_clean and out.exists():
            shutil.rmtree(out, ignore_errors=True)
        if "pip_temp" in locals() and pip_temp.exists():
            shutil.rmtree(pip_temp, ignore_errors=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
