"""Main-thread formal preview transaction/session coordinator (Batch 1).

The coordinator owns operation ids, session generations and navigation epochs.
It does not own authoritative Project history: the Host supplies a synchronous
``commit_handler`` which is invoked only after Worker validation and must
atomically apply the already-approved candidate tuple.  If that callback raises,
nothing is committed and the candidate is discarded.
"""
from __future__ import annotations
import threading
import time
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal

from ..core.project import Project
from ..engines.mlt.runtime import RuntimeLayout
from .contracts import PreviewFrame, PreviewTicket, TransactionState, ValidatedCandidate
from .worker import PreviewWorker


class PreviewWorkerError(RuntimeError):
    """A protocol/lifecycle misuse of the formal preview coordinator."""


class PreviewSessionCoordinator(QObject):
    ready = Signal(object)
    stateChanged = Signal(str)
    transactionStarted = Signal(object)
    transactionFinished = Signal(object)
    transactionCommitted = Signal(object)
    sessionActivated = Signal(object)
    frameReady = Signal(object)
    frameFailed = Signal(object)
    frameDiscarded = Signal(object)
    workerError = Signal(object)
    closed = Signal(object)

    def __init__(self, project: Project | None, *, base_dir: str, sequence_id: str | None = None, preview_width: int = 640, revision: int = 1, generation: int = 1, layout: RuntimeLayout | None = None, png_encoder: str = "qt", parent: QObject | None = None, auto_start: bool = True) -> None:
        super().__init__(parent)
        self._main_thread_id = threading.get_native_id()
        self._state = TransactionState.IDLE
        self._revision = int(revision)
        self._generation = int(generation)
        self._generation_serial = int(generation)
        self._sequence_id = sequence_id or (project.active_sequence_id if project is not None else "")
        self._png_encoder = png_encoder
        self._epoch = 0
        self._closed = False
        self._worker_available = False
        self._worker_info: dict[str, Any] | None = None
        self._error: dict[str, Any] | None = None
        self._connection_open = True
        self._next_operation = 0
        self._next_job = 0
        self._jobs: dict[int, PreviewTicket] = {}
        self._frame_in_flight: PreviewTicket | None = None
        self._pending_frame: tuple[int, int] | None = None  # latest (frame, epoch), bounded one
        self._active_op: int | None = None
        self._active_base_revision: int | None = None
        self._candidate_revision: int | None = None
        self._candidate_generation: int | None = None
        self._validation_frame: int | None = None
        self._commit_handler: Callable[[ValidatedCandidate], None] | None = None
        self._rollback_terminal: dict[str, Any] | None = None
        self._active_allow_preview_failure = False
        self._activation_pending: int | None = None
        self._has_active_session = False
        self._closed_info: dict[str, Any] | None = None
        self._counters = {"transactions_proposed": 0, "transactions_committed": 0, "transactions_rejected": 0, "transactions_cancelled": 0, "frames_requested": 0, "frames_accepted": 0, "frames_failed": 0, "frames_discarded": 0, "pending_overwritten": 0}
        self._worker = PreviewWorker(project, base_dir=base_dir, sequence_id=self._sequence_id, preview_width=preview_width, revision=revision, generation=generation, layout=layout, png_encoder=png_encoder, parent=self)
        self._worker.ready.connect(self._on_worker_ready)
        self._worker.transactionStarted.connect(self._on_transaction_started)
        self._worker.transactionValidated.connect(self._on_validated)
        self._worker.transactionRejected.connect(self._on_rejected)
        self._worker.sessionActivated.connect(self._on_activated)
        self._worker.transactionRolledBack.connect(self._on_rolled_back)
        self._worker.frameReady.connect(self._on_frame_ready)
        self._worker.frameFailed.connect(self._on_frame_failed)
        self._worker.workerFailed.connect(self._on_worker_failed)
        if auto_start:
            self._worker.start()

    # Read-only diagnostics for Batch2 Host/frontend wiring and tests.
    @property
    def state(self) -> TransactionState:
        return self._state

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def sequence_id(self) -> str:
        return self._sequence_id

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def worker_available(self) -> bool:
        return self._worker_available and not self._closed

    @property
    def activation_pending(self) -> int | None:
        return self._activation_pending

    @property
    def has_active_session(self) -> bool:
        return self._has_active_session

    @property
    def worker(self) -> PreviewWorker:
        return self._worker

    def _check_main(self) -> None:
        if threading.get_native_id() != self._main_thread_id:
            raise PreviewWorkerError("coordinator must be driven from its main thread")

    def _emit_state(self, state: TransactionState) -> None:
        self._state = state
        self.stateChanged.emit(state.value)

    def _set_idle_if_open(self) -> None:
        if self._connection_open and not self._closed and self._state not in (TransactionState.WORKER_ERROR, TransactionState.CLOSING):
            self._emit_state(TransactionState.IDLE)

    def _clear_active(self) -> None:
        self._active_op = None
        self._active_base_revision = None
        self._candidate_revision = None
        self._candidate_generation = None
        self._validation_frame = None
        self._commit_handler = None
        self._rollback_terminal = None
        self._active_allow_preview_failure = False

    def _on_worker_ready(self, info: dict[str, Any]) -> None:
        if not self._connection_open or self._closed:
            return
        self._worker_info = dict(info)
        self._worker_available = True
        self._has_active_session = bool(info.get("has_session", False))
        self.ready.emit(dict(info))

    def propose_transaction(self, candidate_snapshot_json: str, *, base_revision: int, sequence_id: str | None = None, validation_frame: int = 0, commit_handler: Callable[[ValidatedCandidate], None], allow_preview_failure: bool = False) -> dict[str, Any]:
        """Accept at most one structural transaction. No authority is changed here."""
        self._check_main()
        if self._closed or self._state == TransactionState.CLOSING:
            return {"ok": False, "code": "closing", "revision": self._revision, "generation": self._generation}
        if self._state == TransactionState.WORKER_ERROR or not self._worker_available:
            return {"ok": False, "code": "preview_worker_unavailable", "revision": self._revision, "generation": self._generation}
        if self._state != TransactionState.IDLE or self._active_op is not None or self._activation_pending is not None:
            code = "preview_switching" if self._activation_pending is not None else "transaction_busy"
            return {"ok": False, "code": code, "revision": self._revision, "generation": self._generation}
        if isinstance(base_revision, bool) or not isinstance(base_revision, int) or base_revision != self._revision:
            return {"ok": False, "code": "stale_revision", "revision": self._revision, "generation": self._generation}
        if isinstance(validation_frame, bool) or not isinstance(validation_frame, int) or validation_frame < 0:
            return {"ok": False, "code": "invalid_command", "message": "validation_frame must be a non-negative integer", "revision": self._revision}
        if not isinstance(candidate_snapshot_json, str) or not callable(commit_handler):
            return {"ok": False, "code": "invalid_command", "message": "candidate snapshot and commit handler are required", "revision": self._revision}
        self._next_operation += 1
        operation_id = self._next_operation
        self._generation_serial += 1
        candidate_generation = self._generation_serial
        candidate_revision = self._revision + 1
        self._active_op = operation_id
        self._active_base_revision = self._revision
        self._candidate_revision = candidate_revision
        self._candidate_generation = candidate_generation
        self._validation_frame = validation_frame
        self._commit_handler = commit_handler
        self._rollback_terminal = None
        self._active_allow_preview_failure = bool(allow_preview_failure)
        self._counters["transactions_proposed"] += 1
        self._emit_state(TransactionState.PENDING)
        self._worker.begin_transaction({
            "operation_id": operation_id, "base_revision": self._revision,
            "candidate_revision": candidate_revision, "generation": candidate_generation,
            "sequence_id": sequence_id or self._sequence_id, "candidate_snapshot_json": candidate_snapshot_json,
            "validation_frame": validation_frame,
        })
        return {"ok": True, "accepted": True, "pending": True, "operation_id": operation_id, "status": "pending", "base_revision": self._revision, "candidate_revision": candidate_revision, "generation": candidate_generation}

    def _on_transaction_started(self, payload: dict[str, Any]) -> None:
        if not self._connection_open or self._closed or self._state != TransactionState.PENDING or payload.get("operation_id") != self._active_op:
            return
        self._emit_state(TransactionState.VALIDATING)
        self.transactionStarted.emit(dict(payload))

    def _on_validated(self, payload: dict[str, Any]) -> None:
        if not self._connection_open or self._closed or payload.get("operation_id") != self._active_op or self._state not in (TransactionState.PENDING, TransactionState.VALIDATING):
            return
        if self._rollback_terminal is not None:
            return  # cancellation already requested; Worker will discard its candidate
        descriptor = ValidatedCandidate(
            operation_id=int(self._active_op), base_revision=int(self._active_base_revision),
            candidate_revision=int(self._candidate_revision), generation=int(self._candidate_generation),
            sequence_id=str(payload.get("sequence_id")), validation_frame=int(self._validation_frame),
            worker_thread_id=int(payload.get("caller_thread_id")), validation_render_ms=float(payload.get("validation_render_ms", 0.0)),
            validation_total_ms=float(payload.get("validation_total_ms", 0.0)),
        )
        handler = self._commit_handler
        try:
            assert handler is not None
            handler(descriptor)
        except Exception as exc:
            # Validated worker candidate exists; authoritative Host callback failed.
            self._rollback_terminal = {"status": "rejected", "ok": False, "code": "commit_failed", "message": f"{type(exc).__name__}: {exc}", "stage": "host_commit"}
            self._commit_handler = None
            self._worker.discard_candidate(descriptor.operation_id)
            return
        self._commit_handler = None
        self._revision = descriptor.candidate_revision
        self._generation = descriptor.generation
        self._sequence_id = descriptor.sequence_id
        self._activation_pending = descriptor.operation_id
        self._epoch += 1  # old-generation/old-epoch in-flight preview results are now stale
        self._pending_frame = None
        self._counters["transactions_committed"] += 1
        self._has_active_session = True
        self._emit_state(TransactionState.COMMITTED)
        common = {
            "ok": True, "status": "committed", "operation_id": descriptor.operation_id,
            "revision": self._revision, "generation": self._generation, "sequence_id": self._sequence_id,
            "activation_pending": True, "worker_thread_id": descriptor.worker_thread_id,
            "validation_render_ms": descriptor.validation_render_ms, "validation_total_ms": descriptor.validation_total_ms,
            "preview_failed": False,
        }
        self.transactionCommitted.emit(dict(common))
        self.transactionFinished.emit(dict(common))
        self._active_op = None
        self._worker.activate_candidate(descriptor.operation_id)

    def _finish_rollback_terminal(self) -> None:
        terminal = self._rollback_terminal or {"status": "cancelled", "ok": False, "code": "transaction_cancelled", "message": "transaction cancelled before commit"}
        status = str(terminal["status"])
        payload = {**terminal, "operation_id": self._active_op, "revision": self._revision, "generation": self._generation, "activation_pending": False}
        if status == "rejected":
            self._counters["transactions_rejected"] += 1
            self._emit_state(TransactionState.REJECTED)
        else:
            self._counters["transactions_cancelled"] += 1
            self._emit_state(TransactionState.CANCELLED)
        self.transactionFinished.emit(payload)
        self._clear_active()
        self._set_idle_if_open()

    def _on_rejected(self, payload: dict[str, Any]) -> None:
        if not self._connection_open or self._closed or payload.get("operation_id") != self._active_op or self._state not in (TransactionState.PENDING, TransactionState.VALIDATING):
            return
        if self._rollback_terminal is not None:
            return  # cancellation waits for queued discard acknowledgement
        code = "preview_failed" if payload.get("code") == "preview_validation_failed" else str(payload.get("code") or "preview_failed")
        if self._active_allow_preview_failure and code == "preview_failed":
            # Explicit repair-policy exception (Relink): commit the authoritative
            # candidate even though preview validation failed, then drop the old
            # preview Session in the worker and enter an explicit no-session context.
            message = str(payload.get("message") or "preview validation failed")
            descriptor = ValidatedCandidate(
                operation_id=int(self._active_op), base_revision=int(self._active_base_revision),
                candidate_revision=int(self._candidate_revision), generation=int(self._candidate_generation),
                sequence_id=self._sequence_id, validation_frame=int(self._validation_frame),
                worker_thread_id=int(payload.get("caller_thread_id", 0)), validation_render_ms=0.0,
                validation_total_ms=float(payload.get("elapsed_ms", 0.0)), preview_failed=True, preview_error=message,
            )
            handler = self._commit_handler
            try:
                assert handler is not None
                handler(descriptor)
            except Exception as exc:
                result = {"ok": False, "status": "rejected", "operation_id": self._active_op, "code": "commit_failed", "message": f"{type(exc).__name__}: {exc}", "stage": "host_commit", "revision": self._revision, "generation": self._generation, "activation_pending": False, "worker_detail": dict(payload)}
                self._counters["transactions_rejected"] += 1
                self._emit_state(TransactionState.REJECTED); self.transactionFinished.emit(result)
                self._clear_active(); self._set_idle_if_open()
                return
            self._commit_handler = None
            self._revision = descriptor.candidate_revision
            self._generation = descriptor.generation
            self._sequence_id = descriptor.sequence_id
            self._activation_pending = descriptor.operation_id
            self._epoch += 1
            self._pending_frame = None
            self._counters["transactions_committed"] += 1
            self._has_active_session = False
            self._emit_state(TransactionState.COMMITTED)
            common = {"ok": True, "status": "committed", "operation_id": descriptor.operation_id, "revision": self._revision, "generation": self._generation, "sequence_id": self._sequence_id, "activation_pending": True, "preview_failed": True, "preview_error": message, "worker_thread_id": descriptor.worker_thread_id}
            self.transactionCommitted.emit(dict(common)); self.transactionFinished.emit(dict(common))
            self._clear_active()
            self._worker.deactivate_current({"operation_id": descriptor.operation_id, "generation": descriptor.generation, "revision": descriptor.candidate_revision, "sequence_id": descriptor.sequence_id})
            return
        result = {
            "ok": False, "status": "rejected", "operation_id": self._active_op, "code": code,
            "message": payload.get("message") or "preview validation failed", "stage": payload.get("stage"),
            "revision": self._revision, "generation": self._generation, "activation_pending": False,
            "worker_detail": dict(payload),
        }
        self._counters["transactions_rejected"] += 1
        self._emit_state(TransactionState.REJECTED)
        self.transactionFinished.emit(result)
        self._clear_active()
        self._set_idle_if_open()

    def cancel_active(self, reason: str = "user_cancelled") -> bool:
        """Cancel only an uncommitted transaction; committed success is never rolled back."""
        self._check_main()
        if self._active_op is None or self._state not in (TransactionState.PENDING, TransactionState.VALIDATING) or self._rollback_terminal is not None:
            return False
        self._rollback_terminal = {"status": "cancelled", "ok": False, "code": "transaction_cancelled", "message": reason, "stage": "cancel"}
        self._commit_handler = None
        self._worker.discard_candidate(self._active_op)
        return True

    def _on_rolled_back(self, payload: dict[str, Any]) -> None:
        if not self._connection_open or self._closed or payload.get("operation_id") != self._active_op:
            return
        if self._rollback_terminal is None:
            # A rollback without a known terminal reason is a protocol violation, not a silent success.
            self._on_worker_failed({"stage": "transactionRolledBack", "code": "worker_protocol_error", "message": "unexpected candidate rollback"})
            return
        self._rollback_terminal["worker_detail"] = dict(payload)
        self._finish_rollback_terminal()

    def _on_activated(self, payload: dict[str, Any]) -> None:
        if not self._connection_open or self._closed or payload.get("operation_id") != self._activation_pending:
            return
        self._activation_pending = None
        self._has_active_session = bool(payload.get("has_session", False))
        self.sessionActivated.emit(dict(payload))
        if self._state == TransactionState.COMMITTED:
            self._set_idle_if_open()

    def commit_without_preview(self, *, commit_handler: Callable[[ValidatedCandidate], None], sequence_id: str | None = None, preview_error: str | None = None) -> dict[str, Any]:
        """Atomically commit an empty/preview-disabled context without compiling a Session.

        Used only for existing semantics where there is no renderable preview
        (zero-frame sequence or render_preview=False/worker unavailable). It still
        owns an operation/generation and closes any old current Session in Worker.
        """
        self._check_main()
        if self._closed or self._state == TransactionState.CLOSING:
            return {"ok": False, "code": "closing", "revision": self._revision, "generation": self._generation}
        if self._state not in (TransactionState.IDLE, TransactionState.WORKER_ERROR) or self._active_op is not None or self._activation_pending is not None:
            return {"ok": False, "code": "transaction_busy", "revision": self._revision, "generation": self._generation}
        if not callable(commit_handler):
            return {"ok": False, "code": "invalid_command", "message": "commit_handler is required"}
        self._next_operation += 1
        operation_id = self._next_operation
        self._generation_serial += 1
        candidate_generation = self._generation_serial
        candidate_revision = self._revision + 1
        descriptor = ValidatedCandidate(
            operation_id=operation_id, base_revision=self._revision, candidate_revision=candidate_revision,
            generation=candidate_generation, sequence_id=sequence_id or self._sequence_id,
            validation_frame=0, worker_thread_id=0, validation_render_ms=0.0, validation_total_ms=0.0,
            preview_failed=preview_error is not None, preview_error=preview_error,
        )
        try:
            commit_handler(descriptor)
        except Exception as exc:
            result = {"ok": False, "status": "rejected", "operation_id": operation_id, "code": "commit_failed", "message": f"{type(exc).__name__}: {exc}", "stage": "host_commit", "revision": self._revision, "generation": self._generation, "activation_pending": False}
            self._counters["transactions_rejected"] += 1
            self._emit_state(TransactionState.REJECTED); self.transactionFinished.emit(result); self._set_idle_if_open()
            return {"ok": False, **result}
        self._revision = candidate_revision; self._generation = candidate_generation; self._sequence_id = descriptor.sequence_id
        self._epoch += 1; self._pending_frame = None; self._counters["transactions_committed"] += 1
        common = {"ok": True, "status": "committed", "operation_id": operation_id, "revision": self._revision, "generation": self._generation, "sequence_id": self._sequence_id, "activation_pending": self._worker_available, "preview_failed": preview_error is not None, "preview_error": preview_error, "worker_thread_id": 0}
        if self._worker_available:
            self._activation_pending = operation_id
            self._has_active_session = False
            self._emit_state(TransactionState.COMMITTED); self.transactionCommitted.emit(dict(common)); self.transactionFinished.emit(dict(common))
            self._worker.deactivate_current({"operation_id": operation_id, "generation": candidate_generation, "revision": candidate_revision, "sequence_id": descriptor.sequence_id})
        else:
            self._has_active_session = False
            common["activation_pending"] = False
            self._emit_state(TransactionState.COMMITTED); self.transactionCommitted.emit(dict(common)); self.transactionFinished.emit(dict(common)); self._set_idle_if_open()
        return {"ok": True, "accepted": True, "pending": False, "operation_id": operation_id, "status": "pending_activation" if self._activation_pending is not None else "committed", "base_revision": candidate_revision - 1, "candidate_revision": candidate_revision, **{k: common[k] for k in ("revision", "generation")}}

    def advance_epoch(self, reason: str = "navigation") -> int:
        self._check_main()
        if self._closed or self._state == TransactionState.CLOSING:
            return self._epoch
        self._epoch += 1
        self._pending_frame = None
        return self._epoch

    def revise_active(self, new_revision: int) -> bool:
        """Mirror legacy Host navigation-only revision increment, without compiling."""
        self._check_main()
        if self._closed or self._state != TransactionState.IDLE or self._active_op is not None or self._activation_pending is not None:
            return False
        if isinstance(new_revision, bool) or not isinstance(new_revision, int) or new_revision <= self._revision:
            return False
        self._revision = new_revision
        self._epoch += 1
        self._pending_frame = None
        if self._has_active_session and self._worker_available:
            self._worker.update_active_revision(self._generation, new_revision)
        return True

    def request_frame(self, frame: int, *, epoch: int | None = None) -> dict[str, Any]:
        self._check_main()
        if self._closed or self._state == TransactionState.CLOSING:
            return {"ok": False, "code": "closing", "revision": self._revision, "generation": self._generation}
        if self._state == TransactionState.WORKER_ERROR or not self._worker_available:
            return {"ok": False, "code": "preview_worker_unavailable", "revision": self._revision, "generation": self._generation}
        if self._state == TransactionState.COMMITTED or self._activation_pending is not None:
            return {"ok": False, "code": "preview_switching", "revision": self._revision, "generation": self._generation}
        if isinstance(frame, bool) or not isinstance(frame, int) or frame < 0:
            return {"ok": False, "code": "invalid_command", "message": "frame must be a non-negative integer"}
        requested_epoch = self._epoch if epoch is None else epoch
        if requested_epoch != self._epoch:
            return {"ok": False, "code": "stale_epoch", "revision": self._revision, "generation": self._generation, "epoch": self._epoch}
        self._counters["frames_requested"] += 1
        if self._frame_in_flight is not None or self._pending_frame is not None:
            if self._pending_frame is not None:
                self._counters["pending_overwritten"] += 1
            self._pending_frame = (frame, self._epoch)
            return {"ok": True, "queued_latest": True, "pending_frame": frame, "epoch": self._epoch}
        return self._dispatch_frame(frame)

    def _dispatch_frame(self, frame: int) -> dict[str, Any]:
        if self._frame_in_flight is not None or self._closed or self._state in (TransactionState.WORKER_ERROR, TransactionState.CLOSING):
            return {"ok": False, "code": "frame_scheduler_unavailable"}
        self._next_job += 1
        ticket = PreviewTicket(self._next_job, self._generation, self._sequence_id, self._revision, self._epoch, frame, time.perf_counter())
        self._frame_in_flight = ticket
        self._jobs[ticket.job_id] = ticket
        self._worker.request_frame(ticket)
        return {"ok": True, "ticket": ticket.to_dict(), "job_id": ticket.job_id}

    def _pump_pending_frame(self) -> None:
        if self._frame_in_flight is not None or self._pending_frame is None or self._closed:
            return
        frame, epoch = self._pending_frame
        self._pending_frame = None
        if epoch != self._epoch or self._state in (TransactionState.WORKER_ERROR, TransactionState.CLOSING, TransactionState.COMMITTED) or not self._worker_available:
            return
        self._dispatch_frame(frame)

    def _ticket_is_current(self, ticket: PreviewTicket) -> str | None:
        if ticket.job_id not in self._jobs or self._jobs[ticket.job_id] != ticket:
            return "unknown_job"
        if ticket.generation != self._generation or ticket.revision != self._revision:
            return "stale_generation_or_revision"
        if ticket.sequence_id != self._sequence_id:
            return "wrong_sequence"
        if ticket.epoch != self._epoch:
            return "stale_epoch"
        return None

    def _on_frame_ready(self, frame: PreviewFrame) -> None:
        if not self._connection_open or self._closed:
            return
        reason = self._ticket_is_current(frame.ticket)
        self._jobs.pop(frame.ticket.job_id, None)
        if self._frame_in_flight == frame.ticket:
            self._frame_in_flight = None
        if reason is not None:
            self._counters["frames_discarded"] += 1
            self.frameDiscarded.emit({"reason": reason, "ticket": frame.ticket.to_dict()})
            self._pump_pending_frame()
            return
        self._counters["frames_accepted"] += 1
        self.frameReady.emit(frame)
        self._pump_pending_frame()

    def _on_frame_failed(self, payload: dict[str, Any]) -> None:
        if not self._connection_open or self._closed:
            return
        raw_ticket = payload.get("ticket")
        job_id = raw_ticket.get("job_id") if isinstance(raw_ticket, dict) else None
        known = self._jobs.get(job_id) if isinstance(job_id, int) else None
        if known is None:
            self._counters["frames_discarded"] += 1
            self.frameDiscarded.emit({"reason": "unknown_or_late_failure", "worker_detail": dict(payload)})
            return
        reason = self._ticket_is_current(known)
        self._jobs.pop(job_id, None)
        if self._frame_in_flight == known:
            self._frame_in_flight = None
        if reason is not None:
            self._counters["frames_discarded"] += 1
            self.frameDiscarded.emit({"reason": reason, "ticket": known.to_dict(), "worker_detail": dict(payload)})
            self._pump_pending_frame()
            return
        self._counters["frames_failed"] += 1
        self.frameFailed.emit({"ok": False, "ticket": known.to_dict(), "code": payload.get("code", "preview_render_failed"), "message": payload.get("message", ""), "stage": payload.get("stage"), "worker_detail": dict(payload)})
        self._pump_pending_frame()

    def _on_worker_failed(self, payload: dict[str, Any]) -> None:
        if not self._connection_open or self._closed:
            return
        self._worker_available = False
        self._has_active_session = False
        self._frame_in_flight = None
        self._pending_frame = None
        self._error = dict(payload)
        uncommitted_op = self._active_op
        # A committed transaction stays committed. Only an uncommitted candidate is terminated here.
        if uncommitted_op is not None and self._state in (TransactionState.PENDING, TransactionState.VALIDATING):
            result = {"ok": False, "status": "worker_error", "operation_id": uncommitted_op, "code": "preview_worker_error", "message": payload.get("message") or "preview worker failed", "stage": payload.get("stage"), "revision": self._revision, "generation": self._generation, "activation_pending": False, "worker_detail": dict(payload)}
            self._counters["transactions_rejected"] += 1
            self._emit_state(TransactionState.WORKER_ERROR)
            self.transactionFinished.emit(result)
            self._clear_active()
        else:
            self._emit_state(TransactionState.WORKER_ERROR)
        self._activation_pending = None
        self.workerError.emit(dict(payload))

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": self._state.value, "revision": self._revision, "generation": self._generation, "png_encoder": self._png_encoder,
            "sequence_id": self._sequence_id, "epoch": self._epoch, "worker_available": self.worker_available,
            "worker_info": dict(self._worker_info or {}), "error": self._error,
            "active_operation_id": self._active_op, "activation_pending": self._activation_pending,
            "has_active_session": self._has_active_session,
            "counters": dict(self._counters), "jobs_in_flight": len(self._jobs),
            "pending_latest_frame": self._pending_frame,
        }

    def close(self, timeout_ms: int = 8000) -> dict[str, Any]:
        """Close only: cancel an uncommitted candidate, retain committed success, join worker."""
        self._check_main()
        if self._closed:
            return dict(self._closed_info or {})
        self._emit_state(TransactionState.CLOSING)
        uncommitted = self._activation_pending is None and self._active_op is not None and bool(self._worker_available)
        if uncommitted:
            payload = {"ok": False, "status": "cancelled", "operation_id": self._active_op, "code": "cancelled_on_close", "message": "window closing before transaction commit", "revision": self._revision, "generation": self._generation, "activation_pending": False}
            self._counters["transactions_cancelled"] += 1
            self.transactionFinished.emit(payload)
        self._connection_open = False
        self._closed = True
        self._clear_active()
        self._activation_pending = None
        self._jobs.clear()
        self._frame_in_flight = None
        self._pending_frame = None
        info = self._worker.close(timeout_ms)
        self._closed_info = dict(info)
        self.closed.emit(dict(info))
        return dict(info)
