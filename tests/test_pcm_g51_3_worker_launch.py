"""G5.1.3: strict production launch contract derived from standalone closure."""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import sys

import pytest

from standalone_runtime_support import get_standalone_closure, get_standalone_launch
import mediastudio.engines.mlt.pcm_stream as pcm_stream
from mediastudio.engines.mlt.audio_export_session import AudioExportSession
from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeRootSpec
from mediastudio.engines.mlt.pcm_stream import PCMStreamConfig, PCMStreamOutcome
from mediastudio.engines.mlt.pcm_worker_launch import (
    PCMWorkerLaunch, PCMWorkerLaunchError, capture_standalone_runtime_closure,
)
from mediastudio.playback.pcm_feeder import default_ffplay_factory
from test_pcm_stream import _assert_clean, _grant, _project, _read_all, _tone


def test_standalone_closure_derives_canonical_launch_command_and_explicit_env(tmp_path: Path):
    closure = get_standalone_closure()
    launch = PCMWorkerLaunch.from_runtime_closure(closure)
    assert launch.deployment_root == Path(closure.runtime_root).parent
    assert launch.python_executable == launch.deployment_root / "python" / "python.exe"
    assert launch.runtime_root == launch.deployment_root / "runtime"
    assert launch.ffplay_path == launch.deployment_root / "bin" / "ffplay.exe"
    assert launch.ffprobe_path == launch.deployment_root / "bin" / "ffprobe.exe"
    assert launch.worker_cwd == str(launch.deployment_root)
    lease = (tmp_path / "absolute-lease").resolve()
    command = launch.worker_command(lease)
    assert command == [
        str(launch.python_executable), "-I", "-B", "-u", "-m",
        "mediastudio.engines.mlt.pcm_stream_worker", "--lease", str(lease),
    ]
    assert "-v" not in command
    env = launch.worker_environment(lease)
    assert env["TEMP"] == env["TMP"] == env["TMPDIR"] == str(lease)
    assert env["MEDIASTUDIO_RUNTIME_DIR"] == str(launch.runtime_root)
    for forbidden in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONNOUSERSITE", "PYTHONSAFEPATH"):
        assert forbidden not in env
    path_parts = [Path(p).resolve() for p in env["Path"].split(os.pathsep)]
    assert path_parts == [
        (launch.deployment_root / "bin").resolve(),
        (launch.runtime_root / "mlt-7.42.0" / "bin").resolve(),
        (Path(os.environ["SystemRoot"]) / "System32").resolve(),
    ]
    ffplay_env = launch.ffplay_environment()
    assert ffplay_env["MEDIASTUDIO_RUNTIME_DIR"] == str(launch.runtime_root)
    assert strict_path_first(ffplay_env["Path"]) == str(launch.deployment_root / "bin")
    for forbidden in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"):
        assert forbidden not in ffplay_env


def strict_path_first(value: str) -> str:
    return value.split(os.pathsep)[0]


def test_launch_contract_rejects_legacy_partial_or_unbound_closures(tmp_path: Path):
    closure = get_standalone_closure()
    with pytest.raises(PCMWorkerLaunchError) as missing_python_root:
        PCMWorkerLaunch.from_runtime_closure(replace(
            closure, roots=tuple(r for r in closure.roots if r.label != "python_runtime")))
    assert missing_python_root.value.code == "closure_not_standalone_complete"
    with pytest.raises(PCMWorkerLaunchError) as unbound_ffplay:
        PCMWorkerLaunch.from_runtime_closure(replace(closure, ffplay_path=""))
    assert unbound_ffplay.value.code == "ffplay_not_bound"
    with pytest.raises(PCMWorkerLaunchError) as legacy_python:
        PCMWorkerLaunch.from_runtime_closure(replace(closure, python_executable=sys.executable))
    assert legacy_python.value.code == "python_not_in_deployment_root"
    with pytest.raises(PCMWorkerLaunchError) as outside_root:
        PCMWorkerLaunch.from_runtime_closure(replace(
            closure, roots=closure.roots + (RuntimeRootSpec("outside", str(tmp_path), "tree"),)))
    assert outside_root.value.code == "closure_root_outside_deployment_root"
    # The old machine-Python/venv shape (runtime root alone) is not a launch contract.
    legacy_runtime_root = Path(closure.runtime_root).parent / "unrelated-old-runtime"
    with pytest.raises(PCMWorkerLaunchError):
        PCMWorkerLaunch.from_runtime_closure(replace(closure, runtime_root=str(legacy_runtime_root)))


