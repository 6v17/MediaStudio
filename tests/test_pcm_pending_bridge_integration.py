"""Stage D: bridge integration with the real authorizer and Qt coordinator."""
from __future__ import annotations

from collections import deque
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
from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeDeploymentCheck, capture_runtime_closure
from mediastudio.playback.pcm_authorization_coordinator import PCMAuthorizationCoordinator
from mediastudio.playback.pcm_pending_bridge import (
    HandoffOutcome, HandoffResult, PCMPendingPlaybackBridge,
)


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
    return _make_closure(tmp_path_factory.mktemp("pcm-bridge-stage-d-closure"))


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


def _project(wav: Path) -> Project:
    asset = MediaAsset(id="asset_audio", name="audio", path=str(wav), duration_frames=30,
                       frame_rate=FPS, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id="track_audio", name="audio", kind=TrackKind.AUDIO, clips=[
        Clip(id="clip_audio", asset_id=asset.id, timeline_start=0, source_in=0, source_out=30),
    ])
    seq = Sequence(id="seq_test", name="bridge stage D", frame_rate=FPS, width=1280, height=720,
                   audio_sample_rate=48_000, tracks=[track])
    return Project(id="project_test", name="bridge stage D", settings=ProjectSettings(frame_rate=FPS),
                   media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)


class _PlaybackStub:
    """Playback-side ownership double; no real Worker or Feeders."""

    def __init__(self):
        self.block_reason = None
        self._events = deque()
        self.cancel_calls = []
        self.adopt_calls = []
        self.active_permits = {}
        self.owned_permits = {}
        self.tokens = 0
        self.begin_close_calls = []
        self.auto_ready = False

    def handoff_block_reason(self):
        return self.block_reason

    def cancel(self, reason="cancel"):
        self.cancel_calls.append(reason)
        return len(self.cancel_calls)

    def adopt_epoch_permit(self, permit, **kwargs):
        self.adopt_calls.append({"permit": permit, **kwargs})
        if self.block_reason is not None:
            return HandoffResult(HandoffOutcome.REJECTED_BEFORE_CONTROLLER,
                                 permit_id=permit.permit_id, code=self.block_reason)
        self.tokens += 1
        token = self.tokens
        self.active_permits[token] = permit.permit_id
        self.owned_permits[token] = permit
        if self.auto_ready:
            self.push("ready", token=token)
        return HandoffResult(HandoffOutcome.ACCEPTED, token=token, permit_id=permit.permit_id)

    def release_unstarted_owned(self, authorizer, *, token, reason="stage_d_test_cleanup"):
        """Playback-as-owner cleanup for a permit it accepted but never launched."""
        permit = self.owned_permits[token]
        authorizer.release_unstarted_permit(permit, reason=reason)
        self.owned_permits.pop(token, None)
        self.active_permits.pop(token, None)

    def push(self, kind, *, token=None, **extra):
        self._events.append({"kind": kind, "token": token, **extra})

    def poll(self):
        events = list(self._events); self._events.clear(); return events

    def begin_close(self, timeout_s=20.0):
        self.begin_close_calls.append(timeout_s)
        if self.block_reason is None:
            self.block_reason = "closed"
        return {"state": "closing" if self.active_permits else "closed"}


def _kinds(events):
    return [event.kind for event in events]


def _wait_until(bridge: PCMPendingPlaybackBridge, predicate, timeout: float = 15.0):
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events.extend(bridge.poll())
        if predicate():
            return events
        time.sleep(0.01)
    raise AssertionError(f"bridge wait timeout: {bridge.snapshot()}")


