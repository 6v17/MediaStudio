#!/usr/bin/env python3
"""Short memory-only telemetry overhead comparison for Stage S.4.

This is not a PCM/MLT real-time performance test. It compares the verification
observer disabled vs enabled on deterministic in-memory bytes/counters, using
the real high-resolution host clock only to time batches.
"""
from __future__ import annotations

from datetime import datetime, timezone
import gc
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "scripts"))
from underrun_v2 import ClockAuthorization, ClockUse, ControlledMemoryStream, RTUnderrunV2Verifier, probe_from_atomic_memory, FinalStatus

OUT = ROOT / "docs/evidence/phase1847c3_s4_telemetry_overhead.json"
TBASE = 1_000_000_000; RATE = 192_000; N = 50_000; BYTES_PER_PROBE = 4; EXPECTED = N * BYTES_PER_PROBE; TRIALS = 7
AUTH = ClockAuthorization.test_controlled("controlled_perf_counter_ns")


class ControlledClock:
    def __init__(self) -> None: self.ns = TBASE
    def __call__(self) -> int: return self.ns
    def advance_to(self, ns: int) -> None: self.ns = ns


def _due(i: int) -> int:
    return TBASE + (i * BYTES_PER_PROBE * 1_000_000_000 + RATE - 1) // RATE


def _memory_only(clock: ControlledClock, stream: ControlledMemoryStream) -> None:
    for i in range(1, N + 1):
        clock.advance_to(_due(i)); stream.consume_direct(BYTES_PER_PROBE)


def _observer_disabled(clock: ControlledClock, stream: ControlledMemoryStream, verifier: RTUnderrunV2Verifier) -> None:
    for i in range(1, N + 1):
        clock.advance_to(_due(i)); stream.consume_direct(BYTES_PER_PROBE); verifier.observe(None)


def _enabled(clock: ControlledClock, stream: ControlledMemoryStream, verifier: RTUnderrunV2Verifier) -> None:
    for i in range(1, N + 1):
        t = _due(i); clock.advance_to(t)
        verifier.observe(probe_from_atomic_memory(i, clock, stream, scheduled_due_ns=t, requested_bytes=BYTES_PER_PROBE))


def _one(variant: str) -> dict:
    clock = ControlledClock(); stream = ControlledMemoryStream(expected_bytes=EXPECTED, y=EXPECTED)
    v = RTUnderrunV2Verifier(expected_bytes=EXPECTED, prebuffer_target_bytes=96_000, clock=clock, clock_name="controlled_perf_counter_ns", authorization=AUTH, required_use=ClockUse.DETERMINISTIC_TEST_ONLY, telemetry_enabled=variant == "enabled", ring_capacity=65_536)
    v.start_play(TBASE, buffered_bytes=EXPECTED)
    fn = {"memory_only": lambda: _memory_only(clock, stream), "observer_disabled": lambda: _observer_disabled(clock, stream, v), "enabled": lambda: _enabled(clock, stream, v)}[variant]
    gc.collect(); wall0 = time.perf_counter_ns(); cpu0 = time.thread_time_ns(); fn(); wall1 = time.perf_counter_ns(); cpu1 = time.thread_time_ns()
    result = v.finish(core_outcome="completed")
    if variant == "enabled": assert stream.X == EXPECTED and result.final_status is FinalStatus.PASS and not result.instrumentation_errors, result.instrumentation_errors
    else: assert stream.X == EXPECTED
    return {"variant": variant, "wall_elapsed_ns": wall1 - wall0, "thread_cpu_ns": cpu1 - cpu0, "consumed_bytes": stream.X, "ring_events": len(result.ring_events), "ring_dropped": result.ring_dropped, "final_status": result.final_status.value}


