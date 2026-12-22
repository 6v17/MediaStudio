#!/usr/bin/env python3
"""Stage S.3 independent qualification of time.perf_counter_ns().

Pure clock experiments only: no production/MLT/PCM imports or workers. Thresholds
come from docs/phase1847c3-stage-s3-clock-qualification-protocol.md committed
before this script was first run. No threshold is changed from results.
"""
from __future__ import annotations

from array import array
from collections import Counter
from datetime import datetime, timezone
import ctypes
from ctypes import wintypes
import gc
import hashlib
import json
import multiprocessing as mp
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import threading
import time
import traceback
import winreg

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs/evidence/phase1847c3_s3_clock_qualification.json"
PERF = time.perf_counter_ns
MONO = time.monotonic_ns
PROTOCOL_COMMIT = "a6e05e7"
PREREG = ROOT / "docs/phase1847c3-stage-s3-clock-qualification-protocol.md"

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
powrprof = ctypes.WinDLL("powrprof")


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class PROCESSOR_POWER_INFORMATION(ctypes.Structure):
    _fields_ = [("Number", wintypes.ULONG), ("MaxMhz", wintypes.ULONG), ("CurrentMhz", wintypes.ULONG), ("MhzLimit", wintypes.ULONG), ("MaxIdleState", wintypes.ULONG), ("CurrentIdleState", wintypes.ULONG)]


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [("ACLineStatus", wintypes.BYTE), ("BatteryFlag", wintypes.BYTE), ("BatteryLifePercent", wintypes.BYTE), ("SystemStatusFlag", wintypes.BYTE), ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD)]


k32.GetSystemTimePreciseAsFileTime.argtypes = [ctypes.POINTER(FILETIME)]; k32.GetSystemTimePreciseAsFileTime.restype = None
k32.QueryPerformanceCounter.argtypes = [ctypes.POINTER(ctypes.c_int64)]; k32.QueryPerformanceCounter.restype = wintypes.BOOL
k32.QueryPerformanceFrequency.argtypes = [ctypes.POINTER(ctypes.c_int64)]; k32.QueryPerformanceFrequency.restype = wintypes.BOOL
k32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(SYSTEM_POWER_STATUS)]; k32.GetSystemPowerStatus.restype = wintypes.BOOL
k32.GetCurrentProcess.restype = wintypes.HANDLE
k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]; k32.OpenProcess.restype = wintypes.HANDLE
k32.CloseHandle.argtypes = [wintypes.HANDLE]; k32.CloseHandle.restype = wintypes.BOOL
ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]; ntdll.NtSuspendProcess.restype = ctypes.c_long
ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]; ntdll.NtResumeProcess.restype = ctypes.c_long
powrprof.CallNtPowerInformation.argtypes = [wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG]; powrprof.CallNtPowerInformation.restype = wintypes.LONG


def _ft_ns() -> int:
    f = FILETIME(); k32.GetSystemTimePreciseAsFileTime(ctypes.byref(f)); return ((int(f.dwHighDateTime) << 32) | int(f.dwLowDateTime)) * 100


def _qpc_ticks() -> int:
    v = ctypes.c_int64(); ok = k32.QueryPerformanceCounter(ctypes.byref(v))
    if not ok: raise OSError("QueryPerformanceCounter failed")
    return int(v.value)


_QPC_FREQ = ctypes.c_int64(); k32.QueryPerformanceFrequency(ctypes.byref(_QPC_FREQ)); QPC_FREQUENCY = int(_QPC_FREQ.value)


def _qpc_ns(ticks: int) -> int:
    return ticks * 1_000_000_000 // QPC_FREQUENCY


