#!/usr/bin/env python3
"""Phase 1.8.2 Step 2 — independent scheduler Spike evidence (no production playback wiring)."""
from __future__ import annotations
from collections import Counter
import json
from pathlib import Path
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
from mediastudio.core.project import Project
from mediastudio.experiments.preview_scheduler_spike import PreviewRequest, PreviewSchedulerSpike
from mediastudio.experiments.preview_worker_spike import PreviewWorkerSpike

OUT = ROOT / "docs/evidence/phase182_scheduler_spike.json"


def pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


class ManualBackend:
    def __init__(self) -> None:
        self.calls: list[PreviewRequest] = []
    def __call__(self, request: PreviewRequest) -> None:
        self.calls.append(request)
    @staticmethod
    def result(request: PreviewRequest, frame: int | None = None) -> dict:
        return {"frame": request.frame if frame is None else frame, "width": 640, "height": 360, "worker_thread_id": "manual-deterministic"}


def harness(max_lag: int | None = None):
    backend = ManualBackend(); scheduler = PreviewSchedulerSpike(backend, max_lag_frames=max_lag)
    accepted: list[dict] = []; rejected: list[dict] = []; settled: list[dict] = []
    scheduler.accepted.connect(lambda raw: accepted.append(json.loads(raw)))
    scheduler.rejected.connect(lambda raw: rejected.append(json.loads(raw)))
    scheduler.pauseSettled.connect(lambda raw: settled.append(json.loads(raw)))
    return backend, scheduler, accepted, rejected, settled


