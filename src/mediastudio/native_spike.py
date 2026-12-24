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
import uuid

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QMouseEvent, QPainter, QPainterPath, QPen, QPixmap, QWheelEvent
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QHBoxLayout, QLabel, QListWidget, QMainWindow,
    QListWidgetItem, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from .core.project import Project
from .native_placement import plan_asset_placement
from .ui.timeline_window import TimelineHost


HEADER_W = 168
RULER_H = 34
TOP_PAD = 4
BOTTOM_PAD = 12
VIDEO_H = 58
AUDIO_H = 46
ROW_GAP = 6
CLIP_INSET = 4
EDGE_HANDLE_PX = 8.0
MIN_ZOOM = 0.12
MAX_ZOOM = 24.0


def _clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))


class PreviewCanvas(QLabel):
    """Preview image plus an optional normalized PiP rectangle overlay (G8.1)."""

    transformDragStarted = Signal(str)
    transformDragCancelled = Signal(str)
    transformRequested = Signal(object)

    HANDLE_PX = 8.0
    MIN_FRAC = 0.05

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._overlay_clip_id: str | None = None
        self._overlay_rect: tuple[float, float, float, float] | None = None
        self._overlay_editable = False
        self._transform_drag: dict | None = None

    @staticmethod
    def _transform_tuple(transform: dict | None) -> tuple[float, float, float, float] | None:
        if not transform:
            return None
        try:
            return tuple(float(transform.get(k, default)) for k, default in
                         (("x", 0.0), ("y", 0.0), ("width", 1.0), ("height", 1.0)))
        except (TypeError, ValueError):
            return None

    @property
    def overlay_rect(self) -> tuple[float, float, float, float] | None:
        return self._overlay_rect

    @property
    def ghost_rect(self) -> tuple[float, float, float, float] | None:
        drag = self._transform_drag
        if drag is not None and drag.get("moved"):
            return tuple(drag["target"])
        return None

    @property
    def is_transform_dragging(self) -> bool:
        return self._transform_drag is not None

    def set_preview_image(self, image: QImage) -> None:
        inner = self.contentsRect().size()
        pixmap = QPixmap.fromImage(image).scaled(
            inner, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        self.setPixmap(pixmap)

    def set_pip_overlay(self, clip_id: str | None, transform: dict | None, editable: bool) -> None:
        rect = self._transform_tuple(transform)
        enabled = bool(editable and rect is not None)
        if (clip_id == self._overlay_clip_id and rect == self._overlay_rect
                and enabled == self._overlay_editable):
            return
        if self._transform_drag is not None:
            self._transform_drag = None
            self.transformDragCancelled.emit("project or selection updated")
        self._overlay_clip_id = clip_id
        self._overlay_rect = rect
        self._overlay_editable = enabled
        self.update()

    def _image_rect(self) -> QRectF:
        pixmap = self.pixmap()
        if pixmap is None or pixmap.isNull():
            return QRectF()
        contents = self.contentsRect()
        x = contents.x() + (contents.width() - pixmap.width()) / 2.0
        y = contents.y() + (contents.height() - pixmap.height()) / 2.0
        return QRectF(x, y, pixmap.width(), pixmap.height())

    def image_display_rect(self) -> QRectF:
        return QRectF(self._image_rect())

    def _rect_to_widget(self, rect: tuple[float, float, float, float]) -> QRectF:
        image = self._image_rect()
        x, y, width, height = rect
        return QRectF(image.x() + x * image.width(), image.y() + y * image.height(),
                      width * image.width(), height * image.height())

    def overlay_widget_rect(self) -> QRectF | None:
        if self._overlay_rect is None:
            return None
        image = self._image_rect()
        if image.width() <= 0 or image.height() <= 0:
            return None
        return self._rect_to_widget(self._overlay_rect)

    def _pointer_normalized(self, pos: QPointF) -> tuple[float, float]:
        image = self._image_rect()
        return ((pos.x() - image.x()) / image.width(), (pos.y() - image.y()) / image.height())

    @staticmethod
    def _corner(rect: QRectF, corner: str) -> QPointF:
        if corner == "top-left":
            return rect.topLeft()
        if corner == "top-right":
            return rect.topRight()
        if corner == "bottom-left":
            return rect.bottomLeft()
        return rect.bottomRight()

    def _target_transform(self, drag: dict, pointer: tuple[float, float]) -> tuple[float, float, float, float]:
        x, y, width, height = drag["original"]
        px, py = drag["press_norm"]
        dx, dy = pointer[0] - px, pointer[1] - py
        minimum = self.MIN_FRAC
        if drag["mode"] == "move":
            return (round(_clamp(x + dx, 0.0, 1.0 - width), 6),
                    round(_clamp(y + dy, 0.0, 1.0 - height), 6), width, height)
        corner = drag["corner"]
        left, right = x, x + width
        top, bottom = y, y + height
        if "left" in corner:
            left = _clamp(left + dx, 0.0, right - minimum)
        else:
            right = _clamp(right + dx, left + minimum, 1.0)
        if "top" in corner:
            top = _clamp(top + dy, 0.0, bottom - minimum)
        else:
            bottom = _clamp(bottom + dy, top + minimum, 1.0)
        return (round(left, 6), round(top, 6), round(right - left, 6), round(bottom - top, 6))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if (event.button() != Qt.MouseButton.LeftButton or self._overlay_rect is None
                or not self._overlay_editable):
            super().mousePressEvent(event)
            return
        rect = self.overlay_widget_rect()
        if rect is None or rect.width() <= 0 or rect.height() <= 0:
            super().mousePressEvent(event)
            return
        pos = event.position()
        corner = None
        for name in ("top-left", "top-right", "bottom-left", "bottom-right"):
            point = self._corner(rect, name)
            if abs(pos.x() - point.x()) <= self.HANDLE_PX and abs(pos.y() - point.y()) <= self.HANDLE_PX:
                corner = name
                break
        if corner is None:
            if not rect.contains(pos):
                super().mousePressEvent(event)
                return
            mode = "move"
        else:
            mode = "resize"
        self._transform_drag = {
            "clip_id": self._overlay_clip_id, "original": self._overlay_rect,
            "target": self._overlay_rect, "mode": mode, "corner": corner,
            "press_widget": QPointF(pos), "press_norm": self._pointer_normalized(pos), "moved": False,
        }
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        drag = self._transform_drag
        if drag is not None and event.buttons() & Qt.MouseButton.LeftButton:
            if not drag["moved"]:
                pos = event.position()
                if math.hypot(pos.x() - drag["press_widget"].x(),
                              pos.y() - drag["press_widget"].y()) < QApplication.startDragDistance():
                    event.accept()
                    return
                drag["moved"] = True
                self.transformDragStarted.emit(str(drag["clip_id"]))
            drag["target"] = self._target_transform(drag, self._pointer_normalized(event.position()))
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        drag = self._transform_drag
        if event.button() == Qt.MouseButton.LeftButton and drag is not None:
            self._transform_drag = None
            self.update()
            if drag["moved"] and drag["target"] != drag["original"]:
                x, y, width, height = drag["target"]
                self.transformRequested.emit({
                    "clipId": drag["clip_id"],
                    "transform": {"x": x, "y": y, "width": width, "height": height},
                })
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().paintEvent(event)
        if self._overlay_rect is None:
            return
        image = self._image_rect()
        if image.width() <= 0 or image.height() <= 0:
            return
        drag = self._transform_drag
        target = drag["target"] if drag is not None and drag.get("moved") else self._overlay_rect
        rect = self._rect_to_widget(tuple(target))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        color = QColor("#6ee7ff") if drag is not None and drag.get("moved") else (
            QColor("#ffd36e") if self._overlay_editable else QColor("#8fb0d1")
        )
        pen = QPen(color, 2.0)
        if drag is not None and drag.get("moved"):
            pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(rect)
        if self._overlay_editable and not (drag is not None and drag.get("moved")):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            for name in ("top-left", "top-right", "bottom-left", "bottom-right"):
                point = self._corner(rect, name)
                painter.drawRect(QRectF(point.x() - 4.0, point.y() - 4.0, 8.0, 8.0))
        x, y, width, height = target
        tag = f"PiP  {x:.2f}, {y:.2f}  ·  {width:.2f} × {height:.2f}"
        painter.setFont(QFont("Segoe UI", 8))
        metrics = QFontMetricsF(painter.font())
        tag_width = metrics.horizontalAdvance(tag) + 10.0
        tag_rect = QRectF(rect.x() + 4.0, rect.y() + 4.0, min(tag_width, max(0.0, rect.width() - 8.0)), 17.0)
        painter.fillRect(tag_rect, QColor(7, 24, 36, 220))
        painter.setPen(color)
        painter.drawText(tag_rect.adjusted(4.0, 0.0, -3.0, 0.0),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, tag)
        painter.end()


class NativeTimelineWidget(QWidget):
    """Self-painted timeline with local selection and a ghost drag preview."""

    selectionChanged = Signal(object)
    moveRequested = Signal(object)
    trimRequested = Signal(object)
    seekRequested = Signal(int)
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
        self._edit_locked = False
        self._px_per_frame = 4.0
        self._scroll_frame = 0.0
        self._scroll_y = 0.0
        self._drag: dict | None = None
        self._has_fitted = False
        self._fit_mode = True
        self._last_width = self.width()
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
    def is_edit_locked(self) -> bool:
        return self._edit_locked

    @property
    def is_fit_mode(self) -> bool:
        return self._fit_mode

    @property
    def is_dragging(self) -> bool:
        return self._drag is not None

    @property
    def drag_mode(self) -> str | None:
        return self._drag.get("mode") if self._drag else None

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

    def _clip_edge_mode(self, clip: dict, row: dict, pos: QPointF) -> str:
        rect = self._clip_rect(clip, row)
        if rect.width() < 10:
            return "move"
        edge = min(EDGE_HANDLE_PX, max(1.5, rect.width() * 0.24))
        if pos.x() <= rect.left() + edge:
            return "trimStart"
        if pos.x() >= rect.right() - edge:
            return "trimEnd"
        return "move"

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

    def set_edit_locked(self, locked: bool) -> None:
        locked = bool(locked)
        if locked == self._edit_locked:
            return
        self._edit_locked = locked
        if self._edit_locked and self._drag:
            self._drag = None
        self.update()

    def set_playhead_frame(self, frame: int) -> None:
        """Lightweight view-only playhead update (no snapshot/list rebuild)."""
        frame = max(0, int(frame))
        if int(self._snapshot.get("playhead_frame", -1)) == frame:
            return
        self._snapshot = {**self._snapshot, "playhead_frame": frame}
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
        self._fit_mode = True
        self._fit_view_to_width(preserve_y=False)

    def _fit_view_to_width(self, *, preserve_y: bool) -> None:
        total = self.total_frames()
        self._px_per_frame = _clamp(self._body_width() / max(1, total), MIN_ZOOM, MAX_ZOOM)
        self._scroll_frame = 0.0
        self._scroll_y = _clamp(self._scroll_y, 0.0, self.max_scroll_y()) if preserve_y else 0.0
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
        self._fit_mode = False
        self.update()

    # ---- Qt events -------------------------------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        old_width = self._last_width
        self._last_width = self.width()
        if self.width() <= HEADER_W + 80:
            self._clamp_scroll()
            self.update()
            return
        if not self._has_fitted:
            self.fit()
            return
        if self._fit_mode:
            self._fit_view_to_width(preserve_y=True)
            return
        old_body = max(1.0, old_width - HEADER_W - 24.0)
        old_total = self.total_frames()
        old_max = max(0.0, old_total - old_body / self._px_per_frame)
        old_scroll = self._scroll_frame
        new_max = self.max_scroll_frame()
        if old_scroll <= 1e-9:
            self._scroll_frame = 0.0
        elif old_scroll >= old_max - 1e-9:
            self._scroll_frame = new_max
        else:
            center = old_scroll + old_body / (2.0 * self._px_per_frame)
            self._scroll_frame = _clamp(center - self._body_width() / (2.0 * self._px_per_frame), 0.0, new_max)
        self._scroll_frame = _clamp(self._scroll_frame, 0.0, new_max)
        self._scroll_y = _clamp(self._scroll_y, 0.0, self.max_scroll_y())
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        if event.position().y() < RULER_H:
            if event.position().x() >= HEADER_W:
                total = self.total_frames()
                frame = int(round(self._scroll_frame + (event.position().x() - HEADER_W) / self._px_per_frame))
                self.seekRequested.emit(max(0, min(total, frame)))
            self._drag = None
            event.accept()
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
        if self._busy or self._edit_locked or row["track"].get("locked"):
            self._drag = None
        else:
            start = int(clip.get("timeline_start", 0))
            end = start + self._clip_duration(clip)
            mode = self._clip_edge_mode(clip, row, event.position())
            self._drag = {
                "mode": mode, "clip_id": clip.get("id"), "track_id": row["track"].get("id"),
                "start": start, "end": end, "press_x": event.position().x(),
                "target": start if mode != "trimEnd" else end, "moved": False,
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
                delta = int(round(dx / self._px_per_frame))
                mode = self._drag.get("mode", "move")
                if mode == "trimStart":
                    self._drag["target"] = max(0, min(self._drag["end"] - 1, self._drag["start"] + delta))
                elif mode == "trimEnd":
                    self._drag["target"] = max(self._drag["start"] + 1, self._drag["end"] + delta)
                else:
                    self._drag["target"] = max(0, self._drag["start"] + delta)
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag:
            drag = self._drag
            self._drag = None
            self.update()
            if drag["moved"]:
                mode = drag.get("mode", "move")
                if mode == "move" and drag["target"] != drag["start"]:
                    self.moveRequested.emit({"clipId": drag["clip_id"], "timelineStart": drag["target"]})
                elif mode == "trimStart" and drag["target"] != drag["start"]:
                    self.trimRequested.emit({"clipId": drag["clip_id"], "edge": "start", "timelineStart": drag["target"]})
                elif mode == "trimEnd" and drag["target"] != drag["end"]:
                    self.trimRequested.emit({"clipId": drag["clip_id"], "edge": "end", "timelineEnd": drag["target"]})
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
                self._fit_mode = False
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
                ghost_y = row["y"] + CLIP_INSET
                ghost_height = row["height"] - CLIP_INSET * 2
                mode = ghost.get("mode", "move")
                if mode == "trimStart":
                    ghost_rect = QRectF(x, ghost_y, max(1.0, rect.right() - x), ghost_height)
                    label = f"TRIM START → f{ghost['target']}"
                elif mode == "trimEnd":
                    ghost_rect = QRectF(rect.x(), ghost_y, max(1.0, x - rect.x()), ghost_height)
                    label = f"TRIM END → f{ghost['target']}"
                else:
                    ghost_rect = QRectF(x, ghost_y, rect.width(), ghost_height)
                    label = f"DROP → f{ghost['target']}"
                painter.setPen(QPen(QColor("#8ed3ff"), 1.7, Qt.PenStyle.DashLine))
                painter.setBrush(QColor(69, 159, 219, 76))
                painter.drawRoundedRect(ghost_rect, 7, 7)
                painter.setPen(QColor("#d6f0ff"))
                painter.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
                painter.drawText(ghost_rect.adjusted(8, 2, -8, -2), Qt.AlignmentFlag.AlignCenter, label)
                break

        if not sequence or total == 0:
            painter.setPen(QColor("#8299b7"))
            painter.setFont(QFont("Segoe UI", 11))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No clips in this sequence")
        painter.end()


class NativeSpikeWindow(QMainWindow):
    """Native window: import, add/append, ghost move/trim, delete, undo/redo, save, play/pause, preview."""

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
        self._pending_edit: dict | None = None
        self._save_in_flight = False
        self._playback: dict = json.loads(self.host.getPlayback())
        self._audio_monitor: dict = json.loads(self.host.getAudioMonitorStatus())
        self._export_status: dict = json.loads(self.host.getExportStatus())
        self._playback_waiting = False
        self._selected_asset_id: str | None = None
        self._playhead_plan: dict | None = None
        self._append_plan: dict | None = None
        self._cancel_notice: str | None = None
        self._initialized = False
        self._build_ui(preview_width)
        self.host.snapshotChanged.connect(self._on_snapshot_changed)
        self.host.previewChanged.connect(self._on_preview_changed)
        self.host.projectCommandCompleted.connect(self._on_project_command_completed)
        self.host.mediaImportChanged.connect(self._on_media_import_changed)
        self.host.playbackChanged.connect(self._on_playback_changed)
        self.host.audioMonitorChanged.connect(self._on_audio_monitor_changed)
        self.host.exportChanged.connect(self._on_export_changed)
        self._apply_snapshot(self._snapshot)
        self._refresh_import_status()
        self._refresh_audio_monitor_status()
        self._refresh_preview_from_host()
        self._initialized = True

    @property
    def preview_image(self) -> QImage | None:
        return self._preview_image

    @property
    def selected_asset_id(self) -> str | None:
        return self._selected_asset_id

    @property
    def pending_action(self) -> str | None:
        return self._pending_edit.get("action") if self._pending_edit else None

    @property
    def _pending_move(self) -> tuple[int, str, int] | None:
        """Compatibility view of the pending edit for older native tests."""
        pending = self._pending_edit
        if pending and pending.get("action") == "moveClip":
            return (pending["operation_id"], pending["clip_id"], pending["target"])
        return None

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
        self.preview_label = PreviewCanvas()
        self.preview_label.setText("Preview worker starting…")
        self.preview_label.transformDragStarted.connect(self._on_pip_drag_started)
        self.preview_label.transformDragCancelled.connect(self._on_pip_drag_cancelled)
        self.preview_label.transformRequested.connect(self._on_pip_transform_requested)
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
        self.audio_status_label = QLabel("Audio: idle")
        self.audio_status_label.setStyleSheet("color: #8fb0d1; font-size: 9pt;")
        info_col.addWidget(self.audio_status_label)
        self.import_button = QPushButton("Import media…")
        self.import_button.setToolTip("Choose media files; probing and import use the existing Host worker")
        self.import_button.clicked.connect(self.choose_import_files)
        self.save_button = QPushButton("Save Project")
        self.save_button.setToolTip("Save the authoritative Host Project to its current file")
        self.save_button.clicked.connect(self._request_save)
        self.play_button = QPushButton("Play")
        self.play_button.setToolTip("Play/pause with the existing Host playback and preview")
        self.play_button.clicked.connect(self._request_playback_toggle)
        self.pip_button = QPushButton("PiP Quarter")
        self.pip_button.setToolTip("Set the selected video clip to the top-right quarter PiP layout")
        self.pip_button.clicked.connect(self._request_pip_preset)
        project_actions = QHBoxLayout(); project_actions.setSpacing(6)
        project_actions.addWidget(self.import_button)
        project_actions.addWidget(self.save_button)
        project_actions.addWidget(self.play_button)
        project_actions.addWidget(self.pip_button)
        project_actions.addStretch()
        info_col.addLayout(project_actions)
        self.export_button = QPushButton("Export MP4…")
        self.export_button.setMinimumWidth(112)
        self.export_button.setToolTip("Export the current timeline to an MP4 using the existing Host export worker")
        self.export_button.clicked.connect(self.choose_export_path)
        self.cancel_export_button = QPushButton("Cancel Export")
        self.cancel_export_button.setMinimumWidth(104)
        self.cancel_export_button.setToolTip("No export is running")
        self.cancel_export_button.clicked.connect(self._request_cancel_export)
        self.export_status_label = QLabel("Export: idle")
        self.export_status_label.setStyleSheet("color: #8fb0d1; font-size: 9pt;")
        self.export_status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.export_progress = QProgressBar()
        self.export_progress.setRange(0, 100)
        self.export_progress.setValue(0)
        self.export_progress.setTextVisible(False)
        self.export_progress.setFixedWidth(110)
        self.export_progress.setFixedHeight(18)
        export_actions = QHBoxLayout(); export_actions.setSpacing(6)
        export_actions.addWidget(self.export_button)
        export_actions.addWidget(self.cancel_export_button)
        export_actions.addWidget(self.export_status_label, 1)
        export_actions.addWidget(self.export_progress)
        info_col.addLayout(export_actions)
        self.asset_list = QListWidget()
        self.asset_list.setMaximumHeight(82)
        self.asset_list.setToolTip("Media assets in the canonical project (imported files appear here)")
        self.asset_list.currentItemChanged.connect(self._on_asset_selection_changed)
        info_col.addWidget(self.asset_list, 1)
        asset_actions = QHBoxLayout(); asset_actions.setSpacing(6)
        self.add_at_playhead_button = QPushButton("Add at Playhead")
        self.add_at_playhead_button.setToolTip("Add the selected asset at the current playhead")
        self.add_at_playhead_button.clicked.connect(lambda: self._request_add("playhead"))
        self.append_button = QPushButton("Append")
        self.append_button.setToolTip("Append the selected asset at the timeline end")
        self.append_button.clicked.connect(lambda: self._request_add("append"))
        asset_actions.addWidget(self.add_at_playhead_button)
        asset_actions.addWidget(self.append_button)
        info_col.addLayout(asset_actions)
        self.asset_placement_label = QLabel("Select an asset to add to the timeline.")
        self.asset_placement_label.setFixedHeight(18)
        self.asset_placement_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.asset_placement_label.setStyleSheet("color: #9bb9d8; font-size: 9pt;")
        info_col.addWidget(self.asset_placement_label)
        top.addLayout(info_col, 1)
        root.addLayout(top)

        self.timeline = NativeTimelineWidget(self)
        self.timeline.selectionChanged.connect(self._on_selection_changed)
        self.timeline.moveRequested.connect(self._request_move)
        self.timeline.trimRequested.connect(self._request_trim)
        self.timeline.seekRequested.connect(self._request_seek)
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
        self.undo_button = QPushButton("Undo")
        self.undo_button.setToolTip("Undo the last edit using Host history")
        self.undo_button.clicked.connect(self._request_undo)
        self.redo_button = QPushButton("Redo")
        self.redo_button.setToolTip("Redo the next edit using Host history")
        self.redo_button.clicked.connect(self._request_redo)
        self.delete_button = QPushButton("Delete Clip")
        self.delete_button.setToolTip("Delete the selected clip (lift; no ripple)")
        self.delete_button.clicked.connect(self._request_delete)
        footer.addWidget(self.undo_button)
        footer.addWidget(self.redo_button)
        footer.addWidget(self.delete_button)
        hint = QLabel("ruler seek · drag move · edges trim · wheel scroll · Shift pan · Ctrl zoom")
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
        self._update_clip_actions()
        self._refresh_pip_overlay()

    def _on_drag_started(self, clip_id: str) -> None:
        self._cancel_notice = None
        verb = "Trimming" if self.timeline.drag_mode in ("trimStart", "trimEnd") else "Dragging"
        self._set_status(f"{verb} {clip_id}…", "info")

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
        selected_asset_id = self._selected_asset_id
        self.asset_list.blockSignals(True)
        try:
            self.asset_list.clear()
            selected_item: QListWidgetItem | None = None
            for asset in project.get("media_assets", []):
                item = QListWidgetItem(
                    f"{asset.get('name') or asset.get('id')}  ·  {asset.get('width', '?')}×{asset.get('height', '?')}"
                )
                item.setData(Qt.ItemDataRole.UserRole, asset.get("id"))
                self.asset_list.addItem(item)
                if asset.get("id") == selected_asset_id:
                    selected_item = item
            self.asset_list.setCurrentItem(selected_item)
            self._selected_asset_id = selected_asset_id if selected_item is not None else None
        finally:
            self.asset_list.blockSignals(False)
        self._on_selection_changed(self.timeline.selected_clip_id)
        self._update_controls()
        preview_error = getattr(self.host, "preview_error", None)
        if preview_error:
            # Host retains the authoritative committed project but the preview
            # pipeline is unavailable. Do not leave the last frame looking valid.
            self._preview_image = None
            self._preview_payload = None
            self.preview_label.clear()
            self.preview_label.setText("Preview unavailable")
            self._set_status(f"Preview error: {preview_error}", "error")
        elif self.footer_status.text().startswith("Preview error:"):
            self._set_status("Preview worker ready", "info")
        self.statusBar().showMessage(
            f"{self.footer_status.text()} · {project.get('name', 'MediaStudio')} / rev {snapshot.get('revision', '?')}"
        )

    def _update_controls(self) -> None:
        importing = self._is_importing()
        exporting = self._is_export_active()
        blocked = self._edit_controls_blocked()
        self.import_button.setEnabled(not blocked)
        persistence = self._snapshot.get("persistence") or {}
        save_available = bool(persistence.get("save_available"))
        self.save_button.setEnabled(save_available and not blocked)
        self.save_button.setToolTip(
            f"Save the authoritative Host Project to {persistence.get('file_name')}" if save_available
            else "No project path; Save As is not part of G7.3"
        )
        self.timeline.set_edit_locked(self._is_playback_active() or exporting)
        play_blocked = self._pending_edit is not None or importing or self._save_in_flight or exporting
        if self._playback_waiting:
            self.play_button.setText("Preparing…")
            self.play_button.setEnabled(False)
            self.play_button.setToolTip("Preparing audio through the existing Host Monitor")
        elif self._playback.get("state") == "playing":
            self.play_button.setText("Pause")
            self.play_button.setEnabled(not play_blocked)
            self.play_button.setToolTip("Pause playback at the current frame")
        else:
            self.play_button.setText("Play")
            self.play_button.setEnabled(not play_blocked)
            self.play_button.setToolTip("Play from the current playhead using Host playback and preview")
        self._refresh_asset_placements()
        self._update_clip_actions()
        self._refresh_pip_overlay()
        self.export_button.setEnabled(not blocked)
        self.export_button.setText("Exporting…" if exporting else "Export MP4…")
        export_state = self._export_status.get("state")
        self.cancel_export_button.setEnabled(export_state == "running")
        self.cancel_export_button.setToolTip(
            "Cancel the running export; existing target files are not replaced" if export_state == "running"
            else "Cancellation already requested" if export_state == "cancelling"
            else "No export is running"
        )
        self._refresh_export_ui()

    def _update_clip_actions(self) -> None:
        history = self._snapshot.get("history") or {}
        blocked = self._edit_controls_blocked()
        self.undo_button.setEnabled(not blocked and bool(history.get("can_undo")))
        self.redo_button.setEnabled(not blocked and bool(history.get("can_redo")))
        self.delete_button.setEnabled(not blocked and self.timeline.selected_clip_id is not None)

    def _is_importing(self) -> bool:
        return bool((getattr(self, "last_import_status", {}) or {}).get("state") == "probing")

    # ---- playback (G7.4) -------------------------------------------------
    def _is_playback_active(self) -> bool:
        return self._playback.get("state") == "playing" or self._playback_waiting

    def _edit_controls_blocked(self) -> bool:
        return (self._pending_edit is not None or self._is_importing()
                or self._save_in_flight or self._is_playback_active() or self._is_export_active())

    # ---- Native export (G8.3) -------------------------------------------
    def _is_export_active(self) -> bool:
        return self._export_status.get("state") in ("running", "cancelling") \
            or getattr(self.host, "_export_proc", None) is not None

    def _refresh_export_ui(self) -> None:
        status = self._export_status
        state = status.get("state", "idle")
        name = str(status.get("output_name") or Path(str(status.get("output_path") or "")).name or "export")
        elapsed = float(status.get("elapsed_seconds") or 0.0)
        progress = status.get("progress")
        colour = "#8fb0d1"
        if state == "running":
            stage = str(status.get("stage") or "preparing")
            if isinstance(progress, (int, float)) and not isinstance(progress, bool):
                pct = max(0, min(100, int(progress)))
                self.export_progress.setRange(0, 100)
                self.export_progress.setValue(pct)
                progress_text = f"{pct}%"
            else:
                self.export_progress.setRange(0, 0)
                progress_text = "…"
            text = f"Exporting {name} · {stage} {progress_text} · {elapsed:.1f}s"
            colour = "#ffd36e"
        elif state == "cancelling":
            self.export_progress.setRange(0, 0)
            text = f"Export cancelling {name}… · {elapsed:.1f}s"
            colour = "#ffd36e"
        elif state == "done":
            self.export_progress.setRange(0, 100)
            self.export_progress.setValue(100)
            size = int(status.get("size_bytes") or 0)
            text = f"Export complete · {name} · {size / (1024 * 1024):.2f} MB · {elapsed:.1f}s"
            colour = "#9fe0bd"
        elif state == "failed":
            self.export_progress.setRange(0, 100)
            self.export_progress.setValue(0)
            text = f"Export failed · {status.get('code') or 'export_failed'}: {status.get('message') or ''}".strip()
            colour = "#ff9ba5"
        elif state == "cancelled":
            self.export_progress.setRange(0, 100)
            self.export_progress.setValue(0)
            text = "Export cancelled · existing target preserved"
            colour = "#ffd36e"
        else:
            self.export_progress.setRange(0, 100)
            self.export_progress.setValue(0)
            text = "Export: idle"
        self.export_status_label.setText(text)
        self.export_status_label.setStyleSheet(f"color: {colour}; font-size: 9pt;")
        path_tip = str(status.get("output_path") or "")
        self.export_status_label.setToolTip(f"{text}\n{path_tip}".strip())
        self.export_progress.setToolTip(text)

    def _set_export_status(self, status: dict, *, announce: bool = True) -> None:
        previous = str(self._export_status.get("state") or "idle")
        self._export_status = dict(status)
        current = str(self._export_status.get("state") or "idle")
        self._refresh_export_ui()
        if announce and current != previous:
            name = str(self._export_status.get("output_name") or Path(str(self._export_status.get("output_path") or "")).name or "export")
            if current == "running":
                self._set_status(f"Exporting {name}…", "pending")
            elif current == "cancelling":
                self._set_status(f"Cancelling export {name}…", "pending")
            elif current == "done":
                size = int(self._export_status.get("size_bytes") or 0)
                elapsed = float(self._export_status.get("elapsed_seconds") or 0.0)
                self._set_status(f"Export complete → {name} · {size / (1024 * 1024):.2f} MB · {elapsed:.1f}s", "ok")
            elif current == "failed":
                message = self._export_status.get("message") or self._export_status.get("code") or "export failed"
                self._set_status(f"Export failed: {message}", "error")
            elif current == "cancelled":
                self._set_status(str(self._export_status.get("message") or "Export cancelled. Existing target files were not replaced."), "pending")
        self._update_controls()

    def _refresh_export_status(self, *, announce: bool = False) -> None:
        try:
            self._set_export_status(json.loads(self.host.getExportStatus()), announce=announce)
        except Exception:
            pass

    def _on_export_changed(self, raw: str) -> None:
        try:
            status = json.loads(raw)
        except Exception:
            return
        self._set_export_status(status)

    def choose_export_path(self) -> None:
        if self._is_export_active():
            self._set_status("An export is already in progress", "pending")
            return
        if self._edit_controls_blocked():
            self._set_status("Finish the current operation before exporting", "pending")
            return
        project_path = getattr(self.host, "_project_path", None)
        project_name = str((self._snapshot.get("project") or {}).get("name") or "export")
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in project_name).strip("_") or "export"
        start = (project_path.parent / "exports" if project_path else Path.cwd() / "exports") / f"{safe}.mp4"
        path, _ = QFileDialog.getSaveFileName(self, "Export MP4", str(start), "MPEG-4 video (*.mp4)")
        if not path:
            self._set_status("Export cancelled before start", "info")
            return
        self.export_to_path(path)

    def export_to_path(self, path: str | Path) -> dict:
        target = str(Path(path).expanduser().resolve())
        if self._is_export_active():
            self._set_status("An export is already in progress", "pending")
            return {"ok": False, "code": "export_in_progress", "message": "An export is already in progress"}
        if self._edit_controls_blocked():
            message = "Finish or cancel the current operation before exporting"
            self._set_status(message, "pending")
            return {"ok": False, "code": "export_blocked", "message": message}
        payload = {"path": target, "base_revision": int(self._snapshot.get("revision", 0))}
        try:
            reply = json.loads(self.host.exportMp4At(json.dumps(payload)))
        except Exception as exc:
            reply = {"ok": False, "code": "export_failed", "message": str(exc)}
        if reply.get("ok"):
            # exportChanged was emitted synchronously by Host.install export status above.
            self._refresh_export_status(announce=False)
            return reply
        if reply.get("code") == "export_in_progress":
            self._refresh_export_status(announce=False)
            self._set_status("An export is already in progress", "pending")
        elif isinstance(reply.get("status"), dict):
            self._set_export_status(reply["status"], announce=True)
        else:
            message = str(reply.get("message") or reply.get("code") or "export could not start")
            self._set_export_status({
                **self._export_status, "state": "failed", "stage": "failed",
                "code": reply.get("code", "export_failed"), "message": message,
                "output_name": Path(target).name, "output_path": target, "progress": None,
            }, announce=True)
        return reply

    def _request_cancel_export(self) -> None:
        state = self._export_status.get("state")
        if state == "cancelling":
            self._set_status("Cancellation already requested…", "pending")
            return
        if state != "running":
            self._set_status("No active export to cancel", "info")
            self._refresh_export_status(announce=False)
            return
        try:
            reply = json.loads(self.host.cancelExport())
        except Exception as exc:
            self._set_status(f"Cancel failed: {exc}", "error")
            return
        if not reply.get("ok"):
            self._refresh_export_status(announce=True)
            if reply.get("code") == "no_active_export":
                if self._export_status.get("state") not in ("done", "failed", "cancelled"):
                    self._set_status("Export already finished or cancelled", "info")
            else:
                self._set_status(f"Cancel not accepted: {reply.get('code')}: {reply.get('message', '')}", "error")
            return
        self._set_status("Cancelling export…", "pending")
        self._refresh_export_status(announce=False)

    # ---- PiP transform (G8.1) -------------------------------------------
    def _clip_track_in_snapshot(self, snapshot: dict, clip_id: str | None) -> tuple[dict, dict] | None:
        if not clip_id:
            return None
        for sequence in (snapshot.get("project") or {}).get("sequences", []):
            for track in sequence.get("tracks", []):
                for clip in track.get("clips", []):
                    if clip.get("id") == clip_id:
                        return clip, track
        return None

    @staticmethod
    def _transform_text(transform: dict | None) -> str:
        t = transform or {}
        return (f"x{float(t.get('x', 0.0)):.2f} y{float(t.get('y', 0.0)):.2f} "
                f"w{float(t.get('width', 1.0)):.2f} h{float(t.get('height', 1.0)):.2f}")

    def _refresh_pip_overlay(self) -> None:
        clip_id = self.timeline.selected_clip_id
        found = self._clip_track_in_snapshot(self._snapshot, clip_id)
        clip = found[0] if found is not None else None
        track = found[1] if found is not None else None
        is_video = bool(clip is not None and track is not None and track.get("kind") == "video")
        blocked = self._edit_controls_blocked()
        trial = None
        if is_video and clip is not None:
            transform = clip.get("transform") or {}
            try:
                identity = (float(transform.get("x", 0.0)) == 0.0
                            and float(transform.get("y", 0.0)) == 0.0
                            and float(transform.get("width", 1.0)) == 1.0
                            and float(transform.get("height", 1.0)) == 1.0)
            except (TypeError, ValueError):
                identity = True
            if not identity:
                trial = transform
        if trial is not None:
            self.preview_label.set_pip_overlay(str(clip_id), trial, not blocked)
        else:
            self.preview_label.set_pip_overlay(None, None, False)
        self.pip_button.setEnabled(is_video and not blocked)
        self.pip_button.setToolTip(
            "Set the selected video clip to the top-right quarter PiP layout" if is_video
            else "Select a video clip to apply the PiP preset"
        )

    def _on_pip_drag_started(self, clip_id: str) -> None:
        self._cancel_notice = None
        self._set_status(f"Dragging PiP {clip_id}… release to apply", "info")

    def _on_pip_drag_cancelled(self, reason: str) -> None:
        self._cancel_notice = f"PiP drag cancelled: {reason}"
        self._set_status(self._cancel_notice, "pending")

    def _on_pip_transform_requested(self, request: object) -> None:
        if not isinstance(request, dict):
            return
        transform = request.get("transform")
        clip_id = request.get("clipId")
        if not isinstance(transform, dict) or not isinstance(clip_id, str) or not clip_id:
            return
        self._request_transform(clip_id, transform, origin="drag")

    def _request_pip_preset(self) -> None:
        if self._pending_edit is not None:
            self._set_status("Wait for the current edit transaction", "pending")
            return
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._is_importing():
            self._set_status("Wait for import probing to finish", "pending")
            return
        if self._save_in_flight:
            self._set_status("Wait for the current save transaction", "pending")
            return
        if self._is_playback_active():
            self._set_status("Pause playback before editing", "pending")
            return
        clip_id = self.timeline.selected_clip_id
        found = self._clip_track_in_snapshot(self._snapshot, clip_id)
        if found is None or found[1].get("kind") != "video":
            self._set_status("Select a video clip first", "error")
            return
        self._request_transform(str(clip_id), {"x": 0.5, "y": 0.0, "width": 0.5, "height": 0.5}, origin="pip")

    def _request_transform(self, clip_id: str, transform: dict, origin: str = "drag") -> None:
        if self._pending_edit is not None:
            self._set_status("Wait for the current edit transaction", "pending")
            return
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._is_importing():
            self._set_status("Wait for import probing to finish", "pending")
            return
        if self._save_in_flight:
            self._set_status("Wait for the current save transaction", "pending")
            return
        if self._is_playback_active():
            self._set_status("Pause playback before editing", "pending")
            return
        if not clip_id:
            return
        try:
            clean = {key: float(transform.get(key, default)) for key, default in
                     (("x", 0.0), ("y", 0.0), ("width", 1.0), ("height", 1.0))}
        except (AttributeError, TypeError, ValueError):
            return
        self._cancel_notice = None
        command = {
            "type": "setClipTransform", "clipId": clip_id, "transform": clean,
            "base_revision": int(self._snapshot.get("revision", 0)),
            "playhead_frame": int(self._snapshot.get("playhead_frame", 0)),
        }
        try:
            reply = json.loads(self.host.applyClipEdit(json.dumps(command)))
        except Exception as exc:
            self._set_status(f"Transform failed: {exc}", "error")
            return
        if not reply.get("ok"):
            message = " ".join(str(reply.get("message") or "").split())
            self._set_status(
                f"Transform rejected: {reply.get('code', 'transform_rejected')}: {message}", "error"
            )
            self._update_controls()
            return
        if reply.get("pending"):
            self._begin_pending(reply, "setClipTransform", clip_id=clip_id, transform=clean, origin=origin)
            verb = "Applying PiP layout to" if origin == "pip" else "Updating PiP"
            self._set_status(f"{verb} {clip_id} · waiting for authoritative commit…", "pending")
            return
        snapshot = reply.get("snapshot")
        if snapshot is not None:
            self._apply_snapshot(snapshot)
        if reply.get("changed"):
            clip = self._clip_in_snapshot(self._snapshot, clip_id)
            if clip is not None:
                self._set_status(
                    f"PiP {clip_id} → {self._transform_text(clip.get('transform'))} "
                    f"· rev {self._snapshot.get('revision', '?')}", "ok"
                )
        else:
            self._set_status("Transform no change (same PiP layout)", "info")
        self._update_controls()

    def _apply_playback_view(self, playback: dict) -> None:
        try:
            frame = int(playback.get("frame", self._snapshot.get("playhead_frame", 0)))
            revision = int(playback.get("revision", self._snapshot.get("revision", 0)))
        except (TypeError, ValueError):
            return
        if revision != int(self._snapshot.get("revision", -1)):
            return
        self._snapshot = {**self._snapshot, "playhead_frame": frame}
        self.timeline.set_playhead_frame(frame)
        self.playhead_label.setText(f"playhead f{frame} / {self.timeline.total_frames()}f")

    def _on_playback_changed(self, raw: str) -> None:
        try:
            playback = json.loads(raw)
        except Exception:
            return
        if not isinstance(playback, dict):
            return
        previous_state = str(self._playback.get("state", "paused"))
        new_state = str(playback.get("state", previous_state))
        was_waiting = self._playback_waiting
        self._playback = playback
        if new_state in ("playing", "paused"):
            self._playback_waiting = False
        self._apply_playback_view(playback)
        frame = playback.get("frame", self._snapshot.get("playhead_frame", 0))
        state_changed = new_state != previous_state
        if state_changed:
            if new_state == "playing":
                if (self._audio_monitor or {}).get("state") == "error":
                    self._set_status(f"Playing from f{frame} · audio error — video only", "error")
                else:
                    self._set_status(f"Playing from f{frame}", "ok")
            elif new_state == "paused":
                self._set_status(f"Paused at f{frame}", "info")
        # Per-tick path above only touches playhead view/label. Full control/snapshot
        # refresh happens only on a state transition (or pending-audio clear).
        if state_changed or was_waiting:
            self._update_controls()

    def _refresh_audio_monitor_status(self) -> None:
        try:
            self._on_audio_monitor_changed(self.host.getAudioMonitorStatus())
        except Exception:
            pass

    def _on_audio_monitor_changed(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        self._audio_monitor = payload
        state = str(payload.get("state") or "unknown")
        message = str(payload.get("message") or "").replace("\n", " ").strip()
        short = message if len(message) <= 140 else message[:137] + "…"
        if state == "preparing":
            text = "Audio: preparing…"
        elif state == "ready":
            text = "Audio: ready"
        elif state == "playing":
            text = "Audio: playing"
        elif state == "silent":
            text = "Audio: silent — video only" + (f" ({short})" if short else "")
        elif state == "unavailable":
            text = "Audio unavailable — video plays silently" + (f" ({short})" if short else "")
        elif state == "error":
            text = "Audio error: " + (short or "mixdown failed")
        elif state == "idle":
            text = "Audio: idle"
        else:
            text = f"Audio: {state}" + (f" — {short}" if short else "")
        self.audio_status_label.setText(text)
        self.audio_status_label.setToolTip(message or text)
        colour = "#ff9ba5" if state == "error" else "#ffd36e" if state in ("preparing", "unavailable") else "#8fb0d1"
        self.audio_status_label.setStyleSheet(f"color: {colour}; font-size: 9pt;")
        if state == "error":
            self._set_status(f"Audio error: {short or 'mixdown failed'} — video continues silently", "error")

    def _request_playback_toggle(self) -> None:
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._pending_edit is not None or self._save_in_flight or self._is_importing():
            self._set_status("Wait for the current operation before playback", "pending")
            return
        if self._playback_waiting:
            return
        self._request_playback_action("pause" if self._playback.get("state") == "playing" else "play")

    def _request_playback_action(self, action: str) -> None:
        self._cancel_notice = None
        try:
            reply = json.loads(self.host.playbackCommand(json.dumps({"action": action})))
        except Exception as exc:
            self._set_status(f"Playback failed: {exc}", "error")
            return
        if not reply.get("ok"):
            self._set_status(
                f"Playback failed: {reply.get('code', 'playback_failed')}: {reply.get('message', '')}", "error"
            )
            try:
                self._playback = json.loads(self.host.getPlayback())
            except Exception:
                pass
            self._update_controls()
            return
        playback = reply.get("playback")
        if isinstance(playback, dict):
            self._playback = playback
            self._apply_playback_view(playback)
        if action == "play" and reply.get("audio_pending"):
            self._playback_waiting = True
            self._set_status("Preparing audio playback…", "pending")
        elif action == "pause":
            self._playback_waiting = False
            self._set_status(f"Paused at f{self._playback.get('frame', 0)}", "info")
        elif self._playback.get("state") == "playing":
            self._playback_waiting = False
            if (self._audio_monitor or {}).get("state") == "error":
                self._set_status(f"Playing from f{self._playback.get('frame', 0)} · audio error — video only", "error")
            else:
                self._set_status(f"Playing from f{self._playback.get('frame', 0)}", "ok")
        self._update_controls()

    def _request_playback_seek(self, frame: int) -> None:
        try:
            reply = json.loads(self.host.playbackCommand(json.dumps({"action": "seek", "frame": int(frame)})))
        except Exception as exc:
            self._set_status(f"Seek failed: {exc}", "error")
            return
        if not reply.get("ok"):
            self._set_status(
                f"Seek failed: {reply.get('code', 'playback_failed')}: {reply.get('message', '')}", "error"
            )
            return
        playback = reply.get("playback")
        if isinstance(playback, dict):
            self._playback = playback
            self._apply_playback_view(playback)
        self._set_status(
            f"Playhead -> f{self._playback.get('frame', frame)} · playing · rev {self._snapshot.get('revision', '?')}",
            "info",
        )
        self._update_controls()

    # ---- asset placement (G7.0) ------------------------------------------
    def _on_asset_selection_changed(self, current: QListWidgetItem | None,
                                    previous: QListWidgetItem | None = None) -> None:
        self._selected_asset_id = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        self._refresh_asset_placements()

    def _asset(self, asset_id: str) -> dict | None:
        project = self._snapshot.get("project") or {}
        return next((a for a in project.get("media_assets", []) if a.get("id") == asset_id), None)

    def _asset_label(self, asset_id: str) -> str:
        asset = self._asset(asset_id)
        return str(asset.get("name") or asset_id) if asset else asset_id

    def _new_clip_id(self) -> str:
        existing = {c.get("id") for s in (self._snapshot.get("project") or {}).get("sequences", [])
                    for t in s.get("tracks", []) for c in t.get("clips", [])}
        while True:
            candidate = f"clip_{uuid.uuid4().hex[:12]}"
            if candidate not in existing:
                return candidate

    def _plan_for(self, asset_id: str, mode: str, new_clip_id: str) -> dict:
        return plan_asset_placement(
            self._snapshot.get("project") or {}, str(self._snapshot.get("sequence_id") or ""),
            asset_id, int(self._snapshot.get("playhead_frame", 0)), mode, new_clip_id,
        )

    def _refresh_asset_placements(self) -> None:
        asset_id = self._selected_asset_id
        if not asset_id:
            self._playhead_plan = None
            self._append_plan = None
            self.asset_placement_label.setText("Select an asset to add to the timeline.")
            self.add_at_playhead_button.setEnabled(False)
            self.append_button.setEnabled(False)
            for button in (self.add_at_playhead_button, self.append_button):
                button.setToolTip("Select an asset first")
            return
        candidate = self._new_clip_id()
        self._playhead_plan = self._plan_for(asset_id, "playhead", candidate)
        self._append_plan = self._plan_for(asset_id, "append", candidate)
        def target(label: str, plan: dict) -> str:
            if plan.get("ok"):
                return f"{label} -> {plan.get('trackName', '?')} @ f{plan.get('timelineStart', '?')}"
            return f"{label}: {plan.get('message') or plan.get('code', 'unavailable')}"
        self.asset_placement_label.setText(
            f"{target('Playhead', self._playhead_plan)}  ·  {target('Append', self._append_plan)}"
        )
        blocked = self._edit_controls_blocked()
        self.add_at_playhead_button.setEnabled(not blocked and bool(self._playhead_plan.get("ok")))
        self.append_button.setEnabled(not blocked and bool(self._append_plan.get("ok")))
        self.add_at_playhead_button.setToolTip(
            f"Add full asset at f{self._playhead_plan.get('timelineStart')} on "
            f"{self._playhead_plan.get('trackName')}" if self._playhead_plan.get("ok")
            else str(self._playhead_plan.get("message") or self._playhead_plan.get("code"))
        )
        self.append_button.setToolTip(
            f"Append full asset at f{self._append_plan.get('timelineStart')} on "
            f"{self._append_plan.get('trackName')}" if self._append_plan.get("ok")
            else str(self._append_plan.get("message") or self._append_plan.get("code"))
        )

    def _begin_pending(self, reply: dict, action: str, **meta: object) -> None:
        self._pending_edit = {"operation_id": int(reply.get("operation_id", 0)), "action": action, **meta}
        self.timeline.set_busy(True)
        self._update_controls()

    def _request_seek(self, frame: int) -> None:
        if self._pending_edit is not None or self.timeline.is_busy:
            self._set_status("Seek ignored: edit transaction pending", "pending")
            return
        if self._is_importing():
            self._set_status("Seek ignored: import probing in progress", "pending")
            return
        if self._playback_waiting:
            self._set_status("Seek ignored: audio playback is preparing", "pending")
            return
        if self._playback.get("state") == "playing":
            self._request_playback_seek(int(frame))
            return
        before = int(self._snapshot.get("revision", 0))
        try:
            self.host.set_playhead_frame(int(frame))
        except Exception as exc:
            self._set_status(f"Seek failed: {exc}", "error")
            return
        after = int(self._snapshot.get("revision", 0))
        if after == before:
            self._set_status("Seek not accepted (preview worker busy)", "error")
            return
        self._cancel_notice = None
        self._set_status(f"Playhead -> f{self._snapshot.get('playhead_frame', frame)} · rev {after}", "info")

    def _request_add(self, mode: str) -> None:
        if mode not in ("playhead", "append"):
            return
        if self._pending_edit is not None:
            self._set_status("Wait for the current edit transaction", "pending")
            return
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._is_importing():
            self._set_status("Wait for import probing to finish", "pending")
            return
        if self._is_playback_active():
            self._set_status("Pause playback before editing", "pending")
            return
        asset_id = self._selected_asset_id
        if not asset_id:
            self._set_status("Select an asset first", "error")
            return
        new_clip_id = self._new_clip_id()
        plan = self._plan_for(asset_id, mode, new_clip_id)
        if not plan.get("ok"):
            self._refresh_asset_placements()
            self._set_status(f"Cannot add asset: {plan.get('code')}: {plan.get('message', '')}", "error")
            return
        self._cancel_notice = None
        command = {
            "type": "addClip", "assetId": asset_id, "trackId": plan["trackId"],
            "timelineStart": int(plan["timelineStart"]), "newClipId": new_clip_id,
            "base_revision": int(self._snapshot.get("revision", 0)),
            "playhead_frame": int(self._snapshot.get("playhead_frame", 0)),
        }
        try:
            reply = json.loads(self.host.applyClipEdit(json.dumps(command)))
        except Exception as exc:
            self._set_status(f"Add failed: {exc}", "error")
            return
        if not reply.get("ok"):
            self._set_status(f"Add rejected: {reply.get('code')}: {reply.get('message', '')}", "error")
            self._refresh_asset_placements()
            return
        target = int(plan["timelineStart"])
        track_name = str(plan.get("trackName") or plan["trackId"])
        if reply.get("pending"):
            self._begin_pending(
                reply, "addClip", clip_id=new_clip_id, asset_id=asset_id, target=target,
                track_id=str(plan["trackId"]), track_name=track_name,
            )
            self._set_status(
                f"Adding {self._asset_label(asset_id)} -> {track_name} @ f{target} · waiting for authoritative commit…",
                "pending",
            )
            return
        snapshot = reply.get("snapshot")
        if snapshot is not None:
            self._apply_snapshot(snapshot)
        if reply.get("changed"):
            self.timeline.select_clip(new_clip_id)
            self._set_status(
                f"Added {self._asset_label(asset_id)} -> {track_name} @ f{target} · rev {self._snapshot.get('revision', '?')}",
                "ok",
            )
        else:
            self._set_status("No change", "info")
        self._update_controls()

    # ---- import ----------------------------------------------------------
    def choose_import_files(self) -> None:
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        project_path = getattr(self.host, "_project_path", None)
        start_dir = str(project_path.parent) if project_path else str(Path.cwd())
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Import media into project", start_dir,
            "Media files (*.mp4 *.mov *.mkv *.m4v *.mp3 *.wav);;All files (*)",
        )
        if paths:
            self.import_paths(paths)

    def import_paths(self, paths: list[str] | tuple[str, ...]) -> None:
        if self._pending_edit is not None:
            self._set_status("Wait for the current edit transaction before importing", "pending")
            return
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._is_playback_active():
            self._set_status("Pause playback before importing", "pending")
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
            self.preview_label.set_preview_image(image)
        except Exception as exc:
            self._set_status(f"Cannot decode Preview PNG: {exc}", "error")

    def _refresh_preview_from_host(self) -> None:
        try:
            self._on_preview_changed(self.host.getPreview())
        except Exception:
            pass

    # ---- edit transaction ------------------------------------------------
    def _request_save(self) -> None:
        if self._save_in_flight:
            return
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._pending_edit is not None:
            self._set_status("Wait for the current edit transaction before saving", "pending")
            return
        if self._is_importing():
            self._set_status("Wait for import probing to finish before saving", "pending")
            return
        if self._is_playback_active():
            self._set_status("Pause playback before saving", "pending")
            return
        persistence = self._snapshot.get("persistence") or {}
        if not persistence.get("save_available"):
            self._set_status("Save failed: no_project_path (Save As is not part of G7.3)", "error")
            return
        self._cancel_notice = None
        try:
            reply = json.loads(self.host.saveProject(""))
        except Exception as exc:
            self._set_status(f"Save failed: {exc}", "error")
            return
        if not reply.get("ok"):
            snapshot = reply.get("snapshot")
            if snapshot is not None:
                self._apply_snapshot(snapshot)
            self._set_status(
                f"Save failed: {reply.get('code', 'save_failed')}: {reply.get('message', '')}", "error"
            )
            self._update_controls()
            return
        if reply.get("deferred"):
            self._save_in_flight = True
            self.timeline.set_busy(True)
            self._update_controls()
            self._set_status("Saving… waiting for active transaction to finish", "pending")
            return
        snapshot = reply.get("snapshot")
        if snapshot is not None:
            self._apply_snapshot(snapshot)
        file_name = (self._snapshot.get("persistence") or {}).get("file_name") or "project"
        self._set_status(f"Saved {file_name} · rev {self._snapshot.get('revision', '?')}", "ok")
        self._update_controls()

    def _finish_deferred_save(self, event: dict) -> None:
        self._save_in_flight = False
        if self._pending_edit is None:
            self.timeline.set_busy(False)
        if event.get("ok"):
            snapshot = event.get("snapshot") or json.loads(self.host.getSnapshot())
            self._apply_snapshot(snapshot)
            file_name = (snapshot.get("persistence") or {}).get("file_name") or "project"
            self._set_status(f"Saved {file_name} · rev {snapshot.get('revision', '?')}", "ok")
        else:
            self._set_status(
                f"Save failed: {event.get('code') or 'save_failed'}: {event.get('message') or ''}", "error"
            )
        self._update_controls()

    def _request_move(self, request: object) -> None:
        if not isinstance(request, dict) or self._pending_edit is not None:
            return
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._is_playback_active():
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
            self._begin_pending(reply, "moveClip", clip_id=clip_id, target=target)
            self._set_status(f"Moving {clip_id} → f{target} · waiting for authoritative commit…", "pending")
            return
        snapshot = reply.get("snapshot")
        if snapshot is not None:
            self._apply_snapshot(snapshot)
        if reply.get("changed"):
            self._set_status(f"Moved {clip_id} → f{target}", "ok")
        else:
            self._set_status("No change (target maps to the current position)", "info")

    def _clip_in_snapshot(self, snapshot: dict, clip_id: str) -> dict | None:
        return next((c for s in snapshot["project"]["sequences"] for t in s["tracks"]
                     for c in t["clips"] if c.get("id") == clip_id), None)

    @staticmethod
    def _clip_boundary(clip: dict, edge: str) -> int | None:
        if edge == "start":
            return clip.get("timeline_start")
        return clip.get("timeline_start", 0) + clip.get("source_out", 0) - clip.get("source_in", 0)

    def _request_trim(self, request: object) -> None:
        if not isinstance(request, dict) or self._pending_edit is not None:
            return
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._is_playback_active():
            return
        edge = request.get("edge")
        if edge not in ("start", "end"):
            return
        clip_id = str(request.get("clipId", ""))
        field = "timelineStart" if edge == "start" else "timelineEnd"
        try:
            target = int(request.get(field))
        except (TypeError, ValueError):
            return
        action = "trimClipStart" if edge == "start" else "trimClipEnd"
        command = {
            "type": action, "clipId": clip_id, field: target,
            "base_revision": int(self._snapshot.get("revision", 0)),
            "playhead_frame": int(self._snapshot.get("playhead_frame", 0)),
        }
        self._cancel_notice = None
        try:
            reply = json.loads(self.host.applyClipEdit(json.dumps(command)))
        except Exception as exc:
            self._set_status(f"Trim failed: {exc}", "error")
            return
        if not reply.get("ok"):
            self._set_status(f"Trim rejected: {reply.get('code')}: {reply.get('message', '')}", "error")
            return
        if reply.get("pending"):
            self._begin_pending(reply, action, clip_id=clip_id, target=target, edge=edge)
            self._set_status(f"Trimming {clip_id} {edge} → f{target} · waiting for authoritative commit…", "pending")
            return
        snapshot = reply.get("snapshot")
        if snapshot is not None:
            self._apply_snapshot(snapshot)
        if reply.get("changed"):
            clip = self._clip_in_snapshot(self._snapshot, clip_id)
            boundary = self._clip_boundary(clip, edge) if clip is not None else None
            self._set_status(
                f"Trimmed {clip_id} {edge} → f{boundary} · rev {self._snapshot.get('revision', '?')}", "ok"
            )
        else:
            self._set_status("Trim no change (clamped to the current boundary)", "info")
        self._update_controls()

    def _request_delete(self) -> None:
        if self._pending_edit is not None:
            self._set_status("Wait for the current edit transaction", "pending")
            return
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._is_importing():
            self._set_status("Wait for import probing to finish", "pending")
            return
        if self._is_playback_active():
            self._set_status("Pause playback before editing", "pending")
            return
        clip_id = self.timeline.selected_clip_id
        if not clip_id:
            self._set_status("Select a clip to delete", "error")
            return
        self._cancel_notice = None
        command = {
            "type": "deleteClip", "clipId": clip_id, "mode": "lift",
            "base_revision": int(self._snapshot.get("revision", 0)),
            "playhead_frame": int(self._snapshot.get("playhead_frame", 0)),
        }
        try:
            reply = json.loads(self.host.applyClipEdit(json.dumps(command)))
        except Exception as exc:
            self._set_status(f"Delete failed: {exc}", "error")
            return
        if not reply.get("ok"):
            self._set_status(f"Delete rejected: {reply.get('code')}: {reply.get('message', '')}", "error")
            return
        if reply.get("pending"):
            self._begin_pending(reply, "deleteClip", clip_id=clip_id)
            self._set_status(f"Deleting {clip_id} · waiting for authoritative commit…", "pending")
            return
        snapshot = reply.get("snapshot")
        if snapshot is not None:
            self._apply_snapshot(snapshot)
        if reply.get("changed"):
            self._set_status(f"Deleted {clip_id} · rev {self._snapshot.get('revision', '?')}", "ok")
        else:
            self._set_status("Delete no change", "info")
        self._update_controls()

    def _request_history(self, redo: bool) -> None:
        label = "Redo" if redo else "Undo"
        if self._pending_edit is not None:
            self._set_status("Wait for the current edit transaction", "pending")
            return
        if self._is_export_active():
            self._set_status("Wait for export to finish or cancel it", "pending")
            return
        if self._is_importing():
            self._set_status("Wait for import probing to finish", "pending")
            return
        if self._is_playback_active():
            self._set_status("Pause playback before editing", "pending")
            return
        self._cancel_notice = None
        payload = json.dumps({
            "base_revision": int(self._snapshot.get("revision", 0)),
            "playhead_frame": int(self._snapshot.get("playhead_frame", 0)),
        })
        try:
            reply = json.loads(self.host.redo(payload) if redo else self.host.undo(payload))
        except Exception as exc:
            self._set_status(f"{label} failed: {exc}", "error")
            return
        if not reply.get("ok"):
            self._set_status(f"{label} rejected: {reply.get('code')}: {reply.get('message', '')}", "error")
            return
        if reply.get("pending"):
            self._begin_pending(reply, "redo" if redo else "undo")
            self._set_status(f"{label} · waiting for authoritative commit…", "pending")
            return
        snapshot = reply.get("snapshot")
        if snapshot is not None:
            self._apply_snapshot(snapshot)
        if reply.get("changed"):
            self._set_status(f"{label} committed · rev {self._snapshot.get('revision', '?')}", "ok")
        else:
            self._set_status(f"{label} no change", "info")
        self._update_controls()

    def _request_undo(self) -> None:
        self._request_history(False)

    def _request_redo(self) -> None:
        self._request_history(True)

    def _on_project_command_completed(self, raw: str) -> None:
        try:
            event = json.loads(raw)
        except Exception:
            return
        if event.get("kind") == "save" and event.get("deferred"):
            self._finish_deferred_save(event)
            return
        pending = self._pending_edit
        if pending is None or event.get("operation_id") != pending.get("operation_id"):
            return
        action = pending.get("action")
        self._pending_edit = None
        self.timeline.set_busy(False)
        if event.get("ok"):
            try:
                snapshot = json.loads(self.host.getSnapshot())
                self._apply_snapshot(snapshot)
                if action == "moveClip":
                    clip_id = pending.get("clip_id")
                    new_start = next(
                        (c.get("timeline_start") for s in snapshot["project"]["sequences"]
                         for t in s["tracks"] for c in t["clips"] if c.get("id") == clip_id), None
                    )
                    self._set_status(f"Moved {clip_id} → f{new_start} · rev {snapshot.get('revision', '?')}", "ok")
                elif action == "addClip":
                    clip_id = pending.get("clip_id")
                    self.timeline.select_clip(str(clip_id) if clip_id else None)
                    self._set_status(
                        f"Added {self._asset_label(str(pending.get('asset_id', '')))} → "
                        f"{pending.get('track_name', '?')} @ f{pending.get('target', '?')} · rev {snapshot.get('revision', '?')}",
                        "ok",
                    )
                elif action in ("trimClipStart", "trimClipEnd"):
                    clip_id = str(pending.get("clip_id", ""))
                    clip = self._clip_in_snapshot(snapshot, clip_id)
                    if clip is None:
                        raise ValueError(f"trimmed clip {clip_id} missing from snapshot")
                    edge = "start" if action == "trimClipStart" else "end"
                    boundary = self._clip_boundary(clip, edge)
                    self._set_status(
                        f"Trimmed {clip_id} {edge} → f{boundary} · rev {snapshot.get('revision', '?')}", "ok"
                    )
                elif action == "setClipTransform":
                    clip_id = str(pending.get("clip_id", ""))
                    clip = self._clip_in_snapshot(snapshot, clip_id)
                    if clip is None:
                        raise ValueError(f"transformed clip {clip_id} missing from snapshot")
                    self._set_status(
                        f"PiP {clip_id} → {self._transform_text(clip.get('transform'))} "
                        f"· rev {snapshot.get('revision', '?')}", "ok"
                    )
                elif action == "deleteClip":
                    self._set_status(
                        f"Deleted {pending.get('clip_id', '')} → rev {snapshot.get('revision', '?')}", "ok"
                    )
                elif action in ("undo", "redo"):
                    self._set_status(
                        f"{'Undo' if action == 'undo' else 'Redo'} committed → rev {snapshot.get('revision', '?')}",
                        "ok",
                    )
                else:
                    self._set_status(f"Edit committed · rev {snapshot.get('revision', '?')}", "ok")
            except Exception as exc:
                self._set_status(f"Edit committed but refresh failed: {exc}", "error")
        else:
            label = ("Transform" if action == "setClipTransform" else "Delete" if action == "deleteClip" else "Undo" if action == "undo"
                     else "Redo" if action == "redo" else "Trim" if action in ("trimClipStart", "trimClipEnd")
                     else "Add" if action == "addClip" else "Move" if action == "moveClip" else "Edit")
            self._set_status(f"{label} rejected: {event.get('code', 'transaction_failed')}: {event.get('message', '')}", "error")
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
