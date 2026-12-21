from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from mediastudio.core.project import OverlaySettings, ProjectModel


def test_overlay_normalization_keeps_pip_inside_canvas() -> None:
    raw = OverlaySettings(x=0.95, y=-0.2, width=0.4, height=1.4, opacity=1.8)
    fixed = raw.normalized()
    assert fixed.width == pytest.approx(0.4)
    assert fixed.height == pytest.approx(1.0)
    assert fixed.x == pytest.approx(0.6)
    assert fixed.y == pytest.approx(0.0)
    assert fixed.opacity == pytest.approx(1.0)
    assert fixed.x + fixed.width <= 1.0 + 1e-9
    assert fixed.y + fixed.height <= 1.0 + 1e-9


def test_negative_and_tiny_overlay_values_are_clamped() -> None:
    fixed = OverlaySettings(x=-1, y=2, width=0.001, height=-4, opacity=-1).normalized()
    assert fixed.x == 0.0
    assert fixed.y == pytest.approx(0.98)
    assert fixed.width == pytest.approx(0.02)
    assert fixed.height == pytest.approx(0.02)
    assert fixed.opacity == 0.0
    assert 0.0 <= fixed.x + fixed.width <= 1.0


def test_project_roundtrip_is_json_not_mlt_xml(tmp_path: Path, project: ProjectModel) -> None:
    tuned = replace(
        project,
        overlay_settings=OverlaySettings(x=0.12, y=0.55, width=0.3, height=0.25, opacity=0.66),
    )
    path = tmp_path / "phase0-project.json"
    tuned.save(path)
    raw = path.read_text(encoding="utf-8")
    assert raw.lstrip().startswith("{")
    assert "<mlt" not in raw and "<tractor" not in raw
    loaded = ProjectModel.load(path)
    assert loaded == tuned
    assert json.loads(raw)["overlay_settings"]["opacity"] == pytest.approx(0.66)


def test_validation_rejects_missing_media_and_bad_canvas(tmp_path: Path, primary_video: Path) -> None:
    with pytest.raises(ValueError, match="主视频不存在"):
        ProjectModel(primary=str(tmp_path / "missing.mp4")).validate()
    with pytest.raises(ValueError, match="画中画视频不存在"):
        ProjectModel(primary=str(primary_video), overlay=str(tmp_path / "missing2.mp4")).validate()
    with pytest.raises(ValueError, match="偶数"):
        ProjectModel(primary=str(primary_video), width=1279).validate()
    with pytest.raises(ValueError, match="帧率"):
        ProjectModel(primary=str(primary_video), fps_num=0).validate()
    with pytest.raises(ValueError, match="尺寸"):
        ProjectModel(primary=str(primary_video), height=0).validate()
