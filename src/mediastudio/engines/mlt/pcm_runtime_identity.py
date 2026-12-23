"""Complete file-closure identity for the M2 production PCM worker environment.

This is an input to ``ProductionPCMAuthorizer``, not a security boundary by
itself.  A closure is captured from the actual installed paths and every
subsequent verify re-hashes the same complete file set.  Generated Python
bytecode caches (``__pycache__`` / ``*.pyc`` / ``*.pyo``) are deliberately not
authoritative code and are excluded from the closure.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys

from mediastudio.engines.mlt.runtime import RuntimeLayout


CLOSURE_SCHEMA = "mediastudio.pcm-runtime-closure.v1"


class RuntimeClosureError(RuntimeError):
    """The captured runtime closure cannot be read or no longer matches."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class RuntimeRootSpec:
    label: str
    path: str
    kind: str  # "file" or "tree"

    def to_dict(self) -> dict[str, str]:
        return {"label": self.label, "path": self.path, "kind": self.kind}


@dataclass(frozen=True)
class RuntimeClosure:
    """Immutable complete closure pin; verify() re-reads every listed file."""

    manifest_sha256: str
    file_count: int
    total_bytes: int
    roots: tuple[RuntimeRootSpec, ...]
    runtime_root: str
    python_executable: str
    ffprobe_path: str

    def verify(self) -> None:
        """Rehash the complete closure or raise RuntimeClosureError."""
        digest, count, total = _manifest(self.roots)
        if (digest, count, total) != (self.manifest_sha256, self.file_count, self.total_bytes):
            raise RuntimeClosureError(
                "runtime_identity_changed",
                "the installed PCM runtime closure no longer matches its captured identity",
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": CLOSURE_SCHEMA, "manifest_sha256": self.manifest_sha256,
            "file_count": self.file_count, "total_bytes": self.total_bytes,
            "roots": [r.to_dict() for r in self.roots], "runtime_root": self.runtime_root,
            "python_executable": self.python_executable, "ffprobe_path": self.ffprobe_path,
        }


def _is_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse and (getattr(st, "st_file_attributes", 0) & reparse))


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as stream:
            while True:
                block = stream.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
                size += len(block)
    except OSError as exc:
        raise RuntimeClosureError("runtime_file_unreadable", f"cannot read {path}: {exc}") from exc
    return digest.hexdigest(), size


def _manifest(roots: tuple[RuntimeRootSpec, ...]) -> tuple[str, int, int]:
    files: list[dict[str, object]] = []
    seen: set[str] = set()
    total = 0
    for root in roots:
        path = Path(root.path)
        if root.kind == "file":
            candidates = [(root.label, "", path)]
        elif root.kind == "tree":
            if not path.is_dir():
                raise RuntimeClosureError("runtime_path_missing", f"closure tree is missing: {path}")
            candidates = []
            for dirpath, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
                dirnames.sort()
                filenames.sort()
                current = Path(dirpath)
                kept: list[str] = []
                for name in dirnames:
                    if name == "__pycache__":
                        continue
                    entry = current / name
                    try:
                        st = entry.lstat()
                    except OSError as exc:
                        raise RuntimeClosureError("runtime_file_unreadable", f"cannot stat {entry}: {exc}") from exc
                    if _is_reparse(st):
                        raise RuntimeClosureError("runtime_symlink_or_reparse", f"link/reparse point is not allowed in closure: {entry}")
                    kept.append(name)
                dirnames[:] = kept
                for name in filenames:
                    if name.endswith((".pyc", ".pyo")):
                        continue
                    entry = current / name
                    rel = entry.relative_to(path).as_posix()
                    candidates.append((root.label, rel, entry))
        else:
            raise RuntimeClosureError("runtime_root_kind_invalid", f"invalid closure root kind: {root.kind!r}")
        for label, rel, entry in candidates:
            try:
                st = entry.lstat()
            except OSError as exc:
                raise RuntimeClosureError("runtime_path_missing", f"closure entry is missing: {entry}: {exc}") from exc
            if _is_reparse(st):
                raise RuntimeClosureError("runtime_symlink_or_reparse", f"link/reparse point is not allowed in closure: {entry}")
            if not stat.S_ISREG(st.st_mode):
                if root.kind == "file":
                    raise RuntimeClosureError("runtime_path_not_file", f"closure file root is not a regular file: {entry}")
                continue
            absolute_key = os.path.normcase(str(entry.resolve(strict=False)))
            if absolute_key in seen:
                continue
            seen.add(absolute_key)
            sha, size = _sha256_file(entry)
            files.append({"root": label, "path": rel, "size": size, "sha256": sha})
            total += size
    files.sort(key=lambda item: (str(item["root"]), str(item["path"])))
    payload = {
        "schema": CLOSURE_SCHEMA,
        "roots": [root.to_dict() for root in roots],
        "files": files,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest(), len(files), total


def capture_runtime_closure(
    *,
    runtime_root: str | os.PathLike[str] | None = None,
    python_executable: str | os.PathLike[str] | None = None,
    python_home: str | os.PathLike[str] | None = None,
    site_packages: str | os.PathLike[str] | None = None,
    source_root: str | os.PathLike[str] | None = None,
    ffprobe_path: str | os.PathLike[str] | None = None,
) -> RuntimeClosure:
    """Capture the complete actual execution-file closure for a production pin.

    Callers normally pass no paths (the default is this process's real Worker
    environment).  The explicit arguments allow tests to pin a small synthetic
    tree while still requiring the real probe binary.
    """
    runtime_path = Path(runtime_root) if runtime_root is not None else RuntimeLayout.default().root
    python_path = Path(python_executable) if python_executable is not None else Path(getattr(sys, "_base_executable", sys.executable))
    home_path = Path(python_home) if python_home is not None else Path(sys.base_prefix)
    site_path = Path(site_packages) if site_packages is not None else Path(sys.prefix) / "Lib" / "site-packages"
    source_path = Path(source_root) if source_root is not None else Path(__file__).resolve().parents[3]
    probe_path = Path(ffprobe_path) if ffprobe_path is not None else Path(shutil.which("ffprobe") or "")
    for label, path in (("mlt runtime", runtime_path), ("python home", home_path),
                        ("site-packages", site_path), ("worker source", source_path)):
        if not path.is_dir():
            raise RuntimeClosureError("runtime_path_missing", f"{label} directory is unavailable: {path}")
    for label, path in (("Python interpreter", python_path), ("ffprobe", probe_path)):
        if not path.is_file():
            raise RuntimeClosureError("runtime_path_missing", f"{label} is unavailable: {path}")
    roots = (
        RuntimeRootSpec("mlt_runtime", str(runtime_path.resolve()), "tree"),
        RuntimeRootSpec("python_home", str(home_path.resolve()), "tree"),
        RuntimeRootSpec("site_packages", str(site_path.resolve()), "tree"),
        RuntimeRootSpec("worker_source", str(source_path.resolve()), "tree"),
        RuntimeRootSpec("python_executable", str(python_path.resolve()), "file"),
        RuntimeRootSpec("ffprobe", str(probe_path.resolve()), "file"),
    )
    digest, count, total = _manifest(roots)
    return RuntimeClosure(
        manifest_sha256=digest, file_count=count, total_bytes=total, roots=roots,
        runtime_root=str(runtime_path.resolve()), python_executable=str(python_path.resolve()),
        ffprobe_path=str(probe_path.resolve()),
    )


__all__ = ["CLOSURE_SCHEMA", "RuntimeClosure", "RuntimeClosureError", "RuntimeRootSpec", "capture_runtime_closure"]
