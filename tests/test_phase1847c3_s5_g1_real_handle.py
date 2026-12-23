"""Stage S.5/G1 verification-only probes on real production PCMStreamHandle.

The handle, its reader/coordinator threads and Condition RLock are the real
production classes. A test helper process replaces only the MLT worker command
to make pipe handoffs deterministic. This is nonblocking smoke evidence, not
blocking-read or realtime acceptance.
"""
from __future__ import annotations

from array import array
from dataclasses import replace
import hashlib
import math
from pathlib import Path
import sys
import threading
import time
import wave

import pytest

from standalone_runtime_support import get_standalone_launch
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path: sys.path.insert(0, str(ROOT / "scripts"))

from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt import AudioExportSession
import mediastudio.engines.mlt.pcm_stream as pcm_stream
from mediastudio.engines.mlt.pcm_stream import PCMStreamConfig, PCMStreamOutcome, PCMStreamState
from underrun_v2 import (
    ClockAuthorization, ClockUse, EventClass, FinalStatus, NonBlockingProductionReaderAdapter,
    RTUnderrunV2Verifier,
)

G1_WORKER = Path(__file__).with_name("pcm_stream_g1_worker.py")
EXPECTED = 12_800
PATTERN = bytes(((i * 73 + 19) & 0xFF) for i in range(EXPECTED))


