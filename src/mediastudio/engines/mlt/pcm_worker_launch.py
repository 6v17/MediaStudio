"""Production PCM Worker launch contract bound to a standalone deployment root.

The contract is derived from a RuntimeClosure, not from the host's Python,
PYTHONPATH or PATH.  Worker and bound ffplay paths are layout-checked under
one deployment root; lease directories are writable data directories only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import tempfile

from mediastudio.engines.mlt.pcm_runtime_identity import (
    RuntimeClosure,
    RuntimeClosureError,
    RuntimeRootSpec,
    bound_ffplay_path,
)
from mediastudio.engines.mlt.runtime import RuntimeLayout


class PCMWorkerLaunchError(RuntimeError):
    """The closure is not a complete standalone deployment launch contract."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _same_path(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    return _norm(left) == _norm(right)


def _is_within(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    child = _norm(path)
    parent = _norm(root)
    return child == parent or child.startswith(parent + os.sep)


def _has_root(closure: RuntimeClosure, path: Path, kind: str) -> bool:
    for root in closure.roots:
        if root.kind != kind:
            continue
        try:
            if _same_path(root.path, path):
                return True
        except OSError:
            continue
    return False


_LAUNCH_ISSUER = object()


@dataclass(frozen=True, init=False)
class PCMWorkerLaunch:
    """One canonical standalone deployment launch plan.

    The layout is deliberately narrow: ``python/python.exe``,
    ``runtime/``, ``bin/ffprobe.exe`` and ``bin/ffplay.exe`` under one root.
    The worker is isolated and installed-package-only; the lease is passed as
    an absolute data path and never becomes the working directory.
    """

    deployment_root: Path
    python_executable: Path
    runtime_root: Path
    ffplay_path: Path
    ffprobe_path: Path
    _source_closure: RuntimeClosure = field(repr=False, compare=False)
    _issuer: object = field(repr=False, compare=False)

    def __init__(self, *args, **kwargs) -> None:
        raise TypeError(
            "PCMWorkerLaunch is closure-issued; use PCMWorkerLaunch.from_runtime_closure(closure)")

    @staticmethod
    def _validate_layout(deployment_root, python_executable, runtime_root,
                         ffplay_path, ffprobe_path) -> tuple[Path, Path, Path, Path, Path]:
        root = Path(deployment_root).resolve()
        python_exe = Path(python_executable).resolve()
        runtime = Path(runtime_root).resolve()
        ffplay = Path(ffplay_path).resolve()
        ffprobe = Path(ffprobe_path).resolve()
        expected_python = root / "python" / "python.exe"
        expected_runtime = root / "runtime"
        expected_ffplay = root / "bin" / "ffplay.exe"
        expected_ffprobe = root / "bin" / "ffprobe.exe"
        if not _same_path(python_exe, expected_python):
            raise PCMWorkerLaunchError(
                "python_not_in_deployment_root",
                f"standalone Worker python must be {expected_python}, got {python_exe}")
        if not _same_path(runtime, expected_runtime):
            raise PCMWorkerLaunchError(
                "runtime_not_in_deployment_root",
                f"runtime must be {expected_runtime}, got {runtime}")
        if not _same_path(ffplay, expected_ffplay):
            raise PCMWorkerLaunchError(
                "ffplay_not_in_deployment_root",
                f"bound ffplay must be {expected_ffplay}, got {ffplay}")
        if not _same_path(ffprobe, expected_ffprobe):
            raise PCMWorkerLaunchError(
                "ffprobe_not_in_deployment_root",
                f"bound ffprobe must be {expected_ffprobe}, got {ffprobe}")
        if not python_exe.is_file():
            raise PCMWorkerLaunchError("python_missing", f"standalone Python is missing: {python_exe}")
        if not runtime.is_dir():
            raise PCMWorkerLaunchError("runtime_missing", f"standalone runtime is missing: {runtime}")
        if not ffplay.is_file():
            raise PCMWorkerLaunchError("ffplay_missing", f"bound ffplay is missing: {ffplay}")
        if not ffprobe.is_file():
            raise PCMWorkerLaunchError("ffprobe_missing", f"bound ffprobe is missing: {ffprobe}")
        site_packages = root / "python" / "Lib" / "site-packages" / "mediastudio"
        if not site_packages.is_dir():
            raise PCMWorkerLaunchError(
                "packaged_mediastudio_missing",
                f"packaged mediastudio package is not installed under the standalone runtime: {site_packages}")
        return root, python_exe, runtime, ffplay, ffprobe

    def _assert_issued(self) -> None:
        if (getattr(self, "_issuer", None) is not _LAUNCH_ISSUER
                or not isinstance(getattr(self, "_source_closure", None), RuntimeClosure)):
            raise PCMWorkerLaunchError(
                "launch_not_issued",
                "PCMWorkerLaunch was not issued by the verified closure factory")

    @classmethod
    def from_runtime_closure(cls, closure: RuntimeClosure) -> "PCMWorkerLaunch":
        """Derive the launch plan only from a closure over the same root."""
        if not isinstance(closure, RuntimeClosure):
            raise TypeError("closure must be a RuntimeClosure")
        try:
            runtime_root = Path(closure.runtime_root).resolve()
            root = runtime_root.parent
            bound_ffplay = bound_ffplay_path(closure)
        except (OSError, RuntimeClosureError) as exc:
            raise PCMWorkerLaunchError("ffplay_not_bound", str(exc)) from exc
        expected_ffplay = root / "bin" / "ffplay.exe"
        if not _same_path(bound_ffplay, expected_ffplay):
            raise PCMWorkerLaunchError(
                "ffplay_not_in_deployment_root",
                f"the closure's bound ffplay is not the deployment-root ffplay: {bound_ffplay}")
        if not _same_path(closure.python_executable, root / "python" / "python.exe"):
            raise PCMWorkerLaunchError(
                "python_not_in_deployment_root",
                f"the closure's Python is not the deployment-root python.exe: {closure.python_executable}")
        if not _same_path(closure.ffprobe_path, root / "bin" / "ffprobe.exe"):
            raise PCMWorkerLaunchError(
                "ffprobe_not_in_deployment_root",
                f"the closure's ffprobe is not the deployment-root ffprobe: {closure.ffprobe_path}")
        try:
            for item in closure.roots:
                if not _is_within(item.path, root):
                    raise PCMWorkerLaunchError(
                        "closure_root_outside_deployment_root",
                        f"closure root is outside the standalone deployment root: {item.path}")
        except OSError as exc:
            raise PCMWorkerLaunchError("closure_root_invalid", str(exc)) from exc
        required = (
            (root / "python", "tree"),
            (root / "runtime", "tree"),
            (expected_ffplay, "file"),
            (root / "bin" / "ffprobe.exe", "file"),
        )
        for path, kind in required:
            if not _has_root(closure, path, kind):
                raise PCMWorkerLaunchError(
                    "closure_not_standalone_complete",
                    f"closure does not include the required standalone {kind} root: {path}")
        root, python_exe, runtime, ffplay, ffprobe = cls._validate_layout(
            root, closure.python_executable, closure.runtime_root,
            bound_ffplay, closure.ffprobe_path,
        )
        try:
            closure.verify()
        except RuntimeClosureError as exc:
            raise PCMWorkerLaunchError(exc.code, str(exc)) from exc
        issued = object.__new__(cls)
        for name, value in (
            ("deployment_root", root), ("python_executable", python_exe),
            ("runtime_root", runtime), ("ffplay_path", ffplay),
            ("ffprobe_path", ffprobe), ("_source_closure", closure),
            ("_issuer", _LAUNCH_ISSUER),
        ):
            object.__setattr__(issued, name, value)
        return issued

    @property
    def closure_manifest_sha256(self) -> str:
        self._assert_issued()
        return self._source_closure.manifest_sha256

    def verify_current(self) -> None:
        """Rehash the issuing closure immediately before a launch."""
        self._assert_issued()
        try:
            self._source_closure.verify()
        except RuntimeClosureError as exc:
            raise PCMWorkerLaunchError(exc.code, str(exc)) from exc

    @property
    def worker_cwd(self) -> str:
        self._assert_issued()
        return str(self.deployment_root)

    def worker_command(self, lease: str | os.PathLike[str]) -> list[str]:
        self._assert_issued()
        lease_path = Path(lease)
        if not lease_path.is_absolute():
            raise PCMWorkerLaunchError(
                "lease_not_absolute",
                "the PCM Worker lease must be passed as an absolute path argument")
        return [
            str(self.python_executable), "-I", "-B", "-u", "-m",
            "mediastudio.engines.mlt.pcm_stream_worker", "--lease", str(lease_path),
        ]

    def _base_environment(self) -> dict[str, str]:
        self._assert_issued()
        system_root_value = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
        if not system_root_value:
            raise PCMWorkerLaunchError("system_root_unavailable", "Windows SystemRoot is unavailable")
        system_root = Path(system_root_value).resolve()
        if not system_root.is_dir():
            raise PCMWorkerLaunchError("system_root_unavailable", f"Windows SystemRoot is not a directory: {system_root}")
        system_drive = os.path.splitdrive(str(system_root))[0] or "C:"
        runtime_bin = RuntimeLayout(self.runtime_root).bin_dir
        path_value = os.pathsep.join((
            str(self.deployment_root / "bin"),
            str(runtime_bin),
            str(system_root / "System32"),
        ))
        return {
            "SystemRoot": str(system_root),
            "WINDIR": str(system_root),
            "SystemDrive": system_drive,
            "COMSPEC": str(system_root / "System32" / "cmd.exe"),
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "Path": path_value,
            "MEDIASTUDIO_RUNTIME_DIR": str(self.runtime_root),
        }

    def worker_environment(self, lease: str | os.PathLike[str]) -> dict[str, str]:
        """Explicit minimal Worker environment; no ambient Python or PATH."""
        lease_path = Path(lease)
        if not lease_path.is_absolute():
            raise PCMWorkerLaunchError(
                "lease_not_absolute",
                "the PCM Worker lease must be an absolute path argument")
        env = self._base_environment()
        temp = str(lease_path)
        env.update({"TEMP": temp, "TMP": temp, "TMPDIR": temp})
        return env

    def ffplay_environment(self) -> dict[str, str]:
        """Explicit minimal ffplay environment (bound exe, no host PATH/Python)."""
        env = self._base_environment()
        temp = str(Path(tempfile.gettempdir()).resolve())
        env.update({"TEMP": temp, "TMP": temp, "TMPDIR": temp})
        return env


def capture_standalone_runtime_closure(deployment_root: str | os.PathLike[str]) -> RuntimeClosure:
    """Capture the complete standalone runtime closure under one deployment root."""
    from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeClosure, RuntimeRootSpec, _manifest
    from mediastudio.engines.mlt.pcm_runtime_eligibility import (
        RuntimeEligibilityError, assess_deployment_eligibility,
        assess_runtime_closure_eligibility, lexical_windows_absolute,
    )

    try:
        lexical = lexical_windows_absolute(deployment_root)
    except RuntimeEligibilityError as exc:
        raise PCMWorkerLaunchError(exc.code, str(exc)) from exc
    root_decision = assess_deployment_eligibility(deployment_root)
    if not root_decision.ok:
        raise PCMWorkerLaunchError(root_decision.code or "runtime_deployment_path_not_supported",
                                   root_decision.message)
    root = Path(lexical.absolute)
    python_dir = root / "python"
    python_exe = python_dir / "python.exe"
    runtime = root / "runtime"
    ffprobe = root / "bin" / "ffprobe.exe"
    ffplay = root / "bin" / "ffplay.exe"
    for label, path, want_dir in (
        ("python_runtime", python_dir, True),
        ("mlt_runtime", runtime, True),
        ("python_executable", python_exe, False),
        ("ffprobe", ffprobe, False),
        ("ffplay", ffplay, False),
    ):
        if (want_dir and not path.is_dir()) or (not want_dir and not path.is_file()):
            kind = "directory" if want_dir else "file"
            raise PCMWorkerLaunchError("runtime_path_missing", f"standalone {label} {kind} is unavailable: {path}")
    roots = (
        RuntimeRootSpec("python_runtime", str(python_dir), "tree"),
        RuntimeRootSpec("mlt_runtime", str(runtime), "tree"),
        RuntimeRootSpec("ffprobe", str(ffprobe), "file"),
        RuntimeRootSpec("ffplay", str(ffplay), "file"),
    )
    provisional = RuntimeClosure(
        manifest_sha256="", file_count=0, total_bytes=0, roots=roots,
        runtime_root=str(runtime), python_executable=str(python_exe),
        ffprobe_path=str(ffprobe), ffplay_path=str(ffplay),
        deployment_root=lexical.absolute,
    )
    closure_decision = assess_runtime_closure_eligibility(provisional)
    if not closure_decision.ok:
        raise PCMWorkerLaunchError(closure_decision.code or "runtime_deployment_path_not_supported",
                                   closure_decision.message)
    digest, count, total = _manifest(roots)
    closure = RuntimeClosure(
        manifest_sha256=digest, file_count=count, total_bytes=total, roots=roots,
        runtime_root=str(runtime), python_executable=str(python_exe),
        ffprobe_path=str(ffprobe), ffplay_path=str(ffplay),
        deployment_root=lexical.absolute,
    )
    # Validate the derived contract before returning a closure that callers
    # may treat as a production pin.
    PCMWorkerLaunch.from_runtime_closure(closure)
    return closure


__all__ = [
    "PCMWorkerLaunch", "PCMWorkerLaunchError", "capture_standalone_runtime_closure",
]
