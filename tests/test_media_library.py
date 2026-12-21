from __future__ import annotations
from copy import deepcopy
import json
from pathlib import Path
import time
import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QImage
from mediastudio.core.media_library import MediaLibraryError, asset_references, remove_media_asset
from mediastudio.core.project import MediaAsset
from mediastudio.engines.mlt.media_thumbnails import ThumbnailError, generate_thumbnail, thumbnail_path
from mediastudio.ui.timeline_window import TimelineHost
import mediastudio.engines.mlt.media_thumbnails as thumbs
import mediastudio.ui.timeline_window as window_module


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def test_reference_protection_remove_library_only_and_disk_untouched(phase12_project, tmp_path: Path) -> None:
    refs = asset_references(phase12_project, "asset_a2")
    assert {r["clip_id"] for r in refs} == {"clip_v3", "clip_a2"}
    with pytest.raises(MediaLibraryError) as caught:
        remove_media_asset(phase12_project, "asset_a2")
    assert caught.value.code == "asset_in_use" and "2 clip" in str(caught.value)
    with pytest.raises(MediaLibraryError) as unknown:
        remove_media_asset(phase12_project, "asset_ghost")
    assert unknown.value.code == "asset_not_found"
    draft = deepcopy(phase12_project)
    source = Path(draft.media_assets[0].path)
    original_bytes = source.read_bytes()
    draft.media_assets.append(MediaAsset(id="asset_unused", name="Unused", path=str(source), duration_frames=240, frame_rate=draft.media_assets[0].frame_rate, width=1280, height=720))
    before_assets = [a.id for a in draft.media_assets]
    after, changed = remove_media_asset(draft, "asset_unused")
    assert changed and "asset_unused" not in [a.id for a in after.media_assets]
    assert [a.id for a in draft.media_assets] == before_assets  # input not mutated
    assert source.is_file() and source.read_bytes() == original_bytes  # disk never deleted/touched


def test_ffmpeg_thumbnail_created_cached_and_reused_without_rerun(qapp, phase12_project, tmp_path: Path, monkeypatch) -> None:
    asset = phase12_project.media_assets[1]
    cache = tmp_path / "thumbs"
    image_path = generate_thumbnail(asset, cache)
    assert image_path == thumbnail_path(asset, cache) and image_path.suffix == ".jpg"
    assert image_path.read_bytes()[:2] == b"\xff\xd8" and image_path.stat().st_size > 300
    image = QImage(str(image_path))
    assert not image.isNull() and (image.width(), image.height()) == (320, 180)
    first_mtime = image_path.stat().st_mtime_ns
    def must_not_run(*args, **kwargs):
        raise AssertionError("ffmpeg should not run when a valid cached thumbnail exists")
    monkeypatch.setattr(thumbs.subprocess, "run", must_not_run)
    reused = generate_thumbnail(asset, cache)
    assert reused == image_path and reused.stat().st_mtime_ns == first_mtime
    monkeypatch.undo()
    missing = deepcopy(asset); object.__setattr__(missing, "path", str(tmp_path / "gone.mp4"))
    with pytest.raises(ThumbnailError) as caught:
        generate_thumbnail(missing, cache)
    assert caught.value.code == "missing_file"


