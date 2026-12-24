"""Still images as first-class media: probe, import, compile, frames, export."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import shutil
import struct
import subprocess
import zlib

import numpy as np
import pytest

from mediastudio.core.media_import import import_media
from mediastudio.core.project import Clip, Project, Track, TrackKind
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.engines.mlt.media_probe import probe_media


def _png(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> None:
    """Write a solid-colour PNG with the stdlib only."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    scanline = b"\x00" + bytes(rgb) * width
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(scanline * height))
        + chunk(b"IEND", b"")
    )


def _center_rgb(packet) -> tuple[float, float, float]:
    assert packet.rgba is not None
    image = np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4)
    h, w = image.shape[:2]
    r, g, b = image[int(h * 0.35) : int(h * 0.65), int(w * 0.40) : int(w * 0.60), :3].mean(axis=(0, 1))
    return float(r), float(g), float(b)


def _project_with_stills(phase12_project: Project, red: Path, blue: Path) -> Project:
    """One video track only: the demo's first clip, then a red still, then a blue still."""
    sequence = phase12_project.sequences[0]
    video_track = next(track for track in sequence.tracks if track.kind is TrackKind.VIDEO)
    base_video = video_track.clips[0]
    clips = [
        replace(base_video, timeline_start=0, source_in=0, source_out=60, id="clip-video"),
        Clip(id="clip-red", asset_id="asset-red", timeline_start=60, source_in=0, source_out=60, name="red"),
        Clip(id="clip-blue", asset_id="asset-blue", timeline_start=120, source_in=0, source_out=40, name="blue"),
    ]
    assets = list(phase12_project.media_assets) + [
        replace(phase12_project.media_assets[0], id="asset-red", path=str(red), name="red",
                duration_frames=150, width=64, height=36, has_audio=False, kind="image"),
        replace(phase12_project.media_assets[0], id="asset-blue", path=str(blue), name="blue",
                duration_frames=150, width=64, height=36, has_audio=False, kind="image"),
    ]
    return replace(
        phase12_project,
        media_assets=assets,
        sequences=[replace(sequence, tracks=[replace(video_track, clips=clips)], transitions=[])],
        active_sequence_id=sequence.id,
    )


def test_probe_and_import_accept_still_images(phase12_project: Project, tmp_path: Path) -> None:
    red = tmp_path / "red.png"
    _png(red, 64, 36, (220, 10, 20))
    probe = probe_media(red)
    assert probe.supported and probe.kind == "image"
    assert (probe.width, probe.height) == (64, 36) and probe.has_audio is False

    report = import_media(phase12_project, [red], probe_media)
    [item] = report.imported
    asset = next(a for a in report.project.media_assets if a.id == item.asset_id)
    assert asset.kind == "image" and asset.duration_frames == 150 and asset.has_audio is False
    assert asset.frame_rate == phase12_project.settings.frame_rate

    # Shorter default still, and the JSON round-trip keeps the kind.
    report = import_media(phase12_project, [red], probe_media, image_duration_frames=42)
    [item] = report.imported
    asset = next(a for a in report.project.media_assets if a.id == item.asset_id)
    assert asset.duration_frames == 42
    revived = Project.from_dict(json.loads(json.dumps(report.project.to_dict())))
    assert revived.media_assets[-1].kind == "image"

    with pytest.raises(ValueError, match="image_duration_frames"):
        import_media(phase12_project, [red], probe_media, image_duration_frames=0)


def test_image_model_rules(phase12_project: Project) -> None:
    base = phase12_project.media_assets[0]
    image = replace(base, id="asset-image", kind="image", has_audio=False, duration_frames=30)
    project = replace(phase12_project, media_assets=[*phase12_project.media_assets, image])
    project.validate()
    with pytest.raises(Exception, match="image assets must set has_audio=false"):
        replace(phase12_project, media_assets=[replace(image, has_audio=True)]).validate()
    with pytest.raises(Exception, match="'video', 'audio' or 'image'"):
        replace(phase12_project, media_assets=[replace(image, kind="gif")]).validate()


def test_compiled_stills_render_their_picture_through_the_timeline(phase12_project: Project, tmp_path: Path) -> None:
    red, blue = tmp_path / "red.png", tmp_path / "blue.png"
    _png(red, 64, 36, (220, 10, 20))
    _png(blue, 64, 36, (15, 20, 230))
    session = MltProjectCompiler(preview_width=320, still_cache_dir=tmp_path / "still-cache").compile(
        _project_with_stills(phase12_project, red, blue)
    )
    try:
        assert session.info.total_frames == 160
        # Inside the stills the picture holds for every frame of the clip.
        for position, want in ((60, "red"), (90, "red"), (119, "red"), (120, "blue"), (150, "blue"), (159, "blue")):
            r, g, b = _center_rgb(session.render(position, 320, 180))
            if want == "red":
                assert r > 150 and g < 80 and b < 80, (position, r, g, b)
            else:
                assert b > 150 and r < 80 and g < 80, (position, r, g, b)
        # Sequential reads across a still decode fine (the still repeats its frame).
        session.seek(55)
        packets = [session.read_next(width=320, height=180, audio=False) for _ in range(20)]
        assert [p.position for p in packets] == list(range(55, 75))
        assert all(p.rgba is not None and p.rgba == packets[5].rgba for p in packets[5:15])
    finally:
        session.close()


def test_still_project_exports_with_the_assigned_duration(phase12_project: Project, tmp_path: Path) -> None:
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required")
    red, blue = tmp_path / "red.png", tmp_path / "blue.png"
    _png(red, 64, 36, (220, 10, 20))
    _png(blue, 64, 36, (15, 20, 230))
    session = MltProjectCompiler(preview_width=320, still_cache_dir=tmp_path / "still-cache").compile(
        _project_with_stills(phase12_project, red, blue)
    )
    out = tmp_path / "stills.mp4"
    try:
        assert session.export(out) == 0
    finally:
        session.close()
    probe = subprocess.run(
        [shutil.which("ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(out)],
        capture_output=True, check=True, text=True,
    ).stdout.strip()
    assert float(probe) == pytest.approx(160 / 30, abs=0.1)
