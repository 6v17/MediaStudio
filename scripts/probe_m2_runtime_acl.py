#!/usr/bin/env python3
"""Probe OS-level runtime immutability on a disposable copy of the real runtime.

Never changes the repository .runtime contents or ACL.  A copied runtime tree
under .cache is denied write/delete rights for the current non-elevated user,
while still allowing read/execute.  The real MLT PCM Worker must run from it.
"""
from __future__ import annotations

from dataclasses import dataclass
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


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
OUT = ROOT / "docs" / "evidence" / "m2_runtime_acl_probe.json"
ORIGINAL_RUNTIME = ROOT / ".runtime"
MASK = 0x00010156  # WriteData|AppendData|WriteExtendedAttributes|WriteAttributes|Delete|DeleteChild


@dataclass
class AccessProbe:
    files: int = 0
    dirs: int = 0
    file_write_allowed: int = 0
    file_delete_allowed: int = 0
    dir_write_allowed: int = 0
    errors: int = 0

    def as_dict(self) -> dict[str, int]:
        return dict(self.__dict__)


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                              ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k.CreateFileW.restype = ctypes.c_void_p
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    k.CloseHandle.restype = ctypes.c_int
    return k


_K32 = _kernel32()
_INVALID = ctypes.c_void_p(-1).value


def _access_open(path: Path, desired: int, flags: int = 0x80) -> bool:
    handle = _K32.CreateFileW(str(path), desired, 0x7, None, 3, flags, None)
    if handle in (None, 0, _INVALID):
        return False
    _K32.CloseHandle(handle)
    return True


def _audit(runtime_copy: Path) -> AccessProbe:
    result = AccessProbe()
    for dirpath, dirnames, filenames in os.walk(runtime_copy):
        directory = Path(dirpath)
        result.dirs += 1
        # Desired: create a file / create a subdirectory / DELETE (all must be denied).
        if _access_open(directory, 0x2 | 0x4 | 0x10000, 0x02000000):
            result.dir_write_allowed += 1
        for name in filenames:
            path = directory / name
            result.files += 1
            if _access_open(path, 0x40000000):  # GENERIC_WRITE, compatible share, no write performed
                result.file_write_allowed += 1
            if _access_open(path, 0x10000):  # DELETE access, no delete performed
                result.file_delete_allowed += 1
    return result


def _ps(script: str, target: Path, user: str) -> None:
    env = os.environ.copy(); env["PROBE_ACL_TARGET"] = str(target); env["PROBE_ACL_USER"] = user
    done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, env=env, timeout=60)
    if done.returncode != 0:
        raise RuntimeError(f"ACL PowerShell failed rc={done.returncode}: {done.stdout[-800:]} {done.stderr[-800:]}")


def _apply_deny(install: Path, user: str) -> None:
    script = (
        "$ErrorActionPreference='Stop'; "
        "$m=[System.Security.AccessControl.FileSystemRights]0x00010156; "
        "$r=New-Object System.Security.AccessControl.FileSystemAccessRule($env:PROBE_ACL_USER,$m,"
        "[System.Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit',"
        "[System.Security.AccessControl.PropagationFlags]'None',"
        "[System.Security.AccessControl.AccessControlType]'Deny'); "
        "$a=Get-Acl -LiteralPath $env:PROBE_ACL_TARGET; $a.AddAccessRule($r); "
        "Set-Acl -LiteralPath $env:PROBE_ACL_TARGET -AclObject $a"
    )
    _ps(script, install, user)


def _remove_deny(install: Path, user: str) -> None:
    script = (
        "$ErrorActionPreference='Stop'; "
        "$a=Get-Acl -LiteralPath $env:PROBE_ACL_TARGET; "
        "$rules=@($a.Access | Where-Object { $_.AccessControlType -eq 'Deny' -and "
        "$_.IdentityReference.Value -eq $env:PROBE_ACL_USER }); "
        "foreach($r in $rules){ [void]$a.RemoveAccessRuleSpecific($r) }; "
        "Set-Acl -LiteralPath $env:PROBE_ACL_TARGET -AclObject $a"
    )
    _ps(script, install, user)


