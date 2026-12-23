"""Single-worker Qt-side coordinator for two-phase PCM epoch admission.

This module is deliberately not wired to PCMPlaybackController, the Feeder,
TimelineHost, or the production UI yet.  It only turns the synchronous
authorizer's ticket API into a strictly serial background-verify → main-thread
commit flow.

Thread rules (enforced; an off-thread call raises PCMCoordinatorThreadError):
* All public mutating methods, ``poll()`` and ``take_permit()`` run on the
  coordinator's owning thread (the thread that constructs it, normally GUI).
* Exactly one worker thread calls ``verify_epoch_verification``.  It never
  commits tickets or touches coordinator-owned permits.
* A GUI request generation decides whether a returned result is still the
  current request.  It does not make a Ticket valid: only the Authorizer's
  ``commit_epoch_verification`` can consume the Ticket and issue a Permit.
* Besides the one running verification there is at most one pending job.  A
  newer request replaces that slot and moves the discarded PREPARED Ticket to
  CANCELLED explicitly; it is never left in the queue or in PREPARED state.
"""
from __future__ import annotations

from dataclasses import dataclass
import queue
import threading
import time
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from mediastudio.engines.mlt.pcm_authorization import (
    EpochPermit, EpochVerificationTicket, PCMGrantError, ProductionPCMAuthorizer,
    ProductionPCMGrant,
)


class PCMCoordinatorThreadError(RuntimeError):
    """Raised when coordinator state is touched off its owning thread."""


TICKET_CANCEL_RETRY_MAX_ENTRIES = 64
TICKET_CANCEL_RETRY_BACKOFF_S = 0.25
TICKET_CANCEL_RETRY_BACKOFF_MAX_S = 5.0
TICKET_CANCEL_RETRY_MAX_ATTEMPTS = 8
TICKET_CANCEL_RETRY_WINDOW_S = 30.0
_TERMINAL_TICKET_CANCEL_CODES = frozenset({
    "ticket_not_found", "ticket_not_prepared", "ticket_consumed", "ticket_expired",
})


def _monotonic() -> float:
    return time.monotonic()


@dataclass(frozen=True)
class PCMAuthorizationResult:
    """A terminal or cancellation result delivered on the coordinator thread."""
    state: str  # ready | denied | failed | cancelled | closed
    request_generation: int
    request_id: Any = None
    code: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class CoordinatedEpochPermit:
    """A permit explicitly taken from the coordinator, now owned by the caller."""
    permit: EpochPermit
    request_generation: int
    request_id: Any
    grant_id: str
    project_revision: Any


@dataclass
class _VerificationJob:
    generation: int
    request_id: Any
    project_revision: Any
    grant_id: str
    ticket: EpochVerificationTicket
    cancelled: threading.Event


@dataclass(frozen=True)
class _WorkerOutcome:
    job: _VerificationJob
    kind: str  # verified | cancelled | denied | failed
    code: str | None = None
    message: str | None = None


@dataclass
class _TicketCancelRetry:
    ticket: EpochVerificationTicket
    reason: str
    first_failed_at: float
    attempts: int
    next_attempt_at: float
    last_error: str


