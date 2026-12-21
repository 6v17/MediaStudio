"""Phase 1.3.1: read-only Python ↔ UI snapshot contract and live preview host."""

from __future__ import annotations

import base64
import json

import pytest

from mediastudio.core.project import Project
from mediastudio.ui.timeline_snapshot import (
    TIMELINE_UI_SCHEMA,
    TimelineSnapshotError,
    build_timeline_snapshot,
    select_sequence_id,
)


def test_snapshot_embeds_canonical_project_verbatim_and_keeps_playhead_transient(phase12_project: Project) -> None:
    before = phase12_project.to_dict()
    snapshot = build_timeline_snapshot(phase12_project, playhead_frame=75, revision=4)
    assert snapshot["schema"] == TIMELINE_UI_SCHEMA
    assert snapshot["schema_version"] == 1 and snapshot["mode"] == "read-only-preview"
    assert snapshot["revision"] == 4 and snapshot["playhead_frame"] == 75
    assert snapshot["sequence_id"] == "seq_p12"
    # The full canonical JSON is embedded without adding transient fields to it.
    assert snapshot["project"] == before
    assert phase12_project.to_dict() == before
    assert "playhead_frame" not in snapshot["project"]
    # JSON round-trip preserves all integer frame fields.
    decoded = json.loads(json.dumps(snapshot))
    assert decoded == snapshot
    sequence = decoded["project"]["sequences"][0]
    assert [(track["id"], track["kind"], len(track["clips"])) for track in sequence["tracks"]] == [
        ("track_v1", "video", 1), ("track_v2", "video", 1), ("track_v3", "video", 1),
        ("track_a1", "audio", 1), ("track_a2", "audio", 1),
    ]
    assert sequence["tracks"][1]["clips"][0]["timeline_start"] == 30
    assert sequence["tracks"][1]["clips"][0]["source_out"] == 120
    # Playhead may point at the exclusive end boundary as well as any frame index.
    assert build_timeline_snapshot(phase12_project, playhead_frame=240)["playhead_frame"] == 240


@pytest.mark.parametrize("bad", [-1, 241, 1.5, True, "75"])
def test_snapshot_rejects_invalid_playhead(phase12_project: Project, bad) -> None:
    with pytest.raises(TimelineSnapshotError):
        build_timeline_snapshot(phase12_project, playhead_frame=bad)


def test_snapshot_sequence_selection_and_errors(phase12_project: Project) -> None:
    assert select_sequence_id(phase12_project) == "seq_p12"
    assert build_timeline_snapshot(phase12_project, sequence_id="seq_p12")["sequence_id"] == "seq_p12"
    with pytest.raises(TimelineSnapshotError, match="unknown sequence_id"):
        build_timeline_snapshot(phase12_project, sequence_id="missing")
    with pytest.raises(TimelineSnapshotError, match="revision"):
        build_timeline_snapshot(phase12_project, revision=-1)
    empty = Project(id="project_empty", name="Empty", sequences=[], active_sequence_id=None)
    with pytest.raises(TimelineSnapshotError, match="no sequences"):
        build_timeline_snapshot(empty)
    # A clean two-sequence project without active_sequence_id is explicit ambiguity,
    # not a silent choice of the first sequence.
    second = phase12_project.sequences[0].__class__(
        id="seq_second", name="Second", frame_rate=phase12_project.sequences[0].frame_rate,
        width=1280, height=720, tracks=[],
    )
    multiple = Project(
        id="project_multiple", name="Multiple", media_assets=list(phase12_project.media_assets),
        sequences=[phase12_project.sequences[0], second], active_sequence_id=None,
    )
    with pytest.raises(TimelineSnapshotError, match="multiple sequences"):
        build_timeline_snapshot(multiple)


def _center_rgb_from_png_data_url(data_url: str) -> tuple[int, int, int]:
    from PySide6.QtGui import QImage

    prefix = "data:image/png;base64,"
    assert data_url.startswith(prefix)
    image = QImage.fromData(base64.b64decode(data_url[len(prefix):]), "PNG")
    assert not image.isNull()
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    return color.red(), color.green(), color.blue()


def test_timeline_host_emits_live_snapshot_and_real_mlt_preview(qapp, phase12_project: Project) -> None:
    from mediastudio.ui.timeline_window import TimelineHost

    host = TimelineHost(phase12_project, playhead_frame=75, preview_width=320, revision=7)
    try:
        assert host.preview_error is None and host.session is not None
        snapshot = json.loads(host.getSnapshot())
        assert snapshot["playhead_frame"] == 75 and snapshot["revision"] == 7
        preview = json.loads(host.getPreview())
        assert preview["frame"] == 75 and (preview["width"], preview["height"]) == (320, 180)
        r, g, b = _center_rgb_from_png_data_url(preview["data_url"])
        # frame 75 is in the V3 green interval [60,120).
        assert g > 140 and r < 90 and b < 120, (r, g, b)

        snapshots: list[dict] = []
        previews: list[dict] = []
        host.snapshotChanged.connect(lambda raw: snapshots.append(json.loads(raw)))
        host.previewChanged.connect(lambda raw: previews.append(json.loads(raw)))
        host.set_playhead_frame(120)
        assert snapshots[-1]["playhead_frame"] == 120 and snapshots[-1]["revision"] == 8
        assert previews[-1]["frame"] == 120
        r, g, b = _center_rgb_from_png_data_url(previews[-1]["data_url"])
        # frame 120: V3 green ended, top active canonical video layer is V2 blue.
        assert b > 200 and 80 < g < 140 and r < 70, (r, g, b)
        # project payload is still byte-for-byte the canonical model
        assert snapshots[-1]["project"] == phase12_project.to_dict()
        # Invalid frame is ignored; no revision change, no clip/model mutation.
        host.set_playhead_frame(241)
        assert host.current_snapshot["revision"] == 8 and host.current_snapshot["playhead_frame"] == 120
        # Exclusive end is a valid playhead; preview clamps to last renderable frame.
        host.set_playhead_frame(240)
        assert host.current_snapshot["playhead_frame"] == 240 and host.current_snapshot["revision"] == 9
        end_preview = json.loads(host.getPreview())
        assert end_preview["frame"] == 239
        r, g, b = _center_rgb_from_png_data_url(end_preview["data_url"])
        assert 0 < r < 40 and 30 < g < 105 and 60 < b < 140, (r, g, b)
    finally:
        host.close()
