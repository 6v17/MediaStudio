"""Application entry point for the Phase 0 MediaStudio workbench."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Sequence

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from .core.phase0_scenario import OverlaySettings, ProjectModel
from .engines.mlt.adapter import MltMediaEngine
from .ui.main_window import MainWindow


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mediastudio",
        description="MediaStudio Phase 0 — Windows / PySide6 / MLT 7.x feasibility workbench",
    )
    parser.add_argument("--primary", help="V1 基础视频路径（默认 samples/v1_base.mp4）")
    parser.add_argument("--overlay", help="V2 画中画视频路径（默认 samples/v2_pip.mp4）")
    parser.add_argument(
        "--single",
        action="store_true",
        help="只加载 V1，不创建画中画轨道",
    )
    return parser


def build_project(args: argparse.Namespace) -> ProjectModel:
    root = project_root()
    primary = Path(args.primary).expanduser() if args.primary else root / "samples" / "v1_base.mp4"
    primary = primary.resolve()
    if args.single:
        overlay = None
    elif args.overlay:
        overlay = Path(args.overlay).expanduser().resolve()
    else:
        overlay = (root / "samples" / "v2_pip.mp4").resolve()
    project = ProjectModel(
        primary=str(primary),
        overlay=None if overlay is None else str(overlay),
        overlay_settings=OverlaySettings(),
    )
    project.validate()
    return project


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        project = build_project(args)
    except ValueError as exc:
        print(f"MediaStudio: {exc}", file=sys.stderr)
        return 2

    app = QApplication.instance() or QApplication([sys.argv[0]])
    app.setApplicationName("MediaStudio")
    app.setOrganizationName("MediaStudio")
    font = QFont("Microsoft YaHei UI", 10)
    font.setFamilies(["Microsoft YaHei UI", "Segoe UI", "Arial"])
    app.setFont(font)

    engine = MltMediaEngine()
    window = MainWindow(project, engine)
    window.show()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
