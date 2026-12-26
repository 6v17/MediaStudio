"""Real metadata probe: ffprobe classifies streams, MLT verifies the native frame
grid used by the compiler."""
from __future__ import annotations
from fractions import Fraction
import json
import math
from pathlib import Path
import shutil
import subprocess
from typing import Any
from ...core.media_import import MediaProbe, MediaProbeError
from ...core.project import FrameRate
from .runtime import RuntimeLayout, initialize_mlt

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff", ".avif"}


def _ratio(value: Any) -> Fraction | None:
    if not isinstance(value, str) or "/" not in value:
        return None
    top, bottom = value.split("/", 1)
    try:
        a, b = int(top), int(bottom)
    except ValueError:
        return None
    return Fraction(a, b) if a > 0 and b > 0 else None


def _number(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def probe_media(path: str | Path, *, layout: RuntimeLayout | None = None) -> MediaProbe:
    file = Path(path).expanduser().resolve()
    if not file.is_file():
        raise MediaProbeError("missing_file", f"{file} does not exist")
    try:
        ffprobe = shutil.which("ffprobe")
        if ffprobe is None:
            raise MediaProbeError("ffprobe_unavailable", "ffprobe is required for metadata probing")
        completed = subprocess.run(
            [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(file)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=30,
        )
        data = json.loads(completed.stdout)
    except MediaProbeError:
        raise
    except Exception as exc:
        raise MediaProbeError("probe_failed", f"ffprobe could not read {file}: {exc}") from exc
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video_streams = [s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    video = video_streams[0] if video_streams else None
    audio = audio_streams[0] if audio_streams else None
    has_video, has_audio = video is not None, audio is not None
    format_name = str(fmt.get("format_name") or "") or None
    duration_text = fmt.get("duration") or (video or {}).get("duration") or (audio or {}).get("duration")
    try:
        duration_seconds = Fraction(str(duration_text)) if duration_text is not None else None
    except (ValueError, ZeroDivisionError):
        duration_seconds = None
    audio_sample_rate = _number((audio or {}).get("sample_rate"))
    audio_channels = _number((audio or {}).get("channels"))
    audio_codec = (audio or {}).get("codec_name")
    video_codec = (video or {}).get("codec_name")
    width, height = (_number(video.get("width")), _number(video.get("height"))) if video else (None, None)
    image = file.suffix.lower() in IMAGE_EXTENSIONS or any(part in (format_name or "") for part in ("image2", "_pipe"))
    kind = "image" if image else "video" if has_video else "audio" if has_audio else "unknown"
    base = dict(
        path=str(file), kind=kind, duration_seconds=duration_seconds,
        has_video=has_video, has_audio=has_audio, video_codec=video_codec, audio_codec=audio_codec,
        audio_sample_rate=audio_sample_rate, audio_channels=audio_channels, format_name=format_name,
        width=width, height=height,
    )
    if kind == "audio":
        if duration_seconds is None or duration_seconds <= 0:
            return MediaProbe(**base, supported=False, reason="audio stream has no usable duration")
        return MediaProbe(**base, supported=True)
    if kind == "image":
        if width is None or height is None or width <= 0 or height <= 0:
            return MediaProbe(**base, supported=False, reason="image stream has no usable dimensions")
        rotation = 0
        for side in video.get("side_data_list", []):
            if "rotation" in side:
                try:
                    rotation = int(side["rotation"])
                except (TypeError, ValueError):
                    pass
        if rotation in (90, 270):
            # The still-video derivative is transcoded upright, so the asset keeps
            # the turned size, like rotated video assets.
            width, height = height, width
        base.update(rotation=rotation, width=width, height=height)
        # A still has no length or rate of its own; verify only that the pinned
        # runtime can open it as a picture. Duration is assigned at import.
        try:
            mlt, _ = initialize_mlt(layout)
            profile = mlt.Profile()
            profile.set_width(width)
            profile.set_height(height)
            profile.set_frame_rate(1, 1)
            producer = mlt.Producer(profile, str(file))
            if not producer.is_valid():
                raise RuntimeError("MLT producer is invalid")
        except Exception as exc:
            raise MediaProbeError("mlt_probe_failed", f"MLT could not open image {file}: {exc}") from exc
        return MediaProbe(**base, supported=True)
    if kind != "video" or video is None:
        return MediaProbe(**base, supported=False, reason="no decodable video or audio stream")
    nominal = _ratio(video.get("r_frame_rate"))
    average = _ratio(video.get("avg_frame_rate"))
    variable = bool(nominal and average and nominal != average)
    rotation = 0
    for side in video.get("side_data_list", []):
        if "rotation" in side:
            try:
                rotation = int(side["rotation"])
            except (TypeError, ValueError):
                pass
    if rotation in (90, 270):
        # MLT turns the picture upright, so what every player shows is the turned size.
        width, height = height, width
    base.update(variable_frame_rate=variable, rotation=rotation, width=width, height=height)
    # A variable rate is flagged, not refused: most files that look variable are a constant
    # rate with a few frames missing. MLT places frames by their timestamps, so such a file
    # plays with the picture after a missing frame a frame early and nothing else out of place
    # (measured, docs/engine.md section 9). Cutting on a converted copy is still the tidier
    # thing to do; whether to suggest one is the editor's call.
    if nominal is None or width is None or height is None or width <= 0 or height <= 0:
        return MediaProbe(**base, supported=False, reason="video stream has no usable frame rate/dimensions")
    rate = FrameRate(nominal.numerator, nominal.denominator)
    # Verify with the exact MLT native profile the compiler will also use.
    try:
        mlt, _ = initialize_mlt(layout)
        profile = mlt.Profile()
        profile.set_width(width)
        profile.set_height(height)
        profile.set_frame_rate(rate.num, rate.den)
        profile.set_progressive(1)
        profile.set_sample_aspect(1, 1)
        divisor = math.gcd(width, height)
        profile.set_display_aspect(width // divisor, height // divisor)
        producer = mlt.Producer(profile, str(file))
        if not producer.is_valid():
            raise RuntimeError("MLT producer is invalid")
        producer.probe()
        length = int(producer.get_length())
        if length <= 0 or length > 100_000_000:
            raise RuntimeError(f"implausible native length {length}")
    except Exception as exc:
        raise MediaProbeError("mlt_probe_failed", f"MLT could not verify native frame grid for {file}: {exc}") from exc
    return MediaProbe(**base, supported=True, frame_rate=rate, duration_frames=length)


def length_on_grid(path: str | Path, frame_rate: FrameRate, *, layout: RuntimeLayout | None = None) -> int:
    """How many frames MLT counts for a file on a frame grid, as the compiler will see it.

    The file may have any constant frame rate: MLT converts it when it renders.  This
    is the authoritative length for an asset declared on a sequence's grid, where the
    compiler insists on an exact match.  Nothing is decoded here, and MLT closes a
    seekable file again once it has read its header, so the file is not left open.
    """
    file = Path(path).expanduser().resolve()
    mlt, _repository = initialize_mlt(layout)
    profile = mlt.Profile()
    profile.set_frame_rate(frame_rate.num, frame_rate.den)
    producer = mlt.Producer(profile, str(file))
    if not producer.is_valid():
        raise MediaProbeError("mlt_probe_failed", f"MLT could not open {file}")
    try:
        return int(producer.get_length())
    finally:
        producer = None          # the decoder is released on every exit, an exception included
