"""Controlled pipe producer for S.5/G1 verification-only adapter tests.

This is a test helper, not production MLT. The production PCMStreamHandle,
reader/coordinator threads and real Condition(RLock) are used unchanged; only
the worker command is redirected by the test to make empty/partial/full/eof
handoffs deterministic without timing sleeps or production hooks.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time


def pattern(n: int) -> bytes:
    return bytes(((i * 73 + 19) & 0xFF) for i in range(n))


def _status(path: Path, payload: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def main() -> int:
    lease = Path(sys.argv[1]); mode = sys.argv[2] if len(sys.argv) > 2 else "controlled"
    launch = json.loads((lease / "launch.json").read_text(encoding="utf-8")); expected = launch["expected_pcm_bytes"]
    sp = lease / "status.json"
    base = {"pid": os.getpid(), "plan_id": launch["plan_id"], "mode": launch["mode"], "graph_kind": launch["mode"], "consumer_run_rc": 0, "consumer_stop_called": True, "consumer_stop_rc": "0", "graph_closed": True, "session_closed": True, "cleanup_verified": True, "runtime_root": launch["runtime_root"], "runtime_version": launch["expected_runtime_version"], "binding_version": launch["expected_binding_version"], "authorization_plan_id": launch["authorization_plan_id"], "authorized_profiles": launch["authorized_profiles"], "authorization_basis": launch["authorization_basis"]}
    if mode == "fail_empty":
        _status(sp, {"stage": "failed", "pid": os.getpid(), "message": "G1 controlled empty terminal failure", "graph_closed": True})
        return 2
    if mode == "hold_fail":
        _status(sp, {**base, "stage": "running"})
        marker = lease / "g1_fail_now"; deadline = time.monotonic() + 60
        while not marker.exists():
            if time.monotonic() > deadline: return 4
            time.sleep(0.002)
        _status(sp, {"stage": "failed", "pid": os.getpid(), "message": "G2 controlled blocking failure", "graph_closed": True})
        return 2
    if mode == "blocked":
        _status(sp, {**base, "stage": "running"}); time.sleep(60); return 0
    if mode == "hold_eof":
        _status(sp, {**base, "stage": "running"})
        out = sys.stdout.buffer; out.write(pattern(expected)); out.flush()
        os.close(out.fileno())  # close the actual pipe write fd; keep process alive for held completion
        (lease / "g1_eof_ready").write_text("ready", encoding="ascii")
        release = lease / "g1_release_eof"; deadline = time.monotonic() + 60
        while not release.exists():
            if time.monotonic() > deadline: return 4
            time.sleep(0.002)
        _status(sp, {**base, "stage": "done"})
        return 0
    if mode != "controlled":
        return 3
    _status(sp, {**base, "stage": "running"})
    out = sys.stdout.buffer; body = pattern(expected); offset = 0; command = lease / "g1_command.txt"
    while offset < expected:
        processing = lease / "g1_command.processing"
        try:
            os.replace(command, processing)
        except FileNotFoundError:
            time.sleep(0.002); continue
        text = processing.read_text(encoding="ascii"); processing.unlink()
        parts = text.strip().split()
        if len(parts) == 2 and parts[0] == "emit":
            n = min(max(0, int(parts[1])), expected - offset)
            if n:
                out.write(body[offset:offset + n]); out.flush(); offset += n
        elif len(parts) == 3 and parts[0] == "later":
            delay_ms = max(0, int(parts[1])); n = min(max(0, int(parts[2])), expected - offset)
            time.sleep(delay_ms / 1000.0)
            if n:
                out.write(body[offset:offset + n]); out.flush(); offset += n
    _status(sp, {**base, "stage": "done"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
