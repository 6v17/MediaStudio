"""M2 production PCM authorization v0.1: in-process fail-closed capability gate.

This module is independent of TimelineHost/UI and does not change the legacy
WAV default.  It is an application-level trusted procedure, not a
cryptographic security boundary against malicious in-process code.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from types import MappingProxyType
from typing import Any
import uuid

from mediastudio.engines.mlt.audio_export_plan import (
    AudioExportMode,
    AudioExportPolicy,
    plan_audio_export,
)
from mediastudio.engines.mlt.audio_export_session import expected_pcm_sample_frames
from mediastudio.engines.mlt.audio_export_s2 import S2PlaceholderRejected, _validate_placeholder
from mediastudio.engines.mlt.pcm_ffprobe_contract import FFProbeLaunch, FFProbeLaunchError
from mediastudio.engines.mlt.pcm_runtime_eligibility import (
    RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED as ELIGIBILITY_PATH_CODE,
    RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED as ELIGIBILITY_VOLUME_CODE,
    assess_runtime_closure_eligibility,
)
from mediastudio.engines.mlt.pcm_runtime_identity import (
    RuntimeClosure, RuntimeClosureError, RuntimeDeploymentCheck,
    bound_ffplay_path, bound_ffprobe_path, check_runtime_deployment_readonly_for_current_user,
)
from mediastudio.engines.mlt.runtime import RuntimeLayout


POLICY_VERSION = "pcm-authorization-v0.1"
DEFAULT_VERIFICATION_TICKET_TTL_S = 60.0
VERIFICATION_TICKET_RETENTION_S = 300.0
MAX_VERIFICATION_TICKET_STATES = 512
SUPPORTED_FPS = frozenset({
    (30, 1), (25, 1), (24, 1), (60, 1),
    (30000, 1001), (24000, 1001), (27000, 1001),
})
FROZEN_POLICY = AudioExportPolicy()


class PCMDenialCode(str, Enum):
    INVALID_REQUEST = "invalid_request"
    POLICY_NOT_SUPPORTED = "policy_not_supported"
    PLAN_NOT_ELIGIBLE = "plan_not_eligible"
    PLAN_FAILED = "plan_failed"
    TRANSITION_NOT_SUPPORTED = "transition_not_supported"
    FPS_NOT_VERIFIED = "fps_not_verified"
    SAMPLE_BOUNDARY_NOT_EXACT = "sample_boundary_not_exact"
    AMBIENT_PYTHON_ENV_NOT_ALLOWED = "ambient_python_env_not_allowed"
    PROBE_TOOL_MISMATCH = "probe_tool_mismatch"
    RUNTIME_IDENTITY_CHANGED = "runtime_identity_changed"
    RUNTIME_IDENTITY_INVALID = "runtime_identity_invalid"
    RUNTIME_FFPLAY_NOT_BOUND = "runtime_ffplay_not_bound"
    RUNTIME_DEPLOYMENT_NOT_READONLY = "runtime_deployment_not_readonly"
    RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED = "runtime_deployment_volume_not_supported"
    RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED = "runtime_deployment_path_not_supported"
    MEDIA_MISSING = "media_missing"
    FILE_LOCK_FAILED = "file_lock_failed"
    MEDIA_HASH_FAILED = "media_hash_failed"
    MEDIA_PROBE_FAILED = "media_probe_failed"
    MEDIA_IDENTITY_CHANGED = "media_identity_changed"
    AUDIO_FORMAT_NOT_ALLOWED = "audio_format_not_allowed"
    AAC_ASSET_NOT_VERIFIED = "aac_asset_not_verified"
    AAC_DESCRIPTOR_MISMATCH = "aac_descriptor_mismatch"
    PLACEHOLDER_INVALID = "placeholder_invalid"
    AUTHORIZATION_FAILED = "authorization_failed"


class PCMGrantError(RuntimeError):
    """Invalid grant/permit lifecycle operation; carries a stable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class PCMAuthorizationDenial:
    code: PCMDenialCode
    message: str
    path: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {"code": self.code.value, "message": self.message, "path": self.path}


@dataclass(frozen=True)
class CleanupEvidence:
    """Trusted lifecycle coordinator's confirmation for one epoch."""

    permit_id: str
    worker_started: bool
    worker_exited: bool
    worker_returncode: int | None
    reader_exited: bool
    coordinator_exited: bool
    ffplay_started: bool
    ffplay_exited: bool
    pipe_closed: bool
    handle_closed: bool
    lease_cleanup_ok: bool
    cleanup_error: str | None = None


@dataclass(frozen=True)
class MediaBinding:
    role: str
    asset_id: str | None
    path: str
    sha256: str
    size: int
    file_id: str
    profile: str

    def to_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class GrantSnapshot:
    grant_id: str
    policy_version: str
    lifecycle: str
    active_epochs: int
    activity: str
    generation: int
    plan_id: str
    sequence_id: str | None
    project_digest: str
    runtime_manifest_sha256: str
    media: tuple[MediaBinding, ...]
    lock_count: int
    revocation_reason: str | None = None

    @property
    def locks_held(self) -> bool:
        return self.lock_count > 0

    def to_dict(self) -> dict[str, object]:
        return {
            "grant_id": self.grant_id, "policy_version": self.policy_version,
            "lifecycle": self.lifecycle, "active_epochs": self.active_epochs,
            "activity": self.activity, "generation": self.generation, "plan_id": self.plan_id,
            "sequence_id": self.sequence_id, "project_digest": self.project_digest,
            "runtime_manifest_sha256": self.runtime_manifest_sha256,
            "media": [m.to_dict() for m in self.media], "lock_count": self.lock_count,
            "revocation_reason": self.revocation_reason,
        }


@dataclass(frozen=True)
class AuthorizationDecision:
    grant: ProductionPCMGrant | None = None
    denial: PCMAuthorizationDenial | None = None

    @property
    def allowed(self) -> bool:
        return self.grant is not None and self.denial is None


@dataclass(frozen=True)
class VerifiedAACAsset:
    record_id: str
    fixture_path: str
    sha256: str
    oracle_sha256: str
    descriptor_id: str = "D-AAC-LC-48-S"


