"""Race tests for the independent Qt-side PCM authorization coordinator."""
from __future__ import annotations

from pathlib import Path
import shutil
import threading
import time
import wave

import pytest

from mediastudio.core.project import (
    Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind,
)
from mediastudio.engines.mlt import pcm_authorization
from mediastudio.engines.mlt.pcm_authorization import PCMGrantError, ProductionPCMAuthorizer
from mediastudio.engines.mlt.pcm_runtime_identity import (
    RuntimeDeploymentCheck, capture_runtime_closure,
)
from mediastudio.playback.pcm_authorization_coordinator import (
    PCMAuthorizationCoordinator, PCMAuthorizationResult, PCMCoordinatorThreadError,
)
from mediastudio.playback import pcm_authorization_coordinator as coordinator_module


FPS = FrameRate(30, 1)


def _make_closure(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    runtime = directory / "runtime"; runtime.mkdir()
    (runtime / "sentinel.bin").write_bytes(b"pinned runtime sentinel")
    python_home = directory / "python_home"; python_home.mkdir()
    (python_home / "stdlib.py").write_text("VALUE = 1\n", encoding="utf-8")
    (python_home / "python.exe").write_bytes(b"fake interpreter identity file")
    site = directory / "site-packages"; site.mkdir()
    (site / "dependency.py").write_text("DEP = 2\n", encoding="utf-8")
    source = directory / "worker_source"; source.mkdir()
    (source / "worker.py").write_text("WORKER = 3\n", encoding="utf-8")
    return capture_runtime_closure(
        runtime_root=runtime, python_executable=python_home / "python.exe",
        python_home=python_home, site_packages=site, source_root=source,
        ffprobe_path=shutil.which("ffprobe"), ffplay_path=shutil.which("ffplay"),
        deployment_root=Path(runtime).anchor,
    )


@pytest.fixture(scope="module")
def closure(tmp_path_factory):
    return _make_closure(tmp_path_factory.mktemp("pcm-coordinator-closure"))


@pytest.fixture(autouse=True)
def allow_writable_synthetic_test_closures(monkeypatch):
    monkeypatch.setattr(
        pcm_authorization, "check_runtime_deployment_readonly_for_current_user",
        lambda c: RuntimeDeploymentCheck(True, c.file_count, 0, ()),
    )


def _write_wav(path: Path) -> None:
    frame = b"".join((1000).to_bytes(2, "little", signed=True) for _ in range(2))
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2); wav.setsampwidth(2); wav.setframerate(48_000)
        wav.writeframes(frame * 48_000)


def _project(wav: Path, name: str = "audio") -> Project:
    asset = MediaAsset(id=f"asset_{name}", name=name, path=str(wav), duration_frames=30,
                       frame_rate=FPS, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id=f"track_{name}", name=name, kind=TrackKind.AUDIO, clips=[
        Clip(id=f"clip_{name}", asset_id=asset.id, timeline_start=0, source_in=0, source_out=30),
    ])
    seq = Sequence(id="seq_test", name="coordinator test", frame_rate=FPS, width=1280, height=720,
                   audio_sample_rate=48_000, tracks=[track])
    return Project(id="project_test", name="coordinator test", settings=ProjectSettings(frame_rate=FPS),
                   media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)


def _authorized(tmp_path: Path, closure, name: str = "audio", *, authorizer=None):
    authorizer = authorizer or ProductionPCMAuthorizer(runtime_closure=closure)
    wav = tmp_path / f"{name}.wav"; _write_wav(wav)
    project = _project(wav, name)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed, decision.denial
    return authorizer, decision.grant


def _poll_until(coordinator: PCMAuthorizationCoordinator, predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        coordinator.poll()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"coordinator state timeout: {coordinator.state} "
                         f"last={coordinator.last_result} stale={coordinator.stale_result_count}")


