"""Complete file-closure identity for the M2 production PCM worker environment.

This is an input to ``ProductionPCMAuthorizer``, not a security boundary by
itself.  A closure is captured from the actual installed paths and every
subsequent verify re-hashes the same complete file set.  Generated Python
bytecode caches (``__pycache__`` / ``*.pyc`` / ``*.pyo``) are deliberately not
authoritative code and are excluded from the closure.
"""
from __future__ import annotations

from dataclasses import dataclass
import ctypes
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
    ffplay_path: str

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
            "ffplay_path": self.ffplay_path,
        }


@dataclass(frozen=True)
class RuntimeDeploymentViolation:
    path: str
    right: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "right": self.right}


@dataclass(frozen=True)
class RuntimeDeploymentCheck:
    """Effective-rights result for the current process token (no write performed)."""

    ok: bool
    checked_files: int
    checked_dirs: int
    violations: tuple[RuntimeDeploymentViolation, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok, "checked_files": self.checked_files, "checked_dirs": self.checked_dirs,
            "violations": [v.to_dict() for v in self.violations],
        }


_FILE_PROBE_RIGHTS = (
    ("file_write_data", 0x00000002), ("file_append_data", 0x00000004),
    ("file_write_extended_attributes", 0x00000010), ("file_write_attributes", 0x00000100),
    ("delete", 0x00010000), ("write_dac", 0x00040000), ("write_owner", 0x00080000),
)
_DIR_PROBE_RIGHTS = (
    ("add_file", 0x00000002), ("add_subdirectory", 0x00000004),
    ("write_extended_attributes", 0x00000010), ("write_attributes", 0x00000100),
    ("delete_child", 0x00000040), ("delete", 0x00010000),
    ("write_dac", 0x00040000), ("write_owner", 0x00080000),
)


def check_runtime_deployment_readonly_for_current_user(closure: RuntimeClosure) -> RuntimeDeploymentCheck:
    """Ask Windows whether this process's token can mutate any closure file/dir.

    This is an effective-access probe using ``CreateFileW`` with each specific
    mutating right; no file content or ACL is changed.  Ancestors of closure
    roots are also checked so rename/replace through a writable parent is a
    violation.  Permission errors other than access-denied are treated as
    violations (unknown access is not accepted as read-only).
    """
    if os.name != "nt":
        return RuntimeDeploymentCheck(False, 0, 0, (RuntimeDeploymentViolation("<platform>", "not_windows"),))
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                               ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    invalid = ctypes.c_void_p(-1).value
    violations: list[RuntimeDeploymentViolation] = []
    files: set[str] = set()
    dirs: set[str] = set()

    def add_tree(path: Path) -> None:
        if not path.is_dir():
            raise RuntimeClosureError("runtime_path_missing", f"closure root is no longer a directory: {path}")
        dirs.add(os.path.normcase(str(path)))
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            dirs.add(os.path.normcase(dirpath))
            for name in filenames:
                if name.endswith((".pyc", ".pyo")):
                    continue
                files.add(os.path.normcase(os.path.join(dirpath, name)))

    for root in closure.roots:
        path = Path(root.path)
        if root.kind == "tree":
            add_tree(path)
        elif root.kind == "file":
            if not path.is_file():
                raise RuntimeClosureError("runtime_path_missing", f"closure file root is missing: {path}")
            files.add(os.path.normcase(str(path)))
        else:
            raise RuntimeClosureError("runtime_root_kind_invalid", f"invalid closure root kind: {root.kind!r}")
        # A writable ancestor lets an ordinary process replace/rename the root.
        for ancestor in path.parents:
            dirs.add(os.path.normcase(str(ancestor)))
            if ancestor == ancestor.parent:
                break

    def granted(path: str, right: int, is_dir: bool) -> bool:
        handle = k32.CreateFileW(path, right, 0x7, None, 3, 0x02000000 if is_dir else 0x80, None)
        if handle in (None, 0, invalid):
            error = ctypes.get_last_error()
            if error == 5:  # ERROR_ACCESS_DENIED
                return False
            # Fail closed: a sharing/lock/other error does not prove read-only.
            violations.append(RuntimeDeploymentViolation(path, f"cannot_confirm:{right:#x}:error={error}"))
            return False
        k32.CloseHandle(handle)
        return True

    checked_files = 0
    checked_dirs = 0
    # Files first; stop collecting duplicate reports after a clear violation set
    # would be huge, but still record at least one issue per right class.
    for path in sorted(files):
        checked_files += 1
        for name, right in _FILE_PROBE_RIGHTS:
            if granted(path, right, False):
                violations.append(RuntimeDeploymentViolation(path, name))
                if len(violations) >= 100:
                    return RuntimeDeploymentCheck(False, checked_files, checked_dirs, tuple(violations))
    for path in sorted(dirs):
        checked_dirs += 1
        for name, right in _DIR_PROBE_RIGHTS:
            if granted(path, right, True):
                violations.append(RuntimeDeploymentViolation(path, name))
                if len(violations) >= 100:
                    return RuntimeDeploymentCheck(False, checked_files, checked_dirs, tuple(violations))
    return RuntimeDeploymentCheck(not violations, checked_files, checked_dirs, tuple(violations))