VERIFIED_AAC_ASSETS: tuple[VerifiedAACAsset, ...] = (
    VerifiedAACAsset(
        "aac-allow-v01-phase12-a1", "samples/phase12/a1_blue_440.mp4",
        "e736162b694833c373e6b1c60531b88ee7a7b0e34665a259f45a3d41468f1d8e",
        "9be0623d1df79ae9d678f841e9a9922175a028c5d924bb63364b533ba74c8529",
    ),
    VerifiedAACAsset(
        "aac-allow-v01-phase12-a2", "samples/phase12/a2_green_660.mp4",
        "4b5afa5ddb881457a197b4c632791622748bf0506f1c3f67609fc57906d65d8e",
        "6d7b312b8653f9385a92a7eb24254971ee8c7c7a3c2859cf56e5ab0d5e09d229",
    ),
)
_VERIFIED_AAC_BY_SHA = MappingProxyType({record.sha256: record for record in VERIFIED_AAC_ASSETS})

# Normative Appendix A record D-AAC-LC-48-S.
AAC_LC_DESCRIPTOR: MappingProxyType[str, object] = MappingProxyType({
    "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
    "format_start_time": "0.000000", "format_duration": "8.000000",
    "codec_name": "aac", "profile": "LC",
    "codec_tag": "0x6134706d", "codec_tag_string": "mp4a",
    "sample_fmt": "fltp", "sample_rate": 48000, "channels": 2,
    "channel_layout": "stereo", "time_base": "1/48000",
    "stream_start_time": "0.000000", "duration_ts": 384000,
    "duration": "8.000000", "nb_frames": 376,
    "initial_padding": 1024, "trailing_padding": None, "extradata_size": 5,
})


class ProductionPCMGrant:
    """Opaque grant token; only accepted by the authorizer that minted it."""
    __slots__ = ("_grant_id", "_owner")

    def __init__(self, owner: object, grant_id: str) -> None:
        self._owner = owner
        self._grant_id = grant_id

    @property
    def grant_id(self) -> str:
        return self._grant_id

    def __repr__(self) -> str:
        return f"ProductionPCMGrant({self._grant_id[:12]}…)"


class EpochPermit:
    """Opaque per-epoch authorization; released only with cleanup evidence."""
    __slots__ = ("_permit_id", "_grant_id", "_owner", "_epoch_index")

    def __init__(self, owner: object, permit_id: str, grant_id: str, epoch_index: int) -> None:
        self._owner = owner
        self._permit_id = permit_id
        self._grant_id = grant_id
        self._epoch_index = epoch_index

    @property
    def permit_id(self) -> str:
        return self._permit_id

    @property
    def grant_id(self) -> str:
        return self._grant_id

    @property
    def epoch_index(self) -> int:
        return self._epoch_index

    def __repr__(self) -> str:
        return f"EpochPermit({self._permit_id[:12]}…, epoch={self._epoch_index})"


class EpochVerificationTicket:
    """Opaque one-shot evidence that one background verification was performed."""
    __slots__ = ("_owner", "_ticket_id", "_grant_id", "_request_id", "_grant_generation",
                 "_created_at", "_expires_at")

    def __init__(self, owner: object, ticket_id: str, grant_id: str, request_id: object,
                 grant_generation: int, created_at: float, expires_at: float) -> None:
        self._owner = owner
        self._ticket_id = ticket_id
        self._grant_id = grant_id
        self._request_id = request_id
        self._grant_generation = grant_generation
        self._created_at = created_at
        self._expires_at = expires_at

    @property
    def ticket_id(self) -> str: return self._ticket_id
    @property
    def grant_id(self) -> str: return self._grant_id
    @property
    def request_id(self) -> object: return self._request_id
    @property
    def grant_generation(self) -> int: return self._grant_generation
    @property
    def created_at(self) -> float: return self._created_at
    @property
    def expires_at(self) -> float: return self._expires_at

    def __repr__(self) -> str:
        return f"EpochVerificationTicket({self._ticket_id[:12]}…, grant={self._grant_id[:12]}…)"


@dataclass
class _TicketState:
    ticket: EpochVerificationTicket
    grant_id: str
    request_id: object
    grant_generation: int
    runtime_manifest_sha256: str
    project_digest: str
    plan_id: str
    created_at: float
    expires_at: float
    status: str = "PREPARED"  # PREPARED, VERIFYING, VERIFIED, COMMITTED, REJECTED, CANCELLED, EXPIRED
    verified_at: float | None = None
    consumed_at: float | None = None
    reason: str | None = None


class _Deny(Exception):
    def __init__(self, code: PCMDenialCode, message: str, path: str | None = None) -> None:
        self.code, self.message, self.path = code, message, path
        super().__init__(message)


@dataclass
class _GrantState:
    grant: ProductionPCMGrant
    plan_id: str
    sequence_id: str | None
    project_digest: str
    project_snapshot: str
    base_dir: str
    placeholder_path: str | None
    runtime_manifest_sha256: str
    media: tuple[MediaBinding, ...]
    locks: list[_LockedMedia]
    lifecycle: str = "OPEN"
    generation: int = 0
    permits: dict[str, EpochPermit] = field(default_factory=dict)
    next_epoch: int = 0
    revocation_reason: str | None = None


if os.name == "nt":
    from ctypes import wintypes

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD), ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME), ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD), ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD), ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD), ("nFileIndexLow", wintypes.DWORD),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)]
    _k32.GetFileInformationByHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL


def _file_identity_from_handle(handle: int) -> tuple[str, int]:
    if os.name != "nt":
        raise OSError("production PCM file locking requires Windows")
    info = _BY_HANDLE_FILE_INFORMATION()
    if not _k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
    size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
    return f"{int(info.dwVolumeSerialNumber):08x}:{index:016x}", size


class _LockedMedia:
    """Windows read lock (deny write/delete sharing) kept until permit release."""
    def __init__(self, path: Path, role: str, handle: int, file_id: str, size: int) -> None:
        self.path = path
        self.role = role
        self.handle: int | None = handle
        self.file_id = file_id
        self.size = size

    @classmethod
    def acquire(cls, path: Path, role: str) -> _LockedMedia:
        if os.name != "nt":
            raise OSError("production PCM file locking requires Windows")
        handle = _k32.CreateFileW(str(path), 0x80000000, 0x1, None, 3, 0x80, None)
        if not handle or handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            file_id, size = _file_identity_from_handle(handle)
        except BaseException:
            _k32.CloseHandle(handle)
            raise
        return cls(path, role, int(handle), file_id, size)

    def verify_identity(self) -> bool:
        if self.handle is None:
            return False
        try:
            file_id, size = _file_identity_from_handle(self.handle)
        except OSError:
            return False
        return file_id == self.file_id and size == self.size

    def close(self) -> None:
        if self.handle is not None:
            try:
                _k32.CloseHandle(self.handle)
            finally:
                self.handle = None

    def __del__(self) -> None:
        self.close()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _resolve_asset_path(path: str, base_dir: str | os.PathLike[str] | None) -> Path:
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raw = (Path(base_dir) if base_dir is not None else Path.cwd()) / raw
    return raw.resolve()


