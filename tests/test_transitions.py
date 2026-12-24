"""Dissolve transitions render as A/B-roll overlaps (video luma, audio crossfade)."""
from __future__ import annotations

from dataclasses import replace
import math
from pathlib import Path
import struct

import numpy as np
import pytest

from mediastudio.core.project import Clip, Project, Track, TrackKind, Transition
from mediastudio.engines.mlt.compiler import MltProjectCompiler, ProjectCompileError


def _center_rgb(packet) -> tuple[float, float, float]:
    assert packet.rgba is not None
    image = np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4)
    h, w = image.shape[:2]
    r, g, b = image[int(h * 0.35) : int(h * 0.65), int(w * 0.40) : int(w * 0.60), :3].mean(axis=(0, 1))
    return float(r), float(g), float(b)


def _video_pair(phase12_project: Project, *, transition: Transition | None, duration: int = 15) -> Project:
    """One video track: blue clip [0,60), green clip [60,120), optional dissolve."""
    sequence = phase12_project.sequences[0]
    track = Track(
        id="track_dissolve", name="Dissolve", kind=TrackKind.VIDEO,
        clips=[
            Clip(id="clip_blue", asset_id="asset_a1", timeline_start=0, source_in=0, source_out=60, name="blue"),
            Clip(id="clip_green", asset_id="asset_a2", timeline_start=60, source_in=0, source_out=60, name="green"),
        ],
    )
    transitions = [] if transition is None else [transition]
    return replace(
        phase12_project,
        sequences=[replace(sequence, tracks=[track], transitions=transitions)],
        active_sequence_id=sequence.id,
    )


def test_video_dissolve_blends_both_clips_in_the_overlap(phase12_project: Project) -> None:
    project = _video_pair(
        phase12_project,
        transition=Transition(id="tr_dissolve", from_clip_id="clip_blue", to_clip_id="clip_green", duration_frames=15),
    )
    session = MltProjectCompiler(preview_width=320).compile(project)
    try:
        info = session.info
        assert info.total_frames == 120
        assert info.rendered_transition_ids == ("tr_dissolve",) and info.ignored_transition_ids == ()
        [track] = info.tracks
        assert track.mlt_track_index_b is not None

        blue = _center_rgb(session.render(30, 320, 180))    # solo blue
        green = _center_rgb(session.render(90, 320, 180))   # solo green
        assert blue[2] > 150 and green[1] > 140
        # Overlap [45, 60): mid-blend carries both, ends approach the pure clips.
        # (Position 45 is 0% and 59 is 100% on the luma ramp, so sample inside.)
        first = _center_rgb(session.render(50, 320, 180))
        last = _center_rgb(session.render(56, 320, 180))
        assert first != blue and first != green
        assert first[2] > first[1]                     # still more blue than green
        assert last[1] > last[2]                       # mostly green by the last overlap frame
        assert first[1] > blue[1] and first[2] < blue[2]   # green is bleeding in
        assert last[2] > green[2]                      # blue not fully gone yet
        # Outside the overlap nothing moves.
        assert session.render(30, 320, 180).rgba == session.render(30, 320, 180).rgba
    finally:
        session.close()


def test_without_transition_the_same_project_renders_hard_cut(phase12_project: Project) -> None:
    project = _video_pair(phase12_project, transition=None)
    session = MltProjectCompiler(preview_width=320).compile(project)
    try:
        assert session.info.rendered_transition_ids == () and session.info.ignored_transition_ids == ()
        assert session.info.tracks[0].mlt_track_index_b is None
        assert session.info.decoders_opened == 2
        before = _center_rgb(session.render(59, 320, 180))
        after = _center_rgb(session.render(60, 320, 180))
        assert before[2] > 150 and after[1] > 140      # blue, then green: no blend
    finally:
        session.close()


