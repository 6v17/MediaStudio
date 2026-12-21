from __future__ import annotations
import json
from pathlib import Path
import threading
import time
from PySide6.QtCore import QEventLoop, QTimer
from mediastudio.experiments.preview_scheduler_spike import PreviewRequest, PreviewSchedulerSpike
from mediastudio.experiments.preview_worker_spike import PreviewWorkerSpike


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


class _ManualBackend:
    def __init__(self) -> None:
        self.calls: list[PreviewRequest] = []

    def __call__(self, request: PreviewRequest) -> None:
        self.calls.append(request)

    @staticmethod
    def result(request: PreviewRequest) -> dict:
        return {"frame": request.frame, "width": 640, "height": 360, "rgba_sha256": f"fake-{request.frame}", "worker_thread_id": "manual"}


def _new(max_lag: int | None = None):
    backend = _ManualBackend(); scheduler = PreviewSchedulerSpike(backend, max_lag_frames=max_lag)
    accepted: list[dict] = []; rejected: list[dict] = []; settled: list[dict] = []; dispatch: list[dict] = []
    scheduler.accepted.connect(lambda raw: accepted.append(json.loads(raw)))
    scheduler.rejected.connect(lambda raw: rejected.append(json.loads(raw)))
    scheduler.pauseSettled.connect(lambda raw: settled.append(json.loads(raw)))
    scheduler.dispatched.connect(lambda raw: dispatch.append(json.loads(raw)))
    return backend, scheduler, accepted, rejected, settled, dispatch


def test_bounded_one_running_one_latest_pending(qapp) -> None:
    backend, scheduler, accepted, rejected, _, dispatched = _new()
    scheduler.begin_play()
    for frame in range(10):
        assert scheduler.tick(frame) is True
    assert [r.frame for r in backend.calls] == [0]
    assert scheduler.in_flight is not None and scheduler.in_flight.frame == 0
    assert scheduler.pending_latest is not None and scheduler.pending_latest.frame == 9
    assert len(dispatched) == 1 and scheduler.counters["pending_overwritten"] == 8
    assert scheduler.tick(9) is False and scheduler.tick(8) is False
    assert scheduler.on_result(backend.calls[0].ticket(), backend.result(backend.calls[0])) is True
    assert [a["ticket"]["frame"] for a in accepted] == [0]
    # Pump dispatched exactly the newest pending frame; no middle frames were queued.
    assert [r.frame for r in backend.calls] == [0, 9]
    assert scheduler.in_flight is not None and scheduler.in_flight.frame == 9 and scheduler.pending_latest is None
    assert scheduler.on_result(backend.calls[1].ticket(), backend.result(backend.calls[1])) is True
    assert [a["ticket"]["frame"] for a in accepted] == [0, 9]
    snap = scheduler.snapshot()
    assert snap["max_in_flight_observed"] == 1 and snap["max_pending_latest_observed"] == 1
    assert snap["in_flight"] is None and snap["pending_latest"] is None and rejected == []


def test_rapid_seek_a_b_c_lands_only_c_after_old_inflight_rejected(qapp) -> None:
    backend, scheduler, accepted, rejected, _, _ = _new()
    scheduler.begin_play(0)
    old = backend.calls[0]
    assert old.frame == 0
    for target in (100, 200, 300):
        assert scheduler.seek(target) is True
    assert [r.frame for r in backend.calls] == [0]  # old render still owns the only worker slot
    assert scheduler.pending_latest is not None and scheduler.pending_latest.frame == 300
    assert scheduler.pending_latest.epoch == scheduler.epoch
    # A -> B -> C replaced pending twice by discarding/overwriting; still max one pending.
    assert scheduler.snapshot()["max_pending_latest_observed"] == 1
    assert scheduler.on_result(old.ticket(), backend.result(old)) is False
    assert accepted == [] and rejected[-1]["reason"] == "wrong_epoch"
    assert [r.frame for r in backend.calls] == [0, 300]
    final = backend.calls[-1]
    assert final.epoch == scheduler.epoch and final.frame == 300
    assert scheduler.on_result(final.ticket(), backend.result(final)) is True
    assert [a["ticket"]["frame"] for a in accepted] == [300]
    assert scheduler.last_accepted is not None and scheduler.last_accepted["ticket"]["frame"] == 300
    assert scheduler.on_result(old.ticket(), backend.result(old)) is False  # late duplicate cannot overwrite C
    assert [a["ticket"]["frame"] for a in accepted] == [300]