def _wait_outcome_available(coordinator: PCMAuthorizationCoordinator, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not coordinator._outcomes.empty():
            return
        time.sleep(0.005)
    raise AssertionError("worker outcome was not queued in time")


def _slow_wrapper(authorizer, monkeypatch, *, block_request_id: str):
    original = authorizer.verify_epoch_verification
    entered = threading.Event(); release = threading.Event(); seen = []

    def wrapper(ticket, *, is_cancelled=None):
        seen.append(ticket)
        if ticket.request_id == block_request_id:
            entered.set()
            assert release.wait(10)
        return original(ticket, is_cancelled=is_cancelled)

    monkeypatch.setattr(authorizer, "verify_epoch_verification", wrapper)
    return entered, release, seen


def test_play_then_seek_supersedes_old_request_and_only_latest_commits(qapp, tmp_path, closure, monkeypatch):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    events: list[PCMAuthorizationResult] = []
    coordinator.resultReady.connect(events.append)
    coordinator.set_context(grant, project_revision=1)
    entered, release, seen = _slow_wrapper(authorizer, monkeypatch, block_request_id="seek-A")
    try:
        old = coordinator.request_epoch(request_id="seek-A", ttl_seconds=30)
        assert entered.wait(5)
        latest = coordinator.request_epoch(request_id="seek-B", ttl_seconds=30)
        assert latest > old and coordinator.generation == latest
        assert coordinator.state == "verifying"
        assert coordinator.take_permit() is None
        release.set()
        _poll_until(coordinator, lambda: coordinator.state == "ready")
        assert coordinator.last_result == PCMAuthorizationResult("ready", latest, "seek-B")
        assert coordinator.stale_result_count >= 1
        assert [t.request_id for t in seen] == ["seek-A", "seek-B"]
        assert authorizer._tickets[seen[0].ticket_id].status == "CANCELLED"
        ready = coordinator.take_permit()
        assert ready is not None and ready.request_generation == latest and ready.request_id == "seek-B"
        assert ready.grant_id == grant.grant_id and ready.project_revision == 1
        assert coordinator.take_permit() is None
        snap = authorizer.snapshot(grant)
        assert snap.active_epochs == 1 and snap.lifecycle == "OPEN"
        authorizer.release_unstarted_permit(ready.permit, reason="controller_takeover_failed")
        assert authorizer.snapshot(grant).active_epochs == 0
        assert any(event.state == "ready" and event.request_generation == latest for event in events)
    finally:
        release.set(); coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_pause_after_verification_before_poll_discards_late_result(qapp, tmp_path, closure, monkeypatch):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    original = authorizer.verify_epoch_verification
    completed = threading.Event(); seen = []

    def wrapper(ticket, *, is_cancelled=None):
        seen.append(ticket)
        result = original(ticket, is_cancelled=is_cancelled)
        completed.set()
        return result

    monkeypatch.setattr(authorizer, "verify_epoch_verification", wrapper)
    try:
        old = coordinator.request_epoch(request_id="play", ttl_seconds=30)
        assert completed.wait(10)
        _wait_outcome_available(coordinator)
        assert authorizer._tickets[seen[0].ticket_id].status == "VERIFIED"
        cancelled = coordinator.invalidate("pause")
        assert cancelled > old and coordinator.state == "cancelled"
        assert coordinator.last_result.code == "pause"
        events = coordinator.poll()  # late VERIFIED outcome arrives but generation is stale
        assert events == [] and coordinator.stale_result_count == 1
        assert coordinator.state == "cancelled"
        assert authorizer.snapshot(grant).active_epochs == 0
        assert coordinator.take_permit() is None
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_ticket_expiring_while_queued_behind_old_verification_is_denied(qapp, tmp_path, closure, monkeypatch):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    entered, release, _seen = _slow_wrapper(authorizer, monkeypatch, block_request_id="slow-A")
    try:
        old = coordinator.request_epoch(request_id="slow-A", ttl_seconds=30)
        assert entered.wait(5)
        latest = coordinator.request_epoch(request_id="queued-B", ttl_seconds=0.05)
        assert latest > old
        queued_ticket = coordinator._active_job.ticket
        while time.monotonic() <= queued_ticket.expires_at:
            time.sleep(0.005)
        release.set()
        _poll_until(coordinator, lambda: coordinator.state in ("denied", "failed"))
        assert coordinator.last_result == PCMAuthorizationResult(
            "denied", latest, "queued-B", "ticket_expired", coordinator.last_result.message)
        assert coordinator.take_permit() is None
        snap = authorizer.snapshot(grant)
        assert snap.active_epochs == 0 and snap.lifecycle == "OPEN"
    finally:
        release.set(); coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_close_while_verifying_rejects_late_result_and_worker_stops(qapp, tmp_path, closure, monkeypatch):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    entered, release, _seen = _slow_wrapper(authorizer, monkeypatch, block_request_id="pending")
    try:
        coordinator.request_epoch(request_id="pending", ttl_seconds=30)
        assert entered.wait(5)
        t0 = time.perf_counter(); coordinator.close()
        assert time.perf_counter() - t0 < 0.2
        assert coordinator.state == "closed"
        release.set()
        assert coordinator.wait_for_worker(5)
        assert coordinator.poll() == []
        assert coordinator.stale_result_count >= 1
        assert coordinator.take_permit() is None
        assert authorizer.snapshot(grant).active_epochs == 0
        with pytest.raises(PCMGrantError) as raised:
            coordinator.request_epoch(request_id="after-close")
        assert raised.value.code == "coordinator_closed"
    finally:
        release.set(); coordinator.close()
        authorizer.revoke(grant)


def test_close_reclaims_unclaimed_ready_permit(qapp, tmp_path, closure):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    try:
        coordinator.request_epoch(request_id="ready")
        _poll_until(coordinator, lambda: coordinator.state == "ready")
        assert authorizer.snapshot(grant).active_epochs == 1
        coordinator.close()
        snap = authorizer.snapshot(grant)
        assert snap.active_epochs == 0 and snap.lifecycle == "OPEN"
        assert coordinator.take_permit() is None
        assert coordinator.wait_for_worker(5)
    finally:
        authorizer.revoke(grant)


def test_project_switch_invalidates_old_request_and_uses_new_grant(qapp, tmp_path, closure, monkeypatch):
    authorizer, old_grant = _authorized(tmp_path, closure, "audio-old")
    _other, new_grant = _authorized(tmp_path, closure, "audio-new", authorizer=authorizer)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(old_grant, project_revision=1)
    entered, release, seen = _slow_wrapper(authorizer, monkeypatch, block_request_id="project-A")
    try:
        old = coordinator.request_epoch(request_id="project-A", ttl_seconds=30)
        assert entered.wait(5)
        switched = coordinator.set_context(new_grant, project_revision=2)
        assert switched > old and coordinator.state == "idle"
        assert coordinator.project_revision == 2
        release.set()
        _poll_until(coordinator, lambda: coordinator.stale_result_count >= 1)
        assert coordinator.state == "idle"
        assert authorizer.snapshot(old_grant).active_epochs == 0
        assert authorizer.snapshot(new_grant).active_epochs == 0
        latest = coordinator.request_epoch(request_id="project-B", ttl_seconds=30)
        _poll_until(coordinator, lambda: coordinator.state == "ready")
        assert coordinator.last_result == PCMAuthorizationResult("ready", latest, "project-B")
        ready = coordinator.take_permit()
        assert ready is not None and ready.grant_id == new_grant.grant_id and ready.project_revision == 2
        assert authorizer.snapshot(new_grant).active_epochs == 1
        assert authorizer.snapshot(old_grant).active_epochs == 0
        assert seen[0].grant_id == old_grant.grant_id and seen[-1].grant_id == new_grant.grant_id
        authorizer.release_unstarted_permit(ready.permit, reason="controller_takeover_failed")
    finally:
        release.set(); coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(old_grant); authorizer.revoke(new_grant)


def test_taken_permit_is_caller_owned_and_invalidate_does_not_release_it(qapp, tmp_path, closure):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    try:
        coordinator.request_epoch(request_id="taken")
        _poll_until(coordinator, lambda: coordinator.state == "ready")
        taken = coordinator.take_permit()
        assert taken is not None and coordinator.state == "taken"
        coordinator.invalidate("pause")
        assert authorizer.snapshot(grant).active_epochs == 1  # ownership already passed
        authorizer.release_unstarted_permit(taken.permit, reason="controller_takeover_failed")
        assert authorizer.snapshot(grant).active_epochs == 0
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_default_qt_timer_poll_delivers_ready_result(qapp, tmp_path, closure):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer)  # default 10 ms QTimer
    coordinator.set_context(grant, project_revision=1)
    events: list[PCMAuthorizationResult] = []
    coordinator.resultReady.connect(events.append)
    try:
        generation = coordinator.request_epoch(request_id="timer-driven")
        deadline = time.monotonic() + 10
        while not events and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert events and events[-1].state == "ready"
        assert events[-1].request_generation == generation
        ready = coordinator.take_permit()
        assert ready is not None and ready.request_generation == generation
        authorizer.release_unstarted_permit(ready.permit, reason="controller_takeover_failed")
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_authorizer_revoke_after_verification_surfaces_commit_denial(qapp, tmp_path, closure, monkeypatch):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    original = authorizer.verify_epoch_verification
    completed = threading.Event(); seen = []

    def wrapper(ticket, *, is_cancelled=None):
        seen.append(ticket)
        result = original(ticket, is_cancelled=is_cancelled)
        completed.set()
        return result

    monkeypatch.setattr(authorizer, "verify_epoch_verification", wrapper)
    try:
        generation = coordinator.request_epoch(request_id="revoked-before-commit", ttl_seconds=30)
        assert completed.wait(10)
        _wait_outcome_available(coordinator)
        assert authorizer._tickets[seen[0].ticket_id].status == "VERIFIED"
        authorizer.revoke(grant, reason="owner_revoked")
        results = coordinator.poll()
        assert len(results) == 1 and results[0].state == "denied"
        assert results[0].request_generation == generation
        assert results[0].code == "grant_generation_changed"
        assert coordinator.take_permit() is None
        snap = authorizer.snapshot(grant)
        assert snap.active_epochs == 0 and snap.lifecycle == "CLOSED"
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)


