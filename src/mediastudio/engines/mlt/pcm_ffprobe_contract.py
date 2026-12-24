"""Explicit minimal launch contract for the PCM Authorizer's bound ffprobe.

This is deliberately narrower than the Worker environment: ffprobe is a
single metadata-probing console executable and needs no Python, MLT runtime,
installation ``bin`` PATH entries, TEMP, user profile, Qt or PYTHON* ambient
state.  It runs from its own read-only executable directory with only the
Windows system root variables and System32 on PATH.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from types import MappingProxyType
from typing import Mapping

from mediastudio.engines.mlt.pcm_runtime_identity import (
    RuntimeClosure, RuntimeClosureError, bound_ffprobe_path,
)


class FFProbeLaunchError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class FFProbeLaunch:
    executable: str
    cwd: str
    env: Mapping[str, str]

    @classmethod
    def from_executable(cls, executable: str | os.PathLike[str]) -> "FFProbeLaunch":
        path = Path(executable).expanduser().resolve()
        if not path.is_file():
            raise FFProbeLaunchError("ffprobe_missing", f"bound ffprobe is not a file: {path}")
        system_root_value = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
        if not system_root_value:
            raise FFProbeLaunchError("system_root_unavailable", "Windows SystemRoot is unavailable for ffprobe")
        system_root = Path(system_root_value).resolve()
        system32 = system_root / "System32"
        if not system32.is_dir():
            raise FFProbeLaunchError("system32_unavailable", f"Windows System32 directory is unavailable: {system32}")
        drive = os.path.splitdrive(str(system_root))[0] or "C:"
        return cls(
            executable=str(path), cwd=str(path.parent),
            env=MappingProxyType({
                "SystemRoot": str(system_root), "WINDIR": str(system_root),
                "SystemDrive": drive, "Path": str(system32),
            }),
        )

    @classmethod
    def from_closure(cls, closure: RuntimeClosure) -> "FFProbeLaunch":
        try:
            executable = bound_ffprobe_path(closure)
        except RuntimeClosureError as exc:
            raise FFProbeLaunchError(exc.code, str(exc)) from exc
        return cls.from_executable(executable)

    def command(self, media_path: str | os.PathLike[str]) -> list[str]:
        return [
            self.executable, "-v", "error", "-show_streams", "-show_format",
            "-of", "json", str(media_path),
        ]

    def run(self, media_path: str | os.PathLike[str], *, timeout: float = 30.0,
            check: bool = False) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.command(media_path), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=check, timeout=timeout, cwd=self.cwd, env=dict(self.env),
        )


__all__ = ["FFProbeLaunch", "FFProbeLaunchError"]
