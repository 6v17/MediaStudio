#!/usr/bin/env python3
"""Phase 1.8.2 Step 1 only: isolated QThread MLT ownership/lifecycle spike.

Does not start TimelineWindow/TimelineHost playback, scheduler, audio monitor, or change production files.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import MltProjectCompiler
import mediastudio.engines.mlt.runtime as mlt_runtime
from mediastudio.experiments.preview_worker_spike import PreviewWorkerSpike

OUT = ROOT / "docs/evidence/phase182_worker_spike.json"
FRAMES = [0, 75, 239]


def pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def wait_for(events: list[tuple[str, dict]], kind: str, timeout: float = 25.0) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for event_kind, payload in list(events):
            if event_kind == "failed":
                raise AssertionError(f"worker failed: {payload}")
            if event_kind == kind:
                return payload
        pump(20)
    raise AssertionError(f"timeout waiting for {kind}; events={events}")


def main() -> int:
    project_path = ROOT / "samples/phase12/phase12_demo.project.json"
    project = Project.load(project_path, check_files=True)
    sequence_id = project.active_sequence_id
    assert sequence_id is not None
    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])
    main_thread_id = threading.get_native_id()
    report: dict = {
        "schema": "mediastudio.phase182.worker-spike.v1",
        "scope": "Step 1 only: isolated QThread MLT init/compile/render/PNG-encode/close spike. No production playback, scheduler, WebChannel A/B, audio changes or merge.",
        "environment": {"python": sys.version.split()[0], "qt": __import__("PySide6").__version__, "main_thread_id": main_thread_id, "platform": sys.platform},
        "fresh_process_mlt_factory_uninitialized_before_worker": mlt_runtime._REPOSITORY is None,
    }
    # Fresh process: the first MLT factory initialization deliberately happens in worker.initialize.
    worker = PreviewWorkerSpike(project, base_dir=str(project_path.parent), sequence_id=sequence_id, preview_width=640)
    events: list[tuple[str, dict]] = []
    callback_threads: dict[str, list[int]] = {"ready": [], "rendered": [], "failed": []}
    def on_ready(raw: str) -> None:
        events.append(("ready", json.loads(raw))); callback_threads["ready"].append(threading.get_native_id())
    def on_rendered(raw: str) -> None:
        events.append(("rendered", json.loads(raw))); callback_threads["rendered"].append(threading.get_native_id())
    def on_failed(raw: str) -> None:
        events.append(("failed", json.loads(raw))); callback_threads["failed"].append(threading.get_native_id())
    worker.ready.connect(on_ready); worker.rendered.connect(on_rendered); worker.failed.connect(on_failed)
    worker.start()
    ready = wait_for(events, "ready")
    worker_frames = []
    for frame in FRAMES:
        events.clear(); worker.request_frame(frame); result = wait_for(events, "rendered")
        assert result["worker_thread_id"] == ready["owner_thread_id"] != main_thread_id
        worker_frames.append(result)
    close_info = worker.shutdown(8000)
    report["isolated_worker"] = {
        "ready": ready,
        "frames": worker_frames,
        "close": close_info,
        "signal_handler_threads": callback_threads,
        "all_results_from_same_worker_thread": all(f["worker_thread_id"] == ready["owner_thread_id"] for f in worker_frames),
        "owner_is_not_main_thread": ready["owner_thread_id"] != main_thread_id,
        "all_signal_handlers_ran_on_main_thread": all(ids == [main_thread_id] * len(ids) for ids in callback_threads.values() if ids) and len(callback_threads["failed"]) == 0,
    }
    # Baseline session is created only after worker fully closed, then owned by main thread.
    baseline = MltProjectCompiler(preview_width=640).compile(project, sequence_id=sequence_id, base_dir=project_path.parent)
    try:
        comparisons = []
        for worker_frame, frame in zip(worker_frames, FRAMES):
            packet = baseline.render(frame)
            digest = hashlib.sha256(packet.rgba).hexdigest()
            comparisons.append({"frame": frame, "main_rgba_sha256": digest, "worker_rgba_sha256": worker_frame["rgba_sha256"], "match": digest == worker_frame["rgba_sha256"], "width": packet.width, "height": packet.height})
    finally:
        baseline.close()
    report["pixel_parity"] = {"frames": comparisons, "all_rgba_match": all(c["match"] for c in comparisons), "note": "Baseline main-thread session compiled only after isolated worker was shut down. RGBA SHA-256 is the correctness oracle; PNG byte size varies with frame content."}
    report["worker_first_rgba_match"] = all(c["match"] for c in comparisons)
    # Repeated ownership/lifecycle cycles; no main MLT session is alive during these cycles.
    cycles = []
    for index in range(10):
        item_start = time.perf_counter()
        spike = PreviewWorkerSpike(project, base_dir=str(project_path.parent), sequence_id=sequence_id, preview_width=640)
        state: list[tuple[str, dict]] = []
        spike.ready.connect(lambda raw, state=state: state.append(("ready", json.loads(raw))))
        spike.rendered.connect(lambda raw, state=state: state.append(("rendered", json.loads(raw))))
        spike.failed.connect(lambda raw, state=state: state.append(("failed", json.loads(raw))))
        spike.start(); cycle_ready = wait_for(state, "ready"); state.clear()
        frame = (index * 23) % 240
        spike.request_frame(frame); rendered = wait_for(state, "rendered"); closed = spike.shutdown(8000)
        assert rendered["rgba_sha256"] and closed["session_closed"] and closed["same_thread_as_create"] and closed["thread_finished"] and not closed["thread_running_after_wait"]
        cycles.append({"index": index, "frame": frame, "owner_thread_id": cycle_ready["owner_thread_id"], "same_thread_close": closed["same_thread_as_create"], "session_closed": closed["session_closed"], "thread_finished": closed["thread_finished"], "close_ms": closed["close_ms"], "cycle_ms": round((time.perf_counter()-item_start)*1000, 2)})
    report["lifecycle_cycles"] = {"count": len(cycles), "cycles": cycles, "all_owner_threads_distinct_from_main": all(c["owner_thread_id"] != main_thread_id for c in cycles), "all_closed_in_owner_thread": all(c["same_thread_close"] for c in cycles), "all_sessions_closed": all(c["session_closed"] for c in cycles), "all_threads_finished": all(c["thread_finished"] for c in cycles), "close_ms": {"min": min(c["close_ms"] for c in cycles), "max": max(c["close_ms"] for c in cycles), "mean": round(statistics.mean(c["close_ms"] for c in cycles), 3)}}
    report["not_done_here"] = ["scheduler / bounded latest-wins queue", "view_epoch and stale frame rejection", "real window A/B vs baseline", "GIL / GUI heartbeat impact", "WebChannel/React latency attribution", "merge into TimelineHost", "audio progressive preparation 1.8.3"]
    report["limitations"] = ["Spike only proves dedicated-QThread MLT session ownership/lifecycle and deterministic pixels on this run.", "MLT runtime repository is deliberately initialized in the first worker in this fresh process, but runtime.initialize_mlt itself caches a process-global repository; this spike does not prove isolation of multiple concurrent factory initializations.", "Single outstanding request only; no queue/clock/A-B performance claim.", "No audio/export/concurrent edit activity is involved."]
    ok = (report["fresh_process_mlt_factory_uninitialized_before_worker"] and report["isolated_worker"]["owner_is_not_main_thread"] and report["isolated_worker"]["all_results_from_same_worker_thread"] and report["isolated_worker"]["all_signal_handlers_ran_on_main_thread"] and close_info["session_closed"] and close_info["same_thread_as_create"] and close_info["thread_finished"] and report["pixel_parity"]["all_rgba_match"] and report["lifecycle_cycles"]["all_closed_in_owner_thread"] and report["lifecycle_cycles"]["all_sessions_closed"] and report["lifecycle_cycles"]["all_threads_finished"])
    report["status"] = "pass" if ok else "fail"
    OUT.parent.mkdir(parents=True, exist_ok=True); OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Phase 1.8.2 Step 1 spike: {report['status'].upper()} -> {OUT.relative_to(ROOT)}", flush=True)
    print("owner_thread", ready["owner_thread_id"], "main", main_thread_id, "rgba_match", report["pixel_parity"]["all_rgba_match"], "cycles", len(cycles), "close_mean_ms", report["lifecycle_cycles"]["close_ms"]["mean"], flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
