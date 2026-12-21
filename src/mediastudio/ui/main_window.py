"""PySide6 workbench for MediaStudio Phase 0.

The window owns no MLT object.  It sends intention-only calls to the engine
interface and receives copied frames/status objects through Qt signals.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from ..core.media_engine import (
    CompositionInfo,
    ExportResult,
    FramePacket,
    MediaEngine,
    PlaybackState,
)
from ..core.phase0_scenario import OverlaySettings, ProjectModel
from ..engines.mlt.adapter import MltMediaEngine
from .preview_widget import PreviewWidget


def format_time(ms: int) -> str:
    """Format milliseconds as ``MM:SS.mmm`` (or ``HH:MM:SS.mmm``)."""

    ms = max(0, int(ms))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"
    return f"{minutes:02d}:{seconds:02d}.{millis:03d}"


class EngineBridge(QObject):
    """Turns thread-agnostic listener callbacks into Qt queued signals."""

    frame_ready = Signal(object)
    state_changed = Signal(object, int)
    composition_loaded = Signal(object)
    export_finished = Signal(object)
    engine_error = Signal(str)

    def on_frame(self, packet: FramePacket) -> None:
        self.frame_ready.emit(packet)

    def on_state_changed(self, state: PlaybackState, position: int) -> None:
        self.state_changed.emit(state, position)

    def on_composition_loaded(self, info: CompositionInfo) -> None:
        self.composition_loaded.emit(info)

    def on_export_finished(self, result: ExportResult) -> None:
        self.export_finished.emit(result)

    def on_engine_error(self, message: str) -> None:
        self.engine_error.emit(message)


class MainWindow(QMainWindow):
    """The only Phase 0 window: preview, transport and V2 PIP parameters."""

    def __init__(
        self,
        project: ProjectModel,
        engine: MediaEngine | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.project = project
        self.engine = engine if engine is not None else MltMediaEngine()
        self.bridge = EngineBridge(self)
        self.info: CompositionInfo | None = None
        self.state = PlaybackState.STOPPED
        self.loaded = False
        self.exporting = False
        self.last_packet: FramePacket | None = None
        self.last_error: str | None = None

        self._slider_down = False
        self._resume_after_scrub = False
        self._pending_seek: int | None = None
        self._overlay_guard = True
        self._overlay_settings = project.overlay_settings.normalized()
        self._closing = False

        self.setWindowTitle("MediaStudio · Phase 0 — MLT 画中画验证")
        self.resize(1320, 820)
        self.setMinimumSize(1060, 690)
        self._build_ui()
        self._connect_signals()
        self._sync_overlay_controls(self._overlay_settings, emit=False)
        self._apply_controls()
        self.setStyleSheet(STYLESHEET)

        self.engine.set_listener(self.bridge)
        self.engine.start(self.project)

    # -- construction -------------------------------------------------------
    def _build_ui(self) -> None:
        root = QWidget(self)
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(26, 20, 26, 20)
        outer.setSpacing(14)

        header = QHBoxLayout()
        header.setSpacing(12)
        brand = QVBoxLayout()
        brand.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(12)
        title = QLabel("MediaStudio")
        title.setObjectName("brandTitle")
        badge = QLabel("PHASE 0  ·  MLT LAB")
        badge.setObjectName("phaseBadge")
        badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        title_row.addWidget(title)
        title_row.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        subtitle = QLabel("先让两路视频在同一个窗口里动起来。")
        subtitle.setObjectName("brandSubtitle")
        brand.addLayout(title_row)
        brand.addWidget(subtitle)
        header.addLayout(brand, 1)

        self.state_pill = QLabel("●  正在加载引擎")
        self.state_pill.setObjectName("statePill")
        self.state_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.state_pill.setMinimumWidth(142)
        header.addWidget(self.state_pill, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(header)

        content = QHBoxLayout()
        content.setSpacing(18)
        outer.addLayout(content, 1)

        # Left: preview + transport.
        left = QVBoxLayout()
        left.setSpacing(12)
        self.preview_widget = PreviewWidget()
        self.preview_widget.clear(
            "正在启动 MLT 引擎",
            "初始化由后台工作线程完成；界面线程不会等待解码器。",
        )
        left.addWidget(self.preview_widget, 1)

        transport = QFrame()
        transport.setObjectName("card")
        transport_layout = QVBoxLayout(transport)
        transport_layout.setContentsMargins(18, 13, 18, 13)
        transport_layout.setSpacing(10)

        timeline_row = QHBoxLayout()
        timeline_row.setSpacing(14)
        self.timeline_slider = QSlider(Qt.Orientation.Horizontal)
        self.timeline_slider.setObjectName("timeline")
        self.timeline_slider.setRange(0, 0)
        self.timeline_slider.setSingleStep(1)
        self.timeline_slider.setPageStep(30)
        self.time_label = QLabel("00:00.000 / 00:00.000")
        self.time_label.setObjectName("timeLabel")
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.time_label.setMinimumWidth(198)
        timeline_row.addWidget(self.timeline_slider, 1)
        timeline_row.addWidget(self.time_label)
        transport_layout.addLayout(timeline_row)

        button_row = QHBoxLayout()
        button_row.setSpacing(9)
        self.btn_play = self._transport_button("▶  播放", "playButton")
        self.btn_pause = self._transport_button("Ⅱ  暂停", "pauseButton")
        self.btn_stop = self._transport_button("■  停止", "stopButton")
        self.btn_export = QPushButton("导出合成 MP4…")
        self.btn_export.setObjectName("exportButton")
        self.btn_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export.setToolTip("使用 MLT avformat consumer 在后台导出 H.264 合成视频")
        button_row.addWidget(self.btn_play)
        button_row.addWidget(self.btn_pause)
        button_row.addWidget(self.btn_stop)
        button_row.addStretch(1)
        button_row.addWidget(self.btn_export)
        transport_layout.addLayout(button_row)
        left.addWidget(transport)

        self.message_label = QLabel("引擎在工作线程中加载媒体…")
        self.message_label.setObjectName("messageLabel")
        self.message_label.setProperty("kind", "muted")
        self.message_label.setWordWrap(True)
        self.message_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.message_label.setMinimumHeight(18)
        left.addWidget(self.message_label)
        content.addLayout(left, 1)

        # Right: phase-0 PIP parameter panel.
        side = QFrame()
        side.setObjectName("sidePanel")
        side.setFixedWidth(326)
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(20, 18, 20, 18)
        side_layout.setSpacing(11)
        self.panel_title = QLabel("画中画 · V2")
        self.panel_title.setObjectName("panelTitle")
        side_layout.addWidget(self.panel_title)
        self.overlay_subtitle = QLabel("实时调整 V2 的位置、尺寸与不透明度。\n所有参数仅通过适配层传给 MLT。")
        self.overlay_subtitle.setObjectName("panelSubtitle")
        self.overlay_subtitle.setWordWrap(True)
        side_layout.addWidget(self.overlay_subtitle)
        side_layout.addWidget(self._divider())

        self._overlay_sliders: dict[str, QSlider] = {}
        self._overlay_values: dict[str, QLabel] = {}
        self._overlay_box = QWidget()
        overlay_layout = QVBoxLayout(self._overlay_box)
        overlay_layout.setContentsMargins(0, 0, 0, 0)
        overlay_layout.setSpacing(9)
        for key, caption, minimum, maximum in (
            ("x", "X 位置", 0, 100),
            ("y", "Y 位置", 0, 100),
            ("width", "宽度", 10, 100),
            ("height", "高度", 10, 100),
            ("opacity", "不透明度", 0, 100),
        ):
            overlay_layout.addWidget(self._make_overlay_control(key, caption, minimum, maximum))
        side_layout.addWidget(self._overlay_box)
        side_layout.addWidget(self._divider())

        runtime_title = QLabel("RUNTIME / 运行时")
        runtime_title.setObjectName("sectionLabel")
        side_layout.addWidget(runtime_title)
        self.runtime_label = QLabel("正在读取 MLT 运行时信息…")
        self.runtime_label.setObjectName("runtimeInfo")
        self.runtime_label.setWordWrap(True)
        self.runtime_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        side_layout.addWidget(self.runtime_label)
        side_layout.addStretch(1)
        self.layer_note = QLabel("V1 底层 → V2 叠加层\nH.264 MP4 · 30 fps · 导出不含音轨")
        self.layer_note.setObjectName("panelSubtitle")
        self.layer_note.setWordWrap(True)
        side_layout.addWidget(self.layer_note)
        content.addWidget(side)

    def _transport_button(self, text: str, name: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    @staticmethod
    def _divider() -> QFrame:
        line = QFrame()
        line.setObjectName("divider")
        line.setFrameShape(QFrame.Shape.HLine)
        return line

    def _make_overlay_control(
        self, key: str, caption: str, minimum: int, maximum: int
    ) -> QWidget:
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        name = QLabel(caption)
        name.setObjectName("controlName")
        value = QLabel("—")
        value.setObjectName("controlValue")
        value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(name)
        top.addStretch(1)
        top.addWidget(value)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(minimum, maximum)
        slider.setSingleStep(1)
        slider.setPageStep(5)
        slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        slider.valueChanged.connect(lambda v, k=key: self._on_overlay_slider(k, v))
        layout.addLayout(top)
        layout.addWidget(slider)
        self._overlay_sliders[key] = slider
        self._overlay_values[key] = value
        return holder

    def _connect_signals(self) -> None:
        self.bridge.frame_ready.connect(self._on_frame)
        self.bridge.state_changed.connect(self._on_state_changed)
        self.bridge.composition_loaded.connect(self._on_composition_loaded)
        self.bridge.export_finished.connect(self._on_export_finished)
        self.bridge.engine_error.connect(self._on_engine_error)

        self.btn_play.clicked.connect(self._on_play)
        self.btn_pause.clicked.connect(self._on_pause)
        self.btn_stop.clicked.connect(self._on_stop)
        self.btn_export.clicked.connect(self._on_choose_export)

        self.timeline_slider.sliderPressed.connect(self._on_slider_pressed)
        self.timeline_slider.sliderReleased.connect(self._on_slider_released)
        self.timeline_slider.valueChanged.connect(self._on_timeline_value_changed)
        self._seek_timer = QTimer(self)
        self._seek_timer.setSingleShot(True)
        self._seek_timer.setInterval(28)
        self._seek_timer.timeout.connect(self._perform_pending_seek)

    # -- status presentation ------------------------------------------------
    def _set_pill(self, text: str, foreground: str, background: str, border: str) -> None:
        self.state_pill.setText(text)
        self.state_pill.setStyleSheet(
            "QLabel#statePill {"
            f"color: {foreground}; background-color: {background};"
            f"border: 1px solid {border}; border-radius: 14px;"
            "padding: 6px 13px; font-size: 12px; font-weight: 700;"
            "}"
        )

    def _set_message(self, text: str, kind: str = "muted") -> None:
        self.message_label.setText(text)
        self.message_label.setProperty("kind", kind)
        self.message_label.style().unpolish(self.message_label)
        self.message_label.style().polish(self.message_label)
        self.message_label.update()

    def _show_state_pill(self) -> None:
        if self.exporting:
            self._set_pill("●  正在导出", "#8ad8ff", "#11283b", "#246080")
        elif self.state == PlaybackState.PLAYING:
            self._set_pill("●  播放中", "#73f7b6", "#102a24", "#227358")
        elif self.state == PlaybackState.PAUSED:
            self._set_pill("●  已暂停", "#ffd166", "#2a2111", "#6e5324")
        elif self.loaded:
            self._set_pill("●  已停止", "#a6b6d6", "#151f34", "#2c3d5d")
        else:
            self._set_pill("●  正在加载引擎", "#ffd166", "#2a2111", "#6e5324")

    def _apply_controls(self) -> None:
        ready = self.loaded and not self.exporting
        playing = ready and self.state == PlaybackState.PLAYING
        self.btn_play.setEnabled(ready and not playing)
        self.btn_pause.setEnabled(playing)
        self.btn_stop.setEnabled(ready)
        self.btn_export.setEnabled(ready)
        self.timeline_slider.setEnabled(ready)
        has_overlay = self.info is not None and self.info.overlay is not None
        self._overlay_box.setEnabled(ready and has_overlay)

    # -- engine events (all delivered on the GUI thread) -------------------
    def _on_composition_loaded(self, info: CompositionInfo) -> None:
        self.info = info
        self.loaded = True
        self.last_error = None
        self.state = PlaybackState.PAUSED
        self.btn_export.setText("导出合成 MP4…")

        with QSignalBlocker(self.timeline_slider):
            self.timeline_slider.setRange(0, max(0, info.total_frames - 1))
            self.timeline_slider.setValue(0)
        self.timeline_slider.setPageStep(max(1, round(info.fps)))
        self.time_label.setText(f"{format_time(0)} / {format_time(info.duration_ms)}")

        primary = info.primary
        details = (
            f"MLT 运行时  {info.runtime_version}\n"
            f"mlt7 绑定  {info.binding_version} · 本地 SWIG / MSVC\n"
            f"预览帧  {info.preview_width} × {info.preview_height} · RGBA\n"
            f"合成  V1 + V2 · affine CPU\n"
            f"V1  {primary.width} × {primary.height} · {primary.fps:g} fps"
        )
        if info.overlay is not None:
            details += f"\nV2  {info.overlay.width} × {info.overlay.height} · {info.overlay.fps:g} fps"
            self._set_message(
                f"合成已就绪 · {info.total_frames} 帧 / {info.duration_ms / 1000:.2f} s · "
                "V1 底层 + V2 画中画已由 MLT 建立",
                "ok",
            )
        else:
            self.panel_title.setText("单视频 · V1")
            self.overlay_subtitle.setText("当前为单视频预览。\n传入 --overlay 可加载 V2 画中画。")
            for label in self._overlay_values.values():
                label.setText("—")
            self.layer_note.setText("V1 单轨预览 · 无画中画\nH.264 MP4 · 30 fps · 导出不含音轨")
            self._set_message(
                f"单视频已就绪 · {info.total_frames} 帧 / {info.duration_ms / 1000:.2f} s · "
                "仅加载 V1 轨道",
                "ok",
            )
        self.runtime_label.setText(details)
        self._show_state_pill()
        self._apply_controls()

    def _on_frame(self, packet: FramePacket) -> None:
        if not self.preview_widget.set_frame(packet):
            self._on_engine_error("收到无法显示的预览帧（RGBA 数据无效）")
            return
        self.last_packet = packet
        if self._slider_down:
            return
        with QSignalBlocker(self.timeline_slider):
            self.timeline_slider.setValue(packet.position)
        self.time_label.setText(
            f"{format_time(packet.time_ms)} / {format_time(packet.duration_ms)}"
        )

    def _on_state_changed(self, state: PlaybackState, position: int) -> None:
        self.state = state
        if self.loaded:
            self._show_state_pill()
            if state == PlaybackState.PLAYING:
                self._set_message("后台线程正在按项目帧率呈现 MLT 合成的预览帧。", "muted")
        self._apply_controls()

    def _on_engine_error(self, message: str) -> None:
        self.last_error = message
        self.loaded = False
        self.exporting = False
        self._seek_timer.stop()
        self.btn_export.setText("导出合成 MP4…")
        self._set_pill("●  引擎错误", "#ff8e8e", "#30161a", "#74343b")
        self._set_message(message, "error")
        self.preview_widget.clear("媒体引擎遇到问题", message)
        self._apply_controls()

    # -- transport ----------------------------------------------------------
    def _on_play(self) -> None:
        if self.loaded and not self.exporting:
            self.engine.play()

    def _on_pause(self) -> None:
        if self.loaded and not self.exporting:
            self.engine.pause()

    def _on_stop(self) -> None:
        if self.loaded and not self.exporting:
            self._seek_timer.stop()
            self._pending_seek = None
            self.engine.stop()

    def _on_slider_pressed(self) -> None:
        if not self.loaded or self.exporting:
            return
        self._slider_down = True
        self._resume_after_scrub = self.state == PlaybackState.PLAYING
        if self._resume_after_scrub:
            self.engine.pause()
        self._set_message("拖动时间线：新的帧位置通过适配层发送给后台 MLT worker。", "muted")

    def _on_timeline_value_changed(self, value: int) -> None:
        if not self.loaded or self.exporting or self._closing:
            return
        if not self._slider_down:
            return
        fps = self.info.fps if self.info is not None else 30.0
        total_ms = self.info.duration_ms if self.info is not None else 0
        self.time_label.setText(
            f"{format_time(round(value * 1000.0 / fps))} / {format_time(total_ms)}"
        )
        self._pending_seek = value
        self._seek_timer.start()

    def _perform_pending_seek(self) -> None:
        if self._pending_seek is not None and self.loaded and not self.exporting:
            target = self._pending_seek
            self._pending_seek = None
            self.engine.seek(target)

    def _on_slider_released(self) -> None:
        if not self.loaded or self.exporting:
            self._slider_down = False
            return
        self._seek_timer.stop()
        self._pending_seek = None
        target = self.timeline_slider.value()
        self.engine.seek(target)
        self._slider_down = False
        if self._resume_after_scrub:
            self._resume_after_scrub = False
            self.engine.play()

    # -- PIP controls -------------------------------------------------------
    def _sync_overlay_controls(self, settings: OverlaySettings, *, emit: bool) -> None:
        s = settings.normalized()
        self._overlay_settings = s
        px = {
            "x": round(s.x * 100),
            "y": round(s.y * 100),
            "width": max(10, round(s.width * 100)),
            "height": max(10, round(s.height * 100)),
            "opacity": round(s.opacity * 100),
        }
        self._overlay_guard = True
        try:
            self._overlay_sliders["width"].setRange(10, 100)
            self._overlay_sliders["height"].setRange(10, 100)
            self._overlay_sliders["opacity"].setRange(0, 100)
            self._overlay_sliders["x"].setRange(0, max(0, 100 - px["width"]))
            self._overlay_sliders["y"].setRange(0, max(0, 100 - px["height"]))
            for key, value in px.items():
                self._overlay_sliders[key].setValue(value)
                self._overlay_values[key].setText(f"{value}%")
        finally:
            self._overlay_guard = False
        if emit:
            self.engine.update_overlay(s)

    def _on_overlay_slider(self, key: str, value: int) -> None:
        del key, value
        if self._overlay_guard or not self.loaded or self.exporting:
            return
        values = {
            name: slider.value() / 100.0 for name, slider in self._overlay_sliders.items()
        }
        settings = OverlaySettings(**values).normalized()
        self._sync_overlay_controls(settings, emit=True)

    # -- export -------------------------------------------------------------
    def _on_choose_export(self) -> None:
        if not self.loaded or self.exporting:
            return
        default_dir = Path(__file__).resolve().parents[3] / "exports"
        default_dir.mkdir(exist_ok=True)
        default_path = default_dir / "mediastudio_phase0_export.mp4"
        filename, _ = QFileDialog.getSaveFileName(
            self,
            "导出合成视频",
            str(default_path),
            "MP4 视频 (*.mp4)",
        )
        if filename:
            self.start_export(filename)

    def start_export(self, path: str | Path) -> bool:
        """Programmatic export entry used by the button and GUI tests."""

        if not self.loaded or self.exporting:
            return False
        out = Path(path).expanduser()
        if out.suffix.lower() != ".mp4":
            out = out.with_suffix(".mp4")
        out = out.resolve()
        self.exporting = True
        self._seek_timer.stop()
        self.btn_export.setText("正在导出…")
        self._show_state_pill()
        self._apply_controls()
        self._set_message(
            f"MLT 正在后台导出 H.264 MP4：{out.name} · 界面仍可响应重绘。",
            "muted",
        )
        self.engine.export_video(str(out))
        return True

    def _on_export_finished(self, result: ExportResult) -> None:
        self.exporting = False
        self.btn_export.setText("导出合成 MP4…")
        self._show_state_pill()
        self._apply_controls()
        if result.ok:
            size_mb = (result.size_bytes or 0) / (1024 * 1024)
            self._set_message(
                f"导出完成 · {Path(result.path).name} · {size_mb:.2f} MB · "
                f"{result.elapsed_seconds:.2f} s · MLT avformat / libx264",
                "ok",
            )
        else:
            self._set_pill("●  导出失败", "#ff8e8e", "#30161a", "#74343b")
            self._set_message(f"导出失败：{result.error or '未知错误'}", "error")

    # -- lifecycle ----------------------------------------------------------
    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API name
        self._closing = True
        self._seek_timer.stop()
        try:
            if self.engine is not None:
                self.engine.close()
        except Exception as exc:
            self.last_error = f"关闭时释放引擎失败：{exc}"
        finally:
            self.engine = None  # type: ignore[assignment]
        event.accept()


STYLESHEET = """
QWidget#root { background-color: #070b15; }
QWidget { color: #e7eeff; }
QLabel#brandTitle { color: #f6f8ff; font-size: 30px; font-weight: 800; }
QLabel#phaseBadge {
    color: #5dd6f5; background-color: #10243a; border: 1px solid #1d5271;
    border-radius: 11px; padding: 4px 10px; font-size: 10px; font-weight: 700;
}
QLabel#brandSubtitle { color: #8395b8; font-size: 13px; }
QFrame#card, QFrame#sidePanel {
    background-color: #0e1528; border: 1px solid #1b2943; border-radius: 16px;
}
QLabel#panelTitle { color: #f3f7ff; font-size: 19px; font-weight: 700; }
QLabel#panelSubtitle { color: #8295b9; font-size: 12px; }
QLabel#sectionLabel { color: #55ccef; font-size: 10px; font-weight: 700; }
QLabel#runtimeInfo { color: #a2b5d9; font-size: 12px; }
QLabel#controlName { color: #c2cfe8; font-size: 12px; font-weight: 600; }
QLabel#controlValue { color: #f3f8ff; font-size: 12px; font-weight: 700; font-family: "Cascadia Mono", "Consolas"; }
QLabel#timeLabel { color: #aec2e8; font-size: 13px; font-family: "Cascadia Mono", "Consolas"; }
QLabel#messageLabel { color: #8ea2c8; font-size: 12px; padding-left: 4px; }
QLabel#messageLabel[kind="ok"] { color: #7ef0b7; }
QLabel#messageLabel[kind="error"] { color: #ff929a; }
QFrame#divider { background-color: #1b2943; border: none; min-height: 1px; max-height: 1px; }
QPushButton {
    background-color: #182540; color: #eaf2ff; border: 1px solid #2a3d62;
    border-radius: 9px; padding: 8px 15px; font-size: 13px; font-weight: 600;
}
QPushButton:hover { background-color: #213356; border-color: #426397; }
QPushButton:pressed { background-color: #13203a; }
QPushButton:disabled { color: #5d6d8c; background-color: #101a2e; border-color: #1a2740; }
QPushButton#playButton { background-color: #176982; border-color: #2fa6c5; color: #f4fdff; }
QPushButton#playButton:hover { background-color: #2183a0; }
QPushButton#playButton:disabled { color: #5f8291; background-color: #122b38; border-color: #1a4353; }
QPushButton#exportButton { background-color: #f28f4e; border-color: #ffb280; color: #1c1109; font-weight: 700; }
QPushButton#exportButton:hover { background-color: #ffa463; }
QPushButton#exportButton:disabled { color: #8e7a6c; background-color: #342822; border-color: #47352d; }
QSlider::groove:horizontal { height: 4px; background-color: #1c2942; border-radius: 2px; }
QSlider::sub-page:horizontal { background-color: #4cc9f0; border-radius: 2px; }
QSlider::add-page:horizontal { background-color: #1c2942; border-radius: 2px; }
QSlider::handle:horizontal {
    width: 14px; height: 14px; margin: -6px 0; border-radius: 7px;
    background-color: #edfaff; border: 2px solid #4cc9f0;
}
QSlider::handle:horizontal:hover { background-color: #ffffff; border-color: #8ce5fb; }
QSlider::groove:horizontal:disabled { background-color: #131c30; }
QSlider::sub-page:horizontal:disabled { background-color: #2a3850; }
QSlider::add-page:horizontal:disabled { background-color: #131c30; }
QSlider::handle:horizontal:disabled { background-color: #4c5f80; border-color: #293750; }
"""
