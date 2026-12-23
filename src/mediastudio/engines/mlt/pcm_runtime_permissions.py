"""Pure Windows path-permission semantics for the deployed PCM runtime.

This module contains no filesystem or Win32 calls.  The Windows collector in
``pcm_runtime_identity`` supplies observations; all authorization decisions
are made here so the semantics can be unit-tested independently.

The protected path model has four roles:
  * closure files/directories: contents of the captured runtime closure;
  * execution container directories: direct parents of closure roots (for
    example the deployment root and the ffplay/ffprobe ``bin`` directory);
  * ancestor directory components: directories above the execution containers;
  * volume roots (the top ancestor whose parent is itself).
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import ntpath
from typing import Mapping


class AccessState(str, Enum):
    ALLOWED = "allowed"
    DENIED = "denied"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class RightObservation:
    state: AccessState
    error: int | None = None


@dataclass(frozen=True)
class DirectoryComponent:
    """An ancestor directory above the execution containers.

    ``parent`` is None only for a volume root (``C:\\`` or a share root).
    """

    path: str
    parent: str | None


@dataclass(frozen=True)
class DeploymentPermissionModel:
    closure_files: tuple[str, ...]
    closure_dirs: tuple[str, ...]
    execution_container_dirs: tuple[str, ...]
    ancestor_directories: tuple[DirectoryComponent, ...]


@dataclass(frozen=True)
class PermissionViolation:
    path: str
    right: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "right": self.right}


@dataclass(frozen=True)
class PermissionDecision:
    ok: bool
    violations: tuple[PermissionViolation, ...]
    rename_replace_risks: tuple[PermissionViolation, ...]
    notes: tuple[str, ...]


FILE_MUTATION_RIGHTS = (
    "file_write_data", "file_append_data", "file_write_extended_attributes",
    "file_write_attributes", "delete", "write_dac", "write_owner",
)
DIR_MUTATION_RIGHTS = (
    "add_file", "add_subdirectory", "write_extended_attributes", "write_attributes",
    "delete_child", "delete", "write_dac", "write_owner",
)
PARENT_CREATE_RIGHTS = ("add_file", "add_subdirectory")
ANCESTOR_SENSITIVE_RIGHTS = ("delete_child", "delete", "write_dac", "write_owner")


def _key(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(str(path)))


def _build_observations(
    observations: Mapping[str, Mapping[str, RightObservation]],
) -> dict[str, dict[str, RightObservation]]:
    indexed: dict[str, dict[str, RightObservation]] = {}
    for path, rights in observations.items():
        dest = indexed.setdefault(_key(path), {})
        for right, value in rights.items():
            dest[right] = value
    return indexed


def _get(indexed: dict[str, dict[str, RightObservation]], path: str, right: str) -> RightObservation:
    obs = indexed.get(_key(path), {}).get(right)
    # Missing observations are not permission to proceed.
    return obs if obs is not None else RightObservation(AccessState.UNKNOWN)


def evaluate_runtime_deployment(
    model: DeploymentPermissionModel,
    observations: Mapping[str, Mapping[str, RightObservation]],
) -> PermissionDecision:
    """Decide whether observations permit a read-only deployed runtime.

    Semantics (validated by the G5.2.4.1 Windows probe):
      * closure tree and execution-container mutations are always rejected;
      * an ancestor component's own DELETE is rejected;
      * its parent's DELETE_CHILD is rejected;
      * create rights alone on ancestors outside execution containers are not
        a path-replacement capability;
      * delete authority combined with parent create rights is recorded as a
        rename/replace risk (and delete authority itself is rejected);
      * WRITE_DAC/WRITE_OWNER stay strictly rejected at every directory level;
      * a volume root's own DELETE is not an authorization input (ordinary
        Win32 file APIs cannot delete/rename the volume root). Its
        DELETE_CHILD/WRITE_DAC/WRITE_OWNER remain checked. A sharing conflict on
        that one non-applicable right is recorded, not converted to grant/deny.
    """
    indexed = _build_observations(observations)
    violations: list[PermissionViolation] = []
    risks: list[PermissionViolation] = []
    notes: list[str] = []

    def require_denied(path: str, right: str) -> None:
        obs = _get(indexed, path, right)
        if obs.state is AccessState.ALLOWED:
            violations.append(PermissionViolation(path, right))
        elif obs.state is AccessState.UNKNOWN:
            suffix = f":error={obs.error}" if obs.error is not None else ""
            violations.append(PermissionViolation(path, f"cannot_confirm:{right}{suffix}"))

    for path in model.closure_files:
        for right in FILE_MUTATION_RIGHTS:
            require_denied(path, right)
    for path in model.closure_dirs:
        for right in DIR_MUTATION_RIGHTS:
            require_denied(path, right)
    for path in model.execution_container_dirs:
        for right in DIR_MUTATION_RIGHTS:
            require_denied(path, right)

    for component in model.ancestor_directories:
        path = component.path
        # WRITE_DAC/WRITE_OWNER are strict at every level, including volume
        # roots: changing the ACL can grant any of the other rights later.
        require_denied(path, "write_dac")
        require_denied(path, "write_owner")
        # delete_child is relevant on every ancestor: its child is on the path
        # to a protected runtime root (or is the next ancestor component).
        require_denied(path, "delete_child")
        if component.parent is not None:
            require_denied(path, "delete")
            parent_create = any(
                _get(indexed, component.parent, right).state is AccessState.ALLOWED
                for right in PARENT_CREATE_RIGHTS)
            delete_authority = (
                _get(indexed, path, "delete").state is AccessState.ALLOWED
                or _get(indexed, component.parent, "delete_child").state is AccessState.ALLOWED)
            if delete_authority and parent_create:
                risks.append(PermissionViolation(path, "rename_or_replace"))
        else:
            # Volume-root own DELETE: not applicable to path replacement.
            # Record the observation so a sharing conflict is visible and
            # never interpreted as a grant OR as an access denial.
            root_delete = indexed.get(_key(path), {}).get("delete")
            if root_delete is None:
                notes.append(f"volume_root_self_delete_not_probed:{path}")
            else:
                suffix = f":error={root_delete.error}" if root_delete.error is not None else ""
                notes.append(
                    f"volume_root_self_delete_not_an_authorization_input:{path}:"
                    f"{root_delete.state.value}{suffix}")

    return PermissionDecision(
        ok=not violations,
        violations=tuple(violations),
        rename_replace_risks=tuple(risks),
        notes=tuple(notes),
    )


__all__ = [
    "AccessState", "RightObservation", "DirectoryComponent",
    "DeploymentPermissionModel", "PermissionViolation", "PermissionDecision",
    "FILE_MUTATION_RIGHTS", "DIR_MUTATION_RIGHTS", "PARENT_CREATE_RIGHTS",
    "ANCESTOR_SENSITIVE_RIGHTS", "evaluate_runtime_deployment",
]
