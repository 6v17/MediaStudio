"""G5.3.3 explicit minimal ffprobe launch contract tests."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from dataclasses import FrozenInstanceError

import pytest

from mediastudio.engines.mlt import media_probe
from mediastudio.engines.mlt import pcm_authorization
from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
from mediastudio.engines.mlt.pcm_ffprobe_contract import FFProbeLaunch, FFProbeLaunchError
from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeDeploymentCheck
from test_pcm_authorization import _make_closure, _project_for_wav, _write_wav


def _poison_host_environment(monkeypatch, writable: Path):
    writable.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(writable))
    monkeypatch.setenv("TEMP", str(writable))
    monkeypatch.setenv("TMP", str(writable))
    monkeypatch.setenv("TMPDIR", str(writable))
    monkeypatch.setenv("PYTHONPATH", str(writable))
    monkeypatch.setenv("PYTHONHOME", str(writable))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("USERPROFILE", str(writable))
    monkeypatch.setenv("LOCALAPPDATA", str(writable))
    monkeypatch.setenv("APPDATA", str(writable))


@pytest.mark.skipif(os.name != "nt", reason="Windows ffprobe contract")
def test_ffprobe_contract_is_bound_explicit_and_ignores_host_environment(tmp_path: Path, monkeypatch):
    exe_dir = tmp_path / "deploy" / "bin"
    exe_dir.mkdir(parents=True)
    exe = exe_dir / "ffprobe.exe"
    exe.write_bytes(b"contract identity placeholder")
    _poison_host_environment(monkeypatch, tmp_path / "runner_writable")
    launch = FFProbeLaunch.from_executable(exe)
    system_root = Path(os.environ["SystemRoot"]).resolve()
    expected_env = {
        "SystemRoot": str(system_root), "WINDIR": str(system_root),
        "SystemDrive": os.path.splitdrive(str(system_root))[0] or "C:",
        "Path": str(system_root / "System32"),
    }
    assert launch.executable == str(exe.resolve())
    assert launch.cwd == str(exe.resolve().parent)
    assert launch.env == expected_env
    assert set(launch.env) == {"SystemRoot", "WINDIR", "SystemDrive", "Path"}
    assert str(tmp_path / "runner_writable") not in launch.env["Path"]


@pytest.mark.skipif(os.name != "nt", reason="Windows ffprobe contract")
def test_ffprobe_contract_environment_is_read_only(tmp_path: Path, monkeypatch):
    exe = tmp_path / "bin" / "ffprobe.exe"; exe.parent.mkdir(parents=True); exe.write_bytes(b"x")
    launch = FFProbeLaunch.from_executable(exe)
    with pytest.raises(TypeError):
        launch.env["Path"] = str(tmp_path / "runner_writable")
    with pytest.raises(FrozenInstanceError):
        launch.env = {}
    mutated_copy = dict(launch.env)
    mutated_copy["Path"] = str(tmp_path / "runner_writable")
    assert launch.env["Path"] == str(Path(os.environ["SystemRoot"]).resolve() / "System32")
    assert launch.env == {
        "SystemRoot": str(Path(os.environ["SystemRoot"]).resolve()),
        "WINDIR": str(Path(os.environ["SystemRoot"]).resolve()),
        "SystemDrive": os.path.splitdrive(str(Path(os.environ["SystemRoot"]).resolve()))[0] or "C:",
        "Path": str(Path(os.environ["SystemRoot"]).resolve() / "System32"),
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows ffprobe contract")
def test_ffprobe_contract_run_passes_explicit_env_cwd_command(tmp_path: Path, monkeypatch):
    exe = tmp_path / "bin" / "ffprobe.exe"; exe.parent.mkdir(parents=True); exe.write_bytes(b"x")
    launch = FFProbeLaunch.from_executable(exe)
    media = tmp_path / "probe.wav"; media.write_bytes(b"not actually read by fake run")
    assert launch.command(media) == [
        launch.executable, "-v", "error", "-show_streams", "-show_format",
        "-of", "json", str(media),
    ]
    calls = {}
    def fake_run(command, **kwargs):
        calls.update({"command": command, "kwargs": kwargs})
        return subprocess.CompletedProcess(command, 0, "{}", "")
    import mediastudio.engines.mlt.pcm_ffprobe_contract as contract
    monkeypatch.setattr(contract.subprocess, "run", fake_run)
    done = launch.run(media, timeout=12, check=False)
    assert done.returncode == 0
    assert calls["command"] == launch.command(media)
    assert calls["kwargs"]["env"] == dict(launch.env)
    assert calls["kwargs"]["cwd"] == launch.cwd
    assert calls["kwargs"]["timeout"] == 12
    assert calls["kwargs"]["check"] is False
    assert calls["kwargs"]["stdin"] is subprocess.DEVNULL


@pytest.mark.skipif(os.name != "nt", reason="Windows ffprobe contract")
def test_ffprobe_contract_requires_bound_closure_path(tmp_path: Path):
    from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeClosure, RuntimeRootSpec
    exe = tmp_path / "bin" / "ffprobe.exe"; exe.parent.mkdir(parents=True); exe.write_bytes(b"x")
    unrelated = tmp_path / "other-ffprobe.exe"; unrelated.write_bytes(b"x")
    closure = RuntimeClosure(
        manifest_sha256="0" * 64, file_count=0, total_bytes=0,
        roots=(RuntimeRootSpec("ffprobe", str(unrelated.resolve()), "file"),),
        runtime_root=str(tmp_path / "runtime"),
        python_executable=str(tmp_path / "python.exe"),
        ffprobe_path=str(exe.resolve()), ffplay_path=str(tmp_path / "ffplay.exe"),
    )
    with pytest.raises(FFProbeLaunchError) as raised:
        FFProbeLaunch.from_closure(closure)
    assert raised.value.code == "ffprobe_not_bound"


@pytest.mark.skipif(os.name != "nt", reason="Windows ffprobe contract")
def test_authorizer_ffprobe_uses_explicit_contract_under_host_env_poison(
        tmp_path: Path, monkeypatch):
    closure = _make_closure(tmp_path / "pin")
    wav = tmp_path / "contract.wav"; _write_wav(wav)
    _poison_host_environment(monkeypatch, tmp_path / "runner_writable")
    # Ambient Python env is rejected earlier by _validate_environment itself;
    # keep PATH/TEMP/profile/Qt poisoning here so the explicit ffprobe contract
    # is what must isolate this probe from the Host environment.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("PYTHONHOME", raising=False)
    monkeypatch.setattr(
        pcm_authorization, "check_runtime_deployment_readonly_for_current_user",
        lambda c: RuntimeDeploymentCheck(True, c.file_count, 0, ()),
    )
    import mediastudio.engines.mlt.pcm_ffprobe_contract as contract
    real_run = contract.subprocess.run
    seen = []
    def recording_run(command, *args, **kwargs):
        if command and os.path.normcase(str(command[0])) == os.path.normcase(closure.ffprobe_path):
            seen.append((list(command), dict(kwargs)))
        return real_run(command, *args, **kwargs)
    monkeypatch.setattr(contract.subprocess, "run", recording_run)
    authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
    decision = authorizer.authorize(_project_for_wav(wav), base_dir=tmp_path)
    assert decision.allowed, decision.denial
    assert seen
    expected = FFProbeLaunch.from_closure(closure)
    for command, kwargs in seen:
        assert command == expected.command(wav)
        assert kwargs["env"] == dict(expected.env)
        assert kwargs["cwd"] == expected.cwd
        assert "PYTHONPATH" not in kwargs["env"] and "TEMP" not in kwargs["env"]
        assert kwargs["env"]["Path"] != str(tmp_path / "runner_writable")
    authorizer.revoke(decision.grant)


@pytest.mark.skipif(os.name != "nt", reason="Windows ffprobe contract")
def test_probe_media_uses_explicit_contract_when_host_path_is_unavailable(tmp_path: Path, monkeypatch):
    real_ffprobe = shutil.which("ffprobe")
    if not real_ffprobe:
        pytest.skip("no system ffprobe available to construct test closure")
    launch = FFProbeLaunch.from_executable(real_ffprobe)
    wav = tmp_path / "probe-media.wav"; _write_wav(wav)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    # Default probe_media would fail with this PATH; explicit contract must work.
    probed = media_probe.probe_media(wav, ffprobe_launch=launch)
    assert probed.kind == "audio"
    assert probed.supported is True
    assert probed.has_audio is True and probed.video_codec is None
