from __future__ import annotations
from pathlib import Path
import pytest
from mediastudio.core.project import Project


def test_atomic_replace_failure_cleans_temp_and_preserves_file(phase12_project: Project, tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "atomic.project.json"
    phase12_project.save(path)
    original = path.read_bytes()
    import os
    real_replace = os.replace
    def fail(src, dst):
        if Path(dst) == path:
            raise OSError("synthetic replace failure")
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="synthetic replace failure"):
        phase12_project.save(path)
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".*.tmp"))
