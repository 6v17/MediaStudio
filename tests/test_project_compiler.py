"""Phase 1.2: canonical Project/Sequence -> MLT multi-track graph tests."""

from __future__ import annotations

import copy
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess

import numpy as np
import pytest

from mediastudio.core.media_engine import FramePacket
from mediastudio.core.project import (
    Clip,
    FrameRate,
    MediaAsset,
    Project,
    ProjectValidationError,
    Sequence,
    Track,
    TrackKind,
)
from mediastudio.engines.mlt.compiler import (
    CompiledProjectInfo,
    MltProjectCompiler,
    MltProjectSession,
    ProjectCompileError,
)


def rgba(packet: FramePacket) -> np.ndarray:
    return np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4)


def center_rgb(packet: FramePacket) -> np.ndarray:
    image = rgba(packet)
    h, w = image.shape[:2]
    return image[int(h * 0.35) : int(h * 0.65), int(w * 0.40) : int(w * 0.60), :3].astype(np.float32).mean(axis=(0, 1))


def assert_color(packet: FramePacket, expected: str) -> None:
    image = rgba(packet)
    assert np.unique(image[..., 3]).tolist() == [255]
    r, g, b = [float(v) for v in center_rgb(packet)]
    if expected == "blue":
        assert b > 200 and 80 < g < 140 and r < 70, (r, g, b)
    elif expected == "green":
        assert g > 140 and r < 90 and b < 120, (r, g, b)
    elif expected == "base":
        assert 0 < r < 40 and 30 < g < 105 and 60 < b < 140 and b > g > r, (r, g, b)
    elif expected == "black":
        assert r == 0 and g == 0 and b == 0, (r, g, b)
    else:
        raise AssertionError(expected)


@pytest.fixture
def compiled(phase12_project: Project):
    session = MltProjectCompiler().compile(phase12_project)
    yield session
    session.close()


def test_compile_info_maps_canonical_tracks_to_audio_first_mlt_graph(
    compiled: MltProjectSession,
) -> None:
    info = compiled.info
    assert isinstance(info, CompiledProjectInfo)
    assert (info.project_id, info.sequence_id) == ("project_p12", "seq_p12")
    assert (info.width, info.height, info.fps_num, info.fps_den) == (1280, 720, 30, 1)
    assert (info.preview_width, info.preview_height, info.total_frames) == (960, 540, 240)
    assert info.audio_sample_rate == 48_000 and info.runtime_version == "7.42.0" and info.binding_version == "7.42.0"
    assert info.has_audio and info.audio_track_count == 2
    # Audio buses first (indices 0,1); index 2 is synthetic black background;
    # canonical video layers follow bottom->top (V1,V2,V3).
    assert [(t.track_id, t.kind, t.mlt_track_index) for t in info.tracks] == [
        ("track_a1", "audio", 0),
        ("track_a2", "audio", 1),
        ("track_v1", "video", 3),
        ("track_v2", "video", 4),
        ("track_v3", "video", 5),
    ]
    assert info.background_track_index == 2
    assert info.audio_mix_transition_count == 1
    assert info.ignored_transition_ids == () and info.disabled_or_empty_track_ids == ()


def test_three_video_tracks_layering_priority_gap_fallback_and_trim_bounds(
    compiled: MltProjectSession,
) -> None:
    # V1 base is full length. V2 blue covers [30,150). V3 green covers [60,120).
    # Highest active video layer wins; when V3 ends, V2 becomes visible again.
    expected = {
        0: "base", 29: "base",
        30: "blue", 59: "blue",
        60: "green", 89: "green", 90: "green", 119: "green",
        120: "blue", 149: "blue",
        150: "base", 239: "base",
    }
    for position, color in expected.items():
        packet = compiled.render(position)
        assert packet.position == position and (packet.width, packet.height) == (960, 540)
        assert_color(packet, color)
    assert compiled.render(99_999).position == 239
    assert compiled.render(-10).position == 0


