from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import time

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QPointF, QTimer, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication

from mediastudio.core.project import ClipTransform, Project
from mediastudio.native_spike import HEADER_W, NativeSpikeWindow, NativeTimelineWidget
import mediastudio.ui.timeline_window as timeline_window_module


ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples" / "phase12"


def _wait(predicate, label: str, timeout: float = 90.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timeout waiting for {label}")


def _pump(ms: int) -> None:
    end = time.monotonic() + ms / 1000.0
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.005)


def _mouse_send(widget: NativeTimelineWidget, event_type: QEvent.Type, pos: QPointF,
                button: Qt.MouseButton, buttons: Qt.MouseButton) -> None:
    local = QPointF(pos)
    global_pos = widget.mapToGlobal(QPoint(round(local.x()), round(local.y())))
    event = QMouseEvent(event_type, local, QPointF(global_pos), button, buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, event)


def _mouse(widget: NativeTimelineWidget, event_type: QEvent.Type, pos: QPointF,
           button: Qt.MouseButton, buttons: Qt.MouseButton) -> None:
    _mouse_send(widget, event_type, pos, button, buttons)
    QApplication.processEvents()


def _click(widget: NativeTimelineWidget, pos: QPointF) -> None:
    _mouse(widget, QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
    _mouse(widget, QEvent.Type.MouseButtonRelease, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)


def _wheel(widget: NativeTimelineWidget, delta: int, modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> None:
    pos = QPointF(widget.width() * 0.5, widget.height() * 0.5)
    global_pos = widget.mapToGlobal(QPoint(round(pos.x()), round(pos.y())))
    event = QWheelEvent(
        pos, QPointF(global_pos), QPoint(0, 0), QPoint(0, delta),
        Qt.MouseButton.NoButton, modifiers, Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(widget, event)
    QApplication.processEvents()


def _clip(snapshot: dict, clip_id: str) -> dict:
    return next(c for s in snapshot["project"]["sequences"] for t in s["tracks"] for c in t["clips"]
                if c["id"] == clip_id)


def _host_idle(window: NativeSpikeWindow) -> bool:
    try:
        coordinator = json.loads(window.host.getPreviewPipelineState()).get("coordinator") or {}
        return coordinator.get("state") == "idle" and coordinator.get("activation_pending") is None
    except Exception:
        return False


def _g81_two_layer_project(phase12_project: Project) -> Project:
    project = deepcopy(phase12_project)
    sequence = project.active_sequence
    tracks = {track.id: track for track in sequence.tracks}
    v1 = tracks["track_v1"].clips[0]
    v1.timeline_start = 0; v1.source_in = 0; v1.source_out = 60
    v2 = tracks["track_v2"].clips[0]
    v2.timeline_start = 0; v2.source_in = 0; v2.source_out = 60
    tracks["track_v3"].clips = []
    tracks["track_a1"].clips = []
    tracks["track_a2"].clips = []
    project.validate()
    return project


def _clip_transform_values(clip: dict) -> tuple[float, float, float, float]:
    transform = clip.get("transform") or {}
    return tuple(float(transform.get(key, default)) for key, default in
                 (("x", 0.0), ("y", 0.0), ("width", 1.0), ("height", 1.0)))


def _assert_clip_transform(clip: dict, expected: tuple[float, float, float, float]) -> None:
    actual = _clip_transform_values(clip)
    assert all(abs(a - e) < 2e-5 for a, e in zip(actual, expected)), (actual, expected)


def _is_pip_blue_rgb(r: int, g: int, b: int) -> bool:
    return b > 170 and g > 70 and r < 110


def _preview_is_blue(image, nx: float, ny: float) -> bool:
    color = image.pixelColor(int(round(nx * (image.width() - 1))), int(round(ny * (image.height() - 1))))
    return _is_pip_blue_rgb(color.red(), color.green(), color.blue())


def test_native_spike_selection_layout_drag_move_preview_import_scroll_zoom(qapp, phase12_project: Project,
                                                                           tmp_path: Path) -> None:
    project_path = tmp_path / "native-spike.project.json"
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=project_path,
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and timeline.total_frames() == 240 and window.preview_image is not None,
              "native window shown + initial preview PNG")
        assert window.preview_image.width() == 320 and window.preview_image.height() == 180
        assert window.preview_image.pixelColor(160, 90).name() == "#2fa043"
        assert [row["name"] for row in timeline.track_rows()] == ["V3", "V2", "V1", "A1", "A2"]
        assert window.host.current_snapshot["revision"] == 1

        # Selection is local: top/bottom clicks work, geometry never changes, host untouched.
        before_size = window.size(); before_geometry = timeline.geometry()
        rect_v3 = timeline.clip_rect("clip_v3")
        rect_v2 = timeline.clip_rect("clip_v2")
        rect_a1 = timeline.clip_rect("clip_a1")
        assert rect_v3 is not None and rect_v2 is not None and rect_a1 is not None
        _click(timeline, QPointF(rect_v3.center().x(), rect_v3.bottom() - 2))
        assert timeline.selected_clip_id == "clip_v3" and window.selection_label.text() == "Selected: clip_v3"
        _click(timeline, QPointF(rect_v2.center().x(), rect_v2.top() + 2))
        assert timeline.selected_clip_id == "clip_v2"
        _click(timeline, QPointF(rect_a1.center().x(), rect_a1.bottom() - 2))
        assert timeline.selected_clip_id == "clip_a1"
        assert window.size() == before_size
        assert timeline.geometry() == before_geometry
        assert timeline.clip_rect("clip_v3") == rect_v3 and timeline.clip_rect("clip_v2") == rect_v2
        assert window.host.current_snapshot["revision"] == 1

        # Drag lower/center body: ghost only, authority remains unchanged until release.
        window._preview_payload = None
        rect_v3 = timeline.clip_rect("clip_v3")
        start = QPointF(rect_v3.center().x(), rect_v3.center().y())
        delta_frames = 60
        dx = delta_frames * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        assert timeline.selected_clip_id == "clip_v3"
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        ghost = timeline.ghost
        assert ghost is not None and ghost["moved"] and ghost["target"] == 120
        assert _clip(window._snapshot, "clip_v3")["timeline_start"] == 60
        assert window.host.current_snapshot["revision"] == 1
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        assert timeline.ghost is None
        _wait(lambda: window._pending_move is None and window.host.current_snapshot["revision"] == 2
              and not timeline.is_busy, "formal native moveClip commit")
        assert _clip(window._snapshot, "clip_v3")["timeline_start"] == 120
        assert timeline.selected_clip_id == "clip_v3"
        assert "Moved clip_v3" in window.footer_status.text() and "f120" in window.footer_status.text()
        _wait(lambda: (window._preview_payload or {}).get("ticket", {}).get("revision") == 2
              and window.preview_image is not None
              and window.preview_image.pixelColor(160, 90).name() == "#1f6fea",
              "new canonical preview after native move")

        # Import uses the existing Host worker; imported asset appears in the native list.
        window.import_paths([str((ROOT / "samples" / "v2_pip.mp4").resolve())])
        _wait(lambda: (getattr(window, "last_import_status", {}) or {}).get("state") in ("done", "failed")
              and not window.host._import_busy, "native Host import done")
        status = window.last_import_status
        assert status["state"] == "done" and status.get("adopted") is True
        assert status["counts"] == {"imported": 1, "duplicate": 0, "rejected": 0}
        _wait(lambda: window._snapshot["revision"] == 3 and window.asset_list.count() == 4,
              "native snapshot/list after import")
        assert any("v2_pip" in window.asset_list.item(i).text() for i in range(window.asset_list.count()))

        # Scroll only the native widget. Clamp-boundary wheel must be a true no-op (no repaint).
        window.resize(1200, 620)
        QApplication.processEvents()
        _wait(lambda: timeline.max_scroll_y() > 0, "resized native viewport with vertical scroll capacity")
        assert timeline.scroll_y == 0
        paints_top = timeline.paint_count
        for _ in range(3):
            _wheel(timeline, 120)
        assert timeline.scroll_y == 0 and timeline.paint_count == paints_top
        _wheel(timeline, -120)
        assert timeline.scroll_y > 0 and timeline.paint_count > paints_top
        for _ in range(10):
            _wheel(timeline, -120)
        assert timeline.scroll_y == timeline.max_scroll_y()
        paints_bottom = timeline.paint_count
        for _ in range(3):
            _wheel(timeline, -120)
        assert timeline.scroll_y == timeline.max_scroll_y() and timeline.paint_count == paints_bottom
        ppf_before = timeline.px_per_frame
        paints_zoom = timeline.paint_count
        _wheel(timeline, 120, Qt.KeyboardModifier.ControlModifier)
        assert timeline.px_per_frame > ppf_before and timeline.paint_count > paints_zoom
        window.fit_button.click()
        assert timeline.scroll_frame == 0 and timeline.scroll_y == 0
        assert 0 < timeline.px_per_frame <= 24.0
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_formal_rejection_clears_pending_and_keeps_authoritative_position(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    project = deepcopy(phase12_project)
    transformed = next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == "clip_v2")
    transformed.transform = ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)
    project.validate()
    window = NativeSpikeWindow(project, base_dir=BASE, project_path=tmp_path / "native-reject.project.json",
                               playhead_frame=45, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native reject window ready")
        rect = timeline.clip_rect("clip_v1")
        assert rect is not None
        start = QPointF(rect.left() + 20 * timeline.px_per_frame, rect.center().y())
        dx = 180 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is not None and timeline.ghost["target"] == 180
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: window._pending_move is None and window.footer_status.text().startswith("Move rejected"),
              "native formal rejection handled")
        assert timeline.ghost is None and not timeline.is_busy
        assert window.host.current_snapshot["revision"] == 1
        assert _clip(window._snapshot, "clip_v1")["timeline_start"] == 0
        assert window.timeline.selected_clip_id == "clip_v1"
        assert "Move rejected" in window.footer_status.text()
        assert "transform_lower_layer_not_opaque" in window.footer_status.text()
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_ruler_never_hits_scrolled_clip_and_clip_below_still_moves(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "native-ruler.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native ruler window ready")
        window.resize(1200, 620)
        QApplication.processEvents()
        _wait(lambda: timeline.max_scroll_y() > 0, "vertical overflow after resize")
        for _ in range(8):
            if timeline.scroll_y == timeline.max_scroll_y():
                break
            _wheel(timeline, -120)
        assert timeline.scroll_y == timeline.max_scroll_y() > 0
        all_clip_ids = [c["id"] for s in window._snapshot["project"]["sequences"]
                        for t in s["tracks"] for c in t["clips"]]
        rects = {cid: timeline.clip_rect(cid) for cid in all_clip_ids}
        ruler_clip_id = next(cid for cid, r in rects.items() if r is not None and r.top() < 10 < r.bottom())
        below_clip_id = next(cid for cid, r in rects.items()
                             if r is not None and r.top() > 34 and r.bottom() <= timeline.height())
        rect_ruler_clip = rects[ruler_clip_id]
        rect_below = rects[below_clip_id]
        assert rect_ruler_clip.top() < 10 < rect_ruler_clip.bottom(), "pre-fix ruler overlap geometry"
        assert rect_below.top() > 34 and rect_below.bottom() <= timeline.height()
        _click(timeline, rect_below.center())
        assert timeline.selected_clip_id == below_clip_id
        size_before = window.size(); geometry_before = timeline.geometry()

        # Press the ruler at the x where a clip is hidden beneath it; must not select or arm a drag.
        ruler_point = QPointF(rect_ruler_clip.center().x(), 10)
        rev_before_seek = window.host.current_snapshot["revision"]
        _mouse(timeline, QEvent.Type.MouseButtonPress, ruler_point, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        assert timeline.selected_clip_id == below_clip_id
        assert not timeline.is_dragging and timeline.ghost is None
        assert window.host.current_snapshot["revision"] == rev_before_seek + 1
        _mouse(timeline, QEvent.Type.MouseButtonRelease, ruler_point, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        assert window.size() == size_before and timeline.geometry() == geometry_before

        # The clip clearly below the ruler is still selectable and draggable after scroll.
        _click(timeline, rect_below.center())
        assert timeline.selected_clip_id == below_clip_id
        delta_frames = 30
        dx = delta_frames * timeline.px_per_frame
        start = rect_below.center()
        old_start = _clip(window._snapshot, below_clip_id)["timeline_start"]
        expected_start = old_start + delta_frames
        _mouse(timeline, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is not None and timeline.ghost["target"] == expected_start
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev_before_seek + 2
              and not timeline.is_busy, "drag below ruler committed")
        assert _clip(window._snapshot, below_clip_id)["timeline_start"] == expected_start
        assert timeline.selected_clip_id == below_clip_id
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_async_snapshot_cancels_drag_explicitly_and_release_cannot_commit(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "native-async-cancel.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native async window ready")
        size_before = window.size(); geometry_before = timeline.geometry()
        rect = timeline.clip_rect("clip_v3")
        assert rect is not None
        start = rect.center()
        dx = 60 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is not None and timeline.ghost["target"] == 120
        assert window.host.current_snapshot["revision"] == 1
        # Real Host import runs asynchronously while the drag is still held.
        window.import_paths([str((ROOT / "samples" / "v2_pip.mp4").resolve())])
        _wait(lambda: window.host.current_snapshot["revision"] == 2
              and (getattr(window, "last_import_status", {}) or {}).get("state") == "done"
              and "Drag cancelled" in window.footer_status.text(),
              "async snapshot cancels drag with explicit notice")
        assert timeline.ghost is None and not timeline.is_dragging
        assert window._pending_move is None and not timeline.is_busy
        assert "Drag cancelled" in window.footer_status.text()
        assert "rev 2" in window.footer_status.text()
        assert "Import complete" in window.import_status_label.text()
        assert _clip(window._snapshot, "clip_v3")["timeline_start"] == 60
        assert window.host.current_snapshot["revision"] == 2
        assert window.size() == size_before and timeline.geometry() == geometry_before
        # Old gesture release after cancellation must not submit, leave pending/busy or ghost.
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _pump(120)
        assert window.host.current_snapshot["revision"] == 2
        assert _clip(window._snapshot, "clip_v3")["timeline_start"] == 60
        assert timeline.ghost is None and not timeline.is_dragging
        assert window._pending_move is None and not timeline.is_busy
    finally:
        window.close()
        QApplication.processEvents()


def _asset_row(window: NativeSpikeWindow, asset_id: str) -> int:
    for index in range(window.asset_list.count()):
        if window.asset_list.item(index).data(Qt.ItemDataRole.UserRole) == asset_id:
            return index
    raise AssertionError(f"asset row missing: {asset_id}")


def test_native_spike_asset_selection_seek_add_append_and_no_stale_revision(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "native-g70-add.project.json",
                               playhead_frame=0, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native G7.0 window ready")
        assert window.host.current_snapshot["revision"] == 1
        assert not window.add_at_playhead_button.isEnabled()
        assert not window.append_button.isEnabled()
        window.asset_list.setCurrentRow(_asset_row(window, "asset_a2"))
        QApplication.processEvents()
        assert window.selected_asset_id == "asset_a2"
        # At f0 all three video tracks are occupied for the full asset: only Append is available.
        assert not window.add_at_playhead_button.isEnabled()
        assert window.append_button.isEnabled()
        assert "Append -> V1 @ f240" in window.asset_placement_label.text()

        # Minimal ruler seek: f0 -> f150, revision 1->2, selected asset must survive snapshot refresh.
        frame_x = HEADER_W + (150 - timeline.scroll_frame) * timeline.px_per_frame
        _click(timeline, QPointF(frame_x, 10))
        _wait(lambda: window._snapshot.get("playhead_frame") == 150
              and window.host.current_snapshot["revision"] == 2 and _host_idle(window), "ruler seek to f150")
        assert window.selected_asset_id == "asset_a2"
        assert window.asset_list.currentItem().data(Qt.ItemDataRole.UserRole) == "asset_a2"
        assert window.add_at_playhead_button.isEnabled() and window.append_button.isEnabled()
        label = window.asset_placement_label.text()
        assert "Playhead -> V2 @ f150" in label and "Append -> V1 @ f240" in label, label
        rev_after_seek = window.host.current_snapshot["revision"]
        old_ids = {c["id"] for s in window._snapshot["project"]["sequences"]
                   for t in s["tracks"] for c in t["clips"]}

        # Add at Playhead sends existing addClip with the NEW revision; while pending seek is ignored and buttons disabled.
        window.add_at_playhead_button.click()
        assert window.pending_action == "addClip"
        assert not window.add_at_playhead_button.isEnabled() and not window.append_button.isEnabled()
        _click(timeline, QPointF(HEADER_W + 60 * timeline.px_per_frame, 10))
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev_after_seek + 1
              and not timeline.is_busy and _host_idle(window), "native addClip committed")
        assert window._snapshot["playhead_frame"] == 150, "seek must be ignored while edit pending"
        new_ids = {c["id"] for s in window._snapshot["project"]["sequences"]
                   for t in s["tracks"] for c in t["clips"]}
        added_ids = new_ids - old_ids
        assert len(added_ids) == 1
        new_id = next(iter(added_ids))
        added = _clip(window._snapshot, new_id)
        assert (added["asset_id"], added["timeline_start"]) == ("asset_a2", 150)
        assert added["source_in"] == 0 and added["source_out"] == 240
        containing_track = next(t["id"] for t in window._snapshot["project"]["sequences"][0]["tracks"]
                                if any(c["id"] == new_id for c in t["clips"]))
        assert containing_track == "track_v2"
        assert timeline.selected_clip_id == new_id, "new clip selected after commit"
        assert window.selected_asset_id == "asset_a2"
        assert window.asset_list.currentItem().data(Qt.ItemDataRole.UserRole) == "asset_a2"
        assert "Added" in window.footer_status.text()

        # After the add, Append continues at the new sequence end on V2.
        assert window.add_at_playhead_button.isEnabled() and window.append_button.isEnabled()
        assert "Playhead -> V3 @ f150" in window.asset_placement_label.text()
        assert "Append -> V2 @ f390" in window.asset_placement_label.text()
        ids_before_append = {c["id"] for s in window._snapshot["project"]["sequences"]
                             for t in s["tracks"] for c in t["clips"]}
        rev_after_add = window.host.current_snapshot["revision"]
        window.append_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev_after_add + 1
              and not timeline.is_busy and _host_idle(window), "native addClip append committed")
        ids_after_append = {c["id"] for s in window._snapshot["project"]["sequences"]
                            for t in s["tracks"] for c in t["clips"]}
        appended_ids = ids_after_append - ids_before_append
        assert len(appended_ids) == 1
        appended_id = next(iter(appended_ids))
        appended = _clip(window._snapshot, appended_id)
        assert (appended["asset_id"], appended["timeline_start"]) == ("asset_a2", 390)
        appended_track = next(t["id"] for t in window._snapshot["project"]["sequences"][0]["tracks"]
                              if any(c["id"] == appended_id for c in t["clips"]))
        assert appended_track == "track_v2" and timeline.selected_clip_id == appended_id
        assert window.selected_asset_id == "asset_a2"
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_addclip_host_rejection_recovers_without_pending_or_busy(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "native-g70-reject.project.json",
                               playhead_frame=150, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native reject-add window ready")
        window.asset_list.setCurrentRow(_asset_row(window, "asset_a2"))
        QApplication.processEvents()
        assert window.add_at_playhead_button.isEnabled()
        assert "Playhead -> V2 @ f150" in window.asset_placement_label.text()
        rev_before = window.host.current_snapshot["revision"]
        ids_before = {c["id"] for s in window._snapshot["project"]["sequences"]
                      for t in s["tracks"] for c in t["clips"]}
        # The UI's snapshot said V2 was usable, but Host has a locked track (e.g. external state race).
        host_track = next(t for s in window.host._project.sequences for t in s.tracks if t.id == "track_v2")
        host_track.locked = True
        window.add_at_playhead_button.click()
        QApplication.processEvents()
        assert window._pending_edit is None and not timeline.is_busy and timeline.ghost is None
        assert window.host.current_snapshot["revision"] == rev_before
        assert window.footer_status.text().startswith("Add rejected: track_locked")
        with_ids = {c["id"] for s in window._snapshot["project"]["sequences"]
                    for t in s["tracks"] for c in t["clips"]}
        assert with_ids == ids_before and window.selected_asset_id == "asset_a2"

        # Unlock the authoritative Host state and retry the same UI action successfully.
        host_track.locked = False
        window.add_at_playhead_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev_before + 1
              and not timeline.is_busy and _host_idle(window), "retry addClip after Host rejection")
        new_ids = {c["id"] for s in window._snapshot["project"]["sequences"]
                   for t in s["tracks"] for c in t["clips"]} - ids_before
        assert len(new_ids) == 1
        new_id = next(iter(new_ids))
        added = _clip(window._snapshot, new_id)
        assert (added["asset_id"], added["timeline_start"]) == ("asset_a2", 150)
        assert timeline.selected_clip_id == new_id and window.selected_asset_id == "asset_a2"
        assert "Added" in window.footer_status.text()
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_trim_start_end_ghost_pending_commit_and_seek_guard(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "native-g71-trim.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native trim window ready")
        rev0 = window.host.current_snapshot["revision"]
        rect = timeline.clip_rect("clip_v2")
        assert rect is not None
        left = QPointF(rect.left() + 1.0, rect.center().y())
        dx = 30 * timeline.px_per_frame

        # Left edge drag: trimClipStart target 60, ghost only until release.
        _mouse(timeline, QEvent.Type.MouseButtonPress, left, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(left.x() + dx, left.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        ghost = timeline.ghost
        assert ghost is not None and ghost["mode"] == "trimStart" and ghost["target"] == 60
        assert timeline.selected_clip_id == "clip_v2"
        assert _clip(window._snapshot, "clip_v2")["timeline_start"] == 30
        assert window.host.current_snapshot["revision"] == rev0
        _mouse_send(timeline, QEvent.Type.MouseButtonRelease, QPointF(left.x() + dx, left.y()),
                    Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        assert window.pending_action == "trimClipStart"
        assert timeline.is_busy
        assert not window.add_at_playhead_button.isEnabled() and not window.append_button.isEnabled()
        # Seek is forbidden during trim pending; target frame 150 must not replace 75.
        _click(timeline, QPointF(HEADER_W + 150 * timeline.px_per_frame, 10))
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 1
              and not timeline.is_busy and _host_idle(window), "native trimClipStart committed")
        assert window._snapshot["playhead_frame"] == 75
        trimmed = _clip(window._snapshot, "clip_v2")
        assert (trimmed["timeline_start"], trimmed["source_in"], trimmed["source_out"]) == (60, 30, 120)
        assert timeline.selected_clip_id == "clip_v2"
        assert "Trimmed clip_v2 start" in window.footer_status.text()
        assert timeline.ghost is None

        # Right edge drag: trimClipEnd target 120; source_out becomes 90, duration 60.
        rect2 = timeline.clip_rect("clip_v2")
        right = QPointF(rect2.right() - 1.0, rect2.center().y())
        dx2 = -30 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, right, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(right.x() + dx2, right.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        ghost2 = timeline.ghost
        assert ghost2 is not None and ghost2["mode"] == "trimEnd" and ghost2["target"] == 120
        assert _clip(window._snapshot, "clip_v2")["source_out"] == 120
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(right.x() + dx2, right.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        assert window.pending_action == "trimClipEnd"
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 2
              and not timeline.is_busy and _host_idle(window), "native trimClipEnd committed")
        final_clip = _clip(window._snapshot, "clip_v2")
        assert (final_clip["timeline_start"], final_clip["source_in"], final_clip["source_out"]) == (60, 30, 90)
        assert "Trimmed clip_v2 end" in window.footer_status.text()
        _wait(lambda: (window._preview_payload or {}).get("ticket", {}).get("revision") == rev0 + 2,
              "preview ticket after both trim commits")
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_trim_boundary_clamps_noop_and_min_duration(qapp, phase12_project: Project,
                                                                  tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "native-g71-boundary.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native trim boundary window ready")
        rev0 = window.host.current_snapshot["revision"]

        # Drag left edge left of source_in=0: UI ghost target 0, Host clamps to current start 30 -> no-op.
        rect = timeline.clip_rect("clip_v2")
        left = QPointF(rect.left() + 1.0, rect.center().y())
        dx = -40 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, left, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(left.x() + dx, left.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is not None and timeline.ghost["mode"] == "trimStart" and timeline.ghost["target"] == 0
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(left.x() + dx, left.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        QApplication.processEvents()
        assert window._pending_edit is None and not timeline.is_busy and timeline.ghost is None
        assert window.host.current_snapshot["revision"] == rev0
        assert (_clip(window._snapshot, "clip_v2")["timeline_start"], _clip(window._snapshot, "clip_v2")["source_in"]) == (30, 0)
        assert "Trim no change" in window.footer_status.text()

        # Drag right edge far left: Host clamps duration to 1 frame (timeline end 31).
        rect = timeline.clip_rect("clip_v2")
        right = QPointF(rect.right() - 1.0, rect.center().y())
        dx = -200 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, right, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(right.x() + dx, right.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is not None and timeline.ghost["mode"] == "trimEnd" and timeline.ghost["target"] == 31
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(right.x() + dx, right.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 1
              and not timeline.is_busy and _host_idle(window), "native trimClipEnd min-duration commit")
        clipped = _clip(window._snapshot, "clip_v2")
        assert (clipped["timeline_start"], clipped["source_in"], clipped["source_out"]) == (30, 0, 1)
        assert clipped["timeline_start"] + clipped["source_out"] - clipped["source_in"] == 31
        assert "Trimmed clip_v2 end" in window.footer_status.text()
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_trim_host_rejection_clears_pending_and_keeps_clip(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "native-g71-reject.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native trim reject window ready")
        rev0 = window.host.current_snapshot["revision"]
        rect = timeline.clip_rect("clip_v2")
        left = QPointF(rect.left() + 1.0, rect.center().y())
        dx = 30 * timeline.px_per_frame
        host_track = next(t for s in window.host._project.sequences for t in s.tracks if t.id == "track_v2")
        host_track.locked = True  # UI snapshot still says unlocked: Host must reject authoritatively.
        _mouse(timeline, QEvent.Type.MouseButtonPress, left, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(left.x() + dx, left.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is not None and timeline.ghost["mode"] == "trimStart"
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(left.x() + dx, left.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        QApplication.processEvents()
        assert window._pending_edit is None and not timeline.is_busy and timeline.ghost is None
        assert window.footer_status.text().startswith("Trim rejected: track_locked")
        assert window.host.current_snapshot["revision"] == rev0
        unchanged = _clip(window._snapshot, "clip_v2")
        assert (unchanged["timeline_start"], unchanged["source_in"], unchanged["source_out"]) == (30, 0, 120)
        assert timeline.selected_clip_id == "clip_v2"
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_delete_undo_redo_history_buttons_pending_and_preview(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "native-g72-history.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native delete/history window ready")
        assert not window.undo_button.isEnabled() and not window.redo_button.isEnabled()
        assert not window.delete_button.isEnabled()
        assert window.preview_image.pixelColor(160, 90).name() == "#2fa043"
        rev0 = window.host.current_snapshot["revision"]
        rect = timeline.clip_rect("clip_v3")
        _click(timeline, rect.center())
        assert timeline.selected_clip_id == "clip_v3"
        assert window.delete_button.isEnabled()
        assert not window.undo_button.isEnabled() and not window.redo_button.isEnabled()

        # Delete selected clip (lift): pending is synchronous; seek is ignored, selection clears on commit.
        window.delete_button.click()
        assert window.pending_action == "deleteClip" and timeline.is_busy
        assert not window.delete_button.isEnabled() and not window.undo_button.isEnabled() and not window.redo_button.isEnabled()
        _click(timeline, QPointF(HEADER_W + 150 * timeline.px_per_frame, 10))
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 1
              and not timeline.is_busy and _host_idle(window), "native deleteClip committed")
        assert window._snapshot["playhead_frame"] == 75
        assert "clip_v3" not in {c["id"] for s in window._snapshot["project"]["sequences"]
                                  for t in s["tracks"] for c in t["clips"]}
        assert timeline.selected_clip_id is None and not window.delete_button.isEnabled()
        assert window.undo_button.isEnabled() and not window.redo_button.isEnabled()
        assert "Deleted clip_v3" in window.footer_status.text()
        _wait(lambda: (window._preview_payload or {}).get("ticket", {}).get("revision") == rev0 + 1
              and window.preview_image is not None
              and window.preview_image.pixelColor(160, 90).name() == "#1f6fea",
              "preview after delete shows clip_v2 blue")

        # Undo restores clip_v3 and its real preview; selection is not part of Host history.
        window.undo_button.click()
        assert window.pending_action == "undo" and timeline.is_busy
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 2
              and not timeline.is_busy and _host_idle(window), "native undo committed")
        restored = _clip(window._snapshot, "clip_v3")
        assert (restored["timeline_start"], restored["source_in"], restored["source_out"]) == (60, 0, 60)
        assert timeline.selected_clip_id is None
        assert not window.undo_button.isEnabled() and window.redo_button.isEnabled()
        assert not window.delete_button.isEnabled()
        assert "Undo committed" in window.footer_status.text()
        _wait(lambda: (window._preview_payload or {}).get("ticket", {}).get("revision") == rev0 + 2
              and window.preview_image is not None
              and window.preview_image.pixelColor(160, 90).name() == "#2fa043",
              "preview after undo restores green clip_v3")

        # Redo deletes it again and updates history/preview/buttons.
        window.redo_button.click()
        assert window.pending_action == "redo" and timeline.is_busy
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 3
              and not timeline.is_busy and _host_idle(window), "native redo committed")
        assert "clip_v3" not in {c["id"] for s in window._snapshot["project"]["sequences"]
                                  for t in s["tracks"] for c in t["clips"]}
        assert window.undo_button.isEnabled() and not window.redo_button.isEnabled()
        assert timeline.selected_clip_id is None
        assert "Redo committed" in window.footer_status.text()
        _wait(lambda: (window._preview_payload or {}).get("ticket", {}).get("revision") == rev0 + 3
              and window.preview_image is not None
              and window.preview_image.pixelColor(160, 90).name() == "#1f6fea",
              "preview after redo hides clip_v3")

        # Undo again: real clip is present and selectable again.
        window.undo_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 4
              and not timeline.is_busy and _host_idle(window), "native second undo committed")
        _click(timeline, timeline.clip_rect("clip_v3").center())
        assert timeline.selected_clip_id == "clip_v3" and window.delete_button.isEnabled()
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_delete_host_rejection_keeps_clip_and_retry_works(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "native-g72-delete-reject.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native delete rejection window ready")
        rev0 = window.host.current_snapshot["revision"]
        _click(timeline, timeline.clip_rect("clip_v2").center())
        assert timeline.selected_clip_id == "clip_v2" and window.delete_button.isEnabled()
        host_track = next(t for s in window.host._project.sequences for t in s.tracks if t.id == "track_v2")
        host_track.locked = True
        window.delete_button.click()
        QApplication.processEvents()
        assert window._pending_edit is None and not timeline.is_busy and timeline.ghost is None
        assert window.footer_status.text().startswith("Delete rejected: track_locked")
        assert window.host.current_snapshot["revision"] == rev0
        assert _clip(window._snapshot, "clip_v2")["timeline_start"] == 30
        assert timeline.selected_clip_id == "clip_v2" and window.delete_button.isEnabled()
        assert not window.undo_button.isEnabled() and not window.redo_button.isEnabled()

        host_track.locked = False
        window.delete_button.click()
        assert window.pending_action == "deleteClip" and timeline.is_busy
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 1
              and not timeline.is_busy and _host_idle(window), "retry delete after Host rejection")
        assert "clip_v2" not in {c["id"] for s in window._snapshot["project"]["sequences"]
                                  for t in s["tracks"] for c in t["clips"]}
        assert timeline.selected_clip_id is None and not window.delete_button.isEnabled()
        assert window.undo_button.isEnabled() and not window.redo_button.isEnabled()
    finally:
        window.close()
        QApplication.processEvents()


def _disk_clip(project: Project, clip_id: str):
    return next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == clip_id)


def test_native_spike_save_after_delete_undo_move_roundtrips_to_reopened_window(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    project_path = tmp_path / "g73-roundtrip.project.json"
    phase12_project.save(project_path)
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=project_path,
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    window2: NativeSpikeWindow | None = None
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native save roundtrip ready")
        assert window.save_button.isEnabled()
        rev0 = window.host.current_snapshot["revision"]

        # Delete clip_v3 -> Undo -> Move clip_v2 +30. Disk is still the original until Save.
        _click(timeline, timeline.clip_rect("clip_v3").center())
        window.delete_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 1
              and not timeline.is_busy and _host_idle(window), "roundtrip delete committed")
        window.undo_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 2
              and not timeline.is_busy and _host_idle(window), "roundtrip undo committed")
        _wait(lambda: _clip(window._snapshot, "clip_v3")["timeline_start"] == 60, "clip_v3 restored")
        _click(timeline, timeline.clip_rect("clip_v2").center())
        assert timeline.selected_clip_id == "clip_v2"
        rect = timeline.clip_rect("clip_v2")
        start = rect.center(); dx = 30 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is not None and timeline.ghost["target"] == 60
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == rev0 + 3
              and not timeline.is_busy and _host_idle(window), "roundtrip move committed")
        assert _clip(window._snapshot, "clip_v2")["timeline_start"] == 60
        assert window._snapshot["persistence"]["dirty"] is True
        on_disk_before = Project.load(project_path, check_files=True)
        assert _disk_clip(on_disk_before, "clip_v2").timeline_start == 30
        assert _disk_clip(on_disk_before, "clip_v3").timeline_start == 60
        assert window.save_button.isEnabled()

        window.save_button.click()
        QApplication.processEvents()
        assert "Saved" in window.footer_status.text()
        assert window.host.current_snapshot["persistence"]["dirty"] is False
        assert window._save_in_flight is False and not timeline.is_busy
        reloaded = Project.load(project_path, check_files=True)
        assert _disk_clip(reloaded, "clip_v2").timeline_start == 60
        assert _disk_clip(reloaded, "clip_v3").timeline_start == 60
        assert reloaded.to_json() == window.host._project.to_json()
        assert window.host.current_snapshot["revision"] == rev0 + 3
    finally:
        window.close()
        QApplication.processEvents()
    try:
        reopened = Project.load(project_path, check_files=True)
        window2 = NativeSpikeWindow(reopened, base_dir=project_path.parent, project_path=project_path,
                                    playhead_frame=75, preview_width=320)
        window2.show()
        _wait(lambda: window2.timeline.width() > 500 and window2.preview_image is not None, "reopened saved project ready")
        assert _clip(window2._snapshot, "clip_v2")["timeline_start"] == 60
        assert _clip(window2._snapshot, "clip_v3")["timeline_start"] == 60
        assert window2._snapshot["project"] == reloaded.to_dict()
        assert window2._snapshot["persistence"]["dirty"] is False
        assert not window2.undo_button.isEnabled() and not window2.redo_button.isEnabled()
        _click(window2.timeline, window2.timeline.clip_rect("clip_v3").center())
        assert window2.timeline.selected_clip_id == "clip_v3"
    finally:
        if window2 is not None:
            window2.close()
            QApplication.processEvents()


def test_native_spike_save_deferred_until_preview_transaction_finishes(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    project_path = tmp_path / "g73-deferred.project.json"
    phase12_project.save(project_path)
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=project_path,
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native deferred-save window ready")
        rev0 = window.host.current_snapshot["revision"]
        triggered = {"done": False}

        def save_on_completion(raw: str) -> None:
            event = json.loads(raw)
            if not triggered["done"] and event.get("kind") == "clip_edit" and event.get("status") == "committed" \
                    and event.get("revision") == rev0 + 1:
                triggered["done"] = True
                window._request_save()

        window.host.projectCommandCompleted.connect(save_on_completion)
        rect = timeline.clip_rect("clip_v2")
        start = rect.center(); dx = 30 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: triggered["done"] and window._save_in_flight, "save request accepted deferred during commit")
        assert timeline.is_busy
        assert not window.save_button.isEnabled() and not window.import_button.isEnabled()
        assert not window.undo_button.isEnabled() and not window.redo_button.isEnabled()
        assert "Saving" in window.footer_status.text()
        # Disk still has the pre-move project while deferred save is waiting.
        assert _disk_clip(Project.load(project_path, check_files=True), "clip_v2").timeline_start == 30
        _wait(lambda: not window._save_in_flight and not timeline.is_busy
              and window.host.current_snapshot["persistence"]["dirty"] is False
              and _host_idle(window), "deferred save completed after preview transaction")
        assert "Saved g73-deferred.project.json" in window.footer_status.text()
        assert window.save_button.isEnabled()
        assert _disk_clip(Project.load(project_path, check_files=True), "clip_v2").timeline_start == 60
        assert window.host.current_snapshot["revision"] == rev0 + 1
    finally:
        try:
            window.host.projectCommandCompleted.disconnect(save_on_completion)
        except Exception:
            pass
        window.close()
        QApplication.processEvents()


def test_native_spike_save_failure_reports_error_and_retry_saves(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    project_path = tmp_path / "g73-save-failure.project.json"
    phase12_project.save(project_path)
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=project_path,
                               playhead_frame=75, preview_width=320)
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and window.preview_image is not None, "native save failure window ready")
        original_path = window.host._project_path
        window.host._project_path = tmp_path  # valid existing directory: writing project file must fail
        window.save_button.click()
        QApplication.processEvents()
        assert window._save_in_flight is False and window._pending_edit is None and not window.timeline.is_busy
        assert window.footer_status.text().startswith("Save failed:")
        assert "save_failed" in window.footer_status.text()
        assert window.host.current_snapshot["persistence"]["dirty"] is False
        # The real target on disk was not modified by the failed save.
        assert _disk_clip(Project.load(project_path, check_files=True), "clip_v2").timeline_start == 30
        assert window.save_button.isEnabled()

        window.host._project_path = original_path
        window.save_button.click()
        QApplication.processEvents()
        assert "Saved g73-save-failure.project.json" in window.footer_status.text()
        assert window.host.current_snapshot["persistence"]["dirty"] is False
        assert window.host.current_snapshot["persistence"]["file_name"] == "g73-save-failure.project.json"
    finally:
        window.close()
        QApplication.processEvents()


def _fake_monitor_worker_popen(real_popen, mode: str):
    """Intercept only the legacy Monitor worker subprocess; pass all other Popen calls through."""

    def fake(command, *args, **kwargs):
        if not any("monitor_worker" in str(part) for part in command):
            return real_popen(command, *args, **kwargs)
        status_path = command[command.index("--status") + 1]
        if mode == "silent":
            payload = {"stage": "silent", "reason": "synthetic silent monitor worker"}
            exit_code = 0
        else:
            payload = {"stage": "failed", "message": "synthetic monitor failure"}
            exit_code = 1
        code = (
            "import json,sys\nfrom pathlib import Path\n"
            f"Path({str(status_path)!r}).write_text(json.dumps({payload!r}),encoding='utf-8')\n"
            f"sys.exit({exit_code})\n"
        )
        return real_popen([sys.executable, "-c", code], *args, **kwargs)

    return fake


def test_native_spike_play_pause_cold_warm_seek_natural_end_and_lightweight_playhead(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    project_path = tmp_path / "g74-playback.project.json"
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=project_path,
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native playback window ready")
        assert window.play_button.text() == "Play" and window.play_button.isEnabled()
        assert not timeline.is_edit_locked and timeline.is_busy is False
        rev0 = window.host.current_snapshot["revision"]
        apply_calls: list[int] = []
        original_apply = window._apply_snapshot

        def counting_apply(snapshot: dict) -> None:
            apply_calls.append(int(snapshot.get("revision", 0)))
            original_apply(snapshot)

        window._apply_snapshot = counting_apply
        assert json.loads(window.host.getAudioMonitorStatus()).get("state") in ("idle", "ready")

        # Cold cache: the play reply is audio_pending and Host remains paused while Monitor prepares.
        window.play_button.click()
        assert window._playback_waiting is True
        assert window._playback["state"] == "paused"
        assert window.play_button.text() == "Preparing…" and not window.play_button.isEnabled()
        assert "Preparing" in window.footer_status.text()
        assert timeline.is_edit_locked
        assert not window.import_button.isEnabled() and not window.save_button.isEnabled()
        _wait(lambda: window._playback.get("state") == "playing" and not window._playback_waiting,
              "cold-cache playback reaches playing", 30)
        assert window.play_button.text() == "Pause" and window.play_button.isEnabled()
        assert timeline.is_edit_locked
        _wait(lambda: int(json.loads(window.host.getPlayback())["frame"]) >= 75 + 6,
              "playing frames advance", 5)
        frame = int(json.loads(window.host.getPlayback())["frame"])
        assert window._playback["frame"] == frame
        assert window._snapshot["playhead_frame"] == frame
        assert timeline._snapshot["playhead_frame"] == frame
        assert f"f{frame}" in window.playhead_label.text()
        _wait(lambda: int((window._preview_payload or {}).get("frame", 0)) > 75,
              "preview changes during playback", 5)
        assert window.preview_image is not None
        assert window.host.current_snapshot["revision"] == rev0
        assert apply_calls == []  # playback ticks touched only the lightweight playhead view

        # Pause freezes the Host clock; no new tick and the paused-frame preview settles.
        window.play_button.click()
        paused = json.loads(window.host.getPlayback())
        assert window._playback["state"] == "paused" and not window._playback_waiting
        assert window.play_button.text() == "Play" and window.play_button.isEnabled()
        assert not timeline.is_edit_locked
        assert window.save_button.isEnabled() and window.import_button.isEnabled()
        frozen = int(paused["frame"])
        assert window._snapshot["playhead_frame"] == frozen
        _wait(lambda: int((window._preview_payload or {}).get("frame", -1)) == frozen,
              "paused frame preview settles", 5)
        _pump(220)
        assert int(json.loads(window.host.getPlayback())["frame"]) == frozen
        assert apply_calls == []

        # Warm cache: no audio_pending; Play returns state=playing immediately.
        window.play_button.click()
        assert window._playback["state"] == "playing"
        assert not window._playback_waiting and window.play_button.text() != "Preparing…"
        assert window.play_button.text() == "Pause"
        _wait(lambda: int(json.loads(window.host.getPlayback())["frame"]) >= frozen + 3,
              "warm resume advances frames", 5)

        # Playing ruler seek must use playbackCommand seek: revision unchanged, Monitor resync.
        rev_before_seek = window.host.current_snapshot["revision"]
        _click(timeline, QPointF(HEADER_W + 150 * timeline.px_per_frame, 10))
        assert window._playback["state"] == "playing"
        assert window.host.current_snapshot["revision"] == rev_before_seek
        assert window.host._monitor_proc_frame == 150
        now = json.loads(window.host.getPlayback())
        assert 150 <= int(now["frame"]) < 165
        assert window._playback["frame"] == int(now["frame"])
        assert window._snapshot["playhead_frame"] == int(now["frame"])
        _wait(lambda: int((window._preview_payload or {}).get("frame", -1)) >= 150,
              "preview follows playback seek", 5)
        assert apply_calls == []

        # Seek near the tail through the same playing path; Host naturally pauses at total-1.
        _click(timeline, QPointF(HEADER_W + 235 * timeline.px_per_frame, 10))
        assert window._playback["state"] == "playing"
        _wait(lambda: window._playback.get("state") == "paused" and window._playback.get("frame") == 239,
              "natural end pauses at last frame", 8)
        assert window.play_button.text() == "Play" and not timeline.is_edit_locked
        assert window.save_button.isEnabled() and window.import_button.isEnabled()
        _wait(lambda: int((window._preview_payload or {}).get("frame", -1)) == 239,
              "natural end preview settles at last frame", 5)
        assert window.host.current_snapshot["revision"] == rev_before_seek

        # Play at last frame rewinds to0 in Host and resumes through the existing playback path.
        window.play_button.click()
        assert window._playback["state"] == "playing"
        _wait(lambda: window._playback.get("state") == "playing"
              and int(window._playback.get("frame", 240)) < 20, "tail Play rewinds to start", 5)
        assert window.host.current_snapshot["revision"] == rev_before_seek
        window.play_button.click()
        assert window._playback["state"] == "paused"
        assert apply_calls == []
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_playback_blocks_edit_save_import_and_drag_until_pause(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    project = deepcopy(phase12_project)
    for seq in project.sequences:
        for track in seq.tracks:
            if track.kind == "audio":
                track.clips = []
    window = NativeSpikeWindow(project, base_dir=BASE, project_path=tmp_path / "g74-blocks.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "native playback constraints window ready")
        # Build real history: move, move, undo => both Undo and Redo available.
        window._request_move({"clipId": "clip_v2", "timelineStart": 40})
        _wait(lambda: window.host.current_snapshot["revision"] == 2 and window._pending_edit is None
              and _host_idle(window), "constraint setup move 1")
        window._request_move({"clipId": "clip_v2", "timelineStart": 50})
        _wait(lambda: window.host.current_snapshot["revision"] == 3 and window._pending_edit is None
              and _host_idle(window), "constraint setup move 2")
        window.undo_button.click()
        _wait(lambda: window.host.current_snapshot["revision"] == 4 and window._pending_edit is None
              and _host_idle(window), "constraint setup undo")
        _wait(lambda: window.undo_button.isEnabled() and window.redo_button.isEnabled(), "undo and redo available")
        # Seek while paused keeps the existing set_playhead_frame/revision contract; opens space for Add.
        window._request_seek(180)
        _wait(lambda: window.host.current_snapshot["revision"] == 5 and window._snapshot["playhead_frame"] == 180,
              "paused seek for placement")
        # Select a free-space placement asset so Add/Append are meaningfully enabled before playback.
        placement_ready = False
        for row in range(window.asset_list.count()):
            window.asset_list.setCurrentRow(row)
            QApplication.processEvents()
            if window.add_at_playhead_button.isEnabled() or window.append_button.isEnabled():
                placement_ready = True
                break
        assert placement_ready
        _click(timeline, timeline.clip_rect("clip_v2").center())
        assert timeline.selected_clip_id == "clip_v2"
        before = {
            "delete": window.delete_button.isEnabled(), "undo": window.undo_button.isEnabled(),
            "redo": window.redo_button.isEnabled(), "save": window.save_button.isEnabled(),
            "import": window.import_button.isEnabled(), "add": window.add_at_playhead_button.isEnabled(),
            "append": window.append_button.isEnabled(),
        }
        assert before["delete"] and before["undo"] and before["redo"] and before["save"] and before["import"]
        assert before["add"] or before["append"]
        rev_before = window.host.current_snapshot["revision"]

        # Video-only copy: Monitor says silent and Host begins video immediately without audio wait.
        window.play_button.click()
        assert window._playback["state"] == "playing" and not window._playback_waiting
        assert window.play_button.text() == "Pause" and window.play_button.isEnabled()
        assert timeline.is_edit_locked
        for name, button in {
            "delete": window.delete_button, "undo": window.undo_button, "redo": window.redo_button,
            "save": window.save_button, "import": window.import_button,
            "add": window.add_at_playhead_button, "append": window.append_button,
        }.items():
            assert not button.isEnabled(), f"{name} must be disabled while playing"

        # Drag/Trim gesture during playback never enters ghost/drag state.
        rect = timeline.clip_rect("clip_v2")
        start = rect.center(); dx = 20 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is None
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        assert window._pending_edit is None

        # Direct requests are defense-in-depth rejected too; the Host authority is unchanged.
        window._request_delete()
        assert "Pause playback" in window.footer_status.text()
        window._request_save()
        assert "Pause playback" in window.footer_status.text()
        assert window._pending_edit is None and window._save_in_flight is False
        assert window.host.current_snapshot["revision"] == rev_before
        window.play_button.click()
        assert window._playback["state"] == "paused" and not timeline.is_edit_locked
        assert window.play_button.text() == "Play"
        # Pause restores the same controls (selection may have changed to clip_v2 during the blocked press).
        for name, button in {
            "delete": window.delete_button, "undo": window.undo_button, "redo": window.redo_button,
            "save": window.save_button, "import": window.import_button,
            "add": window.add_at_playhead_button, "append": window.append_button,
        }.items():
            if name in ("delete", "add", "append") and not button.isEnabled():
                # Add/Append placement plan is playhead-sensitive while playback advanced; only assert
                # controls that were enabled before remain recovered once paused and selected.
                continue
            assert button.isEnabled(), f"{name} should be enabled again after pause"
        assert window.host.current_snapshot["revision"] == rev_before
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_monitor_async_silent_and_error_fall_back_then_real_play_recovers(
        qapp, phase12_project: Project, tmp_path: Path, monkeypatch) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE,
                               project_path=tmp_path / "g74-monitor-failure.project.json",
                               playhead_frame=75, preview_width=320)
    real_popen = timeline_window_module.subprocess.Popen
    try:
        window.show()
        _wait(lambda: window.timeline.width() > 500 and window.preview_image is not None, "monitor failure window ready")

        # Async worker result stage=silent must not leave the requested Play waiting forever.
        monkeypatch.setattr(timeline_window_module.subprocess, "Popen",
                            _fake_monitor_worker_popen(real_popen, "silent"))
        window.play_button.click()
        assert window._playback_waiting is True and window.play_button.text() == "Preparing…"
        _wait(lambda: window._playback.get("state") == "playing" and not window._playback_waiting,
              "silent Monitor result falls back to video playback", 5)
        assert json.loads(window.host.getAudioMonitorStatus()).get("state") == "silent"
        assert "silent" in window.audio_status_label.text()
        assert window.play_button.text() == "Pause"
        window.play_button.click()
        assert window._playback["state"] == "paused"

        # Async worker failure must surface error, not hang preparing, and must not fake authority.
        monkeypatch.setattr(timeline_window_module.subprocess, "Popen",
                            _fake_monitor_worker_popen(real_popen, "error"))
        window.play_button.click()
        assert window._playback_waiting is True and window.play_button.text() == "Preparing…"
        _wait(lambda: window._playback.get("state") == "playing" and not window._playback_waiting,
              "failed Monitor result falls back to video playback", 5)
        error_status = json.loads(window.host.getAudioMonitorStatus())
        assert error_status.get("state") == "error" and "synthetic monitor failure" in error_status.get("message", "")
        assert "Audio error" in window.audio_status_label.text()
        assert "synthetic monitor failure" in window.audio_status_label.text()
        assert window.play_button.text() == "Pause"
        assert "audio error" in window.footer_status.text()
        window.play_button.click()
        assert window._playback["state"] == "paused"

        # Restore the real Monitor worker: Play retries successfully (no UI-side fake player state).
        monkeypatch.setattr(timeline_window_module.subprocess, "Popen", real_popen)
        window.play_button.click()
        _wait(lambda: window._playback.get("state") == "playing" and not window._playback_waiting,
              "real Monitor retry reaches playing", 30)
        _wait(lambda: json.loads(window.host.getAudioMonitorStatus()).get("state") in ("playing", "ready"),
              "real Monitor audio ready after retry", 5)
        assert "Audio error" not in window.audio_status_label.text()
        assert window.play_button.text() == "Pause"
        window.play_button.click()
        assert window._playback["state"] == "paused"
    finally:
        monkeypatch.setattr(timeline_window_module.subprocess, "Popen", real_popen)
        window.close()
        QApplication.processEvents()


def test_native_spike_g75_full_workflow_import_mixed_tracks_edit_save_reopen_play(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    project_path = tmp_path / "g75-full-workflow.project.json"
    phase12_project.save(project_path)
    narration = tmp_path / "g75-narration.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=660:duration=1.0",
         "-ar", "48000", "-ac", "2", str(narration)],
        check=True,
    )
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=project_path,
                               playhead_frame=180, preview_width=320)
    timeline = window.timeline
    reopened_window: NativeSpikeWindow | None = None
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "G75 workflow window ready")
        old_asset_ids = {a["id"] for a in window._snapshot["project"]["media_assets"]}
        old_clip_ids = {c["id"] for s in window._snapshot["project"]["sequences"]
                        for t in s["tracks"] for c in t["clips"]}
        rev = window.host.current_snapshot["revision"]

        # Real Host import worker: one real video and one generated real WAV (audio-only asset).
        window.import_paths([str((ROOT / "samples" / "v2_pip.mp4").resolve()), str(narration)])
        _wait(lambda: (getattr(window, "last_import_status", {}) or {}).get("state") in ("done", "failed")
              and not window.host._import_busy, "G75 import worker done")
        assert window.last_import_status["state"] == "done"
        assert window.last_import_status.get("counts", {}).get("imported") == 2
        _wait(lambda: window.host.current_snapshot["revision"] > rev and window.asset_list.count() == 5
              and _host_idle(window),
              "G75 imported assets in snapshot/list and preview activation idle")
        new_assets = [a for a in window._snapshot["project"]["media_assets"] if a["id"] not in old_asset_ids]
        project_assets = {a.id: a for a in window.host._project.media_assets}
        video_asset = next(a for a in new_assets if project_assets[a["id"]].kind == "video")
        audio_asset = next(a for a in new_assets if project_assets[a["id"]].kind == "audio")
        assert video_asset["duration_frames"] > 0 and audio_asset["duration_frames"] > 0

        def select_asset(asset_id: str) -> None:
            for row in range(window.asset_list.count()):
                if window.asset_list.item(row).data(Qt.ItemDataRole.UserRole) == asset_id:
                    window.asset_list.setCurrentRow(row)
                    QApplication.processEvents()
                    assert window._selected_asset_id == asset_id
                    return
            raise AssertionError(f"asset {asset_id} not found in native list")

        # Add the imported video at playhead through the actual UI button and Host applyClipEdit.
        select_asset(video_asset["id"])
        assert window.add_at_playhead_button.isEnabled()
        video_plan = dict(window._playhead_plan or {})
        assert video_plan.get("ok") and video_plan.get("timelineStart") == 180
        next_rev = window.host.current_snapshot["revision"]
        window.add_at_playhead_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == next_rev + 1
              and _host_idle(window) and not timeline.is_busy, "G75 imported video Add commit")
        after_add_video = {c["id"] for s in window._snapshot["project"]["sequences"]
                           for t in s["tracks"] for c in t["clips"]}
        new_video_clip_id = next(iter(after_add_video - old_clip_ids))
        new_video_clip = _clip(window._snapshot, new_video_clip_id)
        assert new_video_clip["asset_id"] == video_asset["id"] and new_video_clip["timeline_start"] == 180
        assert timeline.selected_clip_id == new_video_clip_id

        # Add the imported audio-only asset to a compatible audio track at the same playhead.
        select_asset(audio_asset["id"])
        assert window.add_at_playhead_button.isEnabled()
        audio_plan = dict(window._playhead_plan or {})
        assert audio_plan.get("ok") and audio_plan.get("timelineStart") == 180
        assert audio_plan.get("trackId") in ("track_a1", "track_a2")
        next_rev = window.host.current_snapshot["revision"]
        window.add_at_playhead_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == next_rev + 1
              and _host_idle(window) and not timeline.is_busy, "G75 imported audio Add commit")
        after_add_audio = {c["id"] for s in window._snapshot["project"]["sequences"]
                           for t in s["tracks"] for c in t["clips"]}
        new_audio_clip_id = next(iter(after_add_audio - after_add_video))
        new_audio_clip = _clip(window._snapshot, new_audio_clip_id)
        assert new_audio_clip["asset_id"] == audio_asset["id"] and new_audio_clip["timeline_start"] == 180
        audio_track = next(t for s in window._snapshot["project"]["sequences"]
                           for t in s["tracks"] if any(c["id"] == new_audio_clip_id for c in t["clips"]))
        assert audio_track["kind"] == "audio"
        assert timeline.selected_clip_id == new_audio_clip_id

        # Delete / Undo restores the removed video clip.
        _click(timeline, timeline.clip_rect("clip_v3").center())
        assert timeline.selected_clip_id == "clip_v3"
        next_rev = window.host.current_snapshot["revision"]
        window.delete_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == next_rev + 1
              and _host_idle(window), "G75 delete clip_v3")
        assert "clip_v3" not in {c["id"] for s in window._snapshot["project"]["sequences"]
                                  for t in s["tracks"] for c in t["clips"]}
        window.undo_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == next_rev + 2
              and _host_idle(window), "G75 undo delete")
        assert _clip(window._snapshot, "clip_v3")["timeline_start"] == 60

        # Move clip_v2 +30 frames (30 -> 60); then trim its left edge +30 (start 90, source_in 30).
        rect = timeline.clip_rect("clip_v2"); start = rect.center(); dx = 30 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is not None and timeline.ghost["target"] == 60
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(start.x() + dx, start.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        next_rev = window.host.current_snapshot["revision"]
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == next_rev + 1
              and _host_idle(window), "G75 move clip_v2")
        assert _clip(window._snapshot, "clip_v2")["timeline_start"] == 60
        rect = timeline.clip_rect("clip_v2")
        left = QPointF(rect.left() + 1.0, rect.center().y()); dx = 30 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, left, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(left.x() + dx, left.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert timeline.ghost is not None and timeline.ghost["mode"] == "trimStart" and timeline.ghost["target"] == 90
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(left.x() + dx, left.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        next_rev = window.host.current_snapshot["revision"]
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == next_rev + 1
              and _host_idle(window), "G75 trim clip_v2 start")
        moved_trimmed = _clip(window._snapshot, "clip_v2")
        assert (moved_trimmed["timeline_start"], moved_trimmed["source_in"], moved_trimmed["source_out"]) == (90, 30, 120)

        # Move and trim the imported audio clip: exercise non-video track edits and persistence.
        audio_rect = timeline.clip_rect(new_audio_clip_id)
        audio_center = audio_rect.center(); dx = 10 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, audio_center, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(audio_center.x() + dx, audio_center.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(audio_center.x() + dx, audio_center.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        next_rev = window.host.current_snapshot["revision"]
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == next_rev + 1
              and _host_idle(window), "G75 move imported audio clip")
        audio_clip = _clip(window._snapshot, new_audio_clip_id)
        assert audio_clip["timeline_start"] == 190
        old_audio_out = audio_clip["source_out"]
        audio_rect = timeline.clip_rect(new_audio_clip_id)
        right = QPointF(audio_rect.right() - 1.0, audio_rect.center().y())
        dx = -5 * timeline.px_per_frame
        _mouse(timeline, QEvent.Type.MouseButtonPress, right, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseMove, QPointF(right.x() + dx, right.y()),
               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        _mouse(timeline, QEvent.Type.MouseButtonRelease, QPointF(right.x() + dx, right.y()),
               Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        next_rev = window.host.current_snapshot["revision"]
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == next_rev + 1
              and _host_idle(window), "G75 trim imported audio clip end")
        trimmed_audio = _clip(window._snapshot, new_audio_clip_id)
        assert trimmed_audio["timeline_start"] == 190
        assert trimmed_audio["source_out"] == old_audio_out - 5
        assert window._snapshot["persistence"]["dirty"] is True

        # Save the authoritative project, close, reopen from disk, and compare the mixed-track state.
        window.save_button.click()
        _wait(lambda: window.host.current_snapshot["persistence"]["dirty"] is False,
              "G75 Save clears dirty")
        assert "Saved" in window.footer_status.text()
        saved_project = deepcopy(window._snapshot["project"])
        saved_clip_ids = {c["id"] for s in saved_project["sequences"] for t in s["tracks"] for c in t["clips"]}
        assert {new_video_clip_id, new_audio_clip_id, "clip_v3", "clip_v2"} <= saved_clip_ids
    finally:
        window.close()
        QApplication.processEvents()

    try:
        reopened_project = Project.load(project_path, check_files=True)
        reopened_window = NativeSpikeWindow(reopened_project, base_dir=project_path.parent, project_path=project_path,
                                            playhead_frame=180, preview_width=320)
        reopened_timeline = reopened_window.timeline
        reopened_window.show()
        _wait(lambda: reopened_timeline.width() > 500 and reopened_window.preview_image is not None,
              "G75 reopened window ready")
        assert reopened_window._snapshot["project"] == saved_project
        assert reopened_window.asset_list.count() == 5
        assert reopened_window._snapshot["persistence"]["dirty"] is False
        assert not reopened_window.undo_button.isEnabled() and not reopened_window.redo_button.isEnabled()
        reopened_video = _clip(reopened_window._snapshot, new_video_clip_id)
        assert reopened_video["asset_id"] == video_asset["id"] and reopened_video["timeline_start"] == 180
        reopened_audio = _clip(reopened_window._snapshot, new_audio_clip_id)
        assert reopened_audio["asset_id"] == audio_asset["id"]
        assert reopened_audio["timeline_start"] == 190
        assert reopened_audio["source_out"] == trimmed_audio["source_out"]
        reopened_v2 = _clip(reopened_window._snapshot, "clip_v2")
        assert (reopened_v2["timeline_start"], reopened_v2["source_in"], reopened_v2["source_out"]) == (90, 30, 120)
        assert _clip(reopened_window._snapshot, "clip_v3")["timeline_start"] == 60

        # Play the reopened project from the imported/multi-track state; pause after observed progress.
        reopened_window.play_button.click()
        _wait(lambda: reopened_window._playback.get("state") == "playing" and not reopened_window._playback_waiting,
              "G75 reopened project reaches playing", 30)
        _wait(lambda: int(json.loads(reopened_window.host.getPlayback())["frame"]) >= 183,
              "G75 reopened playback frames advance", 5)
        _wait(lambda: int((reopened_window._preview_payload or {}).get("frame", 0)) >= 181,
              "G75 reopened playback preview advances", 5)
        playing = json.loads(reopened_window.host.getPlayback())
        assert playing["state"] == "playing" and int(playing["frame"]) >= 183
        assert reopened_window._snapshot["playhead_frame"] == int(playing["frame"])
        assert reopened_timeline.is_edit_locked and not reopened_window.save_button.isEnabled()
        reopened_window.play_button.click()
        assert reopened_window._playback.get("state") == "paused" and not reopened_timeline.is_edit_locked
        assert reopened_window._snapshot["playhead_frame"] == int(json.loads(reopened_window.host.getPlayback())["frame"])
    finally:
        if reopened_window is not None:
            reopened_window.close()
            QApplication.processEvents()


def test_native_spike_g76_fit_mode_refits_continuous_and_alternating_resizes(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "g76-fit-resize.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "G76 fit-resize window ready")
        timeline.fit(); QApplication.processEvents()
        total = timeline.total_frames()

        def assert_fit_visible() -> None:
            ppf = timeline.px_per_frame
            assert timeline.is_fit_mode
            assert timeline.scroll_frame == 0.0
            expected = timeline._body_width() / max(1, total)
            assert abs(ppf - expected) < 1e-7
            right = HEADER_W + total * ppf
            assert right <= timeline.width() - 24.0 + 0.05
            assert right >= timeline.width() - 24.0 - 0.05
            assert timeline.max_scroll_frame() <= 1e-7
            assert window._snapshot["playhead_frame"] == 75
            assert "f75" in window.playhead_label.text()

        assert_fit_visible()
        reference_ppf = timeline.px_per_frame
        for size in [(1200, 700), (1100, 650), (1000, 620), (900, 580)]:
            window.resize(*size)
            QApplication.processEvents(); _pump(25)
            assert_fit_visible()
            assert timeline.total_frames() == total
        assert timeline.px_per_frame < reference_ppf

        # Alternate larger/smaller repeatedly: full timeline remains visible and ppf returns exactly for same size.
        seen: dict[tuple[int, int], float] = {}
        for size in [(1280, 840), (900, 580), (1200, 700), (900, 580), (1280, 840), (1000, 620)]:
            window.resize(*size)
            QApplication.processEvents(); _pump(25)
            assert_fit_visible()
            if size in seen:
                assert abs(timeline.px_per_frame - seen[size]) < 1e-7
            else:
                seen[size] = timeline.px_per_frame
        assert abs(seen[(1280, 840)] - reference_ppf) < 1e-7

        # Automatic refit on resize keeps the user's vertical scroll (clamped), not only the default top.
        window.resize(1200, 620)
        QApplication.processEvents(); _pump(25)
        assert_fit_visible()
        assert timeline.max_scroll_y() > 0
        for _ in range(10):
            if timeline.scroll_y >= timeline.max_scroll_y() - 0.01:
                break
            _wheel(timeline, -120)
        y_before = timeline.scroll_y
        assert y_before > 0
        window.resize(1100, 600)
        QApplication.processEvents(); _pump(25)
        assert_fit_visible()
        assert abs(timeline.scroll_y - min(y_before, timeline.max_scroll_y())) < 0.05
        assert timeline.scroll_y > 0

        # Fit still exists: explicit Fit resets both axes and future resizes stay in continuous-fit mode.
        window.fit_button.click(); QApplication.processEvents()
        assert timeline.is_fit_mode and timeline.scroll_frame == 0.0 and timeline.scroll_y == 0.0
        window.resize(1000, 620); QApplication.processEvents(); _pump(25)
        assert_fit_visible()

        # Manual zoom leaves fit mode; resize keeps the user's ppf; Fit recovers auto-fit.
        fit_ppf_before_zoom = timeline.px_per_frame
        _wheel(timeline, 120, Qt.KeyboardModifier.ControlModifier)
        assert not timeline.is_fit_mode and timeline.px_per_frame > fit_ppf_before_zoom
        manual_ppf = timeline.px_per_frame
        window.resize(1200, 700); QApplication.processEvents(); _pump(25)
        assert not timeline.is_fit_mode and abs(timeline.px_per_frame - manual_ppf) < 1e-7
        window.fit_button.click(); QApplication.processEvents()
        assert timeline.is_fit_mode and timeline.scroll_frame == 0.0 and timeline.scroll_y == 0.0
        window.resize(900, 580); QApplication.processEvents(); _pump(25)
        assert_fit_visible()
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_g76_zoomed_resize_preserves_ppf_and_scroll_anchor(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE, project_path=tmp_path / "g76-zoom-resize.project.json",
                               playhead_frame=75, preview_width=320)
    timeline = window.timeline
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "G76 zoom-resize window ready")
        timeline.fit(); QApplication.processEvents()
        total = timeline.total_frames()
        fit_ppf = timeline.px_per_frame
        timeline.zoom_at(fit_ppf * 3.0, HEADER_W + timeline._body_width() / 2.0)
        QApplication.processEvents()
        assert not timeline.is_fit_mode
        ppf = timeline.px_per_frame
        max_scroll = timeline.max_scroll_frame()
        assert max_scroll > 0

        def center_frame() -> float:
            return timeline.scroll_frame + timeline._body_width() / (2.0 * timeline.px_per_frame)

        for name, fraction in [("start", 0.0), ("quarter", 0.25), ("middle", 0.5), ("near-end", 0.9), ("end", 1.0)]:
            timeline._scroll_frame = max_scroll * fraction
            timeline.update(); QApplication.processEvents()
            before_scroll = timeline.scroll_frame
            before_center = center_frame()
            window.resize(1200, 620); QApplication.processEvents(); _pump(25)
            assert not timeline.is_fit_mode, name
            assert abs(timeline.px_per_frame - ppf) < 1e-7, name
            new_max = timeline.max_scroll_frame()
            assert new_max >= max_scroll
            assert 0.0 <= timeline.scroll_frame <= new_max + 1e-7
            if fraction == 0.0:
                assert timeline.scroll_frame == 0.0, name
            elif fraction == 1.0:
                assert abs(timeline.scroll_frame - new_max) < 1e-7, name
                visible_end = timeline.scroll_frame + timeline._body_width() / timeline.px_per_frame
                assert abs(visible_end - total) < 1e-5, name
            else:
                assert abs(center_frame() - before_center) < 1e-5, name
            window.resize(1280, 840); QApplication.processEvents(); _pump(25)
            assert not timeline.is_fit_mode and abs(timeline.px_per_frame - ppf) < 1e-7, name
            if fraction == 0.0:
                assert timeline.scroll_frame == 0.0, name
            elif fraction == 1.0:
                assert abs(timeline.scroll_frame - max_scroll) < 1e-5, name
            else:
                assert abs(timeline.scroll_frame - before_scroll) < 1e-5, name

        # Explicit Fit still returns to persistent auto-fit after manual zoom/scroll.
        window.fit_button.click(); QApplication.processEvents()
        assert timeline.is_fit_mode and timeline.scroll_frame == 0.0 and timeline.scroll_y == 0.0
        window.resize(1000, 620); QApplication.processEvents(); _pump(25)
        assert timeline.is_fit_mode and timeline.scroll_frame == 0.0
        assert HEADER_W + total * timeline.px_per_frame <= timeline.width() - 24.0 + 0.05
        _wheel(timeline, 120, Qt.KeyboardModifier.ControlModifier)
        assert not timeline.is_fit_mode
        manual_ppf = timeline.px_per_frame
        window.resize(1200, 700); QApplication.processEvents(); _pump(25)
        assert not timeline.is_fit_mode and abs(timeline.px_per_frame - manual_ppf) < 1e-7
        window.fit_button.click(); QApplication.processEvents()
        assert timeline.is_fit_mode and timeline.scroll_frame == 0.0
        window.resize(900, 580); QApplication.processEvents(); _pump(25)
        assert timeline.is_fit_mode and timeline.scroll_frame == 0.0
        assert HEADER_W + total * timeline.px_per_frame <= timeline.width() - 24.0 + 0.05
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_g81_pip_preset_drag_ghost_move_resize_and_canvas_clamp(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(_g81_two_layer_project(phase12_project), base_dir=BASE,
                               project_path=tmp_path / "g81-pip-drag.project.json",
                               playhead_frame=15, preview_width=320)
    timeline = window.timeline
    canvas = window.preview_label
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "G81 PiP drag window ready")
        assert _preview_is_blue(window.preview_image, 0.5, 0.5)
        _click(timeline, timeline.clip_rect("clip_v2").center())
        assert timeline.selected_clip_id == "clip_v2" and window.pip_button.isEnabled()
        assert canvas.overlay_rect is None

        original_rev = window.host.current_snapshot["revision"]
        window.pip_button.click()
        assert window.pending_action == "setClipTransform" and timeline.is_busy
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == original_rev + 1
              and not timeline.is_busy and _host_idle(window), "G81 PiP preset committed")
        default = (0.5, 0.0, 0.5, 0.5)
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), default)
        assert canvas.overlay_rect is not None
        assert all(abs(a - e) < 1e-6 for a, e in zip(canvas.overlay_rect, default))
        _wait(lambda: int((window._preview_payload or {}).get("ticket", {}).get("revision", 0)) == original_rev + 1
              and _preview_is_blue(window.preview_image, 0.75, 0.25)
              and not _preview_is_blue(window.preview_image, 0.25, 0.75),
              "G81 top-right quarter preview")
        image_rect = canvas.image_display_rect()
        assert abs(image_rect.width() / image_rect.height() - 16.0 / 9.0) < 0.02
        overlay = canvas.overlay_widget_rect()
        assert abs(overlay.left() - (image_rect.left() + 0.5 * image_rect.width())) < 0.6
        assert abs(overlay.top() - image_rect.top()) < 0.6
        assert abs(overlay.right() - image_rect.right()) < 0.6
        assert abs(overlay.bottom() - (image_rect.top() + 0.5 * image_rect.height())) < 0.6

        # Drag the interior: ghost only, Host authority untouched until release.
        pressed_rev = window.host.current_snapshot["revision"]
        press = overlay.center()
        dx = -0.25 * image_rect.width(); dy = 0.25 * image_rect.height()
        _mouse_send(canvas, QEvent.Type.MouseButtonPress, press, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseMove, QPointF(press.x() + dx, press.y() + dy),
                    Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        assert canvas.is_transform_dragging
        ghost = canvas.ghost_rect
        assert ghost is not None and all(abs(a - e) < 1e-4 for a, e in zip(ghost, (0.25, 0.25, 0.5, 0.5)))
        assert window.host.current_snapshot["revision"] == pressed_rev
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), default)
        _mouse_send(canvas, QEvent.Type.MouseButtonRelease, QPointF(press.x() + dx, press.y() + dy),
                    Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        assert window.pending_action == "setClipTransform" and timeline.is_busy
        assert canvas.ghost_rect is None and not canvas.is_transform_dragging
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == pressed_rev + 1
              and not timeline.is_busy and _host_idle(window), "G81 PiP move committed")
        moved = (0.25, 0.25, 0.5, 0.5)
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), moved)
        _wait(lambda: int((window._preview_payload or {}).get("ticket", {}).get("revision", 0)) == pressed_rev + 1
              and _preview_is_blue(window.preview_image, 0.5, 0.5)
              and not _preview_is_blue(window.preview_image, 0.1, 0.1),
              "G81 moved PiP preview")

        # Resize from bottom-right handle to the canvas edge: target ends at x+width=1, y+height=1.
        resized_rev = window.host.current_snapshot["revision"]
        image_rect = canvas.image_display_rect()
        overlay = canvas.overlay_widget_rect()
        br = overlay.bottomRight()
        _mouse_send(canvas, QEvent.Type.MouseButtonPress, br, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseMove,
                    QPointF(br.x() + 0.25 * image_rect.width(), br.y() + 0.25 * image_rect.height()),
                    Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        ghost = canvas.ghost_rect
        assert ghost is not None and all(abs(a - e) < 1e-4 for a, e in zip(ghost, (0.25, 0.25, 0.75, 0.75)))
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), moved)
        assert window.host.current_snapshot["revision"] == resized_rev
        _mouse_send(canvas, QEvent.Type.MouseButtonRelease,
                    QPointF(br.x() + 0.25 * image_rect.width(), br.y() + 0.25 * image_rect.height()),
                    Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == resized_rev + 1
              and not timeline.is_busy and _host_idle(window), "G81 PiP resize committed")
        resized = (0.25, 0.25, 0.75, 0.75)
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), resized)
        _wait(lambda: int((window._preview_payload or {}).get("ticket", {}).get("revision", 0)) == resized_rev + 1
              and _preview_is_blue(window.preview_image, 0.9, 0.9)
              and not _preview_is_blue(window.preview_image, 0.1, 0.1),
              "G81 resized PiP preview")

        # Drag far beyond left/top: UI clamps candidate to canvas; Host accepts boundary x=0,y=0.
        clamp_rev = window.host.current_snapshot["revision"]
        image_rect = canvas.image_display_rect()
        press = canvas.overlay_widget_rect().center()
        _mouse_send(canvas, QEvent.Type.MouseButtonPress, press, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseMove,
                    QPointF(press.x() - 1.5 * image_rect.width(), press.y() - 1.5 * image_rect.height()),
                    Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        ghost = canvas.ghost_rect
        assert ghost is not None and all(abs(a - e) < 1e-4 for a, e in zip(ghost, (0.0, 0.0, 0.75, 0.75)))
        _mouse_send(canvas, QEvent.Type.MouseButtonRelease,
                    QPointF(press.x() - 1.5 * image_rect.width(), press.y() - 1.5 * image_rect.height()),
                    Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == clamp_rev + 1
              and not timeline.is_busy and _host_idle(window), "G81 PiP boundary clamp committed")
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), (0.0, 0.0, 0.75, 0.75))
        _wait(lambda: int((window._preview_payload or {}).get("ticket", {}).get("revision", 0)) == clamp_rev + 1
              and _preview_is_blue(window.preview_image, 0.1, 0.1)
              and not _preview_is_blue(window.preview_image, 0.9, 0.9),
              "G81 clamped PiP preview")
        assert window.host.current_snapshot["revision"] == clamp_rev + 1
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_g81_pip_host_rejections_keep_authority_and_overlay(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    window = NativeSpikeWindow(deepcopy(phase12_project), base_dir=BASE,
                               project_path=tmp_path / "g81-pip-reject.project.json",
                               playhead_frame=45, preview_width=320)
    timeline = window.timeline
    canvas = window.preview_label
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "G81 PiP rejection window ready")
        _click(timeline, timeline.clip_rect("clip_v2").center())
        window.pip_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == 2
              and _host_idle(window) and not timeline.is_busy, "G81 valid V2 PiP for rejection scene")
        quarter = (0.5, 0.0, 0.5, 0.5)
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), quarter)
        assert canvas.overlay_rect is not None
        old_rev = window.host.current_snapshot["revision"]
        old_preview = (window._preview_payload or {}).get("rgba_sha256")

        # Host validation: V3 transformation overlaps transformed V2.
        _click(timeline, timeline.clip_rect("clip_v3").center())
        assert timeline.selected_clip_id == "clip_v3" and window.pip_button.isEnabled()
        window.pip_button.click()
        QApplication.processEvents()
        assert window._pending_edit is None and not timeline.is_busy
        assert window.host.current_snapshot["revision"] == old_rev
        assert window.footer_status.text().startswith("Transform rejected: transform_overlap:")
        assert "at most one nonidentity transformed Clip may be active per frame" in window.footer_status.text()
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), quarter)
        _assert_clip_transform(_clip(window._snapshot, "clip_v3"), (0.0, 0.0, 1.0, 1.0))
        assert canvas.overlay_rect is None
        assert (window._preview_payload or {}).get("rgba_sha256") == old_preview
        assert window.pip_button.isEnabled()

        # Select V2 again. Make the Host lower layer invalid WITHOUT updating UI snapshot:
        # the drag ghost appears, but release must be rejected by the authoritative Host.
        _click(timeline, timeline.clip_rect("clip_v2").center())
        assert timeline.selected_clip_id == "clip_v2" and canvas.overlay_rect is not None
        valid_host_project = deepcopy(window.host._project)
        host_v1 = next(c for s in window.host._project.sequences for t in s.tracks for c in t.clips
                       if c.id == "clip_v1")
        host_v1.source_out = 30  # V1 no longer covers V2 [30,150), but UI snapshot says it does.
        image_rect = canvas.image_display_rect()
        press = canvas.overlay_widget_rect().center()
        dx = -0.25 * image_rect.width()
        _mouse_send(canvas, QEvent.Type.MouseButtonPress, press, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseMove, QPointF(press.x() + dx, press.y()),
                    Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        ghost = canvas.ghost_rect
        assert ghost is not None and all(abs(a - e) < 1e-4 for a, e in zip(ghost, (0.25, 0.0, 0.5, 0.5)))
        assert window.host.current_snapshot["revision"] == old_rev
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), quarter)
        _mouse_send(canvas, QEvent.Type.MouseButtonRelease, QPointF(press.x() + dx, press.y()),
                    Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        QApplication.processEvents()
        assert window._pending_edit is None and not timeline.is_busy
        assert window.host.current_snapshot["revision"] == old_rev
        assert window.footer_status.text().startswith("Transform rejected: transform_lower_layer_not_opaque:")
        assert "requires immediately lower enabled video track 'track_v1' to cover [30,150) completely" \
               in window.footer_status.text()
        assert canvas.ghost_rect is None and not canvas.is_transform_dragging
        assert canvas.overlay_rect is not None
        assert all(abs(a - e) < 1e-6 for a, e in zip(canvas.overlay_rect, quarter))
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), quarter)
        assert (window._preview_payload or {}).get("rgba_sha256") == old_preview
        assert window.pip_button.isEnabled()

        # Restore the Host lower layer and retry the same gesture: now it commits.
        window.host._project = deepcopy(valid_host_project)
        press = canvas.overlay_widget_rect().center()
        image_rect = canvas.image_display_rect()
        dx = -0.25 * image_rect.width()
        _mouse_send(canvas, QEvent.Type.MouseButtonPress, press, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseMove, QPointF(press.x() + dx, press.y()),
                    Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseButtonRelease, QPointF(press.x() + dx, press.y()),
                    Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == old_rev + 1
              and _host_idle(window) and not timeline.is_busy, "G81 retry PiP drag committed")
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), (0.25, 0.0, 0.5, 0.5))
        _wait(lambda: int((window._preview_payload or {}).get("ticket", {}).get("revision", 0)) == old_rev + 1,
              "G81 retry preview refresh")
    finally:
        window.close()
        QApplication.processEvents()


