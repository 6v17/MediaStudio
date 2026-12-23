"""7C-3 Stage P0: short real-MLT realtime consumption, repeated epochs, cancel/failure cleanup.

These are correctness/lifecycle tests, not performance measurements or playback integration.
"""
from __future__ import annotations

from array import array
import hashlib
import math
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import wave

import pytest

from standalone_runtime_support import get_standalone_launch
from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt import AudioDecodeAuthorization, AudioExportSession, PCMStreamConfig
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt.compiler import MltProjectCompiler
import mediastudio.engines.mlt.pcm_stream as pcm_stream

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from realtime_consumption_harness import RealtimeConsumptionConfig, RealtimeOutcome, RealtimePCMConsumer  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FPS = FrameRate(30, 1)
FAKE = Path(__file__).with_name("pcm_stream_fake_worker.py")


def _tone(path: Path, frames: int = 30, *, lf: int = 440, rf: int = 660) -> bytes:
    a = array("h")
    for i in range(frames * 1600):
        a.append(int(2600 * math.sin(2 * math.pi * lf * i / 48000))); a.append(int(1700 * math.sin(2 * math.pi * rf * i / 48000)))
    raw = a.tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(raw)
    return raw


def _audio_asset(path: Path, frames: int) -> MediaAsset:
    return MediaAsset(id="a", name="a", path=str(path), duration_frames=frames, frame_rate=FPS, width=0, height=0, has_audio=True, kind="audio")


def _s1_project(path: Path, frames: int = 30) -> Project:
    track = Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="c", timeline_start=0, source_in=0, source_out=frames)])
    seq = Sequence(id="seq_p0", name="p0 s1", frame_rate=FPS, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
    p = Project(id="project_p0", name="p0 s1", settings=ProjectSettings(frame_rate=FPS, audio_sample_rate=48000), media_assets=[_audio_asset(path, frames)], sequences=[seq], active_sequence_id=seq.id); p.validate(check_files=True); return p


def _grant(project: Project) -> AudioDecodeAuthorization:
    return AudioDecodeAuthorization(plan_audio_export(project, check_files=True).plan_id, ("p0_fixture_pcm",), "pytest P0 fixture-scoped authorization")


def _start(project: Project, pcm_config: PCMStreamConfig, **kw):
    kw.setdefault("launch", get_standalone_launch())
    return AudioExportSession.start_pcm_stream(project, decode_authorization=_grant(project), config=pcm_config, **kw)


def _read_wav(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (2, 2, 48000)
        return w.readframes(w.getnframes())


def _threads_gone():
    return not any(t.name.startswith(("PCMReader-", "PCMCoord-")) for t in threading.enumerate())


@pytest.fixture(scope="module")
def p0_real(tmp_path_factory):
    base = tmp_path_factory.mktemp("phase1847c3-p0"); ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
    wav = base / "tone30.wav"; raw = _tone(wav, 30); p1 = _s1_project(wav, 30)
    video = base / "h264_30_30.mp4"
    subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", "30", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)], check=True, timeout=60)
    va = MediaAsset(id="v", name="v", path=str(video), duration_frames=30, frame_rate=FPS, width=32, height=32, has_audio=False, kind="video")
    resources = [va, _audio_asset(wav, 30)]
    tracks = [Track(id="video", name="video", kind=TrackKind.VIDEO, clips=[Clip(asset_id="v", id="vc", timeline_start=0, source_in=0, source_out=30)]), Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="ac", timeline_start=0, source_in=0, source_out=30)])]
    seq = Sequence(id="seq_p0_s2", name="p0 s2", frame_rate=FPS, width=1280, height=720, audio_sample_rate=48000, tracks=tracks)
    p2 = Project(id="project_p0_s2", name="p0 s2", settings=ProjectSettings(frame_rate=FPS, audio_sample_rate=48000), media_assets=resources, sequences=[seq], active_sequence_id=seq.id); p2.validate(check_files=True)
    canonical = base / "canonical_s2.wav"; session = None
    try:
        session = MltProjectCompiler(preview_width=240).compile(p2, sequence_id=p2.active_sequence_id, base_dir=ROOT)
        session.export_audio_wav(canonical)
    finally:
        if session is not None: session.close()
    canonical_raw = _read_wav(canonical)
    return {"dir": base, "s1": p1, "s2": p2, "placeholder": video, "raw": raw, "s2_canonical": canonical_raw}


def _assert_real_clean(handle, report, raw):
    assert report.outcome is RealtimeOutcome.COMPLETED and report.core_outcome == "completed"
    assert report.consumed_bytes == report.expected_bytes == len(raw) and report.sha256 == hashlib.sha256(raw).hexdigest()
    r = handle.result
    assert r is not None and r.state.value == "completed" and r.outcome.value == "completed"
    assert r.expected_pcm_bytes == r.delivered_pcm_bytes == r.consumed_pcm_bytes == len(raw)
    assert r.consumer_run_rc == 0 and r.worker_returncode == 0 and r.consumer_stop_called and r.worker_cleanup_verified
    assert r.worker_exited and r.reader_exited and r.pipe_closed and r.lease_cleanup_ok and r.cleanup_error is None
    pid = r.worker_pid; proc = handle._proc; lease = handle._lease
    handle.close()
    assert handle.closed and proc.poll() is not None and not lease.exists() and _threads_gone()
    return pid


