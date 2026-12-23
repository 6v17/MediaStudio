"""Phase 1.8.4-7C-2 real-worker continuous PCM + protocol fault lifecycle tests."""
from __future__ import annotations

from array import array
import hashlib
import importlib.util
import json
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
from mediastudio.engines.mlt.audio_export_plan import AudioExportPolicy, plan_audio_export
from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization, AudioExportAuthorizationError
import mediastudio.engines.mlt.pcm_stream as pcm_stream
from mediastudio.engines.mlt.pcm_stream import (
    PCMStreamCancelled, PCMStreamConfig, PCMStreamConsumerOwnershipError, PCMStreamFailure, PCMStreamOutcome,
    PCMStreamState, PCMStreamStateError, PCMStreamTimeout,
)
from mediastudio.engines.mlt import AudioExportSession

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).with_name("pcm_stream_fake_worker.py")
FPS30 = FrameRate(30, 1)


def _tone(path: Path, frames: int, *, left=3000, right=2000, lf=440, rf=660, samples: int | None = None) -> bytes:
    n = samples if samples is not None else frames * 1600
    a = array("h")
    for i in range(n):
        a.append(int(left * math.sin(2 * math.pi * lf * i / 48000))); a.append(int(right * math.sin(2 * math.pi * rf * i / 48000)))
    raw = a.tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(raw)
    return raw


def _audio_asset(path: Path, frames: int, fps: FrameRate = FPS30) -> MediaAsset:
    return MediaAsset(id="a", name="a", path=str(path), duration_frames=frames, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")


def _project(source: Path, frames: int, fps: FrameRate = FPS30) -> Project:
    asset = _audio_asset(source, frames, fps)
    track = Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="c", timeline_start=0, source_in=0, source_out=frames)])
    seq = Sequence(id="seq_pcm", name="pcm source", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
    p = Project(id="project_pcm", name="pcm source", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[asset], sequences=[seq], active_sequence_id=seq.id); p.validate(check_files=True); return p


def _grant(project: Project) -> AudioDecodeAuthorization:
    plan = plan_audio_export(project, check_files=True)
    return AudioDecodeAuthorization(plan.plan_id, ("pcm_s16le_fixture",), "pytest fixture-scoped PCM authorization")


def _start(project: Project, *, config: PCMStreamConfig | None = None, **kw):
    kw.setdefault("launch", get_standalone_launch())
    return AudioExportSession.start_pcm_stream(project, decode_authorization=_grant(project), config=config or PCMStreamConfig(), **kw)


def _read_all(handle, timeout: float = 20.0) -> bytes:
    out = bytearray()
    while True:
        chunk = handle.reader.read_chunk(timeout=timeout)
        if chunk == b"":
            break
        assert len(chunk) % 4 == 0
        out.extend(chunk)
    return bytes(out)


def _wait(predicate, timeout: float = 10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate(): return
        time.sleep(0.01)
    raise AssertionError("wait timeout")


@pytest.fixture(scope="module")
def placeholder_240(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("pcmstream-placeholder") / "black30_240.mp4"
    ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
    subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", "240", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True, timeout=60)
    return path


@pytest.fixture(scope="module")
def fps_cases(tmp_path_factory):
    base = tmp_path_factory.mktemp("pcmstream-fps"); ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
    specs = [("30/1", 30, 1, 30), ("25/1", 25, 1, 30), ("24/1", 24, 1, 30), ("60/1", 60, 1, 60), ("30000/1001", 30000, 1001, 30), ("24000/1001", 24000, 1001, 24), ("27000/1001", 27000, 1001, 27)]
    result = []
    for label, num, den, frames in specs:
        fps = FrameRate(num, den); samples = frames * den * 48000 // num
        assert frames * den * 48000 % num == 0
        wav = base / f"rate_{num}_{den}.wav"; raw = _tone(wav, frames, left=2600, right=1700, lf=410, rf=690, samples=samples)
        video = base / f"black_{num}_{den}_{frames}.mp4"
        subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", f"color=black:s=32x32:r={label}", "-frames:v", str(frames), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)], check=True, timeout=60)
        result.append((label, fps, frames, wav, raw, video))
    return result


def _s2_fps_project(fps, frames, wav, video) -> Project:
    va = MediaAsset(id="v", name="v", path=str(video), duration_frames=frames, frame_rate=fps, width=32, height=32, has_audio=False, kind="video")
    assets = [va, _audio_asset(wav, frames, fps)]
    tracks = [Track(id="video", name="video", kind=TrackKind.VIDEO, clips=[Clip(asset_id="v", id="vc", timeline_start=0, source_in=0, source_out=frames)]), Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="ac", timeline_start=0, source_in=0, source_out=frames)])]
    seq = Sequence(id="seq_s2pcm", name="s2 pcm", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=tracks)
    p = Project(id="project_s2pcm", name="s2 pcm", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=assets, sequences=[seq], active_sequence_id=seq.id); p.validate(check_files=True); return p


