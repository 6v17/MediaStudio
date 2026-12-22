"""Phase 1.8.4-7B-1: real MLT independent S1 builder tests (no Host/Feeder)."""

from __future__ import annotations

from array import array
import copy
from dataclasses import replace
import hashlib
import math
from pathlib import Path
import wave

import pytest

from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt.audio_export_plan import AudioExportMode, AudioExportReason, plan_audio_export
from mediastudio.engines.mlt.audio_export_s1 import (
    S1AudioGraphError,
    S1AudioGraphNotEligible,
    build_s1_audio_graph,
)


FPS = FrameRate(30, 1)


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
    seq = Sequence(id="seq_s1", name="S1 fixture", frame_rate=FPS, width=1280, height=720, audio_sample_rate=48_000, tracks=tracks)
    return Project(id="project_s1", name="S1 fixture", settings=ProjectSettings(frame_rate=FPS), media_assets=assets, sequences=[seq], active_sequence_id=seq.id)


def _export_wav(graph, path: Path) -> tuple[wave._wave_params, bytes]:
    """Test-only MLT consumer driver; production continuous export/session is 7C."""

    consumer = graph._mlt.Consumer(graph._profile, "avformat")
    try:
        assert consumer.is_valid()
        settings = {"target": str(path), "format": "wav", "acodec": "pcm_s16le", "ar": str(graph.info.audio_sample_rate), "ac": "2", "vn": "1", "real_time": "-1"}
        for key, value in settings.items():
            assert consumer.set(key, value) == 0
        graph._tractor.set_speed(1.0)
        graph._tractor.seek(0)
        assert consumer.connect(graph._tractor) == 0
        rc = int(consumer.run())
        stop = consumer.stop()
        assert rc == 0 and str(stop) in ("0", "None")
    finally:
        consumer.stop()
        consumer = None
    with wave.open(str(path), "rb") as w:
        params = w.getparams(); raw = w.readframes(w.getnframes())
    return params, raw


def _graph_native_names(graph) -> list[str]:
    return [str(obj.get("mlt_service") or type(obj).__name__) for obj in graph._owned]


def _mix_oracle(total_frames: int, specs: list[tuple[bytes, int, int, int]]) -> bytes:
    """specs=(raw WAV bytes, timeline_start, source_in, source_out), 30fps/48k stereo PCM."""

    acc = [0] * (total_frames * 1600 * 2)
    for raw, timeline_start, source_in, source_out in specs:
        a = array("h"); a.frombytes(raw[source_in * 6400:source_out * 6400]); start = timeline_start * 3200
        for i, value in enumerate(a):
            acc[start + i] += value
    return array("h", (max(-32768, min(32767, value)) for value in acc)).tobytes()


def test_s1_builder_is_audio_only_without_color_background_and_pcm_matches_known_source(tmp_path: Path):
    wav = tmp_path / "known.wav"; expected = _tone(wav, 30)
    p = _project([_asset("asset_wav", wav, 30)], [Track(id="track_audio", name="track_audio", kind=TrackKind.AUDIO, clips=[_clip("asset_wav", "clip_wav", start=0, source_in=0, source_out=30)])])
    original_json = p.to_json()
    assert plan_audio_export(p, check_files=True).mode is AudioExportMode.S1_AUDIO_ONLY
    with build_s1_audio_graph(p, base_dir=tmp_path) as graph:
        assert graph.info.graph_kind == "s1_audio_only"
        assert graph.info.audio_track_ids == ("track_audio",)
        assert graph.info.clip_count == 1 and graph.info.audio_mix_transition_count == 0
        assert graph.info.has_video_graph is False and graph.info.has_color_background is False
        assert graph.info.total_frames == 30 and graph.info.audio_sample_rate == 48_000
        assert graph.info.ignored_transition_ids == ()
        names = _graph_native_names(graph)
        assert "color" not in names and "mix" not in names
        assert "tractor" in names and "Playlist" in names
        assert graph.plan.source_digest and graph.plan.runtime_preconditions == ("decode_profile_authorized",)
        params, raw = _export_wav(graph, tmp_path / "s1_single.wav")
        assert (params.nchannels, params.sampwidth, params.framerate, params.nframes) == (2, 2, 48_000, 48_000)
        assert raw == expected
        assert len(raw) == 192_000 and p.to_json() == original_json
    assert graph.closed and graph._tractor is None and graph._owned == []
    graph.close()  # idempotent


