"""Qt-free MLT adapter for MediaStudio Phase 0.

The adapter owns two layers:

* :class:`MltCompositionSession` is a deterministic, synchronous MLT graph
  (V1 + optional V2 PIP, frame pull, export).  It is useful for environment
  probes and tests.
* :class:`MltMediaEngine` places every session operation on one dedicated
  worker thread.  UI code only sees :class:`~mediastudio.core.media_engine`
  data objects and listener callbacks, never an ``mlt7`` object.
"""

from __future__ import annotations

import gc
import math
import os
from pathlib import Path
import queue
import threading
import time
from typing import Any

from ...core.media_engine import (
    CompositionInfo,
    EngineListener,
    ExportResult,
    FramePacket,
    MediaEngine,
    MediaInfo,
    PlaybackState,
)
from ...core.phase0_scenario import OverlaySettings, ProjectModel
from .runtime import RuntimeLayout, initialize_mlt, runtime_info


class MediaLoadError(RuntimeError):
    """Raised when MLT cannot turn a source file into usable frames."""


class MediaExportError(RuntimeError):
    """Raised when MLT cannot create or complete the composite export."""


def _gcd(a: int, b: int) -> int:
    return math.gcd(a, b) if a and b else 1


def _overlay_rect_string(settings: OverlaySettings) -> str:
    """Build MLT's rect syntax for the affine transition (all fields in %)."""

    s = settings.normalized()
    return (
        f"{s.x * 100:.4f}%/{s.y * 100:.4f}%:"
        f"{s.width * 100:.4f}%x{s.height * 100:.4f}%:{s.opacity * 100:.4f}%"
    )