def test_pause_freezes_epoch_and_only_settle_acceptance_completes_preview(qapp) -> None:
    backend, scheduler, accepted, rejected, settled, _ = _new()
    scheduler.begin_play(0)
    old = backend.calls[0]
    scheduler.tick(1); scheduler.tick(2)
    scheduler.pause(2)
    assert scheduler.mode == "paused" and scheduler.pause_target == 2 and scheduler.pause_settled is False
    assert scheduler.pending_latest is not None and scheduler.pending_latest.frame == 2 and scheduler.pending_latest.epoch == scheduler.epoch
    assert [r.frame for r in backend.calls] == [0]
    assert scheduler.tick(3) is False  # frozen state ignores playback ticks
    assert scheduler.on_result(old.ticket(), backend.result(old)) is False
    assert rejected[-1]["reason"] == "wrong_epoch"
    assert [r.frame for r in backend.calls] == [0, 2]
    assert scheduler.pause_settled is False and settled == []
    settle = backend.calls[-1]
    assert scheduler.on_result(settle.ticket(), backend.result(settle)) is True
    assert scheduler.pause_settled is True and [s["frame"] for s in settled] == [2]
    assert [a["ticket"]["frame"] for a in accepted] == [2]
    assert scheduler.on_result(old.ticket(), backend.result(old)) is False
    assert [a["ticket"]["frame"] for a in accepted] == [2] and len(settled) == 1
    # Seek while paused A->B->C: only C becomes the new final settle frame.
    scheduler.seek(100); scheduler.seek(180); scheduler.seek(250)
    assert scheduler.pause_settled is False and scheduler.pause_target == 250
    req100 = backend.calls[2]
    assert req100.frame == 100 and len(backend.calls) == 3
    assert scheduler.pending_latest is not None and scheduler.pending_latest.frame == 250
    assert scheduler.on_result(req100.ticket(), backend.result(req100)) is False
    assert rejected[-1]["reason"] == "wrong_epoch" and scheduler.pause_settled is False
    assert len(backend.calls) == 4 and backend.calls[-1].frame == 250
    req250 = backend.calls[-1]
    assert scheduler.on_result(req250.ticket(), backend.result(req250)) is True
    assert scheduler.pause_settled is True and scheduler.pause_target == 250
    assert settled[-1]["frame"] == 250 and accepted[-1]["ticket"]["frame"] == 250
    assert [a["ticket"]["frame"] for a in accepted] == [2, 250]


def test_sequence_revision_generation_and_frame_tokens_reject_stale_results(qapp) -> None:
    # wrong_sequence
    backend, scheduler, accepted, rejected, _, _ = _new()
    scheduler.begin_play(5); old = backend.calls[0]
    scheduler.switch_context("seq_other", scheduler.revision)
    assert scheduler.on_result(old.ticket(), backend.result(old)) is False
    assert rejected[-1]["reason"] == "wrong_sequence" and accepted == []
    # wrong_revision (same sequence, revision changed)
    backend, scheduler, accepted, rejected, _, _ = _new()
    scheduler.begin_play(5); old = backend.calls[0]
    scheduler.switch_context(scheduler.sequence_id, scheduler.revision + 1)
    assert scheduler.on_result(old.ticket(), backend.result(old)) is False
    assert rejected[-1]["reason"] == "wrong_revision" and accepted == []
    # wrong_generation (same sequence AND revision, context generation changed)
    backend, scheduler, accepted, rejected, _, _ = _new()
    scheduler.begin_play(5); old = backend.calls[0]
    scheduler.switch_context(scheduler.sequence_id, scheduler.revision)
    assert scheduler.on_result(old.ticket(), backend.result(old)) is False
    assert rejected[-1]["reason"] == "wrong_generation" and accepted == []
    # wrong_job while a current job is active must not release the active request
    backend, scheduler, accepted, rejected, _, _ = _new()
    scheduler.begin_play(7); active = backend.calls[0]
    forged_old = {**active.ticket(), "job_id": active.job_id + 100}
    assert scheduler.on_result(forged_old, {"frame": 7}) is False and rejected[-1]["reason"] == "wrong_job"
    assert scheduler.in_flight == active
    assert scheduler.on_result(active.ticket(), backend.result(active)) is True and accepted[0]["ticket"]["frame"] == 7
    # Result frame mismatch is rejected and cannot become last accepted preview.
    backend, scheduler, accepted, rejected, _, _ = _new()
    scheduler.begin_play(7); active = backend.calls[0]
    assert scheduler.on_result(active.ticket(), {"frame": 99}) is False and rejected[-1]["reason"] == "result_ticket_frame_mismatch" and accepted == []
    # Optional lag policy: an in-order but too-late playing frame is dropped; newest still lands.
    backend, scheduler, accepted, rejected, _, _ = _new(max_lag=1)
    scheduler.begin_play(0); old = backend.calls[0]
    for frame in range(1, 6): scheduler.tick(frame)
    assert scheduler.on_result(old.ticket(), backend.result(old)) is False and rejected[-1]["reason"] == "too_late"
    newest = backend.calls[-1]; assert newest.frame == 5
    assert scheduler.on_result(newest.ticket(), backend.result(newest)) is True and [a["ticket"]["frame"] for a in accepted] == [5]


