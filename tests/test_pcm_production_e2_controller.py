"""Stage E2: real PCMPlaybackController takeover with controlled Feeder."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import threading
import time
from types import SimpleNamespace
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
from mediastudio.playback.pcm_production import ProductionPCMPlayback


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
    return _make_closure(tmp_path_factory.mktemp("pcm-controller-e2-closure"))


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
    seq = Sequence(id="seq_test", name="controller E2", frame_rate=FPS, width=1280, height=720,
                   audio_sample_rate=48_000, tracks=[track])
    return Project(id="project_test", name="controller E2", settings=ProjectSettings(frame_rate=FPS),
                   media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)


def _setup(tmp_path: Path, closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed, decision.denial
    playback = ProductionPCMPlayback(authorizer, decision.grant, project, base_dir=tmp_path)
    harness = _ControllerHarness(playback)
    return authorizer, decision.grant, playback, harness


class _FinishedThread:
    def is_alive(self):
        return False


class _FakeFinishedHandle:
    """Only a cleanup-evidence carrier; no real Worker exists in E2."""

    def __init__(self):
        self.result = SimpleNamespace(
            worker_exited=True, worker_returncode=0, pipe_closed=True,
            lease_cleanup_ok=True, cleanup_error=None,
        )
        self._reader_thread = _FinishedThread()
        self._coord_thread = _FinishedThread()
        self.closed = True
        self.worker_pid = 4242


def _attach_cleanup_handle(playback, token):
    record = playback._records[token]
    record["worker_started"] = True
    record["handle"] = _FakeFinishedHandle()


class _ControlledFeeder:
    """Minimal Feeder-shaped event source, not the real PCMPlaybackFeeder."""

    def __init__(self, harness, controller, token, frame, context):
        self.harness = harness
        self.controller = controller
        self.token = token
        self.frame = frame
        self.context = context
        self.started = False
        self.cancel_reasons = []
        self.retry_available = False

    def start(self):
        self.started = True

    def cancel(self, reason="cancel"):
        self.cancel_reasons.append(reason)

    def request_cleanup_retry(self):
        self.retry_available = True
        return True

    def emit(self, kind, *, cleanup_confirmed=None, **extra):
        event = {"token": self.token, "kind": kind, **extra}
        if cleanup_confirmed is not None:
            event["cleanup_confirmed"] = cleanup_confirmed
        self.controller._feeder_event(event)


class _ControllerHarness:
    def __init__(self, playback):
        self.playback = playback
        self.controller = playback.controller
        self.feeders = []
        self.factory_calls = []
        self.controller._new_feeder = self.new_feeder

    def new_feeder(self, token, frame, context):
        self.factory_calls.append((token, frame, dict(context)))
        feeder = _ControlledFeeder(self, self.controller, token, frame, context)
        self.feeders.append(feeder)
        return feeder


def _take_permit(authorizer, grant, *, frame=0, request_generation=1, request_id="req"):
    permit = authorizer.acquire_epoch(grant)
    return permit


def _accept_with_adopt(playback, authorizer, grant, *, frame=0, request_generation=1, request_id="req"):
    permit = _take_permit(authorizer, grant)
    result = playback.adopt_epoch_permit(
        permit, frame=frame, request_generation=request_generation,
        request_id=request_id, project_revision=1)
    return permit, result


def _finish_current_via_cleanup(playback, harness, *, kind="cancelled", cancel_reason="test_cleanup"):
    """Cancel via Playback then emit a confirmed FakeFeeder terminal + handle."""
    controller = playback.controller
    token = controller.token
    feeder = harness.feeders[-1]
    assert feeder.token == token
    _attach_cleanup_handle(playback, token)
    playback.cancel(cancel_reason)
    feeder.emit(kind, cleanup_confirmed=True)
    playback.poll()
    return token


def test_real_controller_accepts_token_and_takes_permit_without_acquire(tmp_path, closure, monkeypatch):
    authorizer, grant, playback, harness = _setup(tmp_path, closure)
    permit = _take_permit(authorizer, grant)
    monkeypatch.setattr(authorizer, "acquire_epoch",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not reacquire")))
    controller = playback.controller
    try:
        result = playback.adopt_epoch_permit(
            permit, frame=3, request_generation=11, request_id="r11", project_revision=1)
        assert result.outcome == HandoffOutcome.ACCEPTED
        assert result.token == 1 and controller.token == 1
        assert result.permit_id == permit.permit_id
        assert controller.state == "starting"
        assert len(harness.feeders) == 1 and harness.feeders[0].started is True
        assert harness.factory_calls[0][0] == 1 and harness.factory_calls[0][1] == 3
        record = playback._records[1]
        assert record["permit"] is permit and record["released"] is False
        assert authorizer.snapshot(grant).active_epochs == 1
        assert playback.handoff_block_reason() is None
        _finish_current_via_cleanup(playback, harness)
        assert playback._records[1]["released"] is True
        assert authorizer.snapshot(grant).active_epochs == 0
        assert controller.state == "idle"
    finally:
        pass


def test_real_controller_pending_switching_keeps_both_permits_until_terminal(tmp_path, closure):
    authorizer, grant, playback, harness = _setup(tmp_path, closure)
    first, result1 = _accept_with_adopt(playback, authorizer, grant, frame=0, request_id="first")
    assert result1.outcome == HandoffOutcome.ACCEPTED and result1.token == 1
    controller = playback.controller
    old_feeder = harness.feeders[0]
    second_permit = authorizer.acquire_epoch(grant)
    assert authorizer.snapshot(grant).active_epochs == 2
    try:
        result2 = playback.adopt_epoch_permit(
            second_permit, frame=5, request_generation=2, request_id="second", project_revision=1)
        assert result2.outcome == HandoffOutcome.ACCEPTED and result2.token == 2
        assert controller.token == 2 and controller.state == "switching"
        assert old_feeder.cancel_reasons == ["superseded"]
        assert len(harness.feeders) == 1  # token2 stays pending until old terminal cleanup
        # Taking/admit of the new permit did not release the old epoch's permit.
        assert authorizer.snapshot(grant).active_epochs == 2
        assert playback._records[1]["released"] is False and playback._records[2]["released"] is False
        _attach_cleanup_handle(playback, 1)
        old_feeder.emit("cancelled", cleanup_confirmed=True)
        playback.poll()
        assert authorizer.snapshot(grant).active_epochs == 1  # only old permit returned
        assert playback._records[1]["released"] is True and playback._records[2]["released"] is False
        assert controller.token == 2 and controller.state == "starting"
        assert len(harness.feeders) == 2 and harness.feeders[1].started is True
        _finish_current_via_cleanup(playback, harness)
        assert authorizer.snapshot(grant).active_epochs == 0
    finally:
        if authorizer.snapshot(grant).active_epochs:
            for permit in (first, second_permit):
                try:
                    authorizer.release_unstarted_permit(permit, reason="e2_test_cleanup")
                except PCMGrantError:
                    pass


def test_real_controller_precheck_refusal_releases_unstarted_permit(tmp_path, closure):
    authorizer, grant, playback, harness = _setup(tmp_path, closure)
    controller = playback.controller
    controller.begin_close(timeout_s=0)
    assert controller.state == "closed" and controller._closed
    token_before = controller.token
    permit = _take_permit(authorizer, grant)
    try:
        result = playback.adopt_epoch_permit(
            permit, frame=0, request_generation=3, request_id="closed", project_revision=1)
        assert result.outcome == HandoffOutcome.REJECTED_BEFORE_CONTROLLER
        assert result.code == "closed" and result.permit_id == permit.permit_id
        assert controller.token == token_before and playback._records == {}
        assert authorizer.snapshot(grant).active_epochs == 0
    finally:
        try:
            authorizer.release_unstarted_permit(permit, reason="e2_test_cleanup")
        except PCMGrantError:
            pass


def test_real_controller_post_call_exception_is_uncertain_while_precheck_is_definite(tmp_path, closure, monkeypatch):
    authorizer, grant, playback, harness = _setup(tmp_path, closure)
    controller = playback.controller
    permit = _take_permit(authorizer, grant)
    original_request = controller.request_play

    def accept_then_raise(frame, *, context=None):
        original_request(frame, context=context)
        raise RuntimeError("simulated failure after Controller accepted")

    monkeypatch.setattr(controller, "request_play", accept_then_raise)
    try:
        result = playback.adopt_epoch_permit(
            permit, frame=0, request_generation=4, request_id="uncertain", project_revision=1)
        assert result.outcome == HandoffOutcome.OWNERSHIP_UNCERTAIN
        assert result.code == "controller_request_exception"
        # Controller actually advanced token/started the controlled-feeder epoch.
        assert controller.token == 1 and controller.state == "starting" and len(harness.feeders) == 1
        assert authorizer.snapshot(grant).active_epochs == 1
        assert playback._records[1]["handoff_uncertain"] is True
        assert playback.handoff_block_reason() == "ownership_uncertain"
        # Now provide real terminal cleanup evidence; only then is permit returned.
        _finish_current_via_cleanup(playback, harness, kind="cancelled")
        assert playback._records[1]["released"] is True
        assert authorizer.snapshot(grant).active_epochs == 0
        # Ownership uncertainty remains latched (no guess that recovery happened).
        assert playback.handoff_block_reason() == "ownership_uncertain"
    finally:
        if authorizer.snapshot(grant).active_epochs:
            try:
                authorizer.release_unstarted_permit(permit, reason="e2_test_cleanup")
            except PCMGrantError:
                pass


def test_sync_request_play_post_accept_exception_preserves_record_and_permit(tmp_path, closure, monkeypatch):
    authorizer, grant, playback, harness = _setup(tmp_path, closure)
    controller = playback.controller
    original_request = controller.request_play

    def accept_then_raise(frame, *, context=None):
        original_request(frame, context=context)
        raise RuntimeError("sync request failed after Controller accepted")

    monkeypatch.setattr(controller, "request_play", accept_then_raise)
    try:
        with pytest.raises(RuntimeError, match="sync request failed after Controller accepted"):
            playback.request_play(0)
        assert controller.token == 1 and controller.state == "starting"
        assert len(harness.feeders) == 1 and harness.feeders[0].started is True
        assert authorizer.snapshot(grant).active_epochs == 1
        record = playback._records[1]
        assert record["permit"].grant_id == grant.grant_id
        assert record["handoff_uncertain"] is True
        assert "RuntimeError: sync request failed after Controller accepted" in record["handoff_error"]
        assert playback.handoff_block_reason() == "ownership_uncertain"
        # The old rollback would have popped this record and swallowed the
        # failed unstarted release. Both must now remain owned/pinned.
        with pytest.raises(PCMGrantError) as raised:
            playback.request_play(0)
        assert raised.value.code == "ownership_uncertain"
        assert controller.token == 1 and len(harness.feeders) == 1
        assert authorizer.snapshot(grant).active_epochs == 1
        # Only real terminal cleanup evidence, through Production.poll(), may
        # return the possibly-started permit.
        _finish_current_via_cleanup(playback, harness)
        assert playback._records[1]["released"] is True
        assert authorizer.snapshot(grant).active_epochs == 0
        assert playback.handoff_block_reason() == "ownership_uncertain"
    finally:
        if authorizer.snapshot(grant).active_epochs:
            try:
                authorizer.release_unstarted_permit(
                    next(iter(playback._records.values()))["permit"], reason="e2_test_cleanup")
            except (PCMGrantError, StopIteration):
                pass


def test_real_controller_accept_then_ready_event_audio_ready_via_bridge(qapp, tmp_path, closure):
    authorizer, grant, playback, harness = _setup(tmp_path, closure)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    bridge = PCMPendingPlaybackBridge(coordinator, playback,
                                      release_unstarted_permit=authorizer.release_unstarted_permit)
    try:
        bridge.set_context(grant, project_revision=1)
        bridge.request_play(2, project_revision=1)
        deadline = time.monotonic() + 15
        while bridge.state != "controller_accepted" and time.monotonic() < deadline:
            bridge.poll()
            time.sleep(0.01)
        assert bridge.state == "controller_accepted"
        assert len(harness.feeders) == 1 and harness.feeders[0].started is True
        controller = playback.controller
        token = controller.token
        assert controller.state == "starting" and token >= 1
        feeder = harness.feeders[0]
        assert feeder.token == token and playback._records[token]["permit"].grant_id == grant.grant_id
        assert authorizer.snapshot(grant).active_epochs == 1
        ready_events = bridge.poll()
        assert "audio_ready" not in [event.kind for event in ready_events]
        feeder.emit("ready")
        events = bridge.poll()
        assert [e.kind for e in events] == ["audio_ready"]
        assert events[0].token == token and bridge.state == "audio_ready"
        assert controller.state == "playing"
        # Close through the bridge: it cancels playback but does not release.
        bridge.pause("test_cleanup")
        assert authorizer.snapshot(grant).active_epochs == 1
        _attach_cleanup_handle(playback, token)
        feeder.emit("cancelled", cleanup_confirmed=True)
        bridge.poll()
        assert authorizer.snapshot(grant).active_epochs == 0
        assert playback._records[token]["released"] is True
    finally:
        bridge.close(); assert coordinator.wait_for_worker(5)
        authorizer.revoke(grant)


def test_real_controller_cleanup_failed_and_retrying_block_new_permit(tmp_path, closure):
    authorizer, grant, playback, harness = _setup(tmp_path, closure)
    controller = playback.controller
    first, result1 = _accept_with_adopt(playback, authorizer, grant, frame=0, request_id="first")
    assert result1.outcome == HandoffOutcome.ACCEPTED
    feeder = harness.feeders[0]
    try:
        feeder.emit("failed", cleanup_confirmed=False, message="cleanup not confirmed")
        playback.poll()
        assert controller.state == "cleanup_failed"
        assert playback.handoff_block_reason() == "cleanup_failed"
        assert authorizer.snapshot(grant).active_epochs == 1
        permit2 = authorizer.acquire_epoch(grant)
        blocked = playback.adopt_epoch_permit(
            permit2, frame=1, request_generation=2, request_id="blocked", project_revision=1)
        assert blocked.outcome == HandoffOutcome.REJECTED_BEFORE_CONTROLLER
        assert blocked.code == "cleanup_failed"
        assert controller.token == 1  # no new controller epoch accepted
        assert authorizer.snapshot(grant).active_epochs == 1
        assert controller.retry_cleanup() is True
        assert controller.state == "cleanup_retrying"
        assert playback.handoff_block_reason() == "cleanup_retrying"
        permit3 = authorizer.acquire_epoch(grant)
        blocked_retry = playback.adopt_epoch_permit(
            permit3, frame=1, request_generation=3, request_id="blocked-retry", project_revision=1)
        assert blocked_retry.outcome == HandoffOutcome.REJECTED_BEFORE_CONTROLLER
        assert blocked_retry.code == "cleanup_retrying"
        assert controller.token == 1
        assert authorizer.snapshot(grant).active_epochs == 1
        # Confirmed terminal evidence after retry returns only the old permit.
        _attach_cleanup_handle(playback, 1)
        feeder.emit("cancelled", cleanup_confirmed=True)
        playback.poll()
        assert authorizer.snapshot(grant).active_epochs == 0
        assert controller.state == "idle" and playback.handoff_block_reason() is None
        assert playback._records[1]["released"] is True
    finally:
        if authorizer.snapshot(grant).active_epochs:
            for candidate in (first,):
                try:
                    authorizer.release_unstarted_permit(candidate, reason="e2_test_cleanup")
                except PCMGrantError:
                    pass