def power_snapshot() -> dict:
    n = os.cpu_count() or 1; buf = (PROCESSOR_POWER_INFORMATION * n)()
    rc = int(powrprof.CallNtPowerInformation(11, None, 0, ctypes.byref(buf), ctypes.sizeof(buf)))
    currents = [int(x.CurrentMhz) for x in buf] if rc == 0 else []; maxima = [int(x.MaxMhz) for x in buf] if rc == 0 else []
    b = SYSTEM_POWER_STATUS(); ok = bool(k32.GetSystemPowerStatus(ctypes.byref(b)))
    return {"perf_ns": PERF(), "cpu_current_mhz": currents, "cpu_max_mhz": maxima, "cpu_current_mhz_min": min(currents) if currents else None, "cpu_current_mhz_max": max(currents) if currents else None,
            "power_information_rc": rc, "power_status_ok": ok, "ac_line_status": int(b.ACLineStatus) if ok else None, "battery_flag": int(b.BatteryFlag) if ok else None, "battery_percent": int(b.BatteryLifePercent) if ok else None, "battery_life_time_s": int(b.BatteryLifeTime) if ok else None}


def _cpu_name() -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k: return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
    except Exception: return None


def _power_scheme() -> dict:
    try:
        p = subprocess.run(["powercfg", "/getactivescheme"], capture_output=True, timeout=10)
        text = p.stdout.decode("utf-8", "replace").strip() or p.stdout.decode("mbcs", "replace").strip()
        return {"returncode": p.returncode, "text": text[-300:]}
    except Exception as exc: return {"error": f"{type(exc).__name__}: {exc}"}


def _metadata() -> dict:
    return {"python": sys.version, "python_implementation": platform.python_implementation(), "executable_basename": Path(sys.executable).name, "platform": platform.platform(), "machine": platform.machine(), "os_cpu_count": os.cpu_count(),
            "cpu": _cpu_name(), "clock_info": {n.removesuffix("_ns"): {k: getattr(time.get_clock_info(n.removesuffix("_ns")), k) for k in ("implementation", "monotonic", "adjustable", "resolution")} for n in ("perf_counter_ns", "monotonic_ns")},
            "qpc_frequency": QPC_FREQUENCY, "qpc_nominal_ns_per_tick": 1_000_000_000 / QPC_FREQUENCY, "power_scheme": _power_scheme(), "power_initial": power_snapshot(), "protocol_sha256": hashlib.sha256(PREREG.read_bytes()).hexdigest(), "pre_registration_commit": PROTOCOL_COMMIT}


