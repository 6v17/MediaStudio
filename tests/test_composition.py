from __future__ import annotations

import json
from pathlib import Path
import random
import shutil
import subprocess

import numpy as np
import pytest

from mediastudio.core.project import OverlaySettings, ProjectModel
from mediastudio.engines.mlt.adapter import (
    MediaLoadError,
    MltCompositionSession,
)


def rgba(packet):
    return np.frombuffer(packet.rgba, dtype=np.uint8).reshape(
        packet.height, packet.width, 4
    )


def region_metrics(w: int = 960, h: int = 540):
    """Interior PIP and outside masks for the default 63%/10%/32%/32% layout."""

    x0, y0 = round(0.63 * w), round(0.10 * h)
    x1, y1 = round(0.95 * w), round(0.42 * h)
    inside = np.zeros((h, w), dtype=bool)
    inside[y0 + 8 : y1 - 8, x0 + 8 : x1 - 8] = True
    outside = np.ones((h, w), dtype=bool)
    outside[max(0, y0 - 4) : y1 + 4, max(0, x0 - 4) : x1 + 4] = False
    # V1's encoded text sits on a sharp chroma boundary. Its RGBA upsampling
    # differs by a few levels between one- and two-track graphs, so keep that
    # unrelated label out of the "outside is untouched" pixel assertion.
    outside[445:, :] = False
    return inside, outside


def mean_abs_rgb(a: np.ndarray, b: np.ndarray, mask: np.ndarray | None = None) -> float:
    delta = np.abs(a[..., :3].astype(np.int16) - b[..., :3].astype(np.int16)).mean(axis=2)
    return float(delta[mask].mean() if mask is not None else delta.mean())


@pytest.fixture
def full_session(project: ProjectModel):
    session = MltCompositionSession(project)
    yield session
    session.close()


@pytest.fixture
def base_session(project: ProjectModel):
    session = MltCompositionSession(ProjectModel(primary=project.primary))
    yield session
    session.close()


def test_mlt_reports_media_metadata(full_session: MltCompositionSession) -> None:
    info = full_session.info
    assert info.primary.width == 1280 and info.primary.height == 720
    assert info.primary.fps_num == 30 and info.primary.fps_den == 1
    assert info.primary.length_frames == 240 and info.primary.duration_ms == 8000
    assert info.primary.codec == "h264" and info.primary.service == "avformat"
    assert info.overlay is not None
    assert info.overlay.width == 640 and info.overlay.height == 360
    assert info.overlay.length_frames == 240 and info.overlay.duration_ms == 8000
    assert info.width == 1280 and info.height == 720
    assert info.fps == pytest.approx(30.0)
    assert info.total_frames == 240 and info.duration_ms == 8000
    assert (info.preview_width, info.preview_height) == (960, 540)
    assert info.runtime_version == "7.43.0"
    assert info.binding_version == "7.42.0"


def test_single_video_renders_moving_opaque_rgba(base_session: MltCompositionSession) -> None:
    info = base_session.info
    assert info.overlay is None
    first = base_session.render(0)
    later = base_session.render(30)
    a, b = rgba(first), rgba(later)
    assert a.shape == (540, 960, 4)
    assert len(first.rgba) == 960 * 540 * 4
    assert np.unique(a[..., 3]).tolist() == [255]
    assert mean_abs_rgb(a, b) > 2.0


def test_two_tracks_are_composited_and_outside_pip_matches_v1(
    full_session: MltCompositionSession, base_session: MltCompositionSession
) -> None:
    composed = rgba(full_session.render(60))
    base = rgba(base_session.render(60))
    inside, outside = region_metrics()
    inside_delta = mean_abs_rgb(composed, base, inside)
    outside_delta = mean_abs_rgb(composed, base, outside)
    assert inside_delta > 55.0, "V2 should visibly replace the V1 pixels in the PIP rectangle"
    assert outside_delta < 0.2, "outside the PIP, composition should match the V1-only render"
    outside_abs = np.abs(composed[..., :3].astype(np.int16) - base[..., :3].astype(np.int16))
    assert int(outside_abs[outside].max()) <= 4
    assert np.unique(composed[..., 3]).tolist() == [255]


def test_both_layers_advance_together(full_session: MltCompositionSession) -> None:
    inside, outside = region_metrics()
    f0 = rgba(full_session.render(0))
    f30 = rgba(full_session.render(30))
    f60 = rgba(full_session.render(60))
    v1_motion = mean_abs_rgb(f60, f30, outside)
    v2_motion = mean_abs_rgb(f60, f30, inside)
    assert v1_motion > 2.0, "the V1 background is not static"
    assert v2_motion > 20.0, "the V2 PIP content is not static"
    assert not np.array_equal(f30, f60) and not np.array_equal(f0, f30)
    # Both fixtures burn the same frame timestamp into the picture. At frame
    # 60 both must read 00:00:02.000; the reader/report captures that evidence.
    assert full_session.render(60).position == 60
    assert full_session.render(60).time_ms == 2000


