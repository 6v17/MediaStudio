#!/usr/bin/env python3
"""Stage S.2 read-only clock comparison; no production timebase is changed."""
from __future__ import annotations

from collections import Counter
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

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs/evidence/phase1847c3_s2_clock_review.json"
OUTER = time.perf_counter_ns


def _resolution(clock, duration_s: float = 1.0) -> dict:
    gc.collect(); start = OUTER(); previous = clock(); histogram = Counter(); observations = 0
    while True:
        value = clock(); delta = value - previous; histogram[delta] += 1; observations += 1; previous = value
        if observations % 1024 == 0 and OUTER() - start >= int(duration_s * 1_000_000_000):
            break
    ended = OUTER(); nonzero = {d: n for d, n in histogram.items() if d != 0}
    top = sorted(histogram.items(), key=lambda kv: (-kv[1], kv[0]))[:16]
    return {"observations": observations, "outer_elapsed_ms": round((ended - start) / 1_000_000, 3), "distinct_values_if_deltas_only": len(histogram),
            "zero_delta_count": histogram.get(0, 0), "nonzero_delta_count": sum(nonzero.values()), "negative_delta_count": sum(n for d, n in nonzero.items() if d < 0),
            "min_nonzero_delta_ns": min(nonzero) if nonzero else None, "max_delta_ns": max(histogram) if histogram else None,
            "nonzero_delta_histogram_ns": {str(d): n for d, n in sorted(nonzero.items())}, "top_delta_histogram_ns": {str(d): n for d, n in top},
            "note": "Deltas of consecutive calls in this process; histogram bounded by observed distinct timedelta values only."}


def _overhead(clock, *, n: int = 500_000, trials: int = 9) -> dict:
    samples = []
    for _ in range(trials):
        gc.collect(); start = OUTER()
        for _i in range(n):
            clock()
        end = OUTER(); samples.append((end - start) / n)
    return {"batch_calls": n, "trials": trials, "raw_ns_per_call_including_python_loop": [round(x, 3) for x in samples],
            "median_ns_per_call_including_python_loop": round(statistics.median(samples), 3), "min": round(min(samples), 3), "max": round(max(samples), 3)}


def main() -> int:
    clocks = {"monotonic_ns": time.monotonic_ns, "perf_counter_ns": time.perf_counter_ns}
    result = {"schema": "mediastudio.phase1847c3.stage_s2.clock_review.v1", "scope": "Read-only microbenchmark/design input only. No production timebase change; no new300s run; perf_counter_ns is a candidate needing independent validation, not a newly accepted acceptance baseline.",
              "observed_utc": datetime.now(timezone.utc).isoformat(), "python": sys.version.split()[0], "os": platform.platform(), "logic_cpus": os.cpu_count(),
              "outer_timing_clock_for_both_measurements": "time.perf_counter_ns", "clock_info": {name: {k: getattr(time.get_clock_info(name.removesuffix("_ns")), k) for k in ("implementation", "monotonic", "adjustable", "resolution")} for name in clocks}, "resolution": {}, "overhead": {}, "noop_python_loop": None}
    # Avoid measuring the monotonic clock's coarse tick through itself: outer perf is used for both.
    gc.collect(); n0 = 500_000; raws = []
    for _ in range(9):
        start = OUTER()
        for _i in range(n0): pass
        end = OUTER(); raws.append((end - start) / n0)
    result["noop_python_loop"] = {"median_ns_per_iteration": round(statistics.median(raws), 3), "raw": [round(x, 3) for x in raws]}
    for name, clock in clocks.items():
        result["resolution"][name] = _resolution(clock); result["overhead"][name] = _overhead(clock)
        print(name, "resolution nonzeros", result["resolution"][name]["nonzero_delta_count"], "min/max", result["resolution"][name]["min_nonzero_delta_ns"], result["resolution"][name]["max_delta_ns"], "ns/call", result["overhead"][name]["median_ns_per_call_including_python_loop"], flush=True)
    result["interpretation_limits"] = ["Microbenchmark is short/within one process and does not by itself validate a new long-run or cross-process acceptance clock.", "Overhead values include Python loop cost; see noop baseline. No drift/thermal/frequency-switch test was run.", "Actual monotonic_ns quantization motivated a separate candidate-clock validation, not a silent replacement."]
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("sha256", hashlib.sha256(OUT.read_bytes()).hexdigest(), "bytes", OUT.stat().st_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
