"""Runtime discovery and isolation for the locally built ``mlt7`` binding.

Phase 0 deliberately keeps MLT out of the default Python environment.  The
official Shotcut ZIP supplies the Windows MLT runtime, while a locally built
SWIG extension lives under ``.runtime/python``.  This module is the only place
that knows how to put those pieces together.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import importlib
import os
from pathlib import Path
import platform
import sys
import threading
from typing import Any


class MltRuntimeUnavailable(RuntimeError):
    """Raised when the Phase 0 MLT runtime cannot be loaded or initialised."""


@dataclass(frozen=True)
class RuntimeLayout:
    """Filesystem layout of the untracked local runtime."""

    root: Path

    @classmethod
    def default(cls) -> "RuntimeLayout":
        override = os.environ.get("MEDIASTUDIO_RUNTIME_DIR")
        if override:
            return cls(Path(override).expanduser().resolve())
        return cls(Path(__file__).resolve().parents[4] / ".runtime")

    @property
    def shotcut_dir(self) -> Path:
        return self.root / "Shotcut"

    @property
    def modules_dir(self) -> Path:
        return self.root / "mlt-modules"

    @property
    def python_dir(self) -> Path:
        return self.root / "python"

    @property
    def data_dir(self) -> Path:
        return self.shotcut_dir / "share" / "mlt"

    def missing_paths(self) -> list[str]:
        required = [
            self.shotcut_dir / "libmlt-7.dll",
            self.shotcut_dir / "melt.exe",
            self.shotcut_dir / "share" / "mlt" / "plus" / "transition_affine.yml",
            self.modules_dir / "libmltcore.dll",
            self.modules_dir / "libmltavformat.dll",
            self.modules_dir / "libmltplus.dll",
            self.python_dir / "mlt7.py",
            self.python_dir / "_mlt7.pyd",
        ]
        return [str(path) for path in required if not path.exists()]


@dataclass(frozen=True)
class RuntimeInfo:
    """Evidence collected from the loaded native runtime."""

    platform: str
    machine: str
    python_version: str
    python_executable: str
    runtime_root: str
    shotcut_dir: str
    modules_dir: str
    data_dir: str
    binding_path: str
    binding_header_version: str
    runtime_version: str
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
    "filters": ("brightness",),
    "consumers": ("avformat",),
}


def _runtime_hint() -> str:
    return (
        "本地 MLT 运行时未就绪。请在项目根目录运行 "
        "`.\\.venv\\Scripts\\python.exe scripts\\build_mlt7.py`，"
        "或查看 docs/environment.md 的手工复现步骤。"
    )


def prepare_environment(layout: RuntimeLayout | None = None) -> RuntimeLayout:
    """Configure DLL search and MLT data paths without importing ``mlt7``.

    The Qt-backed MLT modules are intentionally not part of ``mlt-modules``.
    Shotcut embeds Qt 6.12.0 while PySide6 6.12.1 supplies the GUI's Qt; keeping
    the Qt plugin out of this process avoids mixing two Qt runtime copies.
    ``mlt.core`` and ``mlt.plus`` provide the CPU affine compositor used here.
    """

    layout = layout or RuntimeLayout.default()
    missing = layout.missing_paths()
    if missing:
        raise MltRuntimeUnavailable(
            _runtime_hint() + "\n缺少: " + "; ".join(missing)
        )

    with _LOCK:
        shotcut = str(layout.shotcut_dir)
        if hasattr(os, "add_dll_directory") and shotcut not in _CONFIGURED_DLL_DIRS:
            # Keep the cookie alive; closing it removes the DLL directory.
            _DLL_DIRECTORY_HANDLES.append(os.add_dll_directory(shotcut))
            _CONFIGURED_DLL_DIRS.add(shotcut)

        path_parts = os.environ.get("PATH", "").split(os.pathsep)
        if not path_parts or path_parts[0].casefold() != shotcut.casefold():
            os.environ["PATH"] = shotcut + os.pathsep + os.environ.get("PATH", "")

        os.environ["MLT_DATA"] = str(layout.data_dir)
        os.environ["MLT_PROFILES_PATH"] = str(layout.data_dir / "profiles")
        os.environ["MLT_PRESETS_PATH"] = str(layout.data_dir / "presets")
        os.environ["MLT_REPOSITORY"] = str(layout.modules_dir)
        # MLT is chatty on Windows; keep test output deterministic and useful.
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
        return mlt, _REPOSITORY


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
    """Load the runtime and build a serialisable, evidence-oriented report."""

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
    return RuntimeInfo(
        platform=platform.system(),
        machine=platform.machine(),
        python_version=platform.python_version(),
        python_executable=sys.executable,
        runtime_root=str(layout.root),
        shotcut_dir=str(layout.shotcut_dir),
        modules_dir=str(layout.modules_dir),
        data_dir=str(layout.data_dir),
        binding_path=str(binding_path),
        binding_header_version=str(getattr(mlt, "LIBMLT_VERSION", "unknown")),
        runtime_version=runtime_version,
        service_counts=counts,
        required_services=required,
        missing_requirements=missing,
    )