def _assert_clean(handle, result):
    handle.close()
    assert handle.closed and not handle._reader_thread.is_alive() and not handle._coord_thread.is_alive()
    assert handle._proc.poll() is not None
    assert handle._pipe.closed and handle._stderr_stream.closed
    assert not handle._lease.exists()
    assert result.lease_cleanup_ok
    assert result.worker_exited and result.reader_exited and result.pipe_closed and result.lease_cleanup_ok and result.cleanup_error is None
    assert not any(t.name.startswith(("PCMReader-", "PCMCoord-")) for t in threading.enumerate())


def test_s1_real_stream_exact_known_pcm_bytes_and_finish_same_result(tmp_path: Path):
    src = tmp_path / "src.wav"; raw = _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
    data = _read_all(h); r = h.finish(timeout=10)
    assert data == raw and hashlib.sha256(data).hexdigest() == hashlib.sha256(raw).hexdigest()
    assert r.state is PCMStreamState.COMPLETED and r.outcome is PCMStreamOutcome.COMPLETED
    assert r.expected_pcm_bytes == r.delivered_pcm_bytes == r.consumed_pcm_bytes == 192000 and r.discarded_buffer_bytes == 0
    assert r.consumer_run_rc == 0 and r.worker_returncode == 0 and r.consumer_stop_called and r.worker_cleanup_verified and r.source_eof_seen and r.reader_exited
    assert r.peak_buffer_bytes <= 8192 and r.observed_excess_bytes == 0
    assert h.finish() is r and h.reader.read_chunk() == b""
    assert h.join() is r and h.stop() is r
    _assert_clean(h, r)


def test_s2_real_phase12_stream_exact_canonical_sha_and_suffix(tmp_path: Path, placeholder_240: Path):
    p = Project.load(ROOT / "samples/phase12/phase12_demo.project.json", check_files=False)
    assets = []
    for a in p.media_assets:
        d = dict(a.__dict__); d["path"] = str((ROOT / "samples/phase12" / a.path).resolve()); assets.append(MediaAsset(**d))
    p = Project(**{**p.__dict__, "media_assets": assets})
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=65536, read_chunk_bytes=16384), placeholder_path=placeholder_240, base_dir=ROOT / "samples/phase12")
    data = _read_all(h, 30); r = h.finish(timeout=20)
    assert len(data) == 1536000 and hashlib.sha256(data).hexdigest() == "22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653"
    assert r.outcome is PCMStreamOutcome.COMPLETED and r.expected_pcm_bytes == r.consumed_pcm_bytes == 1536000
    assert r.consumer_run_rc == 0 and r.worker_returncode == 0 and r.worker_cleanup_verified and r.lease_cleanup_ok
    _assert_clean(h, r)
    # A new epoch, fresh worker/Graph/Session/Consumer, suffix from frame90.
    h2 = _start(p, config=PCMStreamConfig(start_frame=90, max_buffer_bytes=32768, read_chunk_bytes=8192), placeholder_path=placeholder_240, base_dir=ROOT / "samples/phase12")
    data2 = _read_all(h2, 30); r2 = h2.finish(timeout=20)
    assert len(data2) == 960000 and hashlib.sha256(data2).hexdigest() == "f30bbc867f26e58805b3571036b4be52f9ea94dcfb7f0e450cdd9119846037a2"
    assert data2 == data[90 * 6400:] and r2.start_frame == 90 and r2.worker_pid != r.worker_pid
    _assert_clean(h2, r2)


@pytest.mark.parametrize("builder_kind", ["s1", "s2"])
def test_seven_real_mlt_fps_boundaries_exact_source_payload(fps_cases, builder_kind: str, tmp_path: Path):
    for label, fps, frames, wav, raw, video in fps_cases:
        config = PCMStreamConfig(max_buffer_bytes=16384, read_chunk_bytes=4096)
        if builder_kind == "s1":
            handle = _start(_project(wav, frames, fps), config=config)
        else:
            handle = _start(_s2_fps_project(fps, frames, wav, video), config=config, placeholder_path=video)
        got = _read_all(handle, 20); result = handle.finish(timeout=15)
        assert got == raw, f"{builder_kind} {label}: bytes/SHA mismatch"
        assert result.expected_sample_frames == len(raw) // 4 and result.consumed_pcm_bytes == len(raw)
        assert result.outcome is PCMStreamOutcome.COMPLETED and result.worker_returncode == 0 and result.consumer_run_rc == 0
        assert hashlib.sha256(got).hexdigest() == hashlib.sha256(raw).hexdigest()
        _assert_clean(handle, result)


def test_real_s1_seek_suffix_fresh_epoch(tmp_path: Path):
    src = tmp_path / "suffix.wav"; raw = _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(start_frame=7, max_buffer_bytes=8192, read_chunk_bytes=4096))
    got = _read_all(h); r = h.finish(timeout=15)
    expected = raw[7 * 6400:]
    assert got == expected and len(got) == 147200 and r.start_frame == 7 and r.expected_pcm_bytes == 147200
    _assert_clean(h, r)