class MltCompositionSession:
    """One synchronous, single-thread-owned MLT composition graph."""

    def __init__(
        self,
        project: ProjectModel,
        *,
        preview_width: int = 960,
        layout: RuntimeLayout | None = None,
    ) -> None:
        project.validate()
        self._layout = layout or RuntimeLayout.default()
        self._project = project
        self._overlay = project.overlay_settings.normalized()
        self._mlt, self._repository = initialize_mlt(self._layout)
        self.closed = False

        self._profile = self._mlt.Profile()
        self._profile.set_width(project.width)
        self._profile.set_height(project.height)
        self._profile.set_frame_rate(project.fps_num, project.fps_den)
        self._profile.set_progressive(1)
        self._profile.set_sample_aspect(1, 1)
        divisor = _gcd(project.width, project.height)
        self._profile.set_display_aspect(project.width // divisor, project.height // divisor)

        self._primary_producer = self._producer(project.primary, "主视频 V1")
        self.primary_info = self._probe(self._primary_producer, project.primary)
        self._overlay_producer: Any | None = None
        self.overlay_info: MediaInfo | None = None
        if project.overlay is not None:
            self._overlay_producer = self._producer(project.overlay, "画中画 V2")
            self.overlay_info = self._probe(self._overlay_producer, project.overlay)

        self._playlist_primary = self._mlt.Playlist(self._profile)
        if self._playlist_primary.append(self._primary_producer) != 0:
            raise MediaLoadError("无法将 V1 加入播放列表")
        self._playlist_overlay: Any | None = None
        self._transition: Any | None = None
        self._tractor = self._mlt.Tractor(self._profile)
        if self._tractor.set_track(self._playlist_primary, 0) != 0:
            raise MediaLoadError("无法建立 V1 轨道")

        if self._overlay_producer is not None:
            self._playlist_overlay = self._mlt.Playlist(self._profile)
            if self._playlist_overlay.append(self._overlay_producer) != 0:
                raise MediaLoadError("无法将 V2 加入播放列表")
            if self._tractor.set_track(self._playlist_overlay, 1) != 0:
                raise MediaLoadError("无法建立 V2 轨道")

        self._tractor.refresh()
        if self._overlay_producer is not None:
            # CPU affine transform from MLT's plus module.  Unlike qtblend it
            # does not load a second Qt runtime into the PySide6 process.
            self._transition = self._mlt.Transition(self._profile, "affine")
            if not self._transition.is_valid():
                raise MediaLoadError("MLT affine transition 不可用")
            self._transition.set("rect", _overlay_rect_string(self._overlay))
            self._transition.set("distort", 1)
            self._transition.set("fill", 1)
            self._transition.set("always_active", 1)
            self._transition.set("threads", 2)
            self._tractor.plant_transition(self._transition, 0, 1)

        self.total_frames = int(self._tractor.get_playtime())
        if self.total_frames <= 0:
            raise MediaLoadError("合成时间线没有可播放的帧")

        # Preview is kept below the native edit/export resolution; MLT does
        # the scaling and compositing, the UI only displays the RGBA result.
        self.preview_width = min(project.width, preview_width)
        self.preview_width -= self.preview_width % 2
        self.preview_height = round(self.preview_width * project.height / project.width)
        self.preview_height -= self.preview_height % 2
        if self.preview_width <= 0 or self.preview_height <= 0:
            raise ValueError("无效的预览尺寸")

        try:
            runtime_version = str(self._mlt.mlt_version_get_string())
        except Exception:
            runtime_version = "unknown"
        self.info = CompositionInfo(
            primary=self.primary_info,
            overlay=self.overlay_info,
            width=project.width,
            height=project.height,
            fps_num=project.fps_num,
            fps_den=project.fps_den,
            total_frames=self.total_frames,
            runtime_version=runtime_version,
            binding_version=str(getattr(self._mlt, "LIBMLT_VERSION", "unknown")),
            preview_width=self.preview_width,
            preview_height=self.preview_height,
        )

    def _producer(self, path: str, label: str) -> Any:
        try:
            producer = self._mlt.Producer(self._profile, str(path))
        except Exception as exc:
            raise MediaLoadError(f"MLT 无法创建 {label} producer: {path}: {exc}") from exc
        if not producer.is_valid():
            raise MediaLoadError(f"MLT 无法加载 {label}: {path}")
        if int(producer.get_length()) <= 0:
            raise MediaLoadError(f"MLT 未从 {label} 读取到有效帧: {path}")
        return producer

    @staticmethod
    def _probe(producer: Any, path: str) -> MediaInfo:
        # probe() enriches the producer with meta.media.* (resolution, fps...).
        try:
            producer.probe()
        except Exception:
            pass

        def number(name: str, fallback: int = 0) -> int:
            try:
                value = int(producer.get_int(name))
                if value:
                    return value
            except Exception:
                pass
            try:
                raw = producer.get(name)
                return int(raw) if raw not in (None, "") else fallback
            except Exception:
                return fallback

        width = number("meta.media.width", number("width"))
        height = number("meta.media.height", number("height"))
        fps_num = number("meta.media.frame_rate_num")
        fps_den = number("meta.media.frame_rate_den", 1)
        if not fps_num:
            fps = float(producer.get_fps() or 30.0)
            fps_num = int(round(fps * 1000))
            fps_den = 1000
            divisor = _gcd(fps_num, fps_den)
            fps_num //= divisor
            fps_den //= divisor
        frames = int(producer.get_length())
        duration_ms = round(frames * 1000.0 * fps_den / fps_num)
        return MediaInfo(
            path=str(path),
            width=width,
            height=height,
            fps_num=fps_num,
            fps_den=fps_den,
            length_frames=frames,
            duration_ms=duration_ms,
            codec=str(producer.get("meta.media.0.codec.name") or ""),
            service=str(producer.get("mlt_service") or ""),
        )

    def update_overlay(self, settings: OverlaySettings) -> OverlaySettings:
        self._overlay = settings.normalized()
        if self._transition is not None:
            if self._transition.set("rect", _overlay_rect_string(self._overlay)) != 0:
                raise RuntimeError("更新 MLT affine rect 失败")
        return self._overlay

    def render(
        self,
        position: int,
        width: int | None = None,
        height: int | None = None,
    ) -> FramePacket:
        """Pull one composed frame from MLT and return a detached RGBA copy."""

        if self.closed:
            raise RuntimeError("MLT session is closed")
        pos = max(0, min(int(position), self.total_frames - 1))
        w = int(width or self.preview_width)
        h = int(height or self.preview_height)
        if w <= 0 or h <= 0:
            raise ValueError("渲染尺寸必须为正数")
        self._tractor.seek(pos)
        frame = self._tractor.get_frame()
        image = frame.get_image(self._mlt.mlt_image_rgba, w, h)
        expected = w * h * 4
        if image is None or len(image) != expected:
            raise RuntimeError(
                f"MLT 返回的 RGBA 帧大小异常: got {0 if image is None else len(image)}, expected {expected}"
            )
        return FramePacket(
            rgba=bytes(image),
            width=w,
            height=h,
            position=pos,
            total_frames=self.total_frames,
            fps_num=self._project.fps_num,
            fps_den=self._project.fps_den,
        )

    def export(self, output_path: str | os.PathLike[str]) -> int:
        """Render the tractor to an H.264 MP4 through MLT's avformat consumer.

        Returns the consumer's return code.  Phase 0 intentionally exports the
        video layers only (``an=1``); audio mixing is outside this spike.
        """

        if self.closed:
            raise RuntimeError("MLT session is closed")
        out = Path(output_path).expanduser().resolve()
        if out.suffix.lower() != ".mp4":
            raise MediaExportError("Phase 0 导出仅支持 .mp4 容器")
        out.parent.mkdir(parents=True, exist_ok=True)
        # Render to a sibling temporary file and publish atomically.  A failed
        # export therefore cannot masquerade as a successful stale output.
        partial = out.with_name(f".{out.stem}.{os.getpid()}.partial.mp4")
        consumer = None
        try:
            if partial.exists():
                partial.unlink()
            consumer = self._mlt.Consumer(self._profile, "avformat")
            if not consumer.is_valid():
                raise MediaExportError("MLT avformat consumer 不可用")
            settings = {
                "target": str(partial),
                "format": "mp4",
                "vcodec": "libx264",
                "preset": "veryfast",
                "crf": "20",
                "pix_fmt": "yuv420p",
                "an": "1",
                "real_time": "-1",
                "movflags": "+faststart",
            }
            for key, value in settings.items():
                consumer.set(key, value)
            # A consumer starts at the tractor's current position.  Always
            # rewind so repeated exports after arbitrary seeks are complete.
            self._tractor.seek(0)
            if consumer.connect(self._tractor) != 0:
                raise MediaExportError("avformat consumer 无法连接合成时间线")
            return_code = int(consumer.run())
            if return_code != 0:
                raise MediaExportError(f"MLT 导出返回错误码 {return_code}")
            if not partial.exists() or partial.stat().st_size <= 0:
                raise MediaExportError(f"MLT 导出结束但未生成有效文件: {partial}")
            os.replace(partial, out)
            return return_code
        except MediaExportError:
            raise
        except Exception as exc:
            raise MediaExportError(f"MLT 导出失败: {exc}") from exc
        finally:
            consumer = None
            try:
                if partial.exists():
                    partial.unlink()
            except OSError:
                pass

    def close(self) -> None:
        """Drop the graph deterministically, newest references first."""

        if self.closed:
            return
        self.closed = True
        self._transition = None
        self._tractor = None
        self._playlist_overlay = None
        self._playlist_primary = None
        self._overlay_producer = None
        self._primary_producer = None
        self._profile = None
        gc.collect()


class MltMediaEngine(MediaEngine):
    """Thread-owning asynchronous adapter used by the PySide6 window."""

    def __init__(
        self,
        *,
        preview_width: int = 960,
        layout: RuntimeLayout | None = None,
    ) -> None:
        self._layout = layout
        self._preview_width = preview_width
        self._listener: EngineListener | None = None
        self._commands: queue.Queue[tuple[str, tuple[Any, ...]]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._closed = False
        self._error_count = 0

    # -- MediaEngine: every method is non-blocking -------------------------
    def set_listener(self, listener: EngineListener | None) -> None:
        self._listener = listener

    def start(self, project: ProjectModel) -> None:
        self._submit("load", project)

    def play(self) -> None:
        self._submit("play")

    def pause(self) -> None:
        self._submit("pause")

    def stop(self) -> None:
        self._submit("stop")

    def seek(self, frame: int) -> None:
        self._submit("seek", int(frame))

    def update_overlay(self, settings: OverlaySettings) -> None:
        self._submit("overlay", settings)

    def export_video(self, output_path: str) -> None:
        self._submit("export", str(output_path))

    @property
    def worker_alive(self) -> bool:
        """Whether the dedicated MLT worker thread is currently running."""

        return self._thread is not None and self._thread.is_alive()

    def close(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
            if thread is not None:
                self._commands.put(("shutdown", ()))
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=20.0)
            if thread.is_alive():
                raise TimeoutError("MLT worker 未在 20 秒内退出")

    def _submit(self, name: str, *args: Any) -> None:
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("Media engine 已关闭")
            self._commands.put((name, args))
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="MediaStudio-MLT", daemon=True
                )
                self._thread.start()

    # -- worker -------------------------------------------------------------
    def _safe_emit(self, method: str, *args: Any) -> None:
        listener = self._listener
        if listener is None:
            return
        try:
            getattr(listener, method)(*args)
        except Exception:
            # A broken UI callback must never kill the media worker.
            self._error_count += 1

    def _emit_error(self, context: str, exc: BaseException) -> None:
        self._safe_emit("on_engine_error", f"{context}: {exc}")

    def _run(self) -> None:  # noqa: C901 - a small explicit state machine
        try:
            mlt, repository = initialize_mlt(self._layout)
        except Exception as exc:
            self._emit_error("MLT 初始化失败", exc)
            return

        layout = self._layout or RuntimeLayout.default()
        try:
            info = runtime_info(layout, mlt=mlt, repository=repository)
            if not info.ok:
                raise RuntimeError("缺少 MLT 服务: " + ", ".join(info.missing_requirements))
        except Exception as exc:
            self._emit_error("MLT 运行时检查失败", exc)
            return

        session: MltCompositionSession | None = None
        state = PlaybackState.STOPPED
        position = 0
        playing = False
        due = 0.0
        period = 1.0 / 30.0

        def emit_state(new_state: PlaybackState) -> None:
            nonlocal state
            state = new_state
            self._safe_emit("on_state_changed", new_state, position)

        def present_current() -> None:
            nonlocal position
            if session is None:
                return
            packet = session.render(position, session.preview_width, session.preview_height)
            position = packet.position
            self._safe_emit("on_frame", packet)

        try:
            while True:
                timeout: float | None = None
                if playing and session is not None:
                    now = time.perf_counter()
                    if now >= due:
                        try:
                            present_current()
                        except Exception as exc:
                            playing = False
                            self._emit_error("预览渲染失败", exc)
                            emit_state(PlaybackState.PAUSED)
                            continue
                        if position >= session.total_frames - 1:
                            playing = False
                            emit_state(PlaybackState.PAUSED)
                            continue
                        position += 1
                        due += period
                        # If a render was slow, skip stale frames to keep
                        # playback near wall-clock time instead of drifting.
                        now = time.perf_counter()
                        if due < now - period:
                            skip = int((now - due) / period)
                            if skip > 0:
                                position = min(position + skip, session.total_frames - 1)
                                due += skip * period
                        timeout = max(0.0, due - time.perf_counter())
                    else:
                        timeout = max(0.0, due - now)

                try:
                    name, args = self._commands.get(timeout=timeout)
                except queue.Empty:
                    continue

                if name == "shutdown":
                    break

                if name == "load":
                    playing = False
                    if session is not None:
                        session.close()
                        session = None
                    project = args[0]
                    try:
                        session = MltCompositionSession(
                            project,
                            preview_width=self._preview_width,
                            layout=self._layout,
                        )
                        position = 0
                        period = 1.0 / session.info.fps
                        self._safe_emit("on_composition_loaded", session.info)
                        present_current()
                        emit_state(PlaybackState.PAUSED)
                    except Exception as exc:
                        session = None
                        self._emit_error("加载合成失败", exc)
                        emit_state(PlaybackState.STOPPED)
                    continue

                if session is None:
                    # Commands before load (or after a failed load) are no-ops
                    # instead of touching an uninitialised MLT graph.
                    continue

                if name == "play":
                    if session.total_frames <= 0:
                        continue
                    if position >= session.total_frames - 1:
                        position = 0
                    playing = True
                    due = time.perf_counter()
                    emit_state(PlaybackState.PLAYING)
                elif name == "pause":
                    if playing:
                        playing = False
                        try:
                            present_current()
                        except Exception as exc:
                            self._emit_error("暂停渲染失败", exc)
                        emit_state(PlaybackState.PAUSED)
                elif name == "stop":
                    playing = False
                    position = 0
                    try:
                        present_current()
                    except Exception as exc:
                        self._emit_error("停止渲染失败", exc)
                    emit_state(PlaybackState.STOPPED)
                elif name == "seek":
                    target = max(0, min(int(args[0]), session.total_frames - 1))
                    position = target
                    try:
                        present_current()
                    except Exception as exc:
                        self._emit_error("Seek 渲染失败", exc)
                    if playing:
                        due = time.perf_counter() + period
                    elif state == PlaybackState.STOPPED:
                        emit_state(PlaybackState.PAUSED)
                elif name == "overlay":
                    try:
                        settings = args[0]
                        if isinstance(settings, dict):
                            settings = OverlaySettings.from_dict(settings)
                        session.update_overlay(settings)
                        if not playing:
                            present_current()
                    except Exception as exc:
                        self._emit_error("更新画中画失败", exc)
                elif name == "export":
                    was_playing = playing
                    if was_playing:
                        playing = False
                        emit_state(PlaybackState.PAUSED)
                    out_path = str(args[0])
                    started = time.perf_counter()
                    try:
                        code = session.export(out_path)
                        size = Path(out_path).stat().st_size
                        result = ExportResult(
                            path=out_path,
                            ok=True,
                            elapsed_seconds=time.perf_counter() - started,
                            return_code=code,
                            size_bytes=size,
                        )
                    except Exception as exc:
                        result = ExportResult(
                            path=out_path,
                            ok=False,
                            elapsed_seconds=time.perf_counter() - started,
                            error=str(exc),
                        )
                    # avformat leaves the tractor at its out point. Restore the
                    # paused UI frame and let the UI know the job is done.
                    try:
                        present_current()
                    except Exception as exc:
                        self._emit_error("导出后恢复预览失败", exc)
                    self._safe_emit("on_export_finished", result)
                else:
                    self._emit_error("未知引擎命令", RuntimeError(name))
        except Exception as exc:
            self._emit_error("MLT worker 异常", exc)
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
            gc.collect()