def test_overlay_opacity_and_geometry_are_mutable_at_runtime(
    full_session: MltCompositionSession, base_session: MltCompositionSession
) -> None:
    inside, _ = region_metrics()
    base = rgba(base_session.render(60))
    differences = {}
    for opacity in (1.0, 0.86, 0.4, 0.0):
        full_session.update_overlay(OverlaySettings(opacity=opacity))
        differences[opacity] = mean_abs_rgb(rgba(full_session.render(60)), base, inside)
    assert differences[1.0] > differences[0.86] > differences[0.4] > differences[0.0]
    assert differences[1.0] > 80.0
    assert differences[0.4] > 20.0
    assert differences[0.0] < 0.2

    moved = OverlaySettings(x=0.12, y=0.56, width=0.26, height=0.26, opacity=0.8)
    full_session.update_overlay(moved)
    frame = rgba(full_session.render(60))
    w, h = 960, 540
    new_mask = np.zeros((h, w), dtype=bool)
    new_mask[round(0.56 * h) + 8 : round(0.82 * h) - 8, round(0.12 * w) + 8 : round(0.38 * w) - 8] = True
    assert mean_abs_rgb(frame, base, new_mask) > 45.0
    # The old PIP interior is now just V1 again (a couple of codec-rounding
    # levels are allowed).
    old_abs = np.abs(frame[..., :3].astype(np.int16) - base[..., :3].astype(np.int16))
    assert int(old_abs[inside].max()) <= 4
    assert float(old_abs[inside].mean()) < 0.2


def test_repeated_random_seeks_return_valid_deterministic_frames(
    full_session: MltCompositionSession,
) -> None:
    rng = random.Random(20261221)
    targets = [0, 239, 120, 7, 200, 45, 45, 0, 180, 239, 89, 30]
    targets += [rng.randrange(240) for _ in range(150)]
    first_at_77 = rgba(full_session.render(77))[..., :3].copy()
    for index, target in enumerate(targets):
        packet = full_session.render(target)
        assert packet.position == target, f"iteration {index}"
        assert packet.width == 960 and packet.height == 540
        assert len(packet.rgba) == 960 * 540 * 4
        pixels = rgba(packet)
        # Cheap sentinels on every frame; full comparison on the final one.
        assert pixels[32, 32, 3] == 255
        assert pixels[-32, -32, 3] == 255
        if index % 25 == 0:
            assert np.unique(pixels[..., 3]).tolist() == [255]
    assert 0 <= full_session.render(99999).position == 239
    assert full_session.render(-5).position == 0
    assert np.array_equal(rgba(full_session.render(77))[..., :3], first_at_77)


def test_invalid_files_fail_as_python_errors_not_crashes(
    tmp_path: Path, project: ProjectModel
) -> None:
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"this is not a valid MP4 container")
    with pytest.raises(MediaLoadError, match="V1|主视频"):
        MltCompositionSession(ProjectModel(primary=str(broken)))
    with pytest.raises(ValueError, match="不存在"):
        MltCompositionSession(ProjectModel(primary=str(tmp_path / "missing.mp4")))
    with pytest.raises(ValueError, match="不存在"):
        MltCompositionSession(ProjectModel(primary=project.primary, overlay=str(tmp_path / "gone.mp4")))


def _ffprobe(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        pytest.skip("ffprobe is required for the export container/frame-count assertion")
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-count_frames",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height,r_frame_rate,nb_read_frames,pix_fmt:format=duration,size,format_name",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return json.loads(result.stdout)


def test_export_is_full_length_composited_h264_mp4(
    full_session: MltCompositionSession,
    base_session: MltCompositionSession,
    tmp_path: Path,
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required to decode and inspect exported frames")
    out = tmp_path / "phase0_composite.mp4"
    out.write_bytes(b"stale placeholder that must be atomically replaced")
    # Move away from frame zero first: export must still cover the whole timeline.
    full_session.render(200)
    return_code = full_session.export(out)
    assert return_code == 0
    assert out.is_file() and out.stat().st_size > 100_000
    assert list(tmp_path.glob("*.partial.mp4")) == []

    probe = _ffprobe(out)
    stream = probe["streams"][0]
    assert stream["codec_name"] == "h264"
    assert (int(stream["width"]), int(stream["height"])) == (1280, 720)
    assert stream["r_frame_rate"] == "30/1"
    assert int(stream["nb_read_frames"]) == 240
    assert stream["pix_fmt"] == "yuv420p"
    assert float(probe["format"]["duration"]) == pytest.approx(8.0, abs=0.02)
    assert "mp4" in probe["format"]["format_name"]

    # Decode the exported frame at 2.0 s (frame 60) and compare it with a raw
    # V1-only MLT render. Compression is lossy, but the PIP must still stand
    # out sharply inside the rectangle while V1 dominates outside it.
    decoded = subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-ss",
            "2.000",
            "-i",
            str(out),
            "-frames:v",
            "1",
            "-pix_fmt",
            "rgba",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
    ).stdout
    exported = np.frombuffer(decoded, dtype=np.uint8).reshape(720, 1280, 4)
    base = rgba(base_session.render(60, 1280, 720))
    x0, y0, x1, y1 = round(0.63 * 1280), round(0.10 * 720), round(0.95 * 1280), round(0.42 * 720)
    inside = np.zeros((720, 1280), dtype=bool)
    inside[y0 + 12 : y1 - 12, x0 + 12 : x1 - 12] = True
    outside = np.ones((720, 1280), dtype=bool)
    outside[y0 - 6 : y1 + 6, x0 - 6 : x1 + 6] = False
    outside[600:, :] = False  # ignore the V1 label's codec/chroma edges
    assert mean_abs_rgb(exported, base, inside) > 35.0
    assert mean_abs_rgb(exported, base, outside) < 8.0
    # The exported PIP is bright and colorful rather than a black hole.
    pip_mean = exported[inside][:, :3].mean(axis=0)
    assert float(pip_mean.max()) > 110.0
    assert float(pip_mean.max() - pip_mean.min()) > 15.0

