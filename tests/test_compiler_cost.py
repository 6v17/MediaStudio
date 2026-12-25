"""Compiler cost: untransformed clips share one decoder per asset and track, decoders
are opened side by side, and the monitor WAV does not decode pictures.  The shared
graph must produce what the older one-decoder-per-clip graph produced."""
from __future__ import annotations

import copy
from dataclasses import replace
import gc
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any
import weakref

import numpy as np
import pytest

from mediastudio.core.project import Clip, ClipTransform, Project, Track, TrackKind
from mediastudio.engines.mlt.compiler import DecoderPool, MltProjectCompiler, MltProjectSession, ProjectCompileError
from mediastudio.engines.mlt.runtime import initialize_mlt

# (timeline_start, source_in, source_out): sequential on the timeline, but a source
# range is reused, so a decoder that mixed up entries would be visible.
RANGES = [(0, 0, 120), (120, 120, 240), (240, 60, 180), (360, 0, 60)]
SAMPLED_FRAMES = (0, 1, 60, 119, 120, 121, 239, 240, 300, 359, 360, 419)


def _clips(asset_id: str, ranges: list[tuple[int, int, int]], *, tag: str) -> list[Clip]:
    return [
        Clip(asset_id=asset_id, timeline_start=start, source_in=source_in, source_out=source_out,
             name=f"{tag}-{number}", id=f"clip-{tag}-{number}")
        for number, (start, source_in, source_out) in enumerate(ranges)
    ]


def _with_tracks(demo: Project, tracks: list[Track]) -> Project:
    base = demo.sequences[0]
    return replace(demo, sequences=[replace(base, tracks=tracks, transitions=[])], active_sequence_id=base.id)


def _timeline(demo: Project, *, per_clip_assets: bool = False) -> Project:
    assets = list(demo.media_assets)
    by_id = {asset.id: asset for asset in assets}
    tracks = []
    for kind, asset_id in ((TrackKind.VIDEO, "asset_v1"), (TrackKind.AUDIO, "asset_a1")):
        clips = _clips(asset_id, RANGES, tag=asset_id)
        if per_clip_assets:
            # Every clip gets its own copy of the asset record, so no two clips can share a decoder.
            own = []
            for clip in clips:
                copy = replace(by_id[asset_id], id=f"{asset_id}-{clip.id}")
                assets.append(copy)
                own.append(replace(clip, asset_id=copy.id))
            clips = own
        tracks.append(Track(id=f"track-{asset_id}", name=asset_id, kind=kind, clips=clips))
    return replace(_with_tracks(demo, tracks), media_assets=assets)


def test_untransformed_clips_share_one_decoder_per_asset_and_track(phase12_project: Project) -> None:
    project = _with_tracks(phase12_project, [
        Track(id="track_v1", name="V1", kind=TrackKind.VIDEO, clips=_clips("asset_v1", RANGES, tag="v")),
        Track(id="track_a1", name="A1", kind=TrackKind.AUDIO, clips=_clips("asset_a1", RANGES, tag="a")),
        Track(id="track_a1_again", name="A1 again", kind=TrackKind.AUDIO, clips=_clips("asset_a1", RANGES, tag="b")),
    ])
    session = MltProjectCompiler(preview_width=320).compile(project)
    try:
        # v1 once; a1 once per audio track, because sharing stops at the track boundary.
        assert session.info.decoders_opened == 3
    finally:
        session.close()


def test_transformed_clip_opens_its_own_decoder(phase12_project: Project) -> None:
    base = Clip(asset_id="asset_v1", timeline_start=0, source_in=0, source_out=240, name="base", id="clip-base")
    upper = _clips("asset_v1", [(0, 0, 120), (120, 120, 240)], tag="upper")
    upper[0].transform = ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)
    project = _with_tracks(phase12_project, [
        Track(id="track_base", name="Base", kind=TrackKind.VIDEO, clips=[base]),
        Track(id="track_upper", name="Upper", kind=TrackKind.VIDEO, clips=upper),
    ])
    session = MltProjectCompiler(preview_width=320).compile(project)
    try:
        # base track 1; on the upper track the transformed clip 1 and the plain clip 1.
        assert session.info.decoders_opened == 3
    finally:
        session.close()


