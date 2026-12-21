"""Versioned read-only snapshot contract between Python and the timeline UI.

The UI wrapper embeds the canonical Project JSON unchanged. Playhead and
revision are transient UI/session state and are not added to the project file.
This module uses only the standard library and performs no rendering.
"""

from __future__ import annotations

from typing import Any

from ..core.project import Project


TIMELINE_UI_SCHEMA = "mediastudio.timeline-ui"
TIMELINE_UI_SCHEMA_VERSION = 1


class TimelineSnapshotError(ValueError):
    """The requested UI snapshot cannot be made from this project state."""


def select_sequence_id(project: Project, sequence_id: str | None = None) -> str:
    if sequence_id is not None:
        if not any(sequence.id == sequence_id for sequence in project.sequences):
            raise TimelineSnapshotError(f"unknown sequence_id {sequence_id!r}")
        return sequence_id
    if project.active_sequence_id is not None:
        return project.active_sequence_id
    if len(project.sequences) == 1:
        return project.sequences[0].id
    if not project.sequences:
        raise TimelineSnapshotError("project has no sequences")
    raise TimelineSnapshotError("project has multiple sequences and no active_sequence_id")


def build_timeline_snapshot(
    project: Project,
    *,
    playhead_frame: int = 0,
    sequence_id: str | None = None,
    revision: int = 0,
    history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a JSON-serialisable snapshot; canonical frame fields are untouched."""

    project.validate()
    selected_id = select_sequence_id(project, sequence_id)
    sequence = project.get_sequence(selected_id)
    total_frames = sequence.duration_frames
    if not isinstance(playhead_frame, int) or isinstance(playhead_frame, bool):
        raise TimelineSnapshotError("playhead_frame must be an integer")
    if playhead_frame < 0 or playhead_frame > total_frames:
        raise TimelineSnapshotError(
            f"playhead_frame {playhead_frame} is outside 0..{total_frames} (exclusive timeline end is {total_frames})"
        )
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise TimelineSnapshotError("revision must be a non-negative integer")
    snapshot = {
        "schema": TIMELINE_UI_SCHEMA,
        "schema_version": TIMELINE_UI_SCHEMA_VERSION,
        "mode": "read-only-preview",
        "revision": revision,
        "project": project.to_dict(),
        "sequence_id": selected_id,
        "playhead_frame": playhead_frame,
    }
    if history is not None:
        snapshot["history"] = history
    return snapshot
