"""Still images become short CFR MP4s cached on disk, then flow through the
proven video pipeline.

MLT's avformat producer can decode a still, but holding it across frames goes
through two different pixel-conversion paths (the fresh decode and the
end-of-file held frame come out with visibly different values, and the first
frame of every clip flickers).  ffmpeg's ``-loop 1`` turns the image into a
real CFR video instead: every frame decodes identically, alpha composes like
any other video, and the compiler's shared-decoder machinery applies unchanged.

The derivative is keyed on the source path, size/mtime, frame rate, duration
and a recipe version, so editing or replacing the image re-renders it and
everything else is a cache hit.
"""
from __future__ import annotations
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any


class StillVideoError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def still_cache_dir(base_dir: str | os.PathLike[str] | None) -> Path:
    """Where still derivatives live: ``<base_dir>/.mediastudio-cache/stills``."""
    root = Path(base_dir) if base_dir is not None else Path.cwd()
    return Path(root).resolve() / ".mediastudio-cache" / "stills"


def still_video_path(asset: Any, cache_dir: Path) -> Path:
    source = Path(asset.path).expanduser().resolve()
    try:
        stat = source.stat()
        stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        stamp = "missing"
    key = sha256(
        f"{os.path.normcase(str(source))}|{stamp}|"
        f"{asset.frame_rate.num}/{asset.frame_rate.den}|{asset.duration_frames}|loop1-v1".encode("utf-8")
    ).hexdigest()[:40]
    return Path(cache_dir) / f"{key}.mp4"


def ensure_still_video(asset: Any, cache_dir: Path, *, ffmpeg: str | None = None) -> Path:
    """Return the cached CFR video for an image asset, transcoding on first use."""
    final = still_video_path(asset, cache_dir)
    if final.is_file() and final.stat().st_size > 0:
        return final
    source = Path(asset.path).expanduser().resolve()
    if not source.is_file():
        raise StillVideoError("missing_file", f"image file is missing: {source}")
    exe = ffmpeg or shutil.which("ffmpeg")
    if not exe:
        raise StillVideoError(
            "ffmpeg_unavailable",
            "ffmpeg is required to turn still images into cached videos; install FFmpeg or drop the image clips",
        )
    rate = asset.frame_rate
    cache_dir.mkdir(parents=True, exist_ok=True)
    temp = final.with_name(f".{final.stem}.{os.getpid()}.{threading.get_ident():x}.partial.mp4")
    command = [
        exe, "-y", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-framerate", f"{rate.num}/{rate.den}", "-i", str(source),
        "-frames:v", str(asset.duration_frames),
        "-pix_fmt", "yuv420p", "-an", str(temp),
    ]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        if completed.returncode != 0 or not temp.is_file() or temp.stat().st_size == 0:
            raise StillVideoError("still_video_failed", f"ffmpeg could not turn {source} into a video: {completed.stderr.strip()[:400]}")
        os.replace(temp, final)
        return final
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
