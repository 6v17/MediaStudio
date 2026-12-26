"""A timeline described in seconds, turned into a project on a frame grid.

This is what an application with a timeline of its own hands over: shots cut
from video files, sound laid over them, lines of subtitle.  Nothing here opens
a file: :func:`build_project` takes the probes to use, so the arithmetic can be
tested without media.  ``mediastudio.timeline_worker`` supplies the real ones
and renders the result.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any, Callable

from .media_import import MediaProbe
from .project import (
    CLIP_VOLUME_MAX,
    Clip,
    ClipAudio,
    ClipTransform,
    FrameRate,
    MediaAsset,
    Project,
    ProjectFormatError,
    ProjectSettings,
    Sequence,
    SubtitleOverlay,
    Track,
    TrackKind,
)

# 2 adds shots above the picture (``track``, ``rect``); 3 lets such a shot carry
# its own sound (``sound``: true).
REQUEST_VERSION = 3
# Version 1 had no shot above the picture track; a document of that version still reads.
READS_REQUEST_VERSIONS = (1, 2, REQUEST_VERSION)
# Two shots are one cut when the second starts exactly when the first ends.
_CONTIGUOUS_SECONDS = 1e-6


class TimelineRequestError(ValueError):
    """The timeline cannot be rendered; ``code`` names the rule it broke."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class TimelineShot:
    """A range of one video file, placed on the timeline at ``at`` seconds.

    ``track`` 0 is the picture track the timeline is cut on.  A shot on a higher
    track is laid over it for its own time, in ``rect`` (its place and size as
    fractions of the picture) or over the whole picture while ``rect`` is
    ``None``.  Tracks are counted from the bottom: 1 lies over 0, 2 over 1.
    Such a shot is silent unless ``sound`` is true: then its own sound plays
    too, on an audio track of its own (a file without sound stays silent).
    """

    path: str
    source_in: float
    source_out: float
    at: float
    track: int = 0
    rect: ClipTransform | None = None
    sound: bool = False


@dataclass(frozen=True)
class TimelineSound:
    """A range of a sound file laid over the shots; ``source_out`` 0 means to the end of the file."""

    path: str
    at: float
    source_in: float
    source_out: float
    track: int
    volume: float
    fade_in: float
    fade_out: float


@dataclass(frozen=True)
class TimelineCue:
    """One line of subtitle, shown from ``start`` to ``end`` seconds."""

    start: float
    end: float
    text: str


