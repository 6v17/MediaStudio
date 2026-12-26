"""The compiler's layer graph for ClipTransforms: any number of them, on any tracks."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib

import numpy as np

from mediastudio.core.project import Clip, ClipTransform, Track, TrackKind, Transition
from mediastudio.engines.mlt.compiler import MltProjectCompiler

QUARTER = ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)


def _clip(project, clip_id):
    return next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == clip_id)


def _compile(project):
    return MltProjectCompiler(preview_width=320).compile(project)


def _rgba(session, frame, width=160, height=90):
    packet = session.render(frame, width, height)
    return np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4).copy()


def _center_corner(session, frame):
    image = _rgba(session, frame)
    h, w = image.shape[:2]
    return tuple(int(v) for v in image[h // 2, w // 2]), tuple(
        int(v) for v in image[int((h - 1) * 0.12), int((w - 1) * 0.12)]
    )


def _classify(rgba):
    r, g, b = rgba[:3]
    if b > 200 and 80 < g < 145 and r < 80:
        return "BLUE"
    if g > 130 and r < 100 and b < 130:
        return "GREEN"
    if 0 < r < 50 and 20 < g < 115 and 45 < b < 155 and b > g > r:
        return "BASE"
    if r < 8 and g < 8 and b < 8:
        return "BLACK"
    return str(rgba)


def _assert_alpha_255(session, frames):
    for frame in frames:
        assert np.unique(_rgba(session, frame)[..., 3]).tolist() == [255], frame


def _hashes(project, frames):
    session = MltProjectCompiler(preview_width=320).compile(project)
    try:
        return {f: hashlib.sha256(_rgba(session, f).tobytes()).hexdigest() for f in frames}
    finally:
        session.close()


def _assert_same(session, baseline_hashes, frames):
    for frame in frames:
        assert hashlib.sha256(_rgba(session, frame).tobytes()).hexdigest() == baseline_hashes[frame], frame


def test_compiled_v2_v3_and_bottom_transforms_match_affine_spike(phase12_project) -> None:
    unchanged = [0, 29, 30, 45, 59, 60, 75, 90, 119, 120, 130, 149, 150, 180, 239]
    baseline_hashes = _hashes(phase12_project, unchanged)

    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = QUARTER
    session = _compile(project)
    try:
        for frame in (30, 45, 75, 130, 149):
            assert _classify(_center_corner(session, frame)[0]) in ("BLUE", "GREEN")
        assert tuple(_classify(v) for v in _center_corner(session, 45)) == ("BLUE", "BASE")
        assert tuple(_classify(v) for v in _center_corner(session, 130)) == ("BLUE", "BASE")
        assert _classify(_center_corner(session, 75)[0]) == "GREEN"
        _assert_alpha_255(session, [30, 45, 75, 130, 149, 150])
        _assert_same(session, baseline_hashes, [0, 29, 60, 75, 90, 119, 150, 180, 239])
    finally:
        session.close()

    project = deepcopy(phase12_project)
    _clip(project, "clip_v3").transform = QUARTER
    session = _compile(project)
    try:
        assert tuple(_classify(v) for v in _center_corner(session, 75)) == ("GREEN", "BLUE")
        assert tuple(_classify(v) for v in _center_corner(session, 90)) == ("GREEN", "BLUE")
        _assert_alpha_255(session, [59, 60, 75, 90, 119, 120])
        _assert_same(session, baseline_hashes, [0, 29, 45, 59, 120, 130, 180, 239])
    finally:
        session.close()

    project = deepcopy(phase12_project)
    _clip(project, "clip_v1").transform = QUARTER
    session = _compile(project)
    try:
        assert tuple(_classify(v) for v in _center_corner(session, 0)) == ("BASE", "BLACK")
        assert tuple(_classify(v) for v in _center_corner(session, 180)) == ("BASE", "BLACK")
        _assert_alpha_255(session, [0, 15, 29, 30, 149, 150, 180, 239])
        _assert_same(session, baseline_hashes, [30, 45, 59, 60, 90, 119, 120, 130, 149])
    finally:
        session.close()


def test_only_video_track_and_disabled_middle_layer_semantics(phase12_project) -> None:
    project = deepcopy(phase12_project)
    for tid in ("track_v1", "track_v3"):
        next(t for t in project.sequences[0].tracks if t.id == tid).enabled = False
    baseline = _hashes(project, [0, 15, 150, 180, 239])
    _clip(project, "clip_v2").transform = QUARTER
    project.validate()
    session = _compile(project)
    try:
        assert tuple(_classify(v) for v in _center_corner(session, 45)) == ("BLUE", "BLACK")
        _assert_alpha_255(session, [30, 45, 75, 130, 149, 150])
        _assert_same(session, baseline, [0, 15, 150, 180, 239])
    finally:
        session.close()

    # With V2 disabled, transformed V3's current lower layer is V1 (not V2/blue).
    project = deepcopy(phase12_project)
    next(t for t in project.sequences[0].tracks if t.id == "track_v2").enabled = False
    _clip(project, "clip_v3").transform = QUARTER
    project.validate()
    session = _compile(project)
    try:
        assert tuple(_classify(v) for v in _center_corner(session, 90)) == ("GREEN", "BASE")
        _assert_alpha_255(session, [59, 60, 75, 90, 119, 120])
    finally:
        session.close()


def test_same_track_two_nonoverlap_transformed_clips(phase12_project) -> None:
    structure = deepcopy(phase12_project)
    track = next(t for t in structure.sequences[0].tracks if t.id == "track_v2")
    track.clips.append(Clip(id="clip_v2_late", asset_id="asset_a1", timeline_start=180,
                            source_in=0, source_out=30))
    unchanged = [0, 29, 60, 75, 90, 119, 150, 170, 215, 239]
    baseline_hashes = _hashes(structure, unchanged)
    project = deepcopy(structure)
    _clip(project, "clip_v2").transform = QUARTER
    _clip(project, "clip_v2_late").transform = QUARTER
    project.validate()
    session = _compile(project)
    try:
        assert tuple(_classify(v) for v in _center_corner(session, 45)) == ("BLUE", "BASE")
        assert tuple(_classify(v) for v in _center_corner(session, 130)) == ("BLUE", "BASE")
        assert tuple(_classify(v) for v in _center_corner(session, 185)) == ("BLUE", "BASE")
        _assert_alpha_255(session, [30, 45, 130, 149, 180, 185, 209, 210])
        _assert_same(session, baseline_hashes, [0, 29, 60, 75, 90, 119, 150, 170, 215, 239])
    finally:
        session.close()


def test_sequential_v2_then_v3_clip_scoped_transitions(phase12_project) -> None:
    structure = deepcopy(phase12_project)
    track_v2 = next(t for t in structure.sequences[0].tracks if t.id == "track_v2")
    track_v2.clips.append(Clip(id="clip_v2_cover", asset_id="asset_a1",
                               timeline_start=150, source_in=0, source_out=90))
    clip_v3 = _clip(structure, "clip_v3")
    clip_v3.timeline_start = 200
    clip_v3.source_in = 0
    clip_v3.source_out = 30
    baseline = _hashes(structure, [0, 29, 150, 180, 239])
    project = deepcopy(structure)
    _clip(project, "clip_v2").transform = QUARTER
    _clip(project, "clip_v3").transform = QUARTER
    project.validate()
    session = _compile(project)
    try:
        assert tuple(_classify(v) for v in _center_corner(session, 45)) == ("BLUE", "BASE")
        assert tuple(_classify(v) for v in _center_corner(session, 130)) == ("BLUE", "BASE")
        assert tuple(_classify(v) for v in _center_corner(session, 210)) == ("GREEN", "BLUE")
        _assert_alpha_255(session, [30, 45, 130, 149, 150, 199, 200, 210, 229, 230])
        # 150/180 have no transform active (V3 moved to 200); they match the original graph.
        _assert_same(session, baseline, [0, 29, 150, 180, 239])
    finally:
        session.close()

def _at(image, y: float, x: float) -> str:
    h, w = image.shape[:2]
    return _classify(tuple(int(v) for v in image[int((h - 1) * y), int((w - 1) * x)]))


def _corner_mean(image) -> tuple[float, float, float]:
    h, w = image.shape[:2]
    patch = image[int(h * 0.04) : int(h * 0.16), int(w * 0.04) : int(w * 0.16), :3].astype(float)
    return tuple(float(v) for v in patch.mean(axis=(0, 1)))


def test_two_transformed_clips_at_once_stack_by_track(phase12_project) -> None:
    """V2's small picture top right, V3's bottom left, both over V1 and beside each other."""
    lower = deepcopy(phase12_project)
    for track_id in ("track_v2", "track_v3"):
        next(t for t in lower.sequences[0].tracks if t.id == track_id).enabled = False
    project = deepcopy(phase12_project)
    _clip(project, "clip_v2").transform = ClipTransform(x=0.5, y=0.0, width=0.5, height=0.5)
    _clip(project, "clip_v3").transform = ClipTransform(x=0.0, y=0.5, width=0.5, height=0.5)
    project.validate()
    reference, session = _compile(lower), _compile(project)
    try:
        for frame in (20, 45, 75, 130, 180):   # neither, V2, both, V2, neither (V3 is [60,120))
            image, below = _rgba(session, frame), _rgba(reference, frame)
            h, w = image.shape[:2]
            clear_of_both = (
                (slice(0, h // 2 - 2), slice(0, w // 2 - 2)),        # top left
                (slice(h // 2 + 2, h), slice(w // 2 + 2, w)),        # bottom right
            )
            for part in clear_of_both:
                assert np.array_equal(image[part], below[part]), frame   # the bottom track, untouched
            if 30 <= frame < 150:
                assert _at(image, 0.25, 0.75) == "BLUE", frame
            if 60 <= frame < 120:
                assert _at(image, 0.75, 0.25) == "GREEN", frame
            _assert_alpha_255(session, [frame])
        for frame in (20, 180):   # with no small picture on screen, the frame is the plain one
            assert np.array_equal(_rgba(session, frame), _rgba(reference, frame)), frame
    finally:
        session.close()
        reference.close()


def test_a_transform_over_a_gap_in_the_track_below_shows_black(phase12_project) -> None:
    project = deepcopy(phase12_project)
    next(t for t in project.sequences[0].tracks if t.id == "track_v1").clips[0].timeline_start = 200
    _clip(project, "clip_v2").transform = QUARTER
    project.validate()
    session = _compile(project)
    try:
        assert tuple(_classify(v) for v in _center_corner(session, 45)) == ("BLUE", "BLACK")
        _assert_alpha_255(session, [30, 45, 149, 150])
    finally:
        session.close()


def test_a_transformed_clip_past_the_end_of_the_picture_track_shows_over_black(phase12_project) -> None:
    """The picture track stops at 20 frames; the blue clip above runs on to 150 and the rest is black under it."""
    project = deepcopy(phase12_project)
    v1 = next(t for t in project.sequences[0].tracks if t.id == "track_v1")
    v1.clips[0] = replace(v1.clips[0], source_out=20)
    _clip(project, "clip_v2").transform = QUARTER
    project.validate()
    session = _compile(project)
    try:
        assert tuple(_classify(v) for v in _center_corner(session, 10)) == ("BASE", "BASE")
        for frame in (45, 130):                        # V2 is up (30-150), V1 stopped at 20, V3 (60-120) is gone at 130
            assert tuple(_classify(v) for v in _center_corner(session, frame)) == ("BLUE", "BLACK"), frame
        assert _classify(_rgba(session, 160)[45, 80]) == "BLACK"    # nothing on any picture track: black, not a card
        _assert_alpha_255(session, [10, 45, 130, 160])
    finally:
        session.close()


def test_a_dissolve_below_a_transformed_clip_still_cross_fades(phase12_project) -> None:
    """The luma transition takes the upper roll's frames; the layer blends leave those to it."""
    sequence = phase12_project.sequences[0]
    tracks = [
        Track(id="track_dissolve", name="Dissolve", kind=TrackKind.VIDEO, clips=[
            Clip(id="clip_blue", asset_id="asset_a1", timeline_start=0, source_in=0, source_out=60),
            Clip(id="clip_green", asset_id="asset_a2", timeline_start=60, source_in=0, source_out=60),
        ]),
        Track(id="track_pip", name="PiP", kind=TrackKind.VIDEO, clips=[
            Clip(id="clip_pip", asset_id="asset_v1", timeline_start=0, source_in=0, source_out=120,
                 transform=QUARTER),
        ]),
    ]
    project = replace(
        phase12_project,
        sequences=[replace(sequence, tracks=tracks, transitions=[
            Transition(id="tr_dissolve", from_clip_id="clip_blue", to_clip_id="clip_green",
                       duration_frames=15),
        ])],
        active_sequence_id=sequence.id,
    )
    project.validate()
    session = _compile(project)
    try:
        blue = _corner_mean(_rgba(session, 30))
        mid = _corner_mean(_rgba(session, 52))   # inside the overlap [45, 60)
        green = _corner_mean(_rgba(session, 90))
        assert blue[2] > 190 and green[2] < 140
        assert green[2] + 15 < mid[2] < blue[2] - 15
        for frame in (30, 52, 90):
            assert _at(_rgba(session, frame), 0.5, 0.5) == "BASE"   # the small picture stays on top
        _assert_alpha_255(session, [30, 52, 90])
    finally:
        session.close()

