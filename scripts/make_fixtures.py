#!/usr/bin/env python3
"""Regenerate the two deterministic synthetic clips used by Phase 0 demos/tests.

Both clips are 8 s, 30 fps H.264 MP4s with a burnt-in millisecond timestamp.
V1 is a dark 1280x720 spiral gradient; V2 is a bright 640x360 circular gradient
designed to make the picture-in-picture overlay easy to see and measure.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
FONT = "C\\:/Windows/Fonts/segoeuib.ttf"

FIXTURES = (
    (
        "v1_base.mp4",
        "gradients=s=1280x720:r=30:d=8:c0=0x071a2b:c1=0x0e3b5c:"
        "c2=0x16697a:c3=0x3d2c8d:n=4:speed=0.03:type=spiral:seed=42",
        "V1  BASE  |  %{pts\\:hms}",
        44,
        44,
        "h-th-40",
    ),
    (
        "v2_pip.mp4",
        "gradients=s=640x360:r=30:d=8:c0=0xff7b54:c1=0xffd166:"
        "c2=0x00c2d1:c3=0x7b2ff7:n=4:speed=0.075:type=circular:seed=7",
        "V2  PIP  |  %{pts\\:hms}",
        28,
        28,
        "h-th-24",
    ),
)


def main() -> int:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("ffmpeg was not found on PATH; install FFmpeg first.", file=sys.stderr)
        return 1
    if not Path(r"C:\Windows\Fonts\segoeuib.ttf").is_file():
        print("Required font C:\\Windows\\Fonts\\segoeuib.ttf was not found.", file=sys.stderr)
        return 1
    out_dir = ROOT / "samples"
    out_dir.mkdir(exist_ok=True)
    for filename, source, text, size, x, y in FIXTURES:
        video_filter = (
            f"drawtext=fontfile='{FONT}':text='{text}':fontcolor=white:"
            f"fontsize={size}:x={x}:y={y}:box=1:boxcolor=0x090d1a@0.62:boxborderw=14"
        )
        out = out_dir / filename
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                source,
                "-vf",
                video_filter,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "21",
                "-pix_fmt",
                "yuv420p",
                "-an",
                "-movflags",
                "+faststart",
                str(out),
            ],
            check=True,
        )
        print(f"generated {out} ({out.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