@dataclass(frozen=True)
class TimelineRequest:
    """One timeline.  Frame rate and size are the first shot's own unless given.

    Every shot brings its own sound on a track of its own unless ``own_sound``
    is off; the sounds then start at audio track 0, otherwise at track 1.
    ``font_size`` is the letter height as a percentage of the picture height;
    0 leaves it to the renderer.  Shots above track 0 are laid over the
    picture (``TimelineShot``).
    """

    shots: tuple[TimelineShot, ...]
    own_sound: bool
    sounds: tuple[TimelineSound, ...]
    cues: tuple[TimelineCue, ...]
    font_family: str
    font_size: float
    frame_rate: FrameRate | None
    width: int
    height: int

    @classmethod
    def from_dict(cls, data: Any, path: str = "request") -> "TimelineRequest":
        obj = _fields(
            data,
            ("request_version", "shots", "own_sound", "sounds", "cues", "font_family", "font_size", "frame_rate", "width", "height"),
            path,
        )
        version = obj["request_version"]
        if version not in READS_REQUEST_VERSIONS:
            raise ProjectFormatError(
                f"{path}.request_version: unsupported version {version!r}; this build reads {REQUEST_VERSION}"
            )
        above = ("track", "rect") if version >= 2 else ()
        optional = above + (("sound",) if version >= 3 else ())
        shots = []
        for index, item in enumerate(_list(obj["shots"], f"{path}.shots")):
            at = f"{path}.shots[{index}]"
            fields = _fields(item, ("path", "source_in", "source_out", "at"), at, optional=optional)
            shots.append(TimelineShot(
                path=_path(fields["path"], f"{at}.path"),
                source_in=_seconds(fields["source_in"], f"{at}.source_in"),
                source_out=_seconds(fields["source_out"], f"{at}.source_out"),
                at=_seconds(fields["at"], f"{at}.at"),
                track=_count(fields["track"], f"{at}.track") if fields.get("track") is not None else 0,
                rect=_rect(fields["rect"], f"{at}.rect") if fields.get("rect") is not None else None,
                sound=_flag(fields["sound"], f"{at}.sound") if fields.get("sound") is not None else False,
            ))
        sounds = []
        for index, item in enumerate(_list(obj["sounds"], f"{path}.sounds")):
            at = f"{path}.sounds[{index}]"
            fields = _fields(item, ("path", "at", "source_in", "source_out", "track", "volume", "fade_in", "fade_out"), at)
            volume = _seconds(fields["volume"], f"{at}.volume")
            if volume > CLIP_VOLUME_MAX:
                raise ProjectFormatError(f"{at}.volume: must be at most {CLIP_VOLUME_MAX} (got {volume!r})")
            sounds.append(TimelineSound(
                path=_path(fields["path"], f"{at}.path"),
                at=_seconds(fields["at"], f"{at}.at"),
                source_in=_seconds(fields["source_in"], f"{at}.source_in"),
                source_out=_seconds(fields["source_out"], f"{at}.source_out"),
                track=_count(fields["track"], f"{at}.track"),
                volume=volume,
                fade_in=_seconds(fields["fade_in"], f"{at}.fade_in"),
                fade_out=_seconds(fields["fade_out"], f"{at}.fade_out"),
            ))
        cues = []
        for index, item in enumerate(_list(obj["cues"], f"{path}.cues")):
            at = f"{path}.cues[{index}]"
            fields = _fields(item, ("start", "end", "text"), at)
            start, end = _seconds(fields["start"], f"{at}.start"), _seconds(fields["end"], f"{at}.end")
            if end <= start:
                raise ProjectFormatError(f"{at}: end must be after start (got {start}..{end})")
            if not isinstance(fields["text"], str):
                raise ProjectFormatError(f"{at}.text: expected a string, got {type(fields['text']).__name__}")
            cues.append(TimelineCue(start=start, end=end, text=fields["text"]))
        if not isinstance(obj["font_family"], str):
            raise ProjectFormatError(f"{path}.font_family: expected a string, got {type(obj['font_family']).__name__}")
        return cls(
            shots=tuple(shots),
            own_sound=_flag(obj["own_sound"], f"{path}.own_sound"),
            sounds=tuple(sounds),
            cues=tuple(cues),
            font_family=obj["font_family"],
            font_size=_seconds(obj["font_size"], f"{path}.font_size"),
            frame_rate=None if obj["frame_rate"] is None else FrameRate.from_dict(obj["frame_rate"], f"{path}.frame_rate"),
            width=_count(obj["width"], f"{path}.width"),
            height=_count(obj["height"], f"{path}.height"),
        )


def load_request(path: str | Path) -> TimelineRequest:
    """Read a timeline request; any problem with the file is a ``ProjectFormatError``."""
    file = Path(path)
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ProjectFormatError(f"{file}: cannot read the timeline request: {exc}") from exc
    return TimelineRequest.from_dict(data, path=str(file))