def test_synthetic_black_background_gaps_and_disabled_tracks(
    primary_video: Path, tmp_path: Path
) -> None:
    fps = FrameRate(30, 1)
    asset = MediaAsset(id="asset_v1", name="V1", path=str(primary_video), duration_frames=240, frame_rate=fps, width=1280, height=720)
    track = Track(
        id="track_v1", name="V1", kind=TrackKind.VIDEO,
        clips=[Clip(id="clip_late", asset_id="asset_v1", timeline_start=10, source_in=0, source_out=10)],
    )
    project = Project(
        id="project_gap", name="Gap", media_assets=[asset],
        sequences=[Sequence(id="seq_gap", name="Gap", frame_rate=fps, width=1280, height=720, tracks=[track])],
        active_sequence_id="seq_gap",
    )
    session = MltProjectCompiler().compile(project)
    try:
        assert session.info.total_frames == 20
        assert_color(session.render(0), "black")
        assert_color(session.render(9), "black")
        assert_color(session.render(10), "base")
        assert_color(session.render(19), "base")
    finally:
        session.close()

    track.enabled = False
    session = MltProjectCompiler().compile(project)
    try:
        assert session.info.total_frames == 20
        assert session.info.tracks == ()
        assert session.info.background_track_index == 0
        assert session.info.disabled_or_empty_track_ids == ("track_v1",)
        for position in (0, 10, 19):
            assert_color(session.render(position), "black")
    finally:
        session.close()


def test_source_in_out_are_native_asset_frames_and_timeline_start_places_clip(
    overlay_video: Path,
) -> None:
    fps = FrameRate(30, 1)
    asset = MediaAsset(id="asset_gradient", name="Gradient", path=str(overlay_video), duration_frames=240, frame_rate=fps, width=640, height=360)

    def project_for(clip: Clip) -> Project:
        return Project(
            id="project_trim", name="Trim", media_assets=[asset],
            sequences=[Sequence(id="seq_trim", name="Trim", frame_rate=fps, width=1280, height=720, tracks=[Track(id="track_v", name="V1", kind=TrackKind.VIDEO, clips=[clip])])],
            active_sequence_id="seq_trim",
        )

    reference = MltProjectCompiler().compile(
        project_for(Clip(id="clip_full", asset_id="asset_gradient", timeline_start=0, source_in=0, source_out=240))
    )
    trimmed = MltProjectCompiler().compile(
        project_for(Clip(id="clip_part", asset_id="asset_gradient", timeline_start=10, source_in=60, source_out=120))
    )
    try:
        assert trimmed.info.total_frames == 70
        # timeline frame 10 displays exactly native source frame 60.
        assert trimmed.render(10).rgba == reference.render(60).rgba
        # right edge is exclusive: the last displayed source frame is 119.
        assert trimmed.render(69).rgba == reference.render(119).rgba
        assert trimmed.render(0).rgba != reference.render(0).rgba  # black background, not source frame 0
        assert_color(trimmed.render(0), "black")
        assert trimmed.render(9).rgba != reference.render(60).rgba
        assert trimmed.render(10).rgba != trimmed.render(0).rgba
    finally:
        reference.close()
        trimmed.close()


def test_random_seek_and_repeated_render_are_deterministic(compiled: MltProjectSession) -> None:
    rng = np.random.default_rng(1234)
    first = compiled.render(60).rgba
    for target in [0, 239, 120, 149, 150, 30, 60, 60] + rng.integers(0, 240, size=60).tolist():
        packet = compiled.render(target)
        assert packet.position == target and len(packet.rgba) == 960 * 540 * 4
        assert packet.rgba[3] == 255  # first RGBA pixel alpha
    assert compiled.render(60).rgba == first


def test_compiler_renders_example_transition_as_dissolve(repo_root: Path) -> None:
    docs = repo_root / "docs"
    project = Project.load(docs / "project-model.example.json", check_files=True)
    session = MltProjectCompiler().compile(project, base_dir=docs)
    try:
        assert session.info.total_frames == 240
        # The example's 12-frame dissolve between clip_intro and clip_outro renders.
        assert session.info.rendered_transition_ids == ("transition_intro_outro",)
        assert session.info.ignored_transition_ids == ()
        assert session.info.audio_track_count == 1
        assert session.info.audio_mix_transition_count == 0
        # The example carries burned subtitles and a dialogue clip with its own volume.
        assert session.info.has_subtitles is True
        assert session.info.decoders_opened == 4
        # Duration does not shrink and the V1 outro is still there.
        assert session.render(0).rgba != session.render(180).rgba
        # The dissolve overlaps [108, 120): mid-overlap looks like neither neighbour.
        solo_before = session.render(100).rgba
        solo_after = session.render(130).rgba
        mid = session.render(114).rgba
        assert mid != solo_before and mid != solo_after
        assert session.render(100).rgba == solo_before  # outside the overlap, untouched
    finally:
        session.close()


