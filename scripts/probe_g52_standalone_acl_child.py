#!/usr/bin/env python3
"""G5.2: run inside the read-only standalone deployment as the runner account.

Real Windows ACLs, real installed MediaStudio, real Authorizer, real Worker and
real ffplay are exercised. Nothing in this child monkeypatches the permission
checker or any launch/authorization boundary.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import wave


def _k32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    k.CreateFileW.restype = ctypes.c_void_p
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    k.CloseHandle.restype = ctypes.c_int
    return k


def _access_open(k32, path: Path, desired: int, flags: int = 0) -> bool:
    invalid = ctypes.c_void_p(-1).value
    handle = k32.CreateFileW(str(path), desired, 0x7, None, 3, flags, None)
    if handle in (None, 0, invalid):
        return False
    k32.CloseHandle(handle)
    return True


def _manual_audit(install: Path) -> dict:
    k32 = _k32()
    result = {
        "files": 0, "dirs": 0, "file_write": 0, "file_delete": 0,
        "file_write_dac": 0, "dir_write": 0, "dir_delete_child": 0,
        "dir_write_dac": 0, "samples_allowed": [],
    }
    write_mask = 0x2 | 0x4 | 0x10 | 0x100
    for dirpath, dirnames, filenames in os.walk(install):
        current = Path(dirpath)
        result["dirs"] += 1
        if _access_open(k32, current, write_mask, 0x02000000):
            result["dir_write"] += 1
            result["samples_allowed"].append(str(current))
        if _access_open(k32, current, 0x10000 | 0x40, 0x02000000):
            result["dir_delete_child"] += 1
            result["samples_allowed"].append(str(current))
        if _access_open(k32, current, 0x40000, 0x02000000):
            result["dir_write_dac"] += 1
            result["samples_allowed"].append(str(current))
        for name in filenames:
            path = current / name
            result["files"] += 1
            if _access_open(k32, path, write_mask):
                result["file_write"] += 1
                result["samples_allowed"].append(str(path))
            if _access_open(k32, path, 0x10000):
                result["file_delete"] += 1
                result["samples_allowed"].append(str(path))
            if _access_open(k32, path, 0x40000):
                result["file_write_dac"] += 1
                result["samples_allowed"].append(str(path))
    result["samples_allowed"] = result["samples_allowed"][:10]
    result["all_write_denied"] = bool(
        result["files"] > 0 and result["dirs"] > 0
        and result["file_write"] == 0 and result["file_delete"] == 0
        and result["file_write_dac"] == 0 and result["dir_write"] == 0
        and result["dir_delete_child"] == 0 and result["dir_write_dac"] == 0
    )
    return result


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _write_project_assets(runner_tmp: Path):
    from mediastudio.core.project import (
        Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind,
    )
    wav = runner_tmp / "g52_tone.wav"
    frame = b"".join((1000).to_bytes(2, "little", signed=True) for _ in range(2))
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2); handle.setsampwidth(2); handle.setframerate(48_000)
        handle.writeframes(frame * 48_000)
    fps = FrameRate(30, 1)
    asset = MediaAsset(
        id="asset_tone", name="tone", path=str(wav), duration_frames=30,
        frame_rate=fps, width=0, height=0, has_audio=True, kind="audio",
    )
    track = Track(id="track_tone", name="tone", kind=TrackKind.AUDIO, clips=[
        Clip(id="clip_tone", asset_id="asset_tone", timeline_start=0, source_in=0, source_out=30),
    ])
    sequence = Sequence(
        id="seq_g52_acl", name="g52 acl probe", frame_rate=fps, width=1280, height=720,
        audio_sample_rate=48_000, tracks=[track],
    )
    project = Project(
        id="project_g52_acl", name="g52 acl probe",
        settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48_000),
        media_assets=[asset], sequences=[sequence], active_sequence_id=sequence.id,
    )
    return project, wav


def _writable_probe(directory: Path, label: str) -> dict:
    path = directory / "g52_writable_probe.tmp"
    data = f"{label}: runner temp writable".encode("utf-8")
    path.write_bytes(data)
    readback = path.read_bytes()
    path.unlink()
    return {"wrote_read_back_deleted": readback == data and not path.exists()}


def _attack_attempts(install: Path, runtime: Path, runner_tmp: Path, runner_account: str) -> dict:
    manifest = runtime / "runtime-manifest.json"
    original = manifest.read_bytes()
    backup = runner_tmp / "g52_manifest_backup.json"
    backup.write_bytes(original)
    replacement = runner_tmp / "g52_manifest_replacement.json"
    replacement.write_bytes(b'{"tampered":true}')
    renamed = runner_tmp / "g52_renamed_manifest.json"
    attempts: dict[str, object] = {}

    def restore_manifest() -> None:
        if not manifest.exists():
            manifest.write_bytes(original)
        elif manifest.read_bytes() != original:
            manifest.write_bytes(original)

    def attempt(name: str, operation) -> None:
        try:
            outcome = operation()
            if name == "modify_acl":
                if getattr(outcome, "returncode", 0) == 0:
                    attempts[name] = {"blocked": False, "detail": "icacls returned 0"}
                else:
                    detail = ((outcome.stdout or "") + (outcome.stderr or "")).strip()[:300]
                    attempts[name] = {"blocked": True, "detail": f"rc={outcome.returncode} {detail}"}
            else:
                attempts[name] = {"blocked": False, "detail": "operation returned without OSError"}
        except OSError as exc:
            attempts[name] = {
                "blocked": True,
                "detail": f"{type(exc).__name__} winerror={getattr(exc, 'winerror', None)} errno={getattr(exc, 'errno', None)}",
            }
        finally:
            if name in {"replace_manifest", "delete_manifest", "rename_manifest", "rename_runtime_dir"}:
                try:
                    restore_manifest()
                except OSError as exc:
                    attempts[name]["restore_error"] = f"{type(exc).__name__}: {exc}"

    def replace_manifest():
        os.replace(replacement, manifest)

    def delete_manifest():
        manifest.unlink()

    def rename_manifest():
        os.replace(manifest, renamed)

    def rename_runtime_dir():
        os.rename(runtime, install / "runtime_moved")
        try:
            os.rename(install / "runtime_moved", runtime)
        finally:
            restore_manifest()

    attempt("write_existing_manifest", lambda: open(manifest, "r+b").close())
    attempt("replace_manifest", replace_manifest)
    attempt("delete_manifest", delete_manifest)
    attempt("rename_manifest", rename_manifest)
    attempt("rename_runtime_dir", rename_runtime_dir)
    attempt("create_new_file_in_install", lambda: (install / "g52_hijack.txt").write_text("x"))
    if (install / "g52_hijack.txt").exists():
        try:
            (install / "g52_hijack.txt").unlink()
        except OSError:
            pass
    attempt("modify_acl", lambda: subprocess.run(
        [str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "icacls.exe"),
         str(install), "/grant", f"{runner_account}:F"],
        capture_output=True, text=True, timeout=30,
    ))
    return attempts


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--result", required=True)
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    install = Path(cfg["install_root"]).resolve()
    runtime = Path(cfg["runtime_root"]).resolve()
    runner_out = Path(cfg["runner_out"]).resolve()
    runner_tmp = Path(cfg["runner_tmp"]).resolve()
    report: dict = {
        "schema": "mediastudio.g52.standalone-acl-child.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "install_root": str(install), "runtime_root": str(runtime),
        "runner_out": str(runner_out), "runner_tmp": str(runner_tmp),
        "runner_account_expected": cfg["runner_account"],
        "environment": {
            key: os.environ.get(key) for key in (
                "PYTHONPATH", "PYTHONHOME", "PYTHONNOUSERSITE", "TEMP", "TMP",
                "MEDIASTUDIO_RUNTIME_DIR", "USERNAME", "USERDOMAIN",
            )
        },
        "checks": {}, "failure": None, "all_checks_ok": False,
    }
    try:
        who = subprocess.run(
            [str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe"),
             "/user", "/fo", "csv"],
            capture_output=True, text=True, timeout=15,
        )
        report["whoami_user"] = who.stdout.strip()
        report["whoami_returncode"] = who.returncode
        if cfg["runner_account"].lower() not in who.stdout.lower():
            raise RuntimeError(f"child is not running as {cfg['runner_account']}: {who.stdout}")

        import mediastudio
        report["mediastudio_file"] = str(Path(mediastudio.__file__).resolve())
        report["mediastudio_version"] = mediastudio.__version__
        report["sys_executable"] = sys.executable
        report["sys_prefix"] = sys.prefix
        report["sys_flags"] = {
            "isolated": bool(getattr(sys.flags, "isolated", 0)),
            "dont_write_bytecode": bool(getattr(sys.flags, "dont_write_bytecode", 0)),
            "safe_path": bool(getattr(sys.flags, "safe_path", False)),
        }

        from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
        from mediastudio.engines.mlt.pcm_runtime_identity import check_runtime_deployment_readonly_for_current_user
        from mediastudio.engines.mlt.pcm_worker_launch import capture_standalone_runtime_closure

        t0 = time.perf_counter()
        closure = capture_standalone_runtime_closure(install)
        report["closure_capture_s"] = round(time.perf_counter() - t0, 3)
        report["closure_manifest_sha256_before"] = closure.manifest_sha256
        report["closure_expected_manifest_sha256"] = cfg["expected_manifest_sha256"]
        report["closure_file_count"] = closure.file_count
        report["closure_total_bytes"] = closure.total_bytes
        if closure.manifest_sha256 != cfg["expected_manifest_sha256"]:
            raise RuntimeError("standalone closure digest differs from owner capture")
        t0 = time.perf_counter()
        closure.verify()
        report["verify_before_authorize_s"] = round(time.perf_counter() - t0, 3)
        report["readable_manifest_bytes"] = len((runtime / "runtime-manifest.json").read_bytes())

        protected = check_runtime_deployment_readonly_for_current_user(closure)
        report["permission_audit_before_authorize"] = protected.to_dict()
        manual_before = _manual_audit(install)
        report["manual_audit_before_authorize"] = manual_before
        if not protected.ok:
            raise RuntimeError(f"production read-only permission audit rejected deployment: {protected.to_dict()}")
        if not manual_before["all_write_denied"]:
            raise RuntimeError(f"manual ACL audit found writable deployment entry: {manual_before}")

        report["runner_writable_locations"] = {
            "runner_out": _writable_probe(runner_out, "out"),
            "runner_tmp": _writable_probe(runner_tmp, "tmp"),
            "tempfile_gettempdir": str(Path(tempfile.gettempdir()).resolve()),
            "temp_is_runner_tmp": Path(tempfile.gettempdir()).resolve() == runner_tmp,
        }
        if not all(item["wrote_read_back_deleted"] for key, item in report["runner_writable_locations"].items()
                   if key in {"runner_out", "runner_tmp"}):
            raise RuntimeError("runner writable data dirs are not writable")

        project, wav = _write_project_assets(runner_tmp)
        authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
        decision = authorizer.authorize(project, base_dir=runner_tmp)
        report["authorize"] = {
            "allowed": decision.allowed,
            "denial": None if decision.denial is None else decision.denial.to_dict(),
        }
        if not decision.allowed:
            raise RuntimeError(f"authorizer denied under real ACL: {decision.denial}")
        grant = decision.grant
        t0 = time.perf_counter()
        permit = authorizer.acquire_epoch(grant)
        report["acquire_epoch_s"] = round(time.perf_counter() - t0, 3)

        hashes = {
            "runtime-manifest.json": _sha(runtime / "runtime-manifest.json"),
            "avcodec-63.dll": _sha(runtime / "mlt-7.42.0" / "bin" / "avcodec-63.dll"),
        }
        attempts = _attack_attempts(install, runtime, runner_tmp, cfg["runner_account"])
        report["post_verify_attempts"] = attempts
        hashes_after_attempts = {
            "runtime-manifest.json": _sha(runtime / "runtime-manifest.json"),
            "avcodec-63.dll": _sha(runtime / "mlt-7.42.0" / "bin" / "avcodec-63.dll"),
        }
        report["hashes_unchanged_after_attempts"] = hashes == hashes_after_attempts
        t0 = time.perf_counter()
        closure.verify()
        report["verify_after_attempts_s"] = round(time.perf_counter() - t0, 3)
        report["permission_audit_after_attempts"] = (
            protected_after := check_runtime_deployment_readonly_for_current_user(closure).to_dict())
        report["manual_audit_after_attempts"] = (manual_after := _manual_audit(install))

        from mediastudio.engines.mlt.pcm_authorization import CleanupEvidence
        cleanup = CleanupEvidence(
            permit_id=permit.permit_id, worker_started=False, worker_exited=True,
            worker_returncode=None, reader_exited=True, coordinator_exited=True,
            ffplay_started=False, ffplay_exited=True, pipe_closed=True,
            handle_closed=True, lease_cleanup_ok=True, cleanup_error=None,
        )
        release = authorizer.release_permit(permit, cleanup)
        report["probe_permit_released"] = release.active_epochs == 0

        report["real_worker"] = {}
        play_permit = None
        handle = None
        ffplay_proc = None
        try:
            # No PySide6 is bundled in the Worker-only standalone runtime;
            # use the real production Authorizer + start_pcm_stream + bound
            # ffplay pieces directly instead of ProductionPCMPlayback/Feeder.
            from mediastudio.engines.mlt.pcm_stream import (
                PCMStreamConfig, PCMStreamOutcome, PCMStreamState, start_pcm_stream,
            )
            from mediastudio.engines.mlt.pcm_worker_launch import PCMWorkerLaunch

            play_permit = authorizer.acquire_epoch(grant)
            report["real_worker"]["active_epochs_after_acquire"] = authorizer.snapshot(grant).active_epochs
            auth = authorizer.authorization_for_stream_start(play_permit, project=project, base_dir=runner_tmp)
            launch = PCMWorkerLaunch.from_runtime_closure(closure)
            handle = start_pcm_stream(
                project, decode_authorization=auth,
                config=PCMStreamConfig(max_buffer_bytes=65_536, read_chunk_bytes=16_384),
                sequence_id=project.active_sequence_id, base_dir=runner_tmp, launch=launch,
            )
            lease_path = str(handle._lease)
            command = [str(part) for part in handle._proc.args]
            report["real_worker"].update({
                "worker_started": True,
                "worker_pid": int(handle.worker_pid),
                "worker_command": command,
                "lease_path": lease_path,
                "lease_parent_is_runner_tmp": Path(lease_path).parent.resolve() == runner_tmp,
            })
            received = bytearray()
            while True:
                chunk = handle.reader.read_chunk(timeout=30.0)
                if chunk == b"":
                    break
                received.extend(chunk)
            result = handle.finish(timeout=30.0)
            handle.close(timeout=30.0)
            with wave.open(str(wav), "rb") as source_wav:
                expected = source_wav.readframes(source_wav.getnframes())
            report["real_worker"].update({
                "received_pcm_bytes": len(received),
                "expected_pcm_bytes": len(expected),
                "pcm_bytes_equal_source": bytes(received) == expected,
                "worker_state": result.state.value,
                "worker_outcome": result.outcome.value,
                "worker_returncode": result.worker_returncode,
                "worker_cleanup_verified": result.worker_cleanup_verified,
                "worker_exited": result.worker_exited,
                "reader_exited": result.reader_exited,
                "pipe_closed": result.pipe_closed,
                "lease_cleanup_ok": result.lease_cleanup_ok,
                "cleanup_error": result.cleanup_error,
                "worker_expected_pcm_bytes": result.expected_pcm_bytes,
                "worker_delivered_pcm_bytes": result.delivered_pcm_bytes,
                "worker_consumed_pcm_bytes": result.consumed_pcm_bytes,
                "handle_closed": handle.closed,
                "lease_removed_after_completion": not handle._lease.exists(),
            })
            if (result.outcome is not PCMStreamOutcome.COMPLETED
                    or result.state is not PCMStreamState.COMPLETED
                    or bytes(received) != expected):
                raise RuntimeError(f"real Worker did not complete exact PCM under ACL: {report['real_worker']}")

            ff_env = launch.ffplay_environment()
            # Non-interactive runner logon has no physical audio session; use
            # SDL's dummy output only for this headless ACL probe. The executable,
            # cwd and all other env still come from the bound launch contract.
            ff_env["SDL_AUDIODRIVER"] = "dummy"
            ff_command = [
                str(launch.ffplay_path), "-hide_banner", "-loglevel", "error",
                "-nodisp", "-autoexit", "-i", "pipe:0",
            ]
            ffplay_proc = subprocess.Popen(
                ff_command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, bufsize=0, cwd=launch.worker_cwd,
                env=ff_env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert ffplay_proc.stdin is not None
            ffplay_proc.stdin.write(wav.read_bytes())
            ffplay_proc.stdin.close()
            ffplay_rc = ffplay_proc.wait(timeout=30.0)
            report["real_worker"].update({
                "ffplay_started": True,
                "ffplay_pid": int(ffplay_proc.pid),
                "ffplay_command": ff_command,
                "ffplay_cwd": launch.worker_cwd,
                "ffplay_audio_driver": "dummy (headless ACL probe only)",
                "ffplay_returncode": ffplay_rc,
                "ffplay_exited": ffplay_proc.poll() is not None,
            })
            report["real_worker"]["active_epochs_before_release"] = authorizer.snapshot(grant).active_epochs
            evidence = CleanupEvidence(
                permit_id=play_permit.permit_id, worker_started=True,
                worker_exited=result.worker_exited is True,
                worker_returncode=result.worker_returncode,
                reader_exited=not handle._reader_thread.is_alive(),
                coordinator_exited=not handle._coord_thread.is_alive(),
                ffplay_started=True, ffplay_exited=ffplay_proc.poll() is not None,
                pipe_closed=result.pipe_closed is True, handle_closed=handle.closed is True,
                lease_cleanup_ok=result.lease_cleanup_ok is True,
                cleanup_error=result.cleanup_error,
            )
            report["real_worker"]["cleanup_evidence"] = evidence.__dict__
            released = authorizer.release_permit(play_permit, evidence)
            report["real_worker"].update({
                "permit_released": released.active_epochs == 0,
                "active_epochs_after_release": released.active_epochs,
                "activity_after_release": released.activity,
            })
            revoked = authorizer.revoke(grant, reason="G5.2 cross-account ACL probe complete")
            report["revoke_after_natural"] = {
                "lifecycle": revoked.lifecycle, "active_epochs": revoked.active_epochs,
                "lock_count": revoked.lock_count,
            }
        finally:
            if ffplay_proc is not None and ffplay_proc.poll() is None:
                try:
                    ffplay_proc.kill()
                    ffplay_proc.wait(timeout=5)
                except Exception:
                    pass
            if handle is not None and not handle.closed:
                try:
                    handle.close(timeout=10)
                except Exception:
                    pass
            try:
                if authorizer.snapshot(grant).lifecycle != "CLOSED":
                    authorizer.revoke(grant, reason="G5.2 cross-account ACL probe teardown")
            except Exception:
                pass

        t0 = time.perf_counter(); closure.verify()
        report["verify_after_worker_s"] = round(time.perf_counter() - t0, 3)
        report["permission_audit_after_worker"] = (
            protected_final := check_runtime_deployment_readonly_for_current_user(closure).to_dict())
        report["manual_audit_after_worker"] = (manual_final := _manual_audit(install))
        report["hashes_unchanged_after_worker"] = hashes == {
            "runtime-manifest.json": _sha(runtime / "runtime-manifest.json"),
            "avcodec-63.dll": _sha(runtime / "mlt-7.42.0" / "bin" / "avcodec-63.dll"),
        }

        checks = report["checks"]
        checks["ran_as_pcm_runner"] = cfg["runner_account"].lower() in report["whoami_user"].lower()
        checks["installed_mediastudio_under_deploy_root"] = Path(report["mediastudio_file"]).is_relative_to(install)
        checks["isolated_standalone_python"] = (
            Path(sys.executable).resolve() == (install / "python" / "python.exe").resolve()
            and report["sys_flags"]["isolated"] is True
            and report["sys_flags"]["dont_write_bytecode"] is True
            and report["sys_flags"]["safe_path"] is True
        )
        checks["owner_expected_closure_digest"] = (
            report["closure_manifest_sha256_before"] == cfg["expected_manifest_sha256"])
        checks["production_readonly_audit_before_authorize"] = protected.ok
        checks["manual_acl_audit_before_authorize"] = manual_before["all_write_denied"]
        checks["runner_writable_temp_and_out"] = (
            report["runner_writable_locations"]["runner_out"]["wrote_read_back_deleted"]
            and report["runner_writable_locations"]["runner_tmp"]["wrote_read_back_deleted"]
            and report["runner_writable_locations"]["temp_is_runner_tmp"])
        checks["authorize_allowed"] = decision.allowed is True
        checks["acquire_epoch_succeeded"] = permit is not None
        checks["all_post_verify_attempts_blocked"] = all(
            isinstance(item, dict) and item.get("blocked") is True
            and "restore_error" not in item for item in attempts.values())
        checks["closure_verified_after_attempts"] = True
        checks["hashes_unchanged_after_attempts"] = report["hashes_unchanged_after_attempts"]
        checks["production_readonly_audit_after_attempts"] = protected_after.get("ok") is True
        checks["manual_acl_audit_after_attempts"] = manual_after["all_write_denied"]
        checks["probe_permit_released_without_worker"] = report["probe_permit_released"]
        worker = report["real_worker"]
        checks["real_worker_started"] = worker.get("worker_started") is True
        checks["real_worker_used_standalone_python_I_B"] = bool(
            worker.get("worker_command")
            and Path(worker["worker_command"][0]).resolve() == (install / "python" / "python.exe").resolve()
            and "-I" in worker["worker_command"] and "-B" in worker["worker_command"])
        checks["real_worker_pcm_bytes_equal_source"] = worker.get("pcm_bytes_equal_source") is True
        checks["real_worker_completed"] = (
            worker.get("worker_state") == "completed" and worker.get("worker_outcome") == "completed")
        checks["real_worker_worker_cleanup_verified"] = worker.get("worker_cleanup_verified") is True
        checks["real_worker_permit_released"] = worker.get("permit_released") is True
        checks["real_worker_permit_active_before_release"] = worker.get("active_epochs_before_release") == 1
        checks["real_worker_lease_removed"] = worker.get("lease_removed_after_completion") is True
        checks["real_worker_handle_closed"] = worker.get("handle_closed") is True
        checks["ffplay_started_with_launch_bound_path"] = bool(
            worker.get("ffplay_command")
            and Path(worker["ffplay_command"][0]).resolve() == (install / "bin" / "ffplay.exe").resolve())
        checks["ffplay_exited_zero"] = worker.get("ffplay_returncode") == 0
        checks["lease_created_under_runner_tmp"] = worker.get("lease_parent_is_runner_tmp") is True
        checks["revoke_closed_grant"] = report.get("revoke_after_natural", {}).get("lifecycle") == "CLOSED"
        checks["production_readonly_audit_after_worker"] = protected_final.get("ok") is True
        checks["manual_acl_audit_after_worker"] = manual_final["all_write_denied"]
        checks["hashes_unchanged_after_worker"] = report["hashes_unchanged_after_worker"]
        report["all_checks_ok"] = all(value is True for value in checks.values())
    except BaseException as exc:
        report["failure"] = {
            "type": type(exc).__name__, "message": str(exc),
            "traceback": traceback.format_exc()[-8000:],
        }
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    Path(args.result).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        traceback.print_exc()
        raise SystemExit(2)