def test_real_s1_short_realtime_consumption_exact_source_oracle(p0_real):
    cfg = RealtimeConsumptionConfig(sample_interval_ms=10, prebuffer_timeout_ms=5_000)
    pcmcfg = PCMStreamConfig(max_buffer_bytes=cfg.max_buffer_bytes, read_chunk_bytes=cfg.request_chunk_bytes)
    t_call = time.monotonic_ns(); h = _start(p0_real["s1"], pcmcfg); t_return = time.monotonic_ns()
    report = RealtimePCMConsumer(cfg).consume(h, len(p0_real["raw"]), t_call_start_ns=t_call, t_handle_return_ns=t_return)
    # S1 original pure-audio canonical is known defective; P0 uses the accepted independent known-source oracle.
    pid = _assert_real_clean(h, report, p0_real["raw"])
    assert pid == h._pid
    assert report.config.prebuffer_target_bytes == 96_000 and report.prebuffer_target_met and report.play_started
    assert report.prebuffer_wait_ms is not None and report.prebuffer_wait_ms >= 0
    assert report.starvation_events_after_expected == 0 and report.final_deficit_bytes == 0 and report.tail_samples >= 2


def test_real_s2_short_realtime_exact_canonical_sha(p0_real):
    cfg = RealtimeConsumptionConfig(sample_interval_ms=10, prebuffer_timeout_ms=5_000)
    pcmcfg = PCMStreamConfig(max_buffer_bytes=cfg.max_buffer_bytes, read_chunk_bytes=cfg.request_chunk_bytes)
    t_call = time.monotonic_ns(); h = _start(p0_real["s2"], pcmcfg, placeholder_path=p0_real["placeholder"]); t_return = time.monotonic_ns()
    report = RealtimePCMConsumer(cfg).consume(h, len(p0_real["s2_canonical"]), t_call_start_ns=t_call, t_handle_return_ns=t_return)
    raw = p0_real["s2_canonical"]
    _assert_real_clean(h, report, raw)
    assert report.sha256 == hashlib.sha256(raw).hexdigest()
    assert report.consumed_bytes == len(raw) == 192_000 and report.starvation_events_after_expected == 0


def test_repeated_short_real_epochs_unique_pids_pcm_graphs_and_cleanup(tmp_path: Path):
    cfg = PCMStreamConfig(max_buffer_bytes=64_000, read_chunk_bytes=8_192)
    pids = []; hashes = []
    for i in range(6):
        frames = 5 + i; wav = tmp_path / f"epoch{i}.wav"; raw = _tone(wav, frames, lf=310 + i * 47, rf=570 + i * 53); p = _s1_project(wav, frames)
        h = _start(p, cfg); proc = h._proc; lease = h._lease
        got = bytearray()
        while True:
            data = h.reader.read_chunk(timeout=10)
            if not data: break
            assert len(data) % 4 == 0; got.extend(data)
        r = h.finish(timeout=10)
        assert bytes(got) == raw
        assert r.expected_pcm_bytes == r.delivered_pcm_bytes == r.consumed_pcm_bytes == len(raw)
        assert r.worker_exited and r.reader_exited and r.pipe_closed and r.lease_cleanup_ok and r.worker_cleanup_verified
        pids.append(r.worker_pid); hashes.append(hashlib.sha256(raw).hexdigest())
        h.close()
        assert proc.poll() is not None and not lease.exists() and _threads_gone() and h.closed
    assert len(set(pids)) == 6 and len(set(hashes)) == 6


def test_real_cancel_then_new_epoch_no_residue(p0_real):
    cfg = PCMStreamConfig(max_buffer_bytes=4096, read_chunk_bytes=4096)
    h = _start(p0_real["s1"], cfg); real = h._proc; lease = h._lease
    end = time.monotonic() + 10
    while time.monotonic() < end and h.reader.buffered_bytes < 4096: time.sleep(0.01)
    assert h.reader.buffered_bytes == 4096 and real.poll() is None
    r = h.stop(timeout=10)
    assert r.outcome.value == "cancelled_by_caller" and r.forced_terminated and r.discarded_buffer_bytes == 4096
    assert r.worker_exited and r.reader_exited and r.pipe_closed and r.lease_cleanup_ok and not r.worker_cleanup_verified
    h.close(); assert real.poll() is not None and not lease.exists() and _threads_gone()
    # Same process fresh epoch after cancellation.
    h2 = _start(p0_real["s1"], PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
    got = bytearray()
    while True:
        c = h2.reader.read_chunk(timeout=10)
        if not c: break
        got.extend(c)
    r2 = h2.finish(timeout=10); assert bytes(got) == p0_real["raw"] and r2.outcome.value == "completed" and r2.worker_pid != real.pid
    h2.close(); assert h2._proc.poll() is not None and not h2._lease.exists() and _threads_gone()


def test_injected_failure_then_real_epoch_recovers_without_residue(monkeypatch, tmp_path: Path):
    src = tmp_path / "recover.wav"; raw = _tone(src, 30); p = _s1_project(src, 30)
    original = pcm_stream._worker_command
    try:
        pcm_stream._worker_command = lambda launch, lease: [str(launch.python_executable), "-u", str(FAKE), str(lease), "early_eof_rc0"]
        bad = _start(p, PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096)); real = bad._proc; lease = bad._lease
        with pytest.raises(pcm_stream.PCMStreamFailure) as exc:
            while True:
                c = bad.reader.read_chunk(timeout=10)
                if not c: break
        r = exc.value.result
        assert r.outcome is pcm_stream.PCMStreamOutcome.EARLY_EOF and r.state.value == "failed" and r.worker_returncode == 0
        bad.close(); assert real.poll() is not None and not lease.exists() and _threads_gone()
    finally:
        pcm_stream._worker_command = original
    good = _start(p, PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096)); got = bytearray()
    while True:
        c = good.reader.read_chunk(timeout=10)
        if not c: break
        got.extend(c)
    rr = good.finish(timeout=10); assert bytes(got) == raw and rr.outcome.value == "completed" and rr.worker_pid != real.pid
    good.close(); assert good._proc.poll() is not None and not good._lease.exists() and _threads_gone()
