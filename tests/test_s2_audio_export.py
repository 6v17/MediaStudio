"""Phase 1.8.4-7B-2: real MLT S2 builder tests with caller-provided H.264 placeholders."""

from __future__ import annotations

from array import array
import copy
from dataclasses import replace
import hashlib
import math
from pathlib import Path
import shutil
import subprocess
import wave

import pytest

from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt.audio_export_plan import AudioExportMode, plan_audio_export
from mediastudio.engines.mlt.audio_export_s2 import (
    S2AudioGraphError,
    S2AudioGraphNotEligible,
    S2PlaceholderRejected,
    build_s2_audio_graph,
)


FPS = FrameRate(30, 1)


@pytest.fixture(scope="module")
def placeholder_240(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("s2-placeholder") / "black32_30_240.mp4"
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=32x32:r=30", "-frames:v", "240", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True, timeout=60)
    return path


def _tone(path: Path, frames: int, *, left: int = 5000, right: int = 3500, lf: int = 440, rf: int = 660) -> bytes:
    n = frames * 1600; samples = array("h")
    for i in range(n):
        samples.append(int(left * math.sin(2 * math.pi * lf * i / 48_000)))
        samples.append(int(right * math.sin(2 * math.pi * rf * i / 48_000)))
    raw = samples.tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48_000); w.writeframes(raw)
    return raw


def _asset(asset_id: str, path: Path, frames: int, *, kind: str = "audio", has_audio: bool = True, w: int = 0, h: int = 0) -> MediaAsset:
    return MediaAsset(id=asset_id, name=asset_id, path=str(path), duration_frames=frames, frame_rate=FPS, width=w, height=h, has_audio=has_audio, kind=kind)


def _clip(asset_id: str, clip_id: str, *, start: int, source_in: int, source_out: int) -> Clip:
    return Clip(id=clip_id, asset_id=asset_id, timeline_start=start, source_in=source_in, source_out=source_out)


def _project(assets: list[MediaAsset], tracks: list[Track]) -> Project:
    seq = Sequence(id="seq_s2", name="S2 fixture", frame_rate=FPS, width=1280, height=720, audio_sample_rate=48_000, tracks=tracks)
    return Project(id="project_s2", name="S2 fixture", settings=ProjectSettings(frame_rate=FPS), media_assets=assets, sequences=[seq], active_sequence_id=seq.id)


def _export_wav(graph, path: Path) -> tuple[wave._wave_params, bytes]:
    """Test-only consumer; production continuous export/session is 7C."""

    consumer = graph._mlt.Consumer(graph._profile, "avformat")
    try:
        assert consumer.is_valid()
        for key, value in {"target": str(path), "format": "wav", "acodec": "pcm_s16le", "ar": str(graph.info.audio_sample_rate), "ac": "2", "vn": "1", "real_time": "-1"}.items():
            assert consumer.set(key, value) == 0
        graph._tractor.set_speed(1.0); graph._tractor.seek(0)
        assert consumer.connect(graph._tractor) == 0
        assert int(consumer.run()) == 0
        consumer.stop()
    finally:
        consumer.stop()
        consumer = None
    with wave.open(str(path), "rb") as w:
        return w.getparams(), w.readframes(w.getnframes())


def _native_names(graph) -> list[str]:
    return [str(obj.get("mlt_service") or type(obj).__name__) for obj in graph._owned]


def _native_file_resources(graph) -> list[Path]:
    result = []
    for obj in graph._owned:
        resource = obj.get("resource")
        if resource and str(resource) not in ("black",):
            result.append(Path(str(resource)).resolve())
    return result


def _mix_oracle(total_frames: int, specs: list[tuple[bytes, int, int, int]]) -> bytes:
    acc = [0] * (total_frames * 1600 * 2)
    for raw, timeline_start, source_in, source_out in specs:
        a = array("h"); a.frombytes(raw[source_in * 6400:source_out * 6400]); start = timeline_start * 3200
        for i, value in enumerate(a):
            acc[start + i] += value
    return array("h", (max(-32768, min(32767, value)) for value in acc)).tobytes()