def test_launch_contract_rejects_relative_lease_and_ffplay_never_falls_back_to_path():
    launch = get_standalone_launch()
    with pytest.raises(PCMWorkerLaunchError) as bad_command:
        launch.worker_command(Path("relative-lease"))
    assert bad_command.value.code == "lease_not_absolute"
    with pytest.raises(PCMWorkerLaunchError) as bad_env:
        launch.worker_environment(Path("relative-lease"))
    assert bad_env.value.code == "lease_not_absolute"
    with pytest.raises(TypeError):
        default_ffplay_factory()  # executable is deliberately required
    with pytest.raises(ValueError):
        default_ffplay_factory("ffplay.exe")  # relative PATH-style name rejected


def test_start_pcm_stream_requires_explicit_launch_and_has_no_popen_fallback(tmp_path: Path, monkeypatch):
    source = tmp_path / "no-fallback.wav"
    _tone(source, 30)
    project = _project(source, 30)
    grant = _grant(project)
    popen_calls = []
    monkeypatch.setattr(pcm_stream.subprocess, "Popen", lambda *args, **kwargs: popen_calls.append((args, kwargs)))
    with pytest.raises(TypeError, match="explicit PCMWorkerLaunch"):
        AudioExportSession.start_pcm_stream(project, decode_authorization=grant, launch=None)
    with pytest.raises(TypeError):
        AudioExportSession.start_pcm_stream(project, decode_authorization=grant, launch=object())
    with pytest.raises(TypeError):
        AudioExportSession.start_pcm_stream(
            project, decode_authorization=grant, runtime_root=str(get_standalone_launch().runtime_root))
    assert popen_calls == []


def test_real_worker_production_launch_passes_strict_command_cwd_env_and_byte_fidelity(tmp_path: Path, monkeypatch):
    source = tmp_path / "contract-worker.wav"
    raw = _tone(source, 30)
    project = _project(source, 30)
    grant = _grant(project)
    launch = get_standalone_launch()
    real_popen = pcm_stream.subprocess.Popen
    observed: dict = {}

    def recording_popen(command, **kwargs):
        observed["command"] = list(command)
        observed["cwd"] = kwargs.get("cwd")
        observed["env"] = dict(kwargs.get("env") or {})
        proc = real_popen(command, **kwargs)
        observed["pid"] = proc.pid
        return proc

    monkeypatch.setattr(pcm_stream.subprocess, "Popen", recording_popen)
    handle = AudioExportSession.start_pcm_stream(
        project, decode_authorization=grant, config=PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096),
        launch=launch,
    )
    try:
        lease = handle._lease
        assert observed["command"] == launch.worker_command(lease)
        assert observed["command"][0] == str(launch.python_executable)
        assert "-I" in observed["command"] and "-B" in observed["command"]
        assert observed["cwd"] == launch.worker_cwd
        assert observed["cwd"] != str(lease)
        assert observed["env"] == launch.worker_environment(lease)
        assert "PYTHONPATH" not in observed["env"]
        assert observed["env"]["TEMP"] == str(lease)
        got = _read_all(handle, timeout=20)
        result = handle.finish(timeout=15)
        assert got == raw
        assert result.outcome is PCMStreamOutcome.COMPLETED
        assert result.worker_returncode == 0 and result.worker_cleanup_verified is True
        assert result.lease_cleanup_ok is True and result.cleanup_error is None
        assert handle.worker_pid == observed["pid"]
        assert lease.is_absolute() and not lease.exists()
        _assert_clean(handle, result)
    finally:
        if not handle.closed:
            handle.close(timeout=10)


def test_capture_standalone_closure_returns_only_single_root_bound_paths():
    root = get_standalone_launch().deployment_root
    closure = capture_standalone_runtime_closure(root)
    assert closure.runtime_root == str(root / "runtime")
    assert closure.python_executable == str(root / "python" / "python.exe")
    assert closure.ffplay_path == str(root / "bin" / "ffplay.exe")
    assert closure.ffprobe_path == str(root / "bin" / "ffprobe.exe")
    for item in closure.roots:
        resolved = Path(item.path).resolve()
        assert resolved == root or root in resolved.parents
    assert closure.roots[0].label == "python_runtime" and closure.roots[0].kind == "tree"
    assert closure.roots[1].label == "mlt_runtime" and closure.roots[1].kind == "tree"


