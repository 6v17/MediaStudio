"""Stage S.5/G3: short paired perturbation measurement on real PCM handles.

Verification-only. Groups:
 A plain real PCMChunkReader.read_chunk, no Probe/verifier construction.
 B real BlockingProductionReaderAdapter + real verifier with telemetry disabled.
 C same adapter/verifier with telemetry enabled and observe()/ring recording.

Same project/media/PCM config/consumption plan per graph kind. Six fresh handles
per (S1/S2 x A/B/C), counterbalanced using six Latin-row orders. Normal 96,000
byte prebuffer is measured from the actual handle buffer; never fabricated.
No production code changes, no 300-second/Stage C/G4 work, no formal playback.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gc
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization
from mediastudio.engines.mlt import AudioExportSession
import mediastudio.engines.mlt.pcm_stream as pcm_stream
from mediastudio.engines.mlt.pcm_stream import PCMStreamConfig, PCMStreamState, PCMStreamOutcome, PCMStreamTimeout
from underrun_v2 import BlockingProductionReaderAdapter, ClockAuthorization, ClockUse, RTUnderrunV2Verifier
from stage_s_resource_sampler import ProcessResourceSampler
from verify_phase1847c3_stage_s5_g1 import _tone, _project, _stats, _scheduled_due_ns, CLOCK, CLOCK_NAME
from verify_phase1847c3_stage_s5_g2 import _s2_project

OUT = ROOT / "docs/evidence/phase1847c3_s5_g3_paired_perturbation.json"
GROUPS = ("A_plain", "B_adapter_disabled", "C_adapter_enabled")
GROUP_LETTER = {"A_plain": "A", "B_adapter_disabled": "B", "C_adapter_enabled": "C"}
# Six rows: each group is in each position exactly twice. Interleaved with graph order flips.
ORDERS = (("A_plain", "B_adapter_disabled", "C_adapter_enabled"),
          ("B_adapter_disabled", "C_adapter_enabled", "A_plain"),
          ("C_adapter_enabled", "A_plain", "B_adapter_disabled"),
          ("A_plain", "C_adapter_enabled", "B_adapter_disabled"),
          ("C_adapter_enabled", "B_adapter_disabled", "A_plain"),
          ("B_adapter_disabled", "A_plain", "C_adapter_enabled"))

FRAMES = 30
EXPECTED = FRAMES * 1600 * 4
BPS = 192_000
PREBUFFER = 96_000
REQUEST_CHUNK = 32_768
SAMPLE_INTERVAL_MS = 50
SAMPLE_INTERVAL_NS = SAMPLE_INTERVAL_MS * 1_000_000
PREBUFFER_TIMEOUT_NS = 5_000_000_000
CONFIG = PCMStreamConfig(max_buffer_bytes=384_000, read_chunk_bytes=REQUEST_CHUNK)


def _metric(values):
    vals = [v for v in values if v is not None]
    if not vals: return {"n": 0, "min": None, "median": None, "max": None, "mean": None}
    return {"n": len(vals), "min": min(vals), "median": statistics.median(vals), "max": max(vals), "mean": sum(vals) / len(vals)}


def _run_epoch(kind: str, group: str, cycle: int, order_index: int, project, raw: bytes, placeholder: Path | None) -> dict:
    clock = CLOCK; expected = len(raw)
    if clock is not time.perf_counter_ns: raise ValueError("G3 measurement events require S3 candidate perf_counter_ns")
    plan = plan_audio_export(project, check_files=True)
    grant = AudioDecodeAuthorization(plan.plan_id, ("s5_g3_real_fixture",), "S5/G3 short verification-only paired perturbation measurement; not production authorization")
    row = {"kind": kind, "group": group, "group_letter": GROUP_LETTER[group], "cycle": cycle, "order_index": order_index, "expected_bytes": expected,
           "expected_sha256": hashlib.sha256(raw).hexdigest(), "telemetry_enabled": group == "C_adapter_enabled", "clock": CLOCK_NAME,
           "config": CONFIG.__dict__, "prebuffer_target_bytes": PREBUFFER, "request_chunk_bytes": REQUEST_CHUNK, "sample_interval_ms": SAMPLE_INTERVAL_MS,
           "warmup": False, "ok": False, "error": None, "traceback_tail": None}
    h = None; sampler = None; v = None; adapter = None; tracker = None
    try:
        t_call = clock(); kwargs = {} if placeholder is None else {"placeholder_path": placeholder}
        h = AudioExportSession.start_pcm_stream(project, decode_authorization=grant, config=CONFIG, **kwargs); t_return = clock()
        if type(h) is not pcm_stream.PCMStreamHandle: raise AssertionError("G3 requires real production PCMStreamHandle")
        cv = h._cv; pid = h.worker_pid; lease = h._lease
        row.update({"worker_pid": pid, "handle_type": type(h).__name__, "reader_type": type(h.reader).__name__, "lock_type": type(cv._lock).__name__, "lock_identity": id(cv),
                    "main_thread_id": threading.get_ident(), "t_call_ns": t_call, "t_handle_return_ns": t_return, "call_to_handle_return_ms": (t_return - t_call) / 1e6})
        sampler = ProcessResourceSampler(pid, interval_s=0.05, lease_path=lease, t0_ns=t_call, label=f"G3-{GROUP_LETTER[group]}-{kind}-{cycle}"); sampler.start()
        if group != "A_plain":
            enabled = group == "C_adapter_enabled"
            v = RTUnderrunV2Verifier(expected_bytes=expected, prebuffer_target_bytes=PREBUFFER, clock=clock, clock_name="perf_counter_ns",
                                     authorization=ClockAuthorization.s3_limited(), required_use=ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE,
                                     telemetry_enabled=enabled, ring_capacity=16_384)
            adapter = BlockingProductionReaderAdapter(h, clock)
            if enabled:
                assert v.clock is clock and v.telemetry_enabled
                assert v.begin_prebuffer(t_return) == t_return
            else:
                assert v.begin_prebuffer(t_return) is None and v.telemetry_enabled is False
        # -------- normal real prebuffer: read actual buffered bytes, no fake value --------
        pre_start = clock(); deadline = t_return + PREBUFFER_TIMEOUT_NS
        while True:
            buffered = h.reader.buffered_bytes; now = clock()
            if buffered >= PREBUFFER: break
            if now >= deadline: raise TimeoutError(f"G3 normal prebuffer timeout actual={buffered} target={PREBUFFER}")
            time.sleep(0.002)
        t_play = clock(); buffered_at_target = h.reader.buffered_bytes
        if buffered_at_target < PREBUFFER: raise AssertionError("G3 buffered target regressed")
        if v is not None:
            sampled = v.prebuffer_sample(t_play, buffered_at_target)
            if group == "C_adapter_enabled": assert sampled is True
            else: assert sampled is False  # telemetry disabled deliberately no-op
        row.update({"t_play_ns": t_play, "prebuffer_wait_ms": (t_play - t_return) / 1e6, "prebuffer_wait_from_call_ms": (t_play - t_call) / 1e6,
                    "buffered_at_prebuffer_target": buffered_at_target, "prebuffer_actual_ge_target": buffered_at_target >= PREBUFFER})
        # -------- same real-time consumption plan for all groups --------
        consumed = 0; sha = hashlib.sha256(); seq = 0; attempts = 0; read_events = []; total_observe_ns = 0; max_observe_ns = 0
        terminal_seen = False
        next_tick = t_play + SAMPLE_INTERVAL_NS
        while consumed < expected:
            now = clock()
            if now < next_tick:
                time.sleep((next_tick - now) / 1_000_000_000); continue
            elapsed = max(0, now - t_play); planned = min(expected, elapsed * BPS // 1_000_000_000); due = min(REQUEST_CHUNK, planned - consumed)
            if due >= 4:
                request = (due // 4) * 4; attempts += 1
                scheduled_due_ns = _scheduled_due_ns(t_play, consumed, request)
                call_start_ns = clock(); observe_ns = None; p = None; data = None; timed_out = False; block_kind = None; try_kind = None
                if group == "A_plain":
                    try:
                        data = h.reader.read_chunk(max_bytes=request, timeout=SAMPLE_INTERVAL_MS / 1000.0)
                    except PCMStreamTimeout:
                        timed_out = True; data = None
                    call_return_ns = clock()
                else:
                    seq += 1
                    res = adapter.read_chunk(seq, scheduled_due_ns=scheduled_due_ns, requested_bytes=request, timeout=SAMPLE_INTERVAL_MS / 1000.0)
                    call_return_ns = clock()
                    p = res.probe; data = res.data; try_kind = p.try_kind; block_kind = p.block_kind
                    if p.scheduled_due_ns != scheduled_due_ns: raise AssertionError("G3 adapter changed scheduled due")
                    if not (p.attested and p.atomic_same_lock and p.consumer_owner_ok and p.lock_identity == id(cv)): raise AssertionError("G3 Probe attestation/ownership violation")
                    if p.scheduled_due_ns > call_start_ns: raise AssertionError("G3 call started before its planned deadline")
                    if cv._is_owned(): raise AssertionError("G3 adapter returned while holding real Condition")
                    observe_start = clock(); v.observe(p); observe_end = clock(); observe_ns = observe_end - observe_start
                    total_observe_ns += observe_ns; max_observe_ns = max(max_observe_ns, observe_ns)
                    if cv._is_owned(): raise AssertionError("G3 observe held real Condition")
                buffered_after = h.reader.buffered_bytes
                if group == "A_plain": kind_read = "timeout" if timed_out else ("bytes" if data else ("eof" if data == b"" else "empty"))
                else: kind_read = block_kind or try_kind
                event = {"attempt": attempts, "seq": seq if group != "A_plain" else None, "scheduled_due_ns": scheduled_due_ns, "call_start_ns": call_start_ns, "call_return_ns": call_return_ns,
                         "call_late_ns": max(0, call_start_ns - scheduled_due_ns), "read_duration_ns": call_return_ns - call_start_ns, "requested_bytes": request,
                         "returned_bytes": None if data is None else len(data), "read_kind": kind_read, "timed_out": timed_out, "observe_ns": observe_ns,
                         "buffered_after": buffered_after}
                if p is not None:
                    event.update({"try_kind": try_kind, "block_kind": block_kind, "block_returned_bytes": p.block_returned_bytes, "used_blocking_continuation": p.blocking_start_ns is not None,
                                  "before": [p.before.X, p.before.Y, p.before.B, p.before.state], "after": [p.after.X, p.after.Y, p.after.B, p.after.state],
                                  "after_block": None if p.after_block is None else [p.after_block.X, p.after_block.Y, p.after_block.B, p.after_block.state],
                                  "block_snapshot_race_possible": p.block_snapshot_race_possible})
                read_events.append(event)
                if timed_out or (p is not None and block_kind == "timeout"):
                    time.sleep(0.0005); continue
                if group != "A_plain" and block_kind in ("failure", "cancelled"):
                    terminal_seen = True; break
                if data is None: time.sleep(0.0002); continue
                if data == b"": terminal_seen = True; break
                if type(data) is not bytes or len(data) % 4 or len(data) > request or consumed + len(data) > expected: raise AssertionError("G3 invalid actual PCM chunk")
                sha.update(data); consumed += len(data)
                if call_return_ns - t_play > 10_000_000_000: raise TimeoutError("G3 consumption exceeded 10s guard")
            next_tick += SAMPLE_INTERVAL_NS
        t_data = clock(); row["read_events"] = read_events
        if consumed != expected: raise AssertionError(f"G3 did not consume expected PCM: {consumed}/{expected}, terminal={terminal_seen}")
        end_wait = clock() + 20_000_000_000
        while h.state not in (PCMStreamState.SOURCE_EOF, PCMStreamState.COMPLETED):
            if clock() > end_wait: raise TimeoutError("G3 real handle did not reach EOF for core finish")
            time.sleep(0.0005)
        core = h.finish(timeout=30); t_core = clock()
        result = None
        if v is not None:
            result = v.finish(core_outcome="completed", consumed_bytes=core.consumed_pcm_bytes)
        resources = sampler.finish(); sampler = None
        h.close(timeout=10); t_closed = clock()
        cleanup_ok = bool(h.closed and not h._reader_thread.is_alive() and not h._coord_thread.is_alive() and h._proc.poll() is not None and not h._lease.exists()
                          and not any(t.name.startswith(("PCMReader-", "PCMCoord-")) for t in threading.enumerate()))
        core_ok = bool(core.state is PCMStreamState.COMPLETED and core.outcome is PCMStreamOutcome.COMPLETED and core.delivered_pcm_bytes == expected and core.consumed_pcm_bytes == expected
                       and core.worker_returncode == 0 and core.consumer_run_rc == 0 and core.worker_cleanup_verified and core.lease_cleanup_ok and core.reader_exited and core.pipe_closed)
        row.update({"t_data_ns": t_data, "t_core_ns": t_core, "t_closed_ns": t_closed, "handle_return_to_data_ms": (t_data - t_return) / 1e6, "total_epoch_ms": (t_closed - t_call) / 1e6,
                    "consumed_bytes": consumed, "data_sha256": sha.hexdigest(), "bytes_sha_match": sha.digest() == hashlib.sha256(raw).digest(),
                    "read_attempts": attempts, "probe_seq_count": seq, "observe_total_ns": total_observe_ns, "observe_peak_ns": max_observe_ns,
                    "core": {"state": core.state.value, "outcome": core.outcome.value, "expected": core.expected_pcm_bytes, "delivered": core.delivered_pcm_bytes, "consumed": core.consumed_pcm_bytes,
                             "discarded": core.discarded_buffer_bytes, "peak_buffer": core.peak_buffer_bytes, "observed_excess": core.observed_excess_bytes, "consumer_run_rc": core.consumer_run_rc,
                             "worker_returncode": core.worker_returncode, "consumer_stop_called": core.consumer_stop_called, "worker_cleanup_verified": core.worker_cleanup_verified, "lease_cleanup_ok": core.lease_cleanup_ok},
                    "cleanup": {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(), "worker_returncode": h._proc.poll(), "lease_exists": h._lease.exists(),
                                "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]},
                    "cleanup_ok": cleanup_ok, "core_ok": core_ok, "resources": resources})
        if result is not None:
            row["verifier_result"] = {"final_status": result.final_status.value, "passed": result.passed, "instrumentation_errors": list(result.instrumentation_errors), "finding_count": len(result.findings),
                                      "finding_types": [[f.classification.value, f.subtype] for f in result.findings], "ring_events": len(result.ring_events), "ring_dropped": result.ring_dropped}
        else: row["verifier_result"] = None
        row["ok"] = bool(cleanup_ok and core_ok and row["bytes_sha_match"])
        if not row["ok"]: row["error"] = "G3 measurement completed but integrity/cleanup verification was false"
        return row
    except BaseException as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"; row["traceback_tail"] = traceback.format_exc()[-3000:]; row["ok"] = False
        return row
    finally:
        if sampler is not None:
            try:
                sr = sampler.finish(); row.setdefault("resources_after_failure", sr)
            except Exception: pass
        if h is not None and not h.closed:
            try: h.close(timeout=10)
            except Exception: pass
        if h is not None:
            row.setdefault("cleanup_after_finally", {"closed": h.closed, "reader_alive": h._reader_thread.is_alive(), "coord_alive": h._coord_thread.is_alive(),
                                                     "lease_exists": h._lease.exists(), "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]})


def _group_summary(rows: list[dict]) -> dict:
    ok = [r for r in rows if r.get("ok")]; reads = [e for r in ok for e in r.get("read_events", [])]
    obs = [e["observe_ns"] for e in reads if e.get("observe_ns") is not None]
    def getres(r, path):
        x = r.get("resources") or {}
        for k in path: x = x.get(k) if isinstance(x, dict) else None
        return x
    return {"epochs_attempted": len(rows), "ok_epochs": len(ok), "failed_epochs": [{"cycle": r["cycle"], "error": r.get("error"), "traceback_tail": r.get("traceback_tail")} for r in rows if not r.get("ok")],
            "all_bytes_sha_match": all(r.get("bytes_sha_match") for r in ok), "all_cleanup_ok": all(r.get("cleanup_ok") for r in ok), "all_core_ok": all(r.get("core_ok") for r in ok),
            "total_read_attempts": len(reads), "read_kind_counts": {k: sum(1 for e in reads if e["read_kind"] == k) for k in sorted({e["read_kind"] for e in reads})},
            "read_duration_ns": _metric([e["read_duration_ns"] for e in reads]), "call_late_ns": _metric([e["call_late_ns"] for e in reads]),
            "observe_ns": _metric(obs), "observe_total_ns_per_epoch": _metric([r["observe_total_ns"] for r in ok]), "buffered_after_bytes": _metric([e["buffered_after"] for e in reads]),
            "prebuffer_wait_ms": _metric([r["prebuffer_wait_ms"] for r in ok]), "buffered_at_prebuffer_target_bytes": _metric([r["buffered_at_prebuffer_target"] for r in ok]),
            "peak_buffer_bytes_core": _metric([r["core"]["peak_buffer"] for r in ok]), "handle_return_to_data_ms": _metric([r["handle_return_to_data_ms"] for r in ok]),
            "total_epoch_ms": _metric([r["total_epoch_ms"] for r in ok]),
            "host_cpu_seconds_delta": _metric([getres(r, ("host", "cpu", "cpu_seconds_delta")) for r in ok]),
            "worker_cpu_seconds_delta": _metric([getres(r, ("worker", "cpu", "cpu_seconds_delta")) for r in ok]),
            "host_rss_start_mb": _metric([getres(r, ("host", "rss_start_mb")) for r in ok]), "host_rss_peak_sampled_mb": _metric([getres(r, ("host", "rss_peak_sampled_mb")) for r in ok]),
            "host_rss_end_mb": _metric([getres(r, ("host", "rss_end_mb")) for r in ok]), "worker_rss_peak_sampled_mb": _metric([getres(r, ("worker", "rss_peak_sampled_mb")) for r in ok]),
            "host_os_threads_max": _metric([getres(r, ("host", "os_threads_max")) for r in ok]), "host_os_handles_max": _metric([getres(r, ("host", "os_handles_max")) for r in ok]),
            "worker_os_threads_max": _metric([getres(r, ("worker", "os_threads_max")) for r in ok]), "worker_os_handles_max": _metric([getres(r, ("worker", "os_handles_max")) for r in ok]),
            "ring_dropped_total": sum((r.get("verifier_result") or {}).get("ring_dropped", 0) for r in ok),
            "verifier_status_counts": {s: sum(1 for r in ok if (r.get("verifier_result") or {}).get("final_status") == s) for s in sorted({(r.get("verifier_result") or {}).get("final_status") for r in ok})},
            "instrumentation_errors": sorted(set(e for r in ok for e in (r.get("verifier_result") or {}).get("instrumentation_errors", [])))}


def _paired(report: dict) -> dict:
    """Per-cycle paired epoch aggregates for B-A and C-B; no independence claim."""
    metrics = {"read_duration_median_ns": lambda r: statistics.median([e["read_duration_ns"] for e in r["read_events"]]),
               "observe_total_ms": lambda r: r["observe_total_ns"] / 1e6, "prebuffer_wait_ms": lambda r: r["prebuffer_wait_ms"],
               "peak_buffer_bytes": lambda r: r["core"]["peak_buffer"], "host_cpu_seconds_delta": lambda r: ((r.get("resources") or {}).get("host", {}).get("cpu") or {}).get("cpu_seconds_delta"),
               "worker_cpu_seconds_delta": lambda r: ((r.get("resources") or {}).get("worker", {}).get("cpu") or {}).get("cpu_seconds_delta"),
               "host_rss_peak_sampled_mb": lambda r: ((r.get("resources") or {}).get("host") or {}).get("rss_peak_sampled_mb"),
               "worker_rss_peak_sampled_mb": lambda r: ((r.get("resources") or {}).get("worker") or {}).get("rss_peak_sampled_mb"),
               "total_epoch_ms": lambda r: r["total_epoch_ms"]}
    out = {}
    for kind in ("s1_audio_only", "s2_video_placeholder"):
        idx = {(r["cycle"], r["group"]): r for r in report["modes"] if r["kind"] == kind and r.get("ok")}
        per = {}
        for name, fn in metrics.items():
            per[name] = {}
            for a, b in (("A_plain", "B_adapter_disabled"), ("B_adapter_disabled", "C_adapter_enabled"), ("A_plain", "C_adapter_enabled")):
                diffs = []
                for cycle in range(report["epochs_per_graph_group"]):
                    if (cycle, a) not in idx or (cycle, b) not in idx: continue
                    try:
                        va, vb = fn(idx[(cycle, a)]), fn(idx[(cycle, b)])
                        if va is not None and vb is not None: diffs.append(vb - va)
                    except Exception: pass
                per[name][f"{GROUP_LETTER[b]}-{GROUP_LETTER[a]}"] = {"n_pairs": len(diffs), "values": diffs, "median_diff": statistics.median(diffs) if diffs else None, "mean_diff": sum(diffs) / len(diffs) if diffs else None}
        out[kind] = per
    return out


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--out", default=str(OUT)); parser.add_argument("--epochs-per-graph-group", type=int, default=6); parser.add_argument("--only-kind", default=None)
    args = parser.parse_args()
    if args.epochs_per_graph_group != 6: raise ValueError("This G3 counterbalanced design uses exactly six epochs per graph/group (six Latin rows)")
    report = {"schema": "mediastudio.phase1847c3.stage_s5.g3.paired_perturbation.v1", "stage": "S.5/G3", "started_utc": datetime.now(timezone.utc).isoformat(), "head_before_commit": "200adcc",
              "scope": "Short paired perturbation measurement only; verification layer, no production/playback changes; not 300s/StageC/G4.",
              "groups": {"A_plain": "direct real PCMChunkReader.read_chunk, no Probe/verifier", "B_adapter_disabled": "real BlockingProductionReaderAdapter + RTUnderrunV2Verifier telemetry_enabled=False; observe no-op", "C_adapter_enabled": "same adapter/verifier telemetry enabled + real observe/ring recording"},
              "orders": [[GROUP_LETTER[g] for g in o] for o in ORDERS], "epochs_per_graph_group": args.epochs_per_graph_group,
              "config": {"PCMStreamConfig": CONFIG.__dict__, "prebuffer_target_bytes": PREBUFFER, "bytes_per_second": BPS, "request_chunk_bytes": REQUEST_CHUNK, "sample_interval_ms": SAMPLE_INTERVAL_MS, "prebuffer_timeout_ms": 5000, "frames": FRAMES, "expected_pcm_bytes": EXPECTED},
              "clock": "All Probe/verifier/read timing samples use S3-limited candidate time.perf_counter_ns. Resource sampler internally uses monotonic_ns only for its sampling cadence/labels, not as event time.",
              "measurement_perturbation": "All groups share periodic buffered_bytes sampling after each read. Resource sampler runs on every epoch including A. Only B/C run adapter/verifier; C adds observe/ring. Host CPU/RSS include this measurement process and sampler overhead. No zero-perturbation claim.",
              "python": platform.python_version(), "platform": platform.platform(), "modes": []}
    try:
        with tempfile.TemporaryDirectory(prefix="s5-g3-", dir=str(ROOT / ".cache")) as td:
            base = Path(td); src = base / "g3_tone.wav"; raw = _tone(src); s1 = _project(src)
            video = base / "g3_black_30.mp4"; ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
            subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", str(FRAMES), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)], check=True, timeout=60)
            s2 = _s2_project(src, video)
            report.update({"source_wav_sha256": hashlib.sha256(src.read_bytes()).hexdigest(), "expected_pcm_sha256": hashlib.sha256(raw).hexdigest(), "placeholder_sha256": hashlib.sha256(video.read_bytes()).hexdigest()})
            for cycle, order in enumerate(ORDERS):
                kinds = (("s1_audio_only", s1, None), ("s2_video_placeholder", s2, video))
                if cycle % 2: kinds = tuple(reversed(kinds))
                for kind, project, placeholder in kinds:
                    if args.only_kind and kind != args.only_kind: continue
                    for position, group in enumerate(order):
                        row = _run_epoch(kind, group, cycle, position, project, raw, placeholder); report["modes"].append(row)
                        print(cycle, kind, GROUP_LETTER[group], "ok", row.get("ok"), "bytes", row.get("consumed_bytes"), "reads", row.get("read_attempts"), "err", row.get("error"), flush=True)
                        gc.collect()
        report["summary_by_kind_group"] = {kind: {GROUP_LETTER[g]: _group_summary([r for r in report["modes"] if r["kind"] == kind and r["group"] == g]) for g in GROUPS}
                                            for kind in ("s1_audio_only", "s2_video_placeholder") if any(r["kind"] == kind for r in report["modes"])}
        report["paired_differences_by_kind"] = _paired(report)
        report["all_ok"] = bool(report["modes"]) and all(r.get("ok") for r in report["modes"])
        report["all_bytes_sha_match"] = all(r.get("bytes_sha_match") for r in report["modes"] if r.get("ok")) and bool(report["modes"])
        report["all_cleanup_ok"] = all(r.get("cleanup_ok") for r in report["modes"] if r.get("ok")) and bool(report["modes"])
        report["all_instrumentation_valid"] = all((r.get("verifier_result") or {}).get("final_status") != "INSTRUMENTATION_INVALID" and not (r.get("verifier_result") or {}).get("instrumentation_errors") for r in report["modes"] if r.get("group") == "C_adapter_enabled" and r.get("ok"))
        report["status"] = "complete" if report["all_ok"] and report["all_bytes_sha_match"] and report["all_cleanup_ok"] and report["all_instrumentation_valid"] else "incomplete_or_failed"
    except BaseException as exc:
        report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-3000:]
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    out = Path(args.out); out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("status") == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
