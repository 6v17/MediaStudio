"""Phase 1.3.3 authoritative edit commands for a canonical Project."""
from __future__ import annotations
from copy import deepcopy
from typing import Any, Mapping
from .project import Project, Track, Clip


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


def apply_clip_edit(project: Project, sequence_id: str, command: Mapping[str, Any]) -> tuple[Project, bool]:
    """Return (new_project, changed). Invalid shapes raise; clamped no-ops return input."""
    kind = command.get("type")
    if kind not in ("moveClip", "trimClipStart", "trimClipEnd", "deleteClip", "splitClip"):
        raise EditCommandError("invalid_command", "unknown edit type")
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
        clip.source_out = clip.source_in + offset
        track.clips.insert(ci + 1, Clip(id=new_id, name=clip.name, asset_id=clip.asset_id, timeline_start=at, source_in=clip.source_in + offset, source_out=old_out))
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
    else:
        requested = _int(command.get("timelineEnd"), "timelineEnd")
        low = old_start + 1
        high = min(nxt.timeline_start if nxt else 2**62, old_start + asset.duration_frames - clip.source_in)
        end = min(high, max(low, requested))
        if end == old_end:
            return project, False
        clip.source_out = clip.source_in + (end - old_start)
    # Re-run full canonical invariants; a failed apply never leaves this function.
    draft.validate()
    return draft, True
