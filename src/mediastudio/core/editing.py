"""Phase 1.3.3 authoritative edit commands for a canonical Project."""
from __future__ import annotations
from copy import deepcopy
from dataclasses import replace
from typing import Any, Mapping
from .project import Clip, ClipAudio, ClipTransform, Project, ProjectFormatError, Track


class EditCommandError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _int(value: Any, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise EditCommandError("invalid_command", f"{name} must be an integer")
    return value


def _end(clip: Clip) -> int:
    return clip.timeline_start + clip.source_out - clip.source_in


def _fit_fades(clip: Clip) -> None:
    """Cut both fades back to what fits in the clip, the fade-in first."""
    audio = clip.audio
    length = clip.source_duration_frames
    fade_in = min(audio.fade_in_frames, length)
    fade_out = min(audio.fade_out_frames, length - fade_in)
    if (fade_in, fade_out) != (audio.fade_in_frames, audio.fade_out_frames):
        clip.audio = replace(audio, fade_in_frames=fade_in, fade_out_frames=fade_out)


def _retract_fade(clip: Clip, end: str, cut: int) -> None:
    """Shorten the fade at ``end`` by the ``cut`` frames just removed there.

    The other fade stays, unless the two no longer fit in the clip; then it gives
    up what is left over.  Call it after the clip's new length is set.
    """
    audio = clip.audio
    if audio.is_default():
        return
    if end == "start":
        clip.audio = replace(audio, fade_in_frames=max(0, audio.fade_in_frames - cut))
    else:
        clip.audio = replace(audio, fade_out_frames=max(0, audio.fade_out_frames - cut))
    _fit_fades(clip)


def _check_clip_audio(audio: ClipAudio, clip: Clip, track: Track) -> None:
    if not audio.is_default() and track.kind.value == "video":
        raise EditCommandError(
            "audio_video_only", f"clip {clip.id!r} is on video track {track.name or track.id!r}; its sound is never played"
        )
    if audio.fade_in_frames + audio.fade_out_frames > clip.source_duration_frames:
        raise EditCommandError(
            "audio_fade_too_long",
            f"fades of {audio.fade_in_frames} + {audio.fade_out_frames} frames do not fit in clip {clip.id!r} "
            f"of {clip.source_duration_frames} frames",
        )


def _apply_move_clips(project: Project, sequence_id: str, command: Mapping[str, Any]) -> tuple[Project, bool]:
    draft = deepcopy(project)
    sequence = next((s for s in draft.sequences if s.id == sequence_id), None)
    if sequence is None:
        raise EditCommandError("unknown_sequence", f"unknown sequence {sequence_id!r}")
    raw_ids = command.get("clipIds")
    if not isinstance(raw_ids, list) or len(raw_ids) < 2:
        raise EditCommandError("invalid_command", "moveClips requires at least two clipIds")
    clip_ids: list[str] = []
    for value in raw_ids:
        if not isinstance(value, str) or not value:
            raise EditCommandError("invalid_command", "clipIds must contain non-empty strings")
        if value in clip_ids:
            raise EditCommandError("invalid_command", f"duplicate clip id in moveClips: {value!r}")
        clip_ids.append(value)
    delta = _int(command.get("deltaFrames"), "deltaFrames")
    by_id = {clip.id: (track, clip) for track in sequence.tracks for clip in track.clips}
    selected: list[tuple[str, Track, Clip]] = []
    for clip_id in clip_ids:
        found = by_id.get(clip_id)
        if found is None:
            raise EditCommandError("unknown_clip", f"unknown clip {clip_id!r}")
        selected.append((clip_id, found[0], found[1]))
    for _clip_id, track, _clip in selected:
        if track.locked:
            raise EditCommandError(
                "track_locked",
                f"track {track.name or track.id!r} is locked; unlock it before moving clips in a batch",
            )
    if delta == 0:
        return project, False
    for clip_id, _track, clip in selected:
        if clip.timeline_start + delta < 0:
            raise EditCommandError("invalid_frame", f"moveClips would move clip {clip_id!r} before frame 0")
    affected: list[Track] = []
    seen: set[int] = set()
    for _clip_id, track, clip in selected:
        clip.timeline_start += delta
        if id(track) not in seen:
            seen.add(id(track))
            affected.append(track)
    for track in affected:
        track.clips.sort(key=lambda c: (c.timeline_start, c.id))
    draft.validate()
    return draft, True


def apply_clip_edit(project: Project, sequence_id: str, command: Mapping[str, Any]) -> tuple[Project, bool]:
    """Return (new_project, changed). Invalid shapes raise; clamped no-ops return input."""
    kind = command.get("type")
    if kind not in (
        "moveClip", "moveClips", "trimClipStart", "trimClipEnd", "deleteClip", "splitClip",
        "addClip", "setClipTransform", "setClipAudio",
    ):
        raise EditCommandError("invalid_command", "unknown edit type")
    if kind == "moveClips":
        return _apply_move_clips(project, sequence_id, command)
    if kind == "addClip":
        draft = deepcopy(project)
        sequence = next((s for s in draft.sequences if s.id == sequence_id), None)
        if sequence is None:
            raise EditCommandError("unknown_sequence", f"unknown sequence {sequence_id!r}")
        asset_id, track_id = command.get("assetId"), command.get("trackId")
        new_id = command.get("newClipId")
        if not isinstance(new_id, str) or not new_id:
            raise EditCommandError("invalid_command", "addClip requires newClipId")
        if any(c.id == new_id for s in draft.sequences for t in s.tracks for c in t.clips):
            raise EditCommandError("duplicate_clip_id", f"clip id {new_id!r} already exists")
        if not isinstance(asset_id, str) or not isinstance(track_id, str):
            raise EditCommandError("invalid_command", "addClip requires assetId and trackId")
        source_asset = next((a for a in draft.media_assets if a.id == asset_id), None)
        destination = next((t for t in sequence.tracks if t.id == track_id), None)
        if source_asset is None:
            raise EditCommandError("unknown_asset", f"unknown media asset {asset_id!r}")
        if destination is None:
            raise EditCommandError("unknown_track", f"unknown track {track_id!r}")
        if destination.locked:
            raise EditCommandError(
                "track_locked",
                f"track {destination.name or destination.id!r} is locked; unlock it before adding clips",
            )
        if source_asset.frame_rate != sequence.frame_rate:
            raise EditCommandError("frame_rate_mismatch", f"asset is {source_asset.frame_rate}, sequence is {sequence.frame_rate} fps; v1 has no conform")
        if destination.kind.value == "audio" and not source_asset.has_audio:
            raise EditCommandError("audio_track_without_audio", "selected asset has no audio stream for an audio track")
        if destination.kind.value == "video" and source_asset.kind == "audio":
            raise EditCommandError("video_track_without_video", "audio-only asset cannot be placed on a video track")
        start = _int(command.get("timelineStart"), "timelineStart")
        if start < 0:
            raise EditCommandError("invalid_frame", "timelineStart must be >= 0")
        end = start + source_asset.duration_frames
        overlap = next((c for c in destination.clips if c.timeline_start < end and _end(c) > start), None)
        if overlap is not None:
            raise EditCommandError("clip_overlap", f"drop overlaps clip {overlap.id!r} at f{overlap.timeline_start}–{_end(overlap)}")
        destination.clips.append(Clip(id=new_id, name="", asset_id=asset_id, timeline_start=start, source_in=0, source_out=source_asset.duration_frames))
        destination.clips.sort(key=lambda c: (c.timeline_start, c.id))
        draft.validate()
        return draft, True
    clip_id = command.get("clipId")
    if not isinstance(clip_id, str) or not clip_id:
        raise EditCommandError("invalid_command", "clipId must be a non-empty string")
    draft = deepcopy(project)
    sequence = next((s for s in draft.sequences if s.id == sequence_id), None)
    if sequence is None:
        raise EditCommandError("unknown_sequence", f"unknown sequence {sequence_id!r}")
    track: Track | None = None
    clip: Clip | None = None
    ci = -1
    for candidate in sequence.tracks:
        for index, maybe in enumerate(candidate.clips):
            if maybe.id == clip_id:
                track, clip, ci = candidate, maybe, index
                break
        if clip is not None:
            break
    if track is None or clip is None:
        raise EditCommandError("unknown_clip", f"unknown clip {clip_id!r}")
    if track.locked:
        raise EditCommandError(
            "track_locked",
            f"track {track.name or track.id!r} is locked; unlock it before editing clip {clip.id!r}",
        )
    if kind == "setClipTransform":
        try:
            transform = ClipTransform.from_dict(command.get("transform"), "transform")
        except ProjectFormatError as exc:
            raise EditCommandError("transform_invalid", str(exc)) from exc
        if clip.transform == transform:
            return project, False
        clip.transform = transform
        draft.validate()
        return draft, True
    if kind == "setClipAudio":
        try:
            audio = clip.audio.with_changes(command.get("audio"), "audio")
        except ProjectFormatError as exc:
            raise EditCommandError("audio_invalid", str(exc)) from exc
        if clip.audio == audio:
            return project, False
        _check_clip_audio(audio, clip, track)
        clip.audio = audio
        draft.validate()
        return draft, True
    asset = next((a for a in draft.media_assets if a.id == clip.asset_id), None)
    if asset is None:
        raise EditCommandError("unknown_asset", f"clip {clip_id!r} references unknown asset")
    old_start, old_end, old_out = clip.timeline_start, _end(clip), clip.source_out
    sorted_clips = sorted(track.clips, key=lambda c: c.timeline_start)
    pos = next(i for i, c in enumerate(sorted_clips) if c.id == clip.id)
    prev = sorted_clips[pos - 1] if pos > 0 else None
    nxt = sorted_clips[pos + 1] if pos < len(sorted_clips) - 1 else None
    if kind == "deleteClip":
        mode = command.get("mode", "lift")
        if mode not in ("lift", "ripple"):
            raise EditCommandError("invalid_command", "delete mode must be lift or ripple")
        duration = old_end - old_start
        track.clips.pop(ci)
        if mode == "ripple":
            for later in track.clips:
                if later.timeline_start >= old_end:
                    later.timeline_start -= duration
            track.clips.sort(key=lambda c: (c.timeline_start, c.id))
        draft.validate()
        return draft, True
    if kind == "splitClip":
        new_id = command.get("newClipId")
        if not isinstance(new_id, str) or not new_id or new_id == clip.id:
            raise EditCommandError("invalid_command", "splitClip requires a unique newClipId")
        if any(c.id == new_id for s in draft.sequences for t in s.tracks for c in t.clips):
            return project, False
        at = _int(command.get("atFrame"), "atFrame")
        if at <= old_start or at >= old_end:
            return project, False
        offset = at - old_start
        kept = clip.audio
        clip.source_out = clip.source_in + offset
        _retract_fade(clip, "end", old_end - at)
        right = Clip(
            id=new_id, name=clip.name, asset_id=clip.asset_id, timeline_start=at,
            source_in=clip.source_in + offset, source_out=old_out, transform=clip.transform,
            # The right piece starts where the fade-in was cut short, so it keeps what is left of it.
            audio=replace(kept, fade_in_frames=max(0, kept.fade_in_frames - offset)),
        )
        _fit_fades(right)
        track.clips.insert(ci + 1, right)
        draft.validate()
        return draft, True
    if kind == "moveClip":
        requested = _int(command.get("timelineStart"), "timelineStart")
        duration = clip.source_out - clip.source_in
        others = [c for c in track.clips if c.id != clip.id]
        def fits(start: int) -> bool:
            return start >= 0 and all(start + duration <= c.timeline_start or start >= _end(c) for c in others)
        desired = max(0, requested)
        if fits(desired):
            start = desired
        else:
            candidates = [0] + [v for c in others for v in (c.timeline_start - duration, _end(c))]
            valid = [s for s in candidates if s >= 0 and fits(s)]
            if not valid:
                return project, False
            start = min(valid, key=lambda s: (abs(s - desired), s))
        if start == old_start:
            return project, False
        clip.timeline_start = start
        track.clips.sort(key=lambda c: (c.timeline_start, c.id))
    elif kind == "trimClipStart":
        requested = _int(command.get("timelineStart"), "timelineStart")
        low = max(_end(prev) if prev else 0, old_start - clip.source_in)
        high = old_end - 1
        start = min(high, max(low, requested))
        delta = start - old_start
        if delta == 0:
            return project, False
        clip.timeline_start = start
        clip.source_in += delta
        _retract_fade(clip, "start", delta)
    else:
        requested = _int(command.get("timelineEnd"), "timelineEnd")
        low = old_start + 1
        high = min(nxt.timeline_start if nxt else 2**62, old_start + asset.duration_frames - clip.source_in)
        end = min(high, max(low, requested))
        if end == old_end:
            return project, False
        clip.source_out = clip.source_in + (end - old_start)
        _retract_fade(clip, "end", old_end - end)
    # Re-run full canonical invariants; a failed apply never leaves this function.
    draft.validate()
    return draft, True