def _validate_environment(closure: RuntimeClosure) -> None:
    try:
        eligibility = assess_runtime_closure_eligibility(closure)
    except Exception as exc:
        raise _Deny(
            PCMDenialCode.RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED,
            f"runtime deployment eligibility check could not confirm supported volume/path: "
            f"{type(exc).__name__}: {exc}",
        ) from exc
    if not eligibility.ok:
        code = (PCMDenialCode.RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED
                if eligibility.code == ELIGIBILITY_VOLUME_CODE
                else PCMDenialCode.RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED)
        raise _Deny(code, eligibility.message, eligibility.path)
    if os.environ.get("PYTHONPATH"):
        raise _Deny(PCMDenialCode.AMBIENT_PYTHON_ENV_NOT_ALLOWED, "ambient PYTHONPATH is not part of the sealed worker closure")
    if os.environ.get("PYTHONHOME"):
        raise _Deny(PCMDenialCode.AMBIENT_PYTHON_ENV_NOT_ALLOWED, "ambient PYTHONHOME is not allowed for the sealed worker closure")
    try:
        bound_ffprobe_path(closure)
    except RuntimeClosureError as exc:
        raise _Deny(PCMDenialCode.PROBE_TOOL_MISMATCH, str(exc)) from exc
    try:
        closure.verify()
    except RuntimeClosureError as exc:
        code = PCMDenialCode.RUNTIME_IDENTITY_CHANGED if exc.code == "runtime_identity_changed" else PCMDenialCode.RUNTIME_IDENTITY_INVALID
        raise _Deny(code, str(exc)) from exc
    try:
        bound_ffplay_path(closure)
    except RuntimeClosureError as exc:
        raise _Deny(PCMDenialCode.RUNTIME_FFPLAY_NOT_BOUND, str(exc)) from exc
    try:
        deployment = check_runtime_deployment_readonly_for_current_user(closure)
    except Exception as exc:
        raise _Deny(PCMDenialCode.RUNTIME_DEPLOYMENT_NOT_READONLY,
                    f"runtime deployment permission check could not confirm read-only access: "
                    f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(deployment, RuntimeDeploymentCheck) or not deployment.ok:
        violations = getattr(deployment, "violations", ())
        first = violations[0].to_dict() if violations else None
        raise _Deny(PCMDenialCode.RUNTIME_DEPLOYMENT_NOT_READONLY,
                    f"runtime deployment is not read-only for the current process; first violation: {first}")


def _ffprobe_json(ffprobe_launch: FFProbeLaunch, path: Path) -> dict[str, Any]:
    try:
        done = ffprobe_launch.run(path, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise _Deny(PCMDenialCode.MEDIA_PROBE_FAILED, f"ffprobe could not run for {path}: {type(exc).__name__}: {exc}", str(path)) from exc
    if done.returncode != 0:
        raise _Deny(PCMDenialCode.MEDIA_PROBE_FAILED, f"ffprobe returned {done.returncode} for {path}: {done.stderr[:300]}", str(path))
    try:
        value = json.loads(done.stdout)
    except (TypeError, ValueError) as exc:
        raise _Deny(PCMDenialCode.MEDIA_PROBE_FAILED, f"ffprobe returned invalid JSON for {path}", str(path)) from exc
    if not isinstance(value, dict):
        raise _Deny(PCMDenialCode.MEDIA_PROBE_FAILED, f"ffprobe returned non-object JSON for {path}", str(path))
    return value


def _probe_audio(ffprobe_launch: FFProbeLaunch, path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    data = _ffprobe_json(ffprobe_launch, path)
    streams = data.get("streams") if isinstance(data.get("streams"), list) else []
    audio = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]
    if len(audio) != 1:
        raise _Deny(PCMDenialCode.AUDIO_FORMAT_NOT_ALLOWED, f"expected exactly one audio stream, found {len(audio)}", str(path))
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    return audio[0], fmt


def _int_field(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _aac_descriptor(audio: dict[str, Any], fmt: dict[str, Any]) -> dict[str, Any]:
    return {
        "format_name": fmt.get("format_name"),
        "format_start_time": fmt.get("start_time"), "format_duration": fmt.get("duration"),
        "codec_name": audio.get("codec_name"), "profile": audio.get("profile"),
        "codec_tag": audio.get("codec_tag"), "codec_tag_string": audio.get("codec_tag_string"),
        "sample_fmt": audio.get("sample_fmt"), "sample_rate": _int_field(audio.get("sample_rate")),
        "channels": _int_field(audio.get("channels")), "channel_layout": audio.get("channel_layout"),
        "time_base": audio.get("time_base"), "stream_start_time": audio.get("start_time"),
        "duration_ts": _int_field(audio.get("duration_ts")), "duration": audio.get("duration"),
        "nb_frames": _int_field(audio.get("nb_frames")), "initial_padding": _int_field(audio.get("initial_padding")),
        "trailing_padding": _int_field(audio.get("trailing_padding")), "extradata_size": _int_field(audio.get("extradata_size")),
    }


def _wav_profile(audio: dict[str, Any], fmt: dict[str, Any]) -> str | None:
    format_name = str(fmt.get("format_name") or "")
    codec = audio.get("codec_name")
    sample_fmt = audio.get("sample_fmt")
    sample_rate = _int_field(audio.get("sample_rate"))
    channels = _int_field(audio.get("channels"))
    channel_layout = audio.get("channel_layout")
    try:
        duration = float(audio.get("duration") if audio.get("duration") is not None else fmt.get("duration"))
    except (TypeError, ValueError):
        duration = 0.0
    # Plain PCM WAV has no channel-layout metadata: ffprobe reports None for
    # both Python's wave module and ffmpeg-produced stereo WAVs. Two interleaved
    # channels are the v0.1 WAV stereo convention. An explicitly reported
    # non-stereo layout (e.g. "2 channels (FC+LFE)") is rejected.
    layout_ok = channel_layout is None or channel_layout == "stereo"
    if (format_name == "wav" and codec == "pcm_s16le" and sample_fmt == "s16"
            and sample_rate == 48_000 and channels == 2 and layout_ok and duration > 0):
        return "pcm_s16le_wav_48000_stereo"
    return None


def _acquire_locks(specs: list[tuple[str, str | None, Path]]) -> list[_LockedMedia]:
    locks: list[_LockedMedia] = []
    try:
        for role, _asset_id, path in specs:
            if not path.is_file():
                raise _Deny(PCMDenialCode.MEDIA_MISSING, f"referenced {role} file is missing: {path}", str(path))
            try:
                locks.append(_LockedMedia.acquire(path, role))
            except OSError as exc:
                raise _Deny(PCMDenialCode.FILE_LOCK_FAILED, f"cannot acquire read-only exclusive media lock for {role}: {exc}", str(path)) from exc
    except BaseException:
        for lock in locks:
            lock.close()
        raise
    return locks


def _policy_is_v01(policy: AudioExportPolicy) -> bool:
    return (frozenset(policy.allowed_sample_rates) == frozenset({48_000})
            and policy.max_audio_tracks == 3 and policy.max_video_tracks == 3)


class ProductionPCMAuthorizer:
    """Mint grants/permit only after v0.1 plan, media, and runtime checks."""

    def __init__(self, *, runtime_closure: RuntimeClosure) -> None:
        if not isinstance(runtime_closure, RuntimeClosure):
            raise TypeError("runtime_closure must be a captured RuntimeClosure")
        self._owner = object()
        self._runtime = runtime_closure
        self._lock = threading.RLock()
        self._grants: dict[str, _GrantState] = {}
        self._tickets: dict[str, _TicketState] = {}
        self._launched_permits: set[str] = set()

    @property
    def runtime_closure(self) -> RuntimeClosure:
        return self._runtime

    def _try_authorize(self, project: Any, *, sequence_id: str | None, base_dir: str | os.PathLike[str] | None,
                       placeholder_path: str | os.PathLike[str] | None, policy: AudioExportPolicy | None) -> ProductionPCMGrant:
        from mediastudio.core.project import Project
        if not isinstance(project, Project):
            raise _Deny(PCMDenialCode.INVALID_REQUEST, "authorization requires a canonical Project")
        if policy is None:
            policy = FROZEN_POLICY
        if not isinstance(policy, AudioExportPolicy):
            raise _Deny(PCMDenialCode.POLICY_NOT_SUPPORTED, "policy must be AudioExportPolicy")
        if not _policy_is_v01(policy):
            raise _Deny(PCMDenialCode.POLICY_NOT_SUPPORTED, "only the frozen v0.1 policy (48000 Hz, 3 audio/3 video tracks) is supported")
        project_snapshot_before = project.to_json()
        try:
            plan = plan_audio_export(project, sequence_id=sequence_id, base_dir=base_dir, check_files=True, policy=policy)
        except Exception as exc:
            raise _Deny(PCMDenialCode.PLAN_FAILED, f"audio export planning failed: {type(exc).__name__}: {exc}") from exc
        if plan.mode not in (AudioExportMode.S1_AUDIO_ONLY, AudioExportMode.S2_VIDEO_PLACEHOLDER) or not plan.audio_graph_eligible:
            raise _Deny(PCMDenialCode.PLAN_NOT_ELIGIBLE, f"plan is not eligible S1/S2 PCM: {plan.mode.value}/{plan.reason.value}")
        sequence = project.get_sequence(plan.sequence_id)
        if any(t.duration_frames != 0 for t in sequence.transitions):
            raise _Deny(PCMDenialCode.TRANSITION_NOT_SUPPORTED, "non-zero transition descriptors are outside PCM v0.1")
        if (plan.fps_num, plan.fps_den) not in SUPPORTED_FPS:
            raise _Deny(PCMDenialCode.FPS_NOT_VERIFIED, f"frame rate {plan.fps_num}/{plan.fps_den} is not in the verified v0.1 set")
        if (plan.audio_sample_rate if hasattr(plan, "audio_sample_rate") else plan.sample_rate) != 48_000:
            raise _Deny(PCMDenialCode.SAMPLE_BOUNDARY_NOT_EXACT, "sequence audio sample rate is not 48000")
        try:
            for start in range(0, int(plan.total_frames or 0)):
                expected_pcm_sample_frames(int(plan.total_frames) - start, int(plan.fps_num), int(plan.fps_den), int(plan.sample_rate))
        except Exception as exc:
            raise _Deny(PCMDenialCode.SAMPLE_BOUNDARY_NOT_EXACT, f"not every planned frame boundary is exact: {exc}") from exc
        _validate_environment(self._runtime)
        try:
            ffprobe_launch = FFProbeLaunch.from_closure(self._runtime)
        except FFProbeLaunchError as exc:
            raise _Deny(PCMDenialCode.MEDIA_PROBE_FAILED,
                        f"ffprobe launch contract unavailable: {exc}") from exc
        assets_by_id = {a.id: a for a in project.media_assets}
        specs: list[tuple[str, str | None, Path]] = []
        for asset_id in plan.audio_asset_ids:
            asset = assets_by_id.get(asset_id)
            if asset is None:
                raise _Deny(PCMDenialCode.MEDIA_MISSING, f"planned audio asset {asset_id!r} is absent from the project")
            specs.append(("audio", asset_id, _resolve_asset_path(asset.path, base_dir)))
        placeholder_resolved: Path | None = None
        if plan.mode is AudioExportMode.S2_VIDEO_PLACEHOLDER:
            if placeholder_path is None:
                raise _Deny(PCMDenialCode.PLACEHOLDER_INVALID, "S2 production authorization requires a placeholder_path")
            placeholder_resolved = Path(placeholder_path).expanduser().resolve()
            if os.path.normcase(str(RuntimeLayout.default().root.resolve())) != os.path.normcase(str(Path(self._runtime.runtime_root).resolve())):
                raise _Deny(PCMDenialCode.RUNTIME_IDENTITY_INVALID, "pinned runtime root is not the active runtime")
            specs.append(("placeholder", None, placeholder_resolved))
        locks = _acquire_locks(specs)
        try:
            media: list[MediaBinding] = []
            by_role: dict[tuple[str, str | None], tuple[_LockedMedia, Path]] = {}
            for lock, spec in zip(locks, specs):
                _, asset_id, path = spec
                by_role[(lock.role, asset_id)] = (lock, path)
            for role, asset_id, path in specs:
                lock = by_role[(role, asset_id)][0]
                try:
                    sha = _sha256_file(path)
                except OSError as exc:
                    raise _Deny(PCMDenialCode.MEDIA_HASH_FAILED, f"cannot hash {role}: {exc}", str(path)) from exc
                if not lock.verify_identity():
                    raise _Deny(PCMDenialCode.MEDIA_IDENTITY_CHANGED, f"locked {role} identity changed during hashing", str(path))
                if role == "audio":
                    audio, fmt = _probe_audio(ffprobe_launch, path)
                    codec = audio.get("codec_name")
                    if codec == "aac":
                        record = _VERIFIED_AAC_BY_SHA.get(sha)
                        if record is None:
                            raise _Deny(PCMDenialCode.AAC_ASSET_NOT_VERIFIED, "AAC content SHA is not in the verified v0.1 asset allowlist", str(path))
                        if _aac_descriptor(audio, fmt) != dict(AAC_LC_DESCRIPTOR):
                            raise _Deny(PCMDenialCode.AAC_DESCRIPTOR_MISMATCH, "AAC asset descriptor does not exactly match the allowed record", str(path))
                        profile = record.record_id
                    else:
                        profile = _wav_profile(audio, fmt)
                        if profile is None:
                            raise _Deny(PCMDenialCode.AUDIO_FORMAT_NOT_ALLOWED, f"audio codec/profile/rate/layout is not allowed: {codec!r}", str(path))
                    media.append(MediaBinding(role, asset_id, str(path), sha, lock.size, lock.file_id, profile))
                else:
                    assert placeholder_resolved is not None
                    try:
                        info, probe = _validate_placeholder(
                            placeholder_resolved, sequence, int(plan.total_frames),
                            layout=RuntimeLayout(Path(self._runtime.runtime_root)),
                            ffprobe_launch=ffprobe_launch,
                        )
                    except S2PlaceholderRejected as exc:
                        raise _Deny(PCMDenialCode.PLACEHOLDER_INVALID, f"placeholder rejected: {exc.code}: {exc}", str(path)) from exc
                    except Exception as exc:
                        raise _Deny(PCMDenialCode.PLACEHOLDER_INVALID, f"placeholder validation failed: {type(exc).__name__}: {exc}", str(path)) from exc
                    if sha != info.sha256:
                        raise _Deny(PCMDenialCode.MEDIA_IDENTITY_CHANGED, "placeholder hash differs from validated placeholder snapshot", str(path))
                    media.append(MediaBinding(role, asset_id, str(path), sha, lock.size, lock.file_id, "h264_silent_placeholder"))
                if not lock.verify_identity():
                    raise _Deny(PCMDenialCode.MEDIA_IDENTITY_CHANGED, f"locked {role} identity changed during probe", str(path))
            if project.to_json() != project_snapshot_before:
                raise _Deny(PCMDenialCode.INVALID_REQUEST, "project changed while authorization was in progress")
            with self._lock:
                grant_id = uuid.uuid4().hex
                grant = ProductionPCMGrant(self._owner, grant_id)
                project_snapshot = project_snapshot_before
                base_root = Path(base_dir).expanduser().resolve() if base_dir is not None else Path.cwd().resolve()
                self._grants[grant_id] = _GrantState(
                    grant=grant, plan_id=plan.plan_id, sequence_id=plan.sequence_id,
                    project_digest=str(plan.source_digest), project_snapshot=project_snapshot,
                    base_dir=str(base_root), placeholder_path=None if placeholder_resolved is None else str(placeholder_resolved),
                    runtime_manifest_sha256=self._runtime.manifest_sha256,
                    media=tuple(media), locks=locks,
                )
            return grant
        except BaseException:
            for lock in locks:
                lock.close()
            raise

    def authorize(self, project: Any, *, sequence_id: str | None = None, base_dir: str | os.PathLike[str] | None = None,
                  placeholder_path: str | os.PathLike[str] | None = None, policy: AudioExportPolicy | None = None) -> AuthorizationDecision:
        try:
            grant = self._try_authorize(project, sequence_id=sequence_id, base_dir=base_dir,
                                        placeholder_path=placeholder_path, policy=policy)
            return AuthorizationDecision(grant=grant)
        except _Deny as exc:
            return AuthorizationDecision(denial=PCMAuthorizationDenial(exc.code, exc.message, exc.path))
        except Exception as exc:
            return AuthorizationDecision(denial=PCMAuthorizationDenial(
                PCMDenialCode.AUTHORIZATION_FAILED, f"{type(exc).__name__}: {exc}"))

    def _require_grant(self, grant: Any) -> _GrantState:
        if not isinstance(grant, ProductionPCMGrant) or getattr(grant, "_owner", None) is not self._owner:
            raise PCMGrantError("grant_not_found", "grant was not minted by this production authorizer")
        state = self._grants.get(grant.grant_id)
        if state is None or state.grant is not grant:
            raise PCMGrantError("grant_not_found", "grant is unknown to this authorizer")
        return state

    def _snapshot(self, state: _GrantState) -> GrantSnapshot:
        active = len(state.permits)
        return GrantSnapshot(
            grant_id=state.grant.grant_id, policy_version=POLICY_VERSION,
            lifecycle=state.lifecycle, active_epochs=active,
            activity="ACTIVE" if active else "IDLE", generation=state.generation, plan_id=state.plan_id,
            sequence_id=state.sequence_id, project_digest=state.project_digest,
            runtime_manifest_sha256=state.runtime_manifest_sha256,
            media=state.media, lock_count=sum(1 for lock in state.locks if lock.handle is not None),
            revocation_reason=state.revocation_reason,
        )

    def snapshot(self, grant: ProductionPCMGrant) -> GrantSnapshot:
        with self._lock:
            return self._snapshot(self._require_grant(grant))

    def _begin_revoke_locked(self, state: _GrantState, reason: str) -> None:
        if state.lifecycle == "CLOSED":
            return
        if state.lifecycle == "OPEN":
            state.lifecycle = "REVOKING"
            state.generation += 1
        if state.revocation_reason is None:
            state.revocation_reason = reason
        if not state.permits:
            self._close_locks_locked(state)

    def _close_locks_locked(self, state: _GrantState) -> None:
        if state.lifecycle != "CLOSED":
            state.lifecycle = "CLOSED"
            state.generation += 1
        for lock in state.locks:
            lock.close()

    def revoke(self, grant: ProductionPCMGrant, *, reason: str = "revoked_by_owner") -> GrantSnapshot:
        with self._lock:
            state = self._require_grant(grant)
            self._begin_revoke_locked(state, reason)
            return self._snapshot(state)

    def _require_ticket(self, ticket: Any) -> _TicketState:
        if not isinstance(ticket, EpochVerificationTicket) or getattr(ticket, "_owner", None) is not self._owner:
            raise PCMGrantError("ticket_not_found", "verification ticket was not minted by this authorizer")
        record = self._tickets.get(ticket.ticket_id)
        if record is None or record.ticket is not ticket:
            raise PCMGrantError("ticket_not_found", "verification ticket is unknown to this authorizer")
        return record

    @staticmethod
    def _ticket_expired(record: _TicketState, now: float | None = None) -> bool:
        return (time.monotonic() if now is None else now) > record.expires_at

    def prepare_epoch_verification(self, grant: ProductionPCMGrant, *, request_id: object = None,
                                   ttl_seconds: float | None = None) -> EpochVerificationTicket:
        """Take a short lock snapshot for one background verification; no permit yet."""
        ttl = DEFAULT_VERIFICATION_TICKET_TTL_S if ttl_seconds is None else float(ttl_seconds)
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl_seconds must be a finite positive number")
        with self._lock:
            state = self._require_grant(grant)
            if state.lifecycle != "OPEN":
                raise PCMGrantError("grant_not_open", f"cannot prepare epoch from a {state.lifecycle} grant")
            now = time.monotonic()
            self._prune_verification_tickets_locked(now, reserve=1)
            if len(self._tickets) >= MAX_VERIFICATION_TICKET_STATES:
                raise PCMGrantError(
                    "verification_capacity_exhausted",
                    "all verification ticket slots are occupied by in-flight verifications",
                )
            ticket = EpochVerificationTicket(self._owner, uuid.uuid4().hex, state.grant.grant_id,
                                             request_id, state.generation, now, now + ttl)
            self._tickets[ticket.ticket_id] = _TicketState(
                ticket=ticket, grant_id=state.grant.grant_id, request_id=request_id,
                grant_generation=state.generation, runtime_manifest_sha256=state.runtime_manifest_sha256,
                project_digest=state.project_digest, plan_id=state.plan_id,
                created_at=now, expires_at=now + ttl,
            )
            return ticket

    def _prune_verification_tickets_locked(self, now: float | None = None, *, reserve: int = 0) -> None:
        """Bound terminal ticket tombstones without ever evicting in-flight work."""
        now = time.monotonic() if now is None else now
        for ticket_id, record in list(self._tickets.items()):
            if record.status != "VERIFYING" and now > record.expires_at + VERIFICATION_TICKET_RETENTION_S:
                del self._tickets[ticket_id]
        target = max(0, MAX_VERIFICATION_TICKET_STATES - reserve)
        overflow = len(self._tickets) - target
        if overflow <= 0:
            return
        victims = sorted(
            ((ticket_id, record) for ticket_id, record in self._tickets.items()
             if record.status != "VERIFYING"),
            key=lambda item: item[1].expires_at,
        )
        for ticket_id, _record in victims[:overflow]:
            del self._tickets[ticket_id]

    def verify_epoch_verification(self, ticket: EpochVerificationTicket, *,
                                  is_cancelled=None) -> None:
        """Run the expensive closure/permission checks without holding the authorizer lock.

        A successful return only marks the ticket VERIFIED.  It does not issue
        a permit or make it valid to start a Worker.
        """
        with self._lock:
            record = self._require_ticket(ticket)
            state = self._require_grant_by_id(record.grant_id)
            if record.status == "VERIFYING":
                raise PCMGrantError("ticket_in_use", "verification ticket is already being verified")
            if record.status != "PREPARED":
                raise PCMGrantError("ticket_not_prepared", f"verification ticket is {record.status}")
            now = time.monotonic()
            if self._ticket_expired(record, now):
                record.status = "EXPIRED"; record.reason = "ticket_expired"
                raise PCMGrantError("ticket_expired", "verification ticket expired before verification")
            if state.generation != record.grant_generation:
                record.status = "REJECTED"; record.reason = "grant_generation_changed"
                raise PCMGrantError("grant_generation_changed", "grant generation changed since ticket preparation")
            if state.lifecycle != "OPEN":
                record.status = "REJECTED"; record.reason = "grant_not_open"
                raise PCMGrantError("grant_not_open", f"grant is {state.lifecycle}")
            record.status = "VERIFYING"
            expected_generation = record.grant_generation
            locks = tuple(state.locks)

        def cancelled() -> bool:
            return bool(callable(is_cancelled) and is_cancelled())

        try:
            if cancelled():
                raise PCMGrantError("verification_cancelled", "verification was cancelled before heavy checks")
            try:
                _validate_environment(self._runtime)
            except _Deny as exc:
                # Preserve the synchronous acquire_epoch contract: a failed
                # environment revalidation revokes the grant's future ability
                # to issue permits.  Existing active permits remain untouched.
                with self._lock:
                    record.status = "REJECTED"; record.reason = exc.code.value
                    self._begin_revoke_locked(state, exc.code.value)
                    closed = state.lifecycle == "CLOSED"
                if closed:
                    raise PCMGrantError(exc.code.value, exc.message) from exc
                raise PCMGrantError("grant_revalidation_failed", exc.message) from exc
            except PCMGrantError:
                raise
            except BaseException as exc:
                with self._lock:
                    if record.status == "VERIFYING":
                        record.status = "REJECTED"; record.reason = "verification_exception"
                raise PCMGrantError("verification_failed", f"{type(exc).__name__}: {exc}") from exc
            if cancelled():
                raise PCMGrantError("verification_cancelled", "verification was cancelled after heavy checks")
            with self._lock:
                if record.status != "VERIFYING":
                    raise PCMGrantError("ticket_not_usable", f"ticket changed state during verification: {record.status}")
                if self._ticket_expired(record):
                    record.status = "EXPIRED"; record.reason = "ticket_expired"
                    raise PCMGrantError("ticket_expired", "verification ticket expired during verification")
                if state.generation != expected_generation:
                    record.status = "REJECTED"; record.reason = "grant_generation_changed"
                    raise PCMGrantError("grant_generation_changed", "grant generation changed during verification")
                if state.lifecycle != "OPEN":
                    record.status = "REJECTED"; record.reason = "grant_not_open"
                    raise PCMGrantError("grant_not_open", f"grant is {state.lifecycle}")
                if any(not lock.verify_identity() for lock in locks):
                    record.status = "REJECTED"; record.reason = "locked_media_identity_changed"
                    self._begin_revoke_locked(state, "locked_media_identity_changed")
                    if state.lifecycle == "CLOSED":
                        raise PCMGrantError("locked_media_identity_changed", "a locked media file no longer matches the grant")
                    raise PCMGrantError("grant_revalidation_failed", "a locked media file no longer matches the grant")
                record.status = "VERIFIED"; record.verified_at = time.monotonic(); record.reason = None
        except PCMGrantError as exc:
            with self._lock:
                if exc.code == "verification_cancelled":
                    if record.status == "VERIFYING":
                        record.status = "CANCELLED"; record.reason = exc.code
                elif record.status == "VERIFYING":
                    # Includes PCMGrantError raised by an injected validation
                    # dependency: never leave a ticket stuck in VERIFYING.
                    record.status = "REJECTED"; record.reason = exc.code
            raise
        except BaseException as exc:
            with self._lock:
                if record.status == "VERIFYING":
                    record.status = "REJECTED"; record.reason = "verification_exception"
            raise PCMGrantError("verification_failed", f"{type(exc).__name__}: {exc}") from exc

    def cancel_epoch_verification(self, ticket: EpochVerificationTicket, *,
                                  reason: str = "cancelled_before_verification") -> bool:
        """Move an unstarted PREPARED ticket to a terminal CANCELLED state.

        This is for a queued job that will never run.  It cannot interrupt or
        change a VERIFYING/VERIFIED/COMMITTED ticket; in those cases it returns
        False and leaves the existing state machine untouched.
        """
        with self._lock:
            record = self._require_ticket(ticket)
            if record.status != "PREPARED":
                return False
            record.status = "CANCELLED"; record.reason = reason
            return True

    def commit_epoch_verification(self, ticket: EpochVerificationTicket) -> EpochPermit:
        """Short-lock final admission: consume a VERIFIED ticket and issue a permit atomically."""
        with self._lock:
            record = self._require_ticket(ticket)
            state = self._require_grant_by_id(record.grant_id)
            if record.status == "COMMITTED":
                raise PCMGrantError("ticket_consumed", "verification ticket has already been consumed")
            if record.status == "EXPIRED" or self._ticket_expired(record):
                if record.status != "EXPIRED":
                    record.status = "EXPIRED"; record.reason = "ticket_expired"
                raise PCMGrantError("ticket_expired", "verification ticket expired before commit")
            if record.status != "VERIFIED":
                raise PCMGrantError("ticket_not_verified", f"verification ticket is {record.status}, not VERIFIED")
            if state.generation != record.grant_generation:
                record.status = "REJECTED"; record.reason = "grant_generation_changed"
                raise PCMGrantError("grant_generation_changed", "grant generation changed since verification")
            if state.lifecycle != "OPEN":
                record.status = "REJECTED"; record.reason = "grant_not_open"
                raise PCMGrantError("grant_not_open", f"grant is {state.lifecycle}")
            if self._runtime.manifest_sha256 != record.runtime_manifest_sha256:
                record.status = "REJECTED"; record.reason = "runtime_manifest_changed"
                raise PCMGrantError("grant_generation_changed", "runtime closure identity differs from ticket")
            if any(not lock.verify_identity() for lock in state.locks):
                record.status = "REJECTED"; record.reason = "locked_media_identity_changed"
                self._begin_revoke_locked(state, "locked_media_identity_changed")
                raise PCMGrantError("grant_revalidation_failed", "a locked media file no longer matches the grant")
            record.status = "COMMITTED"; record.consumed_at = time.monotonic()
            state.generation += 1
            state.next_epoch += 1
            permit = EpochPermit(self._owner, uuid.uuid4().hex, state.grant.grant_id, state.next_epoch)
            state.permits[permit.permit_id] = permit
            return permit

    def acquire_epoch(self, grant: ProductionPCMGrant) -> EpochPermit:
        """Synchronous compatibility entry; internally prepare -> verify -> commit."""
        ticket = self.prepare_epoch_verification(grant)
        self.verify_epoch_verification(ticket)
        return self.commit_epoch_verification(ticket)

    def _validate_cleanup(self, permit: EpochPermit, evidence: CleanupEvidence) -> None:
        if evidence.permit_id != permit.permit_id:
            raise PCMGrantError("cleanup_evidence_mismatch", "cleanup evidence is for a different permit")
        if evidence.cleanup_error is not None:
            raise PCMGrantError("cleanup_not_confirmed", "cleanup_error is present")
        if evidence.worker_started:
            if not isinstance(evidence.worker_returncode, int) or isinstance(evidence.worker_returncode, bool):
                raise PCMGrantError("cleanup_not_confirmed", "started worker has no exit code")
        elif evidence.worker_returncode is not None:
            raise PCMGrantError("cleanup_not_confirmed", "non-started worker has a returncode")
        for name in ("worker_exited", "reader_exited", "coordinator_exited", "ffplay_exited",
                     "pipe_closed", "handle_closed", "lease_cleanup_ok"):
            if getattr(evidence, name) is not True:
                raise PCMGrantError("cleanup_not_confirmed", f"{name} is not confirmed")

    def release_permit(self, permit: EpochPermit, evidence: CleanupEvidence) -> GrantSnapshot:
        with self._lock:
            if not isinstance(permit, EpochPermit) or getattr(permit, "_owner", None) is not self._owner:
                raise PCMGrantError("permit_not_found", "permit was not minted by this authorizer")
            if not isinstance(evidence, CleanupEvidence):
                raise PCMGrantError("cleanup_not_confirmed", "cleanup evidence must be a CleanupEvidence record")
            state = self._require_grant_by_id(permit.grant_id)
            if permit.permit_id not in state.permits:
                # Idempotent release: same permit with valid evidence is accepted
                # only if it was previously released for this same grant.
                if permit.grant_id == state.grant.grant_id and evidence.permit_id == permit.permit_id:
                    self._validate_cleanup(permit, evidence)
                    return self._snapshot(state)
                raise PCMGrantError("permit_not_found", "permit is unknown to this grant")
            self._validate_cleanup(permit, evidence)
            state.permits.pop(permit.permit_id)
            self._launched_permits.discard(permit.permit_id)
            if state.lifecycle == "REVOKING" and not state.permits:
                self._close_locks_locked(state)
            return self._snapshot(state)

    def release_unstarted_permit(self, permit: EpochPermit, *, reason: str = "controller_takeover_failed") -> GrantSnapshot:
        """Return a freshly issued permit when the Controller never took ownership.

        Once ``authorization_for_stream_start`` has authorized that permit for a
        Worker launch, this path is forbidden: only real cleanup evidence may
        return the permit after that point.
        """
        with self._lock:
            if not isinstance(permit, EpochPermit) or getattr(permit, "_owner", None) is not self._owner:
                raise PCMGrantError("permit_not_found", "permit was not minted by this authorizer")
            state = self._require_grant_by_id(permit.grant_id)
            if permit.permit_id not in state.permits:
                raise PCMGrantError("permit_not_active", "permit is not active")
            if permit.permit_id in self._launched_permits:
                raise PCMGrantError("permit_may_be_started",
                                    "permit has already been authorized for stream start; cleanup evidence is required")
            state.permits.pop(permit.permit_id)
            self._launched_permits.discard(permit.permit_id)
            if state.lifecycle == "REVOKING" and not state.permits:
                self._close_locks_locked(state)
            return self._snapshot(state)

    def validate_unstarted_permit_for_handoff(self, permit: EpochPermit,
                                             grant: ProductionPCMGrant) -> None:
        """Read-only short-lock check for handing an unlaunched permit to playback.

        It never consumes/cancels a ticket, changes a grant generation or
        active_epochs, or marks the permit as launched.  Stream-start validation
        remains the final launch authority.
        """
        with self._lock:
            state = self._require_grant(grant)
            if not isinstance(permit, EpochPermit) or getattr(permit, "_owner", None) is not self._owner:
                raise PCMGrantError("permit_not_found", "permit was not minted by this authorizer")
            if permit.grant_id != state.grant.grant_id:
                raise PCMGrantError("permit_wrong_grant", "permit belongs to a different grant")
            if state.lifecycle != "OPEN":
                raise PCMGrantError("grant_not_open", f"cannot hand off permit from a {state.lifecycle} grant")
            if permit.permit_id not in state.permits:
                raise PCMGrantError("permit_not_active", "permit is not active")
            if permit.permit_id in self._launched_permits:
                raise PCMGrantError("permit_may_be_started",
                                    "permit has already been authorized for stream start")

    def validate_grant_context(self, grant: ProductionPCMGrant, *, project: Any,
                               sequence_id: str | None = None,
                               base_dir: str | os.PathLike[str] | None = None,
                               placeholder_path: str | os.PathLike[str] | None = None) -> GrantSnapshot:
        """Validate a Grant against its original canonical project context.

        Read-only. The authoritative content identity is the Authorizer's bound
        ``GrantSnapshot.project_digest``; callers must not re-hash a separately
        canonicalized project and assume it is the same identity.
        """
        with self._lock:
            state = self._require_grant(grant)
            try:
                actual_snapshot = project.to_json()
            except Exception as exc:
                raise PCMGrantError("project_context_invalid",
                                    f"cannot canonicalize project: {type(exc).__name__}: {exc}") from exc
            if actual_snapshot != state.project_snapshot:
                raise PCMGrantError("project_context_mismatch",
                                    "project differs from the grant's canonical snapshot")
            if sequence_id is not None and state.sequence_id != sequence_id:
                raise PCMGrantError("sequence_changed", "sequence differs from the authorized sequence")
            if base_dir is not None:
                actual_base = str(Path(base_dir).expanduser().resolve())
                if actual_base != state.base_dir:
                    raise PCMGrantError("base_dir_changed", "base_dir differs from the authorized snapshot")
            actual_placeholder = None if placeholder_path is None else str(
                Path(placeholder_path).expanduser().resolve())
            if actual_placeholder != state.placeholder_path:
                raise PCMGrantError("placeholder_changed", "placeholder path differs from the authorized snapshot")
            return self._snapshot(state)

    def _require_grant_by_id(self, grant_id: str) -> _GrantState:
        state = self._grants.get(grant_id)
        if state is None:
            raise PCMGrantError("grant_not_found", "grant is unknown to this authorizer")
        return state

    def authorization_for_stream_start(self, permit: EpochPermit, *, project: Any,
                                       base_dir: str | os.PathLike[str] | None = None,
                                       placeholder_path: str | os.PathLike[str] | None = None) -> Any:
        """Trusted-adapter bridge to the low-level Worker; the permit is the authority."""
        from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization
        with self._lock:
            if not isinstance(permit, EpochPermit) or permit._owner is not self._owner:
                raise PCMGrantError("permit_not_found", "permit was not minted by this authorizer")
            state = self._require_grant_by_id(permit.grant_id)
            if permit.permit_id not in state.permits:
                raise PCMGrantError("permit_not_active", "permit has already been released")
            if state.lifecycle == "CLOSED":
                raise PCMGrantError("grant_closed", "cannot use a permit from a closed grant")
            try:
                if project.to_json() != state.project_snapshot:
                    raise PCMGrantError("project_changed", "project no longer matches the grant's canonical snapshot")
            except PCMGrantError:
                raise
            except Exception as exc:
                raise PCMGrantError("project_changed", f"cannot compare project snapshot: {type(exc).__name__}: {exc}") from exc
            actual_base = Path(base_dir).expanduser().resolve() if base_dir is not None else Path.cwd().resolve()
            if str(actual_base) != state.base_dir:
                raise PCMGrantError("base_dir_changed", "base_dir differs from the authorized snapshot")
            actual_placeholder = None if placeholder_path is None else str(Path(placeholder_path).expanduser().resolve())
            if actual_placeholder != state.placeholder_path:
                raise PCMGrantError("placeholder_changed", "placeholder path differs from the authorized snapshot")
            self._launched_permits.add(permit.permit_id)
            profiles = tuple(sorted({m.profile for m in state.media if m.role == "audio"}))
            return AudioDecodeAuthorization(
                state.plan_id, profiles or ("pcm_s16le",),
                f"ProductionPCMAuthorizer {POLICY_VERSION} grant={state.grant.grant_id} permit={permit.permit_id}",
            )


__all__ = [
    "AAC_LC_DESCRIPTOR", "AuthorizationDecision", "CleanupEvidence", "EpochPermit",
    "EpochVerificationTicket", "DEFAULT_VERIFICATION_TICKET_TTL_S",
    "FROZEN_POLICY", "GrantSnapshot", "MediaBinding", "PCMAuthorizationDenial",
    "PCMDenialCode", "PCMGrantError", "POLICY_VERSION", "ProductionPCMAuthorizer",
    "ProductionPCMGrant", "SUPPORTED_FPS", "VERIFIED_AAC_ASSETS", "VerifiedAACAsset",
]