def build_project(
    request: TimelineRequest,
    *,
    probe: Callable[[Path], MediaProbe],
    grid_length: Callable[[Path, FrameRate], int],
    work_dir: Path,
) -> Project:
    """Turn a request into a project whose shots sit on one frame grid.

    ``probe`` classifies a file and ``grid_length`` says how many frames MLT
    counts for it on the grid.  Each shot keeps its length in seconds, rounded
    to the nearest frame; shots that follow each other without a gap share the
    boundary frame, so rounding never opens a black frame between them.  The
    timeline lasts as long as the last thing on any lane: a sound or a shot
    above track 0 may start past the last shot and run as far as it is asked
    to, and the picture under it is black there.
    A shot above track 0 is laid over the picture on a video track of its own;
    when it asks for its sound and the file has one, that sound sits on an
    audio track of its own beside the picture's original sound.  Subtitles are
    written to ``work_dir/subtitles.srt``.
    """
    picture_shots = [index for index, shot in enumerate(request.shots) if shot.track == 0]
    if not picture_shots:
        raise TimelineRequestError("no_shots", "the timeline has no shots on track 0")
    for index, shot in enumerate(request.shots):
        if shot.source_out <= shot.source_in:
            raise TimelineRequestError(
                "bad_range", f"shots[{index}] {shot.path!r}: source_out must be after source_in (got {shot.source_in}..{shot.source_out} s)"
            )
    for index, sound in enumerate(request.sounds):
        if sound.source_out and sound.source_out <= sound.source_in:
            raise TimelineRequestError(
                "bad_range", f"sounds[{index}] {sound.path!r}: source_out must be after source_in (got {sound.source_in}..{sound.source_out} s)"
            )

    assets: dict[str, tuple[MediaProbe, MediaAsset]] = {}
    probes: dict[str, MediaProbe] = {}

    def look_at(file: str, label: str) -> MediaProbe:
        if file not in probes:
            path = Path(file)
            if not path.is_file():
                raise TimelineRequestError("media_missing", f"{label}: {path} does not exist")
            try:
                probes[file] = probe(path)
            except Exception as exc:
                raise TimelineRequestError("probe_failed", f"{label}: {path}: {exc}") from exc
        return probes[file]

    def usable(info: MediaProbe, file: str, label: str) -> MediaProbe:
        if not info.supported:
            raise TimelineRequestError("unsupported_media", f"{label}: {file}: {info.reason or 'not a supported media file'}")
        return info

    # The first shot of the picture sets the grid when the request does not.
    lead = picture_shots[0]
    first = usable(look_at(request.shots[lead].path, f"shots[{lead}]"), request.shots[lead].path, f"shots[{lead}]")
    rate = request.frame_rate or first.frame_rate or FrameRate(30, 1)

    def media(file: str, label: str) -> tuple[MediaProbe, MediaAsset]:
        """The probe and the asset record of a file; a file is opened once per timeline."""
        if file in assets:
            return assets[file]
        info = usable(look_at(file, label), file, label)
        path = Path(file)
        try:
            length = grid_length(path, rate)
        except Exception as exc:
            raise TimelineRequestError("probe_failed", f"{label}: {path}: {exc}") from exc
        sound = info.kind == "audio"
        asset = MediaAsset(
            id=f"m{len(assets)}", name=path.name, path=str(path), duration_frames=length, frame_rate=rate,
            width=0 if sound else info.width, height=0 if sound else info.height,
            has_audio=info.has_audio, kind="audio" if sound else "video",
        )
        assets[file] = (info, asset)
        return assets[file]

    starts = [_frame(shot.at, rate) for shot in request.shots]
    order = sorted(picture_shots, key=lambda index: (starts[index], index))
    picture: list[Clip] = []
    own: list[Clip] = []
    for position, index in enumerate(order):
        shot = request.shots[index]
        info, asset = media(shot.path, f"shots[{index}]")
        start = starts[index]
        if picture and start < picture[-1].timeline_end:
            raise TimelineRequestError("shots_overlap", f"shots[{index}] {shot.path!r} starts before the shot before it ends")
        length = _frame(shot.source_out - shot.source_in, rate)
        if position + 1 < len(order):
            following = request.shots[order[position + 1]]
            if abs(following.at - (shot.at + shot.source_out - shot.source_in)) <= _CONTIGUOUS_SECONDS:
                length = starts[order[position + 1]] - start      # it ends exactly where the next one starts
        source_in = _frame(shot.source_in, rate)
        if source_in >= asset.duration_frames:
            raise TimelineRequestError(
                "source_range_beyond_file", f"shots[{index}] {shot.path!r}: source_in is past the end of the file"
            )
        source_out = min(source_in + max(length, 1), asset.duration_frames)
        picture.append(Clip(id=f"v{index}", name=Path(shot.path).name, asset_id=asset.id,
                            timeline_start=start, source_in=source_in, source_out=source_out))
        if info.has_audio:
            own.append(Clip(id=f"own{index}", name=Path(shot.path).name, asset_id=asset.id,
                            timeline_start=start, source_in=source_in, source_out=source_out))

    by_track: dict[int, list[tuple[int, TimelineSound]]] = {}
    for index, sound in enumerate(request.sounds):
        by_track.setdefault(sound.track, []).append((index, sound))
    sound_tracks: list[Track] = []
    for track in sorted(by_track):
        clips: list[Clip] = []
        for index, sound in sorted(by_track[track], key=lambda item: (item[1].at, item[0])):
            info, asset = media(sound.path, f"sounds[{index}]")
            if not info.has_audio:
                raise TimelineRequestError("no_sound", f"sounds[{index}] {sound.path!r} has no audio")
            start = _frame(sound.at, rate)
            if clips and start < clips[-1].timeline_end:
                raise TimelineRequestError(
                    "sounds_overlap", f"sounds[{index}] {sound.path!r} starts before the sound before it ends on audio track {track}"
                )
            source_in = _frame(sound.source_in, rate)
            if source_in >= asset.duration_frames:
                raise TimelineRequestError(
                    "source_range_beyond_file", f"sounds[{index}] {sound.path!r}: source_in is past the end of the file"
                )
            if sound.source_out == 0:
                length = asset.duration_frames - source_in
            else:
                # The end lands on the frame grid on its own: a sound meant to stop with the picture
                # stops on the picture's last frame, not one past it from rounding a length.
                end = _frame(sound.at + (sound.source_out - sound.source_in), rate)
                length = max(1, end - start)
            length = min(max(length, 1), asset.duration_frames - source_in)
            fade_in = min(_frame(sound.fade_in, rate), length)
            fade_out = min(_frame(sound.fade_out, rate), length - fade_in)
            clips.append(Clip(id=f"a{track}_{index}", name=Path(sound.path).name, asset_id=asset.id,
                              timeline_start=start, source_in=source_in, source_out=source_in + length,
                              audio=ClipAudio(volume=sound.volume, fade_in_frames=fade_in, fade_out_frames=fade_out)))
        sound_tracks.append(Track(id=f"a{track}", name=f"Audio {track + 1}", kind=TrackKind.AUDIO, clips=clips))

    over: dict[int, list[tuple[int, TimelineShot]]] = {}
    for index, shot in enumerate(request.shots):
        if shot.track:
            over.setdefault(shot.track, []).append((index, shot))
    over_tracks: list[Track] = []
    over_sound: dict[int, list[Clip]] = {}
    for track in sorted(over):
        clips: list[Clip] = []
        for index, shot in sorted(over[track], key=lambda item: (item[1].at, item[0])):
            info, asset = media(shot.path, f"shots[{index}]")
            if info.kind == "audio":
                raise TimelineRequestError(
                    "overlay_not_video", f"shots[{index}] {shot.path!r} on track {track} has no picture")
            start = _frame(shot.at, rate)
            if clips and start < clips[-1].timeline_end:
                raise TimelineRequestError(
                    "shots_overlap", f"shots[{index}] {shot.path!r} on track {track} starts before the shot before it ends"
                )
            source_in = _frame(shot.source_in, rate)
            if source_in >= asset.duration_frames:
                raise TimelineRequestError(
                    "source_range_beyond_file", f"shots[{index}] {shot.path!r}: source_in is past the end of the file"
                )
            end = _frame(shot.at + (shot.source_out - shot.source_in), rate)
            length = min(max(max(1, end - start), 1), asset.duration_frames - source_in)
            clips.append(Clip(id=f"v{index}", name=Path(shot.path).name, asset_id=asset.id, timeline_start=start,
                              source_in=source_in, source_out=source_in + length,
                              transform=shot.rect or ClipTransform()))
            if shot.sound and info.has_audio:
                # The shot's own sound, on an audio track of its own: a file without sound stays silent.
                over_sound.setdefault(track, []).append(Clip(
                    id=f"ov{index}", name=Path(shot.path).name, asset_id=asset.id,
                    timeline_start=start, source_in=source_in, source_out=source_in + length,
                ))
        over_tracks.append(Track(id=f"over{track}", name=f"Video {track + 1}", kind=TrackKind.VIDEO, clips=clips))

    lines: list[str] = []
    for number, cue in enumerate(sorted(request.cues, key=lambda cue: cue.start), start=1):
        if cue.text.strip():
            lines += [str(number), f"{_srt_time(cue.start)} --> {_srt_time(cue.end)}", cue.text.strip(), ""]
    subtitles: list[SubtitleOverlay] = []
    if lines:
        file = Path(work_dir) / "subtitles.srt"
        file.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        subtitles.append(SubtitleOverlay(path=str(file), font_family=request.font_family, font_size=request.font_size))

    width, height = request.width or first.width, request.height or first.height
    if width <= 0 or height <= 0:
        raise TimelineRequestError("no_size", f"shots[{lead}] {request.shots[lead].path!r} has no usable picture size; give width and height")
    tracks = [Track(id="v", name="Video", kind=TrackKind.VIDEO, clips=picture), *over_tracks]

    # Shots above the picture: one video track per track number, the lower ones first.
    if request.own_sound and own:
        tracks.append(Track(id="own", name="Original sound", kind=TrackKind.AUDIO, clips=own))
    tracks += [
        Track(id=f"over{track}own", name=f"Video {track + 1} sound", kind=TrackKind.AUDIO, clips=clips)
        for track, clips in sorted(over_sound.items()) if clips
    ]
    tracks += sound_tracks
    sequence = Sequence(id="timeline", name="Timeline", frame_rate=rate, width=width - width % 2, height=height - height % 2,
                        tracks=tracks, subtitles=subtitles)
    project = Project(id="timeline_project", name="Timeline", media_assets=[asset for _info, asset in assets.values()],
                      sequences=[sequence], active_sequence_id=sequence.id)
    project.validate()
    return project


