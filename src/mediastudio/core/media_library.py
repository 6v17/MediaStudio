"""Phase 1.7.3 canonical media library commands (no filesystem deletion)."""
from __future__ import annotations
from copy import deepcopy
from .project import Project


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
