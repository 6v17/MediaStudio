#!/usr/bin/env python3
"""Write the browser-dev fallback snapshot from the real Phase 1.2 demo model."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from dataclasses import replace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from mediastudio.core.project import Project  # noqa: E402
from mediastudio.ui.timeline_snapshot import build_timeline_snapshot  # noqa: E402
from verify_phase12 import build_project  # noqa: E402


def main() -> int:
    project = build_project()
    project_path = ROOT / "samples" / "phase12" / "phase12_demo.project.json"
    # Store portable paths relative to this project file rather than this machine's cwd.
    project.media_assets = [
        replace(asset, path=Path(os.path.relpath(Path(asset.path), project_path.parent)).as_posix())
        for asset in project.media_assets
    ]
    project.save(project_path)
    loaded = Project.load(project_path, check_files=True)
    snapshot = build_timeline_snapshot(loaded, playhead_frame=75, revision=1)
    out = ROOT / "frontend" / "src" / "fixtures" / "demoSnapshot.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {project_path.relative_to(ROOT)} ({project_path.stat().st_size:,} bytes)")
    print(f"wrote {out.relative_to(ROOT)} ({out.stat().st_size:,} bytes); playhead=75")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