def deterministic_scenarios() -> dict:
    out = {}
    # 1 bounded queue.
    backend, s, accepted, rejected, _ = harness()
    s.begin_play()
    for frame in range(10): s.tick(frame)
    first_dispatch = [r.frame for r in backend.calls]
    pending_while_busy = s.pending_latest.frame if s.pending_latest else None
    out["bounded_latest_wins"] = {
        "ticks": list(range(10)), "dispatched_while_first_render_inflight": first_dispatch,
        "pending_while_busy": pending_while_busy, "pending_overwritten": s.counters["pending_overwritten"],
        "max_in_flight_observed": s.snapshot()["max_in_flight_observed"], "max_pending_latest_observed": s.snapshot()["max_pending_latest_observed"],
    }
    s.on_result(backend.calls[0].ticket(), backend.result(backend.calls[0]))
    s.on_result(backend.calls[1].ticket(), backend.result(backend.calls[1]))
    out["bounded_latest_wins"].update({"dispatched_frames": [r.frame for r in backend.calls], "accepted_frames": [a["ticket"]["frame"] for a in accepted], "final_in_flight": s.in_flight is not None, "final_pending": s.pending_latest is not None, "rejected": len(rejected)})
    # 2 rapid seek while playing.
    backend, s, accepted, rejected, _ = harness(); s.begin_play(0); old = backend.calls[0]
    for target in (100, 200, 300): s.seek(target)
    before = {"dispatched": [r.frame for r in backend.calls], "pending": s.pending_latest.frame if s.pending_latest else None}
    s.on_result(old.ticket(), backend.result(old))
    after_reject_dispatched = [r.frame for r in backend.calls]
    final = backend.calls[-1]
    s.on_result(final.ticket(), backend.result(final))
    stale_after = s.on_result(old.ticket(), backend.result(old))
    out["rapid_seek_playing_A_B_C"] = {"targets": [100, 200, 300], **before, "after_old_result_released": {"dispatched": after_reject_dispatched, "rejections": rejected}, "accepted_frames": [a["ticket"]["frame"] for a in accepted], "late_old_accepted": stale_after, "max_in_flight_observed": s.snapshot()["max_in_flight_observed"], "max_pending_latest_observed": s.snapshot()["max_pending_latest_observed"]}
    # 3 pause settle, old in-flight and new ticks can't overwrite settle.
    backend, s, accepted, rejected, settled = harness(); s.begin_play(0); old = backend.calls[0]; s.tick(1); s.tick(2); s.pause(2)
    pause_before = {"mode": s.mode, "frozen_target": s.pause_target, "settled": s.pause_settled, "epoch": s.epoch, "pending_frame": s.pending_latest.frame if s.pending_latest else None, "tick_while_paused_accepted": s.tick(3)}
    old_accepted = s.on_result(old.ticket(), backend.result(old))
    settle_request = backend.calls[-1]
    settled_before_result = s.pause_settled
    settle_ok = s.on_result(settle_request.ticket(), backend.result(settle_request))
    out["pause_settle"] = {**pause_before, "old_inflight_accepted": old_accepted, "old_rejection": rejected[-1]["reason"] if rejected else None, "settle_request_frame": settle_request.frame, "settle_request_epoch_is_current": settle_request.epoch == s.epoch, "settled_before_any_result": settled_before_result, "settle_result_accepted": settle_ok, "settled_after_accept": s.pause_settled, "pause_settled_events": [e["frame"] for e in settled], "accepted_frames": [a["ticket"]["frame"] for a in accepted]}
    # 3b seek A->B->C while paused -> only C settle.
    accepted_before = len(accepted)
    s.seek(100); s.seek(180); s.seek(250)
    paused_seek_check = {"settled_during_new_seek": s.pause_settled, "target": s.pause_target, "pending_frame": s.pending_latest.frame if s.pending_latest else None, "dispatched": [r.frame for r in backend.calls]}
    req100 = backend.calls[-1]
    s.on_result(req100.ticket(), backend.result(req100))  # old 100 result stale; releases worker to dispatch 250
    req250 = backend.calls[-1]
    s.on_result(req250.ticket(), backend.result(req250))  # final 250 settle
    out["paused_seek_final_settle"] = {**paused_seek_check, "accepted_after_seek": [a["ticket"]["frame"] for a in accepted[accepted_before:]], "settled_after_final": s.pause_settled, "last_pause_settled_frame": settled[-1]["frame"], "rejections_after_seek": [r["reason"] for r in rejected]}
    # 4 token dimensions and frame integrity.
    tokens = {}
    for reason, seq, rev, same_context in [("wrong_sequence", "seq_other", 1, False), ("wrong_revision", "seq_spike", 2, False), ("wrong_generation", "seq_spike", 1, True)]:
        backend, s, accepted, rejected, _ = harness(); s.begin_play(5); old = backend.calls[0]
        if reason == "wrong_generation": s.switch_context(s.sequence_id, s.revision)
        else: s.switch_context(seq, rev)
        s.on_result(old.ticket(), backend.result(old))
        tokens[reason] = {"accepted": len(accepted), "rejected": rejected[-1]["reason"] if rejected else None, "old_ticket": {k: old.ticket()[k] for k in ("generation", "sequence_id", "revision", "epoch", "frame", "job_id")}, "current_context": s.snapshot()["context"]}
    backend, s, accepted, rejected, _ = harness(); s.begin_play(7); active = backend.calls[0]
    forged = {**active.ticket(), "job_id": active.job_id + 100}
    wrong_job_ok = s.on_result(forged, {"frame": 7})
    active_kept = s.in_flight == active
    real_ok = s.on_result(active.ticket(), backend.result(active))
    tokens["wrong_job_keeps_active"] = {"old_job_accepted": wrong_job_ok, "active_still_awaits": active_kept, "reason": rejected[-1]["reason"] if rejected else None, "real_job_accepted": real_ok}
    backend, s, accepted, rejected, _ = harness(); s.begin_play(7); active = backend.calls[0]; s.on_result(active.ticket(), {"frame": 99})
    tokens["result_frame_mismatch"] = {"accepted": len(accepted), "reason": rejected[-1]["reason"] if rejected else None}
    backend, s, accepted, rejected, _ = harness(max_lag=1); s.begin_play(0); old = backend.calls[0]
    for frame in range(1, 6): s.tick(frame)
    s.on_result(old.ticket(), backend.result(old)); newest = backend.calls[-1]; s.on_result(newest.ticket(), backend.result(newest))
    tokens["lag_policy_optional"] = {"max_lag_frames": 1, "old_frame": 0, "newest_pending": newest.frame, "rejections": [r["reason"] for r in rejected], "accepted_frames": [a["ticket"]["frame"] for a in accepted]}
    out["token_rejection"] = tokens
    return out