def main() -> int:
    # Warm imports/allocators with a smaller enabled batch, not timed.
    print("warmup", flush=True)
    warm = ControlledClock(); ws = ControlledMemoryStream(expected_bytes=8_000, y=8_000); wv = RTUnderrunV2Verifier(expected_bytes=8_000, clock=warm, clock_name="controlled_perf_counter_ns", authorization=AUTH, required_use=ClockUse.DETERMINISTIC_TEST_ONLY, telemetry_enabled=True, ring_capacity=16_384); wv.start_play(TBASE, buffered_bytes=8_000)
    for i in range(1, 2_001): wv.observe(probe_from_atomic_memory(i, warm, ws, scheduled_due_ns=TBASE, requested_bytes=4, force_try="full"))
    raw = {"memory_only": [], "observer_disabled": [], "enabled": []}; order = []
    for trial in range(TRIALS):
        variants = ["memory_only", "observer_disabled", "enabled"] if trial % 2 == 0 else ["enabled", "observer_disabled", "memory_only"]
        for var in variants:
            row = _one(var); raw[var].append(row); order.append([trial, var]); print("trial", trial, var, "wall_ns_per_probe", round(row["wall_elapsed_ns"] / N, 1), "cpu_ns_per_probe", round(row["thread_cpu_ns"] / N, 1), flush=True)
    summary = {}
    for var, rows in raw.items():
        walls = [r["wall_elapsed_ns"] / N for r in rows]; cpus = [r["thread_cpu_ns"] / N for r in rows]
        summary[var] = {"wall_ns_per_probe": {"min": min(walls), "median": statistics.median(walls), "max": max(walls), "all": walls}, "thread_cpu_ns_per_probe": {"min": min(cpus), "median": statistics.median(cpus), "max": max(cpus), "all": cpus}}
    m = summary["memory_only"]["wall_ns_per_probe"]["median"]; d = summary["observer_disabled"]["wall_ns_per_probe"]["median"]; e = summary["enabled"]["wall_ns_per_probe"]["median"]; mc = summary["memory_only"]["thread_cpu_ns_per_probe"]["median"]; dc = summary["observer_disabled"]["thread_cpu_ns_per_probe"]["median"]; ec = summary["enabled"]["thread_cpu_ns_per_probe"]["median"]
    report = {"schema": "mediastudio.phase1847c3.stage_s4.telemetry_overhead.v1", "scope": "Short memory-only observer overhead comparison; NOT real MLT/PCM throughput or realtime acceptance; no claim of zero overhead.", "started_utc": datetime.now(timezone.utc).isoformat(), "python": sys.version, "platform": platform.platform(), "os_cpu_count": os.cpu_count(), "n_probes_per_trial": N, "bytes_per_probe": BYTES_PER_PROBE, "expected_bytes_per_trial": EXPECTED, "trials": TRIALS, "trial_order": order, "raw": raw, "summary": summary,
              "deltas": {"enabled_minus_memory_only_wall_ns_per_probe": e - m, "enabled_over_memory_only_wall": e / m, "enabled_over_observer_disabled_wall": e / d, "observer_disabled_minus_memory_only_wall_ns_per_probe": d - m,
                         "enabled_minus_observer_disabled_wall_ns_per_probe": e - d, "enabled_minus_memory_only_thread_cpu_ns_per_probe": ec - mc, "enabled_over_memory_only_thread_cpu": ec / mc, "enabled_over_observer_disabled_thread_cpu": ec / dc},
              "limitations": ["ControlledClock is a Python fake; enabled path obtains four snapshot timestamps from it. It is NOT time.perf_counter_ns cost; S.3 separately measured real perf_counter_ns ~58ns/call/incl loop.", "Memory bytes are counters; no worker, OS pipe, MLT decode, SHA, thread scheduling, realtime waits or resource sampler.", "Wall includes Python harness construction/allocation/ring; CPU is main-thread CPU. Ratio is local microbenchmark, not a universal bound.", "Observer enabled path records about one probe event per demand and uses a fixed65536 ring here; the actual production-like capacity would be chosen separately. Overflow remains invalidating.", "The disabled variant still calls a no-op observer. Integrations must not build DemandProbe/timestamps when disabled (that would add avoidable cost)."]}
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"out": str(OUT.relative_to(ROOT)), "delta": report["deltas"], "sha256": hashlib.sha256(OUT.read_bytes()).hexdigest()}, ensure_ascii=False)); return 0


if __name__ == "__main__":
    raise SystemExit(main())