def _write_wav(path: Path) -> None:
    raw = (1000).to_bytes(2, "little", signed=True) * 2
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
        w.writeframes(raw * 48000)  # 1.0 s @ 30fps


def _project(wav: Path):
    from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
    fps = FrameRate(30, 1)
    asset = MediaAsset(id="asset_tone", name="tone", path=str(wav), duration_frames=30, frame_rate=fps,
                       width=0, height=0, has_audio=True, kind="audio")
    track = Track(id="track_tone", name="tone", kind=TrackKind.AUDIO,
                  clips=[Clip(id="clip_tone", asset_id=asset.id, timeline_start=0, source_in=0, source_out=30)])
    seq = Sequence(id="seq_acl", name="acl probe", frame_rate=fps, width=1280, height=720,
                   audio_sample_rate=48_000, tracks=[track])
    return Project(id="project_acl", name="acl probe", settings=ProjectSettings(frame_rate=fps),
                   media_assets=[asset], sequences=[seq], active_sequence_id=seq.id)


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b: break
            h.update(b)
    return h.hexdigest()


def main() -> int:
    from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
    from mediastudio.engines.mlt.pcm_runtime_identity import capture_runtime_closure
    from mediastudio.playback.pcm_production import ProductionPCMPlayback

    report: dict = {
        "schema": "mediastudio.m2.runtime-acl-probe.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "disposable copy; current non-elevated user with explicit deny ACE; real Worker",
        "source_runtime": str(ORIGINAL_RUNTIME), "acl_mask_hex": hex(MASK),
        "threat_model": "ordinary non-admin runtime account; does not protect against admin/owner changing ACL with WRITE_DAC",
        "checks": {}, "failure": None, "all_checks_ok": False,
    }
    work = Path(tempfile.mkdtemp(prefix="m2-runtime-acl-", dir=str(ROOT / ".cache")))
    install = work / "install"
    runtime_copy = install / "runtime"
    user = os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", "")
    acl_applied = False
    try:
        report["user"] = user
        report["work"] = str(work)
        shutil.copytree(ORIGINAL_RUNTIME, runtime_copy)
        report["copied_files"] = sum(1 for p in runtime_copy.rglob("*") if p.is_file())
        report["copied_bytes"] = sum(p.stat().st_size for p in runtime_copy.rglob("*") if p.is_file())
        # Pin ffprobe plus tiny synthetic Python/package roots; the MLT tree is the real copied runtime.
        ph = work / "python_home"; ph.mkdir(); (ph / "stdlib.py").write_text("x=1\n")
        pyexe = ph / "python.exe"; pyexe.write_bytes(b"fake python executable identity")
        site = work / "site-packages"; site.mkdir(); (site / "dependency.py").write_text("y=2\n")
        src = work / "worker_source"; src.mkdir(); (src / "worker.py").write_text("z=3\n")
        closure = capture_runtime_closure(runtime_root=runtime_copy, python_executable=pyexe,
                                          python_home=ph, site_packages=site, source_root=src,
                                          ffprobe_path=shutil.which("ffprobe"))
        report["closure_manifest_sha256_before"] = closure.manifest_sha256
        report["closure_roots"] = [r.label for r in closure.roots]
        _apply_deny(install, user); acl_applied = True
        report["permission_audit_after_acl_before_authorize"] = _audit(runtime_copy).as_dict()
        t0 = time.perf_counter(); closure.verify(); report["verify_before_authorize_s"] = round(time.perf_counter()-t0, 3)

        wav = work / "tone.wav"; _write_wav(wav); project = _project(wav)
        authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
        diag = {"PYTHONPATH": os.environ.get("PYTHONPATH"), "PYTHONHOME": os.environ.get("PYTHONHOME")}
        report["ambient_python_env"] = diag
        decision = authorizer.authorize(project, base_dir=work)
        report["authorization"] = {"allowed": decision.allowed,
                                   "denial": None if decision.denial is None else decision.denial.to_dict(),
                                   "lifecycle": None if decision.grant is None else authorizer.snapshot(decision.grant).lifecycle,
                                   "locks": None if decision.grant is None else authorizer.snapshot(decision.grant).lock_count}
        if not decision.allowed:
            raise RuntimeError(f"authorization denied: {decision.denial}")
        grant = decision.grant
        t0 = time.perf_counter(); permit = authorizer.acquire_epoch(grant); report["acquire_after_verify_s"] = round(time.perf_counter()-t0,3)

        # Attack attempts after closure verify/acquire, before Worker starts.
        manifest = runtime_copy / "runtime-manifest.json"
        avcodec = runtime_copy / "mlt-7.42.0" / "bin" / "avcodec-63.dll"
        module = runtime_copy / "mlt-7.42.0" / "modules" / "libmltavformat.dll"
        before_hashes = {str(p.relative_to(runtime_copy)): _sha(p) for p in (manifest, avcodec, module)}
        attacks: dict[str, object] = {}
        for name, op in (
            ("write_open_manifest", lambda: open(manifest, "r+b").close()),
            ("write_open_avcodec", lambda: open(avcodec, "r+b").close()),
            ("replace_avcodec", lambda: os.replace(work / "not-written.dll", avcodec)),
            ("delete_module", lambda: module.unlink()),
            ("rename_runtime", lambda: os.rename(runtime_copy, install / "runtime_moved")),
            ("rename_install", lambda: os.rename(install, work / "install_moved")),
            ("create_new_file", lambda: (install / "hijack.txt").write_text("x")),
        ):
            # os.replace source must exist to get access check on target; create disposable source.
            if name == "replace_avcodec":
                (work / "not-written.dll").write_bytes(b"replacement")
            try:
                op(); attacks[name] = "ALLOWED_BAD"
            except OSError as exc:
                attacks[name] = (f"BLOCKED: {type(exc).__name__} "
                                 f"winerror={getattr(exc, 'winerror', None)} errno={getattr(exc, 'errno', None)}")
        report["toctou_attempts_after_acquire_before_worker"] = attacks
        report["hashes_before_worker"] = before_hashes
        report["hashes_after_attempts_equal"] = before_hashes == {str(p.relative_to(runtime_copy)): _sha(p) for p in (manifest, avcodec, module)}
        t0 = time.perf_counter(); closure.verify(); report["verify_after_attempts_s"] = round(time.perf_counter()-t0,3)
        report["permission_audit_after_attempts"] = _audit(runtime_copy).as_dict()
        # This permit was acquired for the pre-Worker TOCTOU phase only. No
        # Worker was started with it; confirm that fact and return it before
        # the separate real playback session acquires its own permit.
        bridge = authorizer.authorization_for_stream_start(permit, project=project, base_dir=work)
        report["authorization_for_stream_start_after_attempts"] = type(bridge).__name__
        from mediastudio.engines.mlt.pcm_authorization import CleanupEvidence
        probe_cleanup = CleanupEvidence(
            permit_id=permit.permit_id, worker_started=False, worker_exited=True,
            worker_returncode=None, reader_exited=True, coordinator_exited=True,
            ffplay_started=False, ffplay_exited=True, pipe_closed=True,
            handle_closed=True, lease_cleanup_ok=True, cleanup_error=None,
        )
        probe_release = authorizer.release_permit(permit, probe_cleanup)
        report["probe_permit_released"] = probe_release.active_epochs == 0
        if probe_release.active_epochs != 0:
            raise RuntimeError("the no-Worker probe permit was not returned")

        # Start the real Worker using this pinned, read-only copied runtime.
        session = ProductionPCMPlayback(authorizer, grant, project, base_dir=work)
        report["real_worker"] = {}
        try:
            session.request_play(0)
            end = time.monotonic() + 20
            saw_playing = False
            while time.monotonic() < end:
                session.poll()
                ctl = session.controller.snapshot()
                if ctl["state"] == "playing": saw_playing = True
                if authorizer.snapshot(grant).active_epochs == 0 and saw_playing:
                    break
                time.sleep(0.01)
            snap = authorizer.snapshot(grant)
            records = session.snapshot()["epochs"]
            report["real_worker"] = {"saw_playing": saw_playing, "controller": session.controller.snapshot(),
                                     "active_epochs": snap.active_epochs, "activity": snap.activity,
                                     "lifecycle": snap.lifecycle, "lock_count": snap.lock_count,
                                     "epochs": records}
            if not saw_playing:
                raise RuntimeError(f"real Worker never got to playing: {session.snapshot()}")
            if snap.active_epochs != 0:
                raise RuntimeError(f"permit did not release after natural cleanup: {snap.to_dict()}")
            first_released = session._records[session.controller.token]["released"]
            report["real_worker"]["permit_released"] = bool(first_released)
            report["real_worker"]["terminal_kind"] = session._records[session.controller.token].get("terminal_kind")
            report["real_worker"]["worker_pid"] = getattr(session._records[session.controller.token].get("handle"), "worker_pid", None)
            report["real_worker"]["ffplay_pid"] = getattr(session._records[session.controller.token].get("ffplay_proc"), "pid", None)
            authorizer.revoke(grant, reason="acl probe complete")
        finally:
            try: session.close(timeout=5)
            except Exception: pass
            try: authorizer.revoke(grant, reason="acl probe teardown") if authorizer.snapshot(grant).lifecycle != "CLOSED" else None
            except Exception: pass

        t0 = time.perf_counter(); closure.verify(); report["verify_after_worker_s"] = round(time.perf_counter()-t0,3)
        report["permission_audit_after_worker"] = _audit(runtime_copy).as_dict()
        report["hashes_after_worker_equal"] = before_hashes == {str(p.relative_to(runtime_copy)): _sha(p) for p in (manifest, avcodec, module)}
        # Remove ACL; a normal write-open must work again on the disposable copy only.
        _remove_deny(install, user); acl_applied = False
        with open(avcodec, "r+b"):
            report["writable_again_after_acl_restore"] = True
        checks = report["checks"]
        checks["permission_audit_blocks_write_delete_all"] = (
            report["permission_audit_after_acl_before_authorize"]["file_write_allowed"] == 0 and
            report["permission_audit_after_acl_before_authorize"]["file_delete_allowed"] == 0 and
            report["permission_audit_after_acl_before_authorize"]["dir_write_allowed"] == 0 and
            report["permission_audit_after_acl_before_authorize"]["files"] > 0 and
            report["permission_audit_after_acl_before_authorize"]["dirs"] > 0)
        checks["all_attacks_blocked"] = all(str(v).startswith("BLOCKED") for v in attacks.values())
        checks["hashes_unchanged_after_attempts"] = report["hashes_after_attempts_equal"]
        checks["closure_valid_after_attempts"] = report.get("verify_after_attempts_s") is not None
        checks["real_worker_played"] = bool(report["real_worker"].get("saw_playing"))
        checks["permit_released_after_worker_cleanup"] = bool(report["real_worker"].get("permit_released"))
        checks["closure_valid_after_worker"] = report.get("verify_after_worker_s") is not None
        checks["hashes_unchanged_after_worker"] = report["hashes_after_worker_equal"]
        checks["permission_audit_still_blocks_after_worker"] = (
            report["permission_audit_after_worker"]["file_write_allowed"] == 0 and
            report["permission_audit_after_worker"]["file_delete_allowed"] == 0 and
            report["permission_audit_after_worker"]["dir_write_allowed"] == 0)
        report["all_checks_ok"] = all(checks.values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-6000:]}
    finally:
        if acl_applied:
            try:
                _remove_deny(install, user); report["acl_restored_for_cleanup"] = True
            except BaseException as exc:
                report["acl_restore_error"] = f"{type(exc).__name__}: {exc}"
        try:
            shutil.rmtree(work)
            report["temp_copy_removed"] = True
        except BaseException as exc:
            report["temp_cleanup_error"] = f"{type(exc).__name__}: {exc}"
        report["ended_utc"] = datetime.now(timezone.utc).isoformat()
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