def test_coordinator_enforces_owner_thread_on_all_mutating_entry_points(qapp, tmp_path, closure):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    errors: dict[str, BaseException | None] = {}
    before_generation = coordinator.generation
    try:
        def off_thread():
            calls = {
                "set_context": lambda: coordinator.set_context(None, project_revision=99),
                "request_epoch": lambda: coordinator.request_epoch(request_id="from-wrong-thread"),
                "invalidate": lambda: coordinator.invalidate("from-wrong-thread"),
                "poll": lambda: coordinator.poll(),
                "take_permit": lambda: coordinator.take_permit(),
                "close": lambda: coordinator.close(),
            }
            for name, call in calls.items():
                try:
                    call()
                except BaseException as exc:
                    errors[name] = exc
                else:
                    errors[name] = None
        thread = threading.Thread(target=off_thread); thread.start(); thread.join(5)
        assert not thread.is_alive()
        assert set(errors) == {"set_context", "request_epoch", "invalidate", "poll", "take_permit", "close"}
        assert all(isinstance(exc, PCMCoordinatorThreadError) for exc in errors.values())
        assert coordinator.generation == before_generation
        assert coordinator.project_revision == 1 and coordinator.state == "idle"
        assert not coordinator._closed and coordinator.take_permit() is None
        # The coordinator remains usable on its real owner thread.
        generation = coordinator.request_epoch(request_id="owner-thread")
        _poll_until(coordinator, lambda: coordinator.state == "ready")
        assert coordinator.last_result.request_generation == generation
        taken = coordinator.take_permit()
        assert taken is not None and taken.request_generation == generation
        authorizer.release_unstarted_permit(taken.permit, reason="controller_takeover_failed")
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_rapid_seek_coalesces_to_one_pending_job_without_exhausting_ticket_capacity(
        qapp, tmp_path, closure, monkeypatch):
    monkeypatch.setattr(pcm_authorization, "MAX_VERIFICATION_TICKET_STATES", 16)
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    entered = threading.Event(); release = threading.Event()
    original_validate = pcm_authorization._validate_environment
    validation_calls = []

    def slow_validate(closure_arg):
        validation_calls.append(closure_arg)
        if len(validation_calls) == 1:
            entered.set()
            assert release.wait(10)
        return original_validate(closure_arg)

    monkeypatch.setattr(pcm_authorization, "_validate_environment", slow_validate)
    original_verify = authorizer.verify_epoch_verification
    verified_tickets = []

    def recording_verify(ticket, *, is_cancelled=None):
        verified_tickets.append(ticket.request_id)
        return original_verify(ticket, is_cancelled=is_cancelled)

    monkeypatch.setattr(authorizer, "verify_epoch_verification", recording_verify)
    original_prepare = authorizer.prepare_epoch_verification
    prepared_tickets = []

    def recording_prepare(grant_arg, **kwargs):
        ticket = original_prepare(grant_arg, **kwargs)
        prepared_tickets.append(ticket)
        return ticket

    monkeypatch.setattr(authorizer, "prepare_epoch_verification", recording_prepare)
    try:
        first = coordinator.request_epoch(request_id="seek-0", ttl_seconds=30)
        assert entered.wait(5)
        latest = first
        for index in range(1, 250):
            latest = coordinator.request_epoch(request_id=f"seek-{index}", ttl_seconds=30)
            assert coordinator.pending_request_count == 1
        assert len(prepared_tickets) == 250 and latest > first
        assert coordinator._pending_job.request_id == "seek-249"
        assert coordinator._running_job.request_id == "seek-0"
        # Running stays VERIFYING, newest pending stays PREPARED; all other
        # not-yet-evicted tickets are explicitly CANCELLED, not PREPARED.
        assert authorizer._tickets[prepared_tickets[0].ticket_id].status == "VERIFYING"
        assert authorizer._tickets[prepared_tickets[-1].ticket_id].status == "PREPARED"
        retained = [authorizer._tickets[t.ticket_id] for t in prepared_tickets[1:-1]
                    if t.ticket_id in authorizer._tickets]
        assert len(authorizer._tickets) <= 16
        assert retained and all(record.status == "CANCELLED" for record in retained)
        assert verified_tickets == ["seek-0"]  # worker never started any superseded pending job
        release.set()
        _poll_until(coordinator, lambda: coordinator.state == "ready")
        assert verified_tickets == ["seek-0", "seek-249"]
        assert coordinator.last_result.request_generation == latest
        assert coordinator.stale_result_count >= 1
        taken = coordinator.take_permit()
        assert taken is not None and taken.request_id == "seek-249" and taken.request_generation == latest
        assert authorizer.snapshot(grant).active_epochs == 1
        authorizer.release_unstarted_permit(taken.permit, reason="controller_takeover_failed")
        assert authorizer.snapshot(grant).active_epochs == 0
    finally:
        release.set(); coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_cancel_ticket_exception_is_diagnostic_and_does_not_fail_newly_queued_request(
        qapp, tmp_path, closure, monkeypatch):
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_BACKOFF_S", 0.0)
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    entered, release, verified_tickets = _slow_wrapper(authorizer, monkeypatch, block_request_id="seek-A")
    try:
        first = coordinator.request_epoch(request_id="seek-A", ttl_seconds=30)
        assert entered.wait(5)
        coordinator.request_epoch(request_id="seek-B", ttl_seconds=30)
        pending_b_ticket = coordinator._pending_job.ticket
        original_cancel = authorizer.cancel_epoch_verification
        fail_once = [True]

        def flaky_cancel(ticket, *, reason="cancelled_before_verification"):
            if fail_once[0]:
                fail_once[0] = False
                raise RuntimeError("injected cancel failure")
            return original_cancel(ticket, reason=reason)

        monkeypatch.setattr(authorizer, "cancel_epoch_verification", flaky_cancel)
        latest = coordinator.request_epoch(request_id="seek-C", ttl_seconds=30)
        # The new request really is queued and its call succeeded; the old
        # ticket cleanup diagnostic did not leak as a caller-visible failure.
        assert latest > first and coordinator._pending_job.request_id == "seek-C"
        assert coordinator.state == "verifying"
        assert coordinator.ticket_cancel_failures == 1
        assert "RuntimeError: injected cancel failure" in coordinator.last_ticket_cancel_error
        assert authorizer._tickets[pending_b_ticket.ticket_id].status == "PREPARED"
        coordinator.poll()  # retries the old-ticket cancellation while worker is blocked
        assert authorizer._tickets[pending_b_ticket.ticket_id].status == "CANCELLED"
        assert coordinator._ticket_cancel_retries == []
        release.set()
        _poll_until(coordinator, lambda: coordinator.state == "ready")
        assert [t.request_id for t in verified_tickets] == ["seek-A", "seek-C"]
        assert coordinator.last_result.request_generation == latest
        taken = coordinator.take_permit()
        assert taken is not None and taken.request_id == "seek-C" and taken.request_generation == latest
        authorizer.release_unstarted_permit(taken.permit, reason="controller_takeover_failed")
    finally:
        release.set(); coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_ticket_cancel_retry_stops_when_authorizer_ticket_was_pruned(qapp, tmp_path, closure, monkeypatch):
    monkeypatch.setattr(pcm_authorization, "VERIFICATION_TICKET_RETENTION_S", 0.0)
    monkeypatch.setattr(pcm_authorization, "MAX_VERIFICATION_TICKET_STATES", 1)
    authorizer, grant = _authorized(tmp_path, closure)
    old = authorizer.prepare_epoch_verification(grant, request_id="old", ttl_seconds=0.02)
    while time.monotonic() <= old.expires_at:
        time.sleep(0.005)
    authorizer.prepare_epoch_verification(grant, request_id="new", ttl_seconds=30)
    assert old.ticket_id not in authorizer._tickets
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    try:
        coordinator._cancel_ticket_if_prepared(old, "pruned")
        assert coordinator.ticket_cancel_failures == 1
        assert coordinator.ticket_cancel_abandoned == 1
        assert coordinator.pending_ticket_cancel_retries == 0
        assert "PCMGrantError[ticket_not_found]" in coordinator.last_ticket_cancel_error
        coordinator.poll()
        assert coordinator.ticket_cancel_failures == 1
        assert coordinator.pending_ticket_cancel_retries == 0
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_ticket_cancel_retries_use_backoff_and_stop_at_attempt_budget(
        qapp, tmp_path, closure, monkeypatch):
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_BACKOFF_S", 1.0)
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_BACKOFF_MAX_S", 4.0)
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_MAX_ATTEMPTS", 4)
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_WINDOW_S", 100.0)
    now = [100.0]
    monkeypatch.setattr(coordinator_module, "_monotonic", lambda: now[0])
    authorizer, grant = _authorized(tmp_path, closure)
    ticket = authorizer.prepare_epoch_verification(grant, request_id="retry", ttl_seconds=60)
    calls = []

    def always_fail(candidate, *, reason="cancelled_before_verification"):
        calls.append(candidate.ticket_id)
        raise RuntimeError("persistent cancel failure")

    monkeypatch.setattr(authorizer, "cancel_epoch_verification", always_fail)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    try:
        coordinator._cancel_ticket_if_prepared(ticket, "retry")
        assert len(calls) == 1 and coordinator.ticket_cancel_failures == 1
        record = coordinator._ticket_cancel_retries[0]
        assert (record.attempts, record.next_attempt_at) == (1, 101.0)
        coordinator.poll()
        assert len(calls) == 1  # no 10 ms-tick tight retry during backoff
        now[0] = 100.9; coordinator.poll(); assert len(calls) == 1
        now[0] = 101.0; coordinator.poll()
        assert len(calls) == 2 and record.attempts == 2 and record.next_attempt_at == 103.0
        now[0] = 102.9; coordinator.poll(); assert len(calls) == 2
        now[0] = 103.0; coordinator.poll()
        assert len(calls) == 3 and record.attempts == 3 and record.next_attempt_at == 107.0
        now[0] = 107.0; coordinator.poll()
        assert len(calls) == 4 and coordinator.ticket_cancel_failures == 4
        assert coordinator.ticket_cancel_abandoned == 1
        assert coordinator.pending_ticket_cancel_retries == 0
        now[0] = 200.0; coordinator.poll()
        assert len(calls) == 4  # abandoned retry is never attempted again
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_ticket_cancel_retry_list_capacity_evicts_oldest_with_diagnostic(
        qapp, tmp_path, closure, monkeypatch):
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_MAX_ENTRIES", 2)
    monkeypatch.setattr(coordinator_module, "_monotonic", lambda: 100.0)
    authorizer, grant = _authorized(tmp_path, closure)
    tickets = [authorizer.prepare_epoch_verification(grant, request_id=f"r{i}", ttl_seconds=60)
               for i in range(3)]

    def always_fail(candidate, *, reason="cancelled_before_verification"):
        raise RuntimeError(f"cannot cancel {candidate.request_id}")

    monkeypatch.setattr(authorizer, "cancel_epoch_verification", always_fail)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    try:
        for index, ticket in enumerate(tickets):
            coordinator._cancel_ticket_if_prepared(ticket, f"r{index}")
        assert coordinator.ticket_cancel_failures == 3
        assert coordinator.ticket_cancel_abandoned == 1
        assert coordinator.pending_ticket_cancel_retries == 2
        assert [record.ticket.request_id for record in coordinator._ticket_cancel_retries] == ["r1", "r2"]
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_ticket_cancel_retry_stops_when_lifetime_window_expires(
        qapp, tmp_path, closure, monkeypatch):
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_MAX_ATTEMPTS", 100)
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_WINDOW_S", 10.0)
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_BACKOFF_S", 10.0)
    monkeypatch.setattr(coordinator_module, "TICKET_CANCEL_RETRY_BACKOFF_MAX_S", 10.0)
    now = [100.0]
    monkeypatch.setattr(coordinator_module, "_monotonic", lambda: now[0])
    authorizer, grant = _authorized(tmp_path, closure)
    ticket = authorizer.prepare_epoch_verification(grant, request_id="aged", ttl_seconds=60)
    calls = []

    def always_fail(candidate, *, reason="cancelled_before_verification"):
        calls.append(candidate.ticket_id)
        raise RuntimeError("persistent cancel failure")

    monkeypatch.setattr(authorizer, "cancel_epoch_verification", always_fail)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    try:
        coordinator._cancel_ticket_if_prepared(ticket, "aged")
        assert len(calls) == 1 and coordinator.pending_ticket_cancel_retries == 1
        now[0] = 110.0  # the retry is due, but the 10 s lifetime window is already exhausted
        coordinator.poll()
        assert len(calls) == 1  # lifetime is checked before attempting another cancel call
        assert coordinator.ticket_cancel_abandoned == 1
        assert coordinator.pending_ticket_cancel_retries == 0
        now[0] = 200.0; coordinator.poll(); assert len(calls) == 1
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_work_in_progress_tracks_queued_verifying_and_unpolled_outcome(qapp, tmp_path, closure):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    coordinator.set_context(grant, project_revision=1)
    try:
        assert coordinator.work_in_progress is False
        coordinator.request_epoch(request_id="work-in-progress", ttl_seconds=30)
        assert coordinator.work_in_progress is True
        deadline = time.monotonic() + 10
        while coordinator._outcomes.empty() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not coordinator._outcomes.empty()
        assert coordinator.work_in_progress is True  # verified outcome queued, not polled yet
        _poll_until(coordinator, lambda: coordinator.state == "ready")
        taken = coordinator.take_permit()
        assert taken is not None
        deadline = time.monotonic() + 5
        while coordinator.work_in_progress and time.monotonic() < deadline:
            coordinator.poll()
            time.sleep(0.005)
        assert coordinator.work_in_progress is False
        authorizer.release_unstarted_permit(taken.permit, reason="test_cleanup")
    finally:
        coordinator.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)