def test_s1_builder_multitrack_gaps_trims_overlaps_match_independent_arithmetic_oracle(tmp_path: Path):
    a = tmp_path / "a.wav"; b = tmp_path / "b.wav"; c = tmp_path / "c.wav"
    raw_a = _tone(a, 120, left=5000, right=3500, lf=440, rf=660)
    raw_b = _tone(b, 90, left=4000, right=3000, lf=330, rf=550)
    raw_c = _tone(c, 60, left=2000, right=1500, lf=220, rf=775)
    assets = [_asset("a", a, 120), _asset("b", b, 90), _asset("c", c, 60)]
    tracks = [
        Track(id="ta", name="ta", kind=TrackKind.AUDIO, clips=[
            _clip("a", "a1", start=0, source_in=10, source_out=50),
            _clip("a", "a2", start=45, source_in=60, source_out=75),  # internal gap 40..44, overlaps b/c at45..59
        ]),
        Track(id="tb", name="tb", kind=TrackKind.AUDIO, clips=[_clip("b", "b1", start=15, source_in=0, source_out=60)]),
        Track(id="tc", name="tc", kind=TrackKind.AUDIO, clips=[_clip("c", "c1", start=30, source_in=5, source_out=50)]),
    ]
    p = _project(assets, tracks); expected = _mix_oracle(75, [(raw_a, 0, 10, 50), (raw_a, 45, 60, 75), (raw_b, 15, 0, 60), (raw_c, 30, 5, 50)])
    with build_s1_audio_graph(p, base_dir=tmp_path) as graph:
        assert graph.info.audio_track_ids == ("ta", "tb", "tc")
        assert graph.info.clip_count == 4 and graph.info.audio_mix_transition_count == 2
        names = _graph_native_names(graph)
        assert names.count("mix") == 2 and "color" not in names
        params, raw = _export_wav(graph, tmp_path / "s1_three.wav")
        assert params.nframes == 120_000 and raw == expected and len(raw) == 480_000
        assert max(abs(v) for v in array("h", raw)) == 9214  # low-amplitude arithmetic oracle, no saturation
    # Reordering enabled audio tracks must not change additive mix result.
    p2 = copy.deepcopy(p); p2.sequences[0].tracks = [p2.sequences[0].tracks[2], p2.sequences[0].tracks[0], p2.sequences[0].tracks[1]]
    with build_s1_audio_graph(p2, base_dir=tmp_path) as reordered:
        assert reordered.info.audio_track_ids == ("tc", "ta", "tb")
        params2, raw2 = _export_wav(reordered, tmp_path / "s1_reordered.wav")
        assert params2.nframes == 120_000 and raw2 == expected
    # Disabling the middle track removes it from both graph and reference sum.
    disabled = copy.deepcopy(p); disabled.sequences[0].tracks[1].enabled = False
    expected_ac = _mix_oracle(75, [(raw_a, 0, 10, 50), (raw_a, 45, 60, 75), (raw_c, 30, 5, 50)])
    with build_s1_audio_graph(disabled, base_dir=tmp_path) as without_b:
        assert without_b.info.audio_track_ids == ("ta", "tc") and without_b.info.clip_count == 3
        assert without_b.info.audio_mix_transition_count == 1
        _, raw_ac = _export_wav(without_b, tmp_path / "s1_disabled.wav")
        assert raw_ac == expected_ac


def test_s1_builder_keeps_av_source_audio_stream_and_known_canonical_pcm(repo_root: Path, tmp_path: Path):
    av = repo_root / "samples" / "phase12" / "a1_blue_440.mp4"
    asset = _asset("av_audio", av, 240, kind="video", has_audio=True, w=320, h=180)
    p = _project([asset], [Track(id="audio_only_track", name="audio_only_track", kind=TrackKind.AUDIO, clips=[_clip("av_audio", "av_clip", start=0, source_in=0, source_out=240)])])
    with build_s1_audio_graph(p, base_dir=av.parent) as graph:
        assert graph.info.audio_track_ids == ("audio_only_track",)
        assert "color" not in _graph_native_names(graph)
        params, raw = _export_wav(graph, tmp_path / "s1_av.wav")
        assert params.nframes == 384_000 and len(raw) == 1_536_000
        assert hashlib.sha256(raw).hexdigest() == "9be0623d1df79ae9d678f841e9a9922175a028c5d924bb63364b533ba74c8529"


def test_s1_builder_rejects_s2_silent_and_unsupported_plans_without_building(phase12_project, repo_root: Path, tmp_path: Path):
    with pytest.raises(S1AudioGraphNotEligible) as s2_error:
        build_s1_audio_graph(phase12_project, base_dir=repo_root / "samples" / "phase12")
    assert s2_error.value.plan.mode is AudioExportMode.S2_VIDEO_PLACEHOLDER
    assert s2_error.value.plan.reason is AudioExportReason.S2_REAL_VIDEO
    silent = copy.deepcopy(phase12_project)
    silent.sequences[0].tracks = [t for t in silent.sequences[0].tracks if t.kind is TrackKind.VIDEO]
    with pytest.raises(S1AudioGraphNotEligible) as silent_error:
        build_s1_audio_graph(silent, base_dir=repo_root / "samples" / "phase12")
    assert silent_error.value.plan.mode is AudioExportMode.SILENT
    missing = _project([_asset("missing", tmp_path / "does_not_exist.wav", 30)], [Track(id="ta", name="ta", kind=TrackKind.AUDIO, clips=[_clip("missing", "c", start=0, source_in=0, source_out=30)])])
    with pytest.raises(S1AudioGraphNotEligible) as invalid_error:
        build_s1_audio_graph(missing, base_dir=tmp_path)
    assert invalid_error.value.plan.mode is AudioExportMode.UNSUPPORTED
    assert invalid_error.value.plan.reason is AudioExportReason.INVALID_PROJECT


def test_s1_builder_reports_runtime_metadata_failure_and_releases_partial_graph_cleanly(tmp_path: Path):
    wav = tmp_path / "actual30.wav"; _tone(wav, 30)
    bad = _project([_asset("a", wav, 29)], [Track(id="ta", name="ta", kind=TrackKind.AUDIO, clips=[_clip("a", "c", start=0, source_in=0, source_out=29)])])
    assert plan_audio_export(bad, check_files=True).mode is AudioExportMode.S1_AUDIO_ONLY
    with pytest.raises(S1AudioGraphError, match="metadata mismatch"):
        build_s1_audio_graph(bad, base_dir=tmp_path)
    # Native partial resources were released; a valid build in the same process still works.
    good = copy.deepcopy(bad); good.media_assets[0] = replace(good.media_assets[0], duration_frames=30); good.sequences[0].tracks[0].clips[0].source_out = 30
    with build_s1_audio_graph(good, base_dir=tmp_path) as graph:
        params, _ = _export_wav(graph, tmp_path / "recovered.wav")
        assert params.nframes == 48_000
