"""Canonical MediaStudio editing-project model (Phase 1.1).

The JSON document represented by these dataclasses is the project source of
truth.  This module uses only the Python standard library: it never imports
MLT, Qt, or a renderer.  MLT will consume a compiled view of this model; its
XML is not stored here.

Time rules (v1 / CFR MVP)
-------------------------
* Every position and duration is an integer frame count.  No float seconds or
  millisecond timestamps are persisted.
* Each :class:`Sequence` owns a rational :class:`FrameRate` and dimensions.
* :class:`MediaAsset` metadata is in the asset's native CFR frame grid.
* A clip's ``timeline_start`` is a zero-based Sequence frame.  Its
  ``source_in`` / ``source_out`` are zero-based **asset-native** frames, with
  ``source_out`` exclusive.
* All ranges are half-open ``[start, end)``.  The MVP requires every referenced
  asset to be CFR and to have the same rational frame rate as the Sequence.
  Only under that invariant does one source frame equal one timeline frame;
  the two coordinate axes are nevertheless distinct fields with distinct
  meanings.  VFR, mixed-rate conform and retiming are future schema work.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any, ClassVar, Mapping
import uuid


PROJECT_SCHEMA = "mediastudio.project"
CURRENT_SCHEMA_VERSION = 1


class ProjectError(ValueError):
    """Base class for invalid project data."""


class ProjectFormatError(ProjectError):
    """The JSON shape/type/version is not a supported project document."""


class ProjectValidationError(ProjectError):
    """The document has a valid shape but violates model invariants."""

    def __init__(self, issues: list[str]) -> None:
        self.issues = tuple(issues)
        self.code = issues[0].split(":", 1)[0].strip() if issues else "project_invalid"
        super().__init__("Project validation failed:\n  - " + "\n  - ".join(self.issues))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def new_id(prefix: str) -> str:
    """Generate an opaque, globally unique ID with a readable type prefix."""

    return f"{prefix}_{uuid.uuid4().hex}"


@dataclass(frozen=True)
class FrameRate:
    """Exact rational frame rate, stored in lowest terms (e.g. 30000/1001)."""

    num: int
    den: int = 1

    def __post_init__(self) -> None:
        if not _is_int(self.num) or not _is_int(self.den):
            raise ValueError("FrameRate numerator and denominator must be integers")
        if self.num <= 0 or self.den <= 0:
            raise ValueError("FrameRate numerator and denominator must be positive")
        divisor = math.gcd(self.num, self.den)
        object.__setattr__(self, "num", self.num // divisor)
        object.__setattr__(self, "den", self.den // divisor)

    @property
    def fps(self) -> float:
        """Approximate display value only; persisted math uses the rational."""

        return self.num / self.den

    def seconds_for_frames(self, frames: int) -> Fraction:
        """Exact elapsed seconds for a frame count (``frames * den / num``)."""

        if not _is_int(frames) or frames < 0:
            raise ValueError("frames must be a non-negative integer")
        return Fraction(frames * self.den, self.num)

    def __str__(self) -> str:
        return f"{self.num}/{self.den}"

    def to_dict(self) -> dict[str, int]:
        return {"num": self.num, "den": self.den}

    @classmethod
    def from_dict(cls, data: Any, path: str = "frame_rate") -> "FrameRate":
        obj = _expect_mapping(data, path)
        _check_keys(obj, {"num", "den"}, set(), path)
        return cls(_expect_int(obj["num"], f"{path}.num"), _expect_int(obj["den"], f"{path}.den"))


class TrackKind(str, Enum):
    VIDEO = "video"
    AUDIO = "audio"


@dataclass(frozen=True)
class ProjectSettings:
    """Defaults used when creating a new Sequence; existing Sequences own copies."""

    width: int = 1280
    height: int = 720
    frame_rate: FrameRate = field(default_factory=lambda: FrameRate(30, 1))
    audio_sample_rate: int = 48_000

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "frame_rate": self.frame_rate.to_dict(),
            "audio_sample_rate": self.audio_sample_rate,
        }

    @classmethod
    def from_dict(cls, data: Any, path: str = "settings") -> "ProjectSettings":
        obj = _expect_mapping(data, path)
        _check_keys(obj, {"width", "height", "frame_rate", "audio_sample_rate"}, set(), path)
        return cls(
            width=_expect_int(obj["width"], f"{path}.width"),
            height=_expect_int(obj["height"], f"{path}.height"),
            frame_rate=FrameRate.from_dict(obj["frame_rate"], f"{path}.frame_rate"),
            audio_sample_rate=_expect_int(obj["audio_sample_rate"], f"{path}.audio_sample_rate"),
        )


@dataclass(frozen=True)
class MediaAsset:
    """An immutable library entry: CFR video, audio-only source or still image.

    Video entries keep the original v1 JSON shape. Audio-only entries add
    ``kind:"audio"``, frame_rate = import project grid, width/height = 0.
    Image entries add ``kind:"image"`` with their pixel size and a chosen
    ``duration_frames`` on the import grid: a still has no length of its own,
    the project assigns one and MLT stretches the picture to fit.
    """

    id: str
    name: str
    path: str
    duration_frames: int
    frame_rate: FrameRate
    width: int
    height: int
    has_audio: bool = False
    kind: str = "video"

    @property
    def duration_seconds(self) -> Fraction:
        return self.frame_rate.seconds_for_frames(self.duration_frames)

    def to_dict(self) -> dict[str, Any]:
        result = {
            "id": self.id,
            "name": self.name,
            "path": self.path,
            "duration_frames": self.duration_frames,
            "frame_rate": self.frame_rate.to_dict(),
            "width": self.width,
            "height": self.height,
            "has_audio": self.has_audio,
        }
        if self.kind != "video":
            result["kind"] = self.kind
        return result

    @classmethod
    def from_dict(cls, data: Any, path: str = "media_asset") -> "MediaAsset":
        obj = _expect_mapping(data, path)
        _check_keys(
            obj,
            {"id", "name", "path", "duration_frames", "frame_rate", "width", "height", "has_audio"},
            {"kind"},
            path,
        )
        return cls(
            id=_expect_str(obj["id"], f"{path}.id"),
            name=_expect_str(obj["name"], f"{path}.name"),
            path=_expect_str(obj["path"], f"{path}.path"),
            duration_frames=_expect_int(obj["duration_frames"], f"{path}.duration_frames"),
            frame_rate=FrameRate.from_dict(obj["frame_rate"], f"{path}.frame_rate"),
            width=_expect_int(obj["width"], f"{path}.width"),
            height=_expect_int(obj["height"], f"{path}.height"),
            has_audio=_expect_bool(obj["has_audio"], f"{path}.has_audio"),
            kind=_expect_str(obj.get("kind", "video"), f"{path}.kind"),
        )


TRANSFORM_EDGE_EPSILON = 1e-12


@dataclass(frozen=True)
class ClipTransform:
    """Normalized top-left rectangle of a Clip on the Sequence canvas.

    x/y are the top-left origin and width/height the rendered dimensions;
    all four are fractions of the Sequence canvas. The default/full-canvas
    identity is (0.0, 0.0, 1.0, 1.0). The rectangle must remain inside the
    canvas; cropping or off-canvas positions are not part of this schema.
    Values are finite JSON numbers stored as IEEE-754 doubles, never clamped.
    """

    x: float = 0.0
    y: float = 0.0
    width: float = 1.0
    height: float = 1.0

    def is_identity(self) -> bool:
        return self.x == 0.0 and self.y == 0.0 and self.width == 1.0 and self.height == 1.0

    def to_dict(self) -> dict[str, float]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}

    def issues(self, path: str) -> list[str]:
        result: list[str] = []
        numeric: dict[str, float] = {}
        for name in ("x", "y", "width", "height"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                result.append(f"{path}.{name}: must be a finite number")
                continue
            number = float(value)
            if not math.isfinite(number):
                result.append(f"{path}.{name}: must be a finite number")
                continue
            numeric[name] = number
        if len(numeric) != 4:
            return result
        x, y, width, height = (numeric[n] for n in ("x", "y", "width", "height"))
        if x < 0.0:
            result.append(f"{path}.x: must be >= 0")
        if y < 0.0:
            result.append(f"{path}.y: must be >= 0")
        if width <= 0.0:
            result.append(f"{path}.width: must be > 0")
        if height <= 0.0:
            result.append(f"{path}.height: must be > 0")
        if width > 1.0 + TRANSFORM_EDGE_EPSILON:
            result.append(f"{path}.width: must be <= 1")
        if height > 1.0 + TRANSFORM_EDGE_EPSILON:
            result.append(f"{path}.height: must be <= 1")
        if x + width > 1.0 + TRANSFORM_EDGE_EPSILON:
            result.append(f"{path}: x + width must be <= 1 (got {x + width!r})")
        if y + height > 1.0 + TRANSFORM_EDGE_EPSILON:
            result.append(f"{path}: y + height must be <= 1 (got {y + height!r})")
        return result

    @classmethod
    def from_dict(cls, data: Any, path: str = "clip.transform") -> "ClipTransform":
        obj = _expect_mapping(data, path)
        _check_keys(obj, {"x", "y", "width", "height"}, set(), path)
        return cls(
            x=_expect_number(obj["x"], f"{path}.x"),
            y=_expect_number(obj["y"], f"{path}.y"),
            width=_expect_number(obj["width"], f"{path}.width"),
            height=_expect_number(obj["height"], f"{path}.height"),
        )


CLIP_VOLUME_MAX = 2.0


@dataclass(frozen=True)
class ClipAudio:
    """How one Clip sounds on an audio track.

    ``volume`` is a linear gain: 1.0 leaves the clip as it is, 0 is mute, 2 is
    twice as loud.  The fades are lengths in Sequence frames, measured from the
    clip's own ends, and together never longer than the clip.  The default is
    "as it is", which is what every clip had before this type existed.
    """

    volume: float = 1.0
    fade_in_frames: int = 0
    fade_out_frames: int = 0

    def is_default(self) -> bool:
        return self.volume == 1.0 and self.fade_in_frames == 0 and self.fade_out_frames == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "volume": self.volume,
            "fade_in_frames": self.fade_in_frames,
            "fade_out_frames": self.fade_out_frames,
        }

    def issues(self, path: str) -> list[str]:
        result: list[str] = []
        if isinstance(self.volume, bool) or not isinstance(self.volume, (int, float)):
            result.append(f"{path}.volume: must be a finite number")
        else:
            volume = float(self.volume)
            if not math.isfinite(volume):
                result.append(f"{path}.volume: must be a finite number")
            elif not 0.0 <= volume <= CLIP_VOLUME_MAX:
                result.append(f"{path}.volume: must be between 0 and {CLIP_VOLUME_MAX} (got {self.volume!r})")
        for name in ("fade_in_frames", "fade_out_frames"):
            value = getattr(self, name)
            if not _is_int(value) or value < 0:
                result.append(f"{path}.{name}: must be an integer >= 0 (got {value!r})")
        return result

    @classmethod
    def from_dict(cls, data: Any, path: str = "clip.audio") -> "ClipAudio":
        obj = _expect_mapping(data, path)
        _check_keys(obj, set(), {"volume", "fade_in_frames", "fade_out_frames"}, path)
        return cls(
            volume=_expect_number(obj.get("volume", 1.0), f"{path}.volume"),
            fade_in_frames=_expect_int(obj.get("fade_in_frames", 0), f"{path}.fade_in_frames"),
            fade_out_frames=_expect_int(obj.get("fade_out_frames", 0), f"{path}.fade_out_frames"),
        )


@dataclass
class Clip:
    """A source range placed on one Track.

    ``timeline_start`` is measured in Sequence frames.
    ``source_in`` is inclusive and ``source_out`` is exclusive, both measured
    in native frames of the referenced MediaAsset.
    """

    asset_id: str
    timeline_start: int
    source_in: int
    source_out: int
    name: str = ""
    id: str = field(default_factory=lambda: new_id("clip"))
    transform: ClipTransform = field(default_factory=ClipTransform)
    audio: ClipAudio = field(default_factory=ClipAudio)

    @property
    def source_duration_frames(self) -> int:
        return self.source_out - self.source_in

    @property
    def timeline_end(self) -> int:
        """Exclusive end in Sequence frames (MVP 1:1 CFR mapping)."""

        return self.timeline_start + self.source_duration_frames

    def to_dict(self) -> dict[str, Any]:
        result = {
            "id": self.id,
            "name": self.name,
            "asset_id": self.asset_id,
            "timeline_start": self.timeline_start,
            "source_in": self.source_in,
            "source_out": self.source_out,
            "transform": self.transform.to_dict(),
        }
        # Written only when it says something, so documents saved before ClipAudio
        # existed read back and write out unchanged.
        if not self.audio.is_default():
            result["audio"] = self.audio.to_dict()
        return result

    @classmethod
    def from_dict(cls, data: Any, path: str = "clip") -> "Clip":
        obj = _expect_mapping(data, path)
        _check_keys(
            obj,
            {"id", "name", "asset_id", "timeline_start", "source_in", "source_out"},
            {"transform", "audio"},
            path,
        )
        return cls(
            id=_expect_str(obj["id"], f"{path}.id"),
            name=_expect_str(obj["name"], f"{path}.name", allow_empty=True),
            asset_id=_expect_str(obj["asset_id"], f"{path}.asset_id"),
            timeline_start=_expect_int(obj["timeline_start"], f"{path}.timeline_start"),
            source_in=_expect_int(obj["source_in"], f"{path}.source_in"),
            source_out=_expect_int(obj["source_out"], f"{path}.source_out"),
            transform=ClipTransform.from_dict(obj["transform"], f"{path}.transform")
            if "transform" in obj else ClipTransform(),
            audio=ClipAudio.from_dict(obj["audio"], f"{path}.audio") if "audio" in obj else ClipAudio(),
        )


@dataclass
class Transition:
    """A dissolve between two adjacent clips of one track.

    ``duration_frames`` is the overlap length in Sequence frames; during it the
    outgoing clip fades out while the incoming one fades in, and the total
    program duration does not change.  Zero means "relationship reserved, not
    configured yet": the transition is validated and carried, but renders
    nothing.  Kinds other than ``"dissolve"`` are rejected at compile time.
    """

    from_clip_id: str
    to_clip_id: str
    kind: str = "dissolve"
    duration_frames: int = 0
    id: str = field(default_factory=lambda: new_id("transition"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "from_clip_id": self.from_clip_id,
            "to_clip_id": self.to_clip_id,
            "duration_frames": self.duration_frames,
        }

    @classmethod
    def from_dict(cls, data: Any, path: str = "transition") -> "Transition":
        obj = _expect_mapping(data, path)
        _check_keys(
            obj,
            {"id", "kind", "from_clip_id", "to_clip_id", "duration_frames"},
            set(),
            path,
        )
        return cls(
            id=_expect_str(obj["id"], f"{path}.id"),
            kind=_expect_str(obj["kind"], f"{path}.kind"),
            from_clip_id=_expect_str(obj["from_clip_id"], f"{path}.from_clip_id"),
            to_clip_id=_expect_str(obj["to_clip_id"], f"{path}.to_clip_id"),
            duration_frames=_expect_int(obj["duration_frames"], f"{path}.duration_frames"),
        )


@dataclass
class Track:
    """An ordered, non-overlapping lane of Clips on a Sequence."""

    kind: TrackKind
    id: str = field(default_factory=lambda: new_id("track"))
    name: str = ""
    clips: list[Clip] = field(default_factory=list)
    enabled: bool = True
    locked: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.kind, TrackKind):
            self.kind = TrackKind(self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind.value,
            "enabled": self.enabled,
            "locked": self.locked,
            "clips": [clip.to_dict() for clip in self.clips],
        }

    @classmethod
    def from_dict(cls, data: Any, path: str = "track") -> "Track":
        obj = _expect_mapping(data, path)
        _check_keys(
            obj,
            {"id", "name", "kind", "enabled", "locked", "clips"},
            set(),
            path,
        )
        raw_kind = _expect_str(obj["kind"], f"{path}.kind")
        try:
            kind = TrackKind(raw_kind)
        except ValueError as exc:
            raise ProjectFormatError(f"{path}.kind: expected 'video' or 'audio', got {raw_kind!r}") from exc
        clips = _expect_list(obj["clips"], f"{path}.clips")
        return cls(
            id=_expect_str(obj["id"], f"{path}.id"),
            name=_expect_str(obj["name"], f"{path}.name"),
            kind=kind,
            clips=[Clip.from_dict(item, f"{path}.clips[{i}]") for i, item in enumerate(clips)],
            enabled=_expect_bool(obj["enabled"], f"{path}.enabled"),
            locked=_expect_bool(obj["locked"], f"{path}.locked"),
        )


SUBTITLE_SUFFIXES = (".srt", ".ass")


@dataclass(frozen=True)
class SubtitleOverlay:
    """One subtitle file burned into the picture of a Sequence.

    ``path`` is an SRT or ASS file, absolute or relative to the project.  The two
    style fields override what the file says: an empty ``font_family`` keeps the
    renderer's font, a zero ``font_size`` keeps the file's sizes.  ``font_size``
    is the letter height as a percentage of the picture height, so the same
    project looks the same at any export size.
    """

    path: str
    font_family: str = ""
    font_size: float = 0.0
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "font_family": self.font_family,
            "font_size": self.font_size,
            "enabled": self.enabled,
        }

    def issues(self, path: str, *, check_files: bool = False, base_dir: str | Path | None = None) -> list[str]:
        result: list[str] = []
        if not isinstance(self.path, str) or not self.path.strip():
            result.append(f"{path}.path: must be a non-empty string")
        else:
            if Path(self.path).suffix.lower() not in SUBTITLE_SUFFIXES:
                result.append(f"{path}.path: must be a {' or '.join(SUBTITLE_SUFFIXES)} file (got {self.path!r})")
            if check_files:
                subtitle_path = Path(self.path).expanduser()
                if not subtitle_path.is_absolute() and base_dir is not None:
                    subtitle_path = Path(base_dir) / subtitle_path
                if not subtitle_path.is_file():
                    result.append(f"{path}.path does not exist or is not a file: {subtitle_path}")
        if not isinstance(self.font_family, str):
            result.append(f"{path}.font_family: must be a string")
        elif "," in self.font_family or "=" in self.font_family:
            # The style is passed to libass as "Name=value,Name=value".
            result.append(f"{path}.font_family: must not contain ',' or '=' (got {self.font_family!r})")
        if isinstance(self.font_size, bool) or not isinstance(self.font_size, (int, float)):
            result.append(f"{path}.font_size: must be a finite number")
        else:
            size = float(self.font_size)
            if not math.isfinite(size):
                result.append(f"{path}.font_size: must be a finite number")
            elif not 0.0 <= size < 100.0:
                result.append(f"{path}.font_size: must be >= 0 and < 100 (got {self.font_size!r})")
        if not isinstance(self.enabled, bool):
            result.append(f"{path}.enabled: must be a boolean")
        return result

    @classmethod
    def from_dict(cls, data: Any, path: str = "sequence.subtitles") -> "SubtitleOverlay":
        obj = _expect_mapping(data, path)
        _check_keys(obj, {"path"}, {"font_family", "font_size", "enabled"}, path)
        return cls(
            path=_expect_str(obj["path"], f"{path}.path"),
            font_family=_expect_str(obj.get("font_family", ""), f"{path}.font_family", allow_empty=True),
            font_size=_expect_number(obj.get("font_size", 0.0), f"{path}.font_size"),
            enabled=_expect_bool(obj.get("enabled", True), f"{path}.enabled"),
        )


@dataclass
class Sequence:
    """One independent editing timeline with its own rational CFR timebase.

    ``subtitles`` is a list of burned-in subtitle overlays, bottom to top:
    list order is the draw order, so a later overlay paints over an earlier
    one.  A legacy document stores a single overlay object; constructors may
    pass ``None`` (no subtitles), one overlay, or a list -- all of which
    normalise to a list.  Serialization keeps the legacy single-object form
    when exactly one overlay exists, so old documents round-trip byte for byte.
    """

    name: str = "Untitled Sequence"
    frame_rate: FrameRate = field(default_factory=lambda: FrameRate(30, 1))
    width: int = 1280
    height: int = 720
    audio_sample_rate: int = 48_000
    tracks: list[Track] = field(default_factory=list)
    transitions: list[Transition] = field(default_factory=list)
    subtitles: list[SubtitleOverlay] = field(default_factory=list)
    id: str = field(default_factory=lambda: new_id("sequence"))

    def __post_init__(self) -> None:
        if self.subtitles is None:                  # type: ignore[unreachable]
            self.subtitles = []
        elif isinstance(self.subtitles, SubtitleOverlay):
            self.subtitles = [self.subtitles]

    def get_track(self, track_id: str) -> Track:
        for track in self.tracks:
            if track.id == track_id:
                return track
        raise KeyError(track_id)

    @property
    def video_tracks(self) -> list[Track]:
        return [track for track in self.tracks if track.kind is TrackKind.VIDEO]

    @property
    def audio_tracks(self) -> list[Track]:
        return [track for track in self.tracks if track.kind is TrackKind.AUDIO]

    @property
    def duration_frames(self) -> int:
        """Derived exclusive timeline end: max clip end, or zero if empty."""

        return max(
            (clip.timeline_end for track in self.tracks for clip in track.clips),
            default=0,
        )

    def seconds_for_frame(self, frame: int) -> Fraction:
        return self.frame_rate.seconds_for_frames(frame)

    def to_dict(self) -> dict[str, Any]:
        result = {
            "id": self.id,
            "name": self.name,
            "frame_rate": self.frame_rate.to_dict(),
            "width": self.width,
            "height": self.height,
            "audio_sample_rate": self.audio_sample_rate,
            "tracks": [track.to_dict() for track in self.tracks],
            "transitions": [transition.to_dict() for transition in self.transitions],
        }
        if self.subtitles:
            # One overlay keeps the legacy single-object form (old documents
            # round-trip unchanged); several need the list form.
            result["subtitles"] = (
                self.subtitles[0].to_dict() if len(self.subtitles) == 1
                else [overlay.to_dict() for overlay in self.subtitles]
            )
        return result

    @classmethod
    def from_dict(cls, data: Any, path: str = "sequence") -> "Sequence":
        obj = _expect_mapping(data, path)
        _check_keys(
            obj,
            {"id", "name", "frame_rate", "width", "height", "audio_sample_rate", "tracks", "transitions"},
            {"subtitles"},
            path,
        )
        tracks = _expect_list(obj["tracks"], f"{path}.tracks")
        transitions = _expect_list(obj["transitions"], f"{path}.transitions")
        return cls(
            id=_expect_str(obj["id"], f"{path}.id"),
            name=_expect_str(obj["name"], f"{path}.name"),
            frame_rate=FrameRate.from_dict(obj["frame_rate"], f"{path}.frame_rate"),
            width=_expect_int(obj["width"], f"{path}.width"),
            height=_expect_int(obj["height"], f"{path}.height"),
            audio_sample_rate=_expect_int(obj["audio_sample_rate"], f"{path}.audio_sample_rate"),
            tracks=[Track.from_dict(item, f"{path}.tracks[{i}]") for i, item in enumerate(tracks)],
            transitions=[
                Transition.from_dict(item, f"{path}.transitions[{i}]")
                for i, item in enumerate(transitions)
            ],
            subtitles=_subtitles_from_json(obj.get("subtitles"), f"{path}.subtitles"),
        )


def _subtitles_from_json(data: Any, path: str) -> list[SubtitleOverlay]:
    """Legacy documents store one overlay object; newer ones store a list."""
    if data is None:
        return []
    if isinstance(data, dict):
        return [SubtitleOverlay.from_dict(data, path)]
    items = _expect_list(data, path)
    return [SubtitleOverlay.from_dict(item, f"{path}[{i}]") for i, item in enumerate(items)]


@dataclass
class Project:
    """Canonical editable project: settings, media library and sequences."""

    name: str = "Untitled Project"
    settings: ProjectSettings = field(default_factory=ProjectSettings)
    media_assets: list[MediaAsset] = field(default_factory=list)
    sequences: list[Sequence] = field(default_factory=list)
    active_sequence_id: str | None = None
    id: str = field(default_factory=lambda: new_id("project"))
    schema_version: int = CURRENT_SCHEMA_VERSION
    SCHEMA: ClassVar[str] = PROJECT_SCHEMA

    def get_asset(self, asset_id: str) -> MediaAsset:
        for asset in self.media_assets:
            if asset.id == asset_id:
                return asset
        raise KeyError(asset_id)

    def get_sequence(self, sequence_id: str) -> Sequence:
        for sequence in self.sequences:
            if sequence.id == sequence_id:
                return sequence
        raise KeyError(sequence_id)

    @property
    def active_sequence(self) -> Sequence | None:
        if self.active_sequence_id is None:
            return None
        return self.get_sequence(self.active_sequence_id)

    # -- validation --------------------------------------------------------
    def issues(self, *, check_files: bool = False, base_dir: str | Path | None = None) -> list[str]:
        """Return all invariant violations (empty list means valid)."""

        issues: list[str] = []

        def add(code: str, message: str) -> None:
            issues.append(f"{code}: {message}")

        if not isinstance(self.schema_version, int) or isinstance(self.schema_version, bool) or self.schema_version != CURRENT_SCHEMA_VERSION:
            add("schema_version", f"must equal {CURRENT_SCHEMA_VERSION}, got {self.schema_version!r}")
        if not isinstance(self.name, str) or not self.name.strip():
            add("project.name", "must be a non-empty string")
        if not isinstance(self.settings, ProjectSettings):
            add("settings", "must be a ProjectSettings object")
            return issues

        _validate_video_format(self.settings.width, self.settings.height, self.settings.frame_rate, "settings", add, even=True)
        if not _is_int(self.settings.audio_sample_rate) or self.settings.audio_sample_rate <= 0:
            add("settings.audio_sample_rate", "must be a positive integer")

        seen_ids: dict[str, str] = {}

        def claim_id(value: Any, path: str) -> str | None:
            if not isinstance(value, str) or not value.strip():
                add(f"{path}.id", "must be a non-empty string")
                return None
            if value in seen_ids:
                add("duplicate_id", f"{value!r} used by {seen_ids[value]} and {path}")
            else:
                seen_ids[value] = path
            return value

        claim_id(self.id, "project")
        assets: dict[str, MediaAsset] = {}
        if not isinstance(self.media_assets, list):
            add("media_assets", "must be a list")
        else:
            for index, asset in enumerate(self.media_assets):
                path = f"media_assets[{index}]"
                if not isinstance(asset, MediaAsset):
                    add(path, "must be a MediaAsset")
                    continue
                claim_id(asset.id, path)
                if asset.id in assets:
                    continue
                assets[asset.id] = asset
                if not isinstance(asset.name, str) or not asset.name.strip():
                    add(f"{path}.name", "must be a non-empty string")
                if not isinstance(asset.path, str) or not asset.path.strip():
                    add(f"{path}.path", "must be a non-empty string")
                elif check_files:
                    media_path = Path(asset.path).expanduser()
                    if not media_path.is_absolute() and base_dir is not None:
                        media_path = Path(base_dir) / media_path
                    if not media_path.is_file():
                        add("media_missing", f"{path}.path does not exist or is not a file: {media_path}")
                if not _is_int(asset.duration_frames) or asset.duration_frames <= 0:
                    add(f"{path}.duration_frames", "must be a positive integer (asset-native frames)")
                if not isinstance(asset.frame_rate, FrameRate):
                    add(f"{path}.frame_rate", "must be a FrameRate")
                if asset.kind not in ("video", "audio", "image"):
                    add(f"{path}.kind", "must be 'video', 'audio' or 'image'")
                if not _is_int(asset.width) or asset.width < 0:
                    add(f"{path}.width", "must be a non-negative integer")
                if not _is_int(asset.height) or asset.height < 0:
                    add(f"{path}.height", "must be a non-negative integer")
                if asset.kind in ("video", "image") and (asset.width <= 0 or asset.height <= 0):
                    add(f"{path}.width", f"{asset.kind} assets require positive width/height")
                if asset.kind == "audio" and (asset.width != 0 or asset.height != 0):
                    add(f"{path}.width", "audio-only assets require width=height=0")
                if not isinstance(asset.has_audio, bool):
                    add(f"{path}.has_audio", "must be a boolean")
                if asset.kind == "audio" and asset.has_audio is not True:
                    add(f"{path}.has_audio", "audio-only assets must set has_audio=true")
                if asset.kind == "image" and asset.has_audio is not False:
                    add(f"{path}.has_audio", "image assets must set has_audio=false")

        sequences: dict[str, Sequence] = {}
        if not isinstance(self.sequences, list):
            add("sequences", "must be a list")
        else:
            for s_index, sequence in enumerate(self.sequences):
                s_path = f"sequences[{s_index}]"
                if not isinstance(sequence, Sequence):
                    add(s_path, "must be a Sequence")
                    continue
                claim_id(sequence.id, s_path)
                sequences[sequence.id] = sequence
                if not isinstance(sequence.name, str) or not sequence.name.strip():
                    add(f"{s_path}.name", "must be a non-empty string")
                _validate_video_format(
                    sequence.width,
                    sequence.height,
                    sequence.frame_rate,
                    s_path,
                    add,
                    even=True,
                )
                if not _is_int(sequence.audio_sample_rate) or sequence.audio_sample_rate <= 0:
                    add(f"{s_path}.audio_sample_rate", "must be a positive integer")

                clip_locations: dict[str, tuple[Track, Clip]] = {}
                if not isinstance(sequence.tracks, list):
                    add(f"{s_path}.tracks", "must be a list")
                    continue
                for t_index, track in enumerate(sequence.tracks):
                    t_path = f"{s_path}.tracks[{t_index}]"
                    if not isinstance(track, Track):
                        add(t_path, "must be a Track")
                        continue
                    claim_id(track.id, t_path)
                    if not isinstance(track.kind, TrackKind):
                        add(f"{t_path}.kind", "must be TrackKind.VIDEO or TrackKind.AUDIO")
                        continue
                    if not isinstance(track.name, str) or not track.name.strip():
                        add(f"{t_path}.name", "must be a non-empty string")
                    if not isinstance(track.enabled, bool):
                        add(f"{t_path}.enabled", "must be a boolean")
                    if not isinstance(track.locked, bool):
                        add(f"{t_path}.locked", "must be a boolean")
                    if not isinstance(track.clips, list):
                        add(f"{t_path}.clips", "must be a list")
                        continue
                    previous: Clip | None = None
                    for c_index, clip in enumerate(track.clips):
                        c_path = f"{t_path}.clips[{c_index}]"
                        if not isinstance(clip, Clip):
                            add(c_path, "must be a Clip")
                            continue
                        claim_id(clip.id, c_path)
                        clip_locations[clip.id] = (track, clip)
                        if not isinstance(clip.name, str):
                            add(f"{c_path}.name", "must be a string")
                        if not isinstance(clip.transform, ClipTransform):
                            add("transform_invalid", f"{c_path}.transform must be a ClipTransform")
                        else:
                            for message in clip.transform.issues(f"{c_path}.transform"):
                                add("transform_invalid", message)
                        if not isinstance(clip.audio, ClipAudio):
                            add("audio_invalid", f"{c_path}.audio must be a ClipAudio")
                        else:
                            for message in clip.audio.issues(f"{c_path}.audio"):
                                add("audio_invalid", message)
                            if not clip.audio.is_default() and track.kind is TrackKind.VIDEO:
                                add(
                                    "audio_video_only",
                                    f"{c_path}.audio: only clips on an audio track can carry volume or fades; "
                                    "a video clip's own sound is never played",
                                )
                        if not isinstance(clip.asset_id, str) or clip.asset_id not in assets:
                            add(f"{c_path}.asset_id", f"references unknown asset {clip.asset_id!r}")
                            asset = None
                        else:
                            asset = assets[clip.asset_id]
                        if not isinstance(sequence.frame_rate, FrameRate):
                            pass  # format issue already recorded above
                        elif asset is not None and isinstance(asset.frame_rate, FrameRate):
                            if asset.frame_rate != sequence.frame_rate:
                                add(
                                    "frame_rate_mismatch",
                                    f"{c_path} uses asset {asset.id!r} at {asset.frame_rate}; "
                                    f"sequence {sequence.id!r} is {sequence.frame_rate}. "
                                    "v1 CFR MVP requires equal rational frame rates (no conform/retiming yet)",
                                )
                        if asset is not None and track.kind is TrackKind.AUDIO and not asset.has_audio:
                            add(
                                "audio_track_without_audio",
                                f"{c_path} is on audio track {track.id!r} but asset {asset.id!r} has_audio=false",
                            )
                        ints_ok = True
                        for field_name in ("timeline_start", "source_in", "source_out"):
                            if not _is_int(getattr(clip, field_name)):
                                add(f"{c_path}.{field_name}", "must be an integer frame index")
                                ints_ok = False
                        if not ints_ok:
                            continue
                        if clip.timeline_start < 0:
                            add(f"{c_path}.timeline_start", "must be >= 0")
                        if clip.source_in < 0:
                            add(f"{c_path}.source_in", "must be >= 0")
                        if clip.source_out <= clip.source_in:
                            add(
                                f"{c_path}.source_out",
                                f"is exclusive and must be > source_in ({clip.source_in}); got {clip.source_out}",
                            )
                        if asset is not None and _is_int(asset.duration_frames):
                            if clip.source_out > asset.duration_frames:
                                add(
                                    f"{c_path}.source_out",
                                    f"exceeds asset.duration_frames={asset.duration_frames}",
                                )
                        if (
                            isinstance(clip.audio, ClipAudio)
                            and clip.source_out > clip.source_in
                            and clip.audio.fade_in_frames + clip.audio.fade_out_frames > clip.source_duration_frames
                        ):
                            add(
                                "audio_fade_too_long",
                                f"{c_path}.audio: fades of {clip.audio.fade_in_frames} + {clip.audio.fade_out_frames} frames "
                                f"do not fit in a clip of {clip.source_duration_frames} frames",
                            )
                        if previous is not None and all(
                            _is_int(getattr(previous, n)) for n in ("timeline_start", "source_in", "source_out")
                        ):
                            prev_end = previous.timeline_end
                            if clip.timeline_start < previous.timeline_start:
                                add(
                                    "clip_order",
                                    f"{c_path} starts at {clip.timeline_start} before previous clip {previous.id!r} "
                                    f"at {previous.timeline_start}; Track.clips must be ordered left-to-right",
                                )
                            elif clip.timeline_start < prev_end:
                                add(
                                    "clip_overlap",
                                    f"{c_path} starts at {clip.timeline_start} but previous clip {previous.id!r} "
                                    f"ends (exclusive) at {prev_end}",
                                )
                        if clip.source_out > clip.source_in and clip.timeline_start >= 0:
                            previous = clip

                if not isinstance(sequence.transitions, list):
                    add(f"{s_path}.transitions", "must be a list")
                    continue
                pairs: set[tuple[str, str]] = set()
                for r_index, transition in enumerate(sequence.transitions):
                    r_path = f"{s_path}.transitions[{r_index}]"
                    if not isinstance(transition, Transition):
                        add(r_path, "must be a Transition")
                        continue
                    claim_id(transition.id, r_path)
                    if not isinstance(transition.kind, str) or not transition.kind.strip():
                        add(f"{r_path}.kind", "must be a non-empty string")
                    if not _is_int(transition.duration_frames) or transition.duration_frames < 0:
                        add(f"{r_path}.duration_frames", "must be an integer >= 0 (reserved frame count)")
                    source = clip_locations.get(transition.from_clip_id)
                    target = clip_locations.get(transition.to_clip_id)
                    if source is None:
                        add(f"{r_path}.from_clip_id", f"references unknown clip {transition.from_clip_id!r} in this sequence")
                    if target is None:
                        add(f"{r_path}.to_clip_id", f"references unknown clip {transition.to_clip_id!r} in this sequence")
                    if source is None or target is None:
                        continue
                    (from_track, from_clip), (to_track, to_clip) = source, target
                    if from_track is not to_track or from_clip is to_clip:
                        add("transition_track", f"{r_path} must connect two distinct clips on the same track")
                        continue
                    pair = (from_clip.id, to_clip.id)
                    if pair in pairs:
                        add("transition_duplicate", f"{r_path} duplicates pair {pair}")
                    pairs.add(pair)
                    if not all(
                        _is_int(getattr(clip, n))
                        for clip in (from_clip, to_clip)
                        for n in ("timeline_start", "source_in", "source_out")
                    ):
                        continue
                    if from_clip.timeline_end != to_clip.timeline_start:
                        add(
                            "transition_not_adjacent",
                            f"{r_path} requires from_clip.timeline_end == to_clip.timeline_start, "
                            f"got {from_clip.timeline_end} and {to_clip.timeline_start}",
                        )
                    if _is_int(transition.duration_frames) and transition.duration_frames > 0:
                        available = min(from_clip.source_duration_frames, to_clip.source_duration_frames)
                        if transition.duration_frames > available:
                            add(
                                f"{r_path}.duration_frames",
                                f"{transition.duration_frames} exceeds shorter adjacent clip length {available}",
                            )
                _add_clip_transform_layout_issues(sequence, s_path, add)
                if sequence.subtitles:
                    if not isinstance(sequence.subtitles, list) or not all(
                        isinstance(overlay, SubtitleOverlay) for overlay in sequence.subtitles
                    ):
                        add("subtitles_invalid", f"{s_path}.subtitles must be a list of SubtitleOverlay")
                    else:
                        for o_index, overlay in enumerate(sequence.subtitles):
                            for message in overlay.issues(
                                f"{s_path}.subtitles[{o_index}]", check_files=check_files, base_dir=base_dir
                            ):
                                add("subtitles_invalid", message)

        if self.active_sequence_id is not None:
            if not isinstance(self.active_sequence_id, str) or self.active_sequence_id not in sequences:
                add("active_sequence_id", f"references unknown sequence {self.active_sequence_id!r}")
        return issues

    def validate(self, *, check_files: bool = False, base_dir: str | Path | None = None) -> None:
        issues = self.issues(check_files=check_files, base_dir=base_dir)
        if issues:
            raise ProjectValidationError(issues)

    # -- stable JSON round-trip -------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PROJECT_SCHEMA,
            "schema_version": self.schema_version,
            "id": self.id,
            "name": self.name,
            "settings": self.settings.to_dict(),
            "active_sequence_id": self.active_sequence_id,
            "media_assets": [asset.to_dict() for asset in self.media_assets],
            "sequences": [sequence.to_dict() for sequence in self.sequences],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"

    def save(self, path: str | Path) -> None:
        self.validate()
        target = Path(path)
        text = self.to_json()
        # Atomic publish: never truncate the only good project file in place.
        fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, target)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    @classmethod
    def from_dict(cls, data: Any) -> "Project":
        obj = _expect_mapping(data, "project")
        if "schema" not in obj:
            raise ProjectFormatError("project.schema: missing; legacy Phase 0 documents are not canonical Phase 1 projects")
        if obj["schema"] != PROJECT_SCHEMA:
            raise ProjectFormatError(f"project.schema: expected {PROJECT_SCHEMA!r}, got {obj['schema']!r}")
        version = obj.get("schema_version")
        if not _is_int(version):
            raise ProjectFormatError("project.schema_version: must be an integer")
        if version != CURRENT_SCHEMA_VERSION:
            raise ProjectFormatError(
                f"project.schema_version: unsupported version {version}; this build reads {CURRENT_SCHEMA_VERSION}"
            )
        _check_keys(
            obj,
            {"schema", "schema_version", "id", "name", "settings", "active_sequence_id", "media_assets", "sequences"},
            set(),
            "project",
        )
        assets = _expect_list(obj["media_assets"], "project.media_assets")
        sequences = _expect_list(obj["sequences"], "project.sequences")
        active = obj["active_sequence_id"]
        if active is not None and not isinstance(active, str):
            raise ProjectFormatError("project.active_sequence_id: must be a string or null")
        project = cls(
            id=_expect_str(obj["id"], "project.id"),
            name=_expect_str(obj["name"], "project.name"),
            settings=ProjectSettings.from_dict(obj["settings"], "project.settings"),
            active_sequence_id=active,
            media_assets=[MediaAsset.from_dict(item, f"project.media_assets[{i}]") for i, item in enumerate(assets)],
            sequences=[Sequence.from_dict(item, f"project.sequences[{i}]") for i, item in enumerate(sequences)],
            schema_version=version,
        )
        project.validate()
        return project

    @classmethod
    def load(cls, path: str | Path, *, check_files: bool = False) -> "Project":
        file_path = Path(path)
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ProjectFormatError(f"{file_path}: invalid JSON: {exc}") from exc
        project = cls.from_dict(data)
        if check_files:
            project.validate(check_files=True, base_dir=file_path.parent)
        return project


def _valid_transformed_clip_intervals(clip: Clip) -> bool:
    if not isinstance(clip.transform, ClipTransform):
        return False
    if clip.transform.issues(""):
        return False
    if not all(_is_int(getattr(clip, name)) for name in ("timeline_start", "source_in", "source_out")):
        return False
    return clip.timeline_start >= 0 and clip.source_out > clip.source_in


def _track_covers_interval(track: Track, start: int, end: int) -> bool:
    cursor = start
    for clip in sorted((c for c in track.clips if isinstance(c, Clip)), key=lambda c: c.timeline_start):
        if not all(_is_int(getattr(clip, name)) for name in ("timeline_start", "source_in", "source_out")):
            continue
        if clip.timeline_start < 0 or clip.source_out <= clip.source_in:
            continue
        clip_start, clip_end = clip.timeline_start, clip.timeline_end
        if clip_end <= start or clip_start >= end:
            continue
        if clip_start > cursor:
            return False
        cursor = max(cursor, min(clip_end, end))
        if cursor >= end:
            return True
    return cursor >= end


def _add_clip_transform_layout_issues(sequence: Sequence, s_path: str, add) -> None:
    """Narrow-slice transform plan: one active transform, opaque lower coverage.

    Only enabled video tracks participate in the current composition plan.
    Nonidentity transform data on a disabled track is retained and ignored
    here; it is re-evaluated when that track is enabled. Audio-clip transform
    data is always a type error because audio has no canvas geometry.
    """
    transformed: list[tuple[int, int, Track, Clip, str]] = []
    enabled_video: list[Track] = []
    for t_index, track in enumerate(sequence.tracks):
        if not isinstance(track, Track) or not isinstance(track.clips, list):
            continue
        if track.kind is TrackKind.AUDIO:
            if track.enabled is not True:
                continue
            for c_index, clip in enumerate(track.clips):
                if not isinstance(clip, Clip) or not _valid_transformed_clip_intervals(clip):
                    continue
                if not clip.transform.is_identity():
                    add(
                        "transform_video_only",
                        f"{s_path}.tracks[{t_index}].clips[{c_index}].transform: "
                        "only video Clips can carry a nonidentity transform",
                    )
            continue
        if track.kind is not TrackKind.VIDEO:
            continue
        if track.enabled is True and track.clips:
            enabled_video.append(track)
        for c_index, clip in enumerate(track.clips):
            if not isinstance(clip, Clip) or not _valid_transformed_clip_intervals(clip):
                continue
            if clip.transform.is_identity():
                continue
            transformed.append((t_index, c_index, track, clip, f"{s_path}.tracks[{t_index}].clips[{c_index}]"))

    active = [item for item in transformed if item[2].enabled is True]
    active_sorted = sorted(active, key=lambda item: (item[3].timeline_start, item[3].timeline_end, item[4]))
    previous: tuple[int, int, str] | None = None
    for _t_index, _c_index, _track, clip, path in active_sorted:
        start, end = clip.timeline_start, clip.timeline_end
        if previous is not None and start < previous[1]:
            add(
                "transform_overlap",
                f"{path}.transform interval [{start},{end}) overlaps {previous[2]}.transform "
                f"interval [{previous[0]},{previous[1]}); at most one nonidentity transformed Clip may be active per frame",
            )
        if previous is None or end > previous[1]:
            previous = (start, end, path)

    for _t_index, _c_index, track, clip, path in active:
        t_index = enabled_video.index(track)
        if t_index == 0:
            continue  # bottom video track: opaque black background is the base
        lower = enabled_video[t_index - 1]
        if not _track_covers_interval(lower, clip.timeline_start, clip.timeline_end):
            add(
                "transform_lower_layer_not_opaque",
                f"{path}.transform requires immediately lower enabled video track {lower.id!r} "
                f"to cover [{clip.timeline_start},{clip.timeline_end}) completely",
            )


def _validate_video_format(
    width: Any, height: Any, frame_rate: Any, path: str, add: Any, *, even: bool
) -> None:
    if not _is_int(width) or width <= 0 or (even and width % 2):
        add(f"{path}.width", "must be a positive even integer" if even else "must be a positive integer")
    if not _is_int(height) or height <= 0 or (even and height % 2):
        add(f"{path}.height", "must be a positive even integer" if even else "must be a positive integer")
    if not isinstance(frame_rate, FrameRate):
        add(f"{path}.frame_rate", "must be a FrameRate")


# -- JSON shape helpers ----------------------------------------------------
def _expect_mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProjectFormatError(f"{path}: expected an object, got {type(value).__name__}")
    return value


def _expect_list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise ProjectFormatError(f"{path}: expected an array, got {type(value).__name__}")
    return value


def _expect_str(value: Any, path: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ProjectFormatError(f"{path}: expected a string, got {type(value).__name__}")
    if not allow_empty and not value.strip():
        raise ProjectFormatError(f"{path}: must be a non-empty string")
    return value


def _expect_int(value: Any, path: str) -> int:
    if not _is_int(value):
        raise ProjectFormatError(f"{path}: expected an integer, got {type(value).__name__} ({value!r})")
    return value


def _expect_number(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProjectFormatError(
            f"{path}: expected a finite number, got {type(value).__name__} ({value!r})"
        )
    number = float(value)
    if not math.isfinite(number):
        raise ProjectFormatError(f"{path}: expected a finite number, got {value!r}")
    return number


def _expect_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise ProjectFormatError(f"{path}: expected a boolean, got {type(value).__name__}")
    return value


def _check_keys(obj: Mapping[str, Any], required: set[str], optional: set[str], path: str) -> None:
    missing = sorted(required - set(obj))
    if missing:
        raise ProjectFormatError(f"{path}: missing required field(s): {', '.join(missing)}")
    unknown = sorted(set(obj) - required - optional)
    if unknown:
        raise ProjectFormatError(f"{path}: unknown field(s): {', '.join(unknown)}")


__all__ = [
    "PROJECT_SCHEMA",
    "CURRENT_SCHEMA_VERSION",
    "FrameRate",
    "TrackKind",
    "ProjectSettings",
    "MediaAsset",
    "Clip",
    "ClipTransform",
    "ClipAudio",
    "SubtitleOverlay",
    "Transition",
    "Track",
    "Sequence",
    "Project",
    "ProjectError",
    "ProjectFormatError",
    "ProjectValidationError",
    "new_id",
]
