"""Phase 1.7.5 canonical project/sequence/track skeleton commands."""
from __future__ import annotations
from copy import deepcopy
from .project import FrameRate, Project, ProjectSettings, Sequence, Track, TrackKind, new_id


class ProjectLifecycleError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _default_tracks() -> list[Track]:
    return [
        Track(id=new_id("track"), name="V1", kind=TrackKind.VIDEO),
        Track(id=new_id("track"), name="A1", kind=TrackKind.AUDIO),
    ]


def create_blank_project(name: str) -> Project:
    if not isinstance(name, str) or not name.strip():
        raise ProjectLifecycleError("invalid_name", "project name must not be empty")
    settings = ProjectSettings()
    sequence = Sequence(
        id=new_id("sequence"), name="Sequence 01", frame_rate=FrameRate(settings.frame_rate.num, settings.frame_rate.den),
        width=settings.width, height=settings.height, audio_sample_rate=settings.audio_sample_rate, tracks=_default_tracks(),
    )
    project = Project(id=new_id("project"), name=name.strip(), settings=settings, media_assets=[], sequences=[sequence], active_sequence_id=sequence.id)
    project.validate()
    return project


def create_sequence(project: Project, name: str | None = None) -> tuple[Project, str]:
    draft = deepcopy(project)
    number = len(draft.sequences) + 1
    while any(s.name == f"Sequence {number:02}" for s in draft.sequences):
        number += 1
    seq_name = name.strip() if isinstance(name, str) and name.strip() else f"Sequence {number:02}"
    settings = draft.settings
    sequence = Sequence(
        id=new_id("sequence"), name=seq_name, frame_rate=FrameRate(settings.frame_rate.num, settings.frame_rate.den),
        width=settings.width, height=settings.height, audio_sample_rate=settings.audio_sample_rate, tracks=_default_tracks(),
    )
    draft.sequences.append(sequence)
    draft.active_sequence_id = sequence.id
    draft.validate()
    return draft, sequence.id


def activate_sequence(project: Project, sequence_id: str) -> tuple[Project, bool]:
    if project.active_sequence_id == sequence_id and any(s.id == sequence_id for s in project.sequences):
        return project, False
    if not any(s.id == sequence_id for s in project.sequences):
        raise ProjectLifecycleError("unknown_sequence", f"unknown sequence {sequence_id!r}")
    draft = deepcopy(project)
    draft.active_sequence_id = sequence_id
    draft.validate()
    return draft, True


def add_track(project: Project, sequence_id: str, kind: str, name: str | None = None) -> tuple[Project, str]:
    try:
        track_kind = TrackKind(kind)
    except ValueError as exc:
        raise ProjectLifecycleError("invalid_track_kind", "track kind must be video or audio") from exc
    draft = deepcopy(project)
    sequence = next((s for s in draft.sequences if s.id == sequence_id), None)
    if sequence is None:
        raise ProjectLifecycleError("unknown_sequence", f"unknown sequence {sequence_id!r}")
    prefix = "V" if track_kind is TrackKind.VIDEO else "A"
    count = len(sequence.video_tracks if track_kind is TrackKind.VIDEO else sequence.audio_tracks) + 1
    while any(t.name == f"{prefix}{count}" for t in sequence.tracks):
        count += 1
    track_name = name.strip() if isinstance(name, str) and name.strip() else f"{prefix}{count}"
    track = Track(id=new_id("track"), name=track_name, kind=track_kind)
    sequence.tracks.append(track)
    draft.validate()
    return draft, track.id


def set_track_locked(project: Project, sequence_id: str, track_id: str,
                     locked: object) -> tuple[Project, bool]:
    """Set the authoritative edit-permission lock on a track (idempotent)."""
    if not isinstance(locked, bool):
        raise ProjectLifecycleError("invalid_command", "locked must be a boolean")
    sequence = next((s for s in project.sequences if s.id == sequence_id), None)
    if sequence is None:
        raise ProjectLifecycleError("unknown_sequence", f"unknown sequence {sequence_id!r}")
    track = next((t for t in sequence.tracks if t.id == track_id), None)
    if track is None:
        raise ProjectLifecycleError("unknown_track", f"unknown track {track_id!r}")
    if track.locked == locked:
        return project, False
    draft = deepcopy(project)
    draft_sequence = next(s for s in draft.sequences if s.id == sequence_id)
    draft_track = next(t for t in draft_sequence.tracks if t.id == track_id)
    draft_track.locked = locked
    draft.validate()
    return draft, True


def set_track_enabled(project: Project, sequence_id: str, track_id: str,
                      enabled: object) -> tuple[Project, bool]:
    """Set the authoritative media-presentation enabled flag (idempotent)."""
    if not isinstance(enabled, bool):
        raise ProjectLifecycleError("invalid_command", "enabled must be a boolean")
    sequence = next((s for s in project.sequences if s.id == sequence_id), None)
    if sequence is None:
        raise ProjectLifecycleError("unknown_sequence", f"unknown sequence {sequence_id!r}")
    track = next((t for t in sequence.tracks if t.id == track_id), None)
    if track is None:
        raise ProjectLifecycleError("unknown_track", f"unknown track {track_id!r}")
    if track.enabled == enabled:
        return project, False
    draft = deepcopy(project)
    draft_sequence = next(s for s in draft.sequences if s.id == sequence_id)
    draft_track = next(t for t in draft_sequence.tracks if t.id == track_id)
    draft_track.enabled = enabled
    draft.validate()
    return draft, True


def remove_track(project: Project, sequence_id: str, track_id: str) -> Project:
    draft = deepcopy(project)
    sequence = next((s for s in draft.sequences if s.id == sequence_id), None)
    if sequence is None:
        raise ProjectLifecycleError("unknown_sequence", f"unknown sequence {sequence_id!r}")
    track = next((t for t in sequence.tracks if t.id == track_id), None)
    if track is None:
        raise ProjectLifecycleError("unknown_track", f"unknown track {track_id!r}")
    if track.locked:
        raise ProjectLifecycleError(
            "track_locked",
            f"track {track.name or track.id!r} is locked; unlock it before removing it",
        )
    if track.clips:
        raise ProjectLifecycleError("track_not_empty", f"track {track.name or track.id!r} still contains {len(track.clips)} clip(s); remove those clips first")
    sequence.tracks.remove(track)
    draft.validate()
    return draft