def _wait_for_outcome(coordinator: PCMAuthorizationCoordinator, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not coordinator._outcomes.empty():
            return
        time.sleep(0.01)
    raise AssertionError("real coordinator worker did not enqueue an outcome")


def _wait_worker_idle(coordinator: PCMAuthorizationCoordinator, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with coordinator._job_condition:
            idle = coordinator._pending_job is None and coordinator._running_job is None
        if idle:
            return
        time.sleep(0.01)
    raise AssertionError("real coordinator worker did not become idle")


def _authorized(tmp_path: Path, closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed, decision.denial
    return authorizer, decision.grant


def _release_unused(authorizer, grant, playback):
    for token in list(playback.owned_permits):
        try:
            playback.release_unstarted_owned(authorizer, token=token, reason="stage_d_test_cleanup")
        except PCMGrantError:
            pass
    return authorizer.snapshot(grant).active_epochs


def test_real_coordinator_ready_is_taken_and_handed_off_before_audio_ready(qapp, tmp_path, closure):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    playback = _PlaybackStub()
    bridge = PCMPendingPlaybackBridge(coordinator, playback,
                                      release_unstarted_permit=authorizer.release_unstarted_permit)
    try:
        bridge.set_context(grant, project_revision=1)
        command = bridge.request_play(0, project_revision=1)
        assert command.state == "audio_pending"
        events = _wait_until(bridge, lambda: bridge.state == "controller_accepted")
        assert "audio_ready" not in _kinds(events) and "audio_starting" in _kinds(events)
        assert len(playback.adopt_calls) == 1
        call = playback.adopt_calls[0]
        assert call["frame"] == 0 and call["request_generation"] == command.intent_generation
        assert call["project_revision"] == 1 and call["request_id"] == command.request_id
        permit = call["permit"]
        snap = authorizer.snapshot(grant)
        assert snap.active_epochs == 1 and snap.lifecycle == "OPEN"
        assert coordinator.state == "taken" and coordinator._owned_permit is None
        assert permit.grant_id == grant.grant_id
        token = bridge.snapshot()["controller_token"]
        playback.push("ready", token=token)
        ready_events = bridge.poll()
        assert [e.kind for e in ready_events] == ["audio_ready"]
        assert ready_events[0].token == token and ready_events[0].intent_generation == command.intent_generation
        assert bridge.state == "audio_ready"
        playback.release_unstarted_owned(authorizer, token=token, reason="stage_d_test_cleanup")
        assert authorizer.snapshot(grant).active_epochs == 0
    finally:
        bridge.close(); assert coordinator.wait_for_worker(5)
        _release_unused(authorizer, grant, playback); authorizer.revoke(grant)


def test_real_coordinator_ready_outcome_is_stale_when_old_cleanup_failed_was_queued(qapp, tmp_path, closure):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    playback = _PlaybackStub()
    bridge = PCMPendingPlaybackBridge(coordinator, playback,
                                      release_unstarted_permit=authorizer.release_unstarted_permit)
    try:
        bridge.set_context(grant, project_revision=1)
        bridge.request_play(0, project_revision=1)
        _wait_until(bridge, lambda: bridge.state == "controller_accepted")
        old_token = bridge.snapshot()["controller_token"]
        old_permit = playback.adopt_calls[0]["permit"]
        # Old cleanup failure is queued on the Playback side and the next auth
        # verification completes a READY outcome before bridge.poll runs.
        playback.push("cleanup_failed", token=old_token, message="old cleanup failed")
        playback.block_reason = "cleanup_failed"
        seek = bridge.request_seek(12, project_revision=1)
        _wait_for_outcome(coordinator)
        assert coordinator._owned_permit is None  # commit happens only in coordinator.poll
        generation_before = coordinator.generation
        events = bridge.poll()
        kinds = _kinds(events)
        assert "cleanup_failed" in kinds and "authorization_invalidated" in kinds
        assert kinds.index("cleanup_failed") < kinds.index("authorization_invalidated")
        assert bridge.state == "blocked"
        assert coordinator.generation > generation_before and coordinator.state == "cancelled"
        assert coordinator._owned_permit is None
        # Only the old permit remains active; no new permit/handoff was issued.
        snap = authorizer.snapshot(grant)
        assert snap.active_epochs == 1
        assert len(playback.adopt_calls) == 1 and playback.active_permits == {old_token: old_permit.permit_id}
        assert "audio_ready" not in kinds and "audio_starting" not in kinds
        assert seek.intent_generation > 0
        playback.release_unstarted_owned(authorizer, token=old_token, reason="stage_d_test_cleanup")
        assert authorizer.snapshot(grant).active_epochs == 0
    finally:
        bridge.close(); assert coordinator.wait_for_worker(5)
        _release_unused(authorizer, grant, playback); authorizer.revoke(grant)


@pytest.mark.parametrize("operation", ["pause", "close"])
@pytest.mark.parametrize("stage", ["not_picked", "running_verification", "verified_before_commit"])
def test_real_coordinator_pause_or_close_at_exact_worker_stages(
        qapp, tmp_path, closure, monkeypatch, operation, stage):
    authorizer, grant = _authorized(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    playback = _PlaybackStub()
    bridge = PCMPendingPlaybackBridge(coordinator, playback,
                                      release_unstarted_permit=authorizer.release_unstarted_permit)
    gate = None
    original_validate = None
    entered = None
    validation_calls = []
    observed_ticket = None
    try:
        bridge.set_context(grant, project_revision=1)
        if stage in ("not_picked", "running_verification"):
            original_validate = pcm_authorization._validate_environment
            entered = threading.Event()
            gate = threading.Event()

            def gated_validate(closure_arg):
                validation_calls.append(1)
                entered.set()
                assert gate.wait(15)
                return original_validate(closure_arg)

            monkeypatch.setattr(pcm_authorization, "_validate_environment", gated_validate)
        if stage == "not_picked":
            # A occupies the only worker and blocks inside validation. B remains
            # a prepared pending job; it must never be handed to the worker.
            bridge.request_play(0, project_revision=1)
            assert entered.wait(10)
            second = bridge.request_play(1, project_revision=1)
            pending = coordinator._pending_job
            assert pending is not None and pending.request_id == second.request_id
            observed_ticket = pending.ticket
            assert authorizer._tickets[observed_ticket.ticket_id].status == "PREPARED"
        elif stage == "running_verification":
            bridge.request_play(0, project_revision=1)
            assert entered.wait(10)
            running = coordinator._running_job
            assert running is not None
            observed_ticket = running.ticket
            assert authorizer._tickets[observed_ticket.ticket_id].status == "VERIFYING"
        else:
            bridge.request_play(0, project_revision=1)
            _wait_for_outcome(coordinator)
            assert coordinator._active_job is not None and coordinator._owned_permit is None
            observed_ticket = coordinator._active_job.ticket
            assert authorizer._tickets[observed_ticket.ticket_id].status == "VERIFIED"
        if operation == "pause":
            bridge.pause("pause")
            assert bridge.state == "cancelled"
        else:
            snapshot = bridge.close(timeout_s=1.5)
            assert snapshot["closed"] is True and bridge.state in ("closed", "closing")
        if stage == "not_picked":
            # The pending ticket is explicitly terminal and was never verified.
            assert coordinator._pending_job is None
            assert authorizer._tickets[observed_ticket.ticket_id].status == "CANCELLED"
            assert validation_calls == [1]
            gate.set()
        elif stage == "running_verification":
            gate.set()
        if operation == "pause":
            _wait_worker_idle(coordinator)
            bridge.poll()
            assert bridge.state == "cancelled"
        else:
            assert coordinator.wait_for_worker(5)
            bridge.poll()
            assert bridge.state == "closed"
        if stage == "not_picked":
            assert len(validation_calls) == 1  # B never reached real closure validation
        elif stage == "running_verification":
            assert authorizer._tickets[observed_ticket.ticket_id].status == "CANCELLED"
        else:
            # Verified is not committed; cancelling first leaves it uncommitted.
            retained = authorizer._tickets.get(observed_ticket.ticket_id)
            assert retained is None or retained.status == "VERIFIED"
        assert playback.adopt_calls == []
        assert coordinator._owned_permit is None
        assert authorizer.snapshot(grant).active_epochs == 0
        events = bridge.poll()
        assert "audio_ready" not in _kinds(events) and "audio_starting" not in _kinds(events)
    finally:
        if gate is not None:
            gate.set()
        if not bridge.closed:
            try:
                bridge.close()
            except Exception:
                pass
        coordinator.wait_for_worker(5)
        authorizer.revoke(grant)
