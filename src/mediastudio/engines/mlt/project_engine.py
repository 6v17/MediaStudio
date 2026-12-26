"""Thread-owning playback/export engine for a Project.

The engine compiles ``Project/Sequence`` through
``MltProjectCompiler`` and renders its multi-track graph.

Preview playback is video-frame pulling (RGBA).  With ``with_audio=True`` every
frame packet also carries the mixed sound of that same frame (16-bit stereo), so
the caller can play picture and sound together; sending them to a sound device
is up to the caller.  When the picture falls behind the clock and frames are
skipped, their sound is still read (sound alone costs a fraction of a picture)
and sent in a sound-only packet (``rgba=None``), so sound carries on unbroken
while the picture skips.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
import gc
from pathlib import Path
import queue
import threading
import time
from typing import Any

from ...core.export_settings import ExportSettings
from ...core.media_engine import ExportResult, FramePacket, PlaybackState
from ...core.project import Project
from .compiler import CompiledProjectInfo, DecoderPool, MltProjectCompiler, MltProjectSession
from .runtime import RuntimeLayout, initialize_mlt


class EngineListener(ABC):
    """Receives :class:`MltProjectEngine` events.

    Callbacks run on the engine's own worker thread, not the caller's, so
    implementations must be safe to call off the calling thread.
    """

    @abstractmethod
    def on_frame(self, packet: FramePacket) -> None: ...

    @abstractmethod
    def on_state_changed(self, state: PlaybackState, position: int) -> None: ...

    @abstractmethod
    def on_composition_loaded(self, info: CompiledProjectInfo) -> None: ...

    @abstractmethod
    def on_export_finished(self, result: ExportResult) -> None: ...

    @abstractmethod
    def on_engine_error(self, message: str) -> None: ...

    def on_export_progress(self, rendered_frames: int, total_frames: int) -> None:
        """Optional: emitted while an export advances (default: ignored)."""


class MltProjectEngine:
    """Asynchronous worker wrapper around :class:`MltProjectCompiler`."""

    def __init__(
        self,
        *,
        preview_width: int = 960,
        layout: RuntimeLayout | None = None,
        sequence_id: str | None = None,
        with_audio: bool = False,
    ) -> None:
        self._layout = layout
        self._preview_width = preview_width
        self._sequence_id = sequence_id
        self._with_audio = with_audio
        self._listener: EngineListener | None = None
        self._commands: queue.Queue[tuple[str, tuple[Any, ...]]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._closed = False

    # -- asynchronous interface (every call returns promptly) --------------
    def set_listener(self, listener: EngineListener | None) -> None:
        self._listener = listener

    def start(self, project: Project, *, base_dir: str | Path | None = None) -> None:
        self._submit("load", project, None if base_dir is None else str(base_dir))

    def play(self) -> None:
        self._submit("play")

    def pause(self) -> None:
        self._submit("pause")

    def stop(self) -> None:
        self._submit("stop")

    def seek(self, frame: int) -> None:
        self._submit("seek", int(frame))

    def export_video(self, output_path: str, *, settings: ExportSettings | None = None) -> None:
        self._submit("export", str(output_path), settings)

    @property
    def worker_alive(self) -> bool:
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
                raise TimeoutError("MLT worker did not stop within 20 seconds")

    def _submit(self, name: str, *args: Any) -> None:
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("Media engine is closed")
            self._commands.put((name, args))
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="MediaStudio-MLT-Project", daemon=True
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
            pass

    def _emit_error(self, context: str, exc: BaseException) -> None:
        self._safe_emit("on_engine_error", f"{context}: {exc}")

    def _run(self) -> None:  # noqa: C901 - explicit playback state machine
        try:
            initialize_mlt(self._layout)
        except Exception as exc:
            self._emit_error("MLT initialization failed", exc)
            return
        decoder_pool = DecoderPool()
        compiler = MltProjectCompiler(
            preview_width=self._preview_width, layout=self._layout, decoder_pool=decoder_pool
        )
        session: MltProjectSession | None = None
        state = PlaybackState.STOPPED
        position = 0
        playing = False
        due = 0.0
        period = 1.0 / 30.0
        # Frames the clock skipped just before ``position``, whose sound has not gone out yet.
        pending_audio = 0
        deferred: deque[tuple[str, tuple[Any, ...]]] = deque()

        def emit_state(new_state: PlaybackState) -> None:
            nonlocal state
            state = new_state
            self._safe_emit("on_state_changed", new_state, position)

        def present_current(skip_before: int = 0) -> None:
            nonlocal position
            if session is None:
                return
            w, h = session.info.preview_width, session.info.preview_height
            if self._with_audio and session.info.has_audio:
                if skip_before > 0:
                    # Reading only the sound of skipped frames costs a fraction of a picture
                    # (measured on a three-layer timeline: 2.4 ms against 44 ms), so what was
                    # not shown is still heard: a sound-only packet first, then the picture's frame.
                    start = max(0, position - skip_before)
                    session.seek(start)
                    sound = bytearray()
                    rate = channels = 0
                    last = start
                    for _ in range(min(skip_before, session.info.total_frames - start)):
                        skipped = session.read_next(width=w, height=h, image=False, audio=True)
                        last = skipped.position
                        if skipped.pcm:
                            sound.extend(skipped.pcm)
                            rate = skipped.sample_rate or rate
                            channels = skipped.channels or channels
                    if sound:
                        self._safe_emit("on_frame", FramePacket(
                            rgba=None, width=w, height=h, position=last,
                            total_frames=session.info.total_frames,
                            fps_num=session.info.fps_num, fps_den=session.info.fps_den,
                            pcm=bytes(sound), sample_rate=rate, channels=channels,
                        ))
                    packet = session.read_next(width=w, height=h, audio=True)
                else:
                    # Picture and sound of one frame, so the caller can play them together.
                    session.seek(position)
                    packet = session.read_next(width=w, height=h, audio=True)
            else:
                packet = session.render(position, w, h)
            position = packet.position
            self._safe_emit("on_frame", packet)

        try:
            while True:
                timeout: float | None = None
                if playing and session is not None:
                    now = time.perf_counter()
                    if now >= due:
                        skip_before, pending_audio = pending_audio, 0
                        try:
                            present_current(skip_before)
                        except Exception as exc:
                            playing = False
                            self._emit_error("Preview render failed", exc)
                            emit_state(PlaybackState.PAUSED)
                            continue
                        if position >= session.info.total_frames - 1:
                            playing = False
                            emit_state(PlaybackState.PAUSED)
                            continue
                        position += 1
                        due += period
                        now = time.perf_counter()
                        if due < now - period:
                            skip = int((now - due) / period)
                            if skip > 0:
                                target = min(position + skip, session.info.total_frames - 1)
                                jump = target - position
                                pending_audio = jump
                                position = target
                                due += jump * period
                        timeout = max(0.0, due - time.perf_counter())
                    else:
                        timeout = max(0.0, due - now)

                try:
                    if deferred:
                        name, args = deferred.popleft()
                    else:
                        name, args = self._commands.get(timeout=timeout)
                except queue.Empty:
                    continue
                if name == "shutdown":
                    break

                if name == "load":
                    playing = False
                    pending_audio = 0
                    if session is not None:
                        session.close()
                        session = None
                    project, base_dir = args
                    try:
                        session = compiler.compile(
                            project,
                            sequence_id=self._sequence_id,
                            base_dir=base_dir,
                        )
                        position = 0
                        period = 1.0 / session.info.fps
                        self._safe_emit("on_composition_loaded", session.info)
                        present_current()
                        emit_state(PlaybackState.PAUSED)
                    except Exception as exc:
                        session = None
                        self._emit_error("Project compile failed", exc)
                        emit_state(PlaybackState.STOPPED)
                    continue

                if session is None:
                    continue

                pending_audio = 0
                if name == "seek":
                    # A scrub asks for one place after another while the engine is still
                    # drawing the first; only the newest seek waiting behind it is worth a frame.
                    while True:
                        try:
                            next_name, next_args = self._commands.get_nowait()
                        except queue.Empty:
                            break
                        if next_name == "seek":
                            name, args = next_name, next_args
                            continue
                        deferred.append((next_name, next_args))
                        break
                if name == "play":
                    if position >= session.info.total_frames - 1:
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
                            self._emit_error("Pause render failed", exc)
                        emit_state(PlaybackState.PAUSED)
                elif name == "stop":
                    playing = False
                    position = 0
                    try:
                        present_current()
                    except Exception as exc:
                        self._emit_error("Stop render failed", exc)
                    emit_state(PlaybackState.STOPPED)
                elif name == "seek":
                    target = max(0, min(int(args[0]), session.info.total_frames - 1))
                    position = target
                    try:
                        present_current()
                    except Exception as exc:
                        self._emit_error("Seek render failed", exc)
                    if playing:
                        due = time.perf_counter() + period
                    elif state == PlaybackState.STOPPED:
                        emit_state(PlaybackState.PAUSED)
                elif name == "export":
                    if playing:
                        playing = False
                        emit_state(PlaybackState.PAUSED)
                    out_path, settings = args
                    started = time.perf_counter()

                    def report_progress(rendered: int, total: int) -> bool:
                        self._safe_emit("on_export_progress", rendered, total)
                        return True

                    try:
                        code = session.export(out_path, settings, progress=report_progress)
                        result = ExportResult(
                            path=out_path,
                            ok=True,
                            elapsed_seconds=time.perf_counter() - started,
                            return_code=code,
                            size_bytes=Path(out_path).stat().st_size,
                        )
                    except Exception as exc:
                        result = ExportResult(
                            path=out_path,
                            ok=False,
                            elapsed_seconds=time.perf_counter() - started,
                            error=str(exc),
                        )
                    try:
                        present_current()
                    except Exception as exc:
                        self._emit_error("Restore preview after export failed", exc)
                    self._safe_emit("on_export_finished", result)
                else:
                    self._emit_error("Unknown engine command", RuntimeError(name))
        except Exception as exc:
            self._emit_error("MLT worker failed", exc)
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
            decoder_pool.release_all()   # pooled decoders stay open only until the worker exits
            gc.collect()