def test_backpressure_buffer_bounded_finish_join_immediate_state_errors_then_drain_exact_and_cancel(tmp_path: Path):
    src = tmp_path / "long.wav"; raw = _tone(src, 300); p = _project(src, 300)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=6400, read_chunk_bytes=4096))
    try:
        _wait(lambda: h.reader.buffered_bytes == 6400, 15)
        before = h.reader.buffered_bytes
        time.sleep(0.15)
        assert h.state is PCMStreamState.STREAMING and h.reader.buffered_bytes == before and h.reader.peak_buffered_bytes <= 6400
        assert h._proc.poll() is None  # writer is blocked/backpressured by full pipe/user buffer
        started = time.monotonic()
        with pytest.raises(PCMStreamStateError): h.finish(timeout=30)
        with pytest.raises(PCMStreamStateError): h.join(timeout=30)
        assert time.monotonic() - started < 0.5
        assert h.reader.buffered_bytes == before and h.state is PCMStreamState.STREAMING
        got = _read_all(h, 30); r = h.finish(timeout=20)
        assert got == raw and r.peak_buffer_bytes <= 6400 and r.delivered_pcm_bytes == r.consumed_pcm_bytes == len(raw)
        _assert_clean(h, r)
    finally:
        h.close(timeout=10)
    # Real producer blocked on stdout pipe: active stop terminates it promptly and discards buffer.
    blocked = _start(p, config=PCMStreamConfig(max_buffer_bytes=6400, read_chunk_bytes=4096))
    try:
        _wait(lambda: blocked.reader.buffered_bytes == 6400 and blocked._proc.poll() is None, 15)
        t0 = time.monotonic(); cancel_result_holder = []
        control = threading.Thread(target=lambda: cancel_result_holder.append(blocked.stop(timeout=10))); control.start(); control.join(10)
        assert control.is_alive() is False and time.monotonic() - t0 < 10
        r = cancel_result_holder[0]
        assert r.state is PCMStreamState.CANCELLED and r.outcome is PCMStreamOutcome.CANCELLED_BY_CALLER
        assert r.forced_terminated and r.worker_returncode not in (0, None) and r.peak_buffer_bytes <= 6400
        assert r.discarded_buffer_bytes == 6400 and not r.worker_cleanup_verified
        assert r.worker_exited and r.reader_exited and r.pipe_closed and r.lease_cleanup_ok
        with pytest.raises(PCMStreamCancelled): blocked.reader.read_chunk(timeout=1)
        with pytest.raises(PCMStreamCancelled): blocked.finish(timeout=1)
        assert blocked.join(timeout=1) is r and blocked.stop(timeout=1) is r
        assert blocked._proc.poll() is not None and not blocked._lease.exists()
    finally:
        blocked.close()
    assert blocked.closed and not blocked._coord_thread.is_alive() and not blocked._reader_thread.is_alive()


def test_source_eof_with_unread_buffer_rejects_finish_join_until_drained(tmp_path: Path):
    src = tmp_path / "eof.wav"; raw = _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=192000, read_chunk_bytes=4096))
    try:
        _wait(lambda: h.state is PCMStreamState.SOURCE_EOF and h.reader.buffered_bytes == len(raw), 20)
        assert h.reader.consumer_thread_id is None  # owner not claimed until first read
        with pytest.raises(PCMStreamStateError): h.finish(timeout=10)
        with pytest.raises(PCMStreamStateError): h.join(timeout=10)
        assert h.state is PCMStreamState.SOURCE_EOF and h.reader.buffered_bytes == len(raw)
        got = _read_all(h); r = h.finish(timeout=15)
        assert got == raw and r.peak_buffer_bytes == len(raw)
        _assert_clean(h, r)
    finally:
        h.close()


def test_single_consumer_owner_and_timeout_nonterminal_with_protocol_blocked_worker(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(pcm_stream, "_worker_command", lambda launch, lease: [str(launch.python_executable), "-u", str(FAKE), str(lease), "blocked_forever"])
    src = tmp_path / "owner.wav"; _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=4096, read_chunk_bytes=4096))
    try:
        with pytest.raises(PCMStreamTimeout): h.reader.read_chunk(timeout=0.05)
        owner = threading.get_ident(); assert h.reader.consumer_thread_id == owner and h.state is PCMStreamState.STREAMING
        errors = []
        def other():
            try: h.reader.read_chunk(timeout=0.1)
            except BaseException as exc: errors.append(exc)
        t = threading.Thread(target=other); t.start(); t.join(3)
        assert len(errors) == 1 and isinstance(errors[0], PCMStreamConsumerOwnershipError)
        assert h.reader.consumer_thread_id == owner and h.reader.buffered_bytes == 0 and h.state is PCMStreamState.STREAMING
        with pytest.raises(PCMStreamStateError): h.finish(timeout=1)
        with pytest.raises(PCMStreamStateError): h.join(timeout=1)
        with pytest.raises(PCMStreamTimeout): h.reader.read_chunk(timeout=0.03)  # same owner can retry; timeout changed nothing
        assert h.reader.consumer_thread_id == owner and h.state is PCMStreamState.STREAMING
        h.request_stop(); r = h.join(timeout=10)
        assert r.state is PCMStreamState.CANCELLED and r.forced_terminated
        with pytest.raises(PCMStreamCancelled): h.reader.read_chunk(timeout=1)
        with pytest.raises(PCMStreamCancelled): h.finish(timeout=1)
        assert h.join() is r and h.state is PCMStreamState.CANCELLED
    finally:
        h.close()
    assert h.closed and not h._lease.exists() and h._proc.poll() is not None