def _percentiles_from_hist(hist: Counter, total: int | None = None, qs=(0.5, 0.95, 0.99)) -> dict:
    total = total if total is not None else sum(hist.values()); out = {"count": total, "min": min(hist) if hist else None, "max": max(hist) if hist else None}
    for q in qs:
        if total == 0: name = f"p{q*100:g}"; out[name] = None; continue
        target = max(1, int(-(-q * total // 1)))  # nearest rank ceil(q*N)
        acc = 0
        for v in sorted(hist):
            acc += hist[v]
            if acc >= target: out[f"p{q*100:g}"] = int(v); break
    out["mean"] = sum(v * n for v, n in hist.items()) / total if total else None
    return out


def c1_resolution(duration_s=1.0) -> dict:
    start = PERF(); prev = PERF(); hist = Counter(); n = 0; negative = 0
    while PERF() - start < int(duration_s * 1e9):
        v = PERF(); d = v - prev; hist[d] += 1; n += 1; negative += d < 0; prev = v
    nonzero = Counter({d: c for d, c in hist.items() if d > 0}); nz = _percentiles_from_hist(nonzero, sum(nonzero.values()))
    elapsed = PERF() - start
    return {"duration_elapsed_ns": elapsed, "observations": n, "zero_delta_count": hist.get(0, 0), "negative_delta_count": negative, "min_nonzero_delta_ns": min(nonzero) if nonzero else None, "p99_nonzero_delta_ns": nz.get("p99"), "max_delta_ns": max(hist), "nonzero_delta_top20": [[int(d), int(c)] for d, c in sorted(nonzero.items(), key=lambda kv: (-kv[1], kv[0]))[:20]],
            "criteria": {"observations_ge_1m": n >= 1_000_000, "negative_zero": negative == 0, "zero_delta_zero": hist.get(0, 0) == 0, "min_nonzero_le_1000ns": bool(nonzero) and min(nonzero) <= 1000, "p99_nonzero_le_5000ns": nz.get("p99") is not None and nz["p99"] <= 5000}}


def _roundtrip_hist(target, n: int, outer=PERF, hist=None) -> Counter:
    a = array("Q", [0]) * n
    for i in range(n):
        s = outer(); target(); a[i] = outer() - s
    return Counter(a)


def _batch_mean(target, n=500_000) -> int:
    start = PERF()
    for _ in range(n): target()
    return PERF() - start


def c9_solo() -> dict:
    out = {"ns_per_roundtrip_hist_sample": {}, "batch_ns_per_call_mean": {}}
    for name, target in (("perf_counter_ns", PERF), ("monotonic_ns", MONO)):
        gc.collect(); hist = _roundtrip_hist(target, 200_000)
        stats = _percentiles_from_hist(hist)
        out["ns_per_roundtrip_hist_sample"][name] = stats
        total = _batch_mean(target); out["batch_ns_per_call_mean"][name] = round(total / 500_000, 3)
    # noop baseline
    start = PERF()
    for _ in range(500_000): pass
    out["python_noop_ns_per_iteration"] = round((PERF() - start) / 500_000, 3)
    p = out["ns_per_roundtrip_hist_sample"]["perf_counter_ns"]
    out["criteria"] = {"p50_le_1000ns": p["p50"] <= 1000, "p99_le_5000ns": p["p99"] <= 5000, "batch_mean_le_500ns": out["batch_ns_per_call_mean"]["perf_counter_ns"] <= 500}
    return out


def _burners(n: int) -> list[subprocess.Popen]:
    return [subprocess.Popen([sys.executable, "-c", "while True: pass"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) for _ in range(n)]


def _stop_burners(procs) -> list[int]:
    codes = []
    for p in procs:
        if p.poll() is None: p.terminate()
    for p in procs:
        try: p.wait(timeout=3)
        except subprocess.TimeoutExpired: p.kill(); p.wait(timeout=3)
        codes.append(p.returncode)
    return codes


def c9_loaded() -> dict:
    procs = _burners(8); time.sleep(0.5); hist = Counter(); before = power_snapshot(); started = PERF()
    for _ in range(16): hist += _roundtrip_hist(PERF, 100_000)
    ended = PERF(); after = power_snapshot(); codes = _stop_burners(procs)
    p = _percentiles_from_hist(hist); out = {"burner_processes": 8, "bursts": 16, "calls_per_burst": 100_000, "sample_count": p["count"], "started_offset_ns": started, "ended_offset_ns": ended, "elapsed_ns": ended - started, "roundtrip_ns": p, "power_before": before, "power_after": after, "burner_returncodes": codes}
    out["criteria"] = {"p50_le_2000ns": p["p50"] <= 2000, "p95_le_20000ns": p["p95"] <= 20000, "p99_le_100000ns": p["p99"] <= 100000, "count_ge_1m": p["count"] >= 1_000_000}
    return out


def c5_sleep() -> dict:
    rows = []
    for requested in (1, 15, 50, 250, 1000):
        for _ in range(3):
            a = PERF(); time.sleep(requested / 1000.0); b = PERF(); rows.append({"requested_ms": requested, "elapsed_ns": b - a, "after_ge_before": b >= a, "at_least_requested": b - a >= requested * 1_000_000})
    return {"trials": rows, "criteria": {"positive": all(x["elapsed_ns"] > 0 for x in rows), "nonnegative": all(x["after_ge_before"] for x in rows), "at_least_requested": all(x["at_least_requested"] for x in rows)}}


def _suspend_helper() -> int:
    import sys
    before = PERF(); print(json.dumps({"before_ns": before}), flush=True); sys.stdin.readline(); after = PERF(); print(json.dumps({"after_ns": after, "elapsed_ns": after - before}), flush=True); return 0


def c5_process_suspend() -> dict:
    rows = []
    for i in range(3):
        p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--suspend-helper"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        before = json.loads(p.stdout.readline())["before_ns"]; parent_before = PERF(); h = k32.OpenProcess(0x0800, False, p.pid)
        if not h: raise OSError(f"OpenProcess failed {ctypes.get_last_error()}")
        try:
            sr = int(ntdll.NtSuspendProcess(h)); time.sleep(0.5); rr = int(ntdll.NtResumeProcess(h))
        finally: k32.CloseHandle(h)
        p.stdin.write("resume\n"); p.stdin.flush(); got = json.loads(p.stdout.readline()); parent_after = PERF(); p.stdin.close(); p.wait(timeout=5)
        rows.append({"trial": i, "before_ns": before, "after_ns": got["after_ns"], "elapsed_ns": got["elapsed_ns"], "parent_before_ns": parent_before, "parent_after_ns": parent_after, "suspend_status": sr, "resume_status": rr, "child_rc": p.returncode,
                     "child_before_le_parent_before": before <= parent_before, "child_after_between_parent": parent_before <= got["after_ns"] <= parent_after, "nonnegative": got["after_ns"] >= before, "elapsed_400_to_5000ms": 400_000_000 <= got["elapsed_ns"] <= 5_000_000_000})
    return {"trials": rows, "criteria": {"all_status_zero": all(x["suspend_status"] == 0 and x["resume_status"] == 0 for x in rows), "all_brackets": all(x["child_before_le_parent_before"] and x["child_after_between_parent"] for x in rows), "all_duration_bounds": all(x["nonnegative"] and x["elapsed_400_to_5000ms"] for x in rows), "all_child_rc0": all(x["child_rc"] == 0 for x in rows)}}


def _thread_sample(stop: threading.Event, idx: int, out: list) -> None:
    previous = PERF(); first = previous; count = 1; negative = 0; zero = 0
    while not stop.is_set():
        v = PERF(); d = v - previous; count += 1; negative += d < 0; zero += d == 0; previous = v
    out[idx] = {"count": count, "negative": negative, "zero": zero, "first_ns": first, "last_ns": previous}


def _thread_ping(start_ev: threading.Event, done_ev: threading.Event, out: list, n: int) -> None:
    for i in range(n):
        start_ev.wait(); start_ev.clear(); out.append(PERF()); done_ev.set()


def c3_threads() -> dict:
    stop = threading.Event(); out = [None] * 8; threads = [threading.Thread(target=_thread_sample, args=(stop, i, out), name=f"ClockThread-{i}") for i in range(8)]
    start = PERF()
    for t in threads: t.start()
    time.sleep(5.0); main_stop = PERF(); stop.set()
    for t in threads: t.join()
    end = PERF(); rows = [{"thread": f"ClockThread-{i}", **out[i], "first_ge_start": out[i]["first_ns"] >= start, "last_le_end": out[i]["last_ns"] <= end} for i in range(8)]
    # Explicit happens-before handoffs main->thread.
    go = threading.Event(); done = threading.Event(); values = []; worker = threading.Thread(target=_thread_ping, args=(go, done, values, 5000)); worker.start(); brackets = []
    for _ in range(5000):
        t0 = PERF(); go.set(); done.wait(); t1 = PERF(); done.clear(); brackets.append((t0, t1))
    worker.join(); violations = sum(not (a <= v <= b) for (a, b), v in zip(brackets, values))
    return {"sampling": rows, "sampling_start_ns": start, "sampling_stop_request_ns": main_stop, "sampling_end_ns": end, "handoffs": {"count": len(values), "violations": violations}, "criteria": {"count_ge_1": all(x["count"] >= 1 for x in rows), "negative_zero": all(x["negative"] == 0 for x in rows), "within_bracket": all(x["first_ge_start"] and x["last_le_end"] for x in rows), "handoff_zero_violations": violations == 0 and len(values) == 5000}}


def _mp_sampler(start_ev, stop_ev, conn) -> None:
    start_ev.wait(); previous = PERF(); first = previous; count = 1; negative = 0; zero = 0
    while not stop_ev.is_set():
        v = PERF(); d = v - previous; count += 1; negative += d < 0; zero += d == 0; previous = v
    conn.send({"count": count, "negative": negative, "zero": zero, "first_ns": first, "last_ns": previous, "pid": os.getpid()})


def _mp_ping(conn) -> None:
    conn.send("ready")
    while True:
        msg = conn.recv()
        if msg is None: break
        conn.send(PERF())


def c4_processes() -> dict:
    ctx = mp.get_context("spawn"); start_ev = ctx.Event(); stop_ev = ctx.Event(); parents = []; procs = []
    for _ in range(4):
        recv, send = ctx.Pipe(duplex=False); p = ctx.Process(target=_mp_sampler, args=(start_ev, stop_ev, send)); p.start(); parents.append(recv); procs.append(p)
    start = PERF(); start_ev.set(); time.sleep(3.0); stop_req = PERF(); stop_ev.set(); rows = [recv.recv() for recv in parents]
    for p in procs: p.join(timeout=10)
    end = PERF()
    for r in rows: r.update({"first_ge_start": r["first_ns"] >= start, "last_le_end": r["last_ns"] <= end})
    parent, child = ctx.Pipe(); worker = ctx.Process(target=_mp_ping, args=(child,)); worker.start(); ready = parent.recv(); values = []; brackets = []
    for i in range(1000):
        t0 = PERF(); parent.send(i); child_value = parent.recv(); t1 = PERF(); values.append(child_value); brackets.append((t0, t1))
    parent.send(None); worker.join(timeout=10); parent.close(); child.close()
    violations = sum(not (a <= v <= b) for (a, b), v in zip(brackets, values))
    return {"sampling": rows, "sampling_start_ns": start, "sampling_stop_request_ns": stop_req, "sampling_end_ns": end, "all_exitcodes": [p.exitcode for p in procs],
            "handoffs": {"count": len(values), "violations": violations, "ready": ready, "worker_exitcode": worker.exitcode}, "criteria": {"all_started_and_completed": all(r["count"] >= 1 for r in rows) and all(p.exitcode == 0 for p in procs), "negative_zero": all(r["negative"] == 0 for r in rows), "within_parent_bracket": all(r["first_ge_start"] and r["last_le_end"] for r in rows), "handoff_zero_violations": violations == 0 and len(values) == 1000 and worker.exitcode == 0}}


def c2_c6_c7_c8_long(duration_s=120.0) -> dict:
    rows = []; start = PERF(); next_sample = start; burners = []; load_start_ns = None; load_stop_ns = None; load_codes = None
    while True:
        now = PERF()
        if now - start >= int(duration_s * 1e9): break
        if load_start_ns is None and now - start >= 20_000_000_000:
            burners = _burners(8); load_start_ns = PERF()
        if load_start_ns is not None and load_stop_ns is None and now - start >= 80_000_000_000:
            load_stop_ns = PERF(); load_codes = _stop_burners(burners)
        if next_sample <= now:
            perf = PERF(); ref = _ft_ns(); qticks = _qpc_ticks(); mono = MONO(); ps = power_snapshot()
            rows.append({"perf_ns": perf, "precise_filetime_ns": ref, "raw_qpc_ticks": qticks, "monotonic_ns": mono, "cpu_current_mhz_min": ps["cpu_current_mhz_min"], "cpu_current_mhz_max": ps["cpu_current_mhz_max"], "ac_line_status": ps["ac_line_status"], "battery_percent": ps["battery_percent"]})
            next_sample += 250_000_000
            if next_sample < now: next_sample = now + 250_000_000
        remaining = (next_sample - PERF()) / 1e9
        if remaining > 0: time.sleep(min(remaining, 0.25))
    end = PERF()
    if burners and load_stop_ns is None: load_stop_ns = PERF(); load_codes = _stop_burners(burners)
    perf_elapsed = rows[-1]["perf_ns"] - rows[0]["perf_ns"]; ref_elapsed = rows[-1]["precise_filetime_ns"] - rows[0]["precise_filetime_ns"]
    qpc_elapsed = _qpc_ns(rows[-1]["raw_qpc_ticks"] - rows[0]["raw_qpc_ticks"]); mono_elapsed = rows[-1]["monotonic_ns"] - rows[0]["monotonic_ns"]
    perf_deltas = [b["perf_ns"] - a["perf_ns"] for a, b in zip(rows, rows[1:])]; ref_deltas = [b["precise_filetime_ns"] - a["precise_filetime_ns"] for a, b in zip(rows, rows[1:])]; mono_deltas = [b["monotonic_ns"] - a["monotonic_ns"] for a, b in zip(rows, rows[1:])]
    interval_diffs = [p - r for p, r in zip(perf_deltas, ref_deltas)]; max_abs_interval = max(abs(x) for x in interval_diffs); drift_ns = perf_elapsed - ref_elapsed; ppm = drift_ns / ref_elapsed * 1_000_000
    freqs = sorted({v for row in rows for v in (row["cpu_current_mhz_min"], row["cpu_current_mhz_max"]) if v is not None}); ac_values = sorted({row["ac_line_status"] for row in rows if row["ac_line_status"] is not None}); batt = sorted({row["battery_percent"] for row in rows if row["battery_percent"] is not None})
    result = {"planned_duration_s": duration_s, "start_ns": start, "end_ns": end, "wall_elapsed_ns": end - start, "sample_count": len(rows), "sample_period_nominal_ns": 250_000_000, "samples": rows,
              "perf_elapsed_ns": perf_elapsed, "reference_wall_elapsed_ns": ref_elapsed, "qpc_elapsed_ns": qpc_elapsed, "monotonic_elapsed_ns": mono_elapsed,
              "drift_vs_reference_ns": drift_ns, "drift_ppm": ppm, "max_abs_interval_diff_ns": max_abs_interval, "perf_negative_deltas": sum(d < 0 for d in perf_deltas), "perf_zero_deltas": sum(d == 0 for d in perf_deltas), "ref_negative_deltas": sum(d < 0 for d in ref_deltas), "mono_negative_deltas": sum(d < 0 for d in mono_deltas),
              "ref_elapsed_minus_perf_duration": ref_elapsed - perf_elapsed, "raw_qpc_minus_perf_elapsed_ns": qpc_elapsed - perf_elapsed,
              "load": {"burners": 8, "start_offset_ns": None if load_start_ns is None else load_start_ns - start, "stop_offset_ns": None if load_stop_ns is None else load_stop_ns - start, "returncodes": load_codes, "samples_with_load": sum(1 for r in rows if load_start_ns is not None and load_start_ns <= r["perf_ns"] <= (load_stop_ns or end))},
              "observed": {"cpu_current_mhz_values": freqs, "cpu_current_mhz_min": min(freqs) if freqs else None, "cpu_current_mhz_max": max(freqs) if freqs else None, "ac_line_status_values": ac_values, "battery_percent_values": batt, "final_power": power_snapshot()}}
    # C2 requires the long RUN to last >=120s. The full run is start..end;
    # first..last sample spans only119.75s at4Hz and is retained separately.
    result["criteria_c2"] = {"run_elapsed_ge_120s": (end - start) >= 120_000_000_000, "sampled_span_ns": perf_elapsed, "perf_negative_zero": sum(d < 0 for d in perf_deltas) == 0, "perf_nonzero": all(d > 0 for d in perf_deltas), "ended_after_started": rows[-1]["perf_ns"] > rows[0]["perf_ns"]}
    result["criteria_c6"] = {"load_observed": result["load"]["samples_with_load"] >= 10 and load_codes is not None and all(c != 0 for c in load_codes), "negative_zero_including_load": sum(d < 0 for d in perf_deltas) == 0}
    result["criteria_c8"] = {"drift_abs_le_5ms": abs(drift_ns) <= 5_000_000, "drift_abs_ppm_le_50": abs(ppm) <= 50, "max_interval_diff_le_2ms": max_abs_interval <= 2_000_000, "qpc_perf_abs_le_1ms": abs(qpc_elapsed - perf_elapsed) <= 1_000_000, "elapsed_ge_60s": perf_elapsed >= 60_000_000_000, "ref_no_backward": sum(d < 0 for d in ref_deltas) == 0}
    return result


def main() -> int:
    if "--suspend-helper" in sys.argv: return _suspend_helper()
    if "--run" not in sys.argv:
        print("Use --run to execute the pre-registered Stage S.3 clock qualification"); return 2
    report = {"schema": "mediastudio.phase1847c3.stage_s3.clock_qualification.v1", "status": "running", "started_utc": datetime.now(timezone.utc).isoformat(), "protocol_commit": PROTOCOL_COMMIT, "metadata": _metadata(), "results": {}}
    try:
        print("C1 resolution", flush=True); report["results"]["C1_single_thread_resolution"] = c1_resolution(); print("C9 solo", flush=True); report["results"]["C9_solo_overhead"] = c9_solo(); print("C5 sleep", flush=True); report["results"]["C5_sleep"] = c5_sleep(); print("C5 suspend", flush=True); report["results"]["C5_process_suspend"] = c5_process_suspend(); print("C3 threads", flush=True); report["results"]["C3_threads"] = c3_threads(); print("C4 processes", flush=True); report["results"]["C4_processes"] = c4_processes(); print("C9 loaded", flush=True); report["results"]["C9_loaded_overhead"] = c9_loaded(); print("C2/C6/C7/C8 120s drift/load", flush=True); report["results"]["C2_C6_C7_C8_long"] = c2_c6_c7_c8_long(120.0)
        gates = {"C1": all(report["results"]["C1_single_thread_resolution"]["criteria"].values()), "C3": all(report["results"]["C3_threads"]["criteria"].values()), "C4": all(report["results"]["C4_processes"]["criteria"].values()),
                 "C5_sleep": all(report["results"]["C5_sleep"]["criteria"].values()), "C5_suspend": all(report["results"]["C5_process_suspend"]["criteria"].values()), "C6": all(report["results"]["C2_C6_C7_C8_long"]["criteria_c6"].values()),
                 "C8": all(report["results"]["C2_C6_C7_C8_long"]["criteria_c8"].values()), "C9_solo": all(report["results"]["C9_solo_overhead"]["criteria"].values()), "C9_loaded": all(report["results"]["C9_loaded_overhead"]["criteria"].values())}
        required = {"C2": all(report["results"]["C2_C6_C7_C8_long"]["criteria_c2"].values()), **gates}
        observed_freq_change = len(report["results"]["C2_C6_C7_C8_long"]["observed"]["cpu_current_mhz_values"]) > 1
        report["verdict"] = {"required_checks": required, "required_all_pass": all(required.values()), "observed_frequency_change_during_qualification": observed_freq_change, "observed_ac_transition": len(report["results"]["C2_C6_C7_C8_long"]["observed"]["ac_line_status_values"]) > 1, "system_suspend_exercised": False,
                             "authorization": "LIMITED_VERIFICATION_LAYER_CANDIDATE_FOR_NEXT_STAGE_CONTROLLED_TRIALS" if all(required.values()) else "NOT_AUTHORIZED", "restrictions": ["Same host/Windows/Python, AC/power scheme/current thermal-power state; no claim for battery transition or OS S3/S0 suspend-resume (not exercised).", "Not authorized as production playback clock or proof that RT-UNDERRUN-v2 gate is validated; no old gate/default change.", "Only perf_counter_ns event-clock candidate; next stage must still validate coherent bracket, minimal telemetry overhead and deterministic matrix."]}
        report["ended_utc"] = datetime.now(timezone.utc).isoformat(); report["duration_observed_ns"] = time.perf_counter_ns() - report["metadata"]["power_initial"]["perf_ns"]; report["status"] = "complete" if all(required.values()) else "failed_required_gate"
    except BaseException as exc:
        report["status"] = "error"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-4000:]
    OUT.parent.mkdir(parents=True, exist_ok=True); OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"out": str(OUT.relative_to(ROOT)), "status": report["status"], "verdict": report.get("verdict"), "error": report.get("error")}, ensure_ascii=False), flush=True)
    return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
