from __future__ import annotations
from copy import deepcopy
from pathlib import Path
import pytest
from mediastudio.core.media_library import MediaLibraryError, asset_references, remove_media_asset
from mediastudio.core.project import MediaAsset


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
