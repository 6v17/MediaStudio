#!/usr/bin/env python3
"""Owner-side test helper: after a runner signal grant Modify on a disposable replica.

This runs as the installer/owner (liuwe), never as pcm-runner. It is part of
the G5.3.7 writable-replica test scaffold only and never changes the real
installed Host root.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--replica", type=Path, required=True)
    parser.add_argument("--signal", type=Path, required=True)
    parser.add_argument("--ack", type=Path, required=True)
    parser.add_argument("--runner-sid", required=True)
    parser.add_argument("--timeout-seconds", type=float, default=240.0)
    args = parser.parse_args()
    deadline = time.monotonic() + args.timeout_seconds
    request = None
    while time.monotonic() < deadline:
        if args.signal.is_file():
            try:
                request = json.loads(args.signal.read_text(encoding="utf-8"))
            except Exception:
                request = {"raw_signal": True}
            break
        time.sleep(0.03)
    started = datetime.now(timezone.utc).isoformat()
    if request is None:
        ack = {"ok": False, "returncode": None, "error": "watcher_timeout",
               "utc": started, "request": None}
    else:
        runner_sid = args.runner_sid if args.runner_sid.startswith("*") else "*" + args.runner_sid
        completed = subprocess.run(
            ["icacls", str(args.replica), "/grant", f"{runner_sid}:(OI)(CI)M",
             "/T", "/C", "/Q"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        ack = {
            "ok": completed.returncode == 0, "returncode": completed.returncode,
            "utc": started, "request": request,
            "replica": str(args.replica), "runner_sid": runner_sid,
            "action": "icacls /grant runner:(OI)(CI)M /T /C /Q",
            "stdout_tail": completed.stdout[-4000:], "stderr_tail": completed.stderr[-4000:],
        }
    args.ack.parent.mkdir(parents=True, exist_ok=True)
    args.ack.write_text(json.dumps(ack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if ack.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
