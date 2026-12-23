"""Stage S.5/G2 verification-only blocking adapter on the REAL PCMStreamHandle.

The production handle, PCMChunkReader, reader/coordinator threads and existing
Condition(RLock) are used unmodified. A test helper replaces only the worker
command for deterministic pipe timing. These are adversarial/controlled tests,
not real MLT acceptance; real S1/S2 epochs are recorded by the G2 script.
"""
from __future__ import annotations

from array import array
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
import underrun_v2 as u

G1_WORKER = Path(__file__).with_name("pcm_stream_g1_worker.py")
EXPECTED = 12_800; CLOCK = time.perf_counter_ns
PATTERN = bytes(((i * 73 + 19) & 0xFF) for i in range(EXPECTED))


def _tone(path: Path) -> None:
    a = array("h")
    for i in range(1600):
        a.append(int(3000 * math.sin(2 * math.pi * 440 * i / 48000))); a.append(int(2000 * math.sin(2 * math.pi * 660 * i / 48000)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(a.tobytes())


def _start(tmp_path: Path, monkeypatch, mode="controlled"):
    src = tmp_path / "g2_two_frames.wav"; _tone(src); fps = FrameRate(30, 1)
    asset = MediaAsset(id="a", name="a", path=str(src), duration_frames=2, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="c", timeline_start=0, source_in=0, source_out=2)])
    seq = Sequence(id="seq_g2", name="g2", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
    p = Project(id="project_g2", name="g2", settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48000), media_assets=[asset], sequences=[seq], active_sequence_id=seq.id); p.validate(check_files=True)
    plan = plan_audio_export(p, check_files=True); grant = AudioDecodeAuthorization(plan.plan_id, ("pcm_s16le_fixture",), "S5/G2 controlled verification fixture")
    monkeypatch.setattr(pcm_stream, "_worker_command", lambda launch, lease: [str(launch.python_executable), "-u", str(G1_WORKER), str(lease), mode])
    return AudioExportSession.start_pcm_stream(
        p, decode_authorization=grant,
        config=PCMStreamConfig(max_buffer_bytes=16_384, read_chunk_bytes=4096),
        launch=get_standalone_launch())


