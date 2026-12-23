#!/usr/bin/env python3
"""Run inside the install-owned read-only tree as the restricted runner account."""
from __future__ import annotations

from datetime import datetime, timezone
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import traceback
import wave


def _k32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                              ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k.CreateFileW.restype = ctypes.c_void_p
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    k.CloseHandle.restype = ctypes.c_int
    return k


def _flatten(x):
    if isinstance(x, dict):
        for v in x.values():
            yield from _flatten(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _flatten(v)
    else:
        yield x


def main() -> int:
    cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    report_path = Path(sys.argv[2])
    install = Path(cfg["install_root"])
    runtime = Path(cfg["runtime_root"])
    runner_out = Path(cfg["runner_out"])
    runner_tmp = Path(cfg["runner_tmp"])

    # Environment for this restricted account; no inherited liuwe temp/PYTHONPATH.
    os.environ["PATH"] = str(install / "bin") + os.pathsep + os.environ.get("PATH", "")
    os.environ["TEMP"] = str(runner_tmp)
    os.environ["TMP"] = str(runner_tmp)
    os.environ.pop("PYTHONPATH", None)
    os.environ.pop("PYTHONHOME", None)
    os.environ["PYTHONNOUSERSITE"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["PYTHONUTF8"] = "1"
    os.environ["MEDIASTUDIO_RUNTIME_DIR"] = str(runtime)
    os.environ["SDL_AUDIODRIVER"] = "dummy"

    report: dict = {
        "schema": "mediastudio.m2.runtime-cross-account-child.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "install_root": str(install), "runtime_root": str(runtime),
        "runner_out": str(runner_out), "runner_tmp": str(runner_tmp),
        "environment": {"SDL_AUDIODRIVER": os.environ.get("SDL_AUDIODRIVER"),
                        "PATH": os.environ.get("PATH"),
                        "PYTHONPATH_present": "PYTHONPATH" in os.environ},
        "checks": {}, "failure": None, "all_checks_ok": False,
    }
    try:
        who = subprocess.run(["whoami", "/user"], capture_output=True, text=True, timeout=10)
        report["whoami_user"] = who.stdout.strip()
        if cfg["runner_account"].lower() not in who.stdout.lower():
            raise RuntimeError(f"child is not running as {cfg['runner_account']}: {who.stdout}")
        from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
        from mediastudio.engines.mlt.pcm_runtime_identity import capture_runtime_closure
        from mediastudio.playback.pcm_production import ProductionPCMPlayback

        K32 = _k32(); INVALID = ctypes.c_void_p(-1).value
        def access_open(path: Path, desired: int, flags: int = 0x80) -> bool:
            h = K32.CreateFileW(str(path), desired, 0x7, None, 3, flags, None)
            if h in (None, 0, INVALID):
                return False
            K32.CloseHandle(h)
            return True

        def audit(install_root: Path, skip_dirs: set[str]):
            result = {"files": 0, "dirs": 0, "file_write": 0, "file_delete": 0,
                      "file_write_dac": 0, "dir_create_delete": 0, "dir_write_dac": 0,
                      "samples_allowed": []}
            # Requested specific rights (no modifying call is performed):
            # WRITE_DATA|APPEND|WRITE_EA|WRITE_ATTRIBUTES; DELETE; WRITE_DAC.
            for dirpath, dirnames, filenames in os.walk(install_root):
                cur = Path(dirpath)
                if cur == install_root:
                    dirnames[:] = [d for d in dirnames if d not in skip_dirs]
                result["dirs"] += 1
                if access_open(cur, 0x2 | 0x4 | 0x10000 | 0x40 | 0x40000, 0x02000000):
                    result["dir_create_delete"] += 1
                    if len(result["samples_allowed"]) < 5: result["samples_allowed"].append(str(cur))
                if access_open(cur, 0x40000, 0x02000000):
                    result["dir_write_dac"] += 1
                for name in filenames:
                    p = cur / name; result["files"] += 1
                    if access_open(p, 0x2 | 0x4 | 0x10 | 0x100):
                        result["file_write"] += 1
                        if len(result["samples_allowed"]) < 5: result["samples_allowed"].append(str(p))
                    if access_open(p, 0x10000): result["file_delete"] += 1
                    if access_open(p, 0x40000): result["file_write_dac"] += 1
            result["all_write_denied"] = (
                result["files"] > 0 and result["dirs"] > 0 and result["file_write"] == 0
                and result["file_delete"] == 0 and result["file_write_dac"] == 0
                and result["dir_create_delete"] == 0 and result["dir_write_dac"] == 0)
            return result

        protected = audit(install, {"runner_out", "runner_tmp"})
        report["permission_audit_before_authorize"] = protected
        if not protected["all_write_denied"]:
            raise RuntimeError(f"install tree is not read-only for runner: {protected}")
        t0 = time.perf_counter()
        closure = capture_runtime_closure(
            runtime_root=runtime, python_executable=Path(sys.executable),
            python_home=Path(sys.executable).resolve().parent,
            site_packages=Path(sys.executable).resolve().parent / "Lib" / "site-packages",
            source_root=install / "src", ffprobe_path=install / "bin" / "ffprobe.exe",
        )
        report["closure_capture_s"] = round(time.perf_counter()-t0, 3)
        report["closure_manifest_sha256_before"] = closure.manifest_sha256
        report["closure_file_count"] = closure.file_count
        report["closure_total_bytes"] = closure.total_bytes
        t0 = time.perf_counter(); closure.verify(); report["verify_before_authorize_s"] = round(time.perf_counter()-t0,3)
        report["readable_manifest_bytes"] = len((runtime/"runtime-manifest.json").read_bytes())

        # Create a tiny real project/WAV in the runner-writable temp directory.
        wav = runner_tmp / "tone.wav"
        raw = (1000).to_bytes(2, "little", signed=True) * 2
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(raw * 48000)
        from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
        fps = FrameRate(30,1)
        asset = MediaAsset(id="asset_tone", name="tone", path=str(wav), duration_frames=30, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")
        track = Track(id="track_tone", name="tone", kind=TrackKind.AUDIO, clips=[Clip(id="clip_tone", asset_id="asset_tone", timeline_start=0, source_in=0, source_out=30)])
        seq = Sequence(id="seq_cross", name="cross account probe", frame_rate=fps, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
        project = Project(id="project_cross", name="cross account probe", settings=ProjectSettings(frame_rate=fps), media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)
        authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
        decision = authorizer.authorize(project, base_dir=runner_tmp)
        report["authorize"] = {"allowed": decision.allowed, "denial": None if decision.denial is None else decision.denial.to_dict()}
        if not decision.allowed:
            raise RuntimeError(f"authorization denied: {decision.denial}")
        grant = decision.grant
        t0 = time.perf_counter(); permit = authorizer.acquire_epoch(grant); report["acquire_verify_s"] = round(time.perf_counter()-t0,3)

        # Post-verify attacks, as the non-owner runner account.
        manifest = runtime / "runtime-manifest.json"
        avcodec = runtime / "mlt-7.42.0" / "bin" / "avcodec-63.dll"
        module = runtime / "mlt-7.42.0" / "modules" / "libmltavformat.dll"
        def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()
        before = {str(p.relative_to(runtime)): sha(p) for p in (manifest, avcodec, module)}
        attempts = {}
        for name, op in (
            ("write_manifest", lambda: open(manifest,"r+b").close()),
            ("write_avcodec", lambda: open(avcodec,"r+b").close()),
            ("replace_avcodec", lambda: os.replace(runner_tmp/"replacement.dll",avcodec)),
            ("delete_module", lambda: module.unlink()),
            ("rename_runtime", lambda: os.rename(runtime, install/"runtime_moved")),
            ("create_new_file", lambda: (install/"hijack.txt").write_text("x")),
            ("modify_acl", lambda: subprocess.run(
                ["icacls.exe", str(install), "/grant", f"{cfg['runner_account']}:F"],
                capture_output=True, text=True, timeout=20)),
        ):
            if name == "replace_avcodec":
                (runner_tmp/"replacement.dll").write_bytes(b"replacement")
            try:
                if name == "modify_acl":
                    r = op()
                    if r.returncode == 0: attempts[name] = "ALLOWED_BAD"
                    else: attempts[name] = f"BLOCKED rc={r.returncode} {(r.stdout+r.stderr).strip()[:200]}"
                else:
                    op(); attempts[name] = "ALLOWED_BAD"
            except OSError as e:
                attempts[name] = f"BLOCKED {type(e).__name__} winerror={getattr(e,'winerror',None)} errno={getattr(e,'errno',None)}"
        report["post_verify_attempts"] = attempts
        report["hashes_unchanged_after_attempts"] = before == {str(p.relative_to(runtime)): sha(p) for p in (manifest,avcodec,module)}
        t0 = time.perf_counter(); closure.verify(); report["verify_after_attempts_s"] = round(time.perf_counter()-t0,3)
        report["permission_audit_after_attempts"] = audit(install, {"runner_out","runner_tmp"})

        # Return this worker-less probe permit before opening the real playback epoch.
        from mediastudio.engines.mlt.pcm_authorization import CleanupEvidence
        pe = CleanupEvidence(permit_id=permit.permit_id, worker_started=False, worker_exited=True,
                             worker_returncode=None, reader_exited=True, coordinator_exited=True,
                             ffplay_started=False, ffplay_exited=True, pipe_closed=True,
                             handle_closed=True, lease_cleanup_ok=True, cleanup_error=None)
        r = authorizer.release_permit(permit, pe)
        report["probe_permit_released"] = r.active_epochs == 0

        session = ProductionPCMPlayback(authorizer, grant, project, base_dir=runner_tmp)
        report["real_worker"] = {}
        try:
            session.request_play(0)
            end = time.monotonic() + 30
            saw_playing = False
            while time.monotonic() < end:
                session.poll()
                if session.controller.state == "playing": saw_playing = True
                if saw_playing and authorizer.snapshot(grant).active_epochs == 0: break
                time.sleep(0.01)
            snap = authorizer.snapshot(grant)
            report["real_worker"] = {"saw_playing": saw_playing, "controller": session.controller.snapshot(),
                "active_epochs": snap.active_epochs, "activity": snap.activity, "lifecycle": snap.lifecycle,
                "epochs": session.snapshot()["epochs"]}
            if not saw_playing or snap.active_epochs != 0:
                raise RuntimeError(f"real Worker did not complete/release: {report['real_worker']}")
            tok = session.controller.token; rec = session._records[tok]
            report["real_worker"].update({
                "terminal_kind": rec.get("terminal_kind"),
                "permit_released": rec.get("released") is True,
                "worker_pid": getattr(rec.get("handle"), "worker_pid", None),
                "ffplay_pid": getattr(rec.get("ffplay_proc"), "pid", None),
                "cleanup_failed": rec.get("cleanup_failed", False),
            })
            report["revoke_after_natural"] = authorizer.revoke(grant, reason="cross account probe complete").to_dict()
        finally:
            try: session.close(timeout=5)
            except Exception: pass
            try: authorizer.revoke(grant, reason="cross account probe teardown")
            except Exception: pass

        t0 = time.perf_counter(); closure.verify(); report["verify_after_worker_s"] = round(time.perf_counter()-t0,3)
        report["permission_audit_after_worker"] = audit(install, {"runner_out","runner_tmp"})
        report["hashes_unchanged_after_worker"] = before == {str(p.relative_to(runtime)): sha(p) for p in (manifest,avcodec,module)}
        chk = report["checks"]
        chk["ran_as_pcm_runner"] = cfg["runner_account"].lower() in report["whoami_user"].lower()
        chk["readonly_audit_before_authorize"] = protected["all_write_denied"]
        chk["all_attempts_blocked"] = all(str(v).startswith("BLOCKED") for v in attempts.values())
        chk["hashes_unchanged_after_attempts"] = report["hashes_unchanged_after_attempts"]
        chk["readonly_audit_after_attempts"] = report["permission_audit_after_attempts"]["all_write_denied"]
        chk["real_worker_played_naturally"] = report["real_worker"].get("saw_playing") is True and report["real_worker"].get("terminal_kind") == "completed"
        chk["permit_released_only_after_cleanup"] = report["real_worker"].get("permit_released") is True and report["real_worker"].get("active_epochs") == 0
        chk["readonly_audit_after_worker"] = report["permission_audit_after_worker"]["all_write_denied"]
        chk["hashes_unchanged_after_worker"] = report["hashes_unchanged_after_worker"]
        report["all_checks_ok"] = all(chk.values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-6000:]}
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        traceback.print_exc()
        raise SystemExit(2)
