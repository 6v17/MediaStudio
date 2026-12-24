"""Structural eligibility and immutable planning for lightweight audio export.

Phase 1.8.4-7A only. This module does not import MLT, start workers, create
placeholder media, compile graphs or write caches. It classifies a canonical
Project without mutating it and produces a value-only plan for a future audio
export builder.

The plan is a *structural* gate. Decode-profile/codec authorization (including
the known AAC priming caveat) and media-file/placeholder availability remain
explicit runtime preconditions for the later builder/session.
"""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
import hashlib
import json
from pathlib import Path

from mediastudio.core.project import (
    CURRENT_SCHEMA_VERSION,
    Clip,
    FrameRate,
    MediaAsset,
    Project,
    ProjectSettings,
    Sequence,
    Track,
    TrackKind,
    Transition,
)

PLANNER_SCHEMA = "mediastudio.audio-export-plan.v1"
MODEL_SHAPE_VERSION = "phase1846-v1"


class AudioExportMode(str, Enum):
    S1_AUDIO_ONLY = "s1_audio_only"
    S2_VIDEO_PLACEHOLDER = "s2_video_placeholder"
    SILENT = "silent"
    UNSUPPORTED = "unsupported"


class AudioExportReason(str, Enum):
    S1_PURE_AUDIO = "s1_pure_audio"
    S2_REAL_VIDEO = "s2_real_video"
    SILENT_NO_AUDIO_TRACKS = "silent_no_audio_tracks"
    UNSUPPORTED_MODEL_SHAPE = "unsupported_model_shape"
    UNSUPPORTED_SCHEMA_VERSION = "unsupported_schema_version"
    UNSUPPORTED_PROJECT_SERIALIZATION = "unsupported_project_serialization"
    INVALID_PROJECT = "invalid_project"
    SEQUENCE_NOT_FOUND = "sequence_not_found"
    SEQUENCE_SELECTION_REQUIRED = "sequence_selection_required"
    NO_SEQUENCES = "no_sequences"
    UNSUPPORTED_AUDIO_SAMPLE_RATE = "unsupported_audio_sample_rate"
    UNSUPPORTED_AUDIO_TRACK_COUNT = "unsupported_audio_track_count"
    UNSUPPORTED_VIDEO_TRACK_COUNT = "unsupported_video_track_count"
    UNSUPPORTED_VIDEO_TRACK_ASSET = "unsupported_video_track_asset"
    UNSUPPORTED_AUDIO_TRACK_ASSET = "unsupported_audio_track_asset"


@dataclass(frozen=True)
class AudioExportPolicy:
    """Conservative structural whitelist, overridable explicitly by callers.

    Counts are not model limits; they are limits of the existing independent
    evidence. Raising them is a policy decision that needs new tests/evidence.
    """

    allowed_sample_rates: frozenset[int] = frozenset({48_000})
    max_audio_tracks: int = 3
    max_video_tracks: int = 3

    def __post_init__(self) -> None:
        try:
            rates = frozenset(self.allowed_sample_rates)
        except TypeError as exc:
            raise TypeError("allowed_sample_rates must be an iterable of positive integers") from exc
        if not rates:
            raise ValueError("allowed_sample_rates must not be empty")
        for rate in rates:
            if type(rate) is not int:
                raise TypeError(f"allowed_sample_rates entries must be int, got {type(rate).__name__}")
            if rate <= 0:
                raise ValueError(f"allowed_sample_rates entries must be positive, got {rate}")
        for name in ("max_audio_tracks", "max_video_tracks"):
            value = getattr(self, name)
            if type(value) is not int:
                raise TypeError(f"{name} must be a positive int, got {type(value).__name__}")
            if value <= 0:
                raise ValueError(f"{name} must be positive, got {value}")
        # Normalize any caller-supplied set/list to a genuinely immutable copy.
        object.__setattr__(self, "allowed_sample_rates", rates)


@dataclass(frozen=True)
class AudioExportIssue:
    code: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "path": self.path, "message": self.message}


