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


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(["mediastudio-tests"])
    yield app