def test_shared_decoders_render_what_separate_decoders_rendered(phase12_project: Project, tmp_path: Path) -> None:
    shared = MltProjectCompiler(preview_width=320).compile(_timeline(phase12_project))
    separate = MltProjectCompiler(preview_width=320).compile(_timeline(phase12_project, per_clip_assets=True))
    try:
        assert (shared.info.decoders_opened, separate.info.decoders_opened) == (2, 8)
        assert shared.info.total_frames == separate.info.total_frames == 420
        for position in SAMPLED_FRAMES:
            assert shared.render(position, 320, 180).rgba == separate.render(position, 320, 180).rgba, position
        shared.export_audio_wav(tmp_path / "shared.wav")
        separate.export_audio_wav(tmp_path / "separate.wav")
    finally:
        shared.close()
        separate.close()
    # A decoder entering a clip differs from a freshly opened one by warm-up samples at
    # the seams, so the mixes are compared to within a couple of least-significant bits.
    shared_pcm = np.frombuffer((tmp_path / "shared.wav").read_bytes(), dtype="<i2", offset=44)
    separate_pcm = np.frombuffer((tmp_path / "separate.wav").read_bytes(), dtype="<i2", offset=44)
    assert shared_pcm.shape == separate_pcm.shape
    assert int(np.abs(shared_pcm.astype(np.int32) - separate_pcm.astype(np.int32)).max()) <= 2


class _Consumer:
    def __init__(self) -> None:
        self.settings: dict[str, str] = {}

    def is_valid(self) -> bool:
        return True

    def set(self, key: str, value) -> int:
        self.settings[key] = str(value)
        return 0

    def connect(self, _tractor) -> int:
        return 0

    def run(self) -> int:
        Path(self.settings["target"]).write_bytes(b"\0" * 4096)
        return 0

    def stop(self) -> int:
        return 0


def test_decoders_opened_side_by_side_render_what_one_at_a_time_renders(phase12_project: Project, tmp_path: Path) -> None:
    project = _timeline(phase12_project, per_clip_assets=True)      # eight clips, each with a file of its own
    together = MltProjectCompiler(preview_width=320).compile(project)
    one_by_one = MltProjectCompiler(preview_width=320, open_threads=1).compile(project)
    try:
        assert together.info.decoders_opened == one_by_one.info.decoders_opened == 8
        for position in SAMPLED_FRAMES:
            assert together.render(position, 320, 180).rgba == one_by_one.render(position, 320, 180).rgba, position
        together.export_audio_wav(tmp_path / "together.wav")
        one_by_one.export_audio_wav(tmp_path / "one_by_one.wav")
    finally:
        together.close()
        one_by_one.close()
    assert (tmp_path / "together.wav").read_bytes() == (tmp_path / "one_by_one.wav").read_bytes()


def test_a_bad_asset_among_many_is_still_reported(phase12_project: Project) -> None:
    project = copy.deepcopy(_timeline(phase12_project, per_clip_assets=True))
    # The model is consistent and says 120 frames, the file has 240: reported from the
    # middle of a parallel batch, with both numbers.
    asset = project.media_assets[9]
    project.media_assets[9] = replace(asset, duration_frames=120)
    for track in project.sequences[0].tracks:
        for index, clip in enumerate(track.clips):
            if clip.asset_id == asset.id:
                track.clips[index] = replace(clip, source_out=min(clip.source_out, 120))
    project.validate()
    with pytest.raises(ProjectCompileError, match="metadata mismatch.*duration_frames=120.*240"):
        MltProjectCompiler(preview_width=320).compile(project)


def _counting_decoders(monkeypatch: pytest.MonkeyPatch) -> list[weakref.ref]:
    """From now on, every decoder the compiler opens leaves a weak reference behind."""
    mlt, _repository = initialize_mlt()
    made: list[weakref.ref] = []

    class Counted(mlt.Producer):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            made.append(weakref.ref(self))

    monkeypatch.setattr(mlt, "Producer", Counted)
    return made


