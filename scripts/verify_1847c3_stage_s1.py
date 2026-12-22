#!/usr/bin/env python3
"""Stage S.1 bounded underrun-root-cause diagnostics (verification only).

Short bounded runs use the real bench300 project and unchanged production PCM
configuration, then request cancellation at a verification-owned deadline.
Optional diagnostic hooks/ring polling are intrusive and never an acceptance run.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gc
import hashlib
import json
from pathlib import Path
import statistics
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
from realtime_consumption_harness import RealtimeConsumptionConfig, RealtimePCMConsumer, RealtimeOutcome
from stage_s_resource_sampler import ProcessResourceSampler
from stream_diagnostic import RealtimeDiagnosticRecorder
from verify_1847c3_stage_s import _load_bench300, _ensure_placeholder, _grant, _sha, BENCH300_BYTES, BENCH300_SHA, BENCH300_PROJECT, ROOT, FPS30
from mediastudio.engines.mlt import AudioExportSession, PCMStreamConfig

EVID = ROOT / "docs/evidence"


def _report_summary(report) -> dict:
    return report.to_dict(include_raw=False)


def _stats(vals):
    vals = sorted(x for x in vals if x is not None)
    return {"n": len(vals), "min": min(vals) if vals else None, "median": statistics.median(vals) if vals else None, "max": max(vals) if vals else None}


def _run_session(project, placeholder: Path, *, profile: str, limit_ms: int | None, session_index: int, resource_interval_s: float, poll_ms: float | None, capacity: int = 8192) -> dict:
    config = RealtimeConsumptionConfig(sample_interval_ms=100, prebuffer_timeout_ms=30000)
    pcmcfg = PCMStreamConfig(max_buffer_bytes=config.max_buffer_bytes, read_chunk_bytes=config.request_chunk_bytes)
    grant = _grant(project); t_call = time.monotonic_ns(); handle = None; sampler = None; recorder = None; consumer_thread = None
    outcome: dict = {"profile": profile, "session_index": session_index, "limit_ms_from_call": limit_ms, "diagnostic_enabled": profile != "baseline", "diagnostic_poll_interval_ms": poll_ms if profile != "baseline" else None, "resource_interval_s": resource_interval_s, "production_config": {"pcm_stream": pcmcfg.__dict__, "realtime": config.__dict__}, "passed": None, "note": "Diagnostic/canceled bounded run; not an acceptance pass/fail measurement."}
    try:
        handle = AudioExportSession.start_pcm_stream(project, decode_authorization=grant, config=pcmcfg, placeholder_path=placeholder); t_return = time.monotonic_ns()
        pid = handle.worker_pid; lease = handle._lease
        sampler = ProcessResourceSampler(pid, interval_s=resource_interval_s, lease_path=lease, t0_ns=t_call, label=f"s1-{profile}"); sampler.start()
        if profile != "baseline":
            recorder = RealtimeDiagnosticRecorder(handle, t0_ns=t_call, expected_bytes=BENCH300_BYTES, bytes_per_second=192_000, capacity=capacity, focus_before_ms=3000, focus_after_ms=2000, poll_interval_ms=poll_ms, label=profile)
            recorder.emit("epoch_context", worker_pid=pid, graph_kind="s2_video_placeholder", project=str(BENCH300_PROJECT.relative_to(ROOT)), placeholder_sha256=_sha(placeholder), report_raw_events=False, diagnostic_profile=profile)
            recorder.install_condition_hooks()
            recorder.start_polling()
        box: dict = {}
        def consume_worker():
            try:
                box["report"] = RealtimePCMConsumer(config).consume(handle, BENCH300_BYTES, t_call_start_ns=t_call, t_handle_return_ns=t_return, record_raw_events=False, diagnostic=recorder)
            except BaseException as exc:
                box["error"] = f"{type(exc).__name__}: {exc}"; box["traceback_tail"] = traceback.format_exc()[-2500:]
        consumer_thread = threading.Thread(target=consume_worker, name="StageS1Consumer", daemon=True); consumer_thread.start()
        t_limit = None
        if limit_ms is not None:
            t_limit = t_call + int(limit_ms * 1_000_000)
            delay_s = max(0.0, (t_limit - time.monotonic_ns()) / 1_000_000_000)
            time.sleep(delay_s); handle.request_stop()
        consumer_thread.join(timeout=30 if limit_ms is not None else 370)
        outcome["consumer_thread_alive_after_join"] = consumer_thread.is_alive()
        if consumer_thread.is_alive():
            handle.request_stop(); consumer_thread.join(timeout=10)
        report = box.get("report"); outcome["report"] = None if report is None else _report_summary(report)
        if recorder is not None:
            recorder.stop_polling()
        # Retrieve terminal (natural or bounded cancellation) without changing production behavior.
        core = handle.result
        if core is None:
            core = handle.stop(timeout=15)
        outcome["core_result"] = core.to_dict(); outcome["worker_pid"] = pid
        outcome["bounded_cancel_requested"] = limit_ms is not None
        if limit_ms is not None:
            outcome["limit_reached_offset_ms"] = round((t_limit - t_call) / 1_000_000, 3)
            outcome["actual_stop_request_offset_ms"] = round((time.monotonic_ns() - t_call) / 1_000_000, 3)
        resources = sampler.finish(); sampler = None; outcome["resources"] = resources
        proc = handle._proc
        handle.close(timeout=10)
        outcome["cleanup"] = {"handle_closed": handle.closed, "worker_returncode": proc.poll(), "lease_exists_after_close": lease.exists(), "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))],
                              "flags": {k: getattr(core, k) for k in ("worker_exited", "reader_exited", "pipe_closed", "lease_cleanup_ok", "worker_cleanup_verified", "forced_terminated", "cleanup_error")}}
        if recorder is not None:
            recorder.emit("epoch_finished", report_outcome=None if report is None else report.outcome.value, core_outcome=core.outcome.value, core_state=core.state.value, starvation_event_count=None if report is None else report.starvation_event_count)
            outcome["diagnostic"] = recorder.snapshot()
        outcome["consumer_error"] = box.get("error"); outcome["consumer_traceback_tail"] = box.get("traceback_tail")
        outcome["successful_observation"] = report is not None and not consumer_thread.is_alive() and not outcome["cleanup"]["pcm_threads_remaining"] and not outcome["cleanup"]["lease_exists_after_close"]
        if limit_ms is not None:
            outcome["reproduced_post_play_starvation"] = bool(report is not None and report.starvation_event_count > 0)
        return outcome
    except BaseException as exc:
        outcome["error"] = f"{type(exc).__name__}: {exc}"; outcome["traceback_tail"] = traceback.format_exc()[-2500:]; gc.collect()
        return outcome
    finally:
        if recorder is not None:
            try: recorder.stop_polling()
            except Exception: pass
        if sampler is not None:
            try: sampler.finish()
            except Exception: pass
        if handle is not None and not handle.closed:
            try: handle.close(timeout=5)
            except Exception: pass


def _meta(mode: str, argv: list[str]) -> dict:
    return {"schema": "mediastudio.phase1847c3.stage_s1.diagnostics.v1", "mode": mode, "started_utc": datetime.now(timezone.utc).isoformat(), "argv": argv,
            "scope": "Verification-only root-cause diagnostic. Optional hooks/polling perturb scheduling. Short runs intentionally bounded-cancel; no pass/fail acceptance and no production changes.",
            "project": str(BENCH300_PROJECT.relative_to(ROOT)), "expected_bytes": BENCH300_BYTES, "expected_sha256": BENCH300_SHA, "version": __import__("mediastudio").__version__}


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--mode", choices=["short", "long"], required=True); parser.add_argument("--poll-ms", type=float, default=5.0); args = parser.parse_args()
    report = _meta(args.mode, sys.argv); out = EVID / f"phase1847c3_s1_{args.mode}.json"; report["status"] = "running"
    try:
        project = _load_bench300(); placeholder = _ensure_placeholder(9000)
        if args.mode == "short":
            report["sessions"] = []
            plan = [("baseline", 0), ("baseline", 1), ("events", 0), ("events", 1), ("poll", 0), ("poll", 1)]
            for profile, idx in plan:
                rec = _run_session(project, placeholder, profile=profile, limit_ms=6000, session_index=idx, resource_interval_s=0.1, poll_ms=None if profile != "poll" else 2.0); report["sessions"].append(rec)
                rep = rec.get("report") or {}; print("short", profile, idx, "success_obs", rec.get("successful_observation"), "out", rep.get("outcome"), "starv", rep.get("starvation_event_count"), "diag", rec.get("diagnostic", {}).get("emitted"), flush=True)
                if not rec.get("successful_observation"): raise RuntimeError(f"short observation failed: {rec.get('error') or rec.get('consumer_error')}")
            by: dict = {}
            for p in ("baseline", "events", "poll"):
                rows = [x for x in report["sessions"] if x["profile"] == p]
                by[p] = {"prebuffer_wait_ms": _stats((x.get("report") or {}).get("prebuffer_wait_ms") for x in rows), "starvation_events": [((x.get("report") or {}).get("starvation_event_count")) for x in rows],
                         "diag_emitted": [x.get("diagnostic", {}).get("emitted") for x in rows], "diag_thread_cpu_seconds": [x.get("diagnostic", {}).get("sampler_thread_cpu_seconds") for x in rows],
                         "diag_poll_count": [x.get("diagnostic", {}).get("poll_count") for x in rows]}
            report["comparison"] = by; report["short_reproduced"] = any(x.get("reproduced_post_play_starvation") for x in report["sessions"])
            report["all_bounded_observations_cleanup"] = all(x.get("successful_observation") for x in report["sessions"])
            report["passed"] = None; report["status"] = "complete" if report["all_bounded_observations_cleanup"] else "failed"
        else:
            rec = _run_session(project, placeholder, profile="poll", limit_ms=None, session_index=0, resource_interval_s=0.5, poll_ms=args.poll_ms); report["session"] = rec; rep = rec.get("report") or {}
            report["status"] = "complete" if rec.get("successful_observation") and rep.get("outcome") == "completed" else "failed"; report["passed"] = False
            report["reproduced_post_play_starvation"] = bool(rep.get("starvation_event_count", 0) > 0) if rep else None
            report["note"] = "Single intrusive diagnostic review run, not a new acceptance run and never pass by absence of starvation."; print("long diag", report["status"], rep.get("outcome"), "consumed", rep.get("consumed_bytes"), "starv", rep.get("starvation_event_count"), "diag", rec.get("diagnostic", {}).get("emitted"), flush=True)
        report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    except BaseException as exc:
        report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-3000:]
    out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"out": str(out.relative_to(ROOT)), "status": report["status"], "error": report.get("error"), "short_reproduced": report.get("short_reproduced"), "reproduced_long": report.get("reproduced_post_play_starvation")}, ensure_ascii=False)); return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
