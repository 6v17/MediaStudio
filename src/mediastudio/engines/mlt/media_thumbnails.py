"""Phase 1.7.3 FFmpeg representative-frame thumbnails with stable disk cache."""
from __future__ import annotations
import base64
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any


class ThumbnailError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def thumbnail_cache_dir(project_path: str | os.PathLike[str] | None) -> Path:
    if project_path is None:
        return Path(os.environ.get("TEMP", ".")) / "mediastudio-thumbnails"
    return Path(project_path).resolve().parent / ".mediastudio-cache" / "thumbnails"


def thumbnail_cache_key(asset: Any) -> str:
    source = Path(asset.path).expanduser().resolve()
    try:
        stat = source.stat()
        stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        stamp = "missing"
    return sha256(f"{os.path.normcase(str(source))}|{stamp}|320x180-v1".encode("utf-8")).hexdigest()[:40]


def thumbnail_path(asset: Any, cache_dir: Path) -> Path:
    return Path(cache_dir) / f"{thumbnail_cache_key(asset)}.jpg"


def generate_thumbnail(asset: Any, cache_dir: Path, *, ffmpeg: str | None = None) -> Path:
    """Extract one representative frame; cached file returns immediately."""
    final = thumbnail_path(asset, cache_dir)
    if final.is_file() and final.stat().st_size > 0:
        return final
    source = Path(asset.path).expanduser().resolve()
    if not source.is_file():
        raise ThumbnailError("missing_file", f"media file is missing: {source}")
    exe = ffmpeg or shutil.which("ffmpeg")
    if not exe:
        raise ThumbnailError("ffmpeg_unavailable", "ffmpeg is required for thumbnail generation")
    cache_dir.mkdir(parents=True, exist_ok=True)
    seconds = 0.0
    if getattr(asset, "duration_frames", 0) > 0 and asset.frame_rate.num > 0:
        seconds = min(1.0, max(0.0, float(asset.duration_frames) / asset.frame_rate.fps * 0.25))
    temp = final.with_name(f".{final.stem}.{os.getpid()}.tmp.jpg")
    command = [
        exe, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{seconds:.3f}", "-i", str(source),
        "-frames:v", "1", "-vf", "scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2:color=0x0b1421",
        "-q:v", "4", str(temp),
    ]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if completed.returncode != 0 or not temp.is_file() or temp.stat().st_size == 0:
            raise ThumbnailError("thumbnail_failed", f"ffmpeg failed for {source}: {completed.stderr.strip()[:400]}")
        os.replace(temp, final)
        return final
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass


def thumbnail_data_url(image_path: Path) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(Path(image_path).read_bytes()).decode("ascii")
