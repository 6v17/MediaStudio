"""Engine-facing contracts and value objects.

Nothing in this module imports MLT or Qt.  Business/UI code talks to these
small data types, keeping the concrete engine replaceable and the UI unable to
touch raw MLT objects.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any


class PlaybackState(str, Enum):
    STOPPED = "stopped"
    PAUSED = "paused"
    PLAYING = "playing"


@dataclass(frozen=True)
class MediaInfo:
    """Metadata read back from the MLT producer (not guessed from the filename)."""

    path: str
    width: int
    height: int
    fps_num: int
    fps_den: int
    length_frames: int
    duration_ms: int
    codec: str = ""
    service: str = ""

    @property
    def fps(self) -> float:
        return self.fps_num / self.fps_den if self.fps_den else 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CompositionInfo:
    """The loaded timeline, reported by the engine after its first frame."""

    primary: MediaInfo
    overlay: MediaInfo | None
    width: int
    height: int
    fps_num: int
    fps_den: int
    total_frames: int
    runtime_version: str
    binding_version: str
    preview_width: int
    preview_height: int

    @property
    def fps(self) -> float:
        return self.fps_num / self.fps_den

    @property
    def duration_ms(self) -> int:
        return round(self.total_frames * 1000.0 * self.fps_den / self.fps_num)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


@dataclass(frozen=True)
class FramePacket:
    """One composed RGBA frame crossing from the worker thread to the UI.

    ``pcm`` is the mixed sound of the same frame, 16-bit little-endian interleaved,
    when the producer was asked for audio; ``None`` otherwise.  ``rgba`` is
    ``None`` when the producer was asked for sound only.
    """

    rgba: bytes
    width: int
    height: int
    position: int
    total_frames: int
    fps_num: int
    fps_den: int
    pcm: bytes | None = None
    sample_rate: int = 0
    channels: int = 0

    @property
    def samples(self) -> int:
        """Audio sample frames (one per channel group) in ``pcm``; 0 without audio."""
        if not self.pcm or not self.channels:
            return 0
        return len(self.pcm) // (2 * self.channels)

    @property
    def time_ms(self) -> int:
        return round(self.position * 1000.0 * self.fps_den / self.fps_num)

    @property
    def duration_ms(self) -> int:
        return round(self.total_frames * 1000.0 * self.fps_den / self.fps_num)


@dataclass(frozen=True)
class ExportResult:
    path: str
    ok: bool
    elapsed_seconds: float
    return_code: int | None = None
    error: str | None = None
    size_bytes: int | None = None


class EngineListener(ABC):
    """Receives engine events; implementations must be safe to call off the UI thread."""

    @abstractmethod
    def on_frame(self, packet: FramePacket) -> None: ...

    @abstractmethod
    def on_state_changed(self, state: PlaybackState, position: int) -> None: ...

    @abstractmethod
    def on_composition_loaded(self, info: CompositionInfo) -> None: ...

    @abstractmethod
    def on_export_finished(self, result: ExportResult) -> None: ...

    @abstractmethod
    def on_engine_error(self, message: str) -> None: ...


class MediaEngine(ABC):
    """Asynchronous, UI-agnostic playback/compositing interface.

    Every method must return promptly.  Heavy media work happens on an engine
    owned worker thread, never on the caller's (UI) thread.
    """

    @abstractmethod
    def set_listener(self, listener: EngineListener | None) -> None: ...

    @abstractmethod
    def start(self, project: Any) -> None: ...

    @abstractmethod
    def play(self) -> None: ...

    @abstractmethod
    def pause(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def seek(self, frame: int) -> None: ...

    @abstractmethod
    def update_overlay(self, settings: Any) -> None: ...

    @abstractmethod
    def export_video(self, output_path: str) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

