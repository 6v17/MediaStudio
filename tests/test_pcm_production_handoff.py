"""Stage E1: ProductionPCMPlayback accepts Coordinator-taken permits."""
from __future__ import annotations

from pathlib import Path
import shutil
import threading
import wave

import pytest

from mediastudio.core.project import (
    Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind,
)
from mediastudio.engines.mlt import pcm_authorization
from mediastudio.engines.mlt.pcm_authorization import PCMGrantError, ProductionPCMAuthorizer
from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeDeploymentCheck, capture_runtime_closure
from mediastudio.playback.pcm_production import ProductionPCMPlayback, ProductionPCMPlaybackThreadError
from mediastudio.playback.pcm_pending_bridge import HandoffOutcome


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
    return _make_closure(tmp_path_factory.mktemp("pcm-production-handoff-closure"))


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
    seq = Sequence(id="seq_test", name="production handoff", frame_rate=FPS, width=1280, height=720,
                   audio_sample_rate=48_000, tracks=[track])
    return Project(id="project_test", name="production handoff", settings=ProjectSettings(frame_rate=FPS),
                   media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)


def _setup(tmp_path: Path, closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed, decision.denial
    playback = ProductionPCMPlayback(authorizer, decision.grant, project, base_dir=tmp_path)
    return authorizer, decision.grant, playback


def _release_for_cleanup(authorizer, grant, permit):
    # Test-harness escape hatch used only after proving Production did not
    # release an uncertain permit. Normal accepted cleanup goes through the
    # Controller stub's explicit unstarted handback below.
    try:
        authorizer.release_unstarted_permit(permit, reason="stage_e1_test_cleanup")
    except PCMGrantError:
        pass
    return authorizer.snapshot(grant).active_epochs


class _AcceptingControllerStub:
    """Explicit E1 controller stub with a confirmed unstarted-handback path."""

    def __init__(self, controller):
        self.controller = controller
        self.calls = []
        self.accepted_permits = []

    def request_play(self, frame, *, context=None):
        self.calls.append({"frame": frame, "context": dict(context)})
        self.controller.token += 1
        self.controller.state = "starting"
        self.accepted_permits.append(context["permit"])
        return {"token": self.controller.token, "state": self.controller.state, "frame": frame}

    def confirm_unstarted_handback(self, authorizer):
        count = 0
        while self.accepted_permits:
            authorizer.release_unstarted_permit(
                self.accepted_permits.pop(), reason="controller_stub_confirmed_unstarted_handback")
            count += 1
        return count


def test_adopt_epoch_permit_accepts_without_reacquiring_and_records_owner(tmp_path, closure, monkeypatch):
    authorizer, grant, playback = _setup(tmp_path, closure)
    permit = authorizer.acquire_epoch(grant)
    assert authorizer.snapshot(grant).active_epochs == 1
    monkeypatch.setattr(authorizer, "acquire_epoch",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not reacquire")))
    controller = playback.controller
    controller_stub = _AcceptingControllerStub(controller)
    monkeypatch.setattr(controller, "request_play", controller_stub.request_play)
    try:
        result = playback.adopt_epoch_permit(
            permit, frame=4, request_generation=7, request_id="req-7", project_revision=3)
        assert result.outcome == HandoffOutcome.ACCEPTED
        assert result.token == 1 and result.permit_id == permit.permit_id
        assert len(controller_stub.calls) == 1 and controller_stub.calls[0]["frame"] == 4
        assert controller_stub.calls[0]["context"]["permit"] is permit
        assert controller_stub.calls[0]["context"]["token"] == 1
        assert controller_stub.accepted_permits == [permit]
        record = playback._records[1]
        assert record["permit"] is permit and record["released"] is False
        assert (record["request_generation"], record["request_id"], record["project_revision"]) == (7, "req-7", 3)
        assert authorizer.snapshot(grant).active_epochs == 1
        assert playback.handoff_block_reason() is None
    finally:
        assert controller_stub.confirm_unstarted_handback(authorizer) == 1
    assert authorizer.snapshot(grant).active_epochs == 0


def test_adopt_epoch_permit_precheck_rejection_releases_unstarted_permit(tmp_path, closure, monkeypatch):
    authorizer, grant, playback = _setup(tmp_path, closure)
    permit = authorizer.acquire_epoch(grant)
    playback.controller.state = "cleanup_failed"
    monkeypatch.setattr(playback.controller, "request_play",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("controller must not be called")))
    try:
        result = playback.adopt_epoch_permit(
            permit, frame=0, request_generation=1, request_id="blocked", project_revision=1)
        assert result.outcome == HandoffOutcome.REJECTED_BEFORE_CONTROLLER
        assert result.code == "cleanup_failed" and result.permit_id == permit.permit_id
        assert playback.handoff_block_reason() == "cleanup_failed"
        assert authorizer.snapshot(grant).active_epochs == 0
        assert playback._records == {}
    finally:
        _release_for_cleanup(authorizer, grant, permit)


def test_adopt_epoch_permit_controller_exception_is_uncertain_and_never_released(tmp_path, closure, monkeypatch):
    authorizer, grant, playback = _setup(tmp_path, closure)
    permit = authorizer.acquire_epoch(grant)

    def explode(frame, *, context=None):
        raise RuntimeError("controller may have changed token before failing")

    monkeypatch.setattr(playback.controller, "request_play", explode)
    try:
        result = playback.adopt_epoch_permit(
            permit, frame=0, request_generation=2, request_id="uncertain", project_revision=1)
        assert result.outcome == HandoffOutcome.OWNERSHIP_UNCERTAIN
        assert result.code == "controller_request_exception"
        assert result.token is None
        assert authorizer.snapshot(grant).active_epochs == 1  # never released by playback
        assert len(playback._records) == 1
        record = next(iter(playback._records.values()))
        assert record["permit"] is permit and record["handoff_uncertain"] is True
        assert playback.handoff_block_reason() == "ownership_uncertain"
        with pytest.raises(PCMGrantError) as raised:
            playback.request_play(0)
        assert raised.value.code == "ownership_uncertain"
    finally:
        _release_for_cleanup(authorizer, grant, permit)
    assert authorizer.snapshot(grant).active_epochs == 0


def test_adopt_epoch_permit_never_accepts_launched_permit(tmp_path, closure, monkeypatch):
    authorizer, grant, playback = _setup(tmp_path, closure)
    permit = authorizer.acquire_epoch(grant)
    wav = tmp_path / "tone.wav"
    project = _project(wav)
    authorizer.authorization_for_stream_start(permit, project=project, base_dir=tmp_path)
    monkeypatch.setattr(playback.controller, "request_play",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not reach controller")))
    try:
        result = playback.adopt_epoch_permit(
            permit, frame=0, request_generation=3, request_id="launched", project_revision=1)
        assert result.outcome == HandoffOutcome.OWNERSHIP_UNCERTAIN
        assert result.code == "permit_may_be_started"
        assert authorizer.snapshot(grant).active_epochs == 1
        assert playback.handoff_block_reason() == "ownership_uncertain"
    finally:
        # This permit was already authorized for launch; only explicit cleanup
        # evidence may return it, even in test cleanup.
        from mediastudio.engines.mlt.pcm_authorization import CleanupEvidence
        evidence = CleanupEvidence(
            permit_id=permit.permit_id, worker_started=True, worker_exited=True, worker_returncode=0,
            reader_exited=True, coordinator_exited=True, ffplay_started=True, ffplay_exited=True,
            pipe_closed=True, handle_closed=True, lease_cleanup_ok=True, cleanup_error=None,
        )
        authorizer.release_permit(permit, evidence)
    assert authorizer.snapshot(grant).active_epochs == 0


def test_production_playback_rejects_off_thread_state_changes_before_any_mutation(
        tmp_path, closure):
    authorizer, grant, playback = _setup(tmp_path, closure)
    permit = authorizer.acquire_epoch(grant)
    controller = playback.controller
    before_snapshot = authorizer.snapshot(grant)
    before_controller = (controller.token, controller.state, controller._closed)
    errors = {}

    def off_thread():
        calls = {
            "controller_property": lambda: playback.controller,
            "request_play": lambda: playback.request_play(0),
            "adopt_epoch_permit": lambda: playback.adopt_epoch_permit(
                permit, frame=0, request_generation=1, request_id="wrong", project_revision=1),
            "cancel": lambda: playback.cancel("wrong-thread"),
            "retry_cleanup": lambda: playback.retry_cleanup(),
            "poll": lambda: playback.poll(),
            "begin_close": lambda: playback.begin_close(),
            "close": lambda: playback.close(timeout=0),
            "revoke": lambda: playback.revoke(reason="wrong-thread"),
            "handoff_block_reason_readonly": lambda: playback.handoff_block_reason(),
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
    assert set(errors) == {
        "controller_property", "request_play", "adopt_epoch_permit", "cancel", "retry_cleanup",
        "poll", "begin_close", "close", "revoke", "handoff_block_reason_readonly",
    }
    for name in ("controller_property", "request_play", "adopt_epoch_permit", "cancel", "retry_cleanup",
                 "poll", "begin_close", "close", "revoke"):
        assert isinstance(errors[name], ProductionPCMPlaybackThreadError), (name, errors[name])
        assert errors[name].code == "playback_wrong_thread"
    # The read-only block query is intentionally callable from any thread.
    assert errors["handoff_block_reason_readonly"] is None
    assert playback._records == {}
    assert (controller.token, controller.state, controller._closed) == before_controller
    assert authorizer.snapshot(grant) == before_snapshot
    assert authorizer.snapshot(grant).active_epochs == 1
    authorizer.release_unstarted_permit(permit, reason="thread_test_cleanup")
    authorizer.revoke(grant)
