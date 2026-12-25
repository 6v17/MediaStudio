"""Child process that tests exactly one video encoder.

Hardware encoders do not fail politely on the pinned MLT runtime: an encoder
that is not installed takes the whole process down.  So the probe runs in this
separate process -- the parent watches the exit, and a crash simply means
"not available".  Parents must never import this module; they run it::

    python -m mediastudio.encode_probe --encoder h264_nvenc --output probe.mp4

Exit code 0 with a non-empty MP4 means the encoder produced pictures.
"""
from __future__ import annotations
import argparse
from pathlib import Path
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--encoder", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--frames", type=int, default=30)
    args = parser.parse_args(argv)

    from .engines.mlt.runtime import initialize_mlt

    mlt, _repository = initialize_mlt()
    profile = mlt.Profile()
    profile.set_width(320)
    profile.set_height(180)
    profile.set_frame_rate(30, 1)
    profile.set_progressive(1)
    profile.set_sample_aspect(1, 1)
    producer = mlt.Producer(profile, "color", "#336699")
    if not producer.is_valid():
        print("color producer is invalid", file=sys.stderr)
        return 2
    playlist = mlt.Playlist(profile)
    if playlist.append(producer, 0, args.frames - 1) != 0:
        print("could not build the probe playlist", file=sys.stderr)
        return 2
    out = Path(args.output)
    consumer = mlt.Consumer(profile, "avformat")
    if not consumer.is_valid():
        print("avformat consumer is unavailable", file=sys.stderr)
        return 2
    for key, value in {
        "target": str(out), "format": "mp4", "vcodec": args.encoder,
        "pix_fmt": "yuv420p", "an": "1", "real_time": "-1",
    }.items():
        if consumer.set(key, value) != 0:
            print(f"consumer rejected {key}={value}", file=sys.stderr)
            return 2
    if consumer.connect(playlist) != 0:
        print("consumer could not connect", file=sys.stderr)
        return 2
    code = int(consumer.run())
    consumer.stop()
    consumer = None
    if code != 0 or not out.is_file() or out.stat().st_size <= 0:
        print(f"encoder {args.encoder!r} did not produce a file", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