def test_real_qthread_worker_under_scheduler_latest_wins_rapid_seek_and_pause_settle(qapp, phase12_project) -> None:
    root = Path(__file__).resolve().parents[1]
    worker = PreviewWorkerSpike(phase12_project, base_dir=str(root / "samples/phase12"), sequence_id=phase12_project.active_sequence_id, preview_width=320)
    state: list[tuple[str, dict]] = []
    worker.ready.connect(lambda raw: state.append(("ready", json.loads(raw))))
    worker.failed.connect(lambda raw: state.append(("failed", json.loads(raw))))
    active: dict[str, object] = {}
    scheduler: PreviewSchedulerSpike
    def send(request: PreviewRequest) -> None:
        active["ticket"] = request.ticket(); worker.request_frame(request.frame)
    def delivered(raw: str) -> None:
        scheduler.on_result(active["ticket"], json.loads(raw))  # type: ignore[arg-type]
    scheduler = PreviewSchedulerSpike(send, sequence_id=phase12_project.active_sequence_id, revision=1)
    worker.rendered.connect(delivered)
    accepted: list[dict] = []; rejected: list[dict] = []; settled: list[dict] = []
    scheduler.accepted.connect(lambda raw: accepted.append(json.loads(raw)))
    scheduler.rejected.connect(lambda raw: rejected.append(json.loads(raw)))
    scheduler.pauseSettled.connect(lambda raw: settled.append(json.loads(raw)))
    def wait(pred, label: str, timeout: float = 15.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if any(kind == "failed" for kind, _ in state): raise AssertionError(state)
            if pred(): return
            _pump(20)
        raise AssertionError(f"timeout {label}: accepted={[a['ticket']['frame'] for a in accepted]} rejected={rejected} state={state}")
    try:
        worker.start()
        wait(lambda: any(kind == "ready" for kind, _ in state), "worker ready")
        ready = next(payload for kind, payload in state if kind == "ready")
        # A playback-like burst: 16 clock ticks happen before the first real render returns.
        scheduler.begin_play()
        for frame in range(0, 240, 15): assert scheduler.tick(frame) is True
        wait(lambda: len(accepted) == 2 and scheduler.in_flight is None and scheduler.pending_latest is None, "bounded real burst")
        assert [a["ticket"]["frame"] for a in accepted] == [0, 225]
        assert accepted[-1]["result"]["worker_thread_id"] == ready["owner_thread_id"] != threading.get_native_id()
        # Rapid Seek A->B->C with the current real in-flight result becoming stale.
        before = len(accepted); scheduler.seek(10); scheduler.seek(120); scheduler.seek(239)
        wait(lambda: len(accepted) == before + 1 and scheduler.in_flight is None, "rapid real seek")
        assert accepted[-1]["ticket"]["frame"] == 239 and accepted[-1]["result"]["worker_thread_id"] == ready["owner_thread_id"]
        assert any(r["reason"] == "wrong_epoch" for r in rejected)
        assert [a["ticket"]["frame"] for a in accepted[before:]] == [239]
        # Pause: tick 5 is in flight, tick 60 is only pending, then freeze at 60 and demand settle.
        before = len(accepted); scheduler.begin_play(); scheduler.tick(5); scheduler.tick(60); scheduler.pause(60)
        assert scheduler.pause_settled is False and scheduler.pause_target == 60
        wait(lambda: scheduler.pause_settled and scheduler.in_flight is None and scheduler.pending_latest is None, "real pause settle")
        assert accepted[-1]["ticket"]["frame"] == 60 and settled[-1]["frame"] == 60
        assert [a["ticket"]["frame"] for a in accepted[before:]] == [60]
        snap = scheduler.snapshot()
        assert snap["max_in_flight_observed"] == 1 and snap["max_pending_latest_observed"] == 1
        assert snap["mode"] == "paused" and snap["pause"] == {"target_frame": 60, "settled": True}
        assert len(accepted) == 4
    finally:
        scheduler.close(); closed = worker.shutdown(8000)
        assert closed["session_closed"] and closed["thread_finished"] and closed["same_thread_as_create"]