def _wait(predicate, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate(): return
        time.sleep(0.002)
    raise AssertionError("G2 wait timeout")


def _write_cmd(handle, text: str) -> None:
    path = handle._lease / "g1_command.txt"; tmp = path.with_suffix(".tmp"); tmp.write_text(text, encoding="ascii"); tmp.replace(path)


def _synthetic_verifier(u):
    # Unit classification harness only: synthetic past t_play/all-due, not realtime prebuffer evidence.
    v = u.RTUnderrunV2Verifier(expected_bytes=EXPECTED, prebuffer_target_bytes=4, clock=CLOCK, clock_name="perf_counter_ns",
                                authorization=u.ClockAuthorization.s3_limited(), required_use=u.ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE,
                                telemetry_enabled=True, ring_capacity=4096)
    v.start_play(CLOCK() - 1_000_000_000, buffered_bytes=4); assert not v._instrumentation_errors
    return v


def _cleanup_stop(handle):
    core = handle.result
    if core is None: core = handle.stop(timeout=10)
    handle.close(timeout=10)
    assert handle.closed and not handle._reader_thread.is_alive() and not handle._coord_thread.is_alive() and handle._proc.poll() is not None
    assert handle._pipe.closed and handle._stderr_stream.closed and not handle._lease.exists()
    assert not any(t.name.startswith(("PCMReader-", "PCMCoord-")) for t in threading.enumerate())
    assert core.lease_cleanup_ok and core.worker_exited and core.reader_exited and core.pipe_closed and core.cleanup_error is None
    return core


def test_s5_g2_real_handle_empty_to_blocking_bytes_waits_on_real_condition_and_returns_same_bytes(tmp_path: Path, monkeypatch):
    h = _start(tmp_path, monkeypatch); adapter = u.BlockingProductionReaderAdapter(h, CLOCK); cv = h._cv
    tracker = u.ConditionWaitObserver(cv, CLOCK)
    try:
        _write_cmd(h, "later 30 2304")
        with tracker:
            res = adapter.read_chunk(1, scheduled_due_ns=CLOCK(), requested_bytes=4096, timeout=2.0)
        assert res.used_blocking_continuation and res.data == PATTERN[:2304] and len(res.data) == 2304
        p = res.probe; assert p.attested and p.try_kind == "empty" and p.block_kind == "bytes" and p.block_returned_bytes == 2304
        assert not cv._is_owned()
        assert p.blocking_start_ns is not None and p.blocking_start_ns >= p.lock_release_boundary_before_exit_ns
        assert p.blocking_end_ns >= p.blocking_start_ns and res.call_return_ns >= p.blocking_end_ns
        assert p.before == p.after and (p.before.X, p.before.Y, p.before.B) == (0, 0, 0)
        assert (p.after_block.X, p.after_block.Y, p.after_block.B) == (2304, 2304, 0)
        assert p.after_block.X == p.after.X + p.block_returned_bytes and p.after_block.Y >= p.after.Y and p.after_block.Y == p.after_block.X + p.after_block.B
        assert p.block_snapshot_race_possible is False and p.atomic_same_lock and p.consumer_owner_ok and p.lock_identity == id(cv)
        assert tracker.count >= 1 and tracker.snapshot()[0]["thread_id"] == threading.get_ident() and tracker.snapshot()[0]["returned_ns"] >= tracker.snapshot()[0]["entered_ns"]
        v = _synthetic_verifier(u); assert not cv._is_owned(); v.observe(p)
        core = _cleanup_stop(h)
        r = v.finish(core_outcome="cancelled_by_caller", consumed_bytes=core.consumed_pcm_bytes)
        assert not r.instrumentation_errors and r.final_status is u.FinalStatus.FAIL_CORE and not r.passed
        supply = r.by_class(u.EventClass.SUPPLY_SHORTFALL); assert supply and supply[0].details["block_kind"] == "bytes"
    finally:
        tracker.restore()
        if not h.closed:
            try: h.close(timeout=5)
            except Exception: pass


def test_s5_g2_real_handle_empty_to_blocking_timeout_records_counters_and_releases_resources(tmp_path: Path, monkeypatch):
    h = _start(tmp_path, monkeypatch); adapter = u.BlockingProductionReaderAdapter(h, CLOCK); tracker = u.ConditionWaitObserver(h._cv, CLOCK)
    try:
        with tracker:
            res = adapter.read_chunk(1, scheduled_due_ns=CLOCK(), requested_bytes=4096, timeout=0.05)
        p = res.probe
        assert res.data is None and p.try_kind == "empty" and p.block_kind == "timeout" and p.block_returned_bytes == 0
        assert tracker.count >= 1 and p.blocking_end_ns >= p.blocking_start_ns and res.call_return_ns >= p.blocking_end_ns
        assert p.before == p.after == p.after_block and (p.before.X, p.before.Y, p.before.B) == (0, 0, 0)
        assert p.after_block.Y == p.after_block.X + p.after_block.B and p.block_snapshot_race_possible is False
        v = _synthetic_verifier(u); v.observe(p)
        core = _cleanup_stop(h); assert core.state is PCMStreamState.CANCELLED
        r = v.finish(core_outcome="cancelled_by_caller", consumed_bytes=core.consumed_pcm_bytes)
        assert not r.instrumentation_errors and r.final_status is u.FinalStatus.FAIL_CORE and not r.passed
        supply = r.by_class(u.EventClass.SUPPLY_SHORTFALL); assert len(supply) == 1 and supply[0].timeout is True and supply[0].details["block_kind"] == "timeout"
    finally:
        tracker.restore()
        if not h.closed:
            try: h.close(timeout=5)
            except Exception: pass


def test_s5_g2_real_handle_empty_to_blocking_failure_cancel_are_typed_probes_after_real_wait(tmp_path: Path, monkeypatch):
    # Failure while genuinely blocked in cv.wait.
    h = _start(tmp_path, monkeypatch, mode="hold_fail"); adapter = u.BlockingProductionReaderAdapter(h, CLOCK); tracker = u.ConditionWaitObserver(h._cv, CLOCK)
    released = threading.Thread(target=lambda: (tracker.wait_entered.wait(5) and (h._lease / "g1_fail_now").write_text("fail", encoding="ascii")), daemon=True); released.start()
    try:
        with tracker: res = adapter.read_chunk(1, scheduled_due_ns=CLOCK(), requested_bytes=4096, timeout=5.0)
        released.join(5); p = res.probe
        assert res.data is None and p.try_kind == "empty" and p.block_kind == "failure" and p.block_returned_bytes == 0 and tracker.count >= 1
        assert p.after_block.state == "failed" and p.after_block.X == p.after.X and p.after_block.Y == p.after_block.X + p.after_block.B
        v = _synthetic_verifier(u); v.observe(p); core = _cleanup_stop(h); assert core.state is PCMStreamState.FAILED
        r = v.finish(core_outcome="consumer_error", consumed_bytes=core.consumed_pcm_bytes)
        assert not r.instrumentation_errors and r.final_status is u.FinalStatus.FAIL_CORE and any(f.subtype == "BLOCK_FAILURE" for f in r.by_class(u.EventClass.CORE_FAILURE))
    finally:
        tracker.restore()
        if not h.closed:
            try: h.close(timeout=5)
            except Exception: pass

    # Cancellation by another thread while this same consumer is blocked.
    h2 = _start(tmp_path, monkeypatch, mode="blocked"); adapter2 = u.BlockingProductionReaderAdapter(h2, CLOCK); tracker2 = u.ConditionWaitObserver(h2._cv, CLOCK); box = {}
    def stopper():
        if tracker2.wait_entered.wait(5): box["core"] = h2.stop(timeout=10)
    stopper_thread = threading.Thread(target=stopper, daemon=True); stopper_thread.start()
    try:
        with tracker2: res2 = adapter2.read_chunk(1, scheduled_due_ns=CLOCK(), requested_bytes=4096, timeout=5.0)
        stopper_thread.join(10); p2 = res2.probe
        assert res2.data is None and p2.block_kind == "cancelled" and p2.block_returned_bytes == 0 and tracker2.count >= 1
        assert p2.after_block.state == "cancelled" and p2.after_block.X == p2.after.X and p2.after_block.Y == p2.after_block.X + p2.after_block.B
        v2 = _synthetic_verifier(u); v2.observe(p2); core2 = _cleanup_stop(h2); assert core2.state is PCMStreamState.CANCELLED
        r2 = v2.finish(core_outcome="cancelled_by_caller", consumed_bytes=core2.consumed_pcm_bytes)
        assert not r2.instrumentation_errors and r2.final_status is u.FinalStatus.FAIL_CORE and any(f.subtype == "BLOCK_CANCELLED" for f in r2.by_class(u.EventClass.CORE_FAILURE))
    finally:
        tracker2.restore()
        if not h2.closed:
            try: h2.close(timeout=5)
            except Exception: pass


def test_s5_g2_real_handle_empty_to_blocking_eof_waits_for_actual_completion(tmp_path: Path, monkeypatch):
    h = _start(tmp_path, monkeypatch, mode="hold_eof"); cv = h._cv
    try:
        _wait(lambda: h.state is PCMStreamState.SOURCE_EOF and h.reader.buffered_bytes == EXPECTED)
        got = bytearray()
        while len(got) < EXPECTED:
            req = min(4096, EXPECTED - len(got)); data = h.reader.try_read_chunk(req)
            assert data and len(data) == req; got.extend(data)
        assert bytes(got) == PATTERN and h.reader.buffered_bytes == 0 and h.state is PCMStreamState.SOURCE_EOF
        tracker = u.ConditionWaitObserver(cv, CLOCK); adapter = u.BlockingProductionReaderAdapter(h, CLOCK)
        def release_worker():
            if tracker.wait_entered.wait(5): (h._lease / "g1_release_eof").write_text("go", encoding="ascii")
        releasing = threading.Thread(target=release_worker, daemon=True); releasing.start()
        try:
                with tracker: terminal = adapter.read_chunk(1, scheduled_due_ns=CLOCK(), requested_bytes=4, timeout=5.0)
        finally: tracker.restore()
        releasing.join(5); p = terminal.probe
        assert terminal.data == b"" and terminal.used_blocking_continuation and p.try_kind == "empty" and p.block_kind == "eof" and p.block_returned_bytes == 0 and tracker.count >= 1
        assert p.before.state == "source_eof" and (p.before.X, p.before.Y, p.before.B) == (EXPECTED, EXPECTED, 0)
        assert p.after_block.state == "completed" and (p.after_block.X, p.after_block.Y, p.after_block.B) == (EXPECTED, EXPECTED, 0)
        assert p.after_block.X == p.after.X + p.block_returned_bytes and p.after_block.Y >= p.after.Y and p.after_block.Y == p.after_block.X + p.after_block.B
        assert p.block_snapshot_race_possible is False and p.atomic_same_lock and p.consumer_owner_ok
        core = _cleanup_stop(h); assert core.state is PCMStreamState.COMPLETED and core.outcome is PCMStreamOutcome.COMPLETED
        assert (core.delivered_pcm_bytes, core.consumed_pcm_bytes, core.discarded_buffer_bytes) == (EXPECTED, EXPECTED, 0)
        # The normal terminal EOF itself is core evidence, not an overdue demand.
        # If an expected byte were still outstanding, the same actual Probe would be an
        # early-EOF CORE_FAILURE classification (not INSTRUMENTATION_INVALID).
        early = u.RTUnderrunV2Verifier(expected_bytes=EXPECTED + 4, prebuffer_target_bytes=4, clock=CLOCK, clock_name="perf_counter_ns",
                                       authorization=u.ClockAuthorization.s3_limited(), required_use=u.ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE,
                                       telemetry_enabled=True, ring_capacity=4096)
        early.start_play(CLOCK() - 1_000_000_000, buffered_bytes=4); early.observe(p)
        er = early.finish(core_outcome="completed", consumed_bytes=core.consumed_pcm_bytes)
        assert er.final_status is u.FinalStatus.FAIL_CORE and not er.passed and not er.instrumentation_errors, er.instrumentation_errors
        assert any(f.subtype == "EARLY_EOF_DURING_BLOCK" for f in er.findings)
    finally:
        if not h.closed:
            try: h.close(timeout=5)
            except Exception: pass


def test_s5_g2_initial_try_with_ready_data_stays_nonblocking_and_never_calls_condition_wait(tmp_path: Path, monkeypatch):
    h = _start(tmp_path, monkeypatch); adapter = u.BlockingProductionReaderAdapter(h, CLOCK); tracker = u.ConditionWaitObserver(h._cv, CLOCK)
    try:
        _write_cmd(h, "emit 2304"); _wait(lambda: h.reader.buffered_bytes == 2304)
        with tracker: res = adapter.read_chunk(1, scheduled_due_ns=CLOCK(), requested_bytes=4096, timeout=2.0)
        p = res.probe
        assert not res.used_blocking_continuation and tracker.count == 0
        assert res.data == PATTERN[:2304] and p.try_kind == "partial" and p.blocking_start_ns is None and p.blocking_end_ns is None and p.block_kind is None
        assert p.after_block is None and p.block_returned_bytes == 0 and p.atomic_same_lock and p.consumer_owner_ok
        assert (p.after.X, p.after.Y, p.after.B) == (2304, 2304, 0)
        _cleanup_stop(h); assert not h._cv._is_owned()
    finally:
        tracker.restore()
        if not h.closed:
            try: h.close(timeout=5)
            except Exception: pass


def test_s5_g2_counter_inconsistency_after_block_marks_race_and_invalid_never_passes(tmp_path: Path, monkeypatch):
    h = _start(tmp_path, monkeypatch); adapter = u.BlockingProductionReaderAdapter(h, CLOCK); tracker = u.ConditionWaitObserver(h._cv, CLOCK)
    original = adapter.nonblocking._snapshot_locked; calls = [0]
    def corrupted_after_block():
        c = original(); calls[0] += 1
        if calls[0] == 3: return u.Counters(c.X + 4, c.Y + 4, c.B, c.state)
        return c
    adapter.nonblocking._snapshot_locked = corrupted_after_block
    try:
        _write_cmd(h, "later 30 2304")
        with tracker: res = adapter.read_chunk(1, scheduled_due_ns=CLOCK(), requested_bytes=4096, timeout=2.0)
        p = res.probe; assert res.data == PATTERN[:2304] and p.block_kind == "bytes" and calls[0] == 3 and tracker.count >= 1
        assert p.after_block.X == p.after.X + p.block_returned_bytes + 4 and p.after_block.Y == p.after_block.X + p.after_block.B
        assert p.block_snapshot_race_possible is True and p.attested and p.atomic_same_lock
        v = _synthetic_verifier(u); v.observe(p); _cleanup_stop(h)
        r = v.finish(core_outcome="cancelled_by_caller")
        assert r.final_status is u.FinalStatus.INSTRUMENTATION_INVALID and not r.passed and "BLOCK_SNAPSHOT_X_INCREMENT_INCONSISTENT" in r.instrumentation_errors
        assert not r.by_class(u.EventClass.SUPPLY_SHORTFALL) or not r.passed
    finally:
        tracker.restore()
        if not h.closed:
            try: h.close(timeout=5)
            except Exception: pass


def test_s5_g2_wrong_consumer_thread_rejected_not_swallowed(tmp_path: Path, monkeypatch):
    h = _start(tmp_path, monkeypatch); adapter = u.BlockingProductionReaderAdapter(h, CLOCK); cv = h._cv
    try:
        assert h.reader.try_read_chunk(4) is None and h._consumer_owner == threading.get_ident()
        box = {}
        def wrong_thread():
            try: adapter.read_chunk(1, scheduled_due_ns=CLOCK(), requested_bytes=4096, timeout=0.2)
            except BaseException as exc: box["error"] = type(exc).__name__
        t = threading.Thread(target=wrong_thread, name="G2WrongConsumer"); t.start(); t.join(5)
        assert box.get("error") == "PCMStreamConsumerOwnershipError" and h._consumer_owner == threading.get_ident() and not cv._is_owned()
        assert h.reader.buffered_bytes == 0 and h._delivered == 0 and h._consumed == 0
        _cleanup_stop(h)
    finally:
        if not h.closed:
            try: h.close(timeout=5)
            except Exception: pass