def test_compiler_reports_empty_missing_metadata_mismatch_and_unknown_sequence(
    phase12_project: Project, primary_video: Path, tmp_path: Path
) -> None:
    compiler = MltProjectCompiler()
    with pytest.raises(ProjectCompileError, match="unknown sequence_id"):
        compiler.compile(phase12_project, sequence_id="missing")

    empty = copy.deepcopy(phase12_project)
    empty.sequences[0].tracks = []
    with pytest.raises(ProjectCompileError, match="no clips"):
        compiler.compile(empty)

    missing = copy.deepcopy(phase12_project)
    missing.media_assets[0] = replace(missing.media_assets[0], path=str(tmp_path / "missing.mp4"))
    with pytest.raises(ProjectValidationError, match="media_missing"):
        compiler.compile(missing)

    # Model says 200 frames but the real file has 240: fail instead of silently
    # truncating or letting MLT read beyond metadata.
    fps = FrameRate(30, 1)
    bad_metadata = Project(
        id="project_bad_metadata", name="Bad metadata",
        media_assets=[MediaAsset(id="asset_v1", name="V1", path=str(primary_video), duration_frames=200, frame_rate=fps, width=1280, height=720)],
        sequences=[Sequence(id="seq_bad", name="Bad", frame_rate=fps, width=1280, height=720, tracks=[Track(id="track_v1", name="V1", kind=TrackKind.VIDEO, clips=[Clip(id="clip_v1", asset_id="asset_v1", timeline_start=0, source_in=0, source_out=200)])])],
        active_sequence_id="seq_bad",
    )
    bad_metadata.validate()
    with pytest.raises(ProjectCompileError, match="metadata mismatch.*duration_frames=200.*240"):
        compiler.compile(bad_metadata)


