"""Real metadata probe for Phase 1.7.1: ffprobe classifies streams, MLT verifies
the native frame grid used by the canonical compiler."""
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
from .pcm_ffprobe_contract import FFProbeLaunch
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


def probe_media(path: str | Path, *, layout: RuntimeLayout | None = None,
                ffprobe_launch: FFProbeLaunch | None = None) -> MediaProbe:
    file = Path(path).expanduser().resolve()
    if not file.is_file():
        raise MediaProbeError("missing_file", f"{file} does not exist")
    if ffprobe_launch is not None and not isinstance(ffprobe_launch, FFProbeLaunch):
        raise TypeError("ffprobe_launch must be an explicit FFProbeLaunch")
    try:
        if ffprobe_launch is None:
            ffprobe = shutil.which("ffprobe")
            if ffprobe is None:
                raise MediaProbeError("ffprobe_unavailable", "ffprobe is required for Phase 1.7.1 metadata probing")
            completed = subprocess.run(
                [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(file)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=30,
            )
        else:
            completed = ffprobe_launch.run(file, timeout=30, check=True)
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
        return MediaProbe(**base, supported=False, reason="Still images need future duration/kind semantics; v1 accepts CFR video assets only")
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
    base.update(variable_frame_rate=variable)
    if rotation:
        return MediaProbe(**base, supported=False, reason=f"non-zero rotation metadata ({rotation}) is not modelled in MediaAsset v1")
    if variable:
        return MediaProbe(**base, supported=False, frame_rate=FrameRate(nominal.numerator, nominal.denominator) if nominal else None, reason="variable frame rate detected: avg_frame_rate != r_frame_rate; v1 requires CFR")
    if nominal is None or width is None or height is None or width <= 0 or height <= 0:
        return MediaProbe(**base, supported=False, reason="video stream has no usable CFR frame rate/dimensions")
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
