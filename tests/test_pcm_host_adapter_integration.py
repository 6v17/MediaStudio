"""Stage F: real default Pipeline through PCMHostAdapter (no Qt/Host)."""
from __future__ import annotations

from pathlib import Path
import shutil
import time
import wave

import pytest

from mediastudio.core.project import (
    Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind,
)
from mediastudio.engines.mlt import pcm_authorization, pcm_stream
from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeDeploymentCheck, capture_runtime_closure
from mediastudio.engines.mlt.runtime import RuntimeLayout
from mediastudio.playback import pcm_host_adapter
from mediastudio.playback.pcm_host_adapter import PCMHostAdapter


FPS = FrameRate(30, 1)


def _make_real_closure(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    runtime = RuntimeLayout.default().root.resolve()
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
    )


@pytest.fixture(scope="module")
def real_closure(tmp_path_factory):
    return _make_real_closure(tmp_path_factory.mktemp("pcm-host-adapter-real-closure"))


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


def _project(tmp_path: Path, name: str) -> tuple[Project, Path]:
    wav = tmp_path / f"{name}.wav"; _write_wav(wav)
    asset = MediaAsset(id=f"asset_{name}", name=name, path=str(wav), duration_frames=30,
                       frame_rate=FPS, width=0, height=0, has_audio=True, kind="audio")
    track = Track(id=f"track_{name}", name=name, kind=TrackKind.AUDIO, clips=[
        Clip(id=f"clip_{name}", asset_id=asset.id, timeline_start=0, source_in=0, source_out=30),
    ])
    seq = Sequence(id="seq_test", name="host adapter stage F", frame_rate=FPS, width=1280, height=720,
                   audio_sample_rate=48_000, tracks=[track])
    project = Project(id=f"project_{name}", name=name, settings=ProjectSettings(frame_rate=FPS),
                      media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)
    return project, wav


def _wait_adapter(adapter: PCMHostAdapter, predicate, timeout: float = 60.0, collected=None):
    events = [] if collected is None else collected
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events.extend(adapter.poll())
        if predicate():
            return events
        time.sleep(0.005)
    raise AssertionError(adapter.snapshot())


def _current_state(adapter: PCMHostAdapter):
    current = adapter._current
    return None if current is None else current.pipeline.state


def _binding(adapter: PCMHostAdapter):
    binding = adapter._current or adapter._retiring
    assert binding is not None
    return binding


def _close_and_wait(adapter: PCMHostAdapter, timeout: float = 25.0):
    if not adapter.closed:
        adapter.close()
    return _wait_adapter(adapter, lambda: adapter.phase == "closed", timeout=timeout)


def test_f1_real_adapter_default_pipeline_normal_playback_and_natural_completion(tmp_path, real_closure):
    project, _wav = _project(tmp_path, "f1")
    authorizer = ProductionPCMAuthorizer(runtime_closure=real_closure)
    adapter = PCMHostAdapter(authorizer)
    try:
        generation = adapter.begin_context(
            project, sequence_id=project.active_sequence_id, base_dir=tmp_path)
        events = _wait_adapter(adapter, lambda: adapter.phase == "ready", timeout=60)
        assert any(e.kind == "context_ready" and e.context_generation == generation for e in events)
        assert adapter.grant_digest is not None and adapter.heavy_phase == "idle"
        binding = _binding(adapter)
        grant = binding.grant
        command = adapter.request_play(0)
        assert command.state == "audio_pending" and command.context_generation == generation
        _wait_adapter(adapter, lambda: _current_state(adapter) == "audio_ready", timeout=30, collected=events)
        kinds = [e.kind for e in events]
        assert "audio_starting" in kinds and "audio_ready" in kinds
        ready = [e for e in events if e.kind == "audio_ready"]
        assert len(ready) == 1 and ready[0].intent_generation == command.intent_generation
        assert ready[0].context_generation == generation and ready[0].token is not None
        assert authorizer.snapshot(grant).active_epochs == 1
        assert authorizer.snapshot(grant).lifecycle == "OPEN"
        _wait_adapter(adapter, lambda: _current_state(adapter) == "completed"
                      and authorizer.snapshot(grant).active_epochs == 0, timeout=30, collected=events)
        assert "audio_completed" in [e.kind for e in events]
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("OPEN", 0, 1)
        _close_and_wait(adapter)
        assert adapter.phase == "closed" and adapter.grant_digest is not None
        closed = authorizer.snapshot(grant)
        assert (closed.lifecycle, closed.active_epochs, closed.lock_count) == ("CLOSED", 0, 0)
    finally:
        _close_and_wait(adapter, timeout=25)


