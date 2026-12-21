"""Legacy Phase 0 workbench input model (two fixed layers: V1 + optional V2).

This is the small JSON-serialisable scenario that drove the Phase 0 feasibility
workbench.  It is deliberately kept as a *test/preview input* for the existing
MLT adapter.  The canonical, editable multi-track project model for Phase 1 is
``mediastudio.core.project`` (Project / MediaAsset / Sequence / Track / Clip).

The Phase 0 names ``ProjectModel`` and ``OverlaySettings`` remain available as
compatibility re-exports from ``core.project`` for a staged migration.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class OverlaySettings:
    """Picture-in-picture geometry normalised to the project canvas.

    ``x`` and ``y`` are the top-left corner; all values lie in ``[0, 1]``.
    """

    x: float = 0.63
    y: float = 0.10
    width: float = 0.32
    height: float = 0.32
    opacity: float = 0.86

    def normalized(self) -> "OverlaySettings":
        """Return a copy that is safe to hand to the engine."""

        width = min(max(float(self.width), 0.02), 1.0)
        height = min(max(float(self.height), 0.02), 1.0)
        x = min(max(float(self.x), 0.0), 1.0 - width)
        y = min(max(float(self.y), 0.0), 1.0 - height)
        opacity = min(max(float(self.opacity), 0.0), 1.0)
        return OverlaySettings(x=x, y=y, width=width, height=height, opacity=opacity)

    def to_dict(self) -> dict[str, float]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OverlaySettings":
        return cls(
            x=float(data.get("x", cls.x)),
            y=float(data.get("y", cls.y)),
            width=float(data.get("width", cls.width)),
            height=float(data.get("height", cls.height)),
            opacity=float(data.get("opacity", cls.opacity)),
        )


@dataclass
class ProjectModel:
    """Everything Phase 0 needs to build a deterministic MLT composition."""

    primary: str
    overlay: str | None = None
    title: str = "MediaStudio Phase 0"
    width: int = 1280
    height: int = 720
    fps_num: int = 30
    fps_den: int = 1
    overlay_settings: OverlaySettings = field(default_factory=OverlaySettings)
    schema_version: int = 1

    def validate(self) -> None:
        primary = Path(self.primary)
        if not primary.is_file():
            raise ValueError(f"主视频不存在或不是文件: {primary}")
        if self.overlay is not None and not Path(self.overlay).is_file():
            raise ValueError(f"画中画视频不存在或不是文件: {self.overlay}")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("项目画布尺寸必须为正数")
        if self.width % 2 or self.height % 2:
            raise ValueError("H.264 导出要求项目宽高为偶数")
        if self.fps_num <= 0 or self.fps_den <= 0:
            raise ValueError("帧率必须为正数")

    @property
    def has_overlay(self) -> bool:
        return bool(self.overlay)

    @property
    def fps(self) -> float:
        return self.fps_num / self.fps_den

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProjectModel":
        overlay_settings = OverlaySettings.from_dict(data.get("overlay_settings", {}))
        allowed = {
            "primary",
            "overlay",
            "title",
            "width",
            "height",
            "fps_num",
            "fps_den",
            "schema_version",
        }
        kwargs = {key: data[key] for key in allowed if key in data}
        project = cls(overlay_settings=overlay_settings, **kwargs)
        project.validate()
        return project

    @classmethod
    def load(cls, path: str | Path) -> "ProjectModel":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(self.to_json(), encoding="utf-8")