@pytest.mark.parametrize(("fault", "expected_outcome"), [
    ("early_eof_rc0", PCMStreamOutcome.EARLY_EOF),
    ("extra_bytes", PCMStreamOutcome.INTEGRITY_MISMATCH),
    ("worker_error", PCMStreamOutcome.CONSUMER_ERROR),
    ("consumer_error", PCMStreamOutcome.CONSUMER_ERROR),
    ("bad_cleanup", PCMStreamOutcome.CONSUMER_ERROR),
    ("non_aligned", PCMStreamOutcome.INTEGRITY_MISMATCH),
])
def test_protocol_faults_never_complete_and_typed_failure_carries_audit_result(monkeypatch, tmp_path: Path, fault: str, expected_outcome: PCMStreamOutcome):
    monkeypatch.setattr(pcm_stream, "_worker_command", lambda launch, lease: [str(launch.python_executable), "-u", str(FAKE), str(lease), fault])
    src = tmp_path / f"{fault}.wav"; _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
    try:
        with pytest.raises(PCMStreamFailure) as exc:
            _read_all(h, 10)
        r = exc.value.result
        assert r.outcome is expected_outcome and r.state is PCMStreamState.FAILED
        assert r.expected_pcm_bytes == 192000 and r.peak_buffer_bytes <= 8192 and r.delivered_pcm_bytes <= r.expected_pcm_bytes
        with pytest.raises(PCMStreamFailure) as again: h.finish()
        assert again.value.result is r and h.join() is r
        if fault == "early_eof_rc0":
            assert r.worker_returncode == 0 and r.consumer_run_rc == 0 and r.delivered_pcm_bytes < r.expected_pcm_bytes
        if fault == "extra_bytes":
            assert r.observed_excess_bytes == 4 and r.delivered_pcm_bytes == r.expected_pcm_bytes
            assert r.consumed_pcm_bytes <= r.expected_pcm_bytes and r.discarded_buffer_bytes >= 0  # already delivered prefix is never success
        assert r.lease_cleanup_ok and h._proc.poll() is not None and not h._lease.exists()
    finally:
        h.close()
    assert h.closed and not h._coord_thread.is_alive() and not h._reader_thread.is_alive()


def test_multi_epoch_fresh_workers_and_recovery_after_failure(tmp_path: Path):
    src = tmp_path / "epoch.wav"; raw = _tone(src, 30); p = _project(src, 30)
    pids = set()
    for i in range(4):
        h = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
        got = _read_all(h); r = h.finish(timeout=15)
        assert got == raw and r.outcome is PCMStreamOutcome.COMPLETED
        pids.add(r.worker_pid); _assert_clean(h, r)
    assert len(pids) == 4
    # Failure epoch then a fresh real epoch in the same process.
    original = pcm_stream._worker_command
    try:
        pcm_stream._worker_command = lambda launch, lease: [str(launch.python_executable), "-u", str(FAKE), str(lease), "early_eof_rc0"]
        bad = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
        with pytest.raises(PCMStreamFailure): _read_all(bad, 10)
        bad.close(); assert bad.result.outcome is PCMStreamOutcome.EARLY_EOF and not bad._lease.exists()
    finally:
        pcm_stream._worker_command = original
    good = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
    got = _read_all(good); r = good.finish(timeout=15)
    assert got == raw and r.outcome is PCMStreamOutcome.COMPLETED and r.worker_pid not in pids
    _assert_clean(good, r)


