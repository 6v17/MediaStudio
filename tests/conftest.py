from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# Tests exercise the real Qt widgets without showing desktop windows.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
if os.name == "nt" and Path(r"C:\Windows\Fonts").is_dir():
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

from mediastudio.core.project import ProjectModel  # noqa: E402


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def primary_video() -> Path:
    return (ROOT / "samples" / "v1_base.mp4").resolve()


@pytest.fixture(scope="session")
def overlay_video() -> Path:
    return (ROOT / "samples" / "v2_pip.mp4").resolve()


@pytest.fixture
def project(primary_video: Path, overlay_video: Path) -> ProjectModel:
    return ProjectModel(
        primary=str(primary_video),
        overlay=str(overlay_video),
        title="pytest composition",
    )


@pytest.fixture
def phase12_project(repo_root: Path):
    """Canonical multi-video + two-audio-track project on real A/V fixtures."""

    from mediastudio.core.project import (
        Clip,
        FrameRate,
        MediaAsset,
        Project,
        ProjectSettings,
        Sequence,
        Track,
        TrackKind,
    )

    fps = FrameRate(30, 1)
    samples = repo_root / "samples"
    v1 = MediaAsset(
        id="asset_v1", name="V1 Base", path=str(samples / "v1_base.mp4"),
        duration_frames=240, frame_rate=fps, width=1280, height=720, has_audio=False,
    )
    a1 = MediaAsset(
        id="asset_a1", name="Blue 440", path=str(samples / "phase12" / "a1_blue_440.mp4"),
        duration_frames=240, frame_rate=fps, width=320, height=180, has_audio=True,
    )
    a2 = MediaAsset(
        id="asset_a2", name="Green 660", path=str(samples / "phase12" / "a2_green_660.mp4"),
        duration_frames=240, frame_rate=fps, width=320, height=180, has_audio=True,
    )
    sequence = Sequence(
        id="seq_p12", name="Phase 1.2 Multi-track", frame_rate=fps, width=1280, height=720,
        audio_sample_rate=48_000,
        tracks=[
            Track(id="track_v1", name="V1", kind=TrackKind.VIDEO,
                  clips=[Clip(id="clip_v1", asset_id="asset_v1", timeline_start=0, source_in=0, source_out=240)]),
            Track(id="track_v2", name="V2", kind=TrackKind.VIDEO,
                  clips=[Clip(id="clip_v2", asset_id="asset_a1", timeline_start=30, source_in=0, source_out=120)]),
            Track(id="track_v3", name="V3", kind=TrackKind.VIDEO,
                  clips=[Clip(id="clip_v3", asset_id="asset_a2", timeline_start=60, source_in=0, source_out=60)]),
            Track(id="track_a1", name="A1", kind=TrackKind.AUDIO,
                  clips=[Clip(id="clip_a1", asset_id="asset_a1", timeline_start=0, source_in=0, source_out=240)]),
            Track(id="track_a2", name="A2", kind=TrackKind.AUDIO,
                  clips=[Clip(id="clip_a2", asset_id="asset_a2", timeline_start=30, source_in=0, source_out=120)]),
        ],
    )
    return Project(
        id="project_p12", name="Phase 1.2 Multi-track",
        settings=ProjectSettings(width=1280, height=720, frame_rate=fps, audio_sample_rate=48_000),
        media_assets=[v1, a1, a2], sequences=[sequence], active_sequence_id="seq_p12",
    )


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(["mediastudio-tests"])
    yield app
