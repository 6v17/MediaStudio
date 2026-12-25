"""The consumer demo is what a caller copies, so a test keeps it true.

It runs in another interpreter, from an unrelated directory, with nothing on
``sys.path`` but what the script sets up for itself.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_the_consumer_demo_runs_end_to_end(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "consumer_demo.py"), "--out-dir", str(tmp_path)],
        cwd=tmp_path, capture_output=True, timeout=180,
    )
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")[-2000:]
    said = done.stdout.decode("utf-8", "replace")
    assert "read_next: 10 frames" in said and "rgba=None" in said   # picture with sound, then sound alone
    assert (tmp_path / "out.mp4").stat().st_size > 0
    assert (tmp_path / "mix.wav").stat().st_size > 44