@dataclass(frozen=True)
class AudioExportEligibility:
    mode: AudioExportMode
    reason: AudioExportReason
    issues: tuple[AudioExportIssue, ...] = ()

    @property
    def audio_graph_eligible(self) -> bool:
        return self.mode in (AudioExportMode.S1_AUDIO_ONLY, AudioExportMode.S2_VIDEO_PLACEHOLDER)

    @property
    def is_silent(self) -> bool:
        return self.mode is AudioExportMode.SILENT

    @property
    def needs_legacy_fallback(self) -> bool:
        return self.mode is AudioExportMode.UNSUPPORTED

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode.value,
            "reason": self.reason.value,
            "issues": [issue.to_dict() for issue in self.issues],
        }


@dataclass(frozen=True)
class AudioExportPlan:
    """Immutable value plan; it holds no Project/list reference.

    ``source_digest`` is the canonical project JSON SHA-256. ``plan_id`` adds
    the selected sequence and planner/shape versions so it is safe to use as a
    future provenance input (it is not itself a cache key for PCM).
    """

    eligibility: AudioExportEligibility
    policy: AudioExportPolicy
    planner_schema: str
    model_shape_version: str
    source_digest: str | None
    plan_id: str
    sequence_id: str | None
    sequence_name: str | None
    fps_num: int | None
    fps_den: int | None
    total_frames: int | None
    sample_rate: int | None
    enabled_audio_track_ids: tuple[str, ...]
    enabled_video_track_ids: tuple[str, ...]
    ignored_video_track_ids: tuple[str, ...]
    audio_asset_ids: tuple[str, ...]
    video_asset_ids: tuple[str, ...]
    video_placeholder_required: bool
    max_video_source_out: int | None
    ignored_transition_ids: tuple[str, ...]
    files_checked: bool

    @property
    def mode(self) -> AudioExportMode:
        return self.eligibility.mode

    @property
    def reason(self) -> AudioExportReason:
        return self.eligibility.reason

    @property
    def audio_graph_eligible(self) -> bool:
        return self.eligibility.audio_graph_eligible

    @property
    def needs_legacy_fallback(self) -> bool:
        return self.eligibility.needs_legacy_fallback

    @property
    def runtime_preconditions(self) -> tuple[str, ...]:
        """Checks a later builder/session still has to pass before publishing."""

        if not self.audio_graph_eligible:
            return ()
        checks: list[str] = []
        if not self.files_checked:
            checks.append("media_files_accessible")
        checks.append("decode_profile_authorized")
        if self.video_placeholder_required:
            checks.append("video_placeholder_materializable")
        return tuple(checks)

    def to_dict(self) -> dict[str, object]:
        return {
            "eligibility": self.eligibility.to_dict(),
            "policy": {
                "allowed_sample_rates": sorted(self.policy.allowed_sample_rates),
                "max_audio_tracks": self.policy.max_audio_tracks,
                "max_video_tracks": self.policy.max_video_tracks,
            },
            "planner_schema": self.planner_schema,
            "model_shape_version": self.model_shape_version,
            "source_digest": self.source_digest,
            "plan_id": self.plan_id,
            "sequence_id": self.sequence_id,
            "sequence_name": self.sequence_name,
            "fps_num": self.fps_num,
            "fps_den": self.fps_den,
            "total_frames": self.total_frames,
            "sample_rate": self.sample_rate,
            "enabled_audio_track_ids": list(self.enabled_audio_track_ids),
            "enabled_video_track_ids": list(self.enabled_video_track_ids),
            "ignored_video_track_ids": list(self.ignored_video_track_ids),
            "audio_asset_ids": list(self.audio_asset_ids),
            "video_asset_ids": list(self.video_asset_ids),
            "video_placeholder_required": self.video_placeholder_required,
            "max_video_source_out": self.max_video_source_out,
            "ignored_transition_ids": list(self.ignored_transition_ids),
            "files_checked": self.files_checked,
            "runtime_preconditions": list(self.runtime_preconditions),
        }