class PCMAuthorizationCoordinator(QObject):
    """One serial verifier; current generation only may commit on the Qt thread."""

    resultReady = Signal(object)

    def __init__(self, authorizer: ProductionPCMAuthorizer, *, parent: QObject | None = None,
                 poll_interval_ms: int = 10) -> None:
        super().__init__(parent)
        self._authorizer = authorizer
        self._owner_thread_id = threading.get_ident()
        self._generation = 0
        self._state = "idle"
        self._grant: ProductionPCMGrant | None = None
        self._project_revision: Any = None
        self._active_job: _VerificationJob | None = None
        self._owned_permit: tuple[EpochPermit, _VerificationJob] | None = None
        self._last_result: PCMAuthorizationResult | None = None
        self._release_errors: list[str] = []
        self._ticket_cancel_failures = 0
        self._ticket_cancel_abandoned = 0
        self._last_ticket_cancel_error: str | None = None
        self._ticket_cancel_retries: list[_TicketCancelRetry] = []
        self._stale_result_count = 0
        self._closed = False
        # At most one pending job exists in addition to the one worker job.
        self._job_condition = threading.Condition()
        self._pending_job: _VerificationJob | None = None
        self._running_job: _VerificationJob | None = None
        self._worker_stop = False
        self._outcomes: queue.Queue[_WorkerOutcome] = queue.Queue()
        self._worker = threading.Thread(
            target=self._worker_loop, name="pcm-authorization-coordinator", daemon=True)
        self._worker.start()
        self._timer: QTimer | None = None
        if poll_interval_ms > 0:
            self._timer = QTimer(self)
            self._timer.setInterval(int(poll_interval_ms))
            self._timer.timeout.connect(self.poll)
            self._timer.start()

    # -- read-only introspection -------------------------------------------
    @property
    def state(self) -> str: return self._state
    @property
    def generation(self) -> int: return self._generation
    @property
    def project_revision(self) -> Any: return self._project_revision
    @property
    def grant_id(self) -> str | None:
        return None if self._grant is None else self._grant.grant_id
    @property
    def last_result(self) -> PCMAuthorizationResult | None: return self._last_result
    @property
    def stale_result_count(self) -> int: return self._stale_result_count
    @property
    def worker_alive(self) -> bool: return self._worker.is_alive()
    @property
    def work_in_progress(self) -> bool:
        """True while an epoch ticket is queued/running or its outcome is unpolled."""
        with self._job_condition:
            queued_or_running = self._pending_job is not None or self._running_job is not None
        return self._active_job is not None or queued_or_running
    @property
    def pending_request_count(self) -> int:
        with self._job_condition:
            return 1 if self._pending_job is not None else 0
    @property
    def ticket_cancel_failures(self) -> int: return self._ticket_cancel_failures
    @property
    def last_ticket_cancel_error(self) -> str | None: return self._last_ticket_cancel_error
    @property
    def ticket_cancel_abandoned(self) -> int: return self._ticket_cancel_abandoned
    @property
    def pending_ticket_cancel_retries(self) -> int: return len(self._ticket_cancel_retries)

    # -- Qt/main-thread commands -------------------------------------------
    def set_context(self, grant: ProductionPCMGrant | None, *, project_revision: Any) -> int:
        """Bind a new immutable project/grant context; invalidates old requests.

        Grant revocation is intentionally *not* performed here: the Grant
        lifecycle belongs to the authorizer/owner, not to the GUI generation.
        """
        self._assert_owner_thread()
        self._ensure_open()
        self._advance_generation("project_switched")
        self._cancel_unstarted_jobs("project_switched")
        self._grant = grant
        self._project_revision = project_revision
        self._state = "idle"
        self._last_result = None
        return self._generation

    def request_epoch(self, *, request_id: Any = None, ttl_seconds: float | None = None) -> int:
        """Supersede any prior request and queue one background verification.

        Preparing the Ticket is a short lock operation.  No permit exists yet.
        """
        self._assert_owner_thread()
        self._ensure_open()
        self._retry_ticket_cancellations()
        if self._grant is None:
            raise PCMGrantError("no_authorization_context", "set_context() has no active grant")
        generation = self._advance_generation("superseded")
        self._cancel_unstarted_jobs("superseded")
        try:
            ticket = self._authorizer.prepare_epoch_verification(
                self._grant, request_id=request_id, ttl_seconds=ttl_seconds)
        except PCMGrantError as exc:
            self._state = "denied"
            self._finish(PCMAuthorizationResult("denied", generation, request_id, exc.code, str(exc)))
            raise
        job = _VerificationJob(
            generation=generation, request_id=request_id,
            project_revision=self._project_revision, grant_id=self._grant.grant_id,
            ticket=ticket, cancelled=threading.Event(),
        )
        self._active_job = job
        self._state = "verifying"
        self._last_result = None
        self._queue_latest_job(job)
        return generation

    def invalidate(self, reason: str = "cancelled") -> int:
        """Invalidate the current request immediately, without waiting for hash work."""
        self._assert_owner_thread()
        if self._closed:
            return self._generation
        old_job = self._active_job
        self._advance_generation(reason)
        self._cancel_unstarted_jobs(reason)
        self._state = "cancelled"
        result = PCMAuthorizationResult(
            "cancelled", self._generation,
            old_job.request_id if old_job is not None else None,
            code=reason, message="current authorization request was invalidated",
        )
        self._finish(result)
        return self._generation

    def take_permit(self) -> CoordinatedEpochPermit | None:
        """Take ownership of the current ready permit exactly once.

        After this returns non-None the coordinator will no longer auto-release
        it: the caller must hand it to the Controller, or return it through
        ``release_unstarted_permit`` itself if takeover fails.
        """
        self._assert_owner_thread()
        if self._closed or self._state != "ready" or self._owned_permit is None:
            return None
        permit, job = self._owned_permit
        self._owned_permit = None
        self._state = "taken"
        return CoordinatedEpochPermit(
            permit=permit, request_generation=job.generation, request_id=job.request_id,
            grant_id=job.grant_id, project_revision=job.project_revision,
        )

    def close(self) -> None:
        """Invalidate, reclaim an unclaimed ready permit, stop accepting new work."""
        self._assert_owner_thread()
        if self._closed:
            return
        old_job = self._active_job
        self._advance_generation("closed")
        self._cancel_unstarted_jobs("closed")
        self._closed = True
        self._state = "closed"
        if self._timer is not None:
            self._timer.stop()
        with self._job_condition:
            self._worker_stop = True
            self._job_condition.notify_all()
        self._finish(PCMAuthorizationResult(
            "closed", self._generation, old_job.request_id if old_job is not None else None,
            code="closed", message="coordinator closed",
        ))

    def wait_for_worker(self, timeout: float = 5.0) -> bool:
        """For orderly shutdown/tests; GUI code should normally not wait."""
        if self._worker is threading.current_thread():
            return False
        self._worker.join(timeout)
        return not self._worker.is_alive()

    # -- main-thread result processing -------------------------------------
    @Slot()
    def poll(self) -> list[PCMAuthorizationResult]:
        """Drain worker outcomes and commit only the current verified Ticket."""
        self._assert_owner_thread()
        self._retry_ticket_cancellations()
        results: list[PCMAuthorizationResult] = []
        while True:
            try:
                outcome = self._outcomes.get_nowait()
            except queue.Empty:
                break
            result = self._handle_outcome(outcome)
            if result is not None:
                results.append(result)
        return results

    # -- internals ----------------------------------------------------------
    def _assert_owner_thread(self) -> None:
        if threading.get_ident() != self._owner_thread_id:
            raise PCMCoordinatorThreadError(
                "PCMAuthorizationCoordinator state must only be touched on its owning thread")

    def _ensure_open(self) -> None:
        if self._closed:
            raise PCMGrantError("coordinator_closed", "authorization coordinator is closed")

    def _advance_generation(self, reason: str) -> int:
        self._generation += 1
        job = self._active_job
        self._active_job = None
        if job is not None:
            job.cancelled.set()
        owned = self._owned_permit
        self._owned_permit = None
        if owned is not None:
            permit, _old_job = owned
            try:
                self._authorizer.release_unstarted_permit(permit, reason=reason)
            except PCMGrantError as exc:
                # The caller bypassed take_permit() and already used it.  Keep
                # the diagnostic; only real cleanup evidence may release it.
                self._release_errors.append(exc.code)
        return self._generation

    def _cancel_ticket_if_prepared(self, ticket: EpochVerificationTicket, reason: str) -> None:
        try:
            self._authorizer.cancel_epoch_verification(ticket, reason=reason)
        except Exception as exc:
            # A cancellation diagnostic must never turn a new request that is
            # already being queued into a caller-visible failure.  Retry on
            # poll()/request_epoch() with a bounded backoff/retry budget.
            self._record_ticket_cancel_failure(ticket, reason, exc)

    def _record_ticket_cancel_failure(self, ticket: EpochVerificationTicket, reason: str,
                                      exc: Exception, *, existing: _TicketCancelRetry | None = None,
                                      now: float | None = None) -> _TicketCancelRetry | None:
        self._ticket_cancel_failures += 1
        text = (f"PCMGrantError[{exc.code}]: {exc}" if isinstance(exc, PCMGrantError)
                else f"{type(exc).__name__}: {exc}")
        self._last_ticket_cancel_error = text
        if isinstance(exc, PCMGrantError) and exc.code in _TERMINAL_TICKET_CANCEL_CODES:
            self._ticket_cancel_abandoned += 1
            return None  # a deleted/expired/consumed Ticket is terminal; never retry it
        now = _monotonic() if now is None else now
        if existing is None:
            if len(self._ticket_cancel_retries) >= TICKET_CANCEL_RETRY_MAX_ENTRIES:
                victim = min(self._ticket_cancel_retries,
                             key=lambda record: record.first_failed_at)
                self._ticket_cancel_retries.remove(victim)
                self._ticket_cancel_abandoned += 1
            record = _TicketCancelRetry(
                ticket=ticket, reason=reason, first_failed_at=now, attempts=1,
                next_attempt_at=now + self._ticket_cancel_backoff(1), last_error=text,
            )
            self._ticket_cancel_retries.append(record)
            return record
        existing.attempts += 1
        existing.last_error = text
        if (existing.attempts >= TICKET_CANCEL_RETRY_MAX_ATTEMPTS
                or now - existing.first_failed_at >= TICKET_CANCEL_RETRY_WINDOW_S):
            self._ticket_cancel_abandoned += 1
            return None
        existing.next_attempt_at = now + self._ticket_cancel_backoff(existing.attempts)
        return existing

    @staticmethod
    def _ticket_cancel_backoff(attempt: int) -> float:
        return min(TICKET_CANCEL_RETRY_BACKOFF_MAX_S,
                   TICKET_CANCEL_RETRY_BACKOFF_S * (2 ** max(0, attempt - 1)))

    def _retry_ticket_cancellations(self) -> None:
        if not self._ticket_cancel_retries:
            return
        now = _monotonic()
        retries, self._ticket_cancel_retries = self._ticket_cancel_retries, []
        for record in retries:
            if now - record.first_failed_at >= TICKET_CANCEL_RETRY_WINDOW_S:
                self._ticket_cancel_abandoned += 1
                continue
            if now < record.next_attempt_at:
                self._ticket_cancel_retries.append(record)
                continue
            try:
                cancelled = self._authorizer.cancel_epoch_verification(
                    record.ticket, reason=record.reason)
            except Exception as exc:
                kept = self._record_ticket_cancel_failure(
                    record.ticket, record.reason, exc, existing=record, now=now)
                if kept is not None:
                    self._ticket_cancel_retries.append(kept)
            else:
                if not cancelled:
                    # The Ticket reached a non-prepared terminal state already;
                    # there is nothing left to cancel and no retry is needed.
                    self._ticket_cancel_abandoned += 1

    def _cancel_unstarted_jobs(self, reason: str) -> None:
        """Cancel the running job and discard the one pending slot immediately."""
        with self._job_condition:
            pending = self._pending_job
            self._pending_job = None
            running = self._running_job
        if pending is not None:
            pending.cancelled.set()
        if running is not None:
            running.cancelled.set()
        if pending is not None:
            self._cancel_ticket_if_prepared(pending.ticket, reason)

    def _queue_latest_job(self, job: _VerificationJob) -> None:
        dropped: _VerificationJob | None = None
        with self._job_condition:
            dropped = self._pending_job
            self._pending_job = job
            self._job_condition.notify()
        if dropped is not None and dropped is not job:
            dropped.cancelled.set()
            self._cancel_ticket_if_prepared(dropped.ticket, "superseded_before_verification")

    def _finish(self, result: PCMAuthorizationResult) -> PCMAuthorizationResult:
        self._last_result = result
        self.resultReady.emit(result)
        return result

    def _worker_loop(self) -> None:
        while True:
            with self._job_condition:
                while self._pending_job is None and not self._worker_stop:
                    self._job_condition.wait()
                if self._pending_job is None:
                    return
                job = self._pending_job
                self._pending_job = None
                self._running_job = job
            try:
                if job.cancelled.is_set():
                    outcome = _WorkerOutcome(job, "cancelled", "verification_cancelled",
                                             "cancelled before verification started")
                else:
                    try:
                        self._authorizer.verify_epoch_verification(
                            job.ticket, is_cancelled=job.cancelled.is_set)
                    except PCMGrantError as exc:
                        kind = "cancelled" if exc.code == "verification_cancelled" else "denied"
                        outcome = _WorkerOutcome(job, kind, exc.code, str(exc))
                    except BaseException as exc:
                        outcome = _WorkerOutcome(
                            job, "failed", "verification_exception", f"{type(exc).__name__}: {exc}")
                    else:
                        outcome = _WorkerOutcome(job, "verified")
                self._outcomes.put(outcome)
            finally:
                with self._job_condition:
                    if self._running_job is job:
                        self._running_job = None
                        self._job_condition.notify_all()

    def _handle_outcome(self, outcome: _WorkerOutcome) -> PCMAuthorizationResult | None:
        job = outcome.job
        if self._closed or job.generation != self._generation or job is not self._active_job:
            self._stale_result_count += 1
            return None  # late/cancelled result never reaches commit
        self._active_job = None
        if outcome.kind == "verified":
            try:
                permit = self._authorizer.commit_epoch_verification(job.ticket)
            except PCMGrantError as exc:
                return self._finish(PCMAuthorizationResult(
                    "denied", job.generation, job.request_id, exc.code, str(exc)))
            except BaseException as exc:
                return self._finish(PCMAuthorizationResult(
                    "failed", job.generation, job.request_id,
                    "commit_exception", f"{type(exc).__name__}: {exc}"))
            self._owned_permit = (permit, job)
            self._state = "ready"
            return self._finish(PCMAuthorizationResult("ready", job.generation, job.request_id))
        state = "failed" if outcome.kind == "failed" else "denied"
        if outcome.kind == "cancelled":
            state = "cancelled"
        self._state = state
        return self._finish(PCMAuthorizationResult(
            state, job.generation, job.request_id, outcome.code, outcome.message))


__all__ = [
    "CoordinatedEpochPermit", "PCMAuthorizationCoordinator", "PCMCoordinatorThreadError",
    "PCMAuthorizationResult",
]
