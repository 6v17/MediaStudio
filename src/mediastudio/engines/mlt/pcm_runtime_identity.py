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
from mediastudio.engines.mlt.pcm_runtime_permissions import (
    AccessState, DeploymentPermissionModel, DirectoryComponent,
    RightObservation, evaluate_runtime_deployment,
    FILE_MUTATION_RIGHTS, DIR_MUTATION_RIGHTS, PARENT_CREATE_RIGHTS,
)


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
    deployment_root: str = ""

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
            "ffplay_path": self.ffplay_path, "deployment_root": self.deployment_root,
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
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok, "checked_files": self.checked_files, "checked_dirs": self.checked_dirs,
            "violations": [v.to_dict() for v in self.violations],
            "notes": list(self.notes),
        }


_RIGHT_BITS = {
    "add_file": 0x00000002, "add_subdirectory": 0x00000004,
    "file_write_data": 0x00000002, "file_append_data": 0x00000004,
    "write_extended_attributes": 0x00000010, "file_write_extended_attributes": 0x00000010,
    "write_attributes": 0x00000100, "file_write_attributes": 0x00000100,
    "delete_child": 0x00000040, "delete": 0x00010000,
    "write_dac": 0x00040000, "write_owner": 0x00080000,
}


def check_runtime_deployment_readonly_for_current_user(closure: RuntimeClosure) -> RuntimeDeploymentCheck:
    """Collect Windows effective rights and apply the pure path policy.

    No write is performed.  Closure contents and execution-container
    directories are checked for all mutating rights.  Ancestors above those
    containers are checked only for actual path-replacement capabilities:
    component DELETE, parent DELETE_CHILD, and strict WRITE_DAC/WRITE_OWNER.
    Create/write-attribute rights on far ancestors are not by themselves a
    path-replacement capability.  Drive-root self-DELETE is not an
    authorization input (Win32 cannot normally delete/rename a volume root);
    its sharing-conflict observation is recorded in ``notes``.
    """
    if os.name != "nt":
        return RuntimeDeploymentCheck(
            False, 0, 0, (RuntimeDeploymentViolation("<platform>", "not_windows"),),
            ("permission policy: g52.4.2-windows-path-components-v1",))
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                               ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    invalid = ctypes.c_void_p(-1).value
    files: set[str] = set()
    tree_dirs: set[str] = set()
    observations: dict[str, dict[str, RightObservation]] = {}

    def add_tree(path: Path) -> None:
        if not path.is_dir():
            raise RuntimeClosureError("runtime_path_missing", f"closure root is no longer a directory: {path}")
        tree_dirs.add(os.path.normcase(str(path)))
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            tree_dirs.add(os.path.normcase(dirpath))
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

    # Execution containers are direct parents of roots (deployment root, bin/,
    # etc).  They can host untracked DLLs/entries or are the Worker cwd, so
    # they keep the strict "no mutating right" policy.
    containers: set[str] = set()
    for root in closure.roots:
        parent = os.path.normcase(str(Path(root.path).parent))
        if parent not in tree_dirs:
            containers.add(parent)

    ancestors: set[str] = set()
    for root in closure.roots:
        for ancestor in Path(root.path).parents:
            key = os.path.normcase(str(ancestor))
            if key not in tree_dirs and key not in containers:
                ancestors.add(key)

    def probe(path: str, right: str, is_dir: bool) -> None:
        path_obs = observations.setdefault(path, {})
        if right in path_obs:
            return
        handle = k32.CreateFileW(path, _RIGHT_BITS[right], 0x7, None, 3, 0x02000000 if is_dir else 0x80, None)
        if handle in (None, 0, invalid):
            error = ctypes.get_last_error()
            if error == 5:  # ERROR_ACCESS_DENIED
                path_obs[right] = RightObservation(AccessState.DENIED)
            else:
                # Unknown is fail-closed where the right is authorization-relevant.
                path_obs[right] = RightObservation(AccessState.UNKNOWN, error)
            return
        k32.CloseHandle(handle)
        path_obs[right] = RightObservation(AccessState.ALLOWED)

    checked_files = 0
    for path in sorted(files):
        checked_files += 1
        for right in FILE_MUTATION_RIGHTS:
            probe(path, right, False)
    for path in sorted(tree_dirs | containers):
        for right in DIR_MUTATION_RIGHTS:
            probe(path, right, True)

    components: list[DirectoryComponent] = []
    for path in sorted(ancestors):
        parent_path = Path(path).parent
        parent_key = os.path.normcase(str(parent_path))
        parent = None if parent_key == path else parent_key
        components.append(DirectoryComponent(path=path, parent=parent))
        for right in ("write_dac", "write_owner", "delete_child", "delete"):
            probe(path, right, True)
        for right in PARENT_CREATE_RIGHTS:
            probe(path, right, True)

    model = DeploymentPermissionModel(
        closure_files=tuple(sorted(files)),
        closure_dirs=tuple(sorted(tree_dirs)),
        execution_container_dirs=tuple(sorted(containers)),
        ancestor_directories=tuple(components),
    )
    decision = evaluate_runtime_deployment(model, observations)
    checked_dirs = len(tree_dirs | containers | ancestors)
    return RuntimeDeploymentCheck(
        ok=decision.ok,
        checked_files=checked_files,
        checked_dirs=checked_dirs,
        violations=tuple(RuntimeDeploymentViolation(v.path, v.right) for v in decision.violations),
        notes=(
            "permission policy: g52.4.2-windows-path-components-v1",
            f"execution_containers={len(containers)} ancestor_components={len(ancestors)} "
            f"rename_replace_risks={len(decision.rename_replace_risks)}",
            *decision.notes,
        ),
    )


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
    deployment_root: str | os.PathLike[str] | None = None,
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
        deployment_root=str(deployment_root) if deployment_root is not None else "",
    )


__all__ = [
    "CLOSURE_SCHEMA", "RuntimeClosure", "RuntimeClosureError", "RuntimeDeploymentCheck",
    "RuntimeDeploymentViolation", "RuntimeRootSpec", "bound_ffplay_path", "bound_ffprobe_path", "capture_runtime_closure",
    "check_runtime_deployment_readonly_for_current_user",
]
