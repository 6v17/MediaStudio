#!/usr/bin/env python3
"""Build a local Windows ``mlt7`` extension for MediaStudio Phase 0.

Why this script exists
----------------------
The MLT project publishes source for 7.42.0 (no Windows binary or PyPI wheel),
and ``pip install mlt7`` does not exist on PyPI.  Shotcut's official Windows
ZIP, however, is a working MLT 7.43.0 runtime built with MinGW.  This script:

1. downloads + SHA-256 verifies the pinned Shotcut ZIP and MLT 7.42.0 source;
2. copies only core/avformat/plus MLT modules (deliberately excluding qt6);
3. generates an MSVC import library for the C core;
4. compiles the MLT++ C++ wrapper as a private static library (avoiding the
   MinGW Itanium C++ ABI of Shotcut's libmlt++ DLL);
5. runs MLT's own SWIG interface (with ``-threads`` so blocking MLT calls
   release the Python GIL) and links ``_mlt7.pyd`` + ``mlt7.py``.

Requirements: Windows x64, CPython 3.11 x64 in the active venv, Visual Studio
Build Tools with the MSVC x64 toolchain, curl.exe and tar.exe.  Run it with the
project virtualenv's Python from the repository root:

    .\\.venv\\Scripts\\python.exe scripts\\build_mlt7.py
"""

from __future__ import annotations

import argparse
import hashlib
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

SHOTCUT_VERSION = "26.11.15"
SHOTCUT_URL = (
    "https://github.com/mltframework/shotcut/releases/download/"
    f"v{SHOTCUT_VERSION}/shotcut-win64-{SHOTCUT_VERSION}.zip"
)
SHOTCUT_SHA256 = "d704c12a8ce6d1fbe1a13155578ee5cf36b749a26503500cce38d8e68f900b0d"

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


def ensure_shotcut() -> Path:
    archive = download(SHOTCUT_URL, CACHE / f"shotcut-win64-{SHOTCUT_VERSION}.zip", SHOTCUT_SHA256)
    dest = RUNTIME / "Shotcut"
    if not (dest / "melt.exe").is_file():
        log("extract official Shotcut Windows runtime")
        RUNTIME.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar.exe", "-xf", str(archive), "-C", str(RUNTIME)], check=True)
    if not (dest / "libmlt-7.dll").is_file():
        raise BuildError("Shotcut extraction did not produce .runtime/Shotcut/libmlt-7.dll")

    modules = RUNTIME / "mlt-modules"
    modules.mkdir(parents=True, exist_ok=True)
    for name in ("libmltcore.dll", "libmltavformat.dll", "libmltplus.dll"):
        source = dest / "lib" / "mlt" / name
        if not source.is_file():
            raise BuildError(f"missing bundled MLT module: {source}")
        shutil.copy2(source, modules / name)
    log("runtime ready: .runtime/Shotcut (MLT 7.43.0) + 3 isolated modules (core, avformat, plus)")
    return dest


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


def build_import_library(msvc: Msvc, shotcut: Path) -> Path:
    dll = shotcut / "libmlt-7.dll"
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
            "-outdir",
            str(swig_out),
            "-o",
            str(swig_out / "mlt7_wrap.cxx"),
            str(source / "src" / "swig" / "mlt.i"),
        ],
        env=env,
        capture_output=True,
    )
    if result.returncode != 0:
        raise BuildError("SWIG failed:\n" + (result.stdout + result.stderr).decode("utf-8", errors="replace")[-5000:])
    wrap = swig_out / "mlt7_wrap.cxx"
    if not wrap.is_file() or not (swig_out / "mlt7.py").is_file():
        raise BuildError("SWIG did not emit mlt7_wrap.cxx/mlt7.py")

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

    py_dir = RUNTIME / "python"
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build local mlt7 for MediaStudio Phase 0")
    parser.add_argument("--force", action="store_true", help="rebuild even if a pyd already exists")
    args = parser.parse_args(argv)
    if os.name != "nt" or sys.platform != "win32":
        print("This Phase 0 bootstrap is Windows-only.", file=sys.stderr)
        return 2
    if sys.version_info[:2] != (3, 11) or sys.maxsize <= 2**32:
        print(f"Expected CPython 3.11 x64 in the active venv, got {sys.version} ({sys.executable})", file=sys.stderr)
        return 2

    pyd = RUNTIME / "python" / "_mlt7.pyd"
    if pyd.is_file() and not args.force:
        log(f"binding already exists: {pyd} (use --force to rebuild)")
    else:
        try:
            shotcut = ensure_shotcut()
            source = ensure_source()
            swig_exe, swig_library = ensure_swig()
            msvc = Msvc()
            log(f"MSVC environment: {msvc.vcvars}")
            import_lib = build_import_library(msvc, shotcut)
            include = write_build_headers(source)
            mltpp_lib = build_mltpp(msvc, source, include)
            pyd = build_extension(msvc, source, include, import_lib, mltpp_lib, swig_exe, swig_library)
            log(f"built {pyd} ({pyd.stat().st_size:,} bytes)")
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