def test_f2_real_adapter_seek_replaces_epoch_and_old_permit_waits_for_real_cleanup(tmp_path, real_closure):
    project, _wav = _project(tmp_path, "f2")
    authorizer = ProductionPCMAuthorizer(runtime_closure=real_closure)
    adapter = PCMHostAdapter(authorizer)
    try:
        adapter.begin_context(project, sequence_id=project.active_sequence_id, base_dir=tmp_path)
        events = []
        _wait_adapter(adapter, lambda: adapter.phase == "ready", timeout=60, collected=events)
        binding = _binding(adapter)
        grant = binding.grant
        adapter.request_play(0)
        _wait_adapter(adapter, lambda: _current_state(adapter) == "audio_ready", timeout=30, collected=events)
        old_token = binding.pipeline.playback.controller.token
        old_record = binding.pipeline.playback._records[old_token]
        assert old_record["released"] is False and authorizer.snapshot(grant).active_epochs == 1
        seek = adapter.request_seek(15)
        assert seek.state == "audio_pending"
        # Command alone did not release old Permit before real cleanup/poll.
        assert old_record["released"] is False and authorizer.snapshot(grant).active_epochs == 1
        _wait_adapter(adapter, lambda: _current_state(adapter) == "audio_ready"
                      and binding.pipeline.playback.controller.token != old_token, timeout=30,
                      collected=events)
        new_token = binding.pipeline.playback.controller.token
        new_record = binding.pipeline.playback._records[new_token]
        assert old_record["released"] is True and new_record["released"] is False
        assert authorizer.snapshot(grant).active_epochs == 1
        ready = [e for e in events if e.kind == "audio_ready"]
        assert any(e.intent_generation == seek.intent_generation for e in ready)
        _close_and_wait(adapter)
        snap = authorizer.snapshot(grant)
        assert snap.lifecycle == "CLOSED" and snap.active_epochs == 0 and snap.lock_count == 0
        assert old_record["released"] is True and new_record["released"] is True
    finally:
        _close_and_wait(adapter, timeout=25)


def test_f3_real_adapter_close_during_real_cleanup_failure_stays_closing_then_recovers(
        tmp_path, real_closure, monkeypatch):
    project, _wav = _project(tmp_path, "f3")
    authorizer = ProductionPCMAuthorizer(runtime_closure=real_closure)
    adapter = PCMHostAdapter(authorizer)
    original_rmtree = pcm_stream.shutil.rmtree
    fault = {"enabled": False, "attempts": 0}
    try:
        adapter.begin_context(project, sequence_id=project.active_sequence_id, base_dir=tmp_path)
        events = []
        _wait_adapter(adapter, lambda: adapter.phase == "ready", timeout=60, collected=events)
        binding = _binding(adapter)
        grant = binding.grant
        playback = binding.pipeline.playback
        adapter.request_play(0)
        _wait_adapter(adapter, lambda: _current_state(adapter) == "audio_ready", timeout=30, collected=events)
        token = playback.controller.token
        record = playback._records[token]
        handle = record["handle"]
        lease = handle._lease.resolve()

        def flaky_rmtree(path, *args, **kwargs):
            if fault["enabled"] and Path(path).resolve() == lease:
                fault["attempts"] += 1
                raise OSError("injected real lease deletion failure inside HostAdapter close")
            return original_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(pcm_stream.shutil, "rmtree", flaky_rmtree)
        fault["enabled"] = True
        adapter.close(timeout_s=20.0)
        assert adapter.closed is True and adapter.phase == "closing"
        assert authorizer.snapshot(grant).active_epochs == 1
        _wait_adapter(adapter, lambda: _binding(adapter).pipeline.playback.controller.state == "cleanup_failed"
                      and record.get("cleanup_failed") is True, timeout=25, collected=events)
        assert adapter.phase == "closing" and adapter.closed is True
        assert record["released"] is False and authorizer.snapshot(grant).active_epochs == 1
        assert handle._lease.exists()
        fault["enabled"] = False
        assert adapter.retry_cleanup() is True
        _wait_adapter(adapter, lambda: adapter.phase == "closed", timeout=25, collected=events)
        snap = authorizer.snapshot(grant)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("CLOSED", 0, 0)
        assert record["released"] is True and record["terminal_event"]["cleanup_confirmed"] is True
        recovery = handle.cleanup_recovery
        assert recovery is not None and recovery.confirmed is True
        assert not handle._lease.exists() and handle.closed
        assert adapter.phase == "closed"
    finally:
        fault["enabled"] = False
        _close_and_wait(adapter, timeout=25)