def _tone(path: Path) -> None:
    a = array("h")
    for i in range(1600):
        a.append(int(3000 * math.sin(2 * math.pi * 440 * i / 48000)))
        a.append(int(2000 * math.sin(2 * math.pi * 660 * i / 48000)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(a.tobytes())


def _project(tmp_path: Path) -> Project:
    src = tmp_path / "g1_two_frames.wav"; _tone(src)
    fps = FrameRate(30, 1)
    asset = MediaAsset(id="a", name="a", path=str(src), duration_frames=2, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="c", timeline_start=0, source_in=0, source_out=2)])
    seq = Sequence(id="seq_g1", name="g1", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
    p = Project(id="project_g1", name="g1", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)
    p.validate(check_files=True); return p


def _start(tmp_path: Path, monkeypatch, mode: str = "controlled"):
    p = _project(tmp_path); plan = plan_audio_export(p, check_files=True)
    grant = AudioDecodeAuthorization(plan.plan_id, ("pcm_s16le_fixture",), "S5/G1 verification-only fixture scope")
    monkeypatch.setattr(pcm_stream, "_worker_command", lambda launch, lease: [str(launch.python_executable), "-u", str(G1_WORKER), str(lease), mode])
    config = PCMStreamConfig(max_buffer_bytes=16_384, read_chunk_bytes=4096)
    return AudioExportSession.start_pcm_stream(
        p, decode_authorization=grant, config=config, launch=get_standalone_launch())


def _wait(predicate, timeout: float = 10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate(): return
        time.sleep(0.002)
    raise AssertionError("G1 wait timeout")


def _emit(handle, nbytes: int) -> None:
    path = handle._lease / "g1_command.txt"; tmp = path.with_suffix(".tmp")
    tmp.write_text(f"emit {nbytes}\n", encoding="ascii"); tmp.replace(path)


def _assert_clean(handle, result):
    handle.close(timeout=10)
    assert handle.closed and not handle._reader_thread.is_alive() and not handle._coord_thread.is_alive()
    assert handle._proc.poll() is not None and handle._pipe.closed and handle._stderr_stream.closed and not handle._lease.exists()
    assert result.lease_cleanup_ok and result.worker_exited and result.reader_exited and result.pipe_closed and result.cleanup_error is None
    assert not any(t.name.startswith(("PCMReader-", "PCMCoord-")) for t in threading.enumerate())


def test_s5_g1_real_handle_nonblocking_adapter_returns_exact_bytes_and_observes_after_unlock(tmp_path: Path, monkeypatch):
    h = _start(tmp_path, monkeypatch)
    try:
        assert type(h) is pcm_stream.PCMStreamHandle and type(h.reader) is pcm_stream.PCMChunkReader
        cv = h._cv; assert h.reader._handle is h and isinstance(cv, type(threading.Condition(threading.RLock())))
        clock = time.perf_counter_ns; adapter = NonBlockingProductionReaderAdapter(h, clock)
        v = RTUnderrunV2Verifier(expected_bytes=EXPECTED, prebuffer_target_bytes=2304, clock=clock, clock_name="perf_counter_ns",
                                 authorization=ClockAuthorization.s3_limited(), required_use=ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE,
                                 telemetry_enabled=True, ring_capacity=4096)
        _emit(h, 2304); _wait(lambda: h.reader.buffered_bytes == 2304)
        # Synthetic all-due plan for deterministic nonblocking state coverage; not a realtime start timestamp.
        v.start_play(clock() - 1_000_000_000, buffered_bytes=2304)

        def read_and_observe(seq, request):
            due = clock(); result = adapter.try_read(seq, scheduled_due_ns=due, requested_bytes=request)
            p = result.probe
            assert p.attested and p.seq == seq and p.requested_bytes == request
            assert p.lock_identity == id(cv) and p.atomic_same_lock and not p.race_possible and p.consumer_owner_ok
            assert p.lock_owned_before and p.lock_owned_after and not p.block_snapshot_race_possible
            assert p.before.Y == p.before.X + p.before.B and p.after.Y == p.after.X + p.after.B
            assert p.before.state == "streaming" or p.try_kind == "eof"
            # The adapter has left the real Condition; ownership must be false before verifier execution.
            assert not cv._is_owned() and threading.get_ident() == h._consumer_owner
            v.observe(p)
            assert not cv._is_owned()
            return result

        r1 = read_and_observe(1, 4096)
        assert r1.probe.try_kind == "partial" and r1.probe.returned_bytes == 2304 and r1.data == PATTERN[:2304]
        assert (r1.probe.before.X, r1.probe.before.Y, r1.probe.before.B) == (0, 2304, 2304)
        assert (r1.probe.after.X, r1.probe.after.Y, r1.probe.after.B) == (2304, 2304, 0)

        r2 = read_and_observe(2, 4096)
        assert r2.data is None and r2.probe.try_kind == "empty" and r2.probe.returned_bytes is None
        assert (r2.probe.before.X, r2.probe.before.Y, r2.probe.before.B) == (2304, 2304, 0)
        assert (r2.probe.after.X, r2.probe.after.Y, r2.probe.after.B) == (2304, 2304, 0)

        _emit(h, 4096); _wait(lambda: h.reader.buffered_bytes == 4096)
        r3 = read_and_observe(3, 4096)
        assert r3.probe.try_kind == "full" and r3.probe.returned_bytes == 4096 and r3.data == PATTERN[2304:6400]
        assert (r3.probe.before.X, r3.probe.before.Y, r3.probe.before.B) == (2304, 6400, 4096)
        assert (r3.probe.after.X, r3.probe.after.Y, r3.probe.after.B) == (6400, 6400, 0)

        _emit(h, 6400); _wait(lambda: h.reader.buffered_bytes == 6400)
        r4 = read_and_observe(4, 4096)
        assert r4.probe.try_kind == "full" and r4.data == PATTERN[6400:10496]
        assert (r4.probe.before.X, r4.probe.before.Y, r4.probe.before.B) == (6400, 12800, 6400)
        assert (r4.probe.after.X, r4.probe.after.Y, r4.probe.after.B) == (10496, 12800, 2304)
        r5 = read_and_observe(5, 2304)
        assert r5.probe.try_kind == "full" and r5.probe.returned_bytes == 2304 and r5.data == PATTERN[10496:12800]
        assert (r5.probe.after.X, r5.probe.after.Y, r5.probe.after.B) == (12800, 12800, 0)
        got = b"".join(x.data for x in (r1, r3, r4, r5))
        assert got == PATTERN and len(got) == EXPECTED and hashlib.sha256(got).hexdigest() == hashlib.sha256(PATTERN).hexdigest()
        _wait(lambda: h.state in (PCMStreamState.SOURCE_EOF, PCMStreamState.COMPLETED))
        core = h.finish(timeout=15)
        assert core.state is PCMStreamState.COMPLETED and core.outcome is PCMStreamOutcome.COMPLETED
        assert (core.expected_pcm_bytes, core.delivered_pcm_bytes, core.consumed_pcm_bytes) == (EXPECTED, EXPECTED, EXPECTED)
        assert core.discarded_buffer_bytes == 0 and core.peak_buffer_bytes <= 16384 and core.observed_excess_bytes == 0

        # Terminal completed: real try returns b"" without consuming. It is core
        # terminal evidence, not a still-due demand; do not feed it as demand to
        # observe (there are zero remaining due bytes). Adapter/owner still hold same lock.
        r6 = adapter.try_read(6, scheduled_due_ns=clock(), requested_bytes=4)
        p6 = r6.probe
        assert r6.data == b"" and p6.try_kind == "eof" and p6.returned_bytes == 0 and p6.attested
        assert (p6.before.X, p6.before.Y, p6.before.B) == (EXPECTED, EXPECTED, 0)
        assert p6.after == p6.before and p6.after.state == "completed"
        assert p6.lock_identity == id(cv) and p6.atomic_same_lock and p6.consumer_owner_ok and not cv._is_owned()
        result = v.finish(core_outcome="completed", consumed_bytes=core.consumed_pcm_bytes)
        assert result.final_status is not FinalStatus.INSTRUMENTATION_INVALID, (result.final_status, result.instrumentation_errors, [(f.subtype, f.seq) for f in result.findings])
        assert result.final_status is FinalStatus.FAIL_SUPPLY and not result.passed
        # Deliberate partial + empty probes are classified as supply evidence, not hidden/discarded.
        assert result.by_class(EventClass.SUPPLY_SHORTFALL) and any(f.subtype == "PARTIAL_IMMEDIATE" or f.seq == 1 for f in result.by_class(EventClass.SUPPLY_SHORTFALL))
        assert [e["kind"] for e in result.ring_events].count("demand_probe") == 5 and result.ring_dropped == 0 and len(result.ring_events) == 6
        # Evidence is immutable and a fresh public construction/replacement is not attested.
        assert replace(p6).attested is False and p6.attested is True
        _assert_clean(h, core)
    finally:
        if not h.closed:
            try: h.close(timeout=5)
            except Exception: pass


def test_s5_g1_real_handle_terminal_failure_and_cancel_are_typed_not_unknown_exceptions(tmp_path: Path, monkeypatch):
    h = _start(tmp_path, monkeypatch, mode="fail_empty")
    try:
        _wait(lambda: h.state is PCMStreamState.FAILED)
        adapter = NonBlockingProductionReaderAdapter(h, time.perf_counter_ns)
        result = adapter.try_read(1, scheduled_due_ns=time.perf_counter_ns(), requested_bytes=32)
        assert result.data is None and result.probe.try_kind == "failure" and result.probe.attested
        assert result.probe.atomic_same_lock and result.probe.lock_owned_before and result.probe.lock_owned_after and result.probe.consumer_owner_ok
        assert result.probe.before == result.probe.after and result.probe.after.state == "failed"
        assert (result.probe.before.X, result.probe.before.Y, result.probe.before.B) == (0, 0, 0) and result.probe.before.Y == result.probe.before.X + result.probe.before.B
        h.close(timeout=10)
    finally:
        if not h.closed:
            try: h.close(timeout=5)
            except Exception: pass

    h2 = _start(tmp_path, monkeypatch, mode="blocked")
    try:
        _wait(lambda: h2.state is PCMStreamState.STREAMING)
        core_cancel = h2.stop(timeout=10)
        assert core_cancel.state is PCMStreamState.CANCELLED and core_cancel.outcome is PCMStreamOutcome.CANCELLED_BY_CALLER
        adapter2 = NonBlockingProductionReaderAdapter(h2, time.perf_counter_ns)
        result2 = adapter2.try_read(1, scheduled_due_ns=time.perf_counter_ns(), requested_bytes=32)
        assert result2.data is None and result2.probe.try_kind == "cancelled" and result2.probe.attested
        assert result2.probe.atomic_same_lock and result2.probe.consumer_owner_ok and result2.probe.before == result2.probe.after
        assert result2.probe.after.state == "cancelled" and result2.probe.before.Y == result2.probe.before.X + result2.probe.before.B == 0
        h2.close(timeout=10)
    finally:
        if not h2.closed:
            try: h2.close(timeout=5)
            except Exception: pass
