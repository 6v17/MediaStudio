#!/usr/bin/env python3
"""Build a version-locked Windows MLT 7.42.0 runtime + ``mlt7`` extension.

Why this script exists
----------------------
The MLT project publishes source for 7.42.0 (no official Windows binary or
PyPI wheel), and ``pip install mlt7`` does not exist on PyPI.  For Phase 0.1
we take the native MLT runtime from MSYS2's binary package
``mingw-w64-ucrt-x86_64-mlt 7.42.0-3``.  Its PKGBUILD builds from the official
``mlt-7.42.0.tar.gz`` release asset.  This script:

1. downloads + SHA-256 verifies a pinned MSYS2 base and MLT 7.42.0 source;
2. installs pinned MSYS2 UCRT64 packages (MLT 7.42.0, FFmpeg, FFTW, libebur128);
3. stages a self-contained runtime with MLT core/MLT++/melt 7.42.0 and the
   core/avformat/plus modules (deliberately excluding the Qt module);
4. generates an MSVC import library for the 7.42.0 C core and compiles the
   7.42.0 MLT++ C++ wrapper as a private static library;
5. runs ``scripts/mlt7_python.i`` (MLT's own SWIG interface plus frame audio;
   ``-threads`` so blocking MLT calls release the Python GIL) and links
   ``_mlt7.pyd`` + ``mlt7.py``;
6. writes a SHA-256 runtime manifest checked by the environment gate.

Requirements: Windows x64, CPython 3.11 or 3.12 x64 in the active venv, Visual Studio
Build Tools with the MSVC x64 toolchain, curl.exe and tar.exe.  Run it with the
project virtualenv's Python from the repository root:

    .\\.venv\\Scripts\\python.exe scripts\\build_mlt7.py
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import zipfile

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".cache"
RUNTIME = ROOT / ".runtime"
BUILD = CACHE / "build"

MLT_VERSION = "7.42.0"
MLT_URL = (
    "https://github.com/mltframework/mlt/releases/download/"
    f"v{MLT_VERSION}/mlt-{MLT_VERSION}.tar.gz"
)
MLT_SHA256 = "8800e343f43aaa885bd5d9d23553030fa220aa3e2f0c94d9fd6a936d41638cdd"

SWIG_VERSION = "4.5.1"
SWIG_WHEEL_NAME = f"swig-{SWIG_VERSION}-py3-none-win_amd64.whl"
SWIG_URL = (
    "https://files.pythonhosted.org/packages/f4/cb/"
    "271a977ec2e190c8391478fcd05af7dfc912fde330339dd8514e4104490b/"
    + SWIG_WHEEL_NAME
)
SWIG_SHA256 = "0e9218aacd2f221bc6c29282cf9e0546ec68b6aab826239f3d383ff975565914"
# MLT's src/swig/mlt.i included as is, plus frame audio.  Sealed into the manifest.
SWIG_INTERFACE = ROOT / "scripts" / "mlt7_python.i"

MSYS2_BASE = "20261120"
MSYS2_BASE_URL = (
    "https://github.com/msys2/msys2-installer/releases/download/"
    f"{MSYS2_BASE[:4]}-{MSYS2_BASE[4:6]}-{MSYS2_BASE[6:]}"
    f"/msys2-base-x86_64-{MSYS2_BASE}.tar.zst"
)
MSYS2_BASE_SHA256 = "adde59fcb53760bd0fd2aa3c3e8da516f03159b771dc62b77c340e4ac187fcdd"

# Exact direct package versions observed on 2026-12-21.  Pacman also installs
# their transitive dependencies; those are not rebuilt, only copied.
RUNTIME_PACKAGES = {
    "mingw-w64-ucrt-x86_64-mlt": "7.42.0-3",
    "mingw-w64-ucrt-x86_64-ffmpeg": "9.1-3",
    "mingw-w64-ucrt-x86_64-fftw": "3.3.11-2",
    "mingw-w64-ucrt-x86_64-libebur128": "1.2.6-2",
}
MLT_MODULES = ("libmltcore.dll", "libmltavformat.dll", "libmltplus.dll")
RUNTIME_MANIFEST_SCHEMA = "mediastudio.mlt-runtime-manifest.v2"


class BuildError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"[build_mlt7] {message}", flush=True)


def write_response(path: Path, lines: list[str]) -> None:
    # nmake-style response/DEF files on Windows are happiest with CRLF.
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def download(url: str, dest: Path, expected_sha: str) -> Path:
    if dest.is_file() and sha256(dest) == expected_sha:
        log(f"cached  {dest.name}  sha256 OK")
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    curl = shutil.which("curl.exe") or shutil.which("curl")
    if not curl:
        raise BuildError("curl.exe not found on PATH")
    log(f"download {dest.name} <- {url}")
    subprocess.run(
        [curl, "-fL", "--retry", "3", "--silent", "--show-error", "--output", str(dest), url],
        check=True,
    )
    actual = sha256(dest)
    if actual != expected_sha:
        raise BuildError(f"SHA-256 mismatch for {dest}: {actual} != {expected_sha}")
    return dest


def find_vcvars() -> Path:
    override = os.environ.get("MEDIASTUDIO_VCVARS")
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    vswhere = Path(r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe")
    if vswhere.is_file():
        result = subprocess.run(
            [
                str(vswhere),
                "-latest",
                "-products",
                "*",
                "-requires",
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                "-property",
                "installationPath",
            ],
            capture_output=True,
            text=True,
        )
        for line in result.stdout.splitlines():
            if line.strip():
                candidates.append(Path(line.strip()) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat")
    candidates.extend(
        [
            Path(r"C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"),
            Path(r"C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"),
            Path(r"C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"),
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise BuildError(
        "Visual Studio Build Tools (MSVC x64) not found. Install 'Desktop development with C++' "
        "or set MEDIASTUDIO_VCVARS to vcvars64.bat."
    )


class Msvc:
    def __init__(self) -> None:
        self.vcvars = find_vcvars()

    def run(self, command: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
        shell = f'"{self.vcvars}" >nul && {command}'
        # LINK creates GUID-named scratch files in %TEMP%.  Point that at the
        # workspace so restricted/portable shells never deny the temp write.
        temp_dir = CACHE / "tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["TEMP"] = env["TMP"] = str(temp_dir)
        result = subprocess.run(
            shell,
            shell=True,
            executable=os.environ.get("COMSPEC", "cmd.exe"),
            env=env,
            capture_output=True,
        )
        output = (result.stdout + result.stderr).decode("mbcs", errors="replace")
        if check and result.returncode != 0:
            raise BuildError(f"MSVC command failed ({result.returncode}): {command}\n{output[-5000:]}")
        return subprocess.CompletedProcess(result.args, result.returncode, output, "")


def runtime_paths() -> dict[str, Path]:
    mlt_dir = RUNTIME / f"mlt-{MLT_VERSION}"
    return {
        "mlt_dir": mlt_dir,
        "bin_dir": mlt_dir / "bin",
        "modules_dir": mlt_dir / "modules",
        "data_dir": mlt_dir / "share" / "mlt",
        "python_dir": RUNTIME / "python",
        "manifest": RUNTIME / "runtime-manifest.json",
    }


def _run_msys(bash: Path, command: str, *, timeout: int = 1200) -> str:
    env = os.environ.copy()
    env["MSYSTEM"] = "UCRT64"
    env["CHERE_INVOKING"] = "1"
    result = subprocess.run(
        [str(bash), "-lc", command],
        env=env,
        capture_output=True,
        timeout=timeout,
    )
    output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    if result.returncode != 0:
        raise BuildError(f"MSYS2 command failed ({result.returncode}): {command}\n{output[-6000:]}")
    return output


def ensure_msys2_runtime() -> tuple[Path, dict[str, str]]:
    """Provision the *same-version* native MLT runtime from MSYS2 packages."""

    archive = download(
        MSYS2_BASE_URL,
        CACHE / f"msys2-base-x86_64-{MSYS2_BASE}.tar.zst",
        MSYS2_BASE_SHA256,
    )
    extract_dir = CACHE / "msys64"
    candidates = (extract_dir / "msys64", extract_dir)
    msys_root = next((p for p in candidates if (p / "usr" / "bin" / "bash.exe").is_file()), None)
    if msys_root is None:
        log("extract pinned MSYS2 base (portable, under .cache)")
        extract_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar.exe", "-xf", str(archive), "-C", str(extract_dir)], check=True)
        msys_root = next((p for p in candidates if (p / "usr" / "bin" / "bash.exe").is_file()), None)
    if msys_root is None:
        raise BuildError("MSYS2 base extraction did not produce usr/bin/bash.exe")
    bash = msys_root / "usr" / "bin" / "bash.exe"
    ucrt = msys_root / "ucrt64"
    mlt_dll = ucrt / "bin" / "libmlt-7.dll"
    packages = " ".join(RUNTIME_PACKAGES)
    installed = False
    if mlt_dll.is_file():
        probe = subprocess.run(
            [str(bash), "-lc", f"pacman -Q {packages}"],
            env={**os.environ, "MSYSTEM": "UCRT64", "CHERE_INVOKING": "1"},
            capture_output=True,
        )
        if probe.returncode == 0:
            installed = True
            log("cached  MSYS2 packages already installed")
    if not installed:
        log("synchronize MSYS2 package database and install MLT 7.42.0 runtime")
        _run_msys(bash, "pacman -Sy --noconfirm")
        _run_msys(bash, f"pacman -S --noconfirm --needed {packages}")

    query = _run_msys(bash, f"pacman -Q {packages}")
    versions: dict[str, str] = {}
    for line in query.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in RUNTIME_PACKAGES:
            versions[parts[0]] = parts[1]
    mismatches = {
        name: (versions.get(name), wanted)
        for name, wanted in RUNTIME_PACKAGES.items()
        if versions.get(name) != wanted
    }
    if mismatches:
        raise BuildError(
            "MSYS2 package versions differ from the pinned runtime lock "
            f"(installed, expected): {mismatches}. The repo may have moved; update the lock deliberately."
        )

    paths = runtime_paths()
    mlt_dir = paths["mlt_dir"]
    if mlt_dir.exists():
        shutil.rmtree(mlt_dir)  # generated runtime staging area only
    paths["bin_dir"].mkdir(parents=True)
    paths["modules_dir"].mkdir(parents=True)
    paths["data_dir"].parent.mkdir(parents=True, exist_ok=True)
    paths["python_dir"].mkdir(parents=True, exist_ok=True)
    # Stage MLT core, its MLT++ wrapper, melt.exe and every DLL dependency from
    # the UCRT64 package closure.  No PATH dependency on the MSYS2 tree remains.
    dlls = sorted((ucrt / "bin").glob("*.dll"))
    for dll in dlls:
        shutil.copy2(dll, paths["bin_dir"] / dll.name)
    melt = ucrt / "bin" / "melt.exe"
    if not melt.is_file():
        raise BuildError("MSYS2 MLT package did not install melt.exe")
    shutil.copy2(melt, paths["bin_dir"] / "melt.exe")
    for name in MLT_MODULES:
        source = ucrt / "lib" / "mlt" / name
        if not source.is_file():
            raise BuildError(f"MSYS2 MLT package did not install {name}")
        shutil.copy2(source, paths["modules_dir"] / name)
    shutil.copytree(ucrt / "share" / "mlt", paths["data_dir"], dirs_exist_ok=True)
    log(
        f"staged runtime: .runtime/mlt-{MLT_VERSION} "
        f"({len(dlls)} DLLs, melt.exe, 3 modules, share/mlt); MSYS2 MLT {versions['mingw-w64-ucrt-x86_64-mlt']}"
    )
    return msys_root, versions


def ensure_source() -> Path:
    archive = download(MLT_URL, CACHE / f"mlt-{MLT_VERSION}.tar.gz", MLT_SHA256)
    src_root = CACHE / "mlt-src" / f"mlt-{MLT_VERSION}"
    if not (src_root / "src" / "swig" / "mlt.i").is_file():
        log("extract MLT source")
        dest = CACHE / "mlt-src"
        dest.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar.exe", "-xf", str(archive), "-C", str(dest)], check=True)
    if not (src_root / "src" / "swig" / "mlt.i").is_file():
        raise BuildError("MLT source extraction failed")
    return src_root


def ensure_swig() -> tuple[Path, Path]:
    tools = CACHE / "tools" / "swig"
    exe = tools / "swig" / "data" / "bin" / "swig.exe"
    if not exe.is_file():
        candidates = [
            CACHE / "wheels" / SWIG_WHEEL_NAME,
            CACHE / "wheels" / "swig.whl",
        ]
        wheel = next((p for p in candidates if p.is_file() and sha256(p) == SWIG_SHA256), None)
        if wheel is None:
            wheel = download(SWIG_URL, CACHE / "wheels" / SWIG_WHEEL_NAME, SWIG_SHA256)
        tools.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(tools)
    if not exe.is_file():
        raise BuildError("SWIG executable was not extracted from its wheel")
    swig_swg = next(tools.rglob("swig.swg"), None)
    if swig_swg is None:
        raise BuildError("SWIG library directory (swig.swg) was not found")
    return exe, swig_swg.parent


def build_import_library(msvc: Msvc) -> Path:
    dll = runtime_paths()["bin_dir"] / "libmlt-7.dll"
    output = msvc.run(f'dumpbin /nologo /exports "{dll}"')
    names: list[str] = []
    for line in output.stdout.splitlines():
        match = re.match(r"^\s*\d+\s+[0-9A-Fa-f]+\s+[0-9A-Fa-f]{8}\s+(\S+)\s*$", line)
        if match:
            names.append(match.group(1))
    if len(names) < 500:
        raise BuildError(f"unexpectedly few exports from libmlt-7.dll: {len(names)}")
    BUILD.mkdir(parents=True, exist_ok=True)
    def_path = BUILD / "mlt.def"
    write_response(
        def_path,
        ["LIBRARY libmlt-7.dll", "EXPORTS"] + [f"    {name}" for name in names],
    )
    import_lib = BUILD / "mlt.lib"
    for stale in (import_lib, BUILD / "mlt.exp"):
        if stale.exists():
            stale.unlink()
    msvc.run(f'lib /nologo /machine:x64 /def:"{def_path}" /out:"{import_lib}"')
    log(f"core import library: {len(names)} exported C symbols -> mlt.lib")
    return import_lib


def write_build_headers(source: Path) -> Path:
    include = BUILD / "include"
    include.mkdir(parents=True, exist_ok=True)
    # Generated by CMake's GenerateExportHeader in a normal MLT build.  For a
    # consumer of the C DLL the exports are plain normal function imports.
    (include / "mlt_export.h").write_text(
        "#pragma once\n"
        "#define MLT_EXPORT\n"
        "#define MLT_NO_EXPORT\n"
        "#define MLT_DEPRECATED_EXPORT\n"
        "#define MLT_DEPRECATED_NO_EXPORT\n"
        "#define MLT_DEPRECATED\n",
        encoding="ascii",
    )
    # mlt_types.h includes <pthread.h> on Windows for a few type declarations.
    # The C++ wrapper never touches pthread objects; core keeps them opaque.
    (include / "pthread.h").write_text(
        "#pragma once\n"
        "/* Build-only type shim for the MSVC-compiled MLT++ wrapper. */\n"
        "typedef void *pthread_mutex_t;\n",
        encoding="ascii",
    )
    return include


def build_mltpp(msvc: Msvc, source: Path, include: Path) -> Path:
    obj_dir = BUILD / "mltpp"
    obj_dir.mkdir(parents=True, exist_ok=True)
    cpp_sources = sorted((source / "src" / "mlt++").glob("*.cpp"))
    if len(cpp_sources) != 26:
        raise BuildError(f"expected 26 MLT++ sources, found {len(cpp_sources)}")
    response = [
        "/nologo",
        "/c",
        "/O2",
        "/MD",
        "/EHsc",
        "/utf-8",
        "/std:c++17",
        "/DMLTPP_EXPORTS",
        f'/I"{include.as_posix()}"',
        f'/I"{(source / "src").as_posix()}"',
        f'/I"{(source / "src" / "mlt++").as_posix()}"',
        f'/Fo"{obj_dir.as_posix()}/"',
    ] + [f'"{item.as_posix()}"' for item in cpp_sources]
    write_response(obj_dir / "cl.rsp", response)
    log("compile MLT++ wrapper (MSVC static objects, avoids MinGW C++ ABI clash)")
    msvc.run(f'cd /d "{obj_dir}" && cl @cl.rsp')
    objects = sorted(obj_dir.glob("*.obj"))
    if len(objects) != 26:
        raise BuildError(f"MLT++ compile produced {len(objects)} objects, expected 26")
    lib_path = BUILD / "mltpp.lib"
    for stale in (lib_path, BUILD / "mltpp.exp"):
        if stale.exists():
            stale.unlink()
    write_response(
        obj_dir / "lib.rsp",
        ["/nologo", "/machine:x64", f'/out:"{lib_path.as_posix()}"']
        + [f'"{path.as_posix()}"' for path in objects],
    )
    msvc.run(f'lib @"{(obj_dir / "lib.rsp").as_posix()}"')
    if not lib_path.is_file():
        raise BuildError("mltpp.lib was not produced")
    return lib_path


def build_extension(msvc: Msvc, source: Path, include: Path, import_lib: Path, mltpp_lib: Path, swig_exe: Path, swig_library: Path) -> Path:
    swig_out = BUILD / "swig"
    swig_out.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["SWIG_LIB"] = str(swig_library)
    log("generate mlt7 wrapper with SWIG (threads enabled: native calls release the GIL)")
    result = subprocess.run(
        [
            str(swig_exe),
            "-c++",
            "-python",
            "-threads",
            "-doxygen",
            "-module",
            "mlt7",
            f"-I{source / 'src'}",
            f"-I{source / 'src' / 'mlt++'}",
            f"-I{source / 'src' / 'swig'}",
            "-outdir",
            str(swig_out),
            "-o",
            str(swig_out / "mlt7_wrap.cxx"),
            str(SWIG_INTERFACE),
        ],
        env=env,
        capture_output=True,
    )
    if result.returncode != 0:
        raise BuildError("SWIG failed:\n" + (result.stdout + result.stderr).decode("utf-8", errors="replace")[-5000:])
    wrap = swig_out / "mlt7_wrap.cxx"
    if not wrap.is_file() or not (swig_out / "mlt7.py").is_file():
        raise BuildError("SWIG did not emit mlt7_wrap.cxx/mlt7.py")
    # A binding whose Frame.get_audio is the raw SWIG method cannot be called from
    # Python at all (reference arguments), so insist on the shadowed one.
    if "def get_audio(*args): return _mlt7.frame_get_audio(*args)" not in (swig_out / "mlt7.py").read_text(encoding="utf-8"):
        raise BuildError("the generated binding has no usable Frame.get_audio; the shadow feature did not apply")

    python_include = Path(sysconfig.get_paths()["include"])
    python_lib_dir = Path(sysconfig.get_config_var("installed_base")) / "libs"
    python_lib = python_lib_dir / f"python{sys.version_info.major}{sys.version_info.minor}.lib"
    if not (python_include / "Python.h").is_file() or not python_lib.is_file():
        raise BuildError(f"CPython development files not found: {python_include} / {python_lib}")
    response = [
        "/nologo",
        "/c",
        "/O2",
        "/MD",
        "/EHsc",
        "/utf-8",
        "/bigobj",
        "/std:c++17",
        "/DMLTPP_EXPORTS",
        "/D_CRT_SECURE_NO_WARNINGS",
        f'/I"{include.as_posix()}"',
        f'/I"{(source / "src").as_posix()}"',
        f'/I"{(source / "src" / "mlt++").as_posix()}"',
        f'/I"{python_include.as_posix()}"',
        f'/Fo"{(swig_out / "mlt7_wrap.obj").as_posix()}"',
        f'"{wrap.as_posix()}"',
    ]
    write_response(swig_out / "cl.rsp", response)
    log("compile generated SWIG C++ wrapper")
    msvc.run(f'cd /d "{swig_out}" && cl @cl.rsp')

    py_dir = runtime_paths()["python_dir"]
    py_dir.mkdir(parents=True, exist_ok=True)
    pyd = py_dir / "_mlt7.pyd"
    implib = BUILD / "mlt7_import.lib"
    for stale in (pyd, implib, implib.with_suffix(".exp")):
        if stale.exists():
            stale.unlink()
    log("link _mlt7.pyd against private MSVC MLT++ + imported C core")
    msvc.run(
        f'link /nologo /DLL /OUT:"{pyd}" /IMPLIB:"{implib}" '
        f'"{swig_out / "mlt7_wrap.obj"}" "{mltpp_lib}" "{import_lib}" "{python_lib}"'
    )
    if not pyd.is_file():
        raise BuildError("_mlt7.pyd was not produced")
    shutil.copy2(swig_out / "mlt7.py", py_dir / "mlt7.py")
    # Remove import-library leftovers from earlier manual experiments; they are
    # not needed at runtime and belong under .cache/build if kept.
    for stale in ("_mlt7.lib", "_mlt7.exp"):
        path = py_dir / stale
        if path.exists():
            path.unlink()
    return pyd


def write_runtime_manifest(versions: dict[str, str]) -> Path:
    """Seal the staged runtime + binding with hashes checked by the gate."""

    paths = runtime_paths()
    key_files = [
        paths["bin_dir"] / "libmlt-7.dll",
        paths["bin_dir"] / "libmlt++-7.dll",
        paths["bin_dir"] / "melt.exe",
        *sorted(paths["modules_dir"].glob("*.dll")),
        paths["python_dir"] / "mlt7.py",
        paths["python_dir"] / "_mlt7.pyd",
    ]
    artifacts: dict[str, str] = {}
    for path in key_files:
        if not path.is_file():
            raise BuildError(f"runtime artifact missing before sealing: {path}")
        artifacts[path.relative_to(RUNTIME).as_posix()] = sha256(path)
    manifest = {
        "schema": RUNTIME_MANIFEST_SCHEMA,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mlt_version": MLT_VERSION,
        "binding_header_version": MLT_VERSION,
        "source": {
            "mlt_release": MLT_URL,
            "mlt_sha256": MLT_SHA256,
            "msys2_base": MSYS2_BASE,
            "msys2_base_sha256": MSYS2_BASE_SHA256,
            "runtime_packages": versions,
            "msys2_recipe": "https://github.com/msys2/MINGW-packages/tree/master/mingw-w64-mlt",
        },
        "binding_build": {
            "swig": SWIG_VERSION,
            "swig_sha256": SWIG_SHA256,
            "compiler": "MSVC x64",
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "gil_release": True,
            "mltpp": "official MLT 7.42.0 source compiled as a private static library",
            "interface": SWIG_INTERFACE.relative_to(ROOT).as_posix(),
            "interface_sha256": sha256(SWIG_INTERFACE),
            "interface_note": "MLT src/swig/mlt.i unchanged, plus frame audio (frame_get_audio)",
        },
        "artifacts": artifacts,
    }
    paths["manifest"].write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"sealed runtime manifest: .runtime/runtime-manifest.json ({len(artifacts)} hashed artifacts)")
    return paths["manifest"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the version-locked MLT 7.42.0 runtime and local mlt7 binding")
    parser.add_argument("--force", action="store_true", help="rebuild even if a pyd already exists")
    args = parser.parse_args(argv)
    if os.name != "nt" or sys.platform != "win32":
        print("This Phase 0 bootstrap is Windows-only.", file=sys.stderr)
        return 2
    # The binding is compiled for the interpreter that runs this script.  3.11 is the
    # platform the runtime lock was taken on; 3.12 builds the same sources the same way.
    if sys.version_info[:2] not in ((3, 11), (3, 12)) or sys.maxsize <= 2**32:
        print(f"Expected CPython 3.11 or 3.12 x64 in the active venv, got {sys.version} ({sys.executable})", file=sys.stderr)
        return 2

    pyd = runtime_paths()["python_dir"] / "_mlt7.pyd"
    try:
        msys_root, versions = ensure_msys2_runtime()
        if pyd.is_file() and not args.force:
            log(f"binding already exists: {pyd} (use --force to rebuild)")
        else:
            source = ensure_source()
            swig_exe, swig_library = ensure_swig()
            msvc = Msvc()
            log(f"MSVC environment: {msvc.vcvars}")
            import_lib = build_import_library(msvc)
            include = write_build_headers(source)
            mltpp_lib = build_mltpp(msvc, source, include)
            pyd = build_extension(msvc, source, include, import_lib, mltpp_lib, swig_exe, swig_library)
            log(f"built {pyd} ({pyd.stat().st_size:,} bytes)")
        write_runtime_manifest(versions)
    except subprocess.CalledProcessError as exc:
        print(f"[build_mlt7] external command failed: {exc}", file=sys.stderr)
        return 1
    except BuildError as exc:
        print(f"[build_mlt7] {exc}", file=sys.stderr)
        return 1

    check = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_mlt.py")])
    return int(check.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
