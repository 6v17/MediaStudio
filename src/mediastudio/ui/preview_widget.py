"""A pure presentation widget: it only draws RGBA frames supplied by the UI."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from ..core.media_engine import FramePacket


class PreviewWidget(QWidget):
    """Letterboxed, resize-aware preview surface (never touches MLT)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("previewSurface")
        self.setMinimumSize(480, 270)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._image: QImage | None = None
        self._status = "等待媒体引擎"
        self._detail = "MLT 正在工作线程中准备第一帧…"
        self._frame_size = (0, 0)

    def set_frame(self, packet: FramePacket) -> bool:
        """Copy RGBA bytes into a detached QImage owned by the GUI thread."""

        if packet.width <= 0 or packet.height <= 0:
            return False
        if len(packet.rgba) != packet.width * packet.height * 4:
            return False
        image = QImage(
            packet.rgba,
            packet.width,
            packet.height,
            packet.width * 4,
            QImage.Format.Format_RGBA8888,
        ).copy()
        if image.isNull():
            return False
        self._image = image
        self._frame_size = (packet.width, packet.height)
        self._status = ""
        self.update()
        return True

    def clear(self, status: str = "等待媒体引擎", detail: str = "") -> None:
        self._image = None
        self._status = status
        self._detail = detail
        self.update()

    def current_image(self) -> QImage | None:
        return self._image

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API name
        del event
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
            | QPainter.RenderHint.TextAntialiasing
        )

        outer = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        clip = QPainterPath()
        clip.addRoundedRect(outer, 18.0, 18.0)
        painter.setClipPath(clip)

        if self._image is None:
            gradient = QLinearGradient(outer.topLeft(), outer.bottomRight())
            gradient.setColorAt(0.0, QColor("#0a1020"))
            gradient.setColorAt(0.55, QColor("#0d1830"))
            gradient.setColorAt(1.0, QColor("#131b38"))
            painter.fillRect(outer, gradient)

            # Decorative orbit rings keep the empty state intentional rather
            # than looking like a missing or crashed preview.
            painter.setPen(QPen(QColor(76, 201, 240, 26), 1.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            center = outer.center()
            for radius in (70, 112, 160):
                painter.drawEllipse(center, radius, radius)

            painter.setPen(QColor("#f3f6ff"))
            font = painter.font()
            font.setPixelSize(26)
            font.setWeight(QFont.Weight.Bold)
            painter.setFont(font)
            title_rect = QRectF(outer.left(), center.y() - 54, outer.width(), 42)
            painter.drawText(title_rect, Qt.AlignmentFlag.AlignCenter, self._status)
            if self._detail:
                painter.setPen(QColor("#8ca0c5"))
                font.setPixelSize(13)
                font.setWeight(QFont.Weight.Normal)
                painter.setFont(font)
                detail_rect = QRectF(outer.left() + 24, center.y() + 2, outer.width() - 48, 60)
                painter.drawText(
                    detail_rect,
                    Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                    self._detail,
                )
        else:
            painter.fillRect(outer, QColor("#050711"))
            iw, ih = self._image.width(), self._image.height()
            margin = 0.0
            available_w = outer.width() - 2 * margin
            available_h = outer.height() - 2 * margin
            scale = min(available_w / iw, available_h / ih)
            target_w = iw * scale
            target_h = ih * scale
            target = QRectF(
                outer.left() + (outer.width() - target_w) / 2.0,
                outer.top() + (outer.height() - target_h) / 2.0,
                target_w,
                target_h,
            )
            painter.drawImage(target, self._image)

        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(130, 158, 214, 62), 1.0))
        painter.drawRoundedRect(outer, 18.0, 18.0)
        painter.end()