def _ffprobe_json(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        pytest.skip("ffprobe is required")
    raw = subprocess.run(
        [ffprobe, "-v", "error", "-count_frames", "-show_entries", "stream=index,codec_name,codec_type,width,height,r_frame_rate,nb_read_frames,sample_rate,channels,duration:format=duration,size", "-of", "json", str(path)],
        capture_output=True, check=True,
    ).stdout
    return json.loads(raw.decode("utf-8"))


def _decode_audio(path: Path) -> np.ndarray:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required")
    raw = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "2", "-ar", "48000", "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2)


def _tone_magnitude(window: np.ndarray, frequency: float) -> float:
    spectrum = np.abs(np.fft.rfft(window * np.hanning(len(window))))
    frequencies = np.fft.rfftfreq(len(window), 1 / 48000)
    return float(spectrum[np.argmin(np.abs(frequencies - frequency))])


def test_canonical_export_is_full_h264_aac_with_both_tones_mixed(
    compiled: MltProjectSession, tmp_path: Path
) -> None:
    # Exercise non-monotonic preview pulls before export (including last frame).
    for position in (0, 60, 120, 239, 30):
        compiled.render(position)
    out = tmp_path / "phase12_mix.mp4"
    assert compiled.export(out) == 0
    assert out.stat().st_size > 300_000
    probe = _ffprobe_json(out)
    streams = {stream["codec_type"]: stream for stream in probe["streams"]}
    assert set(streams) == {"video", "audio"}
    video, audio = streams["video"], streams["audio"]
    assert video["codec_name"] == "h264" and video["r_frame_rate"] == "30/1"
    assert (int(video["width"]), int(video["height"]), int(video["nb_read_frames"])) == (1280, 720, 240)
    assert audio["codec_name"] == "aac" and audio["sample_rate"] == "48000" and audio["channels"] == 2
    assert float(probe["format"]["duration"]) == pytest.approx(8.0, abs=0.05)

    samples = _decode_audio(out)
    assert len(samples) == 384_000 and np.isfinite(samples).all()
    # Windows 0.25/0.75 s: only A1 (440 Hz). 1.25..4.8 s: A1+A2 overlap.
    # 5.25..7.5 s: only A1 again. Tone magnitudes must both be present in the
    # overlap and the summed peak/RMS must be larger than either solo region.
    solo_mags, mixed_mags = [], []
    for t in (0.25, 0.75, 5.25, 6.0, 7.5):
        window = samples[int(t * 48000) : int(t * 48000) + 4800, 0]
        m440, m660 = _tone_magnitude(window, 440), _tone_magnitude(window, 660)
        assert m440 > 20 and m660 < 3, (t, m440, m660)
        solo_mags.append((m440, m660))
    for t in (1.25, 2.0, 3.0, 4.0, 4.8):
        window = samples[int(t * 48000) : int(t * 48000) + 4800, 0]
        m440, m660 = _tone_magnitude(window, 440), _tone_magnitude(window, 660)
        assert m440 > 20 and m660 > 20, (t, m440, m660)
        mixed_mags.append((m440, m660))
    mixed = samples[int(1.25 * 48000) : int(4.8 * 48000), 0]
    solo = samples[int(0.25 * 48000) : int(0.75 * 48000), 0]
    assert float(np.abs(mixed).max()) > 1.6 * float(np.abs(solo).max())
    assert float(np.sqrt(np.mean(mixed ** 2))) > 1.25 * float(np.sqrt(np.mean(solo ** 2)))

    # Export after reaching EOF must work a second time (speed state reset).
    second = tmp_path / "phase12_second.mp4"
    assert compiled.export(second) == 0
    assert second.stat().st_size > 300_000
    assert _ffprobe_json(second)["streams"][0]["codec_type"] == "video"


def test_video_only_canonical_export_has_no_audio_stream(
    overlay_video: Path, tmp_path: Path
) -> None:
    fps = FrameRate(30, 1)
    asset = MediaAsset(id="asset_v2", name="Gradient", path=str(overlay_video), duration_frames=240, frame_rate=fps, width=640, height=360)
    project = Project(
        id="project_video_only", name="Video only", media_assets=[asset],
        sequences=[Sequence(id="seq_v", name="V", frame_rate=fps, width=1280, height=720, tracks=[Track(id="track_v", name="V1", kind=TrackKind.VIDEO, clips=[Clip(id="clip_v", asset_id="asset_v2", timeline_start=0, source_in=0, source_out=30)])])],
        active_sequence_id="seq_v",
    )
    session = MltProjectCompiler().compile(project)
    try:
        assert not session.info.has_audio and session.info.audio_mix_transition_count == 0
        out = tmp_path / "video_only.mp4"
        assert session.export(out) == 0
        probe = _ffprobe_json(out)
        assert [stream["codec_type"] for stream in probe["streams"]] == ["video"]
        assert int(probe["streams"][0]["nb_read_frames"]) == 30
        assert float(probe["format"]["duration"]) == pytest.approx(1.0, abs=0.05)
    finally:
        session.close()


def test_three_audio_tracks_chain_additively_through_two_mix_transitions(
    phase12_project: Project, tmp_path: Path
) -> None:
    project = copy.deepcopy(phase12_project)
    project.sequences[0].tracks.append(
        Track(
            id="track_a3", name="A3", kind=TrackKind.AUDIO,
            clips=[Clip(id="clip_a3", asset_id="asset_a1", timeline_start=60, source_in=0, source_out=60)],
        )
    )
    session = MltProjectCompiler().compile(project)
    try:
        assert session.info.audio_track_count == 3
        assert session.info.audio_mix_transition_count == 2
        out = tmp_path / "three_audio.mp4"
        assert session.export(out) == 0
        samples = _decode_audio(out)
        # [60,120) has A1 440 + A2 660 + A3 440: the 440 bin doubles relative
        # to the two-track overlap while 660 stays at its original strength.
        extra = samples[int(2.5 * 48000) : int(2.5 * 48000) + 4800, 0]
        regular = samples[int(1.25 * 48000) : int(1.25 * 48000) + 4800, 0]
        assert _tone_magnitude(extra, 440) > 1.7 * _tone_magnitude(regular, 440)
        assert _tone_magnitude(extra, 660) == pytest.approx(_tone_magnitude(regular, 660), rel=0.15)
        assert float(np.abs(extra).max()) > 1.35 * float(np.abs(regular).max())
        # After A3 ends at frame 120 the mix returns to the normal 440+660 level.
        after = samples[int(4.5 * 48000) : int(4.5 * 48000) + 4800, 0]
        assert _tone_magnitude(after, 440) == pytest.approx(_tone_magnitude(regular, 440), rel=0.15)
    finally:
        session.close()
