"""Runtime discovery and isolation for the version-locked MLT 7.42.0 stack.

MLT is deliberately kept out of the default Python environment.  A seeded
MSYS2 UCRT64 package stages the native MLT 7.42.0 runtime under
``.runtime/mlt-7.42.0``; a locally built SWIG extension for CPython 3.11 or 3.12 lives
under ``.runtime/python``.  ``.runtime/runtime-manifest.json`` seals their
versions and SHA-256 hashes.  This module is the only place that knows how to
put those pieces together and verify they belong to the same version.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import importlib
import json
import os
from pathlib import Path
import platform
import sys
import threading
from typing import Any


RUNTIME_VERSION = "7.42.0"
RUNTIME_MANIFEST_SCHEMA = "mediastudio.mlt-runtime-manifest.v2"


class MltRuntimeUnavailable(RuntimeError):
    """Raised when the pinned MLT runtime cannot be loaded or initialised."""


@dataclass(frozen=True)
class RuntimeLayout:
    """Filesystem layout of the untracked, hash-sealed local runtime."""

    root: Path

    @classmethod
    def default(cls) -> "RuntimeLayout":
        override = os.environ.get("MEDIASTUDIO_RUNTIME_DIR")
        if override:
            return cls(Path(override).expanduser().resolve())
        return cls(Path(__file__).resolve().parents[4] / ".runtime")

    @property
    def mlt_dir(self) -> Path:
        return self.root / f"mlt-{RUNTIME_VERSION}"

    @property
    def bin_dir(self) -> Path:
        return self.mlt_dir / "bin"

    @property
    def modules_dir(self) -> Path:
        return self.mlt_dir / "modules"

    @property
    def python_dir(self) -> Path:
        return self.root / "python"

    @property
    def data_dir(self) -> Path:
        return self.mlt_dir / "share" / "mlt"

    @property
    def manifest_path(self) -> Path:
        return self.root / "runtime-manifest.json"

    def missing_paths(self) -> list[str]:
        required = [
            self.bin_dir / "libmlt-7.dll",
            self.bin_dir / "melt.exe",
            self.data_dir / "plus" / "transition_affine.yml",
            self.data_dir / "plus" / "filter_affine.yml",
            self.modules_dir / "libmltcore.dll",
            self.modules_dir / "libmltavformat.dll",
            self.modules_dir / "libmltplus.dll",
            self.python_dir / "mlt7.py",
            self.python_dir / "_mlt7.pyd",
            self.manifest_path,
        ]
        return [str(path) for path in required if not path.exists()]


@dataclass(frozen=True)
class RuntimeInfo:
    """Evidence collected from the loaded native runtime and its sealed manifest."""

    platform: str
    machine: str
    python_version: str
    python_executable: str
    runtime_root: str
    mlt_dir: str
    runtime_bin_dir: str
    modules_dir: str
    data_dir: str
    manifest_path: str
    binding_path: str
    binding_header_version: str
    runtime_version: str
    declared_mlt_version: str
    versions_aligned: bool
    runtime_package_version: str
    runtime_package_versions: dict[str, str] = field(default_factory=dict)
    verified_artifact_hashes: dict[str, str] = field(default_factory=dict)
    service_counts: dict[str, int] = field(default_factory=dict)
    required_services: dict[str, bool] = field(default_factory=dict)
    missing_requirements: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.missing_requirements

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_LOCK = threading.RLock()
_MLT: Any | None = None
_REPOSITORY: Any | None = None
_DLL_DIRECTORY_HANDLES: list[Any] = []
_CONFIGURED_DLL_DIRS: set[str] = set()

REQUIRED_SERVICES: dict[str, tuple[str, ...]] = {
    "producers": ("avformat",),
    "transitions": ("affine",),
    # avfilter.* are ffmpeg's own filters inside the avformat module: clip volume
    # and fades, burned subtitles.
    "filters": ("brightness", "avfilter.volume", "avfilter.afade", "avfilter.subtitles", "avfilter.ass"),
    "consumers": ("avformat",),
}


def _runtime_hint() -> str:
    return (
        "本地 MLT 7.42.0 锁定运行时未就绪。请在项目根目录运行 "
        "`.\\.venv\\Scripts\\python.exe scripts\\build_mlt7.py --force` "
        "以安装/校验运行时并重建绑定，或查看 docs/environment.md。"
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prepare_environment(layout: RuntimeLayout | None = None) -> RuntimeLayout:
    """Configure DLL search and MLT data paths without importing ``mlt7``.

    The Qt-backed MLT module is intentionally not staged. PySide6 supplies the
    GUI's Qt; keeping MLT's Qt plugin out of this process avoids mixing two Qt
    runtime copies. ``mlt.core``, ``mlt.avformat`` and ``mlt.plus`` come from
    the same MLT 7.42.0 package and include the CPU affine compositor.
    """

    layout = layout or RuntimeLayout.default()
    missing = layout.missing_paths()
    if missing:
        raise MltRuntimeUnavailable(_runtime_hint() + "\n缺少: " + "; ".join(missing))

    with _LOCK:
        bin_dir = str(layout.bin_dir)
        if hasattr(os, "add_dll_directory") and bin_dir not in _CONFIGURED_DLL_DIRS:
            # Keep the cookie alive; closing it removes the DLL directory.
            _DLL_DIRECTORY_HANDLES.append(os.add_dll_directory(bin_dir))
            _CONFIGURED_DLL_DIRS.add(bin_dir)

        path_parts = os.environ.get("PATH", "").split(os.pathsep)
        if not path_parts or path_parts[0].casefold() != bin_dir.casefold():
            os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")

        os.environ["MLT_DATA"] = str(layout.data_dir)
        os.environ["MLT_PROFILES_PATH"] = str(layout.data_dir / "profiles")
        os.environ["MLT_PRESETS_PATH"] = str(layout.data_dir / "presets")
        os.environ["MLT_REPOSITORY"] = str(layout.modules_dir)
        os.environ.setdefault("MLT_LOG_LEVEL", "warning")

        python_dir = str(layout.python_dir)
        if python_dir not in sys.path:
            sys.path.insert(0, python_dir)
    return layout


def load_mlt(layout: RuntimeLayout | None = None) -> Any:
    """Import the local ``mlt7`` extension after configuring its DLL paths."""

    global _MLT
    with _LOCK:
        if _MLT is not None:
            return _MLT
        layout = prepare_environment(layout)
        try:
            module = importlib.import_module("mlt7")
        except Exception as exc:  # ImportError or a low-level DLL error
            raise MltRuntimeUnavailable(
                f"无法导入 mlt7 ({layout.python_dir}): {exc!r}\n{_runtime_hint()}"
            ) from exc
        _MLT = module
        return module


def initialize_mlt(layout: RuntimeLayout | None = None) -> tuple[Any, Any]:
    """Return ``(mlt7_module, repository)``, initialising the factory once."""

    global _REPOSITORY
    with _LOCK:
        layout = layout or RuntimeLayout.default()
        mlt = load_mlt(layout)
        if _REPOSITORY is None:
            try:
                repository = mlt.Factory.init(str(layout.modules_dir))
            except Exception as exc:
                raise MltRuntimeUnavailable(f"MLT Factory.init 失败: {exc!r}") from exc
            if repository is None:
                raise MltRuntimeUnavailable(
                    f"MLT Factory 初始化后未得到有效 Repository: {layout.modules_dir}"
                )
            _REPOSITORY = repository
            _silence_ffmpeg_logs(layout)
        return mlt, _REPOSITORY


# Kept alive for the life of the process: FFmpeg calls it on every log message, whatever its level.
_FFMPEG_LOG_TOKEN: Any | None = None
# What keeps FFmpeg's messages off stderr: "native" or "python", or "" while nothing does.
_FFMPEG_LOG_HOOK = ""


def ffmpeg_log_hook() -> str:
    """``"native"`` or ``"python"`` once :func:`initialize_mlt` has kept FFmpeg quiet, else ``""``.

    A native hook drops a message where it is made; a Python one is entered for each.
    """
    return _FFMPEG_LOG_HOOK


def _native_log_noop(callback_type: Any) -> Any | None:
    """A function of the operating system that returns at once and touches nothing, as a log callback.

    FFmpeg declares its log callback with four arguments; this one is declared with none.
    On 64-bit Windows that is one calling convention either way: the leading arguments go
    in registers whatever their number and type, and the caller cleans the stack. On 32-bit
    Windows a callee pops its own arguments, so there it would not do: None comes back and
    Python keeps the job.
    """
    import ctypes

    if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    try:
        kernel32 = ctypes.CDLL("kernel32")
        address = ctypes.cast(kernel32.GetCurrentProcessId, ctypes.c_void_p).value
        return callback_type(address)
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _silence_ffmpeg_logs(layout: RuntimeLayout) -> None:
    """Keep FFmpeg's own messages off stderr when MLT opens media files, without that costing anything.

    MLT lowers FFmpeg's log level to warning the first time in a process that it opens
    a file, and the warnings of an odd source (an atom it cannot make out, timestamps out
    of order) would print for every open: probe, preview, export. MLT offers no setting
    for that, so a callback that keeps nothing is installed on the runtime's avutil library.

    It must not be a Python function where that can be avoided. FFmpeg hands every message
    to the callback whatever its level, and MLT's MP4 demuxer logs one TRACE line per index
    entry: opening a 24-minute MP4 calls the callback about 660,000 times (the same packets
    in Matroska: about 1,100). Through Python that is 200-400 ms a file, and where decoders
    are opened side by side the GIL makes it ten to forty times worse (measured: four such
    files at once take 7.6 s, against 48 ms through a native no-op). So the callback is a
    native no-op where the platform's calling convention allows one, and a Python function
    elsewhere. Engine failures come back to the caller as exceptions either way.
    """
    global _FFMPEG_LOG_TOKEN, _FFMPEG_LOG_HOOK
    if _FFMPEG_LOG_TOKEN is not None:
        return
    if os.name == "nt":
        libraries = sorted(layout.bin_dir.glob("avutil-*.dll"))
    else:
        libraries = sorted(layout.bin_dir.glob("libavutil.so*"))
    if not libraries:
        return
    import ctypes

    callback_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p)
    try:
        library = ctypes.CDLL(str(libraries[0]))
        library.av_log_set_callback.argtypes = [callback_type]
        library.av_log_set_callback.restype = None
    except (OSError, AttributeError):
        return
    callback = _native_log_noop(callback_type)
    kind = "native"
    if callback is None:
        callback = callback_type(lambda *_args: None)
        kind = "python"
    try:
        library.av_log_set_callback(callback)
    except (OSError, AttributeError, ctypes.ArgumentError):
        return
    _FFMPEG_LOG_TOKEN = (library, callback)
    _FFMPEG_LOG_HOOK = kind


def service_names(mlt: Any, repository: Any, kind: str) -> tuple[str, ...]:
    """Read registered service names from the SWIG ``Properties`` result."""

    props = getattr(repository, kind)()
    return tuple(sorted(props.get_name(i) for i in range(props.count())))


def runtime_info(
    layout: RuntimeLayout | None = None,
    *,
    mlt: Any | None = None,
    repository: Any | None = None,
) -> RuntimeInfo:
    """Load the runtime and enforce version + hash consistency as a gate."""

    layout = layout or RuntimeLayout.default()
    if mlt is None or repository is None:
        mlt, repository = initialize_mlt(layout)
    binding = sys.modules.get("_mlt7")
    binding_path = getattr(binding, "__file__", "") or str(layout.python_dir / "_mlt7.pyd")
    counts: dict[str, int] = {}
    required: dict[str, bool] = {}
    missing: list[str] = []
    for kind, wanted in REQUIRED_SERVICES.items():
        names = service_names(mlt, repository, kind)
        counts[kind] = len(names)
        for service in wanted:
            present = service in names
            required[f"{kind}:{service}"] = present
            if not present:
                missing.append(f"{kind}:{service}")

    try:
        runtime_version = str(mlt.mlt_version_get_string())
    except Exception:
        runtime_version = "unknown"
    binding_header_version = str(getattr(mlt, "LIBMLT_VERSION", "unknown"))
    # Frame audio is read through the helper that scripts/mlt7_python.i adds to MLT's
    # interface; a binding built before that file existed cannot serve read_next().
    if not hasattr(mlt, "frame_get_audio"):
        missing.append("binding:frame_get_audio (rebuild the binding: scripts\\build_mlt7.py --force)")

    manifest: dict[str, Any] = {}
    try:
        manifest = json.loads(layout.manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        missing.append(f"manifest:unreadable ({exc})")
    declared_version = str(manifest.get("mlt_version", "unknown")) if isinstance(manifest, dict) else "unknown"
    if manifest and manifest.get("schema") != RUNTIME_MANIFEST_SCHEMA:
        missing.append(f"manifest:schema={manifest.get('schema')!r}")

    versions_aligned = binding_header_version == runtime_version == declared_version == RUNTIME_VERSION
    if not versions_aligned:
        missing.append(
            "version:"
            f"binding={binding_header_version}/runtime={runtime_version}/manifest={declared_version}"
        )

    artifacts = manifest.get("artifacts", {}) if isinstance(manifest, dict) else {}
    if manifest and not isinstance(artifacts, dict):
        missing.append("manifest:artifacts is not a mapping")
        artifacts = {}
    if manifest and not artifacts:
        missing.append("manifest:no artifact hashes")
    verified_hashes: dict[str, str] = {}
    for relative, expected in artifacts.items():
        path = (layout.root / relative).resolve()
        try:
            path.relative_to(layout.root.resolve())
        except ValueError:
            missing.append(f"manifest:path escapes runtime root: {relative}")
            continue
        actual = _sha256_file(path) if path.is_file() else ""
        verified_hashes[str(relative)] = actual
        if actual != expected:
            missing.append(f"hash:{relative}")

    source = manifest.get("source", {}) if isinstance(manifest, dict) else {}
    runtime_packages = dict(source.get("runtime_packages", {})) if isinstance(source, dict) else {}
    return RuntimeInfo(
        platform=platform.system(),
        machine=platform.machine(),
        python_version=platform.python_version(),
        python_executable=sys.executable,
        runtime_root=str(layout.root),
        mlt_dir=str(layout.mlt_dir),
        runtime_bin_dir=str(layout.bin_dir),
        modules_dir=str(layout.modules_dir),
        data_dir=str(layout.data_dir),
        manifest_path=str(layout.manifest_path),
        binding_path=str(binding_path),
        binding_header_version=binding_header_version,
        runtime_version=runtime_version,
        declared_mlt_version=declared_version,
        versions_aligned=versions_aligned,
        runtime_package_version=str(runtime_packages.get("mingw-w64-ucrt-x86_64-mlt", "unknown")),
        runtime_package_versions=runtime_packages,
        verified_artifact_hashes=verified_hashes,
        service_counts=counts,
        required_services=required,
        missing_requirements=missing,
    )
