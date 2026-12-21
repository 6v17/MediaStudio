"""Phase 1.7.3 canonical media library commands (no filesystem deletion)."""
from __future__ import annotations
from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
from typing import Callable
from .media_import import MediaProbe, MediaProbeError
from .project import MediaAsset, Project


class MediaLibraryError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def asset_references(project: Project, asset_id: str) -> list[dict[str, str]]:
    refs = []
    for sequence in project.sequences:
        for track in sequence.tracks:
            for clip in track.clips:
                if clip.asset_id == asset_id:
                    refs.append({"clip_id": clip.id, "track_id": track.id, "sequence_id": sequence.id})
    return refs


def remove_media_asset(project: Project, asset_id: str) -> tuple[Project, bool]:
    """Remove only the library reference. Disk files are never touched."""
    if not any(asset.id == asset_id for asset in project.media_assets):
        raise MediaLibraryError("asset_not_found", f"unknown media asset {asset_id!r}")
    refs = asset_references(project, asset_id)
    if refs:
        clips = ", ".join(ref["clip_id"] for ref in refs[:6])
        raise MediaLibraryError("asset_in_use", f"media asset {asset_id!r} is referenced by {len(refs)} clip(s): {clips}; remove or reassign those clips first")
    candidate = deepcopy(project)
    candidate.media_assets = [asset for asset in candidate.media_assets if asset.id != asset_id]
    candidate.validate()
    return candidate, True


def resolve_asset_path(asset: MediaAsset, base_dir: str | os.PathLike[str] | None) -> Path:
    path = Path(asset.path).expanduser()
    if not path.is_absolute():
        path = (Path(base_dir) if base_dir is not None else Path.cwd()) / path
    return path.resolve()


def missing_media_assets(project: Project, base_dir: str | os.PathLike[str] | None) -> list[dict[str, object]]:
    missing = []
    for asset in project.media_assets:
        path = resolve_asset_path(asset, base_dir)
        if not path.is_file():
            refs = asset_references(project, asset.id)
            missing.append({"asset_id": asset.id, "name": asset.name, "path": str(path), "references": len(refs)})
    return missing


def relink_media_asset(project: Project, asset_id: str, new_path: str | os.PathLike[str], probe: Callable[[Path], MediaProbe]) -> tuple[Project, MediaAsset]:
    """Replace a missing/broken asset reference only after compatibility checks."""
    current = next((asset for asset in project.media_assets if asset.id == asset_id), None)
    if current is None:
        raise MediaLibraryError("asset_not_found", f"unknown media asset {asset_id!r}")
    path = Path(new_path).expanduser().resolve()
    if not path.is_file():
        raise MediaLibraryError("relink_missing_file", f"relink source does not exist: {path}")
    try:
        result = probe(path)
    except MediaProbeError as exc:
        raise MediaLibraryError("probe_failed", str(exc)) from exc
    if not result.supported or result.kind != current.kind:
        raise MediaLibraryError("relink_incompatible", result.reason or f"replacement kind {result.kind} does not match original {current.kind}")
    if current.kind == "audio":
        if result.duration_seconds is None or result.duration_seconds <= 0 or not result.has_audio:
            raise MediaLibraryError("relink_incompatible", "replacement audio has no usable audio stream/duration")
        new_rate = current.frame_rate
        new_frames = int(result.duration_seconds * new_rate.num / new_rate.den + 0.5)
        new_width = new_height = 0
        new_has_audio = True
    else:
        if result.frame_rate is None or result.width is None or result.height is None or result.duration_frames is None:
            raise MediaLibraryError("relink_incompatible", "relink source is not a supported CFR video")
        if result.frame_rate != current.frame_rate:
            raise MediaLibraryError("relink_incompatible", f"replacement is {result.frame_rate.num}/{result.frame_rate.den} fps; existing media/reference grid is {current.frame_rate.num}/{current.frame_rate.den} fps")
        new_rate = result.frame_rate
        new_frames = result.duration_frames
        new_width, new_height = result.width, result.height
        new_has_audio = result.has_audio
    refs = []
    for sequence in project.sequences:
        for track in sequence.tracks:
            for clip in track.clips:
                if clip.asset_id == asset_id:
                    refs.append((track.kind.value, clip.source_out))
    required_frames = max((out for _, out in refs), default=0)
    if required_frames > new_frames:
        raise MediaLibraryError("relink_incompatible", f"replacement has {new_frames} frames but an existing Clip uses source up to frame {required_frames}")
    if any(kind == "audio" for kind, _ in refs) and not new_has_audio:
        raise MediaLibraryError("relink_incompatible", "replacement has no audio stream but an existing audio-track Clip uses this asset")
    updated = replace(current, path=str(path), duration_frames=new_frames, width=new_width, height=new_height, has_audio=new_has_audio, frame_rate=new_rate)
    draft = deepcopy(project)
    draft.media_assets = [updated if asset.id == asset_id else asset for asset in draft.media_assets]
    draft.validate()
    return draft, updated
