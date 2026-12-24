"""Standalone consumer smoke test: Project JSON -> compile -> frames -> export.

Deliberately uses only the embeddable surface (no Qt, no threads of its own
beyond what the engine already owns): load a project document, compile it,
pull a few picture-and-sound frames in playback order, then write the mixed
audio and an MP4.  Run from the repo root:

    .venv/Scripts/python.exe scripts/consumer_demo.py
    .venv/Scripts/python.exe scripts/consumer_demo.py --out-dir D:/tmp/consumer
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from mediastudio.core.export_settings import ExportSettings
from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import MltProjectCompiler


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=REPO_ROOT / "samples" / "phase12" / "phase12_demo.project.json")
    parser.add_argument("--base-dir", type=Path, default=REPO_ROOT / "samples" / "phase12")
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args()

    out_dir = args.out_dir or Path(tempfile.mkdtemp(prefix="mediastudio-consumer-"))
    out_dir.mkdir(parents=True, exist_ok=True)

    project = Project.load(args.project)
    session = MltProjectCompiler(preview_width=960).compile(project, base_dir=args.base_dir)
    try:
        info = session.info
        print(f"compiled: sequence={info.sequence_id!r} {info.width}x{info.height} "
              f"{info.fps_num}/{info.fps_den} fps, {info.total_frames} frames, "
              f"{info.decoders_opened} decoders, subtitles={info.has_subtitles}")

        session.seek(0)
        packets = []
        for _ in range(10):                     # picture and sound of one instant, in order
            packet = session.read_next(audio=True)
            packets.append(packet)
        assert all(p.rgba is not None and p.pcm is not None for p in packets), "frames must carry picture and sound"
        assert [p.position for p in packets] == list(range(10)), "read_next must advance one frame at a time"
        print(f"read_next: 10 frames, {packets[0].width}x{packets[0].height} rgba + "
              f"{packets[0].samples} samples/frame @ {packets[0].sample_rate} Hz")

        sound_only = session.read_next(image=False, audio=True)
        assert sound_only.rgba is None and sound_only.pcm is not None, "sound-only reads must not decode picture"
        print(f"sound-only read: rgba=None, {sound_only.samples} samples")

        wav_path = out_dir / "mix.wav"
        session.export_audio_wav(wav_path)
        print(f"mixed audio -> {wav_path} ({wav_path.stat().st_size} bytes)")

        mp4_path = out_dir / "out.mp4"
        session.export(mp4_path, ExportSettings(video_codec="libx264", height=540))
        print(f"exported -> {mp4_path} ({mp4_path.stat().st_size} bytes)")
    finally:
        session.close()
    print(f"OK; artifacts in {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