def bound_ffplay_path(closure: RuntimeClosure) -> str:
    """Return the ffplay file bound into this closure, or raise ffplay_not_bound."""
    declared = getattr(closure, "ffplay_path", "")
    if not isinstance(declared, str) or not declared:
        raise RuntimeClosureError("ffplay_not_bound", "the runtime closure does not bind an executed ffplay path")
    resolved = str(Path(declared).resolve())
    for root in closure.roots:
        if root.kind != "file":
            continue
        try:
            root_path = str(Path(root.path).resolve())
        except OSError:
            continue
        if os.path.normcase(root_path) == os.path.normcase(resolved):
            return resolved
    raise RuntimeClosureError("ffplay_not_bound", "ffplay_path is not a file root of this runtime closure")


def bound_ffprobe_path(closure: RuntimeClosure) -> str:
    """Return the ffprobe file root bound into this closure, never PATH."""
    declared = getattr(closure, "ffprobe_path", "")
    if not isinstance(declared, str) or not declared:
        raise RuntimeClosureError("ffprobe_not_bound", "the runtime closure does not bind an executed ffprobe path")
    resolved = str(Path(declared).resolve())
    for root in closure.roots:
        if root.kind != "file":
            continue
        try:
            root_path = str(Path(root.path).resolve())
        except OSError:
            continue
        if os.path.normcase(root_path) == os.path.normcase(resolved):
            return resolved
    raise RuntimeClosureError("ffprobe_not_bound", "ffprobe_path is not a file root of this runtime closure")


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
    ffplay_path: str | os.PathLike[str] | None = None,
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
    play_path = Path(ffplay_path) if ffplay_path is not None else Path(shutil.which("ffplay") or "")
    for label, path in (("mlt runtime", runtime_path), ("python home", home_path),
                        ("site-packages", site_path), ("worker source", source_path)):
        if not path.is_dir():
            raise RuntimeClosureError("runtime_path_missing", f"{label} directory is unavailable: {path}")
    for label, path in (("Python interpreter", python_path), ("ffprobe", probe_path), ("ffplay", play_path)):
        if not path.is_file():
            raise RuntimeClosureError("runtime_path_missing", f"{label} is unavailable: {path}")
    roots = (
        RuntimeRootSpec("mlt_runtime", str(runtime_path.resolve()), "tree"),
        RuntimeRootSpec("python_home", str(home_path.resolve()), "tree"),
        RuntimeRootSpec("site_packages", str(site_path.resolve()), "tree"),
        RuntimeRootSpec("worker_source", str(source_path.resolve()), "tree"),
        RuntimeRootSpec("python_executable", str(python_path.resolve()), "file"),
        RuntimeRootSpec("ffprobe", str(probe_path.resolve()), "file"),
        RuntimeRootSpec("ffplay", str(play_path.resolve()), "file"),
    )
    digest, count, total = _manifest(roots)
    return RuntimeClosure(
        manifest_sha256=digest, file_count=count, total_bytes=total, roots=roots,
        runtime_root=str(runtime_path.resolve()), python_executable=str(python_path.resolve()),
        ffprobe_path=str(probe_path.resolve()), ffplay_path=str(play_path.resolve()),
    )


__all__ = [
    "CLOSURE_SCHEMA", "RuntimeClosure", "RuntimeClosureError", "RuntimeDeploymentCheck",
    "RuntimeDeploymentViolation", "RuntimeRootSpec", "bound_ffplay_path", "bound_ffprobe_path", "capture_runtime_closure",
    "check_runtime_deployment_readonly_for_current_user",
]
