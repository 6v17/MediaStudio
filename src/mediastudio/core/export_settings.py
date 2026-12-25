"""Parameters of one rendered file.

They are not part of the project document: the caller hands them over when it asks
for an export, and ``export_worker`` reads them from a JSON file.  Everything here is
checked before MLT sees it, because the encoder does not fail politely: on the pinned
runtime an odd picture size, an unknown preset or an encoder that is not installed
brings the whole process down.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

VIDEO_CODECS = ("libx264", "libx265")
# libx264 and libx265 have the same presets.
PRESETS = (
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow", "placebo",
)
CRF_MAX = 51


class ExportSettingsError(ValueError):
    """The parameters ask for something this build cannot render."""


def _even(value: int, name: str) -> int:
    rounded = value - value % 2
    if rounded < 2:
        raise ExportSettingsError(f"{name} must leave a picture of at least 2 pixels (got {value})")
    return rounded


@dataclass(frozen=True)
class ExportSettings:
    """How to encode a sequence into an MP4 file.

    ``crf`` is the encoder's quality (0 best, 51 worst; x264 and x265 agree on it).
    A zero ``width`` or ``height`` means "the sequence's"; if only one is zero the
    other is derived from it with the sequence's shape.  ``start_frame`` and
    ``end_frame`` select a half-open frame range to export; the default 0/0
    means the whole sequence.  Frame counts are in the sequence's own grid.

    ``hw_codecs`` carries encoder names verified on this machine by
    ``engines.mlt.hw_encode.probe_hardware_encoders`` (which tries each one in a
    child process, so a missing encoder can never crash the caller).  A probed
    hardware encoder may be used as ``video_codec``; ``preset`` and ``crf`` are
    libx264/libx265 options and must stay at their defaults for it.
    """

    video_codec: str = "libx264"
    preset: str = "veryfast"
    crf: int = 20
    audio_bitrate_kbps: int = 192
    width: int = 0
    height: int = 0
    start_frame: int = 0
    end_frame: int = 0
    hw_codecs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in self.hw_codecs:
            if not isinstance(name, str) or not name.strip():
                raise ExportSettingsError(f"hw_codecs entries must be non-empty strings (got {name!r})")
        if not isinstance(self.video_codec, str) or self.video_codec not in VIDEO_CODECS + tuple(self.hw_codecs):
            allowed = ", ".join(VIDEO_CODECS + tuple(self.hw_codecs))
            raise ExportSettingsError(f"video_codec must be one of {allowed} (got {self.video_codec!r})")
        if self.video_codec not in VIDEO_CODECS and (self.preset != "veryfast" or self.crf != 20):
            raise ExportSettingsError(
                f"preset and crf are libx264/libx265 options; keep their defaults for {self.video_codec!r}"
            )
        for name, allowed in (("preset", PRESETS),):
            value = getattr(self, name)
            if not isinstance(value, str) or value not in allowed:
                raise ExportSettingsError(f"{name} must be one of {', '.join(allowed)} (got {value!r})")
        if not isinstance(self.crf, int) or isinstance(self.crf, bool) or not 0 <= self.crf <= CRF_MAX:
            raise ExportSettingsError(f"crf must be an integer from 0 to {CRF_MAX} (got {self.crf!r})")
        if (
            not isinstance(self.audio_bitrate_kbps, int) or isinstance(self.audio_bitrate_kbps, bool)
            or not 16 <= self.audio_bitrate_kbps <= 1024
        ):
            raise ExportSettingsError(
                f"audio_bitrate_kbps must be an integer from 16 to 1024 (got {self.audio_bitrate_kbps!r})"
            )
        for name in ("width", "height"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ExportSettingsError(f"{name} must be a non-negative even integer (got {value!r})")
            if value and value % 2:
                raise ExportSettingsError(f"{name} must be even; odd sizes cannot be encoded (got {value})")
        for name in ("start_frame", "end_frame"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ExportSettingsError(f"{name} must be a non-negative integer (got {value!r})")
        if self.end_frame and self.end_frame <= self.start_frame:
            raise ExportSettingsError(
                f"end_frame must be greater than start_frame or 0 for the whole sequence "
                f"(got start_frame={self.start_frame}, end_frame={self.end_frame})"
            )

    def output_size(self, sequence_width: int, sequence_height: int) -> tuple[int, int]:
        """The picture size to render, in pixels."""
        width, height = self.width, self.height
        if width and height:
            # Same shape as the sequence, give or take a pixel of rounding.
            if abs(width * sequence_height - height * sequence_width) > max(sequence_width, sequence_height):
                raise ExportSettingsError(
                    f"{width}x{height} does not keep the shape of the {sequence_width}x{sequence_height} sequence; "
                    "give only one side and the other is derived from it"
                )
            return width, height
        if height:
            return _even(round(height * sequence_width / sequence_height), "width"), height
        if width:
            return width, _even(round(width * sequence_height / sequence_width), "height")
        return sequence_width, sequence_height

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_codec": self.video_codec,
            "preset": self.preset,
            "crf": self.crf,
            "audio_bitrate_kbps": self.audio_bitrate_kbps,
            "width": self.width,
            "height": self.height,
            "start_frame": self.start_frame,
            "end_frame": self.end_frame,
        }

    @classmethod
    def from_dict(
        cls, data: Any, path: str = "export_settings", *, hw_codecs: tuple[str, ...] = ()
    ) -> "ExportSettings":
        if not isinstance(data, dict):
            raise ExportSettingsError(f"{path}: expected an object, got {type(data).__name__}")
        unknown = sorted(set(data) - {"video_codec", "preset", "crf", "audio_bitrate_kbps", "width", "height", "start_frame", "end_frame"})
        if unknown:
            raise ExportSettingsError(f"{path}: unknown field(s): {', '.join(unknown)}")
        values: dict[str, Any] = {"hw_codecs": tuple(hw_codecs)}
        for name, default in (("video_codec", "libx264"), ("preset", "veryfast")):
            value = data.get(name, default)
            if not isinstance(value, str):
                raise ExportSettingsError(f"{path}.{name}: expected a string, got {type(value).__name__}")
            values[name] = value
        for name, default in (("crf", 20), ("audio_bitrate_kbps", 192), ("width", 0), ("height", 0), ("start_frame", 0), ("end_frame", 0)):
            value = data.get(name, default)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ExportSettingsError(f"{path}.{name}: expected an integer, got {value!r}")
            values[name] = value
        try:
            return cls(**values)
        except ExportSettingsError as exc:
            raise ExportSettingsError(f"{path}: {exc}") from exc

    @classmethod
    def load(cls, path: str | Path, *, hw_codecs: tuple[str, ...] = ()) -> "ExportSettings":
        """Read parameters from a JSON file; any problem is reported as ``ExportSettingsError``."""
        file_path = Path(path)
        try:
            data = json.loads(file_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ExportSettingsError(f"{file_path}: cannot read export settings: {exc}") from exc
        return cls.from_dict(data, path=str(file_path), hw_codecs=hw_codecs)


__all__ = ["CRF_MAX", "PRESETS", "VIDEO_CODECS", "ExportSettings", "ExportSettingsError"]