def test_f4_real_adapter_context_switch_only_authorizes_final_context_after_old_retires(
        tmp_path, real_closure, monkeypatch):
    project_a, _ = _project(tmp_path, "f4a")
    project_b, _ = _project(tmp_path, "f4b")
    project_c, _ = _project(tmp_path, "f4c")
    authorizer = ProductionPCMAuthorizer(runtime_closure=real_closure)
    authorize_calls = []
    original_authorize = authorizer.authorize

    def recording_authorize(project, **kwargs):
        authorize_calls.append(project.name)
        return original_authorize(project, **kwargs)

    monkeypatch.setattr(authorizer, "authorize", recording_authorize)
    built_names = []
    retiring_at_build = []

    def recording_factory(auth, grant, context):
        retiring_at_build.append(adapter._retiring is not None)
        pipeline = pcm_host_adapter._build_default_pipeline(auth, grant, context)
        built_names.append(context.project.name)
        return pipeline

    adapter = PCMHostAdapter(authorizer, pipeline_factory=recording_factory)
    try:
        adapter.begin_context(project_a, sequence_id=project_a.active_sequence_id, base_dir=tmp_path)
        events = []
        _wait_adapter(adapter, lambda: adapter.phase == "ready", timeout=60, collected=events)
        assert authorize_calls == ["f4a"] and built_names == ["f4a"]
        old_binding = _binding(adapter)
        old_grant = old_binding.grant
        adapter.request_play(0)
        _wait_adapter(adapter, lambda: _current_state(adapter) == "audio_ready", timeout=30, collected=events)
        assert authorizer.snapshot(old_grant).active_epochs == 1
        adapter.begin_context(project_b, sequence_id=project_b.active_sequence_id, base_dir=tmp_path)
        adapter.begin_context(project_c, sequence_id=project_c.active_sequence_id, base_dir=tmp_path)
        assert authorize_calls == ["f4a"] and built_names == ["f4a"]
        assert adapter.phase == "retiring"
        # Wait for old retirement and the one authorization of the latest C.
        events = []
        _wait_adapter(adapter, lambda: adapter.phase == "ready"
                      and adapter.snapshot()["current_context_generation"] == adapter.context_generation,
                      timeout=90, collected=events)
        assert authorize_calls == ["f4a", "f4c"]  # B never authorized
        assert built_names == ["f4a", "f4c"]
        assert retiring_at_build == [False, False]  # C built only after old retired
        old_snap = authorizer.snapshot(old_grant)
        assert (old_snap.lifecycle, old_snap.active_epochs, old_snap.lock_count) == ("CLOSED", 0, 0)
        assert adapter._current.context.project.name == "f4c"
        adapter.request_play(0)
        _wait_adapter(adapter, lambda: _current_state(adapter) == "audio_ready", timeout=30, collected=events)
        assert adapter.phase == "ready"
        _close_and_wait(adapter)
        assert adapter.phase == "closed" and built_names == ["f4a", "f4c"]
    finally:
        _close_and_wait(adapter, timeout=25)
