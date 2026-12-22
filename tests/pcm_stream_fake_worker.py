"""Protocol-level test double for parent coordinator fault classification only.

It is never used by production start_pcm_stream; tests monkeypatch the private
module-level worker command boundary to exercise malformed worker behaviour
without putting fault switches into the production MLT worker.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import sys
import time


def status(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    lease = Path(sys.argv[1]); mode = sys.argv[2]
    launch = json.loads((lease / "launch.json").read_text(encoding="utf-8"))
    expected = launch["expected_pcm_bytes"]; sp = lease / "status.json"
    base = {"pid": os.getpid(), "plan_id": launch["plan_id"], "mode": launch["mode"], "graph_kind": launch["mode"], "consumer_run_rc": 0, "consumer_stop_called": True, "consumer_stop_rc": "0", "graph_closed": True, "session_closed": True, "cleanup_verified": True, "runtime_root": launch["runtime_root"], "runtime_version": launch["expected_runtime_version"], "binding_version": launch["expected_binding_version"], "authorization_plan_id": launch["authorization_plan_id"], "authorized_profiles": launch["authorized_profiles"], "authorization_basis": launch["authorization_basis"]}
    out = sys.stdout.buffer
    if mode == "blocked_forever":
        status(sp, {**base, "stage": "running"})
        time.sleep(60)
        return 0
    if mode == "early_eof_rc0":
        out.write(b"\x01\x00\x02\x00" * ((expected // 8))); out.flush()
        status(sp, {**base, "stage": "done"})
        return 0
    if mode == "extra_bytes":
        out.write((b"\x01\x00\x02\x00" * (expected // 4)) + b"\x7f\x00\x00\x00"); out.flush()
        status(sp, {**base, "stage": "done"})
        return 0
    if mode == "worker_error":
        out.write(b"\x11\x00\x22\x00" * 100); out.flush()
        status(sp, {"stage": "failed", "pid": os.getpid(), "message": "injected worker failure", "graph_closed": True})
        return 2
    if mode == "consumer_error":
        status(sp, {**base, "stage": "failed", "consumer_run_rc": 1, "cleanup_verified": False, "message": "injected consumer run failure"})
        return 1
    if mode == "bad_cleanup":
        out.write(b"\x01\x00\x02\x00" * (expected // 4)); out.flush()
        status(sp, {**base, "stage": "done", "graph_closed": False, "cleanup_verified": False})
        return 0
    if mode == "non_aligned":
        out.write(b"\x01\x02\x03"); out.flush()
        status(sp, {**base, "stage": "done"})
        return 0
    if mode in ("consumer_rc_false", "consumer_rc_true", "consumer_rc_string", "consumer_rc_float", "consumer_rc_missing"):
        out.write(b"\x01\x00\x02\x00" * (expected // 4)); out.flush()
        bad = dict(base)
        if mode == "consumer_rc_missing": bad.pop("consumer_run_rc", None)
        else:
            bad["consumer_run_rc"] = {"consumer_rc_false": False, "consumer_rc_true": True, "consumer_rc_string": "0", "consumer_rc_float": 0.0}[mode]
        status(sp, {**bad, "stage": "done"})
        return 0
    if mode in ("pid_mismatch", "runtime_version_mismatch", "binding_version_mismatch", "runtime_root_mismatch", "auth_plan_mismatch", "auth_profiles_missing", "auth_basis_mismatch", "status_missing", "status_corrupt"):
        out.write(b"\x01\x00\x02\x00" * (expected // 4)); out.flush()
        bad = dict(base)
        if mode == "pid_mismatch": bad["pid"] = os.getpid() + 100000
        elif mode == "runtime_version_mismatch": bad["runtime_version"] = "wrong-runtime"
        elif mode == "binding_version_mismatch": bad["binding_version"] = "wrong-binding"
        elif mode == "runtime_root_mismatch": bad["runtime_root"] = str(lease)
        elif mode == "auth_plan_mismatch": bad["authorization_plan_id"] = "wrong_plan"
        elif mode == "auth_profiles_missing": bad.pop("authorized_profiles")
        elif mode == "auth_basis_mismatch": bad["authorization_basis"] = "wrong basis"
        if mode == "status_missing":
            status_path = sp
            try: status_path.unlink()
            except FileNotFoundError: pass
        elif mode == "status_corrupt":
            sp.write_text("{not-json", encoding="utf-8")
        else:
            status(sp, {**bad, "stage": "done"})
        return 0
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