def test_host_thumbnail_background_signal_cache_and_reopen(qapp, phase12_project, tmp_path: Path) -> None:
    project_path = tmp_path / "library.project.json"
    host = TimelineHost(phase12_project, project_path=project_path, playhead_frame=75, preview_width=240)
    events: list[dict] = []
    host.thumbnailChanged.connect(lambda raw: events.append(json.loads(raw)))
    try:
        first = json.loads(host.getAssetThumbnail(json.dumps({"asset_id": "asset_a1"})))
        assert first["status"] in ("pending", "ready")
        deadline = time.monotonic() + 15
        while not any(e.get("asset_id") == "asset_a1" and e["status"] == "ready" for e in events) and time.monotonic() < deadline:
            _pump(50)
        ready = next(e for e in events if e["asset_id"] == "asset_a1" and e["status"] == "ready")
        assert ready["data_url"].startswith("data:image/jpeg;base64,") and len(ready["data_url"]) > 500
        cache_file = next((tmp_path / ".mediastudio-cache" / "thumbnails").glob("*.jpg"))
        assert cache_file.is_file() and cache_file.stat().st_size > 300
        missing = json.loads(host.getAssetThumbnail(json.dumps({"asset_id": "no_such_asset"})))
        assert missing["status"] == "missing_asset"
    finally:
        host.close()
    # Reopen: deterministic cache lookup returns immediately without another worker event.
    second = TimelineHost(phase12_project, project_path=project_path, playhead_frame=75, preview_width=240)
    try:
        cached = json.loads(second.getAssetThumbnail(json.dumps({"asset_id": "asset_a1"})))
        assert cached["status"] == "ready" and cached["cached"] is True and cached["data_url"].startswith("data:image/jpeg;base64,")
    finally:
        second.close()


def test_host_remove_guards_revision_undo_save_and_reveal(qapp, phase12_project, tmp_path: Path, monkeypatch) -> None:
    project = deepcopy(phase12_project)
    project.media_assets.append(MediaAsset(id="asset_unused", name="Unused", path=project.media_assets[0].path, duration_frames=240, frame_rate=project.media_assets[0].frame_rate, width=1280, height=720))
    project_path = tmp_path / "lib.project.json"
    project.save(project_path)
    host = TimelineHost(project, project_path=project_path, playhead_frame=75, preview_width=240)
    launches: list[list[str]] = []
    monkeypatch.setattr(window_module.subprocess, "Popen", lambda args, *a, **k: launches.append(list(args)))
    try:
        in_use = json.loads(host.removeMediaAsset(json.dumps({"asset_id": "asset_a2", "base_revision": 1})))
        assert in_use["ok"] is False and in_use["code"] == "asset_in_use" and in_use.get("snapshot") is None
        assert host.current_snapshot["revision"] == 1 and host.is_dirty is False
        wrong = json.loads(host.removeMediaAsset(json.dumps({"asset_id": "asset_unused", "base_revision": 99})))
        assert wrong["ok"] is False and wrong["code"] == "stale_revision"
        removed = json.loads(host.removeMediaAsset(json.dumps({"asset_id": "asset_unused", "base_revision": 1})))
        assert removed["ok"] and removed["revision"] == 2 and "asset_unused" not in [a.id for a in host._project.media_assets]
        assert host.is_dirty and host.current_snapshot["history"]["undo_depth"] == 1
        assert Path(project.media_assets[0].path).is_file()  # disk file still exists
        undone = json.loads(host.undo(json.dumps({"base_revision": 2, "playhead_frame": 75})))
        assert undone["ok"] and any(a.id == "asset_unused" for a in host._project.media_assets)
        # Remove unreferenced asset again and save; reopened library omits it while source file survives.
        again = json.loads(host.removeMediaAsset(json.dumps({"asset_id": "asset_unused", "base_revision": 3})))
        assert again["ok"]
        assert json.loads(host.saveProject(""))["ok"]
        from mediastudio.core.project import Project
        reopened = Project.load(project_path, check_files=False)
        assert "asset_unused" not in [a.id for a in reopened.media_assets]
        assert Path(project.media_assets[0].path).is_file()
        reveal = json.loads(host.revealMediaAsset(json.dumps({"asset_id": "asset_v1"})))
        assert reveal["ok"] and launches and launches[-1][0] == "explorer" and "/select," in launches[-1]
        host._project.media_assets.append(MediaAsset(id="asset_missing", name="Missing", path=str(tmp_path / "missing.mp4"), duration_frames=240, frame_rate=project.media_assets[0].frame_rate, width=1280, height=720))
        missing = json.loads(host.revealMediaAsset(json.dumps({"asset_id": "asset_missing"})))
        assert missing["ok"] is False and missing["code"] == "missing_file" and len(launches) == 1
    finally:
        host.close()
