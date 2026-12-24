"""Engine-facing value objects.

Nothing in this module imports MLT.  These are the small data types an engine
implementation produces and reports back to its caller, keeping the concrete
engine replaceable and raw MLT objects out of caller code.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class PlaybackState(str, Enum):
    STOPPED = "stopped"
    PAUSED = "paused"
    PLAYING = "playing"


@dataclass(frozen=True)
class FramePacket:
    """One composed frame delivered by the engine to its caller.

    ``rgba`` is the frame as 32-bit RGBA bytes, or ``None`` when the frame was
    asked for sound only.  ``pcm`` is the mixed sound of the same frame, 16-bit
    little-endian interleaved, when the frame was asked for audio; ``None``
    otherwise.
    """

    rgba: bytes | None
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