def test_native_spike_g81_pip_save_reopen_play_and_real_export_position_consistency(
        qapp, phase12_project: Project, tmp_path: Path) -> None:
    project_path = tmp_path / "g81-pip-roundtrip.project.json"
    final_transform = (0.30, 0.15, 0.60, 0.60)
    _g81_two_layer_project(phase12_project).save(project_path)
    window = NativeSpikeWindow(_g81_two_layer_project(phase12_project), base_dir=BASE,
                               project_path=project_path, playhead_frame=15, preview_width=320)
    timeline = window.timeline
    canvas = window.preview_label
    reopened: NativeSpikeWindow | None = None
    try:
        window.show()
        _wait(lambda: timeline.width() > 500 and window.preview_image is not None, "G81 roundtrip window ready")
        _click(timeline, timeline.clip_rect("clip_v2").center())
        window.pip_button.click()
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == 2
              and _host_idle(window) and not timeline.is_busy, "G81 roundtrip preset")
        # Move from top-right quarter to x=.30,y=.15 (still width/height .5).
        img = canvas.image_display_rect()
        press = canvas.overlay_widget_rect().center()
        _mouse_send(canvas, QEvent.Type.MouseButtonPress, press, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseMove,
                    QPointF(press.x() - 0.20 * img.width(), press.y() + 0.15 * img.height()),
                    Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseButtonRelease,
                    QPointF(press.x() - 0.20 * img.width(), press.y() + 0.15 * img.height()),
                    Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == 3
              and _host_idle(window) and not timeline.is_busy, "G81 roundtrip move")
        # Resize bottom-right by +.10,.10 -> x=.30,y=.15,w=.60,h=.60.
        img = canvas.image_display_rect()
        br = canvas.overlay_widget_rect().bottomRight()
        _mouse_send(canvas, QEvent.Type.MouseButtonPress, br, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseMove,
                    QPointF(br.x() + 0.10 * img.width(), br.y() + 0.10 * img.height()),
                    Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        _mouse_send(canvas, QEvent.Type.MouseButtonRelease,
                    QPointF(br.x() + 0.10 * img.width(), br.y() + 0.10 * img.height()),
                    Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        _wait(lambda: window._pending_edit is None and window.host.current_snapshot["revision"] == 4
              and _host_idle(window) and not timeline.is_busy, "G81 roundtrip resize")
        _assert_clip_transform(_clip(window._snapshot, "clip_v2"), final_transform)
        _wait(lambda: int((window._preview_payload or {}).get("ticket", {}).get("revision", 0)) == 4
              and _preview_is_blue(window.preview_image, 0.60, 0.45)
              and not _preview_is_blue(window.preview_image, 0.10, 0.10),
              "G81 adjusted PiP preview")

        window.save_button.click()
        _wait(lambda: window.host.current_snapshot["persistence"]["dirty"] is False, "G81 PiP Save clears dirty")
        assert "Saved" in window.footer_status.text()
        saved_project = deepcopy(window._snapshot["project"])
    finally:
        window.close()
        QApplication.processEvents()

    try:
        reopened_project = Project.load(project_path, check_files=True)
        assert reopened_project.to_dict() == saved_project
        reopened = NativeSpikeWindow(reopened_project, base_dir=project_path.parent, project_path=project_path,
                                     playhead_frame=15, preview_width=320)
        reopened_timeline = reopened.timeline
        reopened.show()
        _wait(lambda: reopened_timeline.width() > 500 and reopened.preview_image is not None,
              "G81 reopened PiP window ready")
        _assert_clip_transform(_clip(reopened._snapshot, "clip_v2"), final_transform)
        assert reopened._snapshot["persistence"]["dirty"] is False
        assert not reopened.undo_button.isEnabled() and not reopened.redo_button.isEnabled()
        _wait(lambda: _preview_is_blue(reopened.preview_image, 0.60, 0.45)
              and not _preview_is_blue(reopened.preview_image, 0.10, 0.10),
              "G81 reopened persisted PiP preview")

        rev = reopened.host.current_snapshot["revision"]
        reopened.play_button.click()
        assert reopened._playback["state"] == "playing" and not reopened._playback_waiting
        _wait(lambda: int(json.loads(reopened.host.getPlayback())["frame"]) >= 18
              and int((reopened._preview_payload or {}).get("frame", -1)) >= 18,
              "G81 PiP continuous playback advances", 5)
        assert _preview_is_blue(reopened.preview_image, 0.60, 0.45)
        assert not _preview_is_blue(reopened.preview_image, 0.10, 0.10)
        assert reopened.host.current_snapshot["revision"] == rev
        reopened.play_button.click()
        assert reopened._playback["state"] == "paused" and not reopened_timeline.is_edit_locked
        _wait(lambda: _host_idle(reopened), "G81 playback idle before export")

        out = tmp_path / "g81-pip-export.mp4"
        started = json.loads(reopened.host.exportMp4At(json.dumps({"path": str(out), "base_revision": rev})))
        assert started.get("ok") and started.get("status", {}).get("state") == "running", started
        _wait(lambda: json.loads(reopened.host.getExportStatus()).get("state") not in ("running", "cancelling"),
              "G81 PiP real export finished", 120)
        status = json.loads(reopened.host.getExportStatus())
        assert status.get("state") == "done", status
        assert status.get("total_frames") == 60
        assert out.is_file() and out.stat().st_size > 1000
        for frame in (0, 15, 45, 59):
            raw = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(out),
                 "-vf", f"select=eq(n\\,{frame}),scale=320:180:flags=bicubic",
                 "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                capture_output=True, check=True, timeout=60,
            ).stdout
            assert len(raw) == 320 * 180 * 3, frame
            image = np.frombuffer(raw, dtype=np.uint8).reshape(180, 320, 3)

            def export_blue(nx: float, ny: float) -> bool:
                rgb = image[int(round(ny * 179)), int(round(nx * 319))]
                return _is_pip_blue_rgb(int(rgb[0]), int(rgb[1]), int(rgb[2]))

            assert export_blue(0.60, 0.45), frame
            assert not export_blue(0.10, 0.10), frame
            assert not export_blue(0.95, 0.05), frame
        assert reopened.host.current_snapshot["revision"] == rev
        _assert_clip_transform(_clip(reopened._snapshot, "clip_v2"), final_transform)
    finally:
        if reopened is not None:
            reopened.close()
            QApplication.processEvents()