def test_legacy_timeline_direct_pcm_requires_explicit_standalone_launch(qapp, tmp_path: Path):
    from mediastudio.ui.timeline_window import TimelineHost
    source = tmp_path / "legacy-no-launch.wav"
    _tone(source, 30)
    project = _project(source, 30)
    with pytest.raises(ValueError, match="pcm_worker_launch"):
        TimelineHost(
            project, base_dir=tmp_path, render_preview=False,
            preview_pipeline="legacy", pcm_decode_authorization=_grant(project),
        )


def test_public_constructor_and_forged_launch_object_are_rejected(tmp_path: Path):
    launch = get_standalone_launch()
    with pytest.raises(TypeError, match="from_runtime_closure"):
        PCMWorkerLaunch(
            deployment_root=launch.deployment_root,
            python_executable=launch.python_executable,
            runtime_root=launch.runtime_root,
            ffplay_path=launch.ffplay_path,
            ffprobe_path=launch.ffprobe_path,
        )
    forged = object.__new__(PCMWorkerLaunch)
    with pytest.raises(PCMWorkerLaunchError) as rejected:
        forged.worker_command(tmp_path / "absolute-lease")
    assert rejected.value.code == "launch_not_issued"
    with pytest.raises(PCMWorkerLaunchError) as rejected_env:
        forged.worker_environment(tmp_path / "absolute-lease")
    assert rejected_env.value.code == "launch_not_issued"
    with pytest.raises(PCMWorkerLaunchError) as rejected_verify:
        forged.verify_current()
    assert rejected_verify.value.code == "launch_not_issued"
    with pytest.raises(PCMWorkerLaunchError) as rejected_cwd:
        _ = forged.worker_cwd
    assert rejected_cwd.value.code == "launch_not_issued"


def test_tampered_closure_manifest_is_rejected_at_factory_issuance():
    closure = get_standalone_closure()
    tampered = replace(closure, manifest_sha256="0" * 64)
    with pytest.raises(PCMWorkerLaunchError) as rejected:
        PCMWorkerLaunch.from_runtime_closure(tampered)
    assert rejected.value.code == "runtime_identity_changed"


def test_runtime_change_after_launch_issuance_is_rejected_before_lease_or_popen(
        tmp_path: Path, monkeypatch):
    # Tiny synthetic standalone layout: this case tests the identity contract,
    # not the real Worker. The real Worker path is covered by other tests.
    root = tmp_path / "deploy"
    (root / "python" / "Lib" / "site-packages" / "mediastudio").mkdir(parents=True)
    (root / "runtime").mkdir()
    (root / "bin").mkdir()
    (root / "python" / "python.exe").write_bytes(b"python-placeholder")
    (root / "bin" / "ffplay.exe").write_bytes(b"ffplay-placeholder")
    (root / "bin" / "ffprobe.exe").write_bytes(b"ffprobe-placeholder")
    sentinel = root / "runtime" / "sentinel.bin"
    sentinel.write_bytes(b"captured-runtime-v1")
    closure = capture_standalone_runtime_closure(root)
    launch = PCMWorkerLaunch.from_runtime_closure(closure)
    assert launch.closure_manifest_sha256 == closure.manifest_sha256
    sentinel.write_bytes(b"changed-runtime-after-launch-issuance")

    with pytest.raises(PCMWorkerLaunchError) as stale:
        launch.verify_current()
    assert stale.value.code == "runtime_identity_changed"

    source = tmp_path / "changed-after-launch.wav"
    _tone(source, 30)
    project = _project(source, 30)
    grant = _grant(project)
    calls = []
    monkeypatch.setattr(
        pcm_stream.subprocess, "Popen",
        lambda *args, **kwargs: calls.append(("popen", args, kwargs)),
    )
    monkeypatch.setattr(
        pcm_stream.tempfile, "mkdtemp",
        lambda *args, **kwargs: calls.append(("mkdtemp", args, kwargs)),
    )
    with pytest.raises(PCMWorkerLaunchError) as rejected:
        AudioExportSession.start_pcm_stream(
            project, decode_authorization=grant, launch=launch,
        )
    assert rejected.value.code == "runtime_identity_changed"
    assert calls == []
