"""Desktop entry point for the Phase 1.3.1 React timeline in Qt WebEngine."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from .core.project import Project
from .ui.timeline_snapshot import TimelineSnapshotError


def _default_project() -> Path:
    return Path(__file__).resolve().parents[2] / "samples" / "phase12" / "phase12_demo.project.json"


def main(argv: list[str] | None = None) -> int:
    # This automation desktop cannot launch the Chromium renderer with its
    # sandbox enabled (the renderer exits before paint). The page is our bundled
    # localhost-only UI; allow an operator-supplied flag override.
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
    parser = argparse.ArgumentParser(description="MediaStudio read-only canonical timeline UI (Phase 1.3.1)")
    parser.add_argument("--project", type=Path, default=_default_project(), help="canonical project JSON")
    parser.add_argument("--sequence", default=None, help="sequence id (default: active sequence)")
    parser.add_argument("--playhead", type=int, default=0, help="initial integer sequence frame")
    parser.add_argument("--preview-width", type=int, default=640, help="canonical preview raster width")
    parser.add_argument("--no-preview", action="store_true", help="skip MLT preview PNG rendering")
    parser.add_argument("--dev-url", default=None, help="load a Vite dev URL instead of frontend/dist")
    args = parser.parse_args(argv)

    path = args.project.expanduser().resolve()
    try:
        project = Project.load(path, check_files=True)
    except Exception as exc:
        print(f"Cannot load canonical project {path}: {exc}", file=sys.stderr)
        return 2

    # QtWebEngine is imported only by the desktop host, never by core/model tests.
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from .ui.timeline_window import TimelineWindow

    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("MediaStudio Timeline")
    try:
        window = TimelineWindow(
            project,
            base_dir=path.parent,
            playhead_frame=args.playhead,
            sequence_id=args.sequence,
            preview_width=args.preview_width,
            dev_url=args.dev_url,
            render_preview=not args.no_preview,
            project_path=path,
            prompt_on_close=True,
        )
    except (TimelineSnapshotError, FileNotFoundError) as exc:
        print(f"Cannot open timeline: {exc}", file=sys.stderr)
        return 2
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
