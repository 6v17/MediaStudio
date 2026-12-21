"""Batch 1 real QThread/MLT contract tests for the formal preview foundation."""
from __future__ import annotations
import base64
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import threading
import time

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QImage
import pytest

from mediastudio.core.editing import apply_clip_edit
from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import MltProjectSession
from mediastudio.preview import PreviewFrame, PreviewSessionCoordinator, PreviewTicket, PreviewWorker, TransactionState, ValidatedCandidate

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait(predicate, label: str, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        _pump(10)
    raise AssertionError(f"timeout waiting for {label}")


class _Events:
    def __init__(self, coordinator: PreviewSessionCoordinator) -> None:
        self.ready: list[dict] = []
        self.states: list[str] = []
        self.finished: list[dict] = []
        self.committed: list[dict] = []
        self.activations: list[dict] = []
        self.frames: list[PreviewFrame] = []
        self.failed: list[dict] = []
        self.discarded: list[dict] = []
        self.worker_errors: list[dict] = []
        coordinator.ready.connect(self.ready.append)
        coordinator.stateChanged.connect(self.states.append)
        coordinator.transactionFinished.connect(self.finished.append)
        coordinator.transactionCommitted.connect(self.committed.append)
        coordinator.sessionActivated.connect(self.activations.append)
        coordinator.frameReady.connect(self.frames.append)
        coordinator.frameFailed.connect(self.failed.append)
        coordinator.frameDiscarded.connect(self.discarded.append)
        coordinator.workerError.connect(self.worker_errors.append)

    def ready_now(self, coordinator: PreviewSessionCoordinator) -> None:
        _wait(lambda: coordinator.worker_available, "coordinator worker ready")

    def terminal(self, count: int = 1) -> dict:
        _wait(lambda: len(self.finished) >= count, f"transaction finish #{count}")
        return self.finished[count - 1]

    def frame(self, count: int = 1) -> PreviewFrame:
        _wait(lambda: len(self.frames) >= count, f"preview frame #{count}")
        return self.frames[count - 1]

    def activation(self, count: int = 1) -> dict:
        _wait(lambda: len(self.activations) >= count, f"session activation #{count}")
        return self.activations[count - 1]


def _coordinator(project: Project | None = None, width: int = 320) -> tuple[PreviewSessionCoordinator, _Events]:
    c = PreviewSessionCoordinator(project if project is not None else deepcopy(phase12_project_global()), base_dir=str(BASE), preview_width=width)
    events = _Events(c)
    return c, events


P12: Project | None = None


def phase12_project_global() -> Project:
    global P12
    if P12 is None:
        P12 = Project.load(BASE / "phase12_demo.project.json", check_files=True)
    return deepcopy(P12)


def _candidate_move(project: Project, timeline_start: int) -> Project:
    moved, ok = apply_clip_edit(project, project.active_sequence_id, {"type": "moveClip", "clipId": "clip_v3", "timelineStart": timeline_start})
    assert ok
    return moved


def _snapshot(project: Project) -> str:
    return json.dumps(project.to_dict())


def test_formal_worker_owns_initial_session_png_and_thread_affinity(qapp, phase12_project: Project) -> None:
    main_tid = threading.get_native_id()
    worker = PreviewWorker(deepcopy(phase12_project), base_dir=str(BASE), sequence_id=phase12_project.active_sequence_id, preview_width=320)
    ready: list[dict] = []; frames: list[PreviewFrame] = []; failures: list[dict] = []
    worker.ready.connect(ready.append); worker.frameReady.connect(frames.append); worker.frameFailed.connect(failures.append)
    worker.start()
    try:
        _wait(lambda: bool(ready), "formal PreviewWorker ready")
        info = ready[0]
        assert info["has_session"] is True and info["live_sessions"] == 1 and info["sessions_created"] == 1
        assert info["caller_thread_id"] == info["owner_thread_id"] != main_tid
        ticket = PreviewTicket(1, 1, phase12_project.active_sequence_id, 1, 0, 75)
        worker.request_frame(ticket)
        _wait(lambda: bool(frames), "formal PreviewWorker frame")
        frame = frames[0]
        assert isinstance(frame, PreviewFrame) and frame.ticket == ticket and frame.worker_thread_id == info["owner_thread_id"] != main_tid
        assert frame.encoder == "qt" and info["png_encoder"] == "qt"
        assert frame.data_url.startswith("data:image/png;base64,") and frame.png_bytes > 0 and frame.png_encode_ms > 0 and frame.base64_ms >= 0
        raw_png = base64.b64decode(frame.data_url.split(",", 1)[1])
        assert hashlib.sha256(raw_png).hexdigest() == frame.png_sha256
        decoded = QImage.fromData(raw_png, "PNG").convertToFormat(QImage.Format_RGBA8888)
        assert (decoded.width(), decoded.height()) == (frame.width, frame.height) == (320, 180)
        assert hashlib.sha256(bytes(decoded.constBits())).hexdigest() == frame.rgba_sha256
        assert not failures
    finally:
        closed = worker.close()
    assert closed["thread_finished"] is True and closed["thread_running_after_wait"] is False and closed["same_thread_as_create"] is True
    assert closed["sessions_created"] == closed["sessions_closed"] == 1 and closed["live_sessions"] == 0 and closed["max_live_sessions"] == 1
    assert closed["all_sessions_closed"] is True
    assert closed["close_thread_id"] == closed["owner_thread_id"] != main_tid


def test_coordinator_validated_candidate_commits_once_and_activation_closes_old_session(qapp, phase12_project: Project) -> None:
    c = PreviewSessionCoordinator(deepcopy(phase12_project), base_dir=str(BASE), preview_width=320)
    events = _Events(c)
    try:
        events.ready_now(c)
        assert c.request_frame(75)["ok"] and events.frame().ticket.generation == 1
        before_rgba = events.frames[0].rgba_sha256
        candidate = _candidate_move(phase12_project, 180)
        commits: list[ValidatedCandidate] = []
        result = c.propose_transaction(_snapshot(candidate), base_revision=1, validation_frame=75, commit_handler=commits.append)
        assert result["ok"] and result["pending"] and result["operation_id"] == 1 and result["candidate_revision"] == 2
        # A second structural proposal is rejected while the first is pending/validating.
        busy = c.propose_transaction(_snapshot(candidate), base_revision=1, commit_handler=lambda _: None)
        assert not busy["ok"] and busy["code"] == "transaction_busy"
        terminal = events.terminal()
        assert terminal["ok"] and terminal["status"] == "committed" and terminal["revision"] == 2 and terminal["generation"] == 2 and terminal["activation_pending"] is True
        assert len(commits) == 1 and commits[0].candidate_revision == 2 and commits[0].generation == 2
        assert c.state == TransactionState.COMMITTED and c.revision == 2 and c.generation == 2 and c.activation_pending == 1
        switching = c.request_frame(75)
        assert not switching["ok"] and switching["code"] == "preview_switching"
        activated = events.activation()
        assert activated["old_session_closed"] is True and activated["live_sessions"] == 1 and activated["sessions_created"] == 2 and activated["max_live_sessions"] == 2 and activated["sessions_closed"] == 1
        _wait(lambda: c.state == TransactionState.IDLE, "coordinator idle after activation")
        assert c.request_frame(75)["ok"]
        new_frame = events.frame(2)
        assert new_frame.ticket.generation == 2 and new_frame.ticket.revision == 2 and new_frame.rgba_sha256 != before_rgba
        assert events.states[:4] == ["pending", "validating", "committed", "idle"]
    finally:
        closed = c.close()
    assert closed["sessions_created"] == 2 and closed["sessions_closed"] == 2 and closed["live_sessions"] == 0 and closed["max_live_sessions"] == 2
    assert closed["all_created_sessions_closed"] is True and closed["thread_finished"] is True


def test_compile_failure_rejects_without_touching_revision_or_current_session(qapp, phase12_project: Project) -> None:
    c, events = _coordinator(phase12_project)
    commits: list[ValidatedCandidate] = []
    try:
        events.ready_now(c)
        bad = phase12_project.to_dict(); bad["media_assets"][0]["path"] = str(ROOT / "definitely-missing-for-preview-validation.mp4")
        result = c.propose_transaction(json.dumps(bad), base_revision=1, validation_frame=75, commit_handler=commits.append)
        assert result["ok"]
        terminal = events.terminal()
        assert not terminal["ok"] and terminal["status"] == "rejected" and terminal["code"] == "preview_failed"
        assert terminal["revision"] == 1 and terminal["generation"] == 1 and not commits and c.state == TransactionState.IDLE
        assert c.request_frame(75)["ok"]; old_frame = events.frame()
        assert old_frame.ticket.generation == 1 and old_frame.ticket.revision == 1
    finally:
        closed = c.close()
    # Initial current stays alive and is closed only at shutdown; failed compile does not create a second live Session.
    assert closed["sessions_created"] == 1 and closed["sessions_closed"] == 1 and closed["max_live_sessions"] == 1 and closed["live_sessions"] == 0


def test_render_validation_failure_closes_candidate_then_current_still_renders(qapp, phase12_project: Project, monkeypatch) -> None:
    c, events = _coordinator(phase12_project)
    commits: list[ValidatedCandidate] = []
    original = MltProjectSession.render
    try:
        events.ready_now(c)
        def fail_render(self, position, width=None, height=None):
            raise RuntimeError("synthetic validation render failure")
        monkeypatch.setattr(MltProjectSession, "render", fail_render)
        candidate = _candidate_move(phase12_project, 180)
        assert c.propose_transaction(_snapshot(candidate), base_revision=1, validation_frame=75, commit_handler=commits.append)["ok"]
        terminal = events.terminal()
        assert terminal["status"] == "rejected" and terminal["code"] == "preview_failed" and not commits and c.revision == 1 and c.generation == 1
        detail = terminal["worker_detail"]
        assert detail["candidate_closed"] is True and detail["live_sessions"] == 1 and detail["sessions_created"] == 2 and detail["sessions_closed"] == 1 and detail["max_live_sessions"] == 2
        assert detail["caller_thread_id"] == detail["owner_thread_id"] != threading.get_native_id()
        monkeypatch.setattr(MltProjectSession, "render", original)
        assert c.request_frame(75)["ok"]; old_frame = events.frame()
        assert old_frame.ticket.generation == 1 and old_frame.ticket.revision == 1
    finally:
        monkeypatch.setattr(MltProjectSession, "render", original)
        closed = c.close()
    assert closed["sessions_created"] == 2 and closed["sessions_closed"] == 2 and closed["max_live_sessions"] == 2 and closed["live_sessions"] == 0


def test_host_commit_callback_exception_rolls_back_candidate_and_keeps_old_context(qapp, phase12_project: Project) -> None:
    c, events = _coordinator(phase12_project)
    def bad_commit(_: ValidatedCandidate) -> None:
        raise RuntimeError("synthetic host commit failure")
    try:
        events.ready_now(c)
        candidate = _candidate_move(phase12_project, 180)
        assert c.propose_transaction(_snapshot(candidate), base_revision=1, validation_frame=75, commit_handler=bad_commit)["ok"]
        terminal = events.terminal()
        assert terminal["status"] == "rejected" and terminal["code"] == "commit_failed" and terminal["stage"] == "host_commit"
        assert terminal["worker_detail"]["candidate_closed"] is True and terminal["worker_detail"]["live_sessions"] == 1
        assert c.revision == 1 and c.generation == 1 and c.state == TransactionState.IDLE
        assert c.request_frame(75)["ok"]; assert events.frame().ticket.generation == 1
    finally:
        closed = c.close()
    assert closed["sessions_created"] == 2 and closed["sessions_closed"] == 2 and closed["live_sessions"] == 0


def test_cancel_pending_discards_candidate_and_keeps_current_valid(qapp, phase12_project: Project) -> None:
    c, events = _coordinator(phase12_project)
    commits: list[ValidatedCandidate] = []
    try:
        events.ready_now(c)
        candidate = _candidate_move(phase12_project, 180)
        assert c.propose_transaction(_snapshot(candidate), base_revision=1, validation_frame=75, commit_handler=commits.append)["ok"]
        assert c.cancel_active("test cancellation") is True and c.cancel_active("again") is False
        terminal = events.terminal()
        assert terminal["status"] == "cancelled" and terminal["code"] == "transaction_cancelled" and not commits
        assert c.revision == 1 and c.generation == 1 and c.state == TransactionState.IDLE
        assert terminal["worker_detail"]["candidate_closed"] is True and terminal["worker_detail"]["live_sessions"] == 1
        assert c.request_frame(75)["ok"]; assert events.frame().ticket.generation == 1
    finally:
        closed = c.close()
    assert closed["sessions_created"] == 2 and closed["sessions_closed"] == 2 and closed["max_live_sessions"] == 2 and closed["live_sessions"] == 0


def test_close_pending_cancels_uncommitted_candidate_and_joins_worker(qapp, phase12_project: Project) -> None:
    c, events = _coordinator(phase12_project)
    commits: list[ValidatedCandidate] = []
    events.ready_now(c)
    candidate = _candidate_move(phase12_project, 180)
    assert c.propose_transaction(_snapshot(candidate), base_revision=1, validation_frame=75, commit_handler=commits.append)["ok"]
    info = c.close()
    assert not commits and c.revision == 1 and c.generation == 1 and c.state == TransactionState.CLOSING
    assert events.terminal()["status"] == "cancelled"
    assert info["thread_finished"] is True and info["thread_running_after_wait"] is False and info["same_thread_as_create"] is True
    assert info["sessions_created"] == info["sessions_closed"] == 2 and info["live_sessions"] == 0 and info["max_live_sessions"] == 2 and info["all_created_sessions_closed"] is True
    _pump(80)  # queued Worker callbacks after close must not mutate coordinator or emit a second terminal
    assert c.state == TransactionState.CLOSING and c.revision == 1 and len(events.finished) == 1 and not commits


def test_stale_epoch_and_late_old_generation_frames_are_discarded(qapp, phase12_project: Project) -> None:
    c, events = _coordinator(phase12_project)
    commits: list[ValidatedCandidate] = []
    try:
        events.ready_now(c)
        old_epoch_request = c.request_frame(75)
        assert old_epoch_request["ok"]
        old_epoch = c.epoch
        assert c.advance_epoch("test navigation") == old_epoch + 1
        _wait(lambda: bool(events.discarded), "old epoch frame discarded")
        assert events.discarded[0]["reason"] == "stale_epoch"
        assert not events.frames and not events.failed
        assert not c.request_frame(75, epoch=old_epoch)["ok"]
        assert c.request_frame(75)["ok"]; current = events.frame()
        assert current.ticket.epoch == c.epoch == old_epoch + 1 and current.ticket.generation == 1
        candidate = _candidate_move(phase12_project, 180)
        pre_commit_frame_count = len(events.frames)
        assert c.propose_transaction(_snapshot(candidate), base_revision=1, validation_frame=75, commit_handler=commits.append)["ok"]
        old_generation_request = c.request_frame(0)
        assert old_generation_request["ok"] and old_generation_request["ticket"]["generation"] == 1
        terminal = events.terminal(); assert terminal["status"] == "committed"
        events.activation()
        _wait(lambda: any(x["reason"] == "stale_generation_or_revision" for x in events.discarded), "late old-generation frame discarded")
        assert len(events.frames) == pre_commit_frame_count and len(commits) == 1
        assert c.request_frame(75)["ok"]
        new_frame = events.frame(pre_commit_frame_count + 1)
        assert new_frame.ticket.generation == 2 and new_frame.ticket.revision == 2 and new_frame.ticket.epoch == c.epoch
    finally:
        c.close()


def test_initialization_failure_is_sticky_worker_error_without_auto_retry(qapp, phase12_project: Project) -> None:
    bad = phase12_project.to_dict(); bad["media_assets"][0]["path"] = str(ROOT / "definitely-missing-initial-preview.mp4")
    c = PreviewSessionCoordinator(Project.from_dict(bad), base_dir=str(BASE), preview_width=160)
    events = _Events(c)
    try:
        _wait(lambda: c.state == TransactionState.WORKER_ERROR, "sticky initialization worker_error")
        assert not c.worker_available and events.worker_errors and not events.ready
        rejected = c.propose_transaction(_snapshot(phase12_project), base_revision=1, commit_handler=lambda _: None)
        assert not rejected["ok"] and rejected["code"] == "preview_worker_unavailable"
        _pump(120)
        assert c.state == TransactionState.WORKER_ERROR and not c.worker_available and not events.ready  # no automatic restart
        assert not c.request_frame(0)["ok"]
    finally:
        closed = c.close()
    assert closed["thread_finished"] is True and closed["live_sessions"] == 0 and closed["sessions_created"] == 0


def test_close_after_validated_commit_keeps_success_and_never_emits_cancel(qapp, phase12_project: Project) -> None:
    c, events = _coordinator(phase12_project)
    commits: list[ValidatedCandidate] = []
    events.ready_now(c)
    candidate = _candidate_move(phase12_project, 180)
    assert c.propose_transaction(_snapshot(candidate), base_revision=1, validation_frame=75, commit_handler=commits.append)["ok"]
    terminal = events.terminal()
    assert terminal["status"] == "committed" and len(commits) == 1 and c.revision == 2 and c.generation == 2
    # Closing in the post-commit activation window must preserve the committed edit and never roll it back.
    info = c.close()
    assert [x["status"] for x in events.finished] == ["committed"]
    assert c.revision == 2 and c.generation == 2 and c.state == TransactionState.CLOSING and c.close() == info
    assert info["thread_finished"] is True and info["sessions_created"] == info["sessions_closed"] == 2 and info["live_sessions"] == 0 and info["max_live_sessions"] == 2
    assert info["activations"] in (0, 1)  # close may win the race with the queued activation, never with the commit


def test_worker_without_session_models_render_preview_false_and_reports_no_active_session(qapp) -> None:
    worker = PreviewWorker(None, base_dir=str(BASE), preview_width=160)
    ready: list[dict] = []; failures: list[dict] = []
    worker.ready.connect(ready.append); worker.frameFailed.connect(failures.append)
    worker.start()
    try:
        _wait(lambda: bool(ready), "no-session worker ready")
        assert ready[0]["has_session"] is False and ready[0]["live_sessions"] == 0 and ready[0]["sessions_created"] == 0
        worker.request_frame(PreviewTicket(1, 1, "no_sequence", 1, 0, 0))
        _wait(lambda: bool(failures), "no-session frame failure")
        assert failures[0]["code"] == "no_active_session" and failures[0]["owner_thread_id"] != threading.get_native_id()
    finally:
        closed = worker.close()
    assert closed["thread_finished"] is True and closed["sessions_created"] == closed["sessions_closed"] == 0 and closed["live_sessions"] == 0


def test_rapid_serial_transactions_peak_at_two_sessions_and_never_accumulate(qapp, phase12_project: Project) -> None:
    c, events = _coordinator(phase12_project)
    current = deepcopy(phase12_project)
    commits: list[ValidatedCandidate] = []
    try:
        events.ready_now(c)
        for index in range(5):
            target = 180 if index % 2 == 0 else 60
            candidate = _candidate_move(current, target)
            result = c.propose_transaction(_snapshot(candidate), base_revision=index + 1, validation_frame=75, commit_handler=commits.append)
            assert result["ok"] and result["candidate_revision"] == index + 2 and result["generation"] == index + 2
            terminal = events.terminal(index + 1)
            assert terminal["status"] == "committed" and terminal["revision"] == index + 2
            activated = events.activation(index + 1)
            assert activated["old_session_closed"] is True and activated["live_sessions"] == 1
            assert activated["sessions_created"] == index + 2 and activated["sessions_closed"] == index + 1 and activated["max_live_sessions"] == 2
            _wait(lambda n=index + 2: c.state == TransactionState.IDLE and c.generation == n, "idle before next serial edit")
            current = candidate
        assert len(commits) == 5 and c.revision == 6 and c.generation == 6 and c.activation_pending is None
        assert c.request_frame(75)["ok"] and events.frame().ticket.generation == 6
    finally:
        closed = c.close()
    assert closed["sessions_created"] == closed["sessions_closed"] == 6 and closed["live_sessions"] == 0 and closed["max_live_sessions"] == 2
    assert closed["activations"] == 5 and closed["rollbacks"] == 0 and closed["all_created_sessions_closed"] is True