_EXPECTED_FIELDS: dict[type, tuple[str, ...]] = {
    Project: ("name", "settings", "media_assets", "sequences", "active_sequence_id", "id", "schema_version"),
    ProjectSettings: ("width", "height", "frame_rate", "audio_sample_rate"),
    FrameRate: ("num", "den"),
    Sequence: ("name", "frame_rate", "width", "height", "audio_sample_rate", "tracks", "transitions", "id"),
    Track: ("kind", "id", "name", "clips", "enabled", "locked"),
    Clip: ("asset_id", "timeline_start", "source_in", "source_out", "name", "id", "transform"),
    MediaAsset: ("id", "name", "path", "duration_frames", "frame_rate", "width", "height", "has_audio", "kind"),
    Transition: ("from_clip_id", "to_clip_id", "kind", "duration_frames", "id"),
}


def _shape_issues(project: object) -> list[AudioExportIssue]:
    issues: list[AudioExportIssue] = []

    def check(obj: object, cls: type, path: str) -> bool:
        if type(obj) is not cls or not is_dataclass(obj):
            issues.append(AudioExportIssue(
                AudioExportReason.UNSUPPORTED_MODEL_SHAPE.value, path,
                f"expected exact {cls.__name__}, got {type(obj).__name__}",
            ))
            return False
        names = tuple(item.name for item in fields(cls))
        expected = _EXPECTED_FIELDS[cls]
        if names != expected:
            issues.append(AudioExportIssue(
                AudioExportReason.UNSUPPORTED_MODEL_SHAPE.value, path,
                f"unaudited {cls.__name__} field shape: expected {expected}, got {names}",
            ))
            return False
        return True

    if not check(project, Project, "project") or not isinstance(project, Project):
        return issues
    if not check(project.settings, ProjectSettings, "project.settings"):
        return issues
    if not check(project.settings.frame_rate, FrameRate, "project.settings.frame_rate"):
        return issues
    if not isinstance(project.media_assets, list):
        issues.append(AudioExportIssue(AudioExportReason.UNSUPPORTED_MODEL_SHAPE.value, "project.media_assets", "expected list"))
        return issues
    if not isinstance(project.sequences, list):
        issues.append(AudioExportIssue(AudioExportReason.UNSUPPORTED_MODEL_SHAPE.value, "project.sequences", "expected list"))
        return issues
    for ai, asset in enumerate(project.media_assets):
        ap = f"project.media_assets[{ai}]"
        if not check(asset, MediaAsset, ap):
            continue
        check(asset.frame_rate, FrameRate, ap + ".frame_rate")
    for si, sequence in enumerate(project.sequences):
        sp = f"project.sequences[{si}]"
        if not check(sequence, Sequence, sp):
            continue
        check(sequence.frame_rate, FrameRate, sp + ".frame_rate")
        if not isinstance(sequence.tracks, list):
            issues.append(AudioExportIssue(AudioExportReason.UNSUPPORTED_MODEL_SHAPE.value, sp + ".tracks", "expected list"))
            continue
        if not isinstance(sequence.transitions, list):
            issues.append(AudioExportIssue(AudioExportReason.UNSUPPORTED_MODEL_SHAPE.value, sp + ".transitions", "expected list"))
            continue
        for ti, track in enumerate(sequence.tracks):
            tp = f"{sp}.tracks[{ti}]"
            if not check(track, Track, tp):
                continue
            if not isinstance(track.kind, TrackKind):
                issues.append(AudioExportIssue(AudioExportReason.UNSUPPORTED_MODEL_SHAPE.value, tp + ".kind", "expected TrackKind"))
            if not isinstance(track.clips, list):
                issues.append(AudioExportIssue(AudioExportReason.UNSUPPORTED_MODEL_SHAPE.value, tp + ".clips", "expected list"))
                continue
            for ci, clip in enumerate(track.clips):
                check(clip, Clip, f"{tp}.clips[{ci}]")
        for xi, transition in enumerate(sequence.transitions):
            check(transition, Transition, f"{sp}.transitions[{xi}]")
    return issues


