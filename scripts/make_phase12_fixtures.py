#!/usr/bin/env python3
"""Generate small A/V fixtures for Phase 1.2 multi-track and audio-mix tests.

Each clip is an 8 s CFR 30 fps H.264 MP4 with an AAC stereo sine track:
  a1_blue_440.mp4  : opaque blue   + 440 Hz tone
  a2_green_660.mp4 : opaque green  + 660 Hz tone
The tones are low-amplitude so a simple sum of two tracks can be checked for
FFT peaks without clipping. They are synthetic and contain no third-party media.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "samples" / "phase12"

FIXTURES = (
    ("a1_blue_440.mp4", "0x1f6feb", 440),
    ("a2_green_660.mp4", "0x2ea043", 660),
)


def main() -> int:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("ffmpeg was not found on PATH.", file=sys.stderr)
        return 1
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for filename, color, frequency in FIXTURES:
        out = OUT_DIR / filename
        video_source = f"color=c={color}:s=320x180:r=30:d=8"
        audio_source = f"sine=frequency={frequency}:sample_rate=48000:duration=8"
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", video_source,
                "-f", "lavfi", "-i", audio_source,
                "-filter_complex", "[1:a]volume=0.25,pan=stereo|c0=c0|c1=c0[a]",
                "-map", "0:v", "-map", "[a]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                "-shortest", "-movflags", "+faststart", str(out),
            ],
            check=True,
        )
        print(f"generated {out.relative_to(ROOT)} ({out.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
