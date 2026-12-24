from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import time

from PySide6.QtCore import QEvent, QPoint, QPointF, QTimer, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication

from mediastudio.core.project import ClipTransform, Project
from mediastudio.native_spike import HEADER_W, NativeSpikeWindow, NativeTimelineWidget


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
