#!/usr/bin/env python3
"""Record this machine/Python's actual time.monotonic_ns granularity (read-only)."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]; out = ROOT / "docs/evidence/phase1847c3_s1_clock_probe.json"
values = []; perf_start = time.perf_counter_ns()
while time.perf_counter_ns() - perf_start < 600_000_000:
    values.append(time.monotonic_ns()); time.sleep(0.00005)
perf_end = time.perf_counter_ns()
deltas = [b - a for a, b in zip(values, values[1:])]; hist = Counter(d for d in deltas if d)
report = {"schema": "mediastudio.phase1847c3.stage_s1.clock_probe.v1", "clock": "time.monotonic_ns", "reference_elapsed_clock": "time.perf_counter_ns", "elapsed_perf_counter_ms": round((perf_end - perf_start) / 1_000_000, 3),
          "observations": len(values), "distinct_clock_values": len(set(values)), "zero_delta_pairs": deltas.count(0), "nonzero_delta_histogram_ns": {str(k): v for k, v in sorted(hist.items())}, "min_nonzero_delta_ns": min(hist) if hist else None,
          "max_delta_ns": max(deltas) if deltas else None, "sample_first_ten_ns": values[:10], "note": "Observed clock quantization can make one nominal consumer read cross a tick and expose one-tick planned deficit even when data was already buffered. This measures clock granularity only, not production performance."}
out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({k: report[k] for k in report if k not in ("sample_first_ten_ns",)})); print("sha256", hashlib.sha256(out.read_bytes()).hexdigest())