def real_worker_scenario() -> dict:
    project_path = ROOT / "samples/phase12/phase12_demo.project.json"; project = Project.load(project_path, check_files=True)
    worker = PreviewWorkerSpike(project, base_dir=str(project_path.parent), sequence_id=project.active_sequence_id, preview_width=320)
    scheduler_holder: dict[str, PreviewSchedulerSpike] = {}; active: dict[str, object] = {}; state: list[tuple[str, dict]] = []
    accepted: list[dict] = []; rejected: list[dict] = []; settled: list[dict] = []; dispatched: list[int] = []
    def send(request: PreviewRequest) -> None:
        active["ticket"] = request.ticket(); dispatched.append(request.frame); worker.request_frame(request.frame)
    scheduler = PreviewSchedulerSpike(send, sequence_id=project.active_sequence_id, revision=1); scheduler_holder["s"] = scheduler
    worker.ready.connect(lambda raw: state.append(("ready", json.loads(raw))))
    worker.failed.connect(lambda raw: state.append(("failed", json.loads(raw))))
    worker.rendered.connect(lambda raw: scheduler.on_result(active["ticket"], json.loads(raw)))
    scheduler.accepted.connect(lambda raw: accepted.append(json.loads(raw)))
    scheduler.rejected.connect(lambda raw: rejected.append(json.loads(raw)))
    scheduler.pauseSettled.connect(lambda raw: settled.append(json.loads(raw)))
    def wait(pred, label: str, timeout: float = 20.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for kind, payload in state:
                if kind == "failed": raise AssertionError(payload)
            if pred(): return
            pump(20)
        raise AssertionError(f"timeout {label}: accepted={[a['ticket']['frame'] for a in accepted]} rejected={rejected} state={state}")
    worker.start(); wait(lambda: any(k == "ready" for k, _ in state), "ready")
    ready = next(payload for kind, payload in state if kind == "ready")
    s = scheduler_holder["s"]
    # playback-like burst while real worker renders first frame.
    s.begin_play()
    for frame in range(0, 240, 15): s.tick(frame)
    wait(lambda: len(accepted) == 2 and s.in_flight is None and s.pending_latest is None, "real bounded burst")
    burst = {"ticked_frames": list(range(0, 240, 15)), "dispatched_frames": list(dispatched), "accepted_frames": [a["ticket"]["frame"] for a in accepted], "result_thread_ids": [a["result"]["worker_thread_id"] for a in accepted]}
    # rapid seek A B C with actual stale render result.
    before = len(accepted); s.seek(10); s.seek(120); s.seek(239)
    wait(lambda: len(accepted) == before + 1 and s.in_flight is None, "real rapid seek")
    rapid = {"targets": [10, 120, 239], "dispatched_frames": list(dispatched), "accepted_frames": [a["ticket"]["frame"] for a in accepted[before:]], "rejected_reasons": [r["reason"] for r in rejected]}
    # pause settle.
    before = len(accepted); s.begin_play(); s.tick(5); s.tick(60); s.pause(60)
    paused_before = {"mode": s.mode, "pause_target": s.pause_target, "pause_settled": s.pause_settled}
    wait(lambda: s.pause_settled and s.in_flight is None and s.pending_latest is None, "real pause settle")
    pause = {**paused_before, "accepted_frames": [a["ticket"]["frame"] for a in accepted[before:]], "settled_events": [e["frame"] for e in settled], "final_settled": s.pause_settled, "dispatched_frames": list(dispatched), "rejected_reasons": [r["reason"] for r in rejected]}
    snapshot = s.snapshot(); closed = worker.shutdown(8000)
    return {"worker_owner_thread_id": ready["owner_thread_id"], "main_thread_id": threading.get_native_id(), "owner_differs_main": ready["owner_thread_id"] != threading.get_native_id(), "playback_burst": burst, "rapid_seek": rapid, "pause_settle": pause, "accepted_total": [a["ticket"]["frame"] for a in accepted], "dispatched_total": dispatched, "rejection_reason_counts": dict(Counter(r["reason"] for r in rejected)), "final_snapshot": {"max_in_flight_observed": snapshot["max_in_flight_observed"], "max_pending_latest_observed": snapshot["max_pending_latest_observed"], "counters": snapshot["counters"], "mode": snapshot["mode"], "pause": snapshot["pause"]}, "worker_close": closed}


def main() -> int:
    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])
    report: dict = {
        "schema": "mediastudio.phase182.scheduler-spike.v1",
        "scope": "Step 2 only: independent bounded latest-wins/token/epoch/pause-settle scheduler. No production TimelineHost/WebChannel/React wiring, no performance A/B, no audio 1.8.3.",
        "design": {"queue_cap": {"in_flight": 1, "pending_latest": 1}, "ticket_fields": ["job_id", "generation", "sequence_id", "revision", "epoch", "frame", "requested_at"], "acceptance": ["open scheduler", "current generation/sequence/revision/epoch", "job matches in-flight", "result.frame equals ticket.frame", "not duplicate/older than last accepted in epoch (optional max_lag policy)"], "pause_semantics": "freeze target frame -> epoch++ -> discard pending -> queue settle frame; pauseSettled only after settle result accepted for frozen frame in new epoch", "note": "Experiment state machine only; real project/playhead authority untouched."},
        "deterministic": deterministic_scenarios(),
        "real_qthread_worker": real_worker_scenario(),
        "not_done_here": ["production integration", "real clock/WebChannel/React A/B", "GIL/GUI heartbeat measurement", "CPU/RSS/latency attribution", "audio progressive preparation 1.8.3"],
    }
    d = report["deterministic"]; r = report["real_qthread_worker"]
    ok = (
        d["bounded_latest_wins"]["max_in_flight_observed"] == 1 and d["bounded_latest_wins"]["max_pending_latest_observed"] == 1 and d["bounded_latest_wins"]["dispatched_frames"] == [0, 9] and d["bounded_latest_wins"]["accepted_frames"] == [0, 9]
        and d["rapid_seek_playing_A_B_C"]["accepted_frames"] == [300] and not d["rapid_seek_playing_A_B_C"]["late_old_accepted"]
        and d["pause_settle"]["settled_before_any_result"] is False and d["pause_settle"]["settled_after_accept"] is True and d["pause_settle"]["accepted_frames"] == [2]
        and d["paused_seek_final_settle"]["accepted_after_seek"] == [250] and d["paused_seek_final_settle"]["settled_after_final"] is True
        and all(d["token_rejection"][k]["rejected"] == k for k in ("wrong_sequence", "wrong_revision", "wrong_generation"))
        and r["owner_differs_main"] and r["playback_burst"]["accepted_frames"] == [0, 225] and r["rapid_seek"]["accepted_frames"] == [239] and r["pause_settle"]["accepted_frames"] == [60] and r["pause_settle"]["final_settled"] is True
        and r["final_snapshot"]["max_in_flight_observed"] == 1 and r["final_snapshot"]["max_pending_latest_observed"] == 1 and r["worker_close"]["session_closed"] and r["worker_close"]["thread_finished"]
    )
    report["status"] = "pass" if ok else "fail"; OUT.parent.mkdir(parents=True, exist_ok=True); OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Phase 1.8.2 Step 2 scheduler spike: {report['status'].upper()} -> {OUT.relative_to(ROOT)}", flush=True)
    print("deterministic bounded:", d["bounded_latest_wins"]["dispatched_frames"], d["bounded_latest_wins"]["accepted_frames"], "rapid seek accepted:", d["rapid_seek_playing_A_B_C"]["accepted_frames"], "pause settle:", d["pause_settle"]["accepted_frames"], flush=True)
    print("real worker accepted:", r["accepted_total"], "dispatched:", r["dispatched_total"], "rejection counts:", r["rejection_reason_counts"], flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