def _select_sequence(project: Project, sequence_id: str | None) -> tuple[Sequence | None, AudioExportIssue | None]:
    if sequence_id is not None:
        for sequence in project.sequences:
            if sequence.id == sequence_id:
                return sequence, None
        return None, AudioExportIssue(AudioExportReason.SEQUENCE_NOT_FOUND.value, "sequence_id", f"unknown sequence {sequence_id!r}")
    if project.active_sequence_id is not None:
        for sequence in project.sequences:
            if sequence.id == project.active_sequence_id:
                return sequence, None
        return None, AudioExportIssue(AudioExportReason.SEQUENCE_NOT_FOUND.value, "active_sequence_id", f"unknown sequence {project.active_sequence_id!r}")
    if len(project.sequences) == 1:
        return project.sequences[0], None
    if not project.sequences:
        return None, AudioExportIssue(AudioExportReason.NO_SEQUENCES.value, "project.sequences", "project has no sequences")
    return None, AudioExportIssue(AudioExportReason.SEQUENCE_SELECTION_REQUIRED.value, "sequence_id", "multiple sequences and no active/explicit selection")


def _make_plan_id(shape_version: str, source_digest: str | None, sequence_id: str | None, mode: AudioExportMode, reason: AudioExportReason, policy: AudioExportPolicy) -> str:
    payload = {"planner_schema": PLANNER_SCHEMA, "model_shape_version": shape_version, "source_digest": source_digest, "sequence_id": sequence_id, "mode": mode.value, "reason": reason.value, "policy": {"allowed_sample_rates": sorted(policy.allowed_sample_rates), "max_audio_tracks": policy.max_audio_tracks, "max_video_tracks": policy.max_video_tracks}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def plan_audio_export(
    project: Project,
    *,
    sequence_id: str | None = None,
    base_dir: str | Path | None = None,
    check_files: bool = False,
    policy: AudioExportPolicy | None = None,
) -> AudioExportPlan:
    """Classify *project* and return an immutable structural plan.

    Never mutates the Project. Invalid/unsupported inputs return an
    ``UNSUPPORTED`` plan with stable reason codes; this function does not raise
    renderer errors. Codec/decode-profile and placeholder availability are
    deliberately deferred to runtime_preconditions for the later builder.
    """

    policy = policy if policy is not None else AudioExportPolicy()
    if not isinstance(policy, AudioExportPolicy):
        raise TypeError(f"policy must be AudioExportPolicy, got {type(policy).__name__}")
    issues = _shape_issues(project)
    shape_ok = not issues
    source_digest: str | None = None

    def value_plan(*, mode: AudioExportMode, reason: AudioExportReason, issues: tuple[AudioExportIssue, ...] = (), selected: Sequence | None = None, audio_tracks: tuple[Track, ...] = (), video_tracks: tuple[Track, ...] = (), ignored_video: tuple[str, ...] = ()) -> AudioExportPlan:
        seq = selected
        asset_by_id = {a.id: a for a in project.media_assets} if shape_ok else {}
        audio_asset_ids: list[str] = []
        video_asset_ids: list[str] = []
        for track in audio_tracks:
            for clip in track.clips:
                if clip.asset_id not in audio_asset_ids:
                    audio_asset_ids.append(clip.asset_id)
        for track in video_tracks:
            for clip in track.clips:
                if clip.asset_id not in video_asset_ids:
                    video_asset_ids.append(clip.asset_id)
        max_source_out = max((clip.source_out for track in video_tracks for clip in track.clips), default=None)
        placeholder = mode is AudioExportMode.S2_VIDEO_PLACEHOLDER
        selected_id = seq.id if seq is not None else (sequence_id if sequence_id is not None and any(s.id == sequence_id for s in project.sequences) else None) if shape_ok else None
        plan_id = _make_plan_id(MODEL_SHAPE_VERSION, source_digest, selected_id, mode, reason, policy)
        return AudioExportPlan(
            eligibility=AudioExportEligibility(mode=mode, reason=reason, issues=issues),
            policy=policy,
            planner_schema=PLANNER_SCHEMA,
            model_shape_version=MODEL_SHAPE_VERSION,
            source_digest=source_digest,
            plan_id=plan_id,
            sequence_id=selected_id,
            sequence_name=seq.name if seq is not None else None,
            fps_num=seq.frame_rate.num if seq is not None else None,
            fps_den=seq.frame_rate.den if seq is not None else None,
            total_frames=seq.duration_frames if seq is not None else None,
            sample_rate=seq.audio_sample_rate if seq is not None else None,
            enabled_audio_track_ids=tuple(t.id for t in audio_tracks),
            enabled_video_track_ids=tuple(t.id for t in video_tracks),
            ignored_video_track_ids=ignored_video,
            audio_asset_ids=tuple(audio_asset_ids),
            video_asset_ids=tuple(video_asset_ids),
            video_placeholder_required=placeholder,
            max_video_source_out=max_source_out,
            ignored_transition_ids=tuple(t.id for t in seq.transitions) if seq is not None else (),
            files_checked=bool(check_files),
        )

    if not shape_ok:
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.UNSUPPORTED_MODEL_SHAPE, issues=tuple(issues))
    assert isinstance(project, Project)  # shape gate above; helps type checkers
    if project.schema_version != CURRENT_SCHEMA_VERSION:
        issue = AudioExportIssue(AudioExportReason.UNSUPPORTED_SCHEMA_VERSION.value, "project.schema_version", f"expected {CURRENT_SCHEMA_VERSION}, got {project.schema_version!r}")
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.UNSUPPORTED_SCHEMA_VERSION, issues=(issue,))
    try:
        validation_issues = project.issues(check_files=check_files, base_dir=base_dir)
    except Exception as exc:
        issue = AudioExportIssue(AudioExportReason.INVALID_PROJECT.value, "project", f"project validation raised {type(exc).__name__}: {exc}")
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.INVALID_PROJECT, issues=(issue,))
    if validation_issues:
        issues = tuple(AudioExportIssue(AudioExportReason.INVALID_PROJECT.value, item.split(":", 1)[0], item) for item in validation_issues)
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.INVALID_PROJECT, issues=issues)
    # Compute the source digest only after model shape and content validation.
    # Values may still be malformed for JSON even when dataclass fields exist;
    # canonical serialization failure is reported as an explicit rejection.
    try:
        serialized = project.to_json()
        if not isinstance(serialized, str):
            raise TypeError(f"Project.to_json returned {type(serialized).__name__}")
        source_digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    except Exception as exc:
        issue = AudioExportIssue(AudioExportReason.UNSUPPORTED_PROJECT_SERIALIZATION.value, "project", f"canonical Project serialization failed: {type(exc).__name__}: {exc}")
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.UNSUPPORTED_PROJECT_SERIALIZATION, issues=(issue,))
    sequence, selection_issue = _select_sequence(project, sequence_id)
    if selection_issue is not None:
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason(selection_issue.code), issues=(selection_issue,))
    assert sequence is not None
    audio_tracks = tuple(t for t in sequence.tracks if t.kind is TrackKind.AUDIO and t.enabled and t.clips)
    video_tracks = tuple(t for t in sequence.tracks if t.kind is TrackKind.VIDEO and t.enabled and t.clips)
    ignored_video = tuple(t.id for t in sequence.tracks if t.kind is TrackKind.VIDEO and (not t.enabled or not t.clips))
    assets = {a.id: a for a in project.media_assets}
    # A non-empty enabled video track must reference actual video-bearing assets.
    malformed_video: list[AudioExportIssue] = []
    for track_index, track in enumerate(sequence.tracks):
        if track.kind is not TrackKind.VIDEO or not track.enabled or not track.clips:
            continue
        for clip_index, clip in enumerate(track.clips):
            asset = assets.get(clip.asset_id)
            if asset is None or asset.kind != "video" or asset.width <= 0 or asset.height <= 0:
                malformed_video.append(AudioExportIssue(AudioExportReason.UNSUPPORTED_VIDEO_TRACK_ASSET.value, f"sequences[{sequence.id}].tracks[{track_index}].clips[{clip_index}]", f"clip {clip.id!r} on enabled video track references non-video/invalid asset {clip.asset_id!r}"))
    if malformed_video:
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.UNSUPPORTED_VIDEO_TRACK_ASSET, issues=tuple(malformed_video), selected=sequence, audio_tracks=audio_tracks, video_tracks=(), ignored_video=ignored_video)
    if not audio_tracks:
        return value_plan(mode=AudioExportMode.SILENT, reason=AudioExportReason.SILENT_NO_AUDIO_TRACKS, selected=sequence, audio_tracks=(), video_tracks=video_tracks, ignored_video=ignored_video)
    malformed_audio: list[AudioExportIssue] = []
    for track_index, track in enumerate(sequence.tracks):
        if track.kind is not TrackKind.AUDIO or not track.enabled or not track.clips:
            continue
        for clip_index, clip in enumerate(track.clips):
            asset = assets.get(clip.asset_id)
            if asset is None or not asset.has_audio or asset.kind not in ("audio", "video"):
                malformed_audio.append(AudioExportIssue(AudioExportReason.UNSUPPORTED_AUDIO_TRACK_ASSET.value, f"sequences[{sequence.id}].tracks[{track_index}].clips[{clip_index}]", f"clip {clip.id!r} on enabled audio track references asset without supported audio stream {clip.asset_id!r}"))
    if malformed_audio:
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.UNSUPPORTED_AUDIO_TRACK_ASSET, issues=tuple(malformed_audio), selected=sequence, audio_tracks=audio_tracks, video_tracks=video_tracks, ignored_video=ignored_video)
    if sequence.audio_sample_rate not in policy.allowed_sample_rates:
        issue = AudioExportIssue(AudioExportReason.UNSUPPORTED_AUDIO_SAMPLE_RATE.value, "sequence.audio_sample_rate", f"sample rate {sequence.audio_sample_rate} is not in verified whitelist {sorted(policy.allowed_sample_rates)}")
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.UNSUPPORTED_AUDIO_SAMPLE_RATE, issues=(issue,), selected=sequence, audio_tracks=audio_tracks, video_tracks=video_tracks, ignored_video=ignored_video)
    if len(audio_tracks) > policy.max_audio_tracks:
        issue = AudioExportIssue(AudioExportReason.UNSUPPORTED_AUDIO_TRACK_COUNT.value, "sequence.tracks", f"{len(audio_tracks)} audible tracks exceed verified policy max {policy.max_audio_tracks}")
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.UNSUPPORTED_AUDIO_TRACK_COUNT, issues=(issue,), selected=sequence, audio_tracks=audio_tracks, video_tracks=video_tracks, ignored_video=ignored_video)
    if video_tracks and len(video_tracks) > policy.max_video_tracks:
        issue = AudioExportIssue(AudioExportReason.UNSUPPORTED_VIDEO_TRACK_COUNT.value, "sequence.tracks", f"{len(video_tracks)} enabled video tracks exceed verified policy max {policy.max_video_tracks}")
        return value_plan(mode=AudioExportMode.UNSUPPORTED, reason=AudioExportReason.UNSUPPORTED_VIDEO_TRACK_COUNT, issues=(issue,), selected=sequence, audio_tracks=audio_tracks, video_tracks=video_tracks, ignored_video=ignored_video)
    if video_tracks:
        return value_plan(mode=AudioExportMode.S2_VIDEO_PLACEHOLDER, reason=AudioExportReason.S2_REAL_VIDEO, selected=sequence, audio_tracks=audio_tracks, video_tracks=video_tracks, ignored_video=ignored_video)
    return value_plan(mode=AudioExportMode.S1_AUDIO_ONLY, reason=AudioExportReason.S1_PURE_AUDIO, selected=sequence, audio_tracks=audio_tracks, video_tracks=video_tracks, ignored_video=ignored_video)


def classify_audio_export(
    project: Project,
    *,
    sequence_id: str | None = None,
    base_dir: str | Path | None = None,
    check_files: bool = False,
    policy: AudioExportPolicy | None = None,
) -> AudioExportEligibility:
    """Convenience structural classification; see :func:`plan_audio_export`."""

    return plan_audio_export(project, sequence_id=sequence_id, base_dir=base_dir, check_files=check_files, policy=policy).eligibility


__all__ = [
    "MODEL_SHAPE_VERSION",
    "PLANNER_SCHEMA",
    "AudioExportEligibility",
    "AudioExportIssue",
    "AudioExportMode",
    "AudioExportPlan",
    "AudioExportPolicy",
    "AudioExportReason",
    "classify_audio_export",
    "plan_audio_export",
]
