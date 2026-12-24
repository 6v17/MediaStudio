"""Native Qt timeline interaction spike.

This is a deliberately small, proof-of-feel UI over the existing
``TimelineHost``.  It does not add editing commands or change Project/MLT/
worker code.  There is no React, QWebChannel or QWebEngineView here: the
timeline is one native QWidget painted with QPainter.

Run::

    python -m mediastudio.native_spike --project some.project.json --playhead 75
"""

from __future__ import annotations

import argparse
import base64
import json
import math
from pathlib import Path
import sys

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QMouseEvent, QPainter, QPainterPath, QPen, QPixmap, QWheelEvent
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QHBoxLayout, QLabel, QListWidget, QMainWindow,
    QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from .core.project import Project
from .ui.timeline_window import TimelineHost


HEADER_W = 168
RULER_H = 34
TOP_PAD = 4
BOTTOM_PAD = 12
VIDEO_H = 58
AUDIO_H = 46
ROW_GAP = 6
CLIP_INSET = 4
MIN_ZOOM = 0.12
MAX_ZOOM = 24.0


def _clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))


class NativeTimelineWidget(QWidget):
    """Self-painted timeline with local selection and a ghost drag preview."""

    selectionChanged = Signal(object)
    moveRequested = Signal(object)
    dragStarted = Signal(str)
    dragCancelled = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(480, 210)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._snapshot: dict = {}
        self._selected_clip_id: str | None = None
        self._busy = False
        self._px_per_frame = 4.0
        self._scroll_frame = 0.0
        self._scroll_y = 0.0
        self._drag: dict | None = None
        self._has_fitted = False
        self.paint_count = 0

    # ---- data / geometry -------------------------------------------------
    def _sequence(self) -> dict | None:
        project = self._snapshot.get("project") or {}
        sequence_id = self._snapshot.get("sequence_id")
        return next((s for s in project.get("sequences", []) if s.get("id") == sequence_id), None)

    @property
    def selected_clip_id(self) -> str | None:
        return self._selected_clip_id

    @property
    def px_per_frame(self) -> float:
        return self._px_per_frame

    @property
    def scroll_frame(self) -> float:
        return self._scroll_frame

    @property
    def scroll_y(self) -> float:
        return self._scroll_y

    @property
    def is_busy(self) -> bool:
        return self._busy

    @property
    def is_dragging(self) -> bool:
        return self._drag is not None

    @property
    def ghost(self) -> dict | None:
        if not self._drag or not self._drag.get("moved"):
            return None
        return dict(self._drag)

    def total_frames(self) -> int:
        sequence = self._sequence()
        if not sequence:
            return 0
        return max((int(c.get("source_out", 0)) - int(c.get("source_in", 0)) + int(c.get("timeline_start", 0))
                    for t in sequence.get("tracks", []) for c in t.get("clips", [])), default=0)

    def _ordered_tracks(self) -> list[dict]:
        sequence = self._sequence()
        if not sequence:
            return []
        tracks = sequence.get("tracks", [])
        # Show the highest video layer at the top, matching the editor's mental model.
        return [t for t in reversed(tracks) if t.get("kind") == "video"] + [t for t in tracks if t.get("kind") == "audio"]

    def _content_height(self) -> float:
        cursor = RULER_H + TOP_PAD
        for track in self._ordered_tracks():
            cursor += (VIDEO_H if track.get("kind") == "video" else AUDIO_H) + ROW_GAP
        return cursor + BOTTOM_PAD

    def max_scroll_y(self) -> float:
        return max(0.0, self._content_height() - float(self.height()))

    def _body_width(self) -> float:
        return max(80.0, float(self.width()) - HEADER_W - 24.0)

    def max_scroll_frame(self) -> float:
        if self._px_per_frame <= 0:
            return 0.0
        return max(0.0, self.total_frames() - self._body_width() / self._px_per_frame)

    def _rows(self) -> list[dict]:
        cursor = RULER_H + TOP_PAD - self._scroll_y
        rows: list[dict] = []
        for track in self._ordered_tracks():
            height = VIDEO_H if track.get("kind") == "video" else AUDIO_H
            rows.append({"track": track, "y": cursor, "height": height})
            cursor += height + ROW_GAP
        return rows

    @staticmethod
    def _clip_duration(clip: dict) -> int:
        return max(0, int(clip.get("source_out", 0)) - int(clip.get("source_in", 0)))

    def _clip_rect(self, clip: dict, row: dict) -> QRectF:
        start = int(clip.get("timeline_start", 0))
        x = HEADER_W + (start - self._scroll_frame) * self._px_per_frame
        return QRectF(x, row["y"] + CLIP_INSET,
                      max(2.0, self._clip_duration(clip) * self._px_per_frame),
                      row["height"] - CLIP_INSET * 2)

    def track_rows(self) -> list[dict]:
        return [{"track_id": r["track"].get("id"), "name": r["track"].get("name") or "",
                 "kind": r["track"].get("kind"), "y": r["y"], "height": r["height"],
                 "locked": bool(r["track"].get("locked"))} for r in self._rows()]

    def clip_rect(self, clip_id: str) -> QRectF | None:
        for row in self._rows():
            for clip in row["track"].get("clips", []):
                if clip.get("id") == clip_id:
                    return self._clip_rect(clip, row)
        return None

    def _hit_clip(self, pos: QPointF) -> tuple[dict, dict] | None:
        if pos.y() < RULER_H or pos.x() < HEADER_W:
            return None
        for row in self._rows():
            if pos.y() < row["y"] or pos.y() >= row["y"] + row["height"]:
                continue
            for clip in reversed(row["track"].get("clips", [])):
                rect = self._clip_rect(clip, row)
                if rect.left() <= pos.x() <= rect.right() and rect.top() <= pos.y() <= rect.bottom():
                    return clip, row
        return None

    # ---- state -----------------------------------------------------------
    def set_snapshot(self, snapshot: dict) -> None:
        was_dragging = self._drag is not None
        self._snapshot = snapshot
        self._drag = None
        if self._selected_clip_id and self.clip_rect(self._selected_clip_id) is None:
            self._selected_clip_id = None
            self.selectionChanged.emit(None)
        self._scroll_y = _clamp(self._scroll_y, 0.0, self.max_scroll_y())
        self._scroll_frame = _clamp(self._scroll_frame, 0.0, self.max_scroll_frame())
        self.update()
        if was_dragging:
            self.dragCancelled.emit(f"project content updated (rev {snapshot.get('revision', '?')})")

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        if self._busy and self._drag:
            self._drag = None
            self.update()

    def select_clip(self, clip_id: str | None) -> None:
        if clip_id is not None and self.clip_rect(clip_id) is None:
            clip_id = None
        if clip_id == self._selected_clip_id:
            return
        self._selected_clip_id = clip_id
        self.selectionChanged.emit(clip_id)
        self.update()

    def fit(self) -> None:
        total = self.total_frames()
        self._px_per_frame = _clamp(self._body_width() / max(1, total), MIN_ZOOM, MAX_ZOOM)
        self._scroll_frame = 0.0
        self._scroll_y = 0.0
        self._has_fitted = True
        self.update()

    def _clamp_scroll(self) -> None:
        self._scroll_y = _clamp(self._scroll_y, 0.0, self.max_scroll_y())
        self._scroll_frame = _clamp(self._scroll_frame, 0.0, self.max_scroll_frame())

    def zoom_at(self, px_per_frame: float, anchor_x: float) -> None:
        old = self._px_per_frame
        new = _clamp(px_per_frame, MIN_ZOOM, MAX_ZOOM)
        if abs(new - old) < 1e-9:
            return
        body_x = _clamp(anchor_x - HEADER_W, 0.0, self._body_width())
        anchor_frame = self._scroll_frame + body_x / old
        self._px_per_frame = new
        self._scroll_frame = _clamp(anchor_frame - body_x / new, 0.0, self.max_scroll_frame())
        self.update()

    # ---- Qt events -------------------------------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        if not self._has_fitted and self.width() > HEADER_W + 80:
            self.fit()
        else:
            self._clamp_scroll()
            self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        hit = self._hit_clip(event.position())
        if hit is None:
            self.select_clip(None)
            self._drag = None
            super().mousePressEvent(event)
            return
        clip, row = hit
        self.select_clip(clip.get("id"))
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        if self._busy or row["track"].get("locked"):
            self._drag = None
        else:
            self._drag = {
                "clip_id": clip.get("id"), "track_id": row["track"].get("id"),
                "start": int(clip.get("timeline_start", 0)),
                "press_x": event.position().x(), "target": int(clip.get("timeline_start", 0)),
                "moved": False,
            }
        self.update()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag and event.buttons() & Qt.MouseButton.LeftButton:
            dx = event.position().x() - self._drag["press_x"]
            if not self._drag["moved"] and abs(dx) >= QApplication.startDragDistance():
                self._drag["moved"] = True
                self.dragStarted.emit(str(self._drag.get("clip_id") or ""))
            if self._drag["moved"]:
                self._drag["target"] = max(0, self._drag["start"] + int(round(dx / self._px_per_frame)))
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag:
            drag = self._drag
            self._drag = None
            self.update()
            if drag["moved"] and drag["target"] != drag["start"]:
                self.moveRequested.emit({"clipId": drag["clip_id"], "timelineStart": drag["target"]})
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt API
        delta = event.angleDelta().y() or (event.pixelDelta().y() * 4)
        hdelta = event.angleDelta().x() or (event.pixelDelta().x() * 4)
        if delta == 0 and hdelta == 0:
            event.accept()
            return
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            factor = 1.15 ** (delta / 120.0)
            self.zoom_at(self._px_per_frame * factor, event.position().x())
            event.accept()
            return
        horizontal = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier) or abs(hdelta) > abs(delta)
        if horizontal:
            amount = hdelta if abs(hdelta) > abs(delta) else delta
            frames = 80.0 / self._px_per_frame
            next_frame = _clamp(self._scroll_frame - amount / 120.0 * frames, 0.0, self.max_scroll_frame())
            if abs(next_frame - self._scroll_frame) > 1e-9:
                self._scroll_frame = next_frame
                self.update()
        else:
            next_y = _clamp(self._scroll_y - delta / 120.0 * 56.0, 0.0, self.max_scroll_y())
            if abs(next_y - self._scroll_y) > 1e-9:
                self._scroll_y = next_y
                self.update()
        event.accept()

    # ---- painting --------------------------------------------------------
    def _palette(self, track_index: int, audio: bool) -> tuple[QColor, QColor]:
        if audio:
            return QColor("#23405f"), QColor("#183250")
        tops = ["#33315f", "#264b66", "#24534e", "#49405c"]
        bottoms = ["#1d2043", "#183245", "#153c39", "#322c43"]
        return QColor(tops[track_index % len(tops)]), QColor(bottoms[track_index % len(bottoms)])

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        self.paint_count += 1
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#0b1421"))
        rows = self._rows()
        sequence = self._sequence()
        total = self.total_frames()
        body_x = max(0, self.width() - HEADER_W)

        # Header background + rows.
        painter.fillRect(QRectF(0, RULER_H, HEADER_W, self.height() - RULER_H), QColor("#101d2e"))
        for i, row in enumerate(rows):
            track = row["track"]
            y = row["y"]; h = row["height"]
            if y + h < RULER_H or y > self.height():
                continue
            audio = track.get("kind") == "audio"
            row_fill = QColor("#102237") if i % 2 == 0 else QColor("#0d1b2d")
            painter.fillRect(QRectF(0, y, self.width(), h), row_fill)
            painter.fillRect(QRectF(0, y, HEADER_W, h), QColor("#132238") if i % 2 == 0 else QColor("#101d30"))
            painter.setPen(QColor("#233c57"))
            painter.drawLine(QPointF(0, y), QPointF(self.width(), y))
            painter.setPen(QColor("#e4effd"))
            painter.setFont(QFont("Segoe UI", 11, QFont.Weight.DemiBold))
            name = track.get("name") or track.get("id") or "?"
            painter.drawText(QRectF(16, y + 8, HEADER_W - 26, 20), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, str(name))
            painter.setPen(QColor("#7896b7") if not track.get("locked") else QColor("#ffb283"))
            painter.setFont(QFont("Segoe UI", 8))
            badge = "AUDIO" if audio else "VIDEO"
            if track.get("locked"):
                badge += " · LOCKED"
            painter.drawText(QRectF(16, y + h - 23, HEADER_W - 26, 15), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, badge)

        # Ruler + ticks.
        painter.fillRect(QRectF(0, 0, self.width(), RULER_H), QColor("#0e1a2b"))
        painter.setPen(QColor("#29435f"))
        painter.drawLine(QPointF(0, RULER_H - 1), QPointF(self.width(), RULER_H - 1))
        painter.drawLine(QPointF(HEADER_W, 0), QPointF(HEADER_W, self.height()))
        painter.setFont(QFont("Segoe UI", 8))
        candidate_ticks = [1, 2, 5, 10, 15, 30, 60, 120, 240, 600, 1200, 3000]
        interval = next((n for n in candidate_ticks if n * self._px_per_frame >= 78), candidate_ticks[-1])
        first = max(0, math.ceil(self._scroll_frame / interval) * interval)
        last = int(self._scroll_frame + body_x / max(self._px_per_frame, 1e-9))
        frame = first
        while frame <= last and frame <= max(total, 0):
            x = HEADER_W + (frame - self._scroll_frame) * self._px_per_frame
            painter.setPen(QColor("#3b5f82"))
            painter.drawLine(QPointF(x, RULER_H - 10), QPointF(x, RULER_H - 1))
            painter.setPen(QColor("#91abc9"))
            painter.drawText(QRectF(x + 3, 3, 76, RULER_H - 10), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, f"f{frame}")
            frame += interval
        painter.setPen(QColor("#d9e9fa"))
        painter.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
        painter.drawText(QRectF(12, 0, HEADER_W - 20, RULER_H), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "TIMELINE")

        # Clips + local selection overlay.
        clip_rects: dict[str, QRectF] = {}
        for row in rows:
            track = row["track"]
            audio = track.get("kind") == "audio"
            for clip in track.get("clips", []):
                rect = self._clip_rect(clip, row)
                clip_rects[clip.get("id")] = rect
                if rect.right() < HEADER_W or rect.left() > self.width():
                    continue
                top, bottom = self._palette(int(row.get("y", 0)) // max(1, VIDEO_H), audio)
                path = QPainterPath()
                path.addRoundedRect(rect, 7, 7)
                painter.fillPath(path, bottom)
                # soft top highlight
                painter.save()
                painter.setClipPath(path)
                painter.fillRect(QRectF(rect.x(), rect.y(), rect.width(), min(17.0, rect.height() * 0.36)), top)
                painter.restore()
                selected = clip.get("id") == self._selected_clip_id
                border = QColor("#ffe29a") if selected else QColor("#50799e")
                painter.setPen(QPen(border, 2.2 if selected else 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(path)
                if selected:
                    painter.setPen(QPen(QColor("#fff5d0"), 1.0))
                    painter.setBrush(QColor("#fff5d0"))
                    painter.drawEllipse(QPointF(rect.x() + 6, rect.y() + 6), 2.0, 2.0)
                    painter.drawEllipse(QPointF(rect.right() - 6, rect.y() + 6), 2.0, 2.0)
                if rect.width() >= 36:
                    label = clip.get("name") or clip.get("id") or ""
                    painter.setPen(QColor("#edf5ff") if selected else QColor("#d8e8fa"))
                    painter.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold if selected else QFont.Weight.Normal))
                    text_rect = rect.adjusted(10, 3, -9, -3)
                    metrics = QFontMetricsF(painter.font())
                    elided = metrics.elidedText(str(label), Qt.TextElideMode.ElideRight, max(0.0, text_rect.width()))
                    painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)

        # Playhead.
        playhead = int(self._snapshot.get("playhead_frame", 0))
        px = HEADER_W + (playhead - self._scroll_frame) * self._px_per_frame
        if HEADER_W <= px <= self.width():
            painter.setPen(QPen(QColor("#ff795f"), 1.5))
            painter.drawLine(QPointF(px, RULER_H - 6), QPointF(px, self.height()))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#ff795f"))
            painter.drawPolygon([QPointF(px - 5, RULER_H - 11), QPointF(px + 5, RULER_H - 11), QPointF(px, RULER_H - 1)])

        # Ghost preview for a drag that has not been committed.
        ghost = self.ghost
        if ghost:
            for row in rows:
                if row["track"].get("id") != ghost.get("track_id"):
                    continue
                x = HEADER_W + (ghost["target"] - self._scroll_frame) * self._px_per_frame
                rect = self.clip_rect(ghost["clip_id"])
                if rect is None:
                    break
                ghost_rect = QRectF(x, row["y"] + CLIP_INSET, rect.width(), row["height"] - CLIP_INSET * 2)
                painter.setPen(QPen(QColor("#8ed3ff"), 1.7, Qt.PenStyle.DashLine))
                painter.setBrush(QColor(69, 159, 219, 76))
                painter.drawRoundedRect(ghost_rect, 7, 7)
                painter.setPen(QColor("#d6f0ff"))
                painter.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
                label = f"DROP → f{ghost['target']}"
                painter.drawText(ghost_rect.adjusted(8, 2, -8, -2), Qt.AlignmentFlag.AlignCenter, label)
                break

        if not sequence or total == 0:
            painter.setPen(QColor("#8299b7"))
            painter.setFont(QFont("Segoe UI", 11))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No clips in this sequence")
        painter.end()


