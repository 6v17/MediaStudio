"""Shots whose frame rate is not the sequence's, and videos shot sideways.

Timelines cut shots from many sources.  This is the contract that lets them share one
sequence: assets declared on the sequence's frame grid.  Each clip here carries its own
frame number as a grey level and a tone that is on in its second 1..2, so both the
picture and the sound can be checked against time.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import shutil
import subprocess

import numpy as np
import pytest

from mediastudio.core.media_import import asset_on_grid, frames_on_grid, import_media
from mediastudio.core.project import Clip, FrameRate, Project, Sequence, Track, TrackKind
from mediastudio.engines.mlt import MltProjectCompiler
from mediastudio.engines.mlt.media_probe import length_on_grid, probe_media

GRID = FrameRate(30, 1)
# (name, rate numerator, rate denominator, frames, tone Hz)
RATES = [("25", 25, 1, 125, 300.0), ("29.97", 30000, 1001, 150, 400.0), ("60", 60, 1, 300, 500.0)]
SHOT, SOURCE_START = 60, 30          # each shot is source seconds 1..3, counted on the 30 fps grid


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True, capture_output=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory) -> dict[str, Path]:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")
    root = tmp_path_factory.mktemp("rates")
    made: dict[str, Path] = {}
    for name, num, den, frames, hz in RATES:
        duration = frames * den / num
        made[name] = root / f"rate_{num}_{den}.mp4"
        _ffmpeg(
            "-f", "lavfi", "-i", f"color=c=black:s=640x360:r={num}/{den}:d={duration:.6f}",
            "-f", "lavfi", "-i",
            f"aevalsrc='0.4*sin(2*PI*{hz:.0f}*t)*lt(mod(t-1\\,2)\\,1)':s=48000:d={duration:.6f}",
            "-vf", f"format=yuv420p,geq=lum='N*255/{frames - 1}':cb=128:cr=128",
            "-c:v", "libx264", "-preset", "veryfast", "-qp", "0", "-g", "12",
            "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-t", f"{duration:.6f}", str(made[name]),
        )
    # Top half red, bottom half blue, flagged as needing a quarter turn: upright it is red on the left.
    made["rotated"] = root / "rotated.mp4"
    rotated_base = root / "rotated-base.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "color=red:s=1920x1080:r=30:d=1",
        "-vf", "drawbox=x=0:y=540:w=1920:h=540:color=blue:t=fill,format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-g", "30", "-t", "1", str(rotated_base),
    )
    # Some ffmpeg builds drop -display_rotation when it is attached directly to
    # a lavfi input.  Put the Display Matrix on the encoded stream in a stream-copy
    # remux instead, which produces the same rotated MP4 that a camera would write.
    _ffmpeg("-display_rotation", "90", "-i", str(rotated_base), "-c", "copy", str(made["rotated"]))
    rotated_base.unlink()
    return made


def _shown_frame_number(raw: bytes, frames: int) -> float:
    """MLT expands limited range to full (RGB = 1.164 * (Y - 16)); undo that to read the level."""
    grey = float(np.frombuffer(raw, dtype=np.uint8).reshape(-1, 4)[:, 0].mean())
    return (grey / 1.164 + 16) / 255 * (frames - 1)


def _tone_db(samples: np.ndarray, hz: float) -> float:
    padded = np.pad(samples, (0, max(0, 4096 - len(samples))))
    window = np.hanning(len(padded))
    spectrum = np.abs(np.fft.rfft(padded * window))
    freqs = np.fft.rfftfreq(len(padded), 1 / 48000)
    peak = spectrum[int(np.argmin(np.abs(freqs - hz)))]
    return 20 * math.log10(2 * peak / window.sum() / 32768 + 1e-12)


def test_shots_of_other_frame_rates_sit_on_one_sequence(media: dict[str, Path], tmp_path: Path) -> None:
    assets: list = []
    video: list[Clip] = []
    audio: list[Clip] = []
    shots = []
    for number, (name, num, den, frames, hz) in enumerate(RATES):
        length = length_on_grid(media[name], GRID)
        # What MLT counts is the file's duration on the grid, rounded to the nearest frame.
        assert length == frames_on_grid(frames * den / num, GRID)
        asset = asset_on_grid(media[name], frame_rate=GRID, duration_frames=length, width=640, height=360, has_audio=True)
        assert asset.frame_rate == GRID and asset.duration_frames == length
        assets.append(asset)
        start = number * SHOT
        audio.append(Clip(id=f"s{number}", asset_id=asset.id, timeline_start=start, source_in=SOURCE_START, source_out=SOURCE_START + SHOT))
        video.append(Clip(id=f"v{number}", asset_id=asset.id, timeline_start=start, source_in=SOURCE_START, source_out=SOURCE_START + SHOT))
        shots.append((start, num / den, frames, hz))
    project = Project(id="p", name="mixed", media_assets=assets, active_sequence_id="s", sequences=[Sequence(
        id="s", name="mixed", frame_rate=GRID, width=640, height=360, audio_sample_rate=48_000,
        tracks=[Track(id="v", name="V", kind=TrackKind.VIDEO, clips=video),
                Track(id="a", name="A", kind=TrackKind.AUDIO, clips=audio)],
    )])
    assert project.issues() == []
    session = MltProjectCompiler(preview_width=160).compile(project)
    try:
        assert session.info.total_frames == 3 * SHOT
        for start, native_fps, frames, _hz in shots:
            for offset in (0, 15, 30, 45, SHOT - 1):
                shown = _shown_frame_number(session.render(start + offset, 160, 90).rgba, frames)
                expected = (SOURCE_START + offset) / 30 * native_fps
                # The right moment to within a source frame.
                assert abs(shown - expected) <= max(1.0, native_fps / 30), (start, offset, shown, expected)
        session.seek(0)
        packets = [session.read_next(width=16, height=9, image=False) for _ in range(3 * SHOT)]
        for (start, _fps, _frames, hz), name in zip(shots, ("25", "29.97", "60")):
            levels = [_tone_db(np.frombuffer(p.pcm, dtype="<i2").reshape(-1, 2).mean(axis=1), hz) for p in packets[start:start + SHOT]]
            # Source second 1..2 is the first second of the shot; after that the shot is silent.
            assert min(levels[:30]) > -40 and max(levels[30:]) < -60, (name, levels[:3], levels[30:33])
        exported = tmp_path / "mixed.mp4"
        assert session.export(exported) == 0
    finally:
        session.close()
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required")
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
         "stream=r_frame_rate,nb_read_frames", "-of", "json", str(exported)], capture_output=True, check=True).stdout)
    [stream] = probe["streams"]
    assert (stream["r_frame_rate"], stream["nb_read_frames"]) == ("30/1", "180")


def test_a_sideways_video_is_probed_and_shown_upright(media: dict[str, Path], tmp_path: Path) -> None:
    path = media["rotated"]
    probe = probe_media(path)
    assert probe.supported and probe.rotation == 90
    assert (probe.width, probe.height, probe.frame_rate, probe.duration_frames) == (1080, 1920, FrameRate(30, 1), 30)
    assert probe.to_dict()["rotation"] == 90
    blank = Project(id="p", name="rot", media_assets=[], active_sequence_id="blank", sequences=[
        Sequence(id="blank", name="blank", frame_rate=GRID, width=1920, height=1080, tracks=[])])
    report = import_media(blank, [path], probe_media, base_dir=tmp_path)
    [item] = report.items
    assert item.ok, item.message
    asset = report.project.media_assets[0]
    assert (asset.width, asset.height) == (1080, 1920)
    for label, size, red_at, blue_at, dark_edges in (
        ("portrait", (1080, 1920), 0.25, 0.75, False),
        ("landscape", (1920, 1080), 0.40, 0.60, True),     # fitted into the wide frame with black bars
    ):
        sequence = Sequence(
            id=f"s_{label}", name=label, frame_rate=GRID, width=size[0], height=size[1],
            tracks=[Track(id="v", name="V", kind=TrackKind.VIDEO,
                          clips=[Clip(id="cv", asset_id=asset.id, timeline_start=0, source_in=0, source_out=30)])])
        session = MltProjectCompiler(preview_width=320).compile(
            Project(id="p", name=label, media_assets=[asset], sequences=[sequence], active_sequence_id=sequence.id))
        try:
            packet = session.render(10, size[0] // 10, size[1] // 10)
        finally:
            session.close()
        image = np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4)[:, :, :3]
        middle = image[image.shape[0] // 2].astype(int)
        red, blue = middle[int(packet.width * red_at)], middle[int(packet.width * blue_at)]
        assert red[0] > 180 and red[2] < 80, (label, red)        # was the top half
        assert blue[2] > 180 and blue[0] < 80, (label, blue)     # was the bottom half
        if dark_edges:
            assert max(middle[int(packet.width * 0.1)].max(), middle[int(packet.width * 0.9)].max()) < 24, label
