#!/usr/bin/env python3
"""G5.3.9 boundary experiments E09 (ACL timing) and E11 (create-right precision)."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback


def attempt(fn):
    try:
        result = fn()
        return {"success": True, "result": None if result is None else str(result)}
    except BaseException as exc:
        return {"success": False, "type": type(exc).__name__, "message": str(exc),
                "errno": getattr(exc, "errno", None), "winerror": getattr(exc, "winerror", None)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--install-root", type=Path, required=True)
    parser.add_argument("--replica", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--e11-cases", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--artifact-manifest-sha256", required=True)
    parser.add_argument("--grant-signal", type=Path, required=True)
    parser.add_argument("--grant-ack", type=Path, required=True)
    parser.add_argument("--runner-sid", default="S-1-5-21-2768993284-2615026990-3935475725-1004")
    args = parser.parse_args()
    install = args.install_root.resolve(); replica = args.replica.resolve()
    data_root = args.data_root.resolve(); work_dir = args.work_dir.resolve()
    out_dir = args.result.resolve().parent; out_dir.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import probe_g53_2_real_runtime_scope as helpers
    import probe_g52_standalone_acl_child as acl_helper

    t0 = time.perf_counter(); events: list[dict] = []
    def event(name: str, **fields):
        events.append({"seq": len(events)+1, "utc": datetime.now(timezone.utc).isoformat(),
                       "monotonic_ms": round((time.perf_counter()-t0)*1000.0, 3),
                       "event": name, **fields})
    report: dict = {
        "schema": "mediastudio.g53.exp.E09_E11.v1",
        "experiment_ids": ["E09", "E11"], "gap_ids": ["G53-09", "G53-11"],
        "artifact_manifest_sha256": args.artifact_manifest_sha256,
        "environment": {"install_root": str(install), "replica": str(replica),
                        "data_root": str(data_root), "work_dir": str(work_dir),
                        "runner_account": os.environ.get("USERDOMAIN", "")+"\\"+os.environ.get("USERNAME", ""),
                        "probe_pid": os.getpid(),
                        "probe_token": helpers.process_integrity(os.getpid())},
        "real_root": {}, "e09": {}, "e10_runner_unc": {}, "e11": {}, "events": events,
        "checks": {}, "failure": None,
    }
    try:
        from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
        from mediastudio.engines.mlt.pcm_worker_launch import capture_standalone_runtime_closure
        from mediastudio.engines.mlt.pcm_runtime_identity import check_runtime_deployment_readonly_for_current_user
        from mediastudio.engines.mlt.pcm_runtime_permissions import (
            AccessState, DeploymentPermissionModel, DirectoryComponent, PARENT_CREATE_RIGHTS,
            ANCESTOR_SENSITIVE_RIGHTS, RightObservation, evaluate_runtime_deployment,
        )
        from mediastudio.playback.pcm_production import ProductionPCMPlayback
        if "pcm-runner" not in subprocess.run(["whoami.exe"], capture_output=True, text=True).stdout.lower():
            raise RuntimeError("G5.3.9 probe must run as pcm-runner")

        # ---------------- E09 real installed root negative controls ----------------
        real_closure = capture_standalone_runtime_closure(install)
        before = check_runtime_deployment_readonly_for_current_user(real_closure).to_dict()
        k32 = acl_helper._k32()
        attempts = {}
        for label, target, mask, flags in (
            ("install_root_write_dac", install, 0x40000, 0x02000000),
            ("install_root_delete", install, 0x10000, 0x02000000),
            ("install_root_delete_child", install, 0x40, 0x02000000),
            ("python_exe_write_dac", install/"python"/"python.exe", 0x40000, 0),
            ("ffprobe_delete", install/"bin"/"ffprobe.exe", 0x10000, 0),
        ):
            attempts[label] = {"path": str(target),
                               "allowed": bool(acl_helper._access_open(k32, target, mask, flags))}
        icacls_attempt = subprocess.run(
            ["icacls.exe", str(install), "/grant", f"*{args.runner_sid}:F"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        attempts["icacls_self_grant"] = {
            "returncode": icacls_attempt.returncode,
            "stdout_tail": icacls_attempt.stdout[-1000:], "stderr_tail": icacls_attempt.stderr[-1000:]}
        rename_target = install.with_name(install.name + "_g539_rename_attempt")
        rename_attempt = attempt(lambda: os.rename(install, rename_target))
        attempts["rename_install_root"] = rename_attempt
        rename_back = None
        if rename_attempt.get("success"):
            rename_back = attempt(lambda: os.rename(rename_target, install))
        after = check_runtime_deployment_readonly_for_current_user(real_closure).to_dict()
        verify_after = attempt(real_closure.verify)
        report["real_root"] = {
            "closure_manifest_sha256": real_closure.manifest_sha256,
            "audit_before": before, "audit_after": after,
            "attempts": attempts, "rename_back_if_succeeded": rename_back,
            "closure_verify_after_attempts": verify_after,
        }
        report["checks"]["e09_real_audit_ok_before_after"] = before.get("ok") is True and after.get("ok") is True
        report["checks"]["e09_real_runner_cannot_change_acl_or_rename"] = (
            all(not item.get("allowed") for key, item in attempts.items()
                if isinstance(item, dict) and "allowed" in item)
            and icacls_attempt.returncode != 0
            and rename_attempt.get("success") is False
            and verify_after.get("success") is True)
        event("e09_real_negative_attempts_done",
              icacls_rc=icacls_attempt.returncode, rename=rename_attempt)

        # ---------------- E10 runner UNC reachability ----------------
        drive = install.drive or "C:"
        unc_path = Path("\\\\localhost\\" + drive[0] + "$" + str(install)[len(drive):])
        report["e10_runner_unc"] = {"unc_path": str(unc_path)}
        try:
            unc_result = capture_standalone_runtime_closure(unc_path)
            report["e10_runner_unc"].update({"accepted": True, "manifest": unc_result.manifest_sha256})
        except Exception as exc:
            report["e10_runner_unc"].update({"accepted": False, "error_type": type(exc).__name__,
                                              "error": str(exc)})

        # ---------------- E09 replica: ACL change after authorize, before ticket verify ----------------
        replica_closure = capture_standalone_runtime_closure(replica)
        (data_root / "temp").mkdir(parents=True, exist_ok=True)
        project, wav = acl_helper._write_project_assets(data_root / "temp")
        authorizer = ProductionPCMAuthorizer(runtime_closure=replica_closure)
        decision = authorizer.authorize(project, base_dir=data_root / "temp")
        e09 = report["e09"]
        e09["replica_closure_manifest"] = replica_closure.manifest_sha256
        e09["authorize_allowed"] = bool(decision.allowed)
        e09["authorize_denial"] = getattr(getattr(decision, "denial", None), "to_dict", lambda: None)()
        if not decision.allowed:
            raise RuntimeError(f"replica authorization denied: {decision.denial}")
        event("e09_replica_authorized")
        signal = {"request": "grant_runner_modify", "stage": "after_authorize_before_ticket_verify",
                  "pid": os.getpid(), "utc": datetime.now(timezone.utc).isoformat(), "replica": str(replica)}
        args.grant_signal.write_text(json.dumps(signal), encoding="utf-8")
        event("e09_owner_grant_requested", signal=str(args.grant_signal))
        deadline = time.monotonic() + 150
        ack = None
        while time.monotonic() < deadline:
            if args.grant_ack.is_file():
                try:
                    ack = json.loads(args.grant_ack.read_text(encoding="utf-8"))
                    break
                except Exception:
                    pass
            time.sleep(0.03)
        e09["owner_grant_ack"] = ack
        if not ack or ack.get("ok") is not True or ack.get("returncode") not in (0, None):
            raise RuntimeError(f"E09 owner grant failed: {ack}")
        event("e09_owner_grant_acked", ack=ack)
        e09["audit_after_grant_before_ticket"] = check_runtime_deployment_readonly_for_current_user(
            replica_closure).to_dict()
        popen_calls = []
        original_popen = subprocess.Popen
        def recording_popen(*a, **k):
            cmd = a[0] if a else k.get("args")
            popen_calls.append([str(x) for x in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)])
            return original_popen(*a, **k)
        subprocess.Popen = recording_popen
        session = None
        try:
            session = ProductionPCMPlayback(authorizer, decision.grant, project, base_dir=data_root / "temp")
            request_result = None
            try:
                request_result = session.request_play(0)
                e09["request_play_returned"] = request_result
            except BaseException as exc:
                e09["request_play_exception"] = {
                    "type": type(exc).__name__, "message": str(exc),
                    "code": getattr(exc, "code", None),
                    "args": [str(item) for item in getattr(exc, "args", ())],
                }
            e09["popen_commands_after_grant"] = popen_calls
        finally:
            if session is not None:
                try:
                    e09["close_exception"] = None
                    session.close(timeout=10)
                except BaseException as exc:
                    e09["close_exception"] = repr(exc)
            try:
                e09["lifecycle_after"] = authorizer.snapshot(decision.grant).lifecycle
                if e09["lifecycle_after"] != "CLOSED":
                    authorizer.revoke(decision.grant, reason="G5.3.9 E09 teardown")
                    e09["lifecycle_after_revoke"] = authorizer.snapshot(decision.grant).lifecycle
            except BaseException as exc:
                e09["lifecycle_error"] = repr(exc)
            subprocess.Popen = original_popen
        e09["ticket_revalidation_detected"] = bool(
            e09.get("request_play_exception") and not e09.get("popen_commands_after_grant"))
        e09["verdict"] = "pass_detected" if e09["ticket_revalidation_detected"] else "gap_confirmed"
        e09["prior_gap_reference"] = (
            "G5.3.7 E02/E03 owner grant was issued after verify_current returned and "
            "Worker/ffplay subsequently loaded replacement content; no permission recheck occurred "
            "in that last verify_current->Popen window.")
        report["checks"]["e09_replica_acl_change_detected_at_ticket_verify"] = e09["ticket_revalidation_detected"]

        # ---------------- E11 ACL precision cases ----------------
        e11 = report["e11"] = {"cases": {}, "pure_model": {}}
        for case_name in ("add_file", "add_subdirectory"):
            parent = args.e11_cases / case_name
            case: dict = {"parent": str(parent)}
            case["create_file"] = attempt(lambda p=parent: (p / "g539_new_file.txt").write_text("x", encoding="utf-8"))
            case["create_directory"] = attempt(lambda p=parent: os.mkdir(p / "g539_new_dir"))
            case["rename_directory_child"] = attempt(
                lambda p=parent: os.rename(p / "victim_rename", p / "victim_renamed"))
            case["delete_directory_child"] = attempt(lambda p=parent: os.rmdir(p / "victim_delete"))
            e11["cases"][case_name] = case
            # Pure model cannot distinguish which create right a directory rename needs.
            parent_path = str(parent); target_path = str(parent / "victim_rename")
            model = DeploymentPermissionModel(
                closure_files=(), closure_dirs=(), execution_container_dirs=(),
                ancestor_directories=(
                    DirectoryComponent(path=parent_path, parent=None),
                    DirectoryComponent(path=target_path, parent=parent_path)))
            rights = set(ANCESTOR_SENSITIVE_RIGHTS) | set(PARENT_CREATE_RIGHTS)
            obs = {path: {right: RightObservation(AccessState.DENIED) for right in rights}
                   for path in (parent_path, target_path)}
            obs[parent_path]["delete_child"] = RightObservation(AccessState.ALLOWED)
            obs[parent_path]["add_file" if case_name == "add_file" else "add_subdirectory"] = \
                RightObservation(AccessState.ALLOWED)
            decision_model = evaluate_runtime_deployment(model, obs)
            e11["pure_model"][case_name] = {
                "ok": decision_model.ok,
                "violations": [v.to_dict() for v in decision_model.violations],
                "rename_replace_risks": [v.to_dict() for v in decision_model.rename_replace_risks],
            }
        report["e11"]["actual_outcomes"] = {
            name: {"create_file": c["create_file"]["success"],
                   "create_directory": c["create_directory"]["success"],
                   "rename_directory_child": c["rename_directory_child"]["success"],
                   "delete_directory_child": c["delete_directory_child"]["success"]}
            for name, c in e11["cases"].items()}
        report["checks"]["e11_add_file_only_cannot_create_dir_or_rename_dir"] = (
            not e11["actual_outcomes"]["add_file"]["create_directory"]
            and not e11["actual_outcomes"]["add_file"]["rename_directory_child"])
        report["checks"]["e11_add_subdirectory_can_create_dir_and_rename_dir"] = (
            e11["actual_outcomes"]["add_subdirectory"]["create_directory"]
            and e11["actual_outcomes"]["add_subdirectory"]["rename_directory_child"])
        report["checks"]["e11_pure_model_records_risk_for_both_create_rights"] = all(
            any(v.get("right") == "rename_or_replace" for v in e11["pure_model"][name]["rename_replace_risks"])
            for name in ("add_file", "add_subdirectory"))
        report["scope_gate_effect"] = "informational"
        report["verdict"] = "see_per_experiment"
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc),
                             "traceback": traceback.format_exc()[-8000:]}
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    args.result.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    return 0 if report.get("failure") is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
