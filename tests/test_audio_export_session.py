"""Phase 1.8.4-7C-1: independent AudioExportSession ownership/lifecycle tests."""

from __future__ import annotations

from array import array
import hashlib
import math
from pathlib import Path
import shutil
import subprocess
import wave

import pytest

from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt.audio_export_s1 import build_s1_audio_graph
from mediastudio.engines.mlt.audio_export_s2 import build_s2_audio_graph
from mediastudio.engines.mlt.audio_export_session import (
    AudioDecodeAuthorization,
    AudioExportAuthorizationError,
    AudioExportCompletenessError,
    AudioExportRenderError,
    AudioExportSession,
    AudioExportSessionError,
    AudioExportSessionState,
    AudioExportSessionStateError,
    expected_pcm_sample_frames,
)
import mediastudio.engines.mlt.audio_export_session as session_module


FPS = FrameRate(30, 1)


@pytest.fixture(scope="module")
def session_placeholder(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("session-placeholder") / "h264_30_240.mp4"
    ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
    subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", "240", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True, timeout=60)
    return path


def _source(tmp_path: Path, frames: int = 30) -> tuple[Path, bytes]:
    path = tmp_path / "session_known_source.wav"; a = array("h")
    for i in range(frames * 1600):
        a.append(int(3000 * math.sin(2 * math.pi * 440 * i / 48000)))
        a.append(int(2000 * math.sin(2 * math.pi * 660 * i / 48000)))
    raw = a.tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(raw)
    return path, raw


def _s1_project(path: Path, frames: int = 30) -> Project:
    fps = FPS; asset = MediaAsset(id="a", name="a", path=str(path), duration_frames=frames, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="c", timeline_start=0, source_in=0, source_out=frames)])
    seq = Sequence(id="seq_session", name="session source", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
    p = Project(id="project_session", name="session source", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[asset], sequences=[seq], active_sequence_id=seq.id); p.validate(check_files=True); return p


def _grant(session: AudioExportSession, profiles=("pcm_s16le",), basis="pytest fixture-scoped runtime authorization") -> AudioDecodeAuthorization:
    return AudioDecodeAuthorization(plan_id=session.plan.plan_id, profiles=profiles, basis=basis)


def _partials(path: Path) -> list[Path]:
    return [p for p in path.parent.iterdir() if ".partial.wav" in p.name]


def test_s1_session_requires_plan_bound_decode_authorization_and_owns_successful_render(tmp_path: Path):
    source, expected = _source(tmp_path)
    graph = build_s1_audio_graph(_s1_project(source), base_dir=tmp_path)
    assert not graph.closed
    session = AudioExportSession(graph)
    assert session.state is AudioExportSessionState.READY and not session.closed
    assert session.info is graph.info and session.plan is graph.plan
    assert not session.consumer_attached and not session.stop_requested
    out = tmp_path / "s1_session_out.wav"
    # Structural S1 eligibility and passing 7B-3 are not decode authorization.
    with pytest.raises(AudioExportAuthorizationError, match="decode_profile_authorized"):
        session.render_wav(out)
    assert session.state is AudioExportSessionState.READY and not session.consumer_attached and not out.exists()
    wrong = AudioDecodeAuthorization(plan_id="different_plan", profiles=("pcm_s16le",), basis="wrong plan")
    with pytest.raises(AudioExportAuthorizationError, match="different plan_id"):
        session.render_wav(out, decode_authorization=wrong)
    assert session.state is AudioExportSessionState.READY and not out.exists() and _partials(out) == []
    with pytest.raises(AudioExportAuthorizationError):
        session.render_wav(out, decode_authorization=object())  # type: ignore[arg-type]
    assert session.state is AudioExportSessionState.READY
    result = session.render_wav(out, decode_authorization=_grant(session))
    assert session.state is AudioExportSessionState.COMPLETED and not session.consumer_attached
    assert result.plan_id == graph.plan.plan_id and result.graph_kind == "s1_audio_only"
    assert (result.sample_rate, result.channels, result.sample_width_bytes, result.sample_frames) == (48000, 2, 2, 48000)
    assert result.pcm_bytes == 192000 and result.authorized_profiles == ("pcm_s16le",)
    with wave.open(str(out), "rb") as w:
        assert w.readframes(w.getnframes()) == expected
    assert _partials(out) == []
    assert session.stop() is False
    with pytest.raises(AudioExportSessionStateError, match="requires READY"):
        session.render_wav(tmp_path / "second.wav", decode_authorization=_grant(session))
    assert not graph.closed, "completed session still owns graph until close"
    session.close(); session.close()
    assert session.state is AudioExportSessionState.CLOSED and session.closed
    assert graph.closed and graph._tractor is None and graph._owned == []
    assert not session.consumer_attached
    with pytest.raises(AudioExportSessionStateError, match="closed"):
        _ = session.info
    with pytest.raises(AudioExportSessionStateError, match="closed"):
        session.render_wav(tmp_path / "after_close.wav", decode_authorization=AudioDecodeAuthorization(graph.plan.plan_id, ("pcm_s16le",), "post-close fixture"))


def test_s2_session_with_aac_bearing_fixture_is_not_auto_authorized_then_renders_exact_phase12(phase12_project, repo_root: Path, session_placeholder: Path, tmp_path: Path):
    graph = build_s2_audio_graph(phase12_project, placeholder_path=session_placeholder, base_dir=repo_root / "samples" / "phase12")
    session = AudioExportSession(graph); out = tmp_path / "s2_session_phase12.wav"
    # phase12 audio tracks decode AAC; no token exists just because it is a verified matrix fixture.
    with pytest.raises(AudioExportAuthorizationError):
        session.render_wav(out)
    assert session.state is AudioExportSessionState.READY and not out.exists() and not session.consumer_attached
    grant = AudioDecodeAuthorization(plan_id=session.plan.plan_id, profiles=("phase12_aac_fixture_only",), basis="pytest phase12 fixture authorization; not a production AAC allowlist")
    result = session.render_wav(out, decode_authorization=grant)
    assert result.graph_kind == "s2_video_placeholder" and result.sample_frames == 384000 and result.pcm_bytes == 1536000
    with wave.open(str(out), "rb") as w:
        raw = w.readframes(w.getnframes())
    assert hashlib.sha256(raw).hexdigest() == "22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653"
    assert session.state is AudioExportSessionState.COMPLETED and not session.consumer_attached
    assert session.plan.policy.allowed_sample_rates == frozenset({48000})
    assert result.authorized_profiles == ("phase12_aac_fixture_only",)
    assert "not a production AAC allowlist" in result.authorization_basis
    assert result.to_dict()["sample_frames"] == 384000
    session.close()
    assert session.state is AudioExportSessionState.CLOSED and graph.closed and graph._tractor is None and graph._owned == []
    assert _partials(out) == []


def test_publish_failure_releases_consumer_partial_and_graph_stays_closable(tmp_path: Path):
    source, _ = _source(tmp_path)
    graph = build_s1_audio_graph(_s1_project(source), base_dir=tmp_path)
    session = AudioExportSession(graph)
    blocked = tmp_path / "blocked_target.wav"; blocked.mkdir()
    with pytest.raises(AudioExportRenderError):
        session.render_wav(blocked, decode_authorization=_grant(session))
    assert session.state is AudioExportSessionState.FAILED and not session.consumer_attached
    assert not session.stop_requested and session.stop() is False
    assert blocked.is_dir() and _partials(blocked) == []
    assert not graph.closed, "session keeps ownership after failed publish until close"
    with pytest.raises(AudioExportSessionStateError, match="requires READY"):
        session.render_wav(tmp_path / "retry.wav", decode_authorization=_grant(session))
    session.close()
    assert session.state is AudioExportSessionState.CLOSED and graph.closed and graph._owned == [] and graph._tractor is None


def test_authorization_is_immutable_validated_and_session_rejects_invalid_adoption():
    a = AudioDecodeAuthorization(plan_id="p", profiles=["pcm_s16le"], basis="fixture")
    assert a.profiles == ("pcm_s16le",) and hash(a)
    for bad in ("", []):
        with pytest.raises((ValueError, TypeError)):
            AudioDecodeAuthorization(plan_id="p", profiles=bad, basis="fixture")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AudioDecodeAuthorization(plan_id="", profiles=("pcm_s16le",), basis="fixture")
    with pytest.raises(ValueError):
        AudioDecodeAuthorization(plan_id="p", profiles=("pcm_s16le",), basis="")
    with pytest.raises(TypeError):
        AudioExportSession(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        AudioExportSession(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(("total_frames", "fps_num", "fps_den", "sample_rate", "expected"), [
    (30, 30, 1, 48000, 48000),
    (30, 25, 1, 48000, 57600),
    (30, 24, 1, 48000, 60000),
    (60, 60, 1, 48000, 48000),
    (30, 30000, 1001, 48000, 48048),
    (24, 24000, 1001, 48000, 48048),
    (27, 27000, 1001, 48000, 48048),
])
def test_expected_pcm_sample_frames_uses_exact_rational_integer_boundaries(total_frames, fps_num, fps_den, sample_rate, expected):
    assert expected_pcm_sample_frames(total_frames, fps_num, fps_den, sample_rate) == expected
    assert isinstance(expected, int)


@pytest.mark.parametrize("bad", [
    (31, 30000, 1001, 48000),   # exact value 49649.6: never float-round to 49650
    (1, 30000, 1001, 48000),
    (0, 30, 1, 48000),
    (30, 0, 1, 48000),
    (30, 30, 0, 48000),
    (30, 30, 1, 48000.0),
    (True, 30, 1, 48000),
])
def test_expected_sample_frames_rejects_unreliable_or_invalid_arithmetic(bad):
    with pytest.raises(AudioExportCompletenessError):
        expected_pcm_sample_frames(*bad)


def test_unreliable_non_integral_expected_length_fails_before_consumer_and_keeps_existing_target(tmp_path: Path):
    from types import SimpleNamespace
    source, _ = _source(tmp_path)
    graph = build_s1_audio_graph(_s1_project(source), base_dir=tmp_path)
    real_info = graph.info
    # 31 frames at 30000/1001 would be49649.6 sample frames: no reliable integer count exists.
    graph.info = SimpleNamespace(total_frames=31, fps_num=30000, fps_den=1001, audio_sample_rate=48000, graph_kind=real_info.graph_kind)
    session = AudioExportSession(graph)
    target = tmp_path / "existing_good.wav"; original = b"EXISTING-GOOD-TARGET-MUST-SURVIVE"; target.write_bytes(original)
    with pytest.raises(AudioExportCompletenessError, match="not an exact integer"):
        session.render_wav(target, decode_authorization=_grant(session))
    assert session.state is AudioExportSessionState.FAILED and not session.consumer_attached
    assert target.read_bytes() == original and _partials(target) == []
    session.close()
    assert session.closed and graph.closed and graph._owned == [] and graph._tractor is None


@pytest.mark.parametrize("fault", ["header_short", "header_long", "payload_short"])
def test_truncated_or_header_mismatched_wav_is_rejected_without_overwriting_old_target(tmp_path: Path, monkeypatch, fault: str):
    source, _ = _source(tmp_path)
    graph = build_s1_audio_graph(_s1_project(source), base_dir=tmp_path)
    session = AudioExportSession(graph)
    target = tmp_path / "existing_good.wav"; original = b"EXISTING-GOOD-WAV-MUST-NOT-BE-REPLACED"; target.write_bytes(original)
    real_open = wave.open
    class HeaderProxy:
        def __init__(self, inner, frames): self._inner = inner; self._frames = frames
        def __enter__(self): return self
        def __exit__(self, *args): return self._inner.__exit__(*args)
        def getnframes(self): return self._frames
        def __getattr__(self, name): return getattr(self._inner, name)
    def fake_open(file, mode="rb"):
        wav = real_open(file, mode)
        if mode != "rb" or not str(file).endswith(".partial.wav"):
            return wav
        if fault == "payload_short":
            # Real WAV header still declares48000 frames, but physical PCM is cut in half.
            wav.close(); partial = Path(file); size = partial.stat().st_size
            with partial.open("r+b") as handle:
                handle.truncate(max(44, size // 2))
            return real_open(file, "rb")
        frames = wav.getnframes()
        return HeaderProxy(wav, frames - 1 if fault == "header_short" else frames + 1)
    monkeypatch.setattr(session_module.wave, "open", fake_open)
    with pytest.raises(AudioExportCompletenessError) as exc:
        session.render_wav(target, decode_authorization=_grant(session))
    if fault == "payload_short":
        assert "payload incomplete" in str(exc.value)
    else:
        assert "sample_frames" in str(exc.value) and "!= expected" in str(exc.value)
    assert session.state is AudioExportSessionState.FAILED and not session.consumer_attached
    assert target.read_bytes() == original and _partials(target) == []
    assert not graph.closed
    session.close()
    assert session.state is AudioExportSessionState.CLOSED and graph.closed and graph._owned == [] and graph._tractor is None
