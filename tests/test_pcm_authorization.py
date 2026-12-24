"""Tests for the independent ProductionPCMAuthorizer v0.1 boundary."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import shutil
import threading
import time
from types import MappingProxyType
import wave

import pytest

from mediastudio.core.project import (
    Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind, Transition,
)
from mediastudio.engines.mlt import pcm_authorization
from mediastudio.engines.mlt.audio_export_plan import AudioExportPolicy, plan_audio_export
from mediastudio.engines.mlt.pcm_authorization import (
    AAC_LC_DESCRIPTOR, CleanupEvidence, PCMDenialCode, PCMGrantError,
    ProductionPCMAuthorizer, VERIFIED_AAC_ASSETS,
)
from mediastudio.engines.mlt.pcm_runtime_identity import (
    RuntimeClosureError, RuntimeDeploymentCheck, capture_runtime_closure,
    check_runtime_deployment_readonly_for_current_user,
)
from mediastudio.engines.mlt.runtime import RuntimeLayout
from mediastudio.playback.pcm_production import ProductionPCMPlayback


FPS = FrameRate(30, 1)


def _make_closure(directory: Path, *, actual_runtime: bool = False):
    directory.mkdir(parents=True, exist_ok=True)
    runtime = RuntimeLayout.default().root.resolve() if actual_runtime else directory / "runtime"
    if not actual_runtime:
        runtime.mkdir()
        (runtime / "sentinel.bin").write_bytes(b"pinned runtime sentinel")
    python_home = directory / "python_home"
    python_home.mkdir()
    (python_home / "stdlib.py").write_text("VALUE = 1\n", encoding="utf-8")
    (python_home / "python.exe").write_bytes(b"fake interpreter identity file")
    site = directory / "site-packages"
    site.mkdir()
    (site / "dependency.py").write_text("DEP = 2\n", encoding="utf-8")
    source = directory / "worker_source"
    source.mkdir()
    (source / "worker.py").write_text("WORKER = 3\n", encoding="utf-8")
    return capture_runtime_closure(
        runtime_root=runtime, python_executable=python_home / "python.exe",
        python_home=python_home, site_packages=site, source_root=source,
        ffprobe_path=shutil.which("ffprobe"), ffplay_path=shutil.which("ffplay"),
        deployment_root=Path(runtime).anchor,
    )


@pytest.fixture(scope="module")
def small_closure(tmp_path_factory):
    return _make_closure(tmp_path_factory.mktemp("pcm-auth-closure"))


@pytest.fixture(scope="module")
def real_runtime_closure(tmp_path_factory):
    from standalone_runtime_support import get_standalone_closure
    return get_standalone_closure()


@pytest.fixture(autouse=True)
def allow_writable_synthetic_test_closures(monkeypatch):
    """Only synthetic pytest trees use this override; production default is strict."""
    monkeypatch.setattr(
        pcm_authorization, "check_runtime_deployment_readonly_for_current_user",
        lambda closure: RuntimeDeploymentCheck(True, closure.file_count, 0, ()),
    )


def _write_wav(path: Path, *, frames: int = 30, rate: int = 48_000, channels: int = 2) -> None:
    # 30 frames at 30 fps => 48,000 stereo sample frames; constant nonzero int16.
    if rate == 48_000 and frames == 30:
        samples = 48_000
    else:
        samples = max(1, round(frames / 30 * rate))
    frame = b"".join((1000).to_bytes(2, "little", signed=True) for _ in range(channels))
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels); wav.setsampwidth(2); wav.setframerate(rate)
        wav.writeframes(frame * samples)


def _project_for_wav(wav: Path, *, frames: int = 30, fps: FrameRate = FPS, name: str = "audio") -> Project:
    asset = MediaAsset(id=f"asset_{name}", name=name, path=str(wav), duration_frames=frames,
                       frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id=f"track_{name}", name=name, kind=TrackKind.AUDIO, clips=[
        Clip(id=f"clip_{name}", asset_id=asset.id, timeline_start=0, source_in=0, source_out=frames),
    ])
    seq = Sequence(id="seq_test", name="authorizer test", frame_rate=fps, width=1280, height=720,
                   audio_sample_rate=48_000, tracks=[track])
    return Project(id="project_test", name="authorizer test", settings=ProjectSettings(frame_rate=fps),
                   media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)


def _project_two_wavs(first: Path, second: Path) -> Project:
    project = _project_for_wav(first, name="first")
    second_asset = MediaAsset(id="asset_second", name="second", path=str(second), duration_frames=30,
                              frame_rate=FPS, width=0, height=0, has_audio=True, kind="audio")
    project.media_assets.append(second_asset)
    project.sequences[0].tracks.append(Track(id="track_second", name="second", kind=TrackKind.AUDIO, clips=[
        Clip(id="clip_second", asset_id="asset_second", timeline_start=0, source_in=0, source_out=30),
    ]))
    return project


def _confirmed(permit, **overrides) -> CleanupEvidence:
    values = dict(
        permit_id=permit.permit_id, worker_started=True, worker_exited=True,
        worker_returncode=0, reader_exited=True, coordinator_exited=True,
        ffplay_started=True, ffplay_exited=True, pipe_closed=True,
        handle_closed=True, lease_cleanup_ok=True, cleanup_error=None,
    )
    values.update(overrides)
    return CleanupEvidence(**values)


def _authorize_wav(authorizer, tmp_path: Path, **kwargs):
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    result = authorizer.authorize(_project_for_wav(wav), base_dir=tmp_path, **kwargs)
    return result, wav


def test_policy_invalid_request_and_structural_rejections_have_stable_reasons(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    assert authorizer.authorize("not a project").denial.code is PCMDenialCode.INVALID_REQUEST
    decision = authorizer.authorize(project, base_dir=tmp_path,
                                    policy=AudioExportPolicy(max_audio_tracks=4))
    assert decision.denial.code is PCMDenialCode.POLICY_NOT_SUPPORTED

    with_transition = deepcopy(project)
    seq = with_transition.sequences[0]
    second_clip = replace(seq.tracks[0].clips[0], id="clip_audio_second", timeline_start=30,
                          source_in=0, source_out=30)
    seq.tracks[0].clips.append(second_clip)
    seq.transitions.append(Transition(from_clip_id=seq.tracks[0].clips[0].id,
                                     to_clip_id=second_clip.id,
                                     kind="dissolve", duration_frames=1, id="transition_nonzero"))
    assert plan_audio_export(with_transition, base_dir=tmp_path, check_files=True).audio_graph_eligible
    decision = authorizer.authorize(with_transition, base_dir=tmp_path)
    assert decision.denial.code is PCMDenialCode.TRANSITION_NOT_SUPPORTED

    fps = FrameRate(50, 1); wav50 = tmp_path / "fifty.wav"; _write_wav(wav50)
    decision = authorizer.authorize(_project_for_wav(wav50, frames=50, fps=fps), base_dir=tmp_path)
    assert decision.denial.code is PCMDenialCode.FPS_NOT_VERIFIED

    exact_fps = FrameRate(30000, 1001)
    tiny = tmp_path / "oneframe.wav"; _write_wav(tiny)
    one = _project_for_wav(tiny, frames=1, fps=exact_fps)
    assert plan_audio_export(one, base_dir=tmp_path, check_files=True).audio_graph_eligible
    decision = authorizer.authorize(one, base_dir=tmp_path)
    assert decision.denial.code is PCMDenialCode.SAMPLE_BOUNDARY_NOT_EXACT

    silent = _project_for_wav(wav)
    silent.sequences[0].tracks = []
    decision = authorizer.authorize(silent, base_dir=tmp_path)
    assert decision.denial.code is PCMDenialCode.PLAN_NOT_ELIGIBLE


def test_wav_authorization_binds_hash_and_holds_an_exclusive_write_lock(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, wav = _authorize_wav(authorizer, tmp_path)
    assert decision.allowed, decision.denial
    grant = decision.grant
    snapshot = authorizer.snapshot(grant)
    assert snapshot.lifecycle == "OPEN" and snapshot.activity == "IDLE"
    assert snapshot.active_epochs == 0 and snapshot.lock_count == 1
    assert snapshot.media[0].role == "audio" and snapshot.media[0].asset_id == "asset_audio"
    assert snapshot.media[0].sha256 == hashlib.sha256(wav.read_bytes()).hexdigest()
    assert snapshot.media[0].profile == "pcm_s16le_wav_48000_stereo"
    assert snapshot.media[0].size == wav.stat().st_size
    with pytest.raises(PermissionError):
        with open(wav, "r+b"):
            pass
    assert authorizer.revoke(grant).lifecycle == "CLOSED"
    with open(wav, "r+b"):
        pass


def test_wav_format_rejections_do_not_mint_grant(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    for name, kwargs in (("mono", dict(channels=1)), ("rate", dict(rate=44_100))):
        wav = tmp_path / f"{name}.wav"; _write_wav(wav, **kwargs)
        decision = authorizer.authorize(_project_for_wav(wav), base_dir=tmp_path)
        assert decision.denial.code is PCMDenialCode.AUDIO_FORMAT_NOT_ALLOWED, (name, decision.denial)


def test_two_channel_wav_with_explicit_non_stereo_layout_is_rejected(tmp_path: Path, small_closure):
    import json
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    wav = tmp_path / "two_channel_fc_lfe.wav"
    subprocess.run([
        ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i",
        "sine=frequency=440:sample_rate=48000:duration=0.1", "-ac", "2",
        "-af", "anull", "-ch_layout", "FC+LFE", "-c:a", "pcm_s16le", str(wav),
    ], check=True, timeout=30)
    probe = subprocess.run([
        shutil.which("ffprobe"), "-v", "error", "-show_streams", "-of", "json", str(wav),
    ], capture_output=True, text=True, check=True)
    stream = json.loads(probe.stdout)["streams"][0]
    assert stream["channels"] == 2 and stream["channel_layout"] == "2 channels (FC+LFE)"
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision = authorizer.authorize(_project_for_wav(wav), base_dir=tmp_path)
    assert decision.denial.code is PCMDenialCode.AUDIO_FORMAT_NOT_ALLOWED, decision.denial


@pytest.mark.parametrize("record", VERIFIED_AAC_ASSETS, ids=lambda record: record.record_id)
def test_verified_aac_assets_pass_the_exact_descriptor_allowlist(phase12_project, tmp_path: Path,
                                                                 small_closure, record):
    project = deepcopy(phase12_project)
    track = next(t for t in project.sequences[0].tracks if t.id == f"track_{record.record_id.rsplit('-', 1)[1]}")
    project.sequences[0].tracks = [deepcopy(track)]
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision = authorizer.authorize(project, base_dir=Path(__file__).resolve().parents[1] / "samples" / "phase12")
    assert decision.allowed, decision.denial
    snapshot = authorizer.snapshot(decision.grant)
    assert [m.profile for m in snapshot.media] == [record.record_id]
    assert snapshot.media[0].sha256 == record.sha256
    authorizer.revoke(decision.grant)


def test_aac_unverified_bytes_and_descriptor_mismatch_are_rejected(tmp_path: Path, phase12_project,
                                                                   small_closure, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    base = deepcopy(phase12_project)
    track_a1 = next(t for t in base.sequences[0].tracks if t.id == "track_a1")
    base.sequences[0].tracks = [deepcopy(track_a1)]
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    assert authorizer.authorize(base, base_dir=root / "samples" / "phase12").allowed

    changed = tmp_path / "a1_changed_bytes.mp4"
    changed.write_bytes((root / "samples/phase12/a1_blue_440.mp4").read_bytes() + b"\x00\x00\x00\x00")
    project = deepcopy(base)
    project.media_assets = [replace(a, path=str(changed)) if a.id == "asset_a1" else a
                            for a in project.media_assets]
    decision = authorizer.authorize(project, base_dir=root / "samples" / "phase12")
    assert decision.denial.code is PCMDenialCode.AAC_ASSET_NOT_VERIFIED, decision.denial

    wrong = MappingProxyType({**dict(AAC_LC_DESCRIPTOR), "initial_padding": 2112})
    monkeypatch.setattr(pcm_authorization, "AAC_LC_DESCRIPTOR", wrong)
    decision = authorizer.authorize(base, base_dir=root / "samples" / "phase12")
    assert decision.denial.code is PCMDenialCode.AAC_DESCRIPTOR_MISMATCH, decision.denial


def test_real_phase12_s2_authorization_binds_two_aac_assets_and_placeholder(phase12_project, real_runtime_closure):
    root = Path(__file__).resolve().parents[1]
    authorizer = ProductionPCMAuthorizer(runtime_closure=real_runtime_closure)
    decision = authorizer.authorize(phase12_project, base_dir=root / "samples/phase12",
                                    placeholder_path=root / "samples/v1_base.mp4")
    assert decision.allowed, decision.denial
    snapshot = authorizer.snapshot(decision.grant)
    assert snapshot.active_epochs == 0 and snapshot.lock_count == 3
    assert [(m.role, m.asset_id) for m in snapshot.media] == [
        ("audio", "asset_a1"), ("audio", "asset_a2"), ("placeholder", None),
    ]
    assert [m.profile for m in snapshot.media] == [
        "aac-allow-v01-phase12-a1", "aac-allow-v01-phase12-a2", "h264_silent_placeholder",
    ]
    assert snapshot.media[2].sha256 == hashlib.sha256((root / "samples/v1_base.mp4").read_bytes()).hexdigest()
    assert authorizer.revoke(decision.grant).lock_count == 0


def test_lock_failure_rolls_back_all_previously_acquired_media_locks(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    first = tmp_path / "first.wav"; second = tmp_path / "second.wav"
    _write_wav(first); _write_wav(second)
    project = _project_two_wavs(first, second)
    plan = plan_audio_export(project, base_dir=tmp_path, check_files=True)
    assert plan.audio_asset_ids == ("asset_first", "asset_second")
    # Hold a normal write handle on the second asset so the all-file lock pass
    # fails only after the first asset was already locked.
    with open(second, "r+b"):
        decision = authorizer.authorize(project, base_dir=tmp_path)
        assert decision.denial.code is PCMDenialCode.FILE_LOCK_FAILED, decision.denial
        assert decision.denial.path == str(second.resolve())
        with open(first, "r+b"):
            pass
    with open(first, "r+b"):
        pass


def test_runtime_tamper_denies_authorization_and_blocks_permit(tmp_path: Path):
    closure_dir = tmp_path / "pin"
    closure = _make_closure(closure_dir)
    authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    decision = authorizer.authorize(_project_for_wav(wav), base_dir=tmp_path)
    assert decision.allowed, decision.denial
    grant = decision.grant
    (closure_dir / "runtime" / "sentinel.bin").write_bytes(b"tampered runtime sentinel")
    with pytest.raises(PCMGrantError) as raised:
        authorizer.acquire_epoch(grant)
    assert raised.value.code == "runtime_identity_changed"
    snap = authorizer.snapshot(grant)
    assert snap.lifecycle == "CLOSED" and snap.active_epochs == 0 and snap.lock_count == 0
    with open(wav, "r+b"):
        pass
    other = ProductionPCMAuthorizer(runtime_closure=closure)
    denied = other.authorize(_project_for_wav(wav), base_dir=tmp_path)
    assert denied.denial.code is PCMDenialCode.RUNTIME_IDENTITY_CHANGED


def test_ambient_pythonpath_and_unbound_probe_tool_are_denied(tmp_path: Path, small_closure, monkeypatch):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    assert authorizer.authorize(project, base_dir=tmp_path).denial.code is PCMDenialCode.AMBIENT_PYTHON_ENV_NOT_ALLOWED
    monkeypatch.delenv("PYTHONPATH")
    unbound = replace(small_closure, ffprobe_path=str(tmp_path / "not-ffprobe"))
    assert ProductionPCMAuthorizer(runtime_closure=unbound).authorize(
        project, base_dir=tmp_path).denial.code is PCMDenialCode.PROBE_TOOL_MISMATCH


def test_grant_is_session_scoped_permit_refcounted_and_revoke_waits_for_cleanup(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, wav = _authorize_wav(authorizer, tmp_path)
    assert decision.allowed, decision.denial
    grant = decision.grant
    permit1 = authorizer.acquire_epoch(grant)
    permit2 = authorizer.acquire_epoch(grant)
    assert permit1.permit_id != permit2.permit_id
    snap = authorizer.snapshot(grant)
    assert (snap.lifecycle, snap.active_epochs, snap.activity, snap.lock_count) == ("OPEN", 2, "ACTIVE", 1)

    # Incomplete evidence never returns a permit.
    for evidence in (
        _confirmed(permit1, ffplay_exited=False),
        _confirmed(permit1, reader_exited=False),
        _confirmed(permit1, worker_returncode=None),
        _confirmed(permit1, cleanup_error="not cleaned"),
        replace(_confirmed(permit1), permit_id=permit2.permit_id),
    ):
        with pytest.raises(PCMGrantError) as raised:
            authorizer.release_permit(permit1, evidence)
        assert raised.value.code in ("cleanup_not_confirmed", "cleanup_evidence_mismatch")
        assert authorizer.snapshot(grant).active_epochs == 2

    snap = authorizer.release_permit(permit1, _confirmed(permit1))
    assert (snap.lifecycle, snap.active_epochs, snap.activity, snap.lock_count) == ("OPEN", 1, "ACTIVE", 1)
    snap = authorizer.release_permit(permit1, _confirmed(permit1))  # idempotent
    assert snap.active_epochs == 1
    snap = authorizer.release_permit(permit2, _confirmed(permit2))
    assert (snap.lifecycle, snap.active_epochs, snap.activity, snap.lock_count) == ("OPEN", 0, "IDLE", 1)
    with pytest.raises(PermissionError):
        with open(wav, "r+b"):
            pass

    # IDLE is reusable; locks were not released by reaching zero.
    permit3 = authorizer.acquire_epoch(grant)
    assert authorizer.snapshot(grant).active_epochs == 1
    snap = authorizer.revoke(grant)
    assert (snap.lifecycle, snap.active_epochs, snap.activity, snap.lock_count) == ("REVOKING", 1, "ACTIVE", 1)
    with pytest.raises(PCMGrantError) as raised:
        authorizer.acquire_epoch(grant)
    assert raised.value.code == "grant_not_open"
    snap = authorizer.release_permit(permit3, _confirmed(permit3))
    assert (snap.lifecycle, snap.active_epochs, snap.activity, snap.lock_count) == ("CLOSED", 0, "IDLE", 0)
    with open(wav, "r+b"):
        pass
    with pytest.raises(PCMGrantError):
        authorizer.acquire_epoch(grant)
    assert authorizer.release_permit(permit3, _confirmed(permit3)).lifecycle == "CLOSED"


def test_revoke_with_zero_permits_closes_immediately(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, _wav = _authorize_wav(authorizer, tmp_path)
    snap = authorizer.revoke(decision.grant)
    assert (snap.lifecycle, snap.active_epochs, snap.lock_count, snap.revocation_reason) == (
        "CLOSED", 0, 0, "revoked_by_owner")


def test_runtime_closure_detects_added_files_and_keeps_complete_roots(tmp_path: Path):
    closure_dir = tmp_path / "pin"; closure = _make_closure(closure_dir)
    labels = [root.label for root in closure.roots]
    assert labels == ["mlt_runtime", "python_home", "site_packages", "worker_source",
                      "python_executable", "ffprobe", "ffplay"]
    closure.verify()
    (closure_dir / "runtime" / "extra.dll").write_bytes(b"new runtime code")
    with pytest.raises(RuntimeClosureError) as raised:
        closure.verify()
    assert raised.value.code == "runtime_identity_changed"


def test_runtime_deployment_checker_rejects_a_writable_closure(tmp_path: Path):
    closure = _make_closure(tmp_path / "writable_pin")
    result = check_runtime_deployment_readonly_for_current_user(closure)
    assert result.ok is False
    assert result.checked_files > 0
    assert any(v.path and v.right in (
        "file_write_data", "file_append_data", "write_dac", "delete",
    ) for v in result.violations)
    assert any(v.right == "write_dac" for v in result.violations)


def test_authorize_denies_a_writable_runtime_deployment(tmp_path: Path, small_closure, monkeypatch):
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    monkeypatch.setattr(
        pcm_authorization, "check_runtime_deployment_readonly_for_current_user",
        check_runtime_deployment_readonly_for_current_user,
    )
    decision = authorizer.authorize(_project_for_wav(wav), base_dir=tmp_path)
    assert decision.denial.code is PCMDenialCode.RUNTIME_DEPLOYMENT_NOT_READONLY


def test_authorize_denies_when_deployment_permission_check_cannot_confirm(
        tmp_path: Path, small_closure, monkeypatch):
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    def cannot_confirm(closure):
        raise OSError("effective rights could not be queried")
    monkeypatch.setattr(pcm_authorization, "check_runtime_deployment_readonly_for_current_user", cannot_confirm)
    decision = authorizer.authorize(_project_for_wav(wav), base_dir=tmp_path)
    assert decision.denial.code is PCMDenialCode.RUNTIME_DEPLOYMENT_NOT_READONLY
    assert "could not confirm" in decision.denial.message


def test_authorize_denies_when_ffplay_is_not_bound_in_the_closure(tmp_path: Path, small_closure):
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    authorizer = ProductionPCMAuthorizer(runtime_closure=replace(small_closure, ffplay_path=""))
    decision = authorizer.authorize(_project_for_wav(wav), base_dir=tmp_path)
    assert decision.denial.code is PCMDenialCode.RUNTIME_FFPLAY_NOT_BOUND
    other = tmp_path / "unbound-ffplay.exe"; other.write_bytes(b"not the pinned ffplay")
    authorizer2 = ProductionPCMAuthorizer(runtime_closure=replace(small_closure, ffplay_path=str(other)))
    decision2 = authorizer2.authorize(_project_for_wav(wav), base_dir=tmp_path)
    assert decision2.denial.code is PCMDenialCode.RUNTIME_FFPLAY_NOT_BOUND


def test_production_playback_does_not_accept_a_custom_ffplay_factory(
        tmp_path: Path, small_closure, monkeypatch):
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed, decision.denial
    with pytest.raises(TypeError, match="ffplay_factory"):
        ProductionPCMPlayback(authorizer, decision.grant, project, base_dir=tmp_path,
                              ffplay_factory=lambda: (_ for _ in ()).throw(AssertionError("bypass")))


def test_verification_ticket_must_be_verified_and_is_consumed_once(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, wav = _authorize_wav(authorizer, tmp_path)
    assert decision.allowed
    grant = decision.grant
    before = authorizer.snapshot(grant)
    ticket = authorizer.prepare_epoch_verification(grant, request_id="play-A")
    assert ticket.grant_id == grant.grant_id and ticket.request_id == "play-A"
    assert ticket.grant_generation == before.generation
    assert authorizer.snapshot(grant).active_epochs == 0
    with pytest.raises(PCMGrantError) as raised:
        authorizer.commit_epoch_verification(ticket)
    assert raised.value.code == "ticket_not_verified"
    authorizer.verify_epoch_verification(ticket)
    assert authorizer.snapshot(grant).active_epochs == 0  # verification alone grants nothing
    permit = authorizer.commit_epoch_verification(ticket)
    after = authorizer.snapshot(grant)
    assert after.active_epochs == 1 and after.generation > before.generation
    with pytest.raises(PCMGrantError) as raised:
        authorizer.commit_epoch_verification(ticket)
    assert raised.value.code == "ticket_consumed"
    assert authorizer.snapshot(grant).active_epochs == 1
    authorizer.release_permit(permit, _confirmed(permit))


def test_revoke_during_verification_does_not_issue_permit_or_block_revoke(tmp_path: Path, small_closure, monkeypatch):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, _wav = _authorize_wav(authorizer, tmp_path)
    grant = decision.grant
    ticket = authorizer.prepare_epoch_verification(grant, request_id="play-revoke")
    entered = threading.Event(); release = threading.Event()
    def slow_verify(closure):
        entered.set()
        assert release.wait(10)
    monkeypatch.setattr(pcm_authorization, "_validate_environment", slow_verify)
    result = {}
    def worker():
        try:
            authorizer.verify_epoch_verification(ticket)
            result["verified"] = True
        except BaseException as exc:
            result["error"] = exc
    thread = threading.Thread(target=worker); thread.start()
    assert entered.wait(5)
    t0 = time.perf_counter(); snap = authorizer.snapshot(grant)
    assert time.perf_counter() - t0 < 0.2 and snap.active_epochs == 0
    t0 = time.perf_counter(); revoked = authorizer.revoke(grant, reason="project_changed")
    assert time.perf_counter() - t0 < 0.2
    assert revoked.lifecycle == "CLOSED" and revoked.active_epochs == 0 and revoked.lock_count == 0
    release.set(); thread.join(5); assert not thread.is_alive()
    assert isinstance(result.get("error"), PCMGrantError)
    assert result["error"].code in ("grant_generation_changed", "grant_not_open")
    with pytest.raises(PCMGrantError):
        authorizer.commit_epoch_verification(ticket)
    assert authorizer.snapshot(grant).active_epochs == 0


def test_release_permit_during_another_ticket_verification_does_not_block_or_stale_it(
        tmp_path: Path, small_closure, monkeypatch):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, _wav = _authorize_wav(authorizer, tmp_path)
    grant = decision.grant
    old_permit = authorizer.acquire_epoch(grant)
    ticket = authorizer.prepare_epoch_verification(grant, request_id="seek-next")
    entered = threading.Event(); release = threading.Event()
    def slow_verify(closure):
        entered.set(); assert release.wait(10)
    monkeypatch.setattr(pcm_authorization, "_validate_environment", slow_verify)
    result = {}
    def worker():
        try:
            authorizer.verify_epoch_verification(ticket); result["verified"] = True
        except BaseException as exc:
            result["error"] = exc
    thread = threading.Thread(target=worker); thread.start()
    assert entered.wait(5)
    t0 = time.perf_counter(); snap = authorizer.snapshot(grant)
    assert time.perf_counter() - t0 < 0.2 and snap.active_epochs == 1
    t0 = time.perf_counter(); released = authorizer.release_permit(old_permit, _confirmed(old_permit))
    assert time.perf_counter() - t0 < 0.2
    assert released.active_epochs == 0 and released.lifecycle == "OPEN"
    release.set(); thread.join(5)
    assert result == {"verified": True}
    new_permit = authorizer.commit_epoch_verification(ticket)
    assert authorizer.snapshot(grant).active_epochs == 1
    authorizer.release_permit(new_permit, _confirmed(new_permit))


def test_grant_generation_change_after_verification_rejects_commit(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, _wav = _authorize_wav(authorizer, tmp_path)
    grant = decision.grant
    first = authorizer.prepare_epoch_verification(grant, request_id="first")
    second = authorizer.prepare_epoch_verification(grant, request_id="second")
    authorizer.verify_epoch_verification(first)
    authorizer.verify_epoch_verification(second)
    permit = authorizer.commit_epoch_verification(first)
    with pytest.raises(PCMGrantError) as raised:
        authorizer.commit_epoch_verification(second)
    assert raised.value.code == "grant_generation_changed"
    assert authorizer.snapshot(grant).active_epochs == 1
    authorizer.release_permit(permit, _confirmed(permit))


def test_verification_ticket_expiry_is_fail_closed(tmp_path: Path, small_closure, monkeypatch):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, _wav = _authorize_wav(authorizer, tmp_path)
    grant = decision.grant
    expired_before = authorizer.prepare_epoch_verification(grant, ttl_seconds=0.02)
    while time.monotonic() <= expired_before.expires_at:
        time.sleep(0.005)
    with pytest.raises(PCMGrantError) as raised:
        authorizer.verify_epoch_verification(expired_before)
    assert raised.value.code == "ticket_expired"
    assert authorizer.snapshot(grant).active_epochs == 0
    monkeypatch.setattr(pcm_authorization, "_validate_environment", lambda closure: None)
    late = authorizer.prepare_epoch_verification(grant, ttl_seconds=0.15)
    authorizer.verify_epoch_verification(late)
    while time.monotonic() <= late.expires_at:
        time.sleep(0.005)
    with pytest.raises(PCMGrantError) as raised:
        authorizer.commit_epoch_verification(late)
    assert raised.value.code == "ticket_expired"
    assert authorizer.snapshot(grant).active_epochs == 0


def test_unstarted_permit_can_be_recovered_but_launched_permit_cannot(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed
    grant = decision.grant
    permit = authorizer.acquire_epoch(grant)
    assert authorizer.snapshot(grant).active_epochs == 1
    snap = authorizer.release_unstarted_permit(permit, reason="controller_takeover_failed")
    assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("OPEN", 0, 1)
    assert permit.permit_id not in authorizer._launched_permits
    with pytest.raises(PCMGrantError) as raised:
        authorizer.release_unstarted_permit(permit)
    assert raised.value.code == "permit_not_active"

    launched = authorizer.acquire_epoch(grant)
    authorization = authorizer.authorization_for_stream_start(launched, project=project, base_dir=tmp_path)
    assert authorization.plan_id
    assert launched.permit_id in authorizer._launched_permits
    with pytest.raises(PCMGrantError) as raised:
        authorizer.release_unstarted_permit(launched)
    assert raised.value.code == "permit_may_be_started"
    assert authorizer.snapshot(grant).active_epochs == 1
    authorizer.release_permit(launched, _confirmed(launched))
    assert launched.permit_id not in authorizer._launched_permits


def test_validate_unstarted_permit_for_handoff_is_read_only_and_launch_aware(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed
    grant = decision.grant
    permit = authorizer.acquire_epoch(grant)
    before = authorizer.snapshot(grant)
    authorizer.validate_unstarted_permit_for_handoff(permit, grant)
    after = authorizer.snapshot(grant)
    assert after == before
    assert (after.generation, after.active_epochs) == (before.generation, 1)
    authorizer.authorization_for_stream_start(permit, project=project, base_dir=tmp_path)
    with pytest.raises(PCMGrantError) as raised:
        authorizer.validate_unstarted_permit_for_handoff(permit, grant)
    assert raised.value.code == "permit_may_be_started"
    authorizer.release_permit(permit, _confirmed(permit))
    with pytest.raises(PCMGrantError) as raised:
        authorizer.validate_unstarted_permit_for_handoff(permit, grant)
    assert raised.value.code == "permit_not_active"
    assert authorizer.snapshot(grant).active_epochs == 0


def test_validate_grant_context_uses_authorizer_digest_and_rejects_changed_snapshot(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed
    grant = decision.grant
    before = authorizer.snapshot(grant)
    validated = authorizer.validate_grant_context(
        grant, project=project, sequence_id=project.active_sequence_id, base_dir=tmp_path)
    assert validated == before
    assert validated.project_digest == before.project_digest
    changed = deepcopy(project); changed.name = "changed content"
    with pytest.raises(PCMGrantError) as raised:
        authorizer.validate_grant_context(grant, project=changed, base_dir=tmp_path)
    assert raised.value.code == "project_context_mismatch"
    with pytest.raises(PCMGrantError) as raised:
        authorizer.validate_grant_context(grant, project=project, sequence_id="not-the-sequence",
                                           base_dir=tmp_path)
    assert raised.value.code == "sequence_changed"
    with pytest.raises(PCMGrantError) as raised:
        authorizer.validate_grant_context(grant, project=project, base_dir=tmp_path / "other")
    assert raised.value.code == "base_dir_changed"
    assert authorizer.snapshot(grant) == before


@pytest.mark.parametrize("exception", [
    PCMGrantError("validator_dependency_failed", "validator raised PCMGrantError"),
    RuntimeError("validator crashed"),
])
def test_verify_exception_never_leaves_ticket_verifying(tmp_path: Path, small_closure, monkeypatch, exception):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, _wav = _authorize_wav(authorizer, tmp_path)
    grant = decision.grant
    ticket = authorizer.prepare_epoch_verification(grant, request_id="verify-exception")
    def broken_validation(closure):
        raise exception
    monkeypatch.setattr(pcm_authorization, "_validate_environment", broken_validation)
    with pytest.raises(PCMGrantError) as raised:
        authorizer.verify_epoch_verification(ticket)
    if isinstance(exception, PCMGrantError):
        assert raised.value.code == "validator_dependency_failed"
    else:
        assert raised.value.code == "verification_failed"
    assert authorizer._tickets[ticket.ticket_id].status == "REJECTED"
    with pytest.raises(PCMGrantError) as raised_commit:
        authorizer.commit_epoch_verification(ticket)
    assert raised_commit.value.code in ("ticket_not_verified", "ticket_not_prepared")
    assert authorizer.snapshot(grant).active_epochs == 0


def test_verification_ticket_store_is_bounded_and_keeps_inflight(tmp_path: Path, small_closure, monkeypatch):
    monkeypatch.setattr(pcm_authorization, "MAX_VERIFICATION_TICKET_STATES", 4)
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, _wav = _authorize_wav(authorizer, tmp_path)
    grant = decision.grant
    entered = threading.Event(); release = threading.Event()
    def slow_validate(closure):
        entered.set(); assert release.wait(10)
    monkeypatch.setattr(pcm_authorization, "_validate_environment", slow_validate)
    in_flight = authorizer.prepare_epoch_verification(grant, request_id="in-flight")
    outcome = {}
    def worker():
        try:
            authorizer.verify_epoch_verification(in_flight); outcome["ok"] = True
        except BaseException as exc:
            outcome["error"] = exc
    thread = threading.Thread(target=worker); thread.start(); assert entered.wait(5)
    made = [authorizer.prepare_epoch_verification(grant, request_id=f"t-{i}") for i in range(12)]
    assert len(authorizer._tickets) <= 4
    assert authorizer._tickets[in_flight.ticket_id].status == "VERIFYING"
    assert authorizer._tickets[made[-1].ticket_id].status == "PREPARED"
    release.set(); thread.join(5); assert outcome == {"ok": True}
    authorizer.revoke(grant)


def test_prepare_rejects_when_all_ticket_slots_are_verifying(tmp_path: Path, small_closure, monkeypatch):
    monkeypatch.setattr(pcm_authorization, "MAX_VERIFICATION_TICKET_STATES", 2)
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, _wav = _authorize_wav(authorizer, tmp_path)
    grant = decision.grant
    entered = [threading.Event(), threading.Event()]
    release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()
    def slow_validate(closure):
        nonlocal calls
        with calls_lock:
            index = calls; calls += 1
        entered[index].set()
        assert release.wait(10)
    monkeypatch.setattr(pcm_authorization, "_validate_environment", slow_validate)
    tickets = [authorizer.prepare_epoch_verification(grant, request_id=i) for i in range(2)]
    outcome = {}
    def worker(index):
        try:
            authorizer.verify_epoch_verification(tickets[index]); outcome[index] = "verified"
        except BaseException as exc:
            outcome[index] = exc
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads: thread.start()
    assert entered[0].wait(5) and entered[1].wait(5)
    assert len(authorizer._tickets) == 2
    assert all(record.status == "VERIFYING" for record in authorizer._tickets.values())
    before_ids = set(authorizer._tickets)
    with pytest.raises(PCMGrantError) as raised:
        authorizer.prepare_epoch_verification(grant, request_id="saturated")
    assert raised.value.code == "verification_capacity_exhausted"
    assert set(authorizer._tickets) == before_ids
    assert all(record.status == "VERIFYING" for record in authorizer._tickets.values())
    release.set()
    for thread in threads: thread.join(5)
    assert outcome == {0: "verified", 1: "verified"}
    # Once the in-flight verifications finish, a terminal slot can be reclaimed.
    monkeypatch.setattr(pcm_authorization, "_validate_environment", lambda closure: None)
    next_ticket = authorizer.prepare_epoch_verification(grant, request_id="after-release")
    assert next_ticket.ticket_id in authorizer._tickets
    authorizer.revoke(grant)


def test_cancel_prepared_ticket_is_terminal_and_does_not_touch_generation(tmp_path: Path, small_closure):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    decision, _wav = _authorize_wav(authorizer, tmp_path)
    grant = decision.grant
    before = authorizer.snapshot(grant)
    ticket = authorizer.prepare_epoch_verification(grant, request_id="queued")
    assert authorizer.cancel_epoch_verification(ticket, reason="superseded_before_verification") is True
    record = authorizer._tickets[ticket.ticket_id]
    assert record.status == "CANCELLED" and record.reason == "superseded_before_verification"
    assert authorizer.snapshot(grant).generation == before.generation
    assert authorizer.cancel_epoch_verification(ticket) is False
    with pytest.raises(PCMGrantError) as raised:
        authorizer.verify_epoch_verification(ticket)
    assert raised.value.code == "ticket_not_prepared"
    with pytest.raises(PCMGrantError):
        authorizer.commit_epoch_verification(ticket)
    assert authorizer.snapshot(grant).active_epochs == 0
    authorizer.revoke(grant)


def test_controller_takeover_failure_returns_unstarted_permit(tmp_path: Path, small_closure, monkeypatch):
    authorizer = ProductionPCMAuthorizer(runtime_closure=small_closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    grant = decision.grant
    session = ProductionPCMPlayback(authorizer, grant, project, base_dir=tmp_path)
    def boom(frame, context):
        raise RuntimeError("controller refused takeover")
    monkeypatch.setattr(session._controller, "request_play", boom)
    with pytest.raises(RuntimeError, match="controller refused takeover"):
        session.request_play(0)
    snap = authorizer.snapshot(grant)
    assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("OPEN", 0, 1)
    assert session.snapshot()["epochs"] == []
    session.close(timeout=1)
    authorizer.revoke(grant)


def _wait_for(session: ProductionPCMPlayback, authorizer: ProductionPCMAuthorizer, grant,
              predicate, timeout: float = 15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        events = session.poll()
        if predicate(events, session.controller):
            return events
        time.sleep(0.01)
    raise AssertionError(f"timeout; controller={session.controller.snapshot()}; grant={authorizer.snapshot(grant).to_dict()}")


def test_real_worker_permits_are_released_only_after_confirmed_cleanup_and_can_be_reused(
        tmp_path: Path, real_runtime_closure, monkeypatch):
    from mediastudio.playback import pcm_production
    captured_ffplay_calls = []
    original_factory = pcm_production.default_ffplay_factory
    def recording_ffplay_factory(executable=None, **kwargs):
        captured_ffplay_calls.append((executable, kwargs))
        return original_factory(executable, **kwargs)
    monkeypatch.setattr(pcm_production, "default_ffplay_factory", recording_ffplay_factory)
    authorizer = ProductionPCMAuthorizer(runtime_closure=real_runtime_closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed, decision.denial
    grant = decision.grant
    session = ProductionPCMPlayback(authorizer, grant, project, base_dir=tmp_path)
    assert session.snapshot()["ffplay_executable"] == real_runtime_closure.ffplay_path
    try:
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("OPEN", 0, 1)
        # First real epoch.
        session.request_play(0)
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.activity, snap.active_epochs) == ("OPEN", "ACTIVE", 1)
        _wait_for(session, authorizer, grant, lambda events, ctl: ctl.state == "playing")
        assert [item[0] for item in captured_ffplay_calls] == [real_runtime_closure.ffplay_path]
        ffplay_kwargs = captured_ffplay_calls[0][1]
        deployment_root = Path(real_runtime_closure.runtime_root).parent
        assert Path(ffplay_kwargs["cwd"]).resolve() == deployment_root.resolve()
        assert ffplay_kwargs["env"]["MEDIASTUDIO_RUNTIME_DIR"] == real_runtime_closure.runtime_root
        assert Path(ffplay_kwargs["env"]["Path"].split(os.pathsep)[0]).resolve() == (
            deployment_root / "bin").resolve()
        for forbidden in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"):
            assert forbidden not in ffplay_kwargs["env"]
        first_permit = session.snapshot()["epochs"][0]["permit_id"]
        first_handle = session._records[1]["handle"]
        assert Path(first_handle._proc.args[0]).resolve() == (
            deployment_root / "python" / "python.exe").resolve()
        assert "-I" in first_handle._proc.args and "-B" in first_handle._proc.args
        assert first_handle.worker_pid and session._records[1]["ffplay_proc"] is not None
        assert session._records[1]["ffplay_proc"].poll() is None
        session.cancel("test cleanup gate")
        # Command alone does not release: no poll has processed a terminal yet.
        snap = authorizer.snapshot(grant)
        assert snap.active_epochs == 1
        # While the Worker/ffplay cleanup is pending, the permit stays active.
        pending_seen = False
        end = time.monotonic() + 15
        while time.monotonic() < end:
            events = session.poll()
            snap = authorizer.snapshot(grant)
            if snap.active_epochs == 1:
                pending_seen = True
            else:
                break
            time.sleep(0.005)
        else:
            raise AssertionError("real Worker cleanup never confirmed")
        assert pending_seen
        assert session.controller.state in ("idle", "closed")
        record = session._records[1]
        terminal = record["terminal_event"]
        assert terminal["cleanup_confirmed"] is True
        result = first_handle.result
        assert result is not None and result.cleanup_error is None
        assert result.worker_exited and result.reader_exited and result.pipe_closed and result.lease_cleanup_ok
        assert first_handle.closed and not first_handle._reader_thread.is_alive() and not first_handle._coord_thread.is_alive()
        assert session._records[1]["ffplay_proc"].poll() is not None
        assert record["released"] is True
        assert record["permit"].permit_id == first_permit
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.activity, snap.active_epochs, snap.lock_count) == ("OPEN", "IDLE", 0, 1)
        # Still locked while IDLE, so the same session-scoped grant can be reused.
        with pytest.raises(PermissionError):
            with open(wav, "r+b"):
                pass
        # Second real epoch under the same grant and same locks.
        session.request_play(0)
        second_token = session.controller.token
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.active_epochs) == ("OPEN", 1)
        _wait_for(session, authorizer, grant, lambda events, ctl: ctl.state == "playing")
        second_permit = session.snapshot()["epochs"][1]["permit_id"]
        assert second_permit != first_permit
        # Let the second real epoch reach natural EOF. The permit must remain
        # active until the Feeder confirms complete real cleanup (including ffplay).
        natural_pending = authorizer.snapshot(grant).active_epochs == 1
        _wait_for(session, authorizer, grant, lambda events, ctl: authorizer.snapshot(grant).active_epochs == 0,
                  timeout=20.0)
        assert natural_pending
        assert authorizer.snapshot(grant).active_epochs == 0
        assert second_token != 1 and session._records[second_token]["released"] is True
        natural_terminal = session._records[second_token]["terminal_event"]
        assert natural_terminal["kind"] == "completed" and natural_terminal["cleanup_confirmed"] is True
        assert natural_terminal["result"]["expected_pcm_bytes"] == 192_000
        snap = authorizer.revoke(grant)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("CLOSED", 0, 0)
        with open(wav, "r+b"):
            pass
    finally:
        try:
            session.revoke(reason="test teardown")
        except Exception:
            pass
        try:
            session.close(timeout=5)
        except Exception:
            pass


def test_real_bridge_adopts_permit_and_real_worker_reaches_audio_ready_then_natural_completion(
        tmp_path: Path, real_runtime_closure):
    from mediastudio.playback.pcm_authorization_coordinator import PCMAuthorizationCoordinator
    from mediastudio.playback.pcm_pending_bridge import PCMPendingPlaybackBridge

    authorizer = ProductionPCMAuthorizer(runtime_closure=real_runtime_closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed, decision.denial
    grant = decision.grant
    playback = ProductionPCMPlayback(authorizer, grant, project, base_dir=tmp_path)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    bridge = PCMPendingPlaybackBridge(
        coordinator, playback, release_unstarted_permit=authorizer.release_unstarted_permit)
    events = []
    try:
        bridge.set_context(grant, project_revision=1)
        command = bridge.request_play(0, project_revision=1)
        deadline = time.monotonic() + 30
        while bridge.state != "audio_ready" and time.monotonic() < deadline:
            events.extend(bridge.poll())
            if bridge.state not in ("auth_pending", "controller_accepted", "audio_ready"):
                break
            time.sleep(0.005)
        assert bridge.state == "audio_ready", {
            "bridge": bridge.snapshot(), "last": coordinator.last_result,
            "authorizer": authorizer.snapshot(grant).to_dict(),
        }
        kinds = [event.kind for event in events]
        assert "audio_starting" in kinds and "audio_ready" in kinds
        ready_events = [event for event in events if event.kind == "audio_ready"]
        assert len(ready_events) == 1
        token = playback.controller.token
        assert ready_events[0].token == token and ready_events[0].intent_generation == command.intent_generation
        assert playback.controller.state == "playing"
        record = playback._records[token]
        assert record["permit"].grant_id == grant.grant_id and record.get("terminal_kind") is None
        assert record["handle"] is not None and record["handle"].worker_pid
        assert record["ffplay_proc"] is not None and record["ffplay_proc"].poll() is None
        active = authorizer.snapshot(grant)
        assert (active.lifecycle, active.activity, active.active_epochs) == ("OPEN", "ACTIVE", 1)
        # The Bridge did not release an accepted/launched permit. Only real
        # Feeder terminal cleanup (including ffplay) may return it.
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            events.extend(bridge.poll())
            if authorizer.snapshot(grant).active_epochs == 0 and record.get("released") is True:
                break
            time.sleep(0.005)
        else:
            raise AssertionError({
                "bridge": bridge.snapshot(), "authorizer": authorizer.snapshot(grant).to_dict(),
                "terminal": record.get("terminal_kind"),
            })
        terminal = record["terminal_event"]
        assert terminal["kind"] == "completed" and terminal["cleanup_confirmed"] is True
        assert terminal["result"]["expected_pcm_bytes"] == 192_000
        assert record["released"] is True
        assert record["ffplay_proc"].poll() is not None
        assert record["handle"].closed and not record["handle"]._reader_thread.is_alive()
        assert authorizer.snapshot(grant).active_epochs == 0
        assert authorizer.snapshot(grant).activity == "IDLE"
        assert authorizer.snapshot(grant).lifecycle == "OPEN"
        assert playback.controller.state == "idle"
        assert "audio_completed" in [event.kind for event in events]
        # The real released permit is not returned automatically by Bridge on
        # completion; Production's confirmation path did that exactly once.
        assert coordinator._owned_permit is None
    finally:
        try:
            bridge.close()
        except Exception:
            pass
        coordinator.wait_for_worker(5)
        try:
            playback.close(timeout=10)
        except Exception:
            pass
        try:
            authorizer.revoke(grant)
        except Exception:
            pass


def _new_real_bridge_session(tmp_path: Path, closure):
    from mediastudio.playback.pcm_authorization_coordinator import PCMAuthorizationCoordinator
    from mediastudio.playback.pcm_pending_bridge import PCMPendingPlaybackBridge

    authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
    wav = tmp_path / "tone.wav"; _write_wav(wav)
    project = _project_for_wav(wav)
    decision = authorizer.authorize(project, base_dir=tmp_path)
    assert decision.allowed, decision.denial
    grant = decision.grant
    playback = ProductionPCMPlayback(authorizer, grant, project, base_dir=tmp_path)
    coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
    bridge = PCMPendingPlaybackBridge(
        coordinator, playback, release_unstarted_permit=authorizer.release_unstarted_permit)
    bridge.set_context(grant, project_revision=1)
    return authorizer, grant, playback, coordinator, bridge


def _bridge_drive(bridge, predicate, timeout: float = 30.0):
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events.extend(bridge.poll())
        if predicate():
            return events
        time.sleep(0.005)
    raise AssertionError(f"bridge real-worker wait timeout: {bridge.snapshot()}")


def _close_real_bridge_session(authorizer, grant, playback, coordinator, bridge, timeout=10.0):
    try:
        bridge.close()
    except Exception:
        pass
    try:
        coordinator.wait_for_worker(5)
    except Exception:
        pass
    try:
        playback.close(timeout=timeout)
    except Exception:
        pass
    try:
        authorizer.revoke(grant, reason="e4_test_teardown")
    except Exception:
        pass


def test_e4_real_cancel_before_worker_start_uses_confirmed_no_worker_cleanup(
        tmp_path: Path, real_runtime_closure, monkeypatch):
    from mediastudio.playback.pcm_feeder import PCMPlaybackFeeder
    from mediastudio.playback import pcm_production

    authorizer, grant, playback, coordinator, bridge = _new_real_bridge_session(tmp_path, real_runtime_closure)
    original_run = PCMPlaybackFeeder._run
    entered = threading.Event(); gate = threading.Event()

    def gated_run(feeder):
        entered.set()
        assert gate.wait(10)
        return original_run(feeder)

    monkeypatch.setattr(PCMPlaybackFeeder, "_run", gated_run)
    real_start = pcm_production.start_pcm_stream
    start_calls = []

    def marker_start(*args, **kwargs):
        start_calls.append(1)
        return real_start(*args, **kwargs)

    monkeypatch.setattr(pcm_production, "start_pcm_stream", marker_start)
    try:
        command = bridge.request_play(0, project_revision=1)
        _bridge_drive(bridge, lambda: bridge.state == "controller_accepted")
        assert entered.wait(10)
        assert bridge.state == "controller_accepted" and start_calls == []
        controller = playback.controller
        token = controller.token
        record = playback._records[token]
        assert record["handle"] is None and record.get("worker_start_attempted") is not True
        assert controller.state == "starting"
        bridge.pause("before_worker")
        assert bridge.state == "cancelled" and authorizer.snapshot(grant).active_epochs == 1
        gate.set()
        _bridge_drive(bridge, lambda: record.get("released") is True
                      and authorizer.snapshot(grant).active_epochs == 0)
        assert start_calls == []
        assert record["terminal_kind"] == "cancelled"
        assert record["terminal_event"]["cleanup_confirmed"] is True
        assert record["handle"] is None and record["ffplay_started"] is False
        assert record["released"] is True and controller.state == "idle"
        assert authorizer.snapshot(grant).active_epochs == 0
        assert command.intent_generation == bridge.intent_generation
    finally:
        gate.set()
        _close_real_bridge_session(authorizer, grant, playback, coordinator, bridge)


def test_e4_real_cancel_while_worker_playing_keeps_permit_until_real_cleanup(
        tmp_path: Path, real_runtime_closure):
    authorizer, grant, playback, coordinator, bridge = _new_real_bridge_session(tmp_path, real_runtime_closure)
    try:
        bridge.request_play(0, project_revision=1)
        _bridge_drive(bridge, lambda: bridge.state == "audio_ready")
        token = playback.controller.token
        record = playback._records[token]
        assert playback.controller.state == "playing"
        assert record["handle"] is not None and record["handle"].worker_pid
        assert record["ffplay_proc"].poll() is None
        assert authorizer.snapshot(grant).active_epochs == 1
        bridge.pause("cancel_while_playing")
        # Command did not release; cleanup must be confirmed and polled.
        assert bridge.state == "cancelled"
        assert record["released"] is False
        assert authorizer.snapshot(grant).active_epochs == 1
        _bridge_drive(bridge, lambda: record.get("released") is True
                      and authorizer.snapshot(grant).active_epochs == 0)
        terminal = record["terminal_event"]
        assert terminal["kind"] in ("cancelled", "failed") and terminal["cleanup_confirmed"] is True
        assert record["terminal_kind"] in ("cancelled", "failed") and record["released"] is True
        assert record["handle"].closed and record["handle"].result.worker_exited is True
        assert record["ffplay_proc"].poll() is not None
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("OPEN", 0, 1)
    finally:
        _close_real_bridge_session(authorizer, grant, playback, coordinator, bridge)


def test_e4_real_seek_replaces_playing_epoch_and_releases_old_only_with_cleanup(
        tmp_path: Path, real_runtime_closure):
    authorizer, grant, playback, coordinator, bridge = _new_real_bridge_session(tmp_path, real_runtime_closure)
    try:
        bridge.request_play(0, project_revision=1)
        _bridge_drive(bridge, lambda: bridge.state == "audio_ready")
        old_token = playback.controller.token
        old_record = playback._records[old_token]
        assert old_record["released"] is False
        seek = bridge.request_seek(15, project_revision=1)
        assert bridge.state == "auth_pending"
        # The old Permit remains active until its real Worker/ffplay cleanup is
        # drained by Production.poll().
        assert old_record["released"] is False and authorizer.snapshot(grant).active_epochs == 1
        _bridge_drive(bridge, lambda: bridge.state == "audio_ready"
                      and playback.controller.token != old_token)
        new_token = playback.controller.token
        new_record = playback._records[new_token]
        assert old_record["released"] is True and old_record["terminal_kind"] in ("cancelled", "failed")
        assert new_record["released"] is False and new_record["handle"] is not None
        assert playback.controller.state == "playing" and authorizer.snapshot(grant).active_epochs == 1
        assert bridge.intent_generation == seek.intent_generation
        bridge.pause("seek_cleanup")
        assert new_record["released"] is False and authorizer.snapshot(grant).active_epochs == 1
        _bridge_drive(bridge, lambda: new_record.get("released") is True
                      and authorizer.snapshot(grant).active_epochs == 0)
        assert new_record["terminal_kind"] in ("cancelled", "failed")
        assert new_record["terminal_event"]["cleanup_confirmed"] is True
        assert old_record["released"] is True and new_record["released"] is True
    finally:
        _close_real_bridge_session(authorizer, grant, playback, coordinator, bridge)


def test_e4_real_cleanup_failure_retains_permit_blocks_new_until_retry_confirmed(
        tmp_path: Path, real_runtime_closure, monkeypatch):
    from mediastudio.engines.mlt import pcm_stream

    authorizer, grant, playback, coordinator, bridge = _new_real_bridge_session(tmp_path, real_runtime_closure)
    original_rmtree = pcm_stream.shutil.rmtree
    fault = {"enabled": False, "attempts": 0}
    handle = None
    try:
        bridge.request_play(0, project_revision=1)
        _bridge_drive(bridge, lambda: bridge.state == "audio_ready")
        token = playback.controller.token
        record = playback._records[token]
        handle = record["handle"]
        assert handle is not None and handle.worker_pid
        original_fault_lease = handle._lease.resolve()

        def flaky_rmtree(path, *args, **kwargs):
            if fault["enabled"] and Path(path).resolve() == original_fault_lease:
                fault["attempts"] += 1
                raise OSError("injected real lease deletion failure")
            return original_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(pcm_stream.shutil, "rmtree", flaky_rmtree)
        fault["enabled"] = True
        bridge.pause("cleanup_failure")
        _bridge_drive(bridge, lambda: playback.controller.state == "cleanup_failed"
                      and record.get("cleanup_failed") is True)
        assert playback.handoff_block_reason() == "cleanup_failed"
        assert record["released"] is False and authorizer.snapshot(grant).active_epochs == 1
        original_result = handle.result
        assert original_result is not None and original_result.lease_cleanup_ok is False
        assert original_result.cleanup_error and fault["attempts"] >= 1
        assert handle._lease.exists()
        # A new Bridge request is invalidated before it can commit/adopt while
        # the old real cleanup is unconfirmed.
        bridge.request_play(0, project_revision=1)
        _bridge_drive(bridge, lambda: bridge.state == "blocked")
        assert authorizer.snapshot(grant).active_epochs == 1
        assert len(playback._records) == 1 and coordinator._owned_permit is None
        assert playback.controller.state == "cleanup_failed"
        # Revoke with an active, unconfirmed old Permit: REVOKING keeps lock.
        revoked = authorizer.revoke(grant, reason="e4_cleanup_failure_revoke")
        assert (revoked.lifecycle, revoked.active_epochs, revoked.lock_count) == ("REVOKING", 1, 1)
        assert authorizer.snapshot(grant).lifecycle == "REVOKING"
        # Disable the injected real lease fault, retry through Controller/Feeder.
        fault["enabled"] = False
        assert playback.controller.retry_cleanup() is True
        assert playback.controller.state == "cleanup_retrying"
        assert playback.handoff_block_reason() == "cleanup_retrying"
        _bridge_drive(bridge, lambda: record.get("released") is True
                      and authorizer.snapshot(grant).active_epochs == 0, timeout=25)
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("CLOSED", 0, 0)
        assert record["terminal_kind"] in ("cancelled", "failed")
        assert record["terminal_event"]["cleanup_confirmed"] is True
        recovery = handle.cleanup_recovery
        assert recovery is not None and recovery.confirmed is True
        assert recovery.lease_cleanup_ok and not handle._lease.exists() and handle.closed
        assert handle.result is original_result and original_result.lease_cleanup_ok is False
        assert playback.handoff_block_reason() is None
    finally:
        fault["enabled"] = False
        _close_real_bridge_session(authorizer, grant, playback, coordinator, bridge)


def test_e4c_real_close_while_worker_playing_holds_permit_until_confirmed_closed(
        tmp_path: Path, real_runtime_closure):
    authorizer, grant, playback, coordinator, bridge = _new_real_bridge_session(tmp_path, real_runtime_closure)
    try:
        bridge.request_play(0, project_revision=1)
        _bridge_drive(bridge, lambda: bridge.state == "audio_ready")
        token = playback.controller.token
        record = playback._records[token]
        assert playback.controller.state == "playing" and authorizer.snapshot(grant).active_epochs == 1
        status = bridge.close(timeout_s=10.0)
        assert status["closed"] is True and bridge.state == "closing"
        assert playback.controller._closed is True and playback.controller.state == "closing"
        # Close is a cancellation request, not a Permit release.
        assert record["released"] is False
        assert authorizer.snapshot(grant).active_epochs == 1
        events = _bridge_drive(bridge, lambda: record.get("released") is True
                               and authorizer.snapshot(grant).active_epochs == 0
                               and playback.controller.state == "closed", timeout=20.0)
        assert bridge.state == "closed"
        assert "closed" in [event.kind for event in events]
        terminal = record["terminal_event"]
        assert terminal["cleanup_confirmed"] is True
        assert record["terminal_kind"] in ("cancelled", "failed")
        assert record["released"] is True
        assert record["handle"].closed and record["ffplay_proc"].poll() is not None
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("OPEN", 0, 1)
    finally:
        _close_real_bridge_session(authorizer, grant, playback, coordinator, bridge)


def test_e4c_real_close_during_cleanup_failed_auto_retry_then_manual_recovery(
        tmp_path: Path, real_runtime_closure, monkeypatch):
    from mediastudio.engines.mlt import pcm_stream

    authorizer, grant, playback, coordinator, bridge = _new_real_bridge_session(tmp_path, real_runtime_closure)
    original_rmtree = pcm_stream.shutil.rmtree
    fault = {"enabled": False, "attempts": 0}
    handle = None
    try:
        bridge.request_play(0, project_revision=1)
        _bridge_drive(bridge, lambda: bridge.state == "audio_ready")
        token = playback.controller.token
        record = playback._records[token]
        handle = record["handle"]
        lease = handle._lease.resolve()

        def flaky_rmtree(path, *args, **kwargs):
            if fault["enabled"] and Path(path).resolve() == lease:
                fault["attempts"] += 1
                raise OSError("injected real lease deletion failure during close")
            return original_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(pcm_stream.shutil, "rmtree", flaky_rmtree)
        fault["enabled"] = True
        bridge.pause("fault_before_close")
        _bridge_drive(bridge, lambda: playback.controller.state == "cleanup_failed"
                      and record.get("cleanup_failed") is True)
        assert record["released"] is False and authorizer.snapshot(grant).active_epochs == 1
        attempts_before_close = fault["attempts"]
        # Close on cleanup_failed must not release; Controller performs its
        # first close escalation retry while the fault is still active.
        status = bridge.close(timeout_s=20.0)
        assert status["closed"] is True and bridge.state == "closing"
        assert playback.controller._close_retry_started is True
        _bridge_drive(bridge, lambda: playback.controller.state == "cleanup_failed"
                      and fault["attempts"] > attempts_before_close, timeout=20.0)
        assert record["released"] is False and authorizer.snapshot(grant).active_epochs == 1
        assert handle._lease.exists() and record["cleanup_failed"] is True
        # Still unconfirmed: Close+failed auto-retry has not released anything.
        assert bridge.closed is True and bridge.state == "closing"
        fault["enabled"] = False
        assert playback.controller.retry_cleanup() is True
        assert playback.controller.state == "cleanup_retrying"
        _bridge_drive(bridge, lambda: record.get("released") is True
                      and authorizer.snapshot(grant).active_epochs == 0
                      and playback.controller.state == "closed", timeout=20.0)
        assert bridge.state == "closed" and authorizer.snapshot(grant).active_epochs == 0
        assert record["terminal_event"]["cleanup_confirmed"] is True
        assert record["terminal_kind"] in ("cancelled", "failed")
        recovery = handle.cleanup_recovery
        assert recovery is not None and recovery.confirmed is True
        assert recovery.lease_cleanup_ok and not handle._lease.exists() and handle.closed
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("OPEN", 0, 1)
    finally:
        fault["enabled"] = False
        _close_real_bridge_session(authorizer, grant, playback, coordinator, bridge)


def test_e4c_real_close_and_revoke_interleaving_keeps_active_permit_and_lock_until_cleanup(
        tmp_path: Path, real_runtime_closure):
    authorizer, grant, playback, coordinator, bridge = _new_real_bridge_session(tmp_path, real_runtime_closure)
    try:
        bridge.request_play(0, project_revision=1)
        _bridge_drive(bridge, lambda: bridge.state == "audio_ready")
        token = playback.controller.token
        record = playback._records[token]
        assert playback.controller.state == "playing"
        bridge.close(timeout_s=10.0)
        revoked = authorizer.revoke(grant, reason="e4c_close_revoke_interleave")
        assert (revoked.lifecycle, revoked.active_epochs, revoked.lock_count) == ("REVOKING", 1, 1)
        assert record["released"] is False
        assert bridge.state == "closing" and bridge.closed is True
        _bridge_drive(bridge, lambda: record.get("released") is True
                      and authorizer.snapshot(grant).active_epochs == 0
                      and playback.controller.state == "closed", timeout=20.0)
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("CLOSED", 0, 0)
        assert record["released"] is True and record["terminal_event"]["cleanup_confirmed"] is True
        assert record["terminal_kind"] in ("cancelled", "failed")
        assert bridge.state == "closed"
    finally:
        _close_real_bridge_session(authorizer, grant, playback, coordinator, bridge)
