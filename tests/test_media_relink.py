from __future__ import annotations
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import pytest
from mediastudio.core.media_library import MediaLibraryError, missing_media_assets, relink_media_asset
from mediastudio.core.project import Project
from mediastudio.engines.mlt.media_probe import probe_media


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