def test_real_phase12_s2_builder_uses_real_h264_only_and_matches_canonical_pcm(phase12_project, repo_root: Path, placeholder_240: Path, tmp_path: Path):
    p = phase12_project
    before = p.to_json()
    base_dir = repo_root / "samples" / "phase12"
    placeholder_hash = hashlib.sha256(placeholder_240.read_bytes()).hexdigest()
    placeholder_dir_before = sorted(x.name for x in placeholder_240.parent.iterdir())
    with build_s2_audio_graph(p, placeholder_path=placeholder_240, base_dir=base_dir) as graph:
        info = graph.info
        assert info.graph_kind == "s2_video_placeholder"
        assert info.audio_track_ids == ("track_a1", "track_a2")
        assert info.video_track_ids == ("track_v1", "track_v2", "track_v3")
        assert info.audio_clip_count == 2 and info.video_placeholder_clip_count == 3
        assert info.original_video_clip_count_replaced == 3
        assert info.audio_mix_transition_count == 1
        assert info.has_video_graph is True and info.has_color_background is True
        assert info.uses_color_as_placeholder is False
        assert info.placeholder.codec == "h264" and info.placeholder.has_audio is False
        assert info.placeholder.variable_frame_rate is False
        assert info.placeholder.fps_num == 30 and info.placeholder.fps_den == 1
        assert info.placeholder.frames >= 240 and info.placeholder.mlt_length_frames >= 240
        assert info.placeholder.sha256 == placeholder_hash
        names = _native_names(graph)
        assert names.count("color") == 1 and names.count("mix") == 1
        resources = _native_file_resources(graph)
        # Original pure-video v1_base is never opened; AV video clips V2/V3 are not opened again.
        assert not any(path.name == "v1_base.mp4" for path in resources)
        assert sum(path.name == "a1_blue_440.mp4" for path in resources) == 1
        assert sum(path.name == "a2_green_660.mp4" for path in resources) == 1
        assert sum(path.resolve() == placeholder_240.resolve() for path in resources) == 3
        params, raw = _export_wav(graph, tmp_path / "s2_phase12.wav")
        assert (params.nchannels, params.sampwidth, params.framerate, params.nframes) == (2, 2, 48_000, 384_000)
        assert len(raw) == 1_536_000
        assert hashlib.sha256(raw).hexdigest() == "22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653"
        assert p.to_json() == before
    assert graph.closed and graph._tractor is None and graph._owned == []
    assert sorted(x.name for x in placeholder_240.parent.iterdir()) == placeholder_dir_before
    assert hashlib.sha256(placeholder_240.read_bytes()).hexdigest() == placeholder_hash


def test_s2_builder_preserves_audio_trims_gaps_overlaps_and_excludes_av_track_embedded_audio(placeholder_240: Path, tmp_path: Path):
    a = tmp_path / "a.wav"; b = tmp_path / "b.wav"; raw_a = _tone(a, 120); raw_b = _tone(b, 90, left=4000, right=3000, lf=330, rf=550)
    av = Path(__file__).resolve().parents[1] / "samples" / "phase12" / "a1_blue_440.mp4"
    assets = [_asset("a", a, 120), _asset("b", b, 90), _asset("orig_av", av, 240, kind="video", has_audio=True, w=320, h=180)]
    tracks = [
        Track(id="orig_video_av", name="orig video with AAC embedded", kind=TrackKind.VIDEO, clips=[_clip("orig_av", "v1", start=10, source_in=30, source_out=100)]),
        Track(id="ta", name="ta", kind=TrackKind.AUDIO, clips=[
            _clip("a", "a1", start=0, source_in=10, source_out=50),
            _clip("a", "a2", start=45, source_in=60, source_out=75),  # gap40..44, overlaps b at45..59
        ]),
        Track(id="tb", name="tb", kind=TrackKind.AUDIO, clips=[_clip("b", "b1", start=15, source_in=0, source_out=60)]),
    ]
    p = _project(assets, tracks)
    expected = _mix_oracle(80, [(raw_a, 0, 10, 50), (raw_a, 45, 60, 75), (raw_b, 15, 0, 60)])  # 80 frames incl tail silence after audio ends75
    assert plan_audio_export(p, check_files=True).mode is AudioExportMode.S2_VIDEO_PLACEHOLDER
    with build_s2_audio_graph(p, placeholder_path=placeholder_240, base_dir=tmp_path) as graph:
        assert graph.info.audio_track_ids == ("ta", "tb")
        assert graph.info.video_track_ids == ("orig_video_av",)
        assert graph.info.audio_clip_count == 3 and graph.info.video_placeholder_clip_count == 1
        assert graph.info.original_video_clip_count_replaced == 1
        assert graph.info.audio_mix_transition_count == 1
        resources = _native_file_resources(graph)
        assert not any(path.resolve() == av.resolve() for path in resources), "original AV video must not be opened on S2 video placeholder track"
        assert sum(path.resolve() == placeholder_240.resolve() for path in resources) == 1
        params, raw = _export_wav(graph, tmp_path / "s2_trim_mix.wav")
        assert params.nframes == 128_000 and len(raw) == 512_000
        assert raw == expected


