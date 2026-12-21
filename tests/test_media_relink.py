from __future__ import annotations
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import pytest
from mediastudio.core.media_library import MediaLibraryError, missing_media_assets, relink_media_asset
from mediastudio.core.project import Project
from mediastudio.engines.mlt.media_probe import probe_media
from mediastudio.ui.timeline_window import TimelineHost


def _missing_copy(project: Project, asset_id: str, path: Path) -> Project:
    draft = deepcopy(project)
    draft.media_assets = [replace(asset, path=str(path)) if asset.id == asset_id else asset for asset in draft.media_assets]
    return draft


def test_missing_detection_and_relink_compatibility_validation_real_probe(phase12_project, tmp_path: Path) -> None:
    gone = tmp_path / "moved_a1.mp4"
    project = _missing_copy(phase12_project, "asset_a1", gone)
    missing = missing_media_assets(project, tmp_path)
    assert len(missing) == 1 and missing[0]["asset_id"] == "asset_a1" and missing[0]["references"] == 2
    assert missing_media_assets(phase12_project, Path(__file__).resolve().parents[1] / "samples/phase12") == []
    replacement = Path(__file__).resolve().parents[1] / "samples/phase12/a2_green_660.mp4"
    real = probe_media(replacement)
    with pytest.raises(MediaLibraryError) as unknown:
        relink_media_asset(project, "ghost", replacement, probe_media)
    assert unknown.value.code == "asset_not_found"
    with pytest.raises(MediaLibraryError) as notfound:
        relink_media_asset(project, "asset_a1", tmp_path / "also_missing.mp4", probe_media)
    assert notfound.value.code == "relink_missing_file"
    with pytest.raises(MediaLibraryError) as fps:
        relink_media_asset(project, "asset_a1", replacement, lambda path: replace(real, frame_rate=replace(real.frame_rate, num=25)))
    assert fps.value.code == "relink_incompatible" and "25/1" in str(fps.value)
    with pytest.raises(MediaLibraryError) as short:
        relink_media_asset(project, "asset_a1", replacement, lambda path: replace(real, duration_frames=30))
    assert short.value.code == "relink_incompatible" and "source up to frame 240" in str(short.value)
    with pytest.raises(MediaLibraryError) as silent:
        relink_media_asset(project, "asset_a1", replacement, lambda path: replace(real, has_audio=False))
    assert silent.value.code == "relink_incompatible" and "audio stream" in str(silent.value)
    with pytest.raises(MediaLibraryError) as image:
        relink_media_asset(project, "asset_a1", replacement, lambda path: replace(real, supported=False, kind="image", reason="still image not supported"))
    assert image.value.code == "relink_incompatible"
    relinked, updated = relink_media_asset(project, "asset_a1", replacement, probe_media)
    assert updated.id == "asset_a1" and Path(updated.path) == replacement.resolve() and updated.duration_frames == real.duration_frames
    assert updated.width == real.width and updated.height == real.height and updated.has_audio == real.has_audio
    assert missing_media_assets(relinked, tmp_path) == []
    # Pure relink returns a new Project; the original missing reference is unchanged.
    assert next(a for a in project.media_assets if a.id == "asset_a1").path == str(gone)
    relinked.validate(check_files=True)


def test_host_open_missing_relink_restores_real_preview_save_and_multi_missing_progress(qapp, phase12_project, tmp_path: Path) -> None:
    replacement = Path(__file__).resolve().parents[1] / "samples/phase12/a2_green_660.mp4"
    missing_project = _missing_copy(phase12_project, "asset_a1", tmp_path / "a1_moved_away.mp4")
    path = tmp_path / "missing.project.json"; missing_project.save(path)
    host = TimelineHost(Project.load(path, check_files=False), project_path=path, playhead_frame=75, preview_width=240)
    try:
        assert host.session is None and json.loads(host.getPreview())["frame"] is None
        health = host.current_snapshot["media_health"]
        assert health["count"] == 1 and health["missing_assets"][0]["asset_id"] == "asset_a1" and health["missing_assets"][0]["references"] == 2
        assert host.current_snapshot["project"]["sequences"][0]["tracks"][1]["clips"][0]["asset_id"] == "asset_a1"  # project really loaded
        rebuilt = json.loads(host.relinkMediaAssetAt(json.dumps({"asset_id": "asset_a1", "new_path": str(replacement), "base_revision": 1})))
        assert rebuilt["ok"] and rebuilt["revision"] == 2 and rebuilt["preview_error"] is None
        assert host.session is not None and json.loads(host.getPreview())["frame"] == 75
        assert rebuilt["snapshot"]["media_health"]["count"] == 0
        assert host._project.get_asset("asset_a1").path == str(replacement.resolve())
        assert host.current_snapshot["history"]["can_undo"] is False
        assert json.loads(host.saveProject(""))["ok"]
        reopened = Project.load(path, check_files=True)
        assert missing_media_assets(reopened, tmp_path) == []
    finally:
        host.close()
    # Two referenced missing assets: relinking first commits while preview still unavailable; second restores it.
    two = _missing_copy(_missing_copy(phase12_project, "asset_a1", tmp_path / "gone_a1.mp4"), "asset_v1", tmp_path / "gone_v1.mp4")
    two_path = tmp_path / "two_missing.project.json"; two.save(two_path)
    host2 = TimelineHost(two, project_path=two_path, playhead_frame=75, preview_width=240)
    try:
        assert host2.current_snapshot["media_health"]["count"] == 2 and host2.session is None
        first = json.loads(host2.relinkMediaAssetAt(json.dumps({"asset_id": "asset_a1", "new_path": str(replacement), "base_revision": 1})))
        assert first["ok"] and host2.session is None and host2.preview_error is not None and host2.current_snapshot["media_health"]["count"] == 1
        v1 = Path(__file__).resolve().parents[1] / "samples/v1_base.mp4"
        second = json.loads(host2.relinkMediaAssetAt(json.dumps({"asset_id": "asset_v1", "new_path": str(v1), "base_revision": 2})))
        assert second["ok"] and host2.session is not None and host2.preview_error is None and host2.current_snapshot["media_health"]["count"] == 0
        assert json.loads(host2.getPreview())["frame"] == 75
    finally:
        host2.close()
