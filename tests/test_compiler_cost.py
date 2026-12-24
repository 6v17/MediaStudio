"""Compiler cost: untransformed clips share one decoder per asset and track, and the
monitor WAV does not decode pictures.  The shared graph must produce what the older
one-decoder-per-clip graph produced."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from mediastudio.core.project import Clip, ClipTransform, Project, Track, TrackKind
from mediastudio.engines.mlt.compiler import MltProjectCompiler, MltProjectSession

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