def _frame(seconds: float, rate: FrameRate) -> int:
    return math.floor(seconds * rate.num / rate.den + 0.5)


def _srt_time(seconds: float) -> str:
    total = math.floor(seconds * 1000 + 0.5)
    minutes, remainder = divmod(total, 60_000)
    hours, minutes = divmod(minutes, 60)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _fields(data: Any, names: tuple[str, ...], path: str, optional: tuple[str, ...] = ()) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ProjectFormatError(f"{path}: expected an object, got {type(data).__name__}")
    missing = sorted(set(names) - set(data))
    unknown = sorted(set(data) - set(names) - set(optional))
    if missing:
        raise ProjectFormatError(f"{path}: missing required field(s): {', '.join(missing)}")
    if unknown:
        raise ProjectFormatError(f"{path}: unknown field(s): {', '.join(unknown)}")
    return data


def _rect(value: Any, path: str) -> ClipTransform:
    """Where a shot lies on the picture: fractions of its width and height, never outside it."""
    rect = ClipTransform.from_dict(value, path)
    for issue in rect.issues(path):
        raise ProjectFormatError(issue)
    return rect


def _list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise ProjectFormatError(f"{path}: expected a list, got {type(value).__name__}")
    return value


def _seconds(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ProjectFormatError(f"{path}: must be a non-negative number of seconds, got {value!r}")
    return float(value)


def _count(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProjectFormatError(f"{path}: must be a non-negative integer, got {value!r}")
    return value


def _flag(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise ProjectFormatError(f"{path}: expected true or false, got {value!r}")
    return value


def _path(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProjectFormatError(f"{path}: must be a file path")
    file = Path(value).expanduser()
    if not file.is_absolute():
        raise ProjectFormatError(f"{path}: must be an absolute path, got {value!r}")
    return str(file)