def _with_a_wrong_length(phase12_project: Project) -> Project:
    """Eight assets with a file of their own; one of them is described wrongly.

    Audio is compiled first, so the fourth video clip's file is opened last:
    when files are opened one at a time, the other seven are already open when
    it fails.  Its clip fits in 120 frames, so the model itself is consistent.
    """
    project = _timeline(phase12_project, per_clip_assets=True)
    project.media_assets[6] = replace(project.media_assets[6], duration_frames=120)
    project.validate()
    return project


def test_decoders_opened_before_a_failed_open_are_released_at_once(
    phase12_project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Judged by the decoder objects, not by file locks: a decoder that has not read
    # a frame does not lock its file, so "the file can be moved" would prove nothing.
    made = _counting_decoders(monkeypatch)
    project = _with_a_wrong_length(phase12_project)
    gc.disable()                 # released on the spot, not when the collector next runs
    try:
        for open_threads in (None, 1):      # side by side, then one at a time
            made.clear()
            with pytest.raises(ProjectCompileError, match="metadata mismatch") as raised:
                MltProjectCompiler(preview_width=320, open_threads=open_threads).compile(project)
            assert len(made) == 8           # every one of them was tried
            assert not any(ref() is not None for ref in made), "the caller still holds the error"
            del raised
    finally:
        gc.enable()


def test_a_failed_open_leaves_the_pool_as_it_was(
    phase12_project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What the pool holds stays open for the next compile; only the one that failed is let go.
    made = _counting_decoders(monkeypatch)
    project = _with_a_wrong_length(phase12_project)
    pool = DecoderPool()
    everything: list[weakref.ref] = []
    gc.disable()
    try:
        for open_threads, tried, kept in ((None, 8, 7), (1, 1, 0)):
            # Second round: the pool is warm, so only the failing file is opened again.
            made.clear()
            with pytest.raises(ProjectCompileError, match="metadata mismatch") as raised:
                MltProjectCompiler(preview_width=320, open_threads=open_threads, decoder_pool=pool).compile(project)
            everything.extend(made)
            assert len(made) == tried and pool.opens == len(pool) == 7
            assert sum(ref() is not None for ref in made) == kept
            del raised
    finally:
        gc.enable()
    pool.release_all()
    assert not any(ref() is not None for ref in everything)


@pytest.mark.skipif(os.name != "nt", reason="Windows keeps an open file from being moved")
def test_files_are_held_from_the_first_frame_read_until_close(phase12_project: Project, tmp_path: Path) -> None:
    project = _timeline(phase12_project, per_clip_assets=True)      # eight assets, each with a file of its own
    copies: list[Path] = []
    for number, asset in enumerate(project.media_assets[3:]):
        copies.append(tmp_path / f"clip_{number}.mp4")
        shutil.copyfile(asset.path, copies[-1])
        project.media_assets[3 + number] = replace(asset, path=str(copies[-1]))

    def move_back_and_forth(copy: Path) -> None:
        moved = copy.with_suffix(".moved")
        os.replace(copy, moved)
        os.replace(moved, copy)

    session = MltProjectCompiler(preview_width=320).compile(project)
    for copy in copies:                    # opened for their length, nothing decoded yet: no file is held
        move_back_and_forth(copy)
    session.render(0)
    with pytest.raises(PermissionError):   # held from the first frame read on
        os.replace(copies[0], copies[0].with_suffix(".moved"))
    session.close()
    for copy in copies:
        move_back_and_forth(copy)


def test_monitor_wav_skips_picture_decoding(tmp_path: Path) -> None:
    consumer = _Consumer()
    session = MltProjectSession(
        mlt=SimpleNamespace(Consumer=lambda _profile, _service: consumer), profile=object(),
        tractor=SimpleNamespace(set_speed=lambda _speed: None, seek=lambda _frame: None),
        info=SimpleNamespace(has_audio=True), audio_sample_rate=48_000, owned=[],
    )
    session.export_audio_wav(tmp_path / "monitor.wav")
    assert consumer.settings["vn"] == "1" and consumer.settings["video_off"] == "1"
    assert consumer.settings["acodec"] == "pcm_s16le" and consumer.settings["ar"] == "48000"