@pytest.mark.parametrize("bad_kind", ["missing", "has_audio", "too_short", "wrong_fps", "not_h264"])
def test_s2_placeholder_is_validated_and_never_generated_by_builder(phase12_project, repo_root: Path, placeholder_240: Path, tmp_path: Path, bad_kind: str):
    av = repo_root / "samples" / "phase12" / "a1_blue_440.mp4"
    ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
    if bad_kind == "missing": bad = tmp_path / "does_not_exist.mp4"; expected = "missing_file"
    elif bad_kind == "has_audio": bad = av; expected = "has_audio"
    elif bad_kind == "too_short":
        bad = tmp_path / "short30.mp4"; subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", "30", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(bad)], check=True, timeout=60); expected = "too_short"
    elif bad_kind == "wrong_fps":
        bad = tmp_path / "fps25_240.mp4"; subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=25", "-frames:v", "240", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(bad)], check=True, timeout=60); expected = "fps_mismatch"
    else:
        bad = tmp_path / "mpeg4_240.mp4"; subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", "240", "-an", "-c:v", "mpeg4", "-q:v", "3", str(bad)], check=True, timeout=60); expected = "not_h264"
    before = set(tmp_path.iterdir())
    with pytest.raises(S2PlaceholderRejected) as exc:
        build_s2_audio_graph(phase12_project, placeholder_path=bad, base_dir=repo_root / "samples" / "phase12")
    assert exc.value.code == expected
    assert set(tmp_path.iterdir()) == before  # rejection never generates/caches a replacement


def test_s2_builder_refuses_s1_silent_and_unsupported_plans(phase12_project, repo_root: Path, placeholder_240: Path, tmp_path: Path):
    base_dir = repo_root / "samples" / "phase12"
    s1 = copy.deepcopy(phase12_project); s1.sequences[0].tracks = [t for t in s1.sequences[0].tracks if t.kind is TrackKind.AUDIO]
    with pytest.raises(S2AudioGraphNotEligible) as e1:
        build_s2_audio_graph(s1, placeholder_path=placeholder_240, base_dir=base_dir)
    assert e1.value.plan.mode is AudioExportMode.S1_AUDIO_ONLY
    silent = copy.deepcopy(phase12_project); silent.sequences[0].tracks = [t for t in silent.sequences[0].tracks if t.kind is TrackKind.VIDEO]
    with pytest.raises(S2AudioGraphNotEligible) as e2:
        build_s2_audio_graph(silent, placeholder_path=placeholder_240, base_dir=base_dir)
    assert e2.value.plan.mode is AudioExportMode.SILENT
    missing = copy.deepcopy(phase12_project); missing.sequences[0].tracks[0].clips[0].asset_id = "asset_missing"
    with pytest.raises(S2AudioGraphNotEligible) as e3:
        build_s2_audio_graph(missing, placeholder_path=placeholder_240, base_dir=base_dir)
    assert e3.value.plan.mode is AudioExportMode.UNSUPPORTED


def test_s2_builder_audio_metadata_failure_releases_partial_graph_and_recovers(tmp_path: Path, placeholder_240: Path):
    wav = tmp_path / "actual30.wav"; _tone(wav, 30)
    video = Path(__file__).resolve().parents[1] / "samples" / "v1_base.mp4"
    assets = [_asset("audio", wav, 29), _asset("origvideo", video, 240, kind="video", has_audio=False, w=1280, h=720)]
    tracks = [Track(id="v", name="v", kind=TrackKind.VIDEO, clips=[_clip("origvideo", "vc", start=0, source_in=0, source_out=30)]), Track(id="a", name="a", kind=TrackKind.AUDIO, clips=[_clip("audio", "ac", start=0, source_in=0, source_out=29)])]
    # Audio metadata mismatch creates a 29-frame sequence, placeholder must cover it.
    bad = _project(assets, tracks)
    assert plan_audio_export(bad, check_files=True).mode is AudioExportMode.S2_VIDEO_PLACEHOLDER
    with pytest.raises(S2AudioGraphError, match="metadata mismatch"):
        build_s2_audio_graph(bad, placeholder_path=placeholder_240, base_dir=tmp_path)
    good = copy.deepcopy(bad); good.media_assets[0] = replace(good.media_assets[0], duration_frames=30); good.sequences[0].tracks[1].clips[0].source_out = 30
    with build_s2_audio_graph(good, placeholder_path=placeholder_240, base_dir=tmp_path) as graph:
        params, _ = _export_wav(graph, tmp_path / "s2_recovered.wav")
        assert params.nframes == 48_000
