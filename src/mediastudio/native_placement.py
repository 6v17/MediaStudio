"""Pure Python parity of the G6.7 asset placement planner.

The native Qt UI is frozen from the React app, so this module ports the pure
rule from ``frontend/src/editor.ts`` (validateAddClip / planAssetPlacement).
It only chooses a destination track and start frame; the existing Host
``applyClipEdit(addClip)`` remains the final authority.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _clip_end(clip: Mapping[str, Any]) -> int:
    return int(clip.get("timeline_start", 0)) + int(clip.get("source_out", 0)) - int(clip.get("source_in", 0))


def _sequence_duration(sequence: Mapping[str, Any]) -> int:
    return max((_clip_end(clip) for track in sequence.get("tracks", []) for clip in track.get("clips", [])), default=0)


def _fail(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def validate_add_clip(
    project: Mapping[str, Any], sequence_id: str, asset_id: str, track_id: str,
    timeline_start: int, new_clip_id: str = "preview",
) -> dict[str, Any]:
    """Mirror ``frontend/src/editor.ts:77-94`` validateAddClip."""
    sequence = next((s for s in project.get("sequences", []) if s.get("id") == sequence_id), None)
    if sequence is None:
        return _fail("unknown_sequence", "sequence does not exist")
    asset = next((a for a in project.get("media_assets", []) if a.get("id") == asset_id), None)
    if asset is None:
        return _fail("unknown_asset", "asset is no longer in the library")
    track = next((t for t in sequence.get("tracks", []) if t.get("id") == track_id), None)
    if track is None:
        return _fail("unknown_track", "drop target track does not exist")
    if track.get("locked"):
        return _fail("track_locked", "track is locked; unlock it before adding clips")
    asset_fps = asset.get("frame_rate") or {}
    sequence_fps = sequence.get("frame_rate") or {}
    if (asset_fps.get("num"), asset_fps.get("den")) != (sequence_fps.get("num"), sequence_fps.get("den")):
        return _fail(
            "frame_rate_mismatch",
            f"asset is {asset_fps.get('num')}/{asset_fps.get('den')} fps, sequence is "
            f"{sequence_fps.get('num')}/{sequence_fps.get('den')} fps (no conform in v1)",
        )
    if track.get("kind") == "audio" and not asset.get("has_audio"):
        return _fail("audio_track_without_audio", "this video asset has no embedded audio stream for an audio track")
    if track.get("kind") == "video" and asset.get("kind") == "audio":
        return _fail("video_track_without_video", "audio-only asset cannot be placed on a video track")
    if isinstance(timeline_start, bool) or not isinstance(timeline_start, int) or timeline_start < 0:
        return _fail("invalid_frame", "drop frame must be a non-negative integer")
    if not new_clip_id or any(c.get("id") == new_clip_id for s in project.get("sequences", [])
                              for t in s.get("tracks", []) for c in t.get("clips", [])):
        return _fail("duplicate_clip_id", "new clip id must be unique")
    end = timeline_start + int(asset.get("duration_frames", 0))
    overlap = next((clip for clip in track.get("clips", [])
                    if int(clip.get("timeline_start", 0)) < end and _clip_end(clip) > timeline_start), None)
    if overlap is not None:
        return _fail(
            "clip_overlap",
            f"drop overlaps clip {overlap.get('name') or overlap.get('id')} at "
            f"f{overlap.get('timeline_start', 0)}-{_clip_end(overlap)}",
        )
    return {"ok": True}


def plan_asset_placement(
    project: Mapping[str, Any], sequence_id: str, asset_id: str, playhead_frame: int,
    mode: str, new_clip_id: str = "preview",
) -> dict[str, Any]:
    """Mirror ``frontend/src/editor.ts:96-157`` planAssetPlacement.

    Returns the same camelCase result fields as the G6.7 TypeScript function:
    success -> ok, trackId, trackName, timelineStart, durationFrames;
    failure -> ok=false, code, message.
    """
    sequence = next((s for s in project.get("sequences", []) if s.get("id") == sequence_id), None)
    if sequence is None:
        return _fail("unknown_sequence", "sequence does not exist")
    asset = next((a for a in project.get("media_assets", []) if a.get("id") == asset_id), None)
    if asset is None:
        return _fail("unknown_asset", "asset is no longer in the library")
    if mode == "playhead":
        if isinstance(playhead_frame, bool) or not isinstance(playhead_frame, int) or playhead_frame < 0:
            return _fail("invalid_frame", "playhead must be a non-negative integer frame")
        timeline_start = playhead_frame
    elif mode == "append":
        timeline_start = _sequence_duration(sequence)
    else:
        return _fail("invalid_command", "placement mode must be playhead or append")
    wanted_kind = "audio" if asset.get("kind") == "audio" else "video"
    candidates = [(index, track) for index, track in enumerate(sequence.get("tracks", []))
                  if track.get("kind") == wanted_kind]
    if not candidates:
        return _fail("no_compatible_track", f"No {wanted_kind} track is available for this asset.")
    unlocked = [(index, track) for index, track in candidates if not track.get("locked")]
    if not unlocked:
        return _fail("track_locked", f"All compatible {wanted_kind} tracks are locked.")
    ordered = unlocked
    if mode == "append":
        ordered = sorted(
            unlocked,
            key=lambda pair: (-max((_clip_end(clip) for clip in pair[1].get("clips", [])), default=0), pair[0]),
        )
    for _index, track in ordered:
        check = validate_add_clip(project, sequence_id, asset_id, str(track.get("id")), timeline_start, new_clip_id)
        if check.get("ok"):
            return {
                "ok": True, "trackId": track.get("id"), "trackName": track.get("name") or track.get("id"),
                "timelineStart": timeline_start, "durationFrames": int(asset.get("duration_frames", 0)),
            }
        if check.get("code") != "clip_overlap":
            return {"ok": False, "code": check.get("code", "invalid_placement"), "message": check.get("message", "cannot place asset")}
    return _fail(
        "clip_overlap",
        f"No unlocked compatible {wanted_kind} track has room for the full asset at frame {timeline_start}.",
    )