def test_repeated_cancel_unblocks_blocking_read_and_recreate_no_residuals(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(pcm_stream, "_worker_command", lambda launch, lease: [str(launch.python_executable), "-u", str(FAKE), str(lease), "blocked_forever"])
    src = tmp_path / "stress.wav"; _tone(src, 30); p = _project(src, 30)
    pids = set()
    for i in range(6):
        h = _start(p, config=PCMStreamConfig(max_buffer_bytes=4096, read_chunk_bytes=4096))
        got = []
        def blocking_reader():
            try: got.append(h.reader.read_chunk(timeout=None))
            except BaseException as exc: got.append(exc)
        consumer = threading.Thread(target=blocking_reader); consumer.start()
        _wait(lambda: h.reader.consumer_thread_id == consumer.ident, 3)
        assert consumer.is_alive()
        r = h.stop(timeout=10)
        consumer.join(3)
        assert not consumer.is_alive() and len(got) == 1 and isinstance(got[0], PCMStreamCancelled)
        assert got[0].result is r and r.outcome is PCMStreamOutcome.CANCELLED_BY_CALLER and r.forced_terminated
        pids.add(r.worker_pid); h.close(); assert h.closed and h._proc.poll() is not None and not h._lease.exists()
        assert not any(t.name.startswith(("PCMReader-", "PCMCoord-")) for t in threading.enumerate())
    assert len(pids) == 6


def test_start_requires_plan_bound_authorization_and_valid_config(tmp_path: Path):
    src = tmp_path / "deny.wav"; _tone(src, 30); p = _project(src, 30)
    with pytest.raises(AudioExportAuthorizationError):
        AudioExportSession.start_pcm_stream(p, decode_authorization=None)
    with pytest.raises(AudioExportAuthorizationError):
        AudioExportSession.start_pcm_stream(
            p, decode_authorization=AudioDecodeAuthorization("wrong_plan", ("pcm_s16le",), "wrong"),
            launch=get_standalone_launch())
    for kwargs in [dict(max_buffer_bytes=0), dict(max_buffer_bytes=7), dict(read_chunk_bytes=0), dict(read_chunk_bytes=4096, max_buffer_bytes=2048), dict(start_frame=-1), dict(stderr_tail_bytes=-1)]:
        with pytest.raises((ValueError, TypeError)):
            PCMStreamConfig(**kwargs)


class _InjectedProcess:
    """Wrap a real worker but simulate ignored terminate / unconfirmable kill."""

    def __init__(self, real, *, terminate_ignored: bool, kill_works: bool):
        self._real = real; self._terminate_ignored = terminate_ignored; self._kill_works = kill_works
        self.terminate_calls = 0; self.kill_calls = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def poll(self): return self._real.poll()

    def terminate(self):
        self.terminate_calls += 1
        if not self._terminate_ignored: self._real.terminate()

    def kill(self):
        self.kill_calls += 1
        if self._kill_works: self._real.kill()

    def wait(self, timeout=None):
        if self._real.poll() is not None or (self._kill_works and self.kill_calls):
            return self._real.wait(timeout)
        raise subprocess.TimeoutExpired("injected-worker", timeout or 0)


def test_terminate_timeout_then_kill_confirms_exit_and_cleanup(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(pcm_stream, "_TERMINATE_TIMEOUT", 0.05)
    monkeypatch.setattr(pcm_stream, "_KILL_TIMEOUT", 0.05)
    monkeypatch.setattr(pcm_stream, "_worker_command", lambda launch, lease: [str(launch.python_executable), "-u", str(FAKE), str(lease), "blocked_forever"])
    src = tmp_path / "term.wav"; _tone(src, 30); p = _project(src, 30)
    h = _start(p)
    proxy = None
    try:
        real = h._proc; assert real.poll() is None
        proxy = _InjectedProcess(real, terminate_ignored=True, kill_works=True); h._proc = proxy
        h.request_stop(); r = h.join(timeout=5)
        assert proxy.terminate_calls == 1 and proxy.kill_calls == 1
        assert real.poll() is not None and r.worker_exited and r.worker_returncode is not None
        assert r.forced_terminated and r.state is PCMStreamState.CANCELLED and r.outcome is PCMStreamOutcome.CANCELLED_BY_CALLER
        assert r.reader_exited and r.pipe_closed and r.lease_cleanup_ok and r.cleanup_error is None and not h._lease.exists()
        assert r.worker_cleanup_verified is False  # forced cancel did not claim worker's graceful cleanup markers
    finally:
        if proxy is not None: h._proc = proxy._real
        if proxy is not None and proxy._real.poll() is None: proxy._real.kill()
        h.close(timeout=3)
    assert h.closed and not h._coord_thread.is_alive() and not h._reader_thread.is_alive()


def test_kill_does_not_confirm_exit_reports_cleanup_error_and_never_completed(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(pcm_stream, "_TERMINATE_TIMEOUT", 0.05)
    monkeypatch.setattr(pcm_stream, "_KILL_TIMEOUT", 0.05)
    monkeypatch.setattr(pcm_stream, "_worker_command", lambda launch, lease: [str(launch.python_executable), "-u", str(FAKE), str(lease), "blocked_forever"])
    src = tmp_path / "stubborn.wav"; _tone(src, 30); p = _project(src, 30)
    h = _start(p)
    real = h._proc; proxy = _InjectedProcess(real, terminate_ignored=True, kill_works=False); h._proc = proxy
    try:
        assert real.poll() is None
        r = h.stop(timeout=5)
        assert proxy.terminate_calls >= 1 and proxy.kill_calls >= 1
        assert r.state is PCMStreamState.FAILED and r.outcome is PCMStreamOutcome.CLEANUP_ERROR
        assert r.worker_exited is False and r.worker_returncode is None and r.cleanup_error
        assert r.reader_exited is False and r.pipe_closed is False and r.lease_cleanup_ok is False
        assert r.worker_cleanup_verified is False and h._lease.exists()
        with pytest.raises(PCMStreamFailure) as exc: h.finish(timeout=1)
        assert exc.value.result is r and r.outcome is not PCMStreamOutcome.COMPLETED
    finally:
        # Test teardown only: restore real process handle and forcibly kill it.
        h._proc = real
        if real.poll() is None:
            real.kill(); real.wait(timeout=5)
        h.close(timeout=3)
        if h._lease.exists():
            shutil.rmtree(h._lease, ignore_errors=True)
    assert real.poll() is not None and not h._coord_thread.is_alive() and not h._reader_thread.is_alive()
    assert not h._lease.exists() or h.close(timeout=2) is None
    # The injected result remained CLEANUP_ERROR audit evidence even after test teardown.
    assert r.state is PCMStreamState.FAILED and r.lease_cleanup_ok is False


@pytest.mark.parametrize("mode", [
    "pid_mismatch", "runtime_version_mismatch", "binding_version_mismatch", "runtime_root_mismatch",
    "auth_plan_mismatch", "auth_profiles_missing", "auth_basis_mismatch", "status_missing", "status_corrupt",
])
def test_worker_status_pid_runtime_and_authorization_protocol_mismatches_fail(monkeypatch, tmp_path: Path, mode: str):
    monkeypatch.setattr(pcm_stream, "_worker_command", lambda launch, lease: [str(launch.python_executable), "-u", str(FAKE), str(lease), mode])
    src = tmp_path / f"{mode}.wav"; _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
    try:
        with pytest.raises(PCMStreamFailure) as exc: _read_all(h, 10)
        r = exc.value.result
        assert r.state is PCMStreamState.FAILED and r.outcome is PCMStreamOutcome.PROTOCOL_ERROR
        assert r.error_message
        if mode not in ("status_missing", "status_corrupt"):
            assert r.consumer_run_rc == 0
        assert r.worker_returncode == 0 and r.worker_exited and r.reader_exited and r.pipe_closed and r.lease_cleanup_ok
        assert r.worker_cleanup_verified is False and r.cleanup_error is None and not h._lease.exists()
        with pytest.raises(PCMStreamFailure) as again: h.finish()
        assert again.value.result is r
    finally:
        h.close()
    assert h.closed and not h._coord_thread.is_alive()


@pytest.mark.parametrize("mode", ["consumer_rc_false", "consumer_rc_true", "consumer_rc_string", "consumer_rc_float", "consumer_rc_missing"])
def test_worker_status_consumer_run_rc_requires_strict_int_zero_even_with_full_pcm(monkeypatch, tmp_path: Path, mode: str):
    monkeypatch.setattr(pcm_stream, "_worker_command", lambda launch, lease: [str(launch.python_executable), "-u", str(FAKE), str(lease), mode])
    src = tmp_path / f"{mode}.wav"; _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
    try:
        with pytest.raises(PCMStreamFailure) as exc: _read_all(h, 10)
        r = exc.value.result
        # All delivered/consumed bytes and worker rc0 are valid, yet type-invalid consumer rc forbids COMPLETED.
        assert r.delivered_pcm_bytes == r.consumed_pcm_bytes == r.expected_pcm_bytes == 192000
        assert r.worker_returncode == 0 and r.worker_exited and r.reader_exited and r.pipe_closed and r.lease_cleanup_ok
        assert r.state is PCMStreamState.FAILED and r.outcome is PCMStreamOutcome.PROTOCOL_ERROR and r.state is not PCMStreamState.COMPLETED
        assert r.consumer_run_rc is None and r.worker_cleanup_verified is False and r.cleanup_error is None
        assert r.error_message and "consumer_run_rc" in r.error_message and "strict int 0" in r.error_message
        with pytest.raises(PCMStreamFailure) as again: h.finish(timeout=1)
        assert again.value.result is r and h.join(timeout=1) is r
    finally:
        h.close()
    assert h.closed and not h._coord_thread.is_alive() and not h._reader_thread.is_alive()


@pytest.mark.parametrize("tamper", ["authorization_plan_id", "authorized_profiles"])
def test_worker_recomputed_plan_rejects_tampered_authorization_binding(monkeypatch, tmp_path: Path, tamper: str):
    original = pcm_stream._worker_command
    def tampered_command(launch, lease):
        launch_path = Path(lease) / "launch.json"
        payload = json.loads(launch_path.read_text(encoding="utf-8"))
        if tamper == "authorization_plan_id": payload["authorization_plan_id"] = "wrong_plan_id"
        else: payload.pop("authorized_profiles", None)
        launch_path.write_text(json.dumps(payload), encoding="utf-8")
        return original(launch, Path(lease))
    monkeypatch.setattr(pcm_stream, "_worker_command", tampered_command)
    src = tmp_path / f"tamper-{tamper}.wav"; _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
    try:
        with pytest.raises(PCMStreamFailure) as exc: _read_all(h, 10)
        r = exc.value.result
        assert r.state is PCMStreamState.FAILED and r.outcome is PCMStreamOutcome.CONSUMER_ERROR
        assert r.error_message and "authorization" in r.error_message.lower()
        assert r.consumer_run_rc is None and r.consumer_stop_called is False and r.delivered_pcm_bytes == 0
        assert r.worker_exited and r.reader_exited and r.pipe_closed and r.lease_cleanup_ok and r.worker_cleanup_verified is False
    finally:
        h.close()
    assert h.closed and not h._lease.exists()


def test_coordinator_exception_does_not_hold_condition_lock_and_all_waiters_finish(monkeypatch, tmp_path: Path):
    src = tmp_path / "coord.wav"; raw = _tone(src, 300); p = _project(src, 300)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=6400, read_chunk_bytes=4096))
    try:
        _wait(lambda: h.reader.buffered_bytes == 6400 and h._proc.poll() is None, 15)
        original_release = h._release_resources
        calls = {"release": 0}
        def flaky_release():
            calls["release"] += 1
            if calls["release"] == 1:
                raise RuntimeError("injected coordinator cleanup exception")
            return original_release()
        h._release_resources = flaky_release
        # Deterministic coordinator exception trigger while pipe-reader is waiting for buffer space.
        with h._cv:
            h._fault = (pcm_stream.PCMStreamOutcome.TRANSPORT_ERROR, "injected coordinator fault")
            h._cv.notify_all()
        outcomes = {}
        def do_read():
            try:
                got = bytearray()
                while True:
                    c = h.reader.read_chunk(timeout=10)
                    if not c: break
                    got.extend(c)
                outcomes["read"] = bytes(got)
            except BaseException as exc: outcomes["read_error"] = exc
        def do_stop(): outcomes["stop"] = h.stop(timeout=10)
        def do_close():
            h.close(timeout=10); outcomes["close"] = "returned"
        threads = [threading.Thread(target=f) for f in (do_read, do_stop, do_close)]
        t0 = time.monotonic()
        for t in threads: t.start()
        for t in threads: t.join(8)
        assert all(not t.is_alive() for t in threads) and time.monotonic() - t0 < 8
        r = h.result
        assert calls["release"] >= 2
        assert r is not None and r.state is PCMStreamState.FAILED and r.outcome is PCMStreamOutcome.COORDINATOR_ERROR
        assert "injected coordinator cleanup exception" in (r.error_message or "")
        assert r.worker_exited and r.reader_exited and r.pipe_closed and r.lease_cleanup_ok and r.cleanup_error is None
        assert not r.source_eof_seen and not h._lease.exists()
        assert isinstance(outcomes.get("read_error"), PCMStreamFailure) and outcomes["read_error"].result is r
        assert outcomes.get("stop") is r and outcomes.get("close") == "returned"
        with pytest.raises(PCMStreamFailure) as again: h.finish(timeout=1)
        assert again.value.result is r
        h.close(timeout=2)
    finally:
        if h._result is None:
            h.close(timeout=5)
    assert h.closed and not h._coord_thread.is_alive() and not h._reader_thread.is_alive()


def test_real_retry_cleanup_recovers_lease_failure_through_feeder_and_controller(monkeypatch, tmp_path: Path):
    """Real worker/handle + real Feeder/Controller: fail lease cleanup, recover explicitly."""
    from mediastudio.playback import PCMOpenedStream, PCMPlaybackController

    src = tmp_path / "retry-real-lease.wav"; _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
    original_rmtree = pcm_stream.shutil.rmtree
    fault = {"enabled": False, "attempts": 0}
    def flaky_rmtree(path, *args, **kwargs):
        if fault["enabled"] and Path(path).resolve() == h._lease.resolve():
            fault["attempts"] += 1
            raise OSError("injected lease deletion failure")
        return original_rmtree(path, *args, **kwargs)
    # Target > expected length keeps this real stream in prebuffer waiting while
    # we cancel it, so no ffplay-like consumer or fake PCM is involved.
    c = PCMPlaybackController(lambda f, x: PCMOpenedStream(h, h._expected_bytes),
                              ffplay_factory=lambda: (_ for _ in ()).throw(AssertionError("ffplay must not start before cancel")),
                              prebuffer_bytes=10**9, prebuffer_timeout_s=50)
    events: list[dict] = []
    try:
        c.request_play(0)
        _wait(lambda: c._active is not None and c._active._handle is h and h.reader.buffered_bytes > 0, 15)
        monkeypatch.setattr(pcm_stream.shutil, "rmtree", flaky_rmtree)
        fault["enabled"] = True
        c.cancel("pause")
        end = time.monotonic() + 15
        while c.state != "cleanup_failed" and time.monotonic() < end:
            events += c.poll(); time.sleep(0.005)
        events += c.poll()
        assert c.state == "cleanup_failed" and c._active is not None
        original = h.result
        assert original is not None and original.state is PCMStreamState.FAILED and original.outcome is PCMStreamOutcome.CLEANUP_ERROR
        assert original.worker_exited and original.worker_returncode is not None
        assert original.reader_exited and original.pipe_closed and original.lease_cleanup_ok is False
        assert original.cleanup_error and h._lease.exists() and fault["attempts"] >= 1
        assert not h._coord_thread.is_alive() and not h._reader_thread.is_alive() and h._resources_released is True
        # The old public APIs do not recover; only explicit retry_cleanup can.
        monkeypatch.setattr(pcm_stream.shutil, "rmtree", original_rmtree)
        fault["enabled"] = False
        assert h.stop(timeout=3) is original
        h.close(timeout=3)
        assert h.result is original and original.lease_cleanup_ok is False and h._lease.exists()
        assert any(e["kind"] == "cleanup_failed" for e in events)
        assert c.retry_cleanup() is True and c.state == "cleanup_retrying"
        end = time.monotonic() + 15
        while c.state != "idle" and time.monotonic() < end:
            events += c.poll(); time.sleep(0.005)
        events += c.poll()
        assert c.state == "idle" and c._active is None and c._pending is None
        assert any(e["kind"] == "cleanup_recovered" and e.get("cleanup_confirmed") is True for e in events)
        recovery = h.cleanup_recovery
        assert recovery is not None and recovery is not original and recovery.confirmed is True
        assert recovery.original_outcome == "cleanup_error" and recovery.original_error_message == original.error_message
        assert recovery.worker_exited and recovery.worker_returncode is not None
        assert recovery.reader_exited and recovery.pipe_closed and recovery.lease_cleanup_ok
        assert recovery.handle_closed and recovery.cleanup_error is None
        assert not h._lease.exists() and h.closed
        assert not h._coord_thread.is_alive() and not h._reader_thread.is_alive() and h._proc.poll() is not None
        # Original frozen failure stays intact and the new retry evidence is separate.
        assert h.result is original and h.result.outcome is PCMStreamOutcome.CLEANUP_ERROR
        assert h.result.lease_cleanup_ok is False and original.cleanup_error is not None
        assert h.retry_cleanup(wait_timeout=1) is recovery
        c.begin_close(timeout_s=2.0)
        assert c.state == "closed" and not c.snapshot()["close_pending"]
    finally:
        monkeypatch.setattr(pcm_stream.shutil, "rmtree", original_rmtree)
        try:
            if h._proc.poll() is None:
                h._proc.kill(); h._proc.wait(timeout=5)
        except Exception:
            pass
        try: h.close(timeout=2)
        except Exception: pass
        if h._lease.exists():
            original_rmtree(h._lease, ignore_errors=True)
        c.close(timeout=2)


def test_retry_cleanup_wait_timeout_only_bounds_waiting_not_internal_reclamation(monkeypatch, tmp_path: Path):
    """wait_timeout is a wait-for-lock/coordinator budget, not a hard reclaim deadline."""
    from mediastudio.engines.mlt.pcm_stream import PCMCleanupRecoveryResult
    src = tmp_path / "retry-wait-timeout.wav"; _tone(src, 30); p = _project(src, 30)
    h = _start(p, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096))
    original_rmtree = pcm_stream.shutil.rmtree
    fault = {"enabled": True, "calls": 0}
    def flaky_rmtree(path, *args, **kwargs):
        if fault["enabled"] and Path(path).resolve() == h._lease.resolve():
            fault["calls"] += 1
            raise OSError("lease still locked")
        return original_rmtree(path, *args, **kwargs)
    try:
        _wait(lambda: h.reader.buffered_bytes == 8192 and h._proc.poll() is None, 15)
        monkeypatch.setattr(pcm_stream.shutil, "rmtree", flaky_rmtree)
        original = h.stop(timeout=10); _wait(lambda: not h._coord_thread.is_alive(), 3)
        assert original.outcome is PCMStreamOutcome.CLEANUP_ERROR and h._lease.exists()
        # No contention: wait_timeout has no power to interrupt the actual
        # internal bounded reclaim once recovery_lock is acquired.
        t0 = time.monotonic(); rec = h.retry_cleanup(wait_timeout=0.01); elapsed = time.monotonic() - t0
        assert isinstance(rec, PCMCleanupRecoveryResult)
        assert rec.confirmed is False and rec.attempt == 1 and rec.lease_cleanup_ok is False
        assert elapsed >= 0.05 and h._lease.exists()
        # Contention: the same parameter does bound waiting for the lock.
        assert h._recovery_lock.acquire(timeout=1.0)
        try:
            t0 = time.monotonic()
            with pytest.raises(PCMStreamTimeout):
                h.retry_cleanup(wait_timeout=0.05)
            wait_elapsed = time.monotonic() - t0
        finally:
            h._recovery_lock.release()
        assert wait_elapsed < 0.75
        fault["enabled"] = False
        recovered = h.retry_cleanup(wait_timeout=5.0)
        assert recovered.confirmed is True and recovered.attempt == 2
        assert not h._lease.exists() and h.result is original
    finally:
        monkeypatch.setattr(pcm_stream.shutil, "rmtree", original_rmtree)
        try:
            if h._proc.poll() is None:
                h._proc.kill(); h._proc.wait(timeout=5)
        except Exception:
            pass
        try: h.close(timeout=2)
        except Exception: pass
        if h._lease.exists():
            original_rmtree(h._lease, ignore_errors=True)
