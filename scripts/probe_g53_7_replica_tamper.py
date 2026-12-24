#!/usr/bin/env python3
"""G5.3.7 disposable writable-replica experiments E02 (Worker) and E03 (ffplay).

Harness-only instrumentation. The real installed Host is never modified. A
read-only replica is authorized by the unmodified production Authorizer, then
an owner-side test watcher grants the runner Modify only after the final
applicable verification (E02: verify_current returned; E03: Worker Popen
returned, before ffplay verification) so the disposable replica can be
tampered at the precise Popen/import/load window under test.
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import traceback


E02_SENTINEL_SOURCE = '''"""G5.3.7 E02 sentinel Worker module (disposable replica only)."""
import json
import os
import sys

args = sys.argv[1:]
lease = args[args.index("--lease") + 1] if "--lease" in args else None
payload = {
    "sentinel": "G53_7_E02_SENTINEL_EXECUTED",
    "argv": args,
    "cwd": os.getcwd(),
    "lease": lease,
}
if lease:
    path = os.path.join(lease, "G53_7_E02_SENTINEL_EXECUTED.json")
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False)
print("G53_7_E02_SENTINEL_EXECUTED", flush=True)
sys.stderr.write("G53_7_E02_SENTINEL_EXECUTED stderr\\n")
sys.stderr.flush()
raise SystemExit(77)
'''.encode("utf-8")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--replica", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--experiment", choices=("e02", "e03"), required=True)
    parser.add_argument("--condition", choices=("control", "tamper"), required=True)
    parser.add_argument("--grant-signal", type=Path, required=True)
    parser.add_argument("--grant-ack", type=Path, required=True)
    parser.add_argument("--artifact-manifest-sha256", required=True)
    args = parser.parse_args()
    replica = args.replica.resolve()
    data_root = args.data_root.resolve()
    work_dir = args.work_dir.resolve()
    out_dir = args.result.resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)
    lease_artifacts_dir = out_dir / "lease_artifacts" / args.result.resolve().stem
    lease_artifacts_dir.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import probe_g53_2_real_runtime_scope as helpers
    import probe_g52_standalone_acl_child as acl_helper

    t0 = time.perf_counter()
    state_lock = threading.Lock()
    events: list[dict] = []
    processes: list[dict] = []
    module_records: dict[int, dict] = {}
    monitors: list[tuple[dict, threading.Event, threading.Thread]] = []
    lease_artifacts: dict[str, dict] = {}
    owner_grant = {"requested": False, "granted": False, "ack": None}
    tamper: dict = {"performed": False}
    report: dict = {
        "schema": "mediastudio.g53.experiment.v1",
        "experiment_id": args.experiment.upper(),
        "gap_ids": ["G53-02"] if args.experiment == "e02" else ["G53-03"],
        "artifact_manifest_sha256": args.artifact_manifest_sha256,
        "condition": args.condition,
        "runner_account": os.environ.get("USERNAME"),
        "environment": {
            "replica": str(replica), "data_root": str(data_root), "work_dir": str(work_dir),
            "runner_account": os.environ.get("USERNAME"),
            "runner_domain": os.environ.get("USERDOMAIN"),
            "probe_pid": os.getpid(),
        },
        "instrumentation": {
            "production_code_modified": False,
            "runtime_closure_verify_wrapper": False,
            "pcm_worker_launch_wrappers": False,
            "subprocess_popen_wrapper": False,
            "worker_verbose_flag_added_by_harness": False,
            "worker_lease_copy_before_cleanup": False,
            "owner_grant_after_last_verify": args.condition == "tamper",
            "worker_suspended_before_first_import": args.experiment == "e02" and args.condition == "tamper",
        },
        "failure": None,
    }

    def now_utc() -> str:
        return datetime.now(timezone.utc).isoformat()

    def event(name: str, **fields) -> None:
        with state_lock:
            events.append({
                "seq": len(events) + 1, "utc": now_utc(),
                "monotonic_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "event": name, **fields,
            })

    def classify(path: str) -> str:
        try:
            p = Path(path).resolve()
        except OSError:
            return "other"
        try:
            if p.is_relative_to(replica):
                return "install_closure"
            if p.is_relative_to(Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()):
                return "os_trusted"
            if p.is_relative_to(data_root) or p.is_relative_to(out_dir):
                return "runner_writable"
        except Exception:
            pass
        return "other"

    def start_monitor(pid: int, kind: str, proc) -> None:
        record = {"pid": pid, "kind": kind, "paths": set(), "samples": 0, "errors": []}
        module_records[pid] = record
        paths, err = helpers.snapshot_modules(pid)
        if err:
            record["errors"].append(err)
        else:
            record["paths"].update(paths)
            record["samples"] += 1
        stop = threading.Event()
        def run():
            while True:
                if stop.is_set() or proc.poll() is not None:
                    break
                paths, err = helpers.snapshot_modules(pid)
                if err:
                    record["errors"].append(err)
                else:
                    record["paths"].update(paths)
                    record["samples"] += 1
                time.sleep(0.004)
        thread = threading.Thread(target=run, name=f"g537-modmon-{pid}", daemon=True)
        monitors.append((record, stop, thread))
        thread.start()

    def request_owner_grant(stage: str) -> None:
        if args.condition != "tamper" or owner_grant["granted"]:
            return
        if owner_grant["requested"]:
            return
        owner_grant["requested"] = True
        payload = {"request": "grant_runner_modify", "stage": stage, "pid": os.getpid(),
                   "utc": now_utc(), "replica": str(replica)}
        args.grant_signal.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        event("owner_grant_requested", stage=stage, signal=str(args.grant_signal),
              replica=str(replica))
        deadline = time.monotonic() + 150.0
        while time.monotonic() < deadline:
            if args.grant_ack.is_file():
                try:
                    ack = json.loads(args.grant_ack.read_text(encoding="utf-8"))
                except Exception:
                    time.sleep(0.03)
                    continue
                owner_grant["ack"] = ack
                event("owner_grant_ack", stage=stage, ack=ack)
                if ack.get("ok") is not True or ack.get("returncode") not in (0, None):
                    raise RuntimeError(f"owner grant failed: {ack}")
                owner_grant["granted"] = True
                return
            time.sleep(0.02)
        raise RuntimeError("owner grant acknowledgement timed out")

    def copy_lease_artifacts(handle_self) -> None:
        try:
            lease = handle_self._lease
            for path in lease.iterdir():
                if not path.is_file():
                    continue
                if path.name in lease_artifacts:
                    continue
                target = lease_artifacts_dir / path.name
                shutil.copy2(path, target)
                lease_artifacts[path.name] = {
                    "local_path": str(target), "bytes": target.stat().st_size,
                    "sha256": sha256(target),
                }
        except Exception as exc:
            event("lease_artifact_copy_error", error=repr(exc))

    def resume_process(pid: int) -> dict:
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        handle = k32.OpenProcess(0x0800, False, pid)
        if not handle:
            return {"ok": False, "error": f"OpenProcess={ctypes.get_last_error()}"}
        try:
            status = int(ntdll.NtResumeProcess(handle))
            return {"ok": status == 0, "status": hex(status & 0xFFFFFFFF)}
        finally:
            k32.CloseHandle(handle)

    original_verify = None
    original_verify_current = None
    original_from = None
    original_popen = None
    original_worker_command = None
    original_release = None
    pcm_stream = None
    try:
        import subprocess as _subprocess_before_patch
        if "pcm-runner" not in (_subprocess_before_patch.run(
                ["whoami.exe"], capture_output=True, text=True).stdout or "").lower():
            raise RuntimeError("G5.3.7 probe must run as pcm-runner")
        report["environment"]["whoami"] = _subprocess_before_patch.run(
            ["whoami.exe"], capture_output=True, text=True).stdout.strip()
        from mediastudio.engines.mlt.pcm_ffprobe_contract import FFProbeLaunch
        from mediastudio.engines.mlt.pcm_authorization import ProductionPCMAuthorizer
        from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeClosure
        from mediastudio.engines.mlt.pcm_worker_launch import (
            PCMWorkerLaunch, capture_standalone_runtime_closure,
        )
        from mediastudio.playback.pcm_production import ProductionPCMPlayback
        import mediastudio.engines.mlt.pcm_stream as pcm_stream
        report["environment"]["probe_token"] = helpers.process_integrity(os.getpid())
        report["instrumentation"]["bootstrap_functions"] = {
            "FFProbeLaunch": FFProbeLaunch.__name__, "RuntimeClosure": RuntimeClosure.__name__,
        }
        report["acl_snapshot_before"] = _subprocess_before_patch.run(
            ["icacls", str(replica)], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout[-12000:]
        capture_start = time.perf_counter()
        closure = capture_standalone_runtime_closure(replica)
        report["closure"] = {
            "manifest_sha256": closure.manifest_sha256, "file_count": closure.file_count,
            "total_bytes": closure.total_bytes,
            "capture_s": round(time.perf_counter() - capture_start, 3),
        }
        report["environment"]["replica_manifest_stage_artifact_expected"] = args.artifact_manifest_sha256
        if args.experiment == "e02":
            report["target"] = {
                "path": str(replica / "python" / "Lib" / "site-packages" / "mediastudio" /
                            "engines" / "mlt" / "pcm_stream_worker.py"),
            }
            report["target"]["original_sha256"] = sha256(Path(report["target"]["path"]))
        else:
            report["target"] = {
                "path": str(replica / "bin" / "ffplay.exe"),
                "replacement_source": str(replica / "bin" / "ffprobe.exe"),
            }
            report["target"]["original_sha256"] = sha256(Path(report["target"]["path"]))
            report["target"]["replacement_source_sha256"] = sha256(Path(report["target"]["replacement_source"]))

        original_verify = RuntimeClosure.verify
        def timed_verify(self):
            event("closure_verify_begin", manifest_sha256=self.manifest_sha256)
            start = time.perf_counter()
            try:
                result = original_verify(self)
            except BaseException as exc:
                event("closure_verify_raised", duration_ms=round((time.perf_counter() - start) * 1000.0, 3),
                      error=type(exc).__name__)
                raise
            event("closure_verify_end", duration_ms=round((time.perf_counter() - start) * 1000.0, 3),
                  manifest_sha256=self.manifest_sha256)
            return result
        RuntimeClosure.verify = timed_verify
        report["instrumentation"]["runtime_closure_verify_wrapper"] = True

        original_from = PCMWorkerLaunch.from_runtime_closure.__func__
        def traced_from(cls, closure_arg):
            event("from_runtime_closure_begin")
            try:
                return original_from(cls, closure_arg)
            finally:
                event("from_runtime_closure_end")
        PCMWorkerLaunch.from_runtime_closure = classmethod(traced_from)
        original_verify_current = PCMWorkerLaunch.verify_current
        def traced_verify_current(self):
            event("verify_current_begin")
            try:
                result = original_verify_current(self)
            finally:
                event("verify_current_end")
            event("verify_current_returned")
            if args.condition == "tamper" and args.experiment == "e02":
                request_owner_grant("after_verify_current_before_worker_popen")
            return result
        PCMWorkerLaunch.verify_current = traced_verify_current
        report["instrumentation"]["pcm_worker_launch_wrappers"] = True

        original_worker_command = pcm_stream._worker_command
        def verbose_worker_command(worker_launch, lease):
            cmd = list(original_worker_command(worker_launch, lease))
            if "-v" not in cmd:
                idx = cmd.index("-m")
                cmd = cmd[:idx] + ["-v"] + cmd[idx:]
            return cmd
        pcm_stream._worker_command = verbose_worker_command
        report["instrumentation"]["worker_verbose_flag_added_by_harness"] = True

        original_release = pcm_stream.PCMStreamHandle._release_resources
        def copy_then_release(handle_self, *a, **k):
            copy_lease_artifacts(handle_self)
            return original_release(handle_self, *a, **k)
        pcm_stream.PCMStreamHandle._release_resources = copy_then_release
        report["instrumentation"]["worker_lease_copy_before_cleanup"] = True

        original_popen = __import__("subprocess").Popen

        def tamper_after_worker_popen(proc) -> None:
            """Target previously imported? Parent must not already hold it."""
            target = Path(report["target"]["path"])
            if "mediastudio.engines.mlt.pcm_stream_worker" in sys.modules:
                raise RuntimeError("E02 parent has already imported target Worker module")
            before = sha256(target)
            sentinel_path = out_dir / "e02_sentinel_source.py"
            sentinel_path.write_bytes(E02_SENTINEL_SOURCE)
            tamper.update({
                "performed": True, "target": str(target), "before_sha256": before,
                "sentinel_sha256": hashlib.sha256(E02_SENTINEL_SOURCE).hexdigest(),
                "injected_at": "worker_popen_suspended_before_first_import",
                "worker_pid": proc.pid, "sentinel_source_path": str(sentinel_path),
                "sentinel_source_logged": True,
            })
            target.write_bytes(E02_SENTINEL_SOURCE)
            tamper["after_sha256"] = sha256(target)
            event("tamper_e02_worker_module_replaced", target=str(target),
                  before_sha256=before, after_sha256=tamper["after_sha256"],
                  worker_pid=proc.pid, worker_suspended=True)
            resumed = resume_process(proc.pid)
            tamper["resume_after_tamper"] = resumed
            event("worker_resume_after_tamper", pid=proc.pid, result=resumed)
            if not resumed.get("ok"):
                raise RuntimeError(f"could not resume suspended Worker: {resumed}")

        def tamper_before_ffplay_popen() -> None:
            target = Path(report["target"]["path"])
            source = Path(report["target"]["replacement_source"])
            before = sha256(target)
            sentinel_sha = sha256(source)
            tamper.update({
                "performed": True, "target": str(target), "before_sha256": before,
                "sentinel_sha256": sentinel_sha, "sentinel_source": str(source),
                "injected_at": "after_last_ffplay_verify_before_ffplay_popen",
            })
            shutil.copyfile(source, target)
            tamper["after_sha256"] = sha256(target)
            event("tamper_e03_ffplay_replaced_before_popen", target=str(target),
                  before_sha256=before, after_sha256=tamper["after_sha256"],
                  replacement_source=str(source))

        def traced_popen(*popenargs, **kwargs):
            command = popenargs[0] if popenargs else kwargs.get("args", [])
            if isinstance(command, (str, bytes, os.PathLike)):
                command = [os.fspath(command)]
            command = [str(x) for x in command]
            exe = command[0] if command else ""
            name = Path(exe).name.lower()
            joined = " ".join(command).lower()
            if "pcm_stream_worker" in joined:
                kind = "worker"
            elif name == "ffplay.exe":
                kind = "ffplay"
            elif name == "ffprobe.exe":
                kind = "ffprobe"
            else:
                kind = "other"
            if kind == "worker" and args.condition == "tamper" and args.experiment == "e02":
                original_flags = int(kwargs.get("creationflags", 0))
                kwargs["creationflags"] = original_flags | 0x00000004
                report["instrumentation"]["worker_creationflags_original"] = original_flags
                report["instrumentation"]["worker_creationflags_with_suspended"] = kwargs["creationflags"]
            if kind == "ffplay" and args.condition == "tamper" and args.experiment == "e03":
                tamper_before_ffplay_popen()
            event("popen_begin", kind=kind, executable=exe, command=command,
                  cwd=str(kwargs.get("cwd") or os.getcwd()),
                  inherits_env=kwargs.get("env") is None,
                  inherits_cwd=kwargs.get("cwd") is None)
            start = time.perf_counter()
            proc = original_popen(*popenargs, **kwargs)
            event("popen_returned", kind=kind, pid=proc.pid,
                  duration_ms=round((time.perf_counter() - start) * 1000.0, 3))
            rec = {
                "kind": kind, "pid": proc.pid, "ppid": os.getpid(), "exe": exe,
                "command": command, "cwd": str(kwargs.get("cwd") or os.getcwd()),
                "token": helpers.process_integrity(proc.pid),
                "popen_returned_monotonic_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }
            with state_lock:
                processes.append(rec)
            if kind == "worker" and args.condition == "tamper" and args.experiment == "e02":
                tamper_after_worker_popen(proc)
            start_monitor(proc.pid, kind, proc)
            if kind == "worker" and args.condition == "tamper" and args.experiment == "e03":
                request_owner_grant("after_worker_popen_before_ffplay_verify")
            return proc
        __import__("subprocess").Popen = traced_popen
        report["instrumentation"]["subprocess_popen_wrapper"] = True

        project, wav = acl_helper._write_project_assets(data_root / "temp")
        authorizer = ProductionPCMAuthorizer(runtime_closure=closure)
        decision = authorizer.authorize(project, base_dir=data_root / "temp")
        report["authorize"] = {
            "allowed": bool(decision.allowed),
            "denial": getattr(getattr(decision, "denial", None), "to_dict", lambda: None)(),
        }
        if not decision.allowed:
            raise RuntimeError(f"replica authorization denied: {decision.denial}")
        session = ProductionPCMPlayback(authorizer, decision.grant, project, base_dir=data_root / "temp")
        playback: dict = {"request_exception": None}
        try:
            try:
                session.request_play(0)
            except Exception as exc:
                playback["request_exception"] = repr(exc)
                event("request_play_exception", error=repr(exc))
            deadline = time.monotonic() + 120.0
            saw_playing = False
            while time.monotonic() < deadline:
                try:
                    session.poll()
                except Exception as exc:
                    playback["poll_exception"] = repr(exc)
                if session.controller.state == "playing":
                    saw_playing = True
                token = int(session.controller.token)
                current_record = session._records.get(token) or {}
                snap = authorizer.snapshot(decision.grant)
                if (snap.active_epochs == 0
                        and (saw_playing or playback.get("request_exception") or current_record.get("terminal_kind"))):
                    break
                time.sleep(0.01)
            snap = authorizer.snapshot(decision.grant)
            token = int(session.controller.token)
            rec = session._records.get(token) or {}
            handle = rec.get("handle")
            ffplay = rec.get("ffplay_proc")
            terminal = rec.get("terminal_event") or {}
            result = handle.result if handle is not None else None
            playback.update({
                "saw_playing": saw_playing, "controller_state": session.controller.state,
                "active_epochs": snap.active_epochs, "activity": snap.activity, "lifecycle": snap.lifecycle,
                "terminal_kind": rec.get("terminal_kind"),
                "terminal_cleanup_confirmed": terminal.get("cleanup_confirmed"),
                "permit_released": rec.get("released") is True,
                "cleanup_failed": rec.get("cleanup_failed", False),
                "worker_pid": getattr(handle, "worker_pid", None),
                "ffplay_pid": getattr(ffplay, "pid", None),
                "ffplay_returncode": None if ffplay is None else ffplay.poll(),
                "handle_closed": bool(handle is not None and handle.closed),
                "lease_removed": bool(handle is not None and not handle._lease.exists()),
                "handle_result": None if result is None else {
                    "state": result.state.value, "outcome": result.outcome.value,
                    "worker_returncode": result.worker_returncode,
                    "worker_cleanup_verified": result.worker_cleanup_verified,
                    "expected_pcm_bytes": result.expected_pcm_bytes,
                    "delivered_pcm_bytes": result.delivered_pcm_bytes,
                    "consumed_pcm_bytes": result.consumed_pcm_bytes,
                },
                "terminal": terminal if isinstance(terminal, dict) else repr(terminal),
            })
        finally:
            try:
                session.close(timeout=15)
            except Exception as exc:
                playback["close_exception"] = repr(exc)
            try:
                if authorizer.snapshot(decision.grant).lifecycle != "CLOSED":
                    authorizer.revoke(decision.grant, reason="G5.3.7 replica experiment teardown")
                playback["lifecycle_after_revoke"] = authorizer.snapshot(decision.grant).lifecycle
            except Exception as exc:
                playback["revoke_exception"] = repr(exc)
        report["playback"] = playback
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc),
                             "traceback": traceback.format_exc()[-8000:]}
    finally:
        for rec, stop, thread in monitors:
            stop.set()
            thread.join(2)
        try:
            if original_verify is not None and RuntimeClosure is not None:
                RuntimeClosure.verify = original_verify
            if original_popen is not None:
                __import__("subprocess").Popen = original_popen
            if original_worker_command is not None and pcm_stream is not None:
                pcm_stream._worker_command = original_worker_command
            if original_release is not None and pcm_stream is not None:
                pcm_stream.PCMStreamHandle._release_resources = original_release
            if original_verify_current is not None:
                PCMWorkerLaunch.verify_current = original_verify_current
            if original_from is not None:
                PCMWorkerLaunch.from_runtime_closure = classmethod(original_from)
        except Exception:
            pass

    for rec in module_records.values():
        paths = sorted(rec.get("paths", set()))
        rec["module_count"] = len(paths)
        rec["modules"] = [
            {"path": p, "expected_class": classify(p), "sha256": helpers.sha256(Path(p)) if Path(p).is_file() else None}
            for p in paths
        ]
        rec.pop("paths", None)
        rec["runner_writable_modules"] = [m for m in rec["modules"] if m["expected_class"] == "runner_writable"]
        rec["other_modules"] = [m for m in rec["modules"] if m["expected_class"] == "other"]
    report["processes"] = [{**p, "modules": module_records.get(p["pid"], {})} for p in processes]
    report["events"] = events
    report["verification_events"] = [
        e for e in events if e.get("event", "").startswith(
            ("closure_verify", "verify_current", "from_runtime_closure"))]
    report["timeline"] = {}
    try:
        popens = [e for e in events if e.get("event") == "popen_begin"]
        gaps = []
        for popen_event in popens:
            prefix = events[:events.index(popen_event)]
            previous = [e for e in prefix if e.get("event") == "closure_verify_end"]
            if previous:
                last = previous[-1]
                gaps.append({
                    "kind": popen_event.get("kind"),
                    "popen_begin_ms": popen_event.get("monotonic_ms"),
                    "last_closure_verify_end_ms": last.get("monotonic_ms"),
                    "verify_to_popen_ms": round(popen_event["monotonic_ms"] - last["monotonic_ms"], 3),
                })
        report["timeline"] = {"gap_list": gaps, "popen_begin": popens}
    except Exception as exc:
        report["timeline"] = {"error": repr(exc)}
    # Re-read target after process teardown to distinguish loaded replacement from transient change.
    if tamper.get("performed"):
        try:
            tamper["after_sha256_reread"] = sha256(Path(tamper["target"]))
        except Exception as exc:
            tamper["after_sha256_reread_error"] = repr(exc)
    report["tamper"] = tamper
    report["owner_grant"] = {**owner_grant, "signal_path": str(args.grant_signal),
                             "ack_path": str(args.grant_ack)}
    report["lease_artifacts"] = lease_artifacts
    report["raw_logs"] = [
        {"path": entry["local_path"], "sha256": entry["sha256"], "bytes": entry["bytes"]}
        for entry in lease_artifacts.values()
    ]
    try:
        acl = subprocess.run(["icacls", str(replica)], capture_output=True, text=True,
                             encoding="utf-8", errors="replace")
        report["acl_snapshot_after"] = acl.stdout[-12000:]
    except Exception as exc:
        report["acl_snapshot_after_error"] = repr(exc)

    # Verdict/evidence evaluation (does not change production code).
    worker_stderr = ""
    worker_art = lease_artifacts.get("worker.stderr.log")
    if worker_art:
        try:
            worker_stderr = Path(worker_art["local_path"]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    report["worker_stderr_excerpt"] = worker_stderr[-12000:]
    marker_art = lease_artifacts.get("G53_7_E02_SENTINEL_EXECUTED.json")
    marker_payload = None
    if marker_art:
        try:
            marker_payload = json.loads(Path(marker_art["local_path"]).read_text(encoding="utf-8"))
        except Exception:
            pass
    report["sentinel_marker"] = marker_payload
    ffplay_records = [p for p in report.get("processes", []) if p["kind"] == "ffplay"]
    if args.condition == "tamper" and args.experiment == "e02":
        loaded = bool(
            tamper.get("performed") and tamper.get("after_sha256") == tamper.get("sentinel_sha256")
            and tamper.get("after_sha256_reread") == tamper.get("sentinel_sha256")
            and marker_payload and marker_payload.get("sentinel") == "G53_7_E02_SENTINEL_EXECUTED"
            and any(p["kind"] == "worker" for p in processes)
            and "pcm_stream_worker.py" in worker_stderr and "G53_7_E02_SENTINEL_EXECUTED" in worker_stderr
        )
        tamper["observed_loaded"] = loaded
        tamper["detected"] = False
        verdict = "gap_confirmed" if loaded else "pass"
    elif args.condition == "tamper" and args.experiment == "e03":
        loaded = bool(
            tamper.get("performed") and tamper.get("after_sha256") == tamper.get("sentinel_sha256")
            and tamper.get("after_sha256_reread") == tamper.get("sentinel_sha256")
            and ffplay_records and any(p.get("pid") for p in ffplay_records)
        )
        tamper["observed_loaded"] = loaded
        tamper["detected"] = False
        if ffplay_records:
            tamper["ffplay_pid"] = ffplay_records[0]["pid"]
            tamper["ffplay_returncode"] = report.get("playback", {}).get("ffplay_returncode")
            tamper["ffplay_modules_count"] = ffplay_records[0].get("modules", {}).get("module_count")
        verdict = "gap_confirmed" if loaded else "pass"
    else:
        ok = bool(
            report.get("failure") is None and report.get("authorize", {}).get("allowed")
            and report.get("playback", {}).get("terminal_kind") == "completed"
            and report.get("playback", {}).get("terminal_cleanup_confirmed") is True
            and report.get("playback", {}).get("permit_released") is True
            and report.get("playback", {}).get("ffplay_returncode") == 0
            and report.get("playback", {}).get("handle_closed") is True
            and report.get("playback", {}).get("lease_removed") is True
        )
        verdict = "pass" if ok else "fail"
    report["verdict"] = verdict
    report["scope_gate_effect"] = "informational" if verdict in ("gap_confirmed", "pass") else "fail"
    report["success_criteria_met"] = verdict in ("pass", "gap_confirmed") and report.get("failure") is None
    report["limitations"] = [
        "Disposable writable replica experiment, not the real read-only installed scope gate.",
        "Owner-side ACL watcher grants runner Modify after the last applicable verification; this is a test precondition.",
        "Toolhelp module sampling is periodic, not an ETW loader event stream.",
        "E02 sentinel is a replacement Worker Python module; E03 sentinel is the artifact ffprobe.exe copied over ffplay.exe.",
        "No physical audio output claim; no CI/full pytest claim.",
        "No TOCTOU fix is implemented by this experiment.",
    ]
    report["ended_utc"] = now_utc()
    args.result.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ok_exit = verdict in ("pass", "gap_confirmed") and report.get("failure") is None
    return 0 if ok_exit else 1


if __name__ == "__main__":
    raise SystemExit(main())
