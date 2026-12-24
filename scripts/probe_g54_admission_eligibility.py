#!/usr/bin/env python3
"""G5.4 real Windows positive/negative verification for admission eligibility."""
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--install-root", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--artifact-manifest-sha256", required=True)
    args = parser.parse_args()
    install = args.install_root.resolve()
    data_root = args.data_root.resolve()
    work_dir = args.work_dir.resolve()
    out_dir = args.result.resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import probe_g52_standalone_acl_child as acl_helper
    from mediastudio.engines.mlt import pcm_runtime_eligibility as eligibility
    from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
    from mediastudio.engines.mlt.pcm_worker_launch import (
        PCMWorkerLaunchError, capture_standalone_runtime_closure,
    )

    report: dict = {
        "schema": "mediastudio.g54.admission-eligibility-real-verification.v1",
        "artifact_manifest_sha256": args.artifact_manifest_sha256,
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "install_root": str(install), "data_root": str(data_root),
            "work_dir": str(work_dir), "probe_pid": os.getpid(),
            "runner_account": os.environ.get("USERDOMAIN", "")+"\\"+os.environ.get("USERNAME", ""),
        },
        "checks": {}, "failure": None,
    }
    try:
        who = subprocess.run(["whoami.exe"], capture_output=True, text=True).stdout.strip()
        report["environment"]["whoami"] = who
        # process_integrity imported lazily from the existing harness helper
        import probe_g53_2_real_runtime_scope as helpers
        report["environment"]["probe_token"] = helpers.process_integrity(os.getpid())
        if "pcm-runner" not in who.lower() or report["environment"]["probe_token"].get("integrity_sid") != "S-1-16-8192":
            raise RuntimeError("G5.4 probe must run as Medium pcm-runner")
        decision = eligibility.assess_deployment_eligibility(install)
        report["real_root_eligibility"] = {
            "ok": decision.ok, "code": decision.code, "message": decision.message,
            "path": decision.path, "checked_components": decision.checked_components,
            "checked_entries": decision.checked_entries,
            "ancestor_final_path_fallback": list(decision.ancestor_final_path_fallback),
            "volume": None if decision.volume is None else decision.volume.__dict__,
        }
        report["checks"]["real_root_volume_path_eligible"] = decision.ok is True
        started = time.perf_counter()
        closure = capture_standalone_runtime_closure(install)
        report["real_root_capture"] = {
            "accepted": True, "manifest_sha256": closure.manifest_sha256,
            "file_count": closure.file_count, "total_bytes": closure.total_bytes,
            "deployment_root": closure.deployment_root,
            "deployment_root_matches_input": os.path.normcase(closure.deployment_root) == os.path.normcase(str(install)),
            "elapsed_s": round(time.perf_counter()-started, 3),
        }
        report["checks"]["real_root_capture_accepts_original_lexical_root"] = (
            closure.deployment_root and os.path.normcase(closure.deployment_root) == os.path.normcase(str(install)))
        # The formal Authorizer entry must pass the same gate on the real install.
        (data_root / "temp").mkdir(parents=True, exist_ok=True)
        project, _wav = acl_helper._write_project_assets(data_root / "temp")
        authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
        auth = authorizer.authorize(project, base_dir=data_root / "temp")
        report["authorize"] = {
            "allowed": bool(auth.allowed),
            "denial": getattr(getattr(auth, "denial", None), "to_dict", lambda: None)(),
        }
        report["checks"]["real_root_authorizer_allowed"] = bool(auth.allowed)
        if auth.allowed:
            try:
                authorizer.revoke(auth.grant, reason="G5.4 eligibility verification")
            except Exception:
                pass
        # Stable negative: UNC path rejected before capture/hashing.
        unc = "\\\\localhost\\" + (install.drive or "C:")[0] + "$" + str(install)[len(install.drive or "C:"):]
        unc_decision = eligibility.assess_deployment_eligibility(unc)
        report["unc_negative"] = {
            "input": unc, "ok": unc_decision.ok, "code": unc_decision.code,
            "message": unc_decision.message,
        }
        try:
            capture_standalone_runtime_closure(unc)
            report["unc_negative"]["capture_rejected"] = False
        except PCMWorkerLaunchError as exc:
            report["unc_negative"]["capture_rejected"] = True
            report["unc_negative"]["capture_code"] = exc.code
        except Exception as exc:
            report["unc_negative"]["capture_rejected"] = True
            report["unc_negative"]["capture_other_error"] = type(exc).__name__
        report["checks"]["unc_rejected_with_stable_volume_code"] = (
            unc_decision.ok is False
            and unc_decision.code == eligibility.RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED
            and report["unc_negative"].get("capture_code") == eligibility.RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED)
        # Stable negative: runner-created root junction must be rejected by path gate.
        sandbox = work_dir / "junction_sandbox"
        sandbox.mkdir(parents=True, exist_ok=True)
        junction = sandbox / "root_link"
        subprocess.run(["cmd.exe", "/c", "rmdir", str(junction)], capture_output=True, text=True)
        made = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(junction), str(install)],
                              capture_output=True, text=True)
        try:
            if made.returncode != 0:
                report["root_junction_negative"] = {"junction_created": False,
                                                    "stderr": made.stderr[-500:]}
            else:
                jd = eligibility.assess_deployment_eligibility(junction)
                jr = {"junction_created": True, "ok": jd.ok, "code": jd.code,
                      "message": jd.message, "fallback": list(jd.ancestor_final_path_fallback)}
                try:
                    capture_standalone_runtime_closure(junction)
                    jr["capture_rejected"] = False
                except PCMWorkerLaunchError as exc:
                    jr["capture_rejected"] = True
                    jr["capture_code"] = exc.code
                report["root_junction_negative"] = jr
            report["checks"]["root_junction_rejected_with_stable_path_code"] = bool(
                report.get("root_junction_negative", {}).get("junction_created")
                and report["root_junction_negative"].get("code") == eligibility.RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
                and report["root_junction_negative"].get("capture_code") == eligibility.RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED)
        finally:
            subprocess.run(["cmd.exe", "/c", "rmdir", str(junction)], capture_output=True, text=True)
        report["all_checks_ok"] = all(report["checks"].values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc),
                             "traceback": traceback.format_exc()[-8000:]}
        report["all_checks_ok"] = False
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    args.result.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    return 0 if report.get("all_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
