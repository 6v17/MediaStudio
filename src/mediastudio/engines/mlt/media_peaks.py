"""Audio peak envelopes for timeline displays.

A caller that draws waveforms needs per-bucket peak levels of a media file's
audio.  Decoding audio is cheap compared to video, so this streams the file
through ffmpeg's PCM output and accumulates the maximum sample per bucket --
no MLT involved, no whole-file buffering.

The result is linear amplitude where 1.0 is full scale; a UI that wants a
normalized waveform can divide by the maximum bucket itself.
"""
from __future__ import annotations
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any


class MediaPeaksError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _duration_seconds(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise MediaPeaksError("ffprobe_unavailable", "ffprobe is required for audio peak extraction")
    completed = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=duration:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    if completed.returncode != 0:
        raise MediaPeaksError("probe_failed", f"ffprobe could not read {path}: {completed.stderr.strip()[:300]}")
    try:
        data: dict[str, Any] = json.loads(completed.stdout)
    except ValueError as exc:
        raise MediaPeaksError("probe_failed", f"ffprobe returned unparseable output for {path}") from exc
    streams = data.get("streams") or []
    if not streams:
        raise MediaPeaksError("no_audio", f"{path} has no audio stream")
    for entry in (*streams, data.get("format", {})):
        try:
            duration = float(entry.get("duration"))
        except (TypeError, ValueError):
            continue
        if duration > 0:
            return duration
    raise MediaPeaksError("no_duration", f"{path} has no usable audio duration")


def audio_peaks(
    path: str | os.PathLike[str],
    *,
    buckets: int = 1000,
    sample_rate: int = 8_000,
    ffmpeg: str | None = None,
    start: float = 0.0,
    end: float | None = None,
) -> list[float]:
    """Per-bucket peak amplitude (linear, 1.0 = full scale) of the first audio stream.

    ``buckets`` divides the span evenly: the whole file, or ``start`` to
    ``end`` seconds of it when those are given (a clip cut from a long file
    gets its own resolution).  The returned list has exactly ``buckets``
    entries, silent spans included as 0.0.  Decoding is mono at
    ``sample_rate`` -- enough for a waveform shape at a fraction of the data.
    """
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise MediaPeaksError("missing_file", f"{source} does not exist or is not a regular file")
    if isinstance(buckets, bool) or not isinstance(buckets, int) or buckets <= 0:
        raise ValueError(f"buckets must be a positive integer (got {buckets!r})")
    start = float(start)
    if not math.isfinite(start) or start < 0.0:
        raise ValueError(f"start must be 0 or more (got {start!r})")
    if end is None:
        duration = _duration_seconds(source) - start
        if duration <= 0.0:
            raise MediaPeaksError("no_duration", f"{source} has no usable audio after {start:g}s")
    else:
        end = float(end)
        if not math.isfinite(end) or end <= start:
            raise ValueError(f"end must be after start (got {end!r} after {start!r})")
        duration = end - start
    exe = ffmpeg or shutil.which("ffmpeg")
    if exe is None:
        raise MediaPeaksError("ffmpeg_unavailable", "ffmpeg is required for audio peak extraction")
    bucket_samples = max(1, math.ceil(duration * sample_rate / buckets))
    peaks = [0.0] * buckets
    command = [exe, "-v", "error"]
    if start > 0.0:
        command += ["-ss", f"{start:.6f}"]
    if end is not None:
        command += ["-t", f"{duration:.6f}"]
    command += [
        "-i", str(source),
        "-map", "a:0", "-vn", "-f", "s16le", "-ac", "1", "-ar", str(sample_rate), "-",
    ]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert process.stdout is not None
    absolute_max = float(1 << 15)
    try:
        sample_index = 0
        pending = b""                                   # an odd trailing byte carries over
        while True:
            chunk = pending + process.stdout.read(64 * 1024)
            if not chunk:
                break
            pending = chunk[len(chunk) - 1:] if len(chunk) % 2 else b""
            for offset in range(0, len(chunk) - len(pending), 2):
                sample = int.from_bytes(chunk[offset:offset + 2], "little", signed=True)
                bucket = min(sample_index // bucket_samples, buckets - 1)
                magnitude = abs(sample) / absolute_max
                if magnitude > peaks[bucket]:
                    peaks[bucket] = magnitude
                sample_index += 1
        _, stderr = process.communicate(timeout=30)
        if process.returncode != 0:
            raise MediaPeaksError(
                "decode_failed",
                f"ffmpeg could not decode audio from {source}: {stderr.decode('utf-8', 'replace').strip()[:300]}",
            )
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    return peaks
