"""Read-only Windows process resource sampler for Stage S verification only."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import threading
import time
from typing import Any


if os.name == "nt":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)

    class _FILETIME(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    class _PMC(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD), ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD),
        ]

    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]; _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]; _k32.CloseHandle.restype = wintypes.BOOL
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME)]; _k32.GetProcessTimes.restype = wintypes.BOOL
    _k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]; _k32.GetProcessHandleCount.restype = wintypes.BOOL
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]; _k32.GetExitCodeProcess.restype = wintypes.BOOL
    _psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]; _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]; _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]; _k32.Thread32First.restype = wintypes.BOOL
    _k32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]; _k32.Thread32Next.restype = wintypes.BOOL

    def _ft(value: _FILETIME) -> int:
        return (int(value.high) << 32) | int(value.low)

    def _count_threads(pid: int) -> int | None:
        snap = _k32.CreateToolhelp32Snapshot(0x4, 0)
        if snap in (None, 0, wintypes.HANDLE(-1).value):
            return None
        count = 0
        try:
            entry = _THREADENTRY32(); entry.dwSize = ctypes.sizeof(_THREADENTRY32)
            ok = _k32.Thread32First(snap, ctypes.byref(entry))
            while ok:
                if int(entry.th32OwnerProcessID) == pid: count += 1
                ok = _k32.Thread32Next(snap, ctypes.byref(entry))
        finally:
            _k32.CloseHandle(snap)
        return count

    def query_process(pid: int) -> dict[str, Any] | None:
        # QUERY_LIMITED_INFORMATION | QUERY_INFORMATION | VM_READ for same-user processes.
        handle = _k32.OpenProcess(0x1000 | 0x0400 | 0x0010, False, int(pid))
        if not handle:
            return None
        try:
            creation = _FILETIME(); exit_t = _FILETIME(); kernel = _FILETIME(); user = _FILETIME()
            if not _k32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel), ctypes.byref(user)):
                return None
            cpu = (_ft(kernel) + _ft(user)) / 10_000_000.0
            pmc = _PMC(); pmc.cb = ctypes.sizeof(_PMC)
            if not _psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                return None
            handles = wintypes.DWORD()
            handles_ok = bool(_k32.GetProcessHandleCount(handle, ctypes.byref(handles)))
            exit_code = wintypes.DWORD()
            exit_ok = bool(_k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)))
            exited = bool(exit_ok and int(exit_code.value) != 259)  # STILL_ACTIVE
            return {
                "cpu_seconds": round(cpu, 6),
                "rss_mb": round(int(pmc.WorkingSetSize) / 1_048_576.0, 3),
                "peak_rss_mb": round(int(pmc.PeakWorkingSetSize) / 1_048_576.0, 3),
                "os_threads": _count_threads(int(pid)),
                "os_handles": int(handles.value) if handles_ok else None,
                "exited": exited, "exit_code": int(exit_code.value) if exit_ok else None,
            }
        finally:
            _k32.CloseHandle(handle)
else:
    def query_process(pid: int) -> dict[str, Any] | None:
        raise RuntimeError("Stage S resource sampler currently supports Windows read-only APIs only")


class ProcessResourceSampler(threading.Thread):
    """Low-frequency read-only sampler for current host + one inspected process."""

    def __init__(self, worker_pid: int, *, interval_s: float, lease_path: Path | None = None, t0_ns: int | None = None, label: str = "") -> None:
        super().__init__(name=f"StageSResource-{worker_pid}", daemon=True)
        self.worker_pid = int(worker_pid); self.host_pid = os.getpid(); self.interval_s = float(interval_s); self.lease_path = lease_path
        self.t0_ns = time.monotonic_ns() if t0_ns is None else int(t0_ns); self.label = label
        self._stop_event = threading.Event(); self.samples: list[dict[str, Any]] = []

    def _record(self) -> None:
        now = time.monotonic_ns(); host = query_process(self.host_pid); worker = query_process(self.worker_pid)
        alive = bool(worker is not None and not worker.get("exited", True))
        item: dict[str, Any] = {"offset_ms": round((now - self.t0_ns) / 1_000_000, 3), "monotonic_ns": now,
            "host_cpu_seconds": None if host is None else host["cpu_seconds"], "host_rss_mb": None if host is None else host["rss_mb"],
            "host_peak_rss_mb": None if host is None else host["peak_rss_mb"], "host_os_threads": None if host is None else host["os_threads"], "host_os_handles": None if host is None else host["os_handles"],
            "worker_alive": alive, "worker_observed_exit_code": None if worker is None or not worker.get("exited", False) else worker.get("exit_code"), "worker_cpu_seconds": None if not alive else worker["cpu_seconds"], "worker_rss_mb": None if not alive else worker["rss_mb"],
            "worker_peak_rss_mb": None if not alive else worker["peak_rss_mb"], "worker_os_threads": None if not alive else worker["os_threads"], "worker_os_handles": None if not alive else worker["os_handles"],
            "python_threads": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))],
            "lease_exists": None if self.lease_path is None else self.lease_path.exists()}
        self.samples.append(item)

    def run(self) -> None:
        self._record()
        while not self._stop_event.wait(self.interval_s): self._record()

    def finish(self) -> dict[str, Any]:
        self._stop_event.set()
        if self.is_alive(): self.join(timeout=5)
        self._record()
        return self.summary()

    def summary(self) -> dict[str, Any]:
        s = self.samples; host = [x for x in s if x["host_cpu_seconds"] is not None]; worker = [x for x in s if x["worker_alive"] and x["worker_cpu_seconds"] is not None]
        def span(rows):
            if len(rows) < 2: return None
            wall = (rows[-1]["offset_ms"] - rows[0]["offset_ms"]) / 1000.0
            cpu = rows[-1]["host_cpu_seconds" if rows is host else "worker_cpu_seconds"] - rows[0]["host_cpu_seconds" if rows is host else "worker_cpu_seconds"]
            return {"observed_wall_s": round(wall, 3), "cpu_seconds_delta": round(cpu, 6), "avg_one_core_percent": round(cpu / wall * 100.0, 3) if wall > 0 else None}
        return {"label": self.label, "interval_s": self.interval_s, "sample_count": len(s), "worker_alive_sample_count": len(worker),
            "host": {"cpu": span(host), "rss_start_mb": host[0]["host_rss_mb"] if host else None, "rss_end_mb": host[-1]["host_rss_mb"] if host else None,
                     "rss_peak_sampled_mb": max((x["host_rss_mb"] for x in host if x["host_rss_mb"] is not None), default=None), "os_threads_min": min((x["host_os_threads"] for x in host if x["host_os_threads"] is not None), default=None),
                     "os_threads_max": max((x["host_os_threads"] for x in host if x["host_os_threads"] is not None), default=None), "os_handles_min": min((x["host_os_handles"] for x in host if x["host_os_handles"] is not None), default=None),
                     "os_handles_max": max((x["host_os_handles"] for x in host if x["host_os_handles"] is not None), default=None), "pcm_reader_coordinator_thread_names_final": s[-1]["python_threads"]},
            "worker": {"cpu": span(worker), "rss_first_mb": worker[0]["worker_rss_mb"] if worker else None, "rss_last_alive_sample_mb": worker[-1]["worker_rss_mb"] if worker else None,
                       "rss_peak_sampled_mb": max((x["worker_rss_mb"] for x in worker if x["worker_rss_mb"] is not None), default=None), "os_peak_working_set_mb_last_sample": worker[-1]["worker_peak_rss_mb"] if worker else None,
                       "os_threads_max": max((x["worker_os_threads"] for x in worker if x["worker_os_threads"] is not None), default=None), "os_handles_max": max((x["worker_os_handles"] for x in worker if x["worker_os_handles"] is not None), default=None),
                       "last_alive_offset_ms": worker[-1]["offset_ms"] if worker else None},
            "pcm_thread_names_present_at_any_sample": sorted({n for x in s for n in x["python_threads"]}), "lease_seen_exists": any(x["lease_exists"] for x in s), "lease_exists_final": s[-1]["lease_exists"],
            "samples": s, "note": "Read-only sampled OS counters. CPU deltas cover first..last successful sample; worker may exit between samples. RSS peak is sampled/OS peak at last alive sample."}
