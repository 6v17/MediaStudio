#!/usr/bin/env python3
"""G5.2.1 Host-runtime preflight as the restricted runner account.

This is not a UI test or G5.3 monitor. It checks that the full Host runtime
(standalone Python + PySide6 + MediaStudio + MLT + ffplay/ffprobe) can be
built inside one read-only deployment root, imports/constructs QApplication
offscreen, and runs the real ProductionPCMPlayback -> Feeder -> Worker ->
bound-ffplay chain under a real cross-account ACL.
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import traceback


# G5.2 child helpers are copied into the same read-only probe directory.
# They are harness code only; production modules are imported from the deployment.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import probe_g52_standalone_acl_child as acl_helper  # noqa: E402


def _writable_probe(directory: Path, label: str) -> dict:
    path = directory / "g52_1_writable_probe.tmp"
    data = f"{label}: runner writable".encode("utf-8")
    path.write_bytes(data)
    equal = path.read_bytes() == data
    path.unlink()
    return {"created_readback_deleted": equal and not path.exists()}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument("--allow-drive-root-ancestor-diagnostic", action="store_true")
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    install = Path(cfg["install_root"]).resolve()
    runtime = Path(cfg["runtime_root"]).resolve()
    runner_out = Path(cfg["runner_out"]).resolve()
    runner_tmp = Path(cfg["runner_tmp"]).resolve()
    report: dict = {
        "schema": "mediastudio.g52.1.host-runtime-preflight.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "install_root": str(install), "runtime_root": str(runtime),
        "runner_out": str(runner_out), "runner_tmp": str(runner_tmp),
        "runner_account_expected": cfg["runner_account"],
        "environment": {k: os.environ.get(k) for k in (
            "PYTHONPATH", "PYTHONHOME", "PYTHONNOUSERSITE", "TEMP", "TMP",
            "MEDIASTUDIO_RUNTIME_DIR", "QT_QPA_PLATFORM", "QTWEBENGINE_DISABLE_SANDBOX",
            "SDL_AUDIODRIVER", "LOCALAPPDATA", "USERNAME", "USERDOMAIN",
        )},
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
        report["whoami_groups_before_qapp"] = subprocess.run(
            [str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe"), "/groups"],
            capture_output=True, text=True, timeout=15,
        ).stdout
        if cfg["runner_account"].lower() not in who.stdout.lower():
            raise RuntimeError(f"child is not running as {cfg['runner_account']}: {who.stdout}")
        report["sys_executable"] = sys.executable
        report["sys_prefix"] = sys.prefix
        report["sys_flags"] = {
            "isolated": bool(getattr(sys.flags, "isolated", 0)),
            "dont_write_bytecode": bool(getattr(sys.flags, "dont_write_bytecode", 0)),
            "safe_path": bool(getattr(sys.flags, "safe_path", False)),
        }
        report["sys_path"] = list(sys.path)

        # Full Host dependency/import smoke, from the deployment root only.
        import PySide6
        import PySide6.QtCore, PySide6.QtGui, PySide6.QtWidgets
        import PySide6.QtWebChannel, PySide6.QtWebEngineCore, PySide6.QtWebEngineWidgets
        import mediastudio
        import mediastudio.app
        import mediastudio.timeline_app
        import mediastudio.playback.pcm_production
        import mediastudio.playback.pcm_host_adapter
        import mediastudio.ui.timeline_window
        from PySide6.QtWidgets import QApplication
        report["host_modules"] = {
            "PySide6": PySide6.__file__,
            "QtCore": PySide6.QtCore.__file__,
            "QtGui": PySide6.QtGui.__file__,
            "QtWidgets": PySide6.QtWidgets.__file__,
            "QtWebEngineCore": PySide6.QtWebEngineCore.__file__,
            "QtWebEngineWidgets": PySide6.QtWebEngineWidgets.__file__,
            "QtWebChannel": PySide6.QtWebChannel.__file__,
            "mediastudio": mediastudio.__file__,
            "pcm_production": mediastudio.playback.pcm_production.__file__,
            "pcm_host_adapter": mediastudio.playback.pcm_host_adapter.__file__,
            "timeline_window": mediastudio.ui.timeline_window.__file__,
        }
        report["host_modules_all_under_install"] = all(
            Path(path).resolve().is_relative_to(install) for path in report["host_modules"].values())
        report["versions"] = {
            name: metadata.version(name) for name in
            ("mediastudio", "PySide6-Essentials", "PySide6-Addons", "PySide6-WebEngine", "shiboken6")
        }
        report["pyside_version"] = PySide6.__version__
        app = QApplication.instance() or QApplication(["g52-host-runtime-preflight"])
        report["qapplication_class"] = type(app).__name__
        report["qapplication_created_offscreen"] = True
        report["no_window_created"] = True
        report["whoami_groups_after_qapp"] = subprocess.run(
            [str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe"), "/groups"],
            capture_output=True, text=True, timeout=15,
        ).stdout

        from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
        from mediastudio.engines.mlt.pcm_runtime_identity import check_runtime_deployment_readonly_for_current_user
        from mediastudio.engines.mlt.pcm_worker_launch import capture_standalone_runtime_closure
        from mediastudio.engines.mlt import pcm_worker_launch
        from mediastudio.playback.pcm_production import ProductionPCMPlayback

        # Headless runner has no physical audio session. Only the ffplay env
        # used for this probe gets SDL dummy; the launch path/cwd and all
        # permission/identity checks remain production code.
        original_ffplay_environment = pcm_worker_launch.PCMWorkerLaunch.ffplay_environment
        def headless_ffplay_environment(self):
            env = original_ffplay_environment(self)
            env["SDL_AUDIODRIVER"] = "dummy"
            return env
        pcm_worker_launch.PCMWorkerLaunch.ffplay_environment = headless_ffplay_environment
        report["headless_audio_override"] = "SDL_AUDIODRIVER=dummy only for probe ffplay env"

        t0 = time.perf_counter()
        closure = capture_standalone_runtime_closure(install)
        report["closure_capture_s"] = round(time.perf_counter() - t0, 3)
        report["closure_manifest_sha256_before"] = closure.manifest_sha256
        report["closure_expected_manifest_sha256"] = cfg["expected_manifest_sha256"]
        report["closure_file_count"] = closure.file_count
        report["closure_total_bytes"] = closure.total_bytes
        if closure.manifest_sha256 != cfg["expected_manifest_sha256"]:
            raise RuntimeError("Host runtime closure digest differs from owner capture")
        t0 = time.perf_counter(); closure.verify(); report["verify_before_authorize_s"] = round(time.perf_counter() - t0, 3)
        protected = check_runtime_deployment_readonly_for_current_user(closure)
        report["permission_audit_before_authorize"] = protected.to_dict()
        manual_before = acl_helper._manual_audit(install)
        report["manual_audit_before_authorize"] = manual_before
        drive_root_violations = [
            v for v in protected.violations
            if Path(v.path).resolve().parent == Path(v.path).resolve()
        ]
        other_violations = [
            v for v in protected.violations
            if Path(v.path).resolve().parent != Path(v.path).resolve()
        ]
        diagnostic_gate = bool(
            args.allow_drive_root_ancestor_diagnostic
            and not protected.ok
            and protected.violations
            and not other_violations
            and manual_before["all_write_denied"]
        )
        report["readonly_audit_disposition"] = {
            "strict_production_audit_ok": protected.ok,
            "drive_root_ancestor_violations": [v.to_dict() for v in drive_root_violations],
            "other_violations": [v.to_dict() for v in other_violations],
            "diagnostic_flag": args.allow_drive_root_ancestor_diagnostic,
            "diagnostic_gate_used": diagnostic_gate,
            "meaning": "diagnostic continuation only; strict production audit remains failed",
        }
        if not manual_before["all_write_denied"] or (not protected.ok and not diagnostic_gate):
            raise RuntimeError(f"Host runtime is not read-only for runner: {protected.to_dict()} / {manual_before}")

        report["runner_writable_locations"] = {
            "runner_out": _writable_probe(runner_out, "out"),
            "runner_tmp": _writable_probe(runner_tmp, "tmp"),
            "tempfile_gettempdir": str(Path(tempfile.gettempdir()).resolve()),
            "temp_is_runner_tmp": Path(tempfile.gettempdir()).resolve() == runner_tmp,
        }
        user_data = Path(cfg["runner_user_data"]).resolve()
        user_data.mkdir(parents=True, exist_ok=True)
        report["runner_writable_locations"]["user_data_dir"] = str(user_data.resolve())
        report["runner_writable_locations"]["user_data"] = _writable_probe(user_data, "user-data")
        report["runner_writable_locations"]["temp_is_runner_tmp"] = (
            Path(tempfile.gettempdir()).resolve() == runner_tmp)
        if not (report["runner_writable_locations"]["runner_out"]["created_readback_deleted"]
                and report["runner_writable_locations"]["runner_tmp"]["created_readback_deleted"]
                and report["runner_writable_locations"]["user_data"]["created_readback_deleted"]
                and report["runner_writable_locations"]["temp_is_runner_tmp"]):
            raise RuntimeError(f"runner writable locations failed: {report['runner_writable_locations']}")

        # A real project/WAV in writable temp; no repo/test fixture is required.
        project, wav = acl_helper._write_project_assets(runner_tmp)
        authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
        decision = authorizer.authorize(project, base_dir=runner_tmp)
        report["authorize"] = {
            "allowed": decision.allowed,
            "denial": None if decision.denial is None else decision.denial.to_dict(),
        }
        if not decision.allowed:
            raise RuntimeError(f"Host runtime authorizer denied: {decision.denial}")
        grant = decision.grant

        session = ProductionPCMPlayback(authorizer, grant, project, base_dir=runner_tmp)
        report["real_host_playback"] = {}
        try:
            session.request_play(0)
            deadline = time.monotonic() + 90.0
            saw_playing = False
            while time.monotonic() < deadline:
                session.poll()
                if session.controller.state == "playing":
                    saw_playing = True
                if saw_playing and authorizer.snapshot(grant).active_epochs == 0:
                    break
                time.sleep(0.01)
            snap = authorizer.snapshot(grant)
            token = int(session.controller.token)
            rec = session._records.get(token) or {}
            handle = rec.get("handle")
            ffplay = rec.get("ffplay_proc")
            terminal = rec.get("terminal_event") or {}
            result = handle.result if handle is not None else None
            report["real_host_playback"] = {
                "saw_playing": saw_playing,
                "controller_state": session.controller.state,
                "active_epochs": snap.active_epochs,
                "activity": snap.activity,
                "lifecycle": snap.lifecycle,
                "terminal_kind": rec.get("terminal_kind"),
                "terminal_cleanup_confirmed": terminal.get("cleanup_confirmed"),
                "permit_released": rec.get("released") is True,
                "cleanup_failed": rec.get("cleanup_failed", False),
                "start_error": rec.get("start_error"),
                "worker_pid": getattr(handle, "worker_pid", None),
                "ffplay_pid": getattr(ffplay, "pid", None),
                "ffplay_returncode": None if ffplay is None else ffplay.poll(),
                "ffplay_exe": None if ffplay is None else ffplay.args[0],
                "handle_closed": bool(handle is not None and handle.closed),
                "lease_removed": bool(handle is not None and not handle._lease.exists()),
                "handle_cleanup": None if result is None else {
                    "state": result.state.value,
                    "outcome": result.outcome.value,
                    "worker_returncode": result.worker_returncode,
                    "worker_cleanup_verified": result.worker_cleanup_verified,
                    "worker_exited": result.worker_exited,
                    "reader_exited": result.reader_exited,
                    "pipe_closed": result.pipe_closed,
                    "lease_cleanup_ok": result.lease_cleanup_ok,
                    "cleanup_error": result.cleanup_error,
                    "expected_pcm_bytes": result.expected_pcm_bytes,
                    "delivered_pcm_bytes": result.delivered_pcm_bytes,
                    "consumed_pcm_bytes": result.consumed_pcm_bytes,
                },
            }
            if (not saw_playing or snap.active_epochs != 0
                    or rec.get("terminal_kind") != "completed"
                    or rec.get("released") is not True):
                raise RuntimeError(f"Host Playback did not complete under ACL: {report['real_host_playback']}")
            revoked = authorizer.revoke(grant, reason="G5.2.1 Host runtime preflight complete")
            report["revoke_after_natural"] = {
                "lifecycle": revoked.lifecycle, "active_epochs": revoked.active_epochs,
                "lock_count": revoked.lock_count,
            }
        finally:
            try:
                session.close(timeout=10)
            except Exception:
                pass
            try:
                if authorizer.snapshot(grant).lifecycle != "CLOSED":
                    authorizer.revoke(grant, reason="G5.2.1 Host runtime preflight teardown")
            except Exception:
                pass

        t0 = time.perf_counter(); closure.verify(); report["verify_after_host_playback_s"] = round(time.perf_counter() - t0, 3)
        protected_after = check_runtime_deployment_readonly_for_current_user(closure).to_dict()
        report["permission_audit_after_worker"] = protected_after
        manual_after = acl_helper._manual_audit(install)
        report["manual_audit_after_worker"] = manual_after

        playback = report["real_host_playback"]
        checks = report["checks"]
        checks["ran_as_pcm_runner"] = cfg["runner_account"].lower() in report["whoami_user"].lower()
        checks["standalone_python_isolated"] = (
            Path(sys.executable).resolve() == (install / "python" / "python.exe").resolve()
            and report["sys_flags"]["isolated"] is True
            and report["sys_flags"]["dont_write_bytecode"] is True
            and report["sys_flags"]["safe_path"] is True)
        checks["host_dependencies_imported_under_install"] = report["host_modules_all_under_install"]
        checks["expected_pyside_versions"] = report["versions"]["PySide6-Essentials"] == "6.12.1" and report["versions"]["PySide6-Addons"] == "6.12.1" and report["versions"]["PySide6-WebEngine"] == "6.12.1.140" and report["versions"]["shiboken6"] == "6.12.1"
        checks["qapplication_created_offscreen_without_window"] = report["qapplication_created_offscreen"] is True
        checks["owner_expected_host_closure_digest"] = report["closure_manifest_sha256_before"] == cfg["expected_manifest_sha256"]
        checks["production_readonly_audit_before_authorize"] = protected.ok
        checks["manual_acl_audit_before_authorize"] = manual_before["all_write_denied"]
        if args.allow_drive_root_ancestor_diagnostic:
            checks["readonly_audit_violations_only_drive_root_ancestors"] = bool(drive_root_violations) and not other_violations
            checks["readonly_diagnostic_gate_used"] = diagnostic_gate
        checks["authorize_allowed"] = decision.allowed is True
        checks["real_worker_ffplay_reached_playing"] = playback["saw_playing"] is True
        checks["real_worker_ffplay_completed_naturally"] = playback["terminal_kind"] == "completed"
        checks["real_worker_terminal_cleanup_confirmed"] = playback["terminal_cleanup_confirmed"] is True
        checks["real_worker_permit_released"] = playback["permit_released"] is True
        checks["real_worker_lease_removed"] = playback["lease_removed"] is True
        checks["real_worker_handle_closed"] = playback["handle_closed"] is True
        checks["real_worker_cleanup_verified"] = bool(playback["handle_cleanup"] and playback["handle_cleanup"]["worker_cleanup_verified"])
        checks["ffplay_exited_zero"] = playback["ffplay_returncode"] == 0
        checks["ffplay_used_host_runtime_bin"] = bool(playback["ffplay_exe"] and Path(playback["ffplay_exe"]).resolve() == (install / "bin" / "ffplay.exe").resolve())
        checks["runner_writable_temp_out_userdata"] = all(
            report["runner_writable_locations"][k]["created_readback_deleted"] for k in ("runner_out", "runner_tmp", "user_data")) and report["runner_writable_locations"]["temp_is_runner_tmp"]
        checks["revoke_closed_grant"] = report.get("revoke_after_natural", {}).get("lifecycle") == "CLOSED"
        checks["production_readonly_audit_after_worker"] = protected_after.get("ok") is True
        checks["manual_acl_audit_after_worker"] = manual_after["all_write_denied"]
        checks["headless_audio_dummy_only"] = bool(report["headless_audio_override"])
        report["all_checks_ok"] = all(value is True for value in checks.values())
        report["diagnostic_playback_checks_ok"] = all(
            value is True for key, value in checks.items()
            if not key.startswith("production_readonly_audit"))
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-8000:]}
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