class NativeSpikeWindow(QMainWindow):
    """Small native window: import, preview, select, ghost drag → Host moveClip."""

    def __init__(self, project: Project, *, base_dir: str | Path | None = None,
                 project_path: str | Path | None = None, playhead_frame: int = 0,
                 preview_width: int = 480, sequence_id: str | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("MediaStudio · Native Timeline Spike")
        self.resize(1280, 840)
        self.setMinimumSize(900, 580)
        self.host = TimelineHost(
            project, base_dir=base_dir, project_path=project_path, sequence_id=sequence_id,
            playhead_frame=playhead_frame, preview_width=preview_width,
            preview_pipeline="formal", parent=self,
        )
        self._snapshot: dict = json.loads(self.host.getSnapshot())
        self._preview_image: QImage | None = None
        self._preview_payload: dict | None = None
        self._pending_move: tuple[int, str, int] | None = None
        self._cancel_notice: str | None = None
        self._initialized = False
        self._build_ui(preview_width)
        self.host.snapshotChanged.connect(self._on_snapshot_changed)
        self.host.previewChanged.connect(self._on_preview_changed)
        self.host.projectCommandCompleted.connect(self._on_project_command_completed)
        self.host.mediaImportChanged.connect(self._on_media_import_changed)
        self._apply_snapshot(self._snapshot)
        self._refresh_import_status()
        self._refresh_preview_from_host()
        self._initialized = True

    @property
    def preview_image(self) -> QImage | None:
        return self._preview_image

    # ---- UI --------------------------------------------------------------
    def _build_ui(self, preview_width: int) -> None:
        self.setStyleSheet(
            "QMainWindow, QWidget { background: #08111d; color: #e4eefc; font-family: 'Segoe UI'; font-size: 10pt; }"
            "QPushButton { background: #1d466d; border: 1px solid #376d9d; border-radius: 5px; padding: 6px 12px; color: #eaf5ff; }"
            "QPushButton:hover { background: #285b88; } QPushButton:disabled { color: #637d98; background: #122337; border-color: #21354c; }"
            "QListWidget { background: #0c1a2b; border: 1px solid #223d58; border-radius: 5px; padding: 4px; color: #cbdff3; }"
            "QListWidget::item { padding: 4px 3px; }"
        )
        central = QWidget(); central.setObjectName("root")
        root = QVBoxLayout(central); root.setContentsMargins(12, 10, 12, 10); root.setSpacing(8)

        top = QHBoxLayout(); top.setSpacing(12)
        self.preview_label = QLabel("Preview worker starting…")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setFixedSize(preview_width, max(1, round(preview_width * 9 / 16)))
        self.preview_label.setStyleSheet("background: #030913; border: 1px solid #223d58; border-radius: 7px; color: #7d99b9;")
        top.addWidget(self.preview_label)

        info_col = QVBoxLayout(); info_col.setSpacing(5)
        heading = QLabel("NATIVE TIMELINE SPIKE")
        heading.setStyleSheet("font-size: 18px; font-weight: 700; color: #f1f7ff; letter-spacing: 1px;")
        info_col.addWidget(heading)
        sub = QLabel("Native QWidget · existing TimelineHost · no React / WebEngine view")
        sub.setStyleSheet("color: #849fbe;")
        info_col.addWidget(sub)
        self.project_label = QLabel("—"); self.project_label.setStyleSheet("color: #cbdcf0;")
        info_col.addWidget(self.project_label)
        self.selection_label = QLabel("Selected: —")
        self.selection_label.setStyleSheet("color: #ffe2a2;")
        info_col.addWidget(self.selection_label)
        self.import_status_label = QLabel("No import running")
        self.import_status_label.setStyleSheet("color: #8fb0d1;")
        info_col.addWidget(self.import_status_label)
        self.import_button = QPushButton("Import media…")
        self.import_button.setToolTip("Choose media files; probing and import use the existing Host worker")
        self.import_button.clicked.connect(self.choose_import_files)
        info_col.addWidget(self.import_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.asset_list = QListWidget()
        self.asset_list.setMaximumHeight(82)
        self.asset_list.setToolTip("Media assets in the canonical project (imported files appear here)")
        info_col.addWidget(self.asset_list, 1)
        top.addLayout(info_col, 1)
        root.addLayout(top)

        self.timeline = NativeTimelineWidget(self)
        self.timeline.selectionChanged.connect(self._on_selection_changed)
        self.timeline.moveRequested.connect(self._request_move)
        self.timeline.dragStarted.connect(self._on_drag_started)
        self.timeline.dragCancelled.connect(self._on_drag_cancelled)
        root.addWidget(self.timeline, 1)

        footer = QHBoxLayout(); footer.setSpacing(12)
        self.revision_label = QLabel("rev —")
        self.playhead_label = QLabel("playhead —")
        self.footer_status = QLabel("Ready")
        self.footer_status.setStyleSheet("color: #a8c8e8;")
        footer.addWidget(self.revision_label); footer.addWidget(self.playhead_label)
        footer.addWidget(self.footer_status, 1)
        hint = QLabel("drag clip: ghost → moveClip · wheel: vertical scroll · Shift+wheel: pan · Ctrl+wheel: zoom")
        hint.setStyleSheet("color: #6e8aa9; font-size: 9pt;")
        footer.addWidget(hint)
        self.fit_button = QPushButton("Fit")
        self.fit_button.setToolTip("Fit the visible timeline width")
        self.fit_button.clicked.connect(self.timeline.fit)
        footer.addWidget(self.fit_button)
        root.addLayout(footer)
        self.setCentralWidget(central)
        self.statusBar().showMessage("Native Spike · starting Preview Worker…")

    # ---- host state ------------------------------------------------------
    def _on_snapshot_changed(self, raw: str) -> None:
        try:
            self._apply_snapshot(json.loads(raw))
        except Exception as exc:
            self._set_status(f"Cannot read snapshot: {exc}", "error")

    def _on_selection_changed(self, clip_id: object) -> None:
        if clip_id:
            self.selection_label.setText(f"Selected: {clip_id}")
        else:
            self.selection_label.setText("Selected: —")

    def _on_drag_started(self, clip_id: str) -> None:
        self._cancel_notice = None
        self._set_status(f"Dragging {clip_id}…", "info")

    def _on_drag_cancelled(self, reason: str) -> None:
        self._cancel_notice = f"Drag cancelled: {reason}"
        self._set_status(self._cancel_notice, "pending")

    def _set_status(self, text: str, tone: str = "info") -> None:
        colours = {"info": "#a8c8e8", "ok": "#9fe0bd", "error": "#ff9ba5", "pending": "#ffd36e"}
        self.footer_status.setText(text)
        self.footer_status.setStyleSheet(f"color: {colours.get(tone, colours['info'])};")
        self.statusBar().showMessage(text)

    def _apply_snapshot(self, snapshot: dict) -> None:
        self._snapshot = snapshot
        self.timeline.set_snapshot(snapshot)
        project = snapshot.get("project") or {}
        seq = self.timeline._sequence() or {}
        self.project_label.setText(
            f"{project.get('name', '')} / {seq.get('name', '')} · "
            f"{seq.get('width', '?')}×{seq.get('height', '?')} @ "
            f"{seq.get('frame_rate', {}).get('num', '?')}/{seq.get('frame_rate', {}).get('den', '?')}"
        )
        self.revision_label.setText(f"rev {snapshot.get('revision', '?')}")
        self.playhead_label.setText(f"playhead f{snapshot.get('playhead_frame', 0)} / {self.timeline.total_frames()}f")
        history = snapshot.get("history") or {}
        if "undo_depth" in history:
            self.revision_label.setText(
                f"rev {snapshot.get('revision', '?')} · undo {history.get('undo_depth', 0)} · redo {history.get('redo_depth', 0)}"
            )
        self.asset_list.clear()
        for asset in project.get("media_assets", []):
            self.asset_list.addItem(f"{asset.get('name') or asset.get('id')}  ·  {asset.get('width', '?')}×{asset.get('height', '?')}")
        self._on_selection_changed(self.timeline.selected_clip_id)
        self._update_controls()
        self.statusBar().showMessage(
            f"{self.footer_status.text()} · {project.get('name', 'MediaStudio')} / rev {snapshot.get('revision', '?')}"
        )

    def _update_controls(self) -> None:
        importing = bool((getattr(self, "last_import_status", {}) or {}).get("state") == "probing")
        self.import_button.setEnabled(self._pending_move is None and not importing)

    # ---- import ----------------------------------------------------------
    def choose_import_files(self) -> None:
        project_path = getattr(self.host, "_project_path", None)
        start_dir = str(project_path.parent) if project_path else str(Path.cwd())
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Import media into project", start_dir,
            "Media files (*.mp4 *.mov *.mkv *.m4v *.mp3 *.wav);;All files (*)",
        )
        if paths:
            self.import_paths(paths)

    def import_paths(self, paths: list[str] | tuple[str, ...]) -> None:
        if self._pending_move is not None:
            self._set_status("Wait for the current edit transaction before importing", "pending")
            return
        self._cancel_notice = None
        payload = json.dumps({"paths": [str(Path(p).expanduser().resolve()) for p in paths]})
        try:
            result = json.loads(self.host.importFiles(payload))
        except Exception as exc:
            self._set_status(f"Import failed to start: {exc}", "error")
            return
        if not result.get("ok"):
            self._set_status(f"Import failed to start: {result.get('code')}: {result.get('message', '')}", "error")
            return
        self._set_status(f"Importing {result.get('total', len(paths))} file(s)…", "pending")
        self._update_controls()

    def _on_media_import_changed(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except Exception:
            return
        self.last_import_status = payload
        state = payload.get("state")
        if state == "probing":
            text = f"Importing {payload.get('completed', 0)}/{payload.get('total', 0)}…"
        elif state == "done":
            counts = payload.get("counts") or {}
            text = f"Import complete · {counts.get('imported', 0)} imported, {counts.get('duplicate', 0)} duplicate"
        elif state == "failed":
            text = f"Import failed: {payload.get('code', 'failed')} {payload.get('message', '')}".strip()
        else:
            text = "No import running"
        self.import_status_label.setText(text)
        if state == "failed":
            self._set_status(text, "error")
        elif state == "done" and self._cancel_notice is None:
            self._set_status(text, "ok")
        self._update_controls()

    def _refresh_import_status(self) -> None:
        try:
            self._on_media_import_changed(self.host.getMediaImportStatus())
        except Exception:
            pass

    # ---- preview ---------------------------------------------------------
    def _on_preview_changed(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
            data_url = payload.get("data_url") or ""
            if not data_url:
                self._preview_image = None
                self._preview_payload = payload
                self.preview_label.clear()
                self.preview_label.setText("No preview for this frame")
                return
            image = QImage.fromData(base64.b64decode(data_url.split(",", 1)[1]), "PNG")
            if image.isNull():
                raise ValueError("empty PNG")
            self._preview_image = image
            self._preview_payload = payload
            pixmap = QPixmap.fromImage(image).scaled(
                self.preview_label.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            self.preview_label.setPixmap(pixmap)
        except Exception as exc:
            self._set_status(f"Cannot decode Preview PNG: {exc}", "error")

    def _refresh_preview_from_host(self) -> None:
        try:
            self._on_preview_changed(self.host.getPreview())
        except Exception:
            pass

    # ---- edit transaction ------------------------------------------------
    def _request_move(self, request: object) -> None:
        if not isinstance(request, dict) or self._pending_move is not None:
            return
        self._cancel_notice = None
        clip_id = str(request.get("clipId", ""))
        try:
            target = int(request.get("timelineStart"))
        except (TypeError, ValueError):
            return
        command = {
            "type": "moveClip", "clipId": clip_id, "timelineStart": target,
            "base_revision": int(self._snapshot.get("revision", 0)),
            "playhead_frame": int(self._snapshot.get("playhead_frame", 0)),
        }
        try:
            reply = json.loads(self.host.applyClipEdit(json.dumps(command)))
        except Exception as exc:
            self._set_status(f"Move failed: {exc}", "error")
            return
        if not reply.get("ok"):
            self._set_status(f"Move rejected: {reply.get('code')}: {reply.get('message', '')}", "error")
            return
        if reply.get("pending"):
            self._pending_move = (int(reply.get("operation_id", 0)), clip_id, target)
            self.timeline.set_busy(True)
            self._set_status(f"Moving {clip_id} → f{target} · waiting for authoritative commit…", "pending")
            self._update_controls()
            return
        snapshot = reply.get("snapshot")
        if snapshot is not None:
            self._apply_snapshot(snapshot)
        if reply.get("changed"):
            self._set_status(f"Moved {clip_id} → f{target}", "ok")
        else:
            self._set_status("No change (target maps to the current position)", "info")

    def _on_project_command_completed(self, raw: str) -> None:
        try:
            event = json.loads(raw)
        except Exception:
            return
        pending = self._pending_move
        if pending is None or event.get("operation_id") != pending[0]:
            return
        _operation, clip_id, requested = pending
        self._pending_move = None
        self.timeline.set_busy(False)
        if event.get("ok"):
            try:
                snapshot = json.loads(self.host.getSnapshot())
                self._apply_snapshot(snapshot)
                rect = self.timeline.clip_rect(clip_id)
                new_start = next(
                    (c.get("timeline_start") for s in snapshot["project"]["sequences"]
                     for t in s["tracks"] for c in t["clips"] if c.get("id") == clip_id), None
                )
                self._set_status(f"Moved {clip_id} → f{new_start} · rev {snapshot.get('revision', '?')}", "ok")
            except Exception as exc:
                self._set_status(f"Move committed but refresh failed: {exc}", "error")
        else:
            self._set_status(f"Move rejected: {event.get('code', 'transaction_failed')}: {event.get('message', '')}", "error")
        self._update_controls()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        try:
            self.host.close()
        finally:
            super().closeEvent(event)


def _default_project() -> Path:
    return Path(__file__).resolve().parents[2] / "samples" / "phase12" / "phase12_demo.project.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MediaStudio native timeline interaction spike (existing Host, no React/WebEngine view)")
    parser.add_argument("--project", type=Path, default=_default_project(), help="canonical project JSON")
    parser.add_argument("--sequence", default=None, help="sequence id (default: active sequence)")
    parser.add_argument("--playhead", type=int, default=0, help="initial integer sequence frame")
    parser.add_argument("--preview-width", type=int, default=480, help="canonical preview raster width")
    args = parser.parse_args(argv)
    path = args.project.expanduser().resolve()
    try:
        project = Project.load(path, check_files=True)
    except Exception as exc:
        print(f"Cannot load canonical project {path}: {exc}", file=sys.stderr)
        return 2
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("MediaStudio Native Timeline Spike")
    try:
        window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path,
                                    playhead_frame=args.playhead, preview_width=args.preview_width,
                                    sequence_id=args.sequence)
    except Exception as exc:
        print(f"Cannot open native timeline spike: {exc}", file=sys.stderr)
        return 2
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
