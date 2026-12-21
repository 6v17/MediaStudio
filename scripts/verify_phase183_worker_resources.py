#!/usr/bin/env python3
"""Batch 1 verification: real memory samples and Session lifetime counters.

This verifies the formal preview modules, not TimelineHost and not the old
experiment harness. It writes docs/evidence/phase183_batch1_resources.json.
"""
from __future__ import annotations
import ctypes
from ctypes import wintypes
from copy import deepcopy
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
from mediastudio.core.editing import apply_clip_edit
from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import MltProjectSession
from mediastudio.preview import PreviewSessionCoordinator, TransactionState

BASE = ROOT / "samples/phase12"


class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


def rss_mb() -> float:
    counters = PMC(); counters.cb = ctypes.sizeof(PMC)
    fn = ctypes.windll.kernel32.K32GetProcessMemoryInfo
    fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]; fn.restype = wintypes.BOOL
    if not fn(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise OSError("K32GetProcessMemoryInfo failed")
    return round(counters.WorkingSetSize / 1048576, 2)


def pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def wait_sampling(predicate, phase: str, samples: list[dict], timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        samples.append({"phase": phase, "working_set_mb": rss_mb()})
        if predicate():
            return
        pump(10)
    raise AssertionError(f"timeout waiting for {phase}")


def snapshot(project: Project) -> str:
    return json.dumps(project.to_dict())


def move(project: Project, start: int) -> Project:
    candidate, ok = apply_clip_edit(project, project.active_sequence_id, {"type": "moveClip", "clipId": "clip_v3", "timelineStart": start})
    if not ok:
        raise AssertionError("test candidate did not change")
    return candidate


def main() -> int:
    app = QCoreApplication.instance() or QCoreApplication([])
    project = Project.load(BASE / "phase12_demo.project.json", check_files=True)
    samples: list[dict] = []; finished: list[dict] = []; activations: list[dict] = []
    c = PreviewSessionCoordinator(deepcopy(project), base_dir=str(BASE), preview_width=640)
    c.transactionFinished.connect(finished.append); c.sessionActivated.connect(activations.append)
    wait_sampling(lambda: c.worker_available, "startup_initial_session", samples, 20)
    pump(100); baseline = rss_mb(); samples.append({"phase": "idle_after_startup", "working_set_mb": baseline})
    candidate_rss: list[dict] = []
    phases = []
    current = deepcopy(project)
    try:
        for index in range(5):
            candidate = move(current, 180 if index % 2 == 0 else 60)
            before_finishes = len(finished); before_activations = len(activations)
            def commit_handler(descriptor, candidate_rss=candidate_rss):
                # Both Sessions are still live here: the candidate is validated, old current not yet closed.
                r = rss_mb(); candidate_rss.append({"transaction_revision": descriptor.candidate_revision, "working_set_mb": r, "note": "inside validated commit handler, before activation/old close"})
            accepted = c.propose_transaction(snapshot(candidate), base_revision=index + 1, validation_frame=75, commit_handler=commit_handler)
            assert accepted["ok"], accepted
            wait_sampling(lambda: len(finished) > before_finishes, f"success_{index + 1}_commit", samples)
            assert finished[-1]["status"] == "committed"
            wait_sampling(lambda: len(activations) > before_activations and c.state == TransactionState.IDLE, f"success_{index + 1}_activation_idle", samples)
            pump(60); phases.append({"step": f"success_{index + 1}", "status": "committed", "activation": {k: activations[-1].get(k) for k in ("sessions_created", "sessions_closed", "live_sessions", "max_live_sessions", "old_session_closed", "old_close_ms")}, "rss_after_idle_mb": rss_mb()})
            current = candidate
        pump(300); after_successes = rss_mb(); samples.append({"phase": "after_5_successes_idle", "working_set_mb": after_successes})
        # Candidate Session exists then fails validation render (real MLT compile, synthetic render exception only).
        original_render = MltProjectSession.render
        def fail_validation_render(self, position, width=None, height=None):
            raise RuntimeError("resource verification synthetic validation render failure")
        MltProjectSession.render = fail_validation_render
        try:
            before_finished = len(finished)
            accepted = c.propose_transaction(snapshot(move(current, 60)), base_revision=6, validation_frame=75, commit_handler=lambda _: None)
            assert accepted["ok"]
            wait_sampling(lambda: len(finished) > before_finished, "candidate_render_rejected", samples)
            assert finished[-1]["status"] == "rejected" and finished[-1]["code"] == "preview_failed"
            rejected_detail = finished[-1]["worker_detail"]
            assert rejected_detail["candidate_closed"] is True and rejected_detail["live_sessions"] == 1
        finally:
            MltProjectSession.render = original_render
        pump(300); after_rejected = rss_mb(); samples.append({"phase": "after_rejected_candidate_released", "working_set_mb": after_rejected})
        phases.append({"step": "render_validation_rejected", "status": "rejected", "worker_after_reject": {k: rejected_detail.get(k) for k in ("sessions_created", "sessions_closed", "live_sessions", "max_live_sessions", "candidate_closed")}, "rss_after_idle_mb": after_rejected})
        # Commit callback error after validation: candidate must still be explicitly discarded.
        before_finished = len(finished)
        def fail_commit(_):
            raise RuntimeError("resource verification synthetic host commit callback failure")
        accepted = c.propose_transaction(snapshot(move(current, 60)), base_revision=6, validation_frame=75, commit_handler=fail_commit)
        assert accepted["ok"]
        wait_sampling(lambda: len(finished) > before_finished, "commit_callback_rejected", samples)
        assert finished[-1]["status"] == "rejected" and finished[-1]["code"] == "commit_failed"
        callback_detail = finished[-1]["worker_detail"]
        assert callback_detail["candidate_closed"] is True and callback_detail["live_sessions"] == 1
        pump(300); after_callback = rss_mb(); samples.append({"phase": "after_host_commit_callback_failed_candidate_released", "working_set_mb": after_callback})
    finally:
        closed = c.close()
    report = {
        "schema": "mediastudio.phase183.batch1-resources.v1", "status": "complete",
        "scope": "Formal mediastudio.preview worker/coordinator only; real QThread and real MLT Sessions, Qt PNG path; not TimelineHost/React and not experiment modules.",
        "platform": "Windows host Python process Working Set via K32GetProcessMemoryInfo; includes all host threads/libraries but not separate OS processes.",
        "baseline_initial_session_working_set_mb": baseline,
        "two_session_validated_working_set_samples_mb": candidate_rss,
        "max_working_set_during_validated_two_sessions_mb": max([baseline] + [x["working_set_mb"] for x in candidate_rss]),
        "all_samples_working_set_mb": {"min": min(x["working_set_mb"] for x in samples), "max": max(x["working_set_mb"] for x in samples)},
        "phase_samples": samples[:], "phase_summary": phases,
        "after_5_successes_idle_mb": after_successes, "after_rejected_candidate_idle_mb": after_rejected, "after_commit_callback_failure_idle_mb": after_callback,
        "worker_closed_info": closed,
        "assertions": {"sessions_created": closed["sessions_created"], "sessions_closed": closed["sessions_closed"], "live_sessions": closed["live_sessions"], "max_live_sessions": closed["max_live_sessions"], "all_created_sessions_closed": closed["all_created_sessions_closed"], "thread_finished": closed["thread_finished"], "same_thread_as_create": closed["same_thread_as_create"]},
        "interpretation": "Working Set may not return to baseline after native allocator caching; this report pairs observed RSS with exact Session create/close counters. Session objects are released in the worker thread; true peak of native allocations between 10ms samples may be higher than sampled Working Set.",
    }
    out = ROOT / "docs/evidence/phase183_batch1_resources.json"; out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"baseline_mb": baseline, "candidate_samples": candidate_rss, "all_min_max": report["all_samples_working_set_mb"], "after_successes": after_successes, "after_rejected": after_rejected, "after_callback_fail": after_callback, "closed": report["assertions"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