def test_chained_dissolves_keep_program_duration(phase12_project: Project) -> None:
    sequence = phase12_project.sequences[0]
    track = Track(
        id="track_chain", name="Chain", kind=TrackKind.VIDEO,
        clips=[
            Clip(id="clip_c0", asset_id="asset_a1", timeline_start=0, source_in=0, source_out=60, name="c0"),
            Clip(id="clip_c1", asset_id="asset_a2", timeline_start=60, source_in=0, source_out=60, name="c1"),
            Clip(id="clip_c2", asset_id="asset_a1", timeline_start=120, source_in=60, source_out=120, name="c2"),
        ],
    )
    project = replace(
        phase12_project,
        sequences=[replace(sequence, tracks=[track], transitions=[
            Transition(id="tr_01", from_clip_id="clip_c0", to_clip_id="clip_c1", duration_frames=15),
            Transition(id="tr_12", from_clip_id="clip_c1", to_clip_id="clip_c2", duration_frames=20),
        ])],
        active_sequence_id=sequence.id,
    )
    session = MltProjectCompiler(preview_width=320).compile(project)
    try:
        assert session.info.total_frames == 180
        assert session.info.rendered_transition_ids == ("tr_01", "tr_12")
        middle = _center_rgb(session.render(90, 320, 180))          # solo c1 (green)
        assert middle[1] > 140
        blend_01 = _center_rgb(session.render(52, 320, 180))        # [45,60): blue+green
        blend_12 = _center_rgb(session.render(112, 320, 180))       # [100,120): green+blue
        assert blend_01 != middle and blend_01[2] > blend_01[1]
        assert blend_12 != middle and blend_12[2] > 60              # incoming blue visible
    finally:
        session.close()


def _pcm_rms(packet) -> float:
    assert packet.pcm is not None
    samples = struct.unpack(f"<{len(packet.pcm) // 2}h", packet.pcm)
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def test_audio_dissolve_crossfades_without_a_gap(phase12_project: Project) -> None:
    sequence = phase12_project.sequences[0]
    track = Track(
        id="track_audio_dissolve", name="Audio dissolve", kind=TrackKind.AUDIO,
        clips=[
            Clip(id="clip_low", asset_id="asset_a1", timeline_start=0, source_in=0, source_out=120, name="low"),
            Clip(id="clip_high", asset_id="asset_a2", timeline_start=120, source_in=0, source_out=120, name="high"),
        ],
    )
    project = replace(
        phase12_project,
        sequences=[replace(sequence, tracks=[track], transitions=[
            Transition(id="tr_audio", from_clip_id="clip_low", to_clip_id="clip_high", duration_frames=30),
        ])],
        active_sequence_id=sequence.id,
    )
    session = MltProjectCompiler(preview_width=320).compile(project)
    try:
        info = session.info
        assert info.rendered_transition_ids == ("tr_audio",)
        assert info.audio_track_count == 1 and info.audio_mix_transition_count == 1
        # Read frames with audio in playback order across the dissolve boundary.
        session.seek(105)
        packets = [session.read_next(width=320, height=180, image=False, audio=True) for _ in range(30)]
        rms = [_pcm_rms(p) for p in packets]
        assert all(level > 100 for level in rms), rms     # no hole at the boundary
        assert abs(rms[0] - rms[-1]) < 0.35 * max(rms)    # crossfade keeps level roughly steady
    finally:
        session.close()


def test_unsupported_transition_kind_fails_loudly(phase12_project: Project) -> None:
    project = _video_pair(
        phase12_project,
        transition=Transition(id="tr_wipe", from_clip_id="clip_blue", to_clip_id="clip_green",
                              kind="wipe", duration_frames=15),
    )
    with pytest.raises(ProjectCompileError, match="unsupported kind 'wipe'"):
        MltProjectCompiler(preview_width=320).compile(project)


def test_transition_on_a_disabled_track_is_not_rendered(phase12_project: Project) -> None:
    sequence = phase12_project.sequences[0]
    track = Track(
        id="track_off", name="Off", kind=TrackKind.VIDEO, enabled=False,
        clips=[
            Clip(id="clip_b", asset_id="asset_a1", timeline_start=0, source_in=0, source_out=60, name="b"),
            Clip(id="clip_g", asset_id="asset_a2", timeline_start=60, source_in=0, source_out=60, name="g"),
        ],
    )
    project = replace(
        phase12_project,
        sequences=[replace(sequence, tracks=[track], transitions=[
            Transition(id="tr_off", from_clip_id="clip_b", to_clip_id="clip_g", duration_frames=15),
        ])],
        active_sequence_id=sequence.id,
    )
    session = MltProjectCompiler(preview_width=320).compile(project)
    try:
        assert session.info.rendered_transition_ids == ()
        assert session.info.ignored_transition_ids == ("tr_off",)
        assert session.info.disabled_or_empty_track_ids == ("track_off",)
    finally:
        session.close()
