"""G5.4 narrow production admission eligibility gates (E05/E10).

The pure lexical layer never resolves links. The thin Windows probe layer
inspects the link object itself with FILE_FLAG_OPEN_REPARSE_POINT. Unknown,
denied or missing observations fail closed. The only exception is an
ancestor whose attribute open is ACL-denied on a real user-profile path;
there the kernel final-path of the accessible deployment root must match the
original lexical path exactly, otherwise the gate denies.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import ntpath
import os
from typing import Iterable, Sequence

RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED = "runtime_deployment_volume_not_supported"
RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED = "runtime_deployment_path_not_supported"

FILE_READ_ATTRIBUTES = 0x00000080
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_SHARE_READ_WRITE_DELETE = 0x00000007
OPEN_EXISTING = 3
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
FILE_ATTRIBUTE_DEVICE = 0x00000040
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
DRIVE_FIXED = 3


class RuntimeEligibilityError(RuntimeError):
    def __init__(self, code: str, message: str, *, path: str | None = None,
                 component: str | None = None) -> None:
        self.code = code
        self.path = path
        self.component = component
        super().__init__(message)


@dataclass(frozen=True)
class LexicalDeploymentPath:
    raw: str
    absolute: str
    drive: str
    volume_root: str
    components: tuple[str, ...]


@dataclass(frozen=True)
class VolumeObservation:
    supported: bool
    reason: str
    drive_type: int | None = None
    filesystem: str | None = None
    dos_device: str | None = None


@dataclass(frozen=True)
class ReparseObservation:
    path: str
    clean: bool
    state: str
    reason: str = ""
    attributes: int | None = None
    reparse_tag: int | None = None


@dataclass(frozen=True)
class RuntimeEligibilityDecision:
    ok: bool
    code: str | None = None
    path: str | None = None
    message: str = ""
    lexical: LexicalDeploymentPath | None = None
    volume: VolumeObservation | None = None
    checked_components: int = 0
    checked_entries: int = 0
    ancestor_final_path_fallback: tuple[str, ...] = ()


def _norm(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path))


def lexical_windows_absolute(raw_path: str | os.PathLike[str]) -> LexicalDeploymentPath:
    """Return an original-path-derived lexical absolute Windows path.

    No API in this function touches the filesystem; in particular it never
    calls Path.resolve()/realpath() and never follows a link.
    """
    try:
        raw = os.fspath(raw_path)
    except TypeError as exc:
        raise RuntimeEligibilityError(
            RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED, "deployment path is not a path-like value",
            path=repr(raw_path)) from exc
    if not isinstance(raw, str) or not raw:
        raise RuntimeEligibilityError(RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED,
                                      "deployment path is empty or not text", path=str(raw))
    if "\x00" in raw:
        raise RuntimeEligibilityError(RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED,
                                      "deployment path contains NUL", path=raw)
    lowered_prefix = raw.replace("/", "\\")[:4].casefold()
    if lowered_prefix in ("\\\\?\\", "\\\\.\\"):
        raise RuntimeEligibilityError(RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED,
                                      "device namespace deployment paths are not supported", path=raw)
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise RuntimeEligibilityError(RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED,
                                      "UNC/device namespace deployment paths are not supported", path=raw)
    drive, tail = ntpath.splitdrive(raw)
    if not (len(drive) == 2 and drive[0].isalpha() and drive[1] == ":"):
        raise RuntimeEligibilityError(RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED,
                                      "only a drive-letter absolute deployment path is supported", path=raw)
    if not tail.startswith(("\\", "/")):
        raise RuntimeEligibilityError(RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED,
                                      "drive-relative deployment paths are not supported", path=raw)
    normalized_tail = tail.replace("/", "\\")
    parts = [part for part in normalized_tail.split("\\") if part]
    for part in parts:
        if part in (".", ".."):
            raise RuntimeEligibilityError(RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED,
                                          "'.'/'..' path traversal components are not supported",
                                          path=raw, component=part)
        if part != part.rstrip(" ."):
            raise RuntimeEligibilityError(RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED,
                                          "path components with trailing dot/space are not supported",
                                          path=raw, component=part)
    volume_root = drive + "\\"
    components = [volume_root]
    current = drive
    for part in parts:
        current += "\\" + part
        components.append(current)
    return LexicalDeploymentPath(raw=raw, absolute=components[-1], drive=drive,
                                 volume_root=volume_root, components=tuple(components))


def is_lexically_within(child: LexicalDeploymentPath,
                        root: LexicalDeploymentPath) -> bool:
    if _norm(child.drive) != _norm(root.drive):
        return False
    if len(child.components) < len(root.components):
        return False
    return all(_norm(a) == _norm(b)
               for a, b in zip(child.components, root.components))


def evaluate_eligibility_observations(
        volume: VolumeObservation,
        observations: Iterable[ReparseObservation],
        *, lexical: LexicalDeploymentPath | None = None,
        checked_entries: int = 0,
        ancestor_fallback: tuple[str, ...] = ()) -> RuntimeEligibilityDecision:
    """Pure policy: only local-fixed NTFS + every CLEAN observation passes."""
    if not volume.supported:
        return RuntimeEligibilityDecision(
            False, RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED, lexical.absolute if lexical else None,
            f"deployment volume is not supported: {volume.reason}",
            lexical=lexical, volume=volume,
            checked_entries=checked_entries, ancestor_final_path_fallback=ancestor_fallback)
    checked = 0
    for observation in observations:
        checked += 1
        if not observation.clean:
            return RuntimeEligibilityDecision(
                False, RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED, observation.path,
                f"deployment path is not eligible at {observation.path}: {observation.reason}",
                lexical=lexical, volume=volume, checked_components=checked,
                checked_entries=checked_entries, ancestor_final_path_fallback=ancestor_fallback)
    return RuntimeEligibilityDecision(
        True, None, None, "deployment is local fixed NTFS with a clean original lexical path",
        lexical=lexical, volume=volume, checked_components=checked,
        checked_entries=checked_entries, ancestor_final_path_fallback=ancestor_fallback)


def _win_dlls():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    return k32


def probe_volume(lexical: LexicalDeploymentPath) -> VolumeObservation:
    if os.name != "nt":
        return VolumeObservation(False, "non-Windows platform")
    try:
        k32 = _win_dlls()
        k32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
        k32.GetDriveTypeW.restype = ctypes.c_uint
        drive_type = int(k32.GetDriveTypeW(lexical.volume_root))
        if drive_type != DRIVE_FIXED:
            return VolumeObservation(False, f"drive_type={drive_type}, local DRIVE_FIXED(3) required",
                                     drive_type=drive_type)
        fs = ctypes.create_unicode_buffer(261)
        k32.GetVolumeInformationW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32]
        k32.GetVolumeInformationW.restype = ctypes.c_int
        ok = k32.GetVolumeInformationW(lexical.volume_root, None, 0, None, None, None, fs, len(fs))
        if not ok:
            return VolumeObservation(False, f"GetVolumeInformationW failed={ctypes.get_last_error()}",
                                     drive_type=drive_type)
        if fs.value.casefold() != "ntfs":
            return VolumeObservation(False, f"filesystem={fs.value!r}, NTFS required",
                                     drive_type=drive_type, filesystem=fs.value)
        device = ctypes.create_unicode_buffer(1024)
        k32.QueryDosDeviceW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
        k32.QueryDosDeviceW.restype = ctypes.c_uint32
        n = k32.QueryDosDeviceW(lexical.drive, device, len(device))
        if not n:
            return VolumeObservation(False, f"QueryDosDeviceW failed={ctypes.get_last_error()}",
                                     drive_type=drive_type, filesystem=fs.value)
        dos_device = device.value.split("\x00", 1)[0]
        if not dos_device.casefold().startswith("\\device\\harddiskvolume"):
            return VolumeObservation(False,
                                     f"DOS drive mapping is an alias/non-local-harddisk device: {dos_device!r}",
                                     drive_type=drive_type, filesystem=fs.value, dos_device=dos_device)
        return VolumeObservation(True, "local fixed NTFS volume", drive_type, fs.value, dos_device)
    except Exception as exc:
        return VolumeObservation(False, f"volume probe failed: {type(exc).__name__}: {exc}")


class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
    _fields_ = [("FileAttributes", ctypes.c_uint32), ("ReparseTag", ctypes.c_uint32)]


def probe_reparse_component(path: str, *, expect_directory: bool | None) -> ReparseObservation:
    if os.name != "nt":
        return ReparseObservation(path, False, "error", "non-Windows platform")
    k32 = _win_dlls()
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.GetFileInformationByHandleEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    k32.GetFileInformationByHandleEx.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.CreateFileW(path, FILE_READ_ATTRIBUTES, FILE_SHARE_READ_WRITE_DELETE, None,
                             OPEN_EXISTING,
                             FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, None)
    if handle in (None, 0, INVALID_HANDLE_VALUE):
        err = ctypes.get_last_error()
        state = "access_denied" if err == 5 else "error"
        return ReparseObservation(path, False, state, f"open_failed winerror={err}")
    try:
        info = _FILE_ATTRIBUTE_TAG_INFO()
        if not k32.GetFileInformationByHandleEx(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            return ReparseObservation(path, False, "error",
                                      f"GetFileInformationByHandleEx failed={ctypes.get_last_error()}")
        attrs = int(info.FileAttributes)
        tag = int(info.ReparseTag)
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return ReparseObservation(path, False, "reparse",
                                      f"reparse point tag=0x{tag:x}", attrs, tag)
        if attrs & FILE_ATTRIBUTE_DEVICE:
            return ReparseObservation(path, False, "error", "device object is not a directory/file",
                                      attrs, tag)
        is_dir = bool(attrs & FILE_ATTRIBUTE_DIRECTORY)
        if expect_directory is True and not is_dir:
            return ReparseObservation(path, False, "error", "expected directory", attrs, tag)
        if expect_directory is False and is_dir:
            return ReparseObservation(path, False, "error", "expected regular file", attrs, tag)
        return ReparseObservation(path, True, "clean", "", attrs, tag)
    finally:
        k32.CloseHandle(handle)


def _final_path_matches(lexical: LexicalDeploymentPath, *, expect_directory: bool) -> ReparseObservation:
    if os.name != "nt":
        return ReparseObservation(lexical.absolute, False, "error", "non-Windows platform")
    k32 = _win_dlls()
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.GetFinalPathNameByHandleW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
    k32.GetFinalPathNameByHandleW.restype = ctypes.c_uint32
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.CreateFileW(lexical.absolute, FILE_READ_ATTRIBUTES, FILE_SHARE_READ_WRITE_DELETE,
                             None, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None)
    if handle in (None, 0, INVALID_HANDLE_VALUE):
        return ReparseObservation(lexical.absolute, False, "error",
                                  f"final-path handle open failed={ctypes.get_last_error()}")
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        n = k32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not n:
            return ReparseObservation(lexical.absolute, False, "error",
                                      f"GetFinalPathNameByHandleW failed={ctypes.get_last_error()}")
        final = buffer.value
        if final.casefold().startswith("\\\\?\\unc\\"):
            return ReparseObservation(lexical.absolute, False, "error",
                                      "final path resolved to UNC namespace")
        if final.startswith("\\\\?\\"):
            final = final[4:]
        if _norm(final) != _norm(lexical.absolute):
            return ReparseObservation(lexical.absolute, False, "error",
                                      f"final path differs from lexical path: {final}")
        return ReparseObservation(lexical.absolute, True, "final_path_confirmed", "lexical path equals kernel final path")
    finally:
        k32.CloseHandle(handle)


def assess_deployment_eligibility(deployment_root: str | os.PathLike[str]) -> RuntimeEligibilityDecision:
    raw_for_error = os.fspath(deployment_root) if isinstance(deployment_root, (str, os.PathLike)) else repr(deployment_root)
    try:
        lexical = lexical_windows_absolute(deployment_root)
    except RuntimeEligibilityError as exc:
        return RuntimeEligibilityDecision(False, exc.code, exc.path or str(raw_for_error), str(exc))
    volume = probe_volume(lexical)
    if not volume.supported:
        return RuntimeEligibilityDecision(
            False, RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED, lexical.absolute,
            f"deployment volume is not supported: {volume.reason}", lexical=lexical, volume=volume)
    observations: list[ReparseObservation] = []
    denied_ancestors: list[ReparseObservation] = []
    for component in lexical.components[:-1]:
        obs = probe_reparse_component(component, expect_directory=True)
        if obs.clean:
            observations.append(obs)
        elif obs.state == "access_denied":
            denied_ancestors.append(obs)
        else:
            observations.append(obs)
            return evaluate_eligibility_observations(volume, observations, lexical=lexical,
                                                     ancestor_fallback=tuple(o.path for o in denied_ancestors))
    root_obs = probe_reparse_component(lexical.absolute, expect_directory=True)
    observations.append(root_obs)
    fallback: list[str] = []
    if denied_ancestors and root_obs.clean:
        confirmation = _final_path_matches(lexical, expect_directory=True)
        if not confirmation.clean:
            observations.append(confirmation)
            return evaluate_eligibility_observations(volume, observations, lexical=lexical,
                                                     ancestor_fallback=tuple(o.path for o in denied_ancestors))
        fallback = [o.path for o in denied_ancestors]
        for obs in denied_ancestors:
            observations.append(ReparseObservation(
                obs.path, True, "final_path_confirmed",
                "direct attribute open denied; kernel final path of accessible deployment root equals lexical path"))
    return evaluate_eligibility_observations(
        volume, observations, lexical=lexical, ancestor_fallback=tuple(fallback))


def _walk_tree(tree_path: str, observations: list[ReparseObservation]) -> tuple[bool, str | None]:
    """Non-following walk: probe every entry itself with OPEN_REPARSE_POINT."""
    stack = [tree_path]
    try:
        while stack:
            directory = stack.pop()
            with os.scandir(directory) as iterator:
                entries = list(iterator)
            for entry in entries:
                obs = probe_reparse_component(entry.path, expect_directory=None)
                observations.append(obs)
                if not obs.clean:
                    return False, entry.path
                if obs.attributes is not None and obs.attributes & FILE_ATTRIBUTE_DIRECTORY:
                    stack.append(entry.path)
        return True, None
    except OSError as exc:
        observations.append(ReparseObservation(tree_path, False, "error", f"scan failed: {exc}"))
        return False, tree_path


def assess_runtime_closure_eligibility(closure) -> RuntimeEligibilityDecision:
    """Recheck an existing closure's deployment root and roots/entries (no hashing)."""
    deployment_root = getattr(closure, "deployment_root", "")
    if not isinstance(deployment_root, str) or not deployment_root:
        return RuntimeEligibilityDecision(
            False, RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED, None,
            "closure does not carry an original lexical deployment_root")
    decision = assess_deployment_eligibility(deployment_root)
    if not decision.ok:
        return decision
    lexical = decision.lexical
    assert lexical is not None
    volume = decision.volume
    observations: list[ReparseObservation] = []
    # The root gate (including its ACL-denied-ancestor final-path fallback)
    # already confirmed the deployment root and every lexical ancestor. Check
    # closure roots/entries below without re-probing unreadable ancestors.
    fallback = decision.ancestor_final_path_fallback
    try:
        runtime_lex = lexical_windows_absolute(getattr(closure, "runtime_root", ""))
    except RuntimeEligibilityError as exc:
        return RuntimeEligibilityDecision(False, exc.code, exc.path, str(exc), lexical=lexical, volume=volume)
    if not is_lexically_within(runtime_lex, lexical):
        observations.append(ReparseObservation(str(getattr(closure, "runtime_root", "")), False, "error",
                                               "runtime_root is not lexically within deployment_root"))
    checked_entries = 0
    seen_dirs: set[str] = set()
    for root in getattr(closure, "roots", ()):
        try:
            root_lex = lexical_windows_absolute(root.path)
        except RuntimeEligibilityError as exc:
            return RuntimeEligibilityDecision(False, exc.code, exc.path, str(exc), lexical=lexical, volume=volume)
        if not is_lexically_within(root_lex, lexical):
            return RuntimeEligibilityDecision(
                False, RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED, root.path,
                f"closure root is not lexically within deployment_root: {root.path}",
                lexical=lexical, volume=volume)
        suffix = root_lex.components[len(lexical.components):]
        current_prefix = len(lexical.components)
        for index, component in enumerate(suffix):
            is_last = index == len(suffix) - 1
            expect_dir = True if not is_last else (root.kind == "tree")
            if expect_dir and _norm(component) in seen_dirs:
                continue
            obs = probe_reparse_component(component, expect_directory=expect_dir)
            observations.append(obs)
            if obs.clean and root.kind == "tree":
                seen_dirs.add(_norm(component))
        if root.kind == "tree":
            ok, bad = _walk_tree(root.path, observations)
            if not ok:
                return RuntimeEligibilityDecision(
                    False, RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED, bad,
                    f"closure tree entry is not eligible: {bad}", lexical=lexical, volume=volume)
            checked_entries = len(observations)
    # The pure evaluator receives all direct observations and accepted fallback
    # confirmations; any failed observation produces the stable path code.
    return evaluate_eligibility_observations(
        volume, observations, lexical=lexical, checked_entries=checked_entries,
        ancestor_fallback=fallback)


__all__ = [
    "RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED", "RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED",
    "RuntimeEligibilityError", "LexicalDeploymentPath", "VolumeObservation",
    "ReparseObservation", "RuntimeEligibilityDecision",
    "lexical_windows_absolute", "is_lexically_within", "evaluate_eligibility_observations",
    "probe_volume", "probe_reparse_component", "assess_deployment_eligibility",
    "assess_runtime_closure_eligibility",
]
