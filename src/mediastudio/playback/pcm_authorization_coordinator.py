"""Single-worker Qt-side coordinator for two-phase PCM epoch admission.

This module is deliberately not wired to PCMPlaybackController, the Feeder,
TimelineHost, or the production UI yet.  It only turns the synchronous
authorizer's ticket API into a strictly serial background-verify → main-thread
commit flow.

Thread rules:
* All public mutating methods, ``poll()`` and ``take_permit()`` run on the
  object's Qt thread (normally the GUI thread).
* Exactly one worker thread calls ``verify_epoch_verification``.  It never
  commits tickets or touches coordinator-owned permits.
* A GUI request generation decides whether a returned result is still the
  current request.  It does not make a Ticket valid: only the Authorizer's
  ``commit_epoch_verification`` can consume the Ticket and issue a Permit.
"""
from __future__ import annotations

from dataclasses import dataclass
import queue
import threading
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from mediastudio.engines.mlt.pcm_authorization import (
    EpochPermit, EpochVerificationTicket, PCMGrantError, ProductionPCMAuthorizer,
    ProductionPCMGrant,
)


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


class PCMAuthorizationCoordinator(QObject):
    """One serial verifier; current generation only may commit on the Qt thread."""

    resultReady = Signal(object)

    def __init__(self, authorizer: ProductionPCMAuthorizer, *, parent: QObject | None = None,
                 poll_interval_ms: int = 10) -> None:
        super().__init__(parent)
        self._authorizer = authorizer
        self._generation = 0
        self._state = "idle"
        self._grant: ProductionPCMGrant | None = None
        self._project_revision: Any = None
        self._active_job: _VerificationJob | None = None
        self._owned_permit: tuple[EpochPermit, _VerificationJob] | None = None
        self._last_result: PCMAuthorizationResult | None = None
        self._release_errors: list[str] = []
        self._stale_result_count = 0
        self._closed = False
        self._jobs: queue.Queue[_VerificationJob | None] = queue.Queue()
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
    def last_result(self) -> PCMAuthorizationResult | None: return self._last_result
    @property
    def stale_result_count(self) -> int: return self._stale_result_count
    @property
    def worker_alive(self) -> bool: return self._worker.is_alive()

    # -- Qt/main-thread commands -------------------------------------------
    def set_context(self, grant: ProductionPCMGrant | None, *, project_revision: Any) -> int:
        """Bind a new immutable project/grant context; invalidates old requests.

        Grant revocation is intentionally *not* performed here: the Grant
        lifecycle belongs to the authorizer/owner, not to the GUI generation.
        """
        self._ensure_open()
        self._advance_generation("project_switched")
        self._grant = grant
        self._project_revision = project_revision
        self._state = "idle"
        self._last_result = None
        return self._generation

    def request_epoch(self, *, request_id: Any = None, ttl_seconds: float | None = None) -> int:
        """Supersede any prior request and queue one background verification.

        Preparing the Ticket is a short lock operation.  No permit exists yet.
        """
        self._ensure_open()
        if self._grant is None:
            raise PCMGrantError("no_authorization_context", "set_context() has no active grant")
        generation = self._advance_generation("superseded")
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
        self._jobs.put(job)
        return generation

    def invalidate(self, reason: str = "cancelled") -> int:
        """Invalidate the current request immediately, without waiting for hash work."""
        if self._closed:
            return self._generation
        old_job = self._active_job
        self._advance_generation(reason)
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
        if self._closed:
            return
        old_job = self._active_job
        self._advance_generation("closed")
        self._closed = True
        self._state = "closed"
        if self._timer is not None:
            self._timer.stop()
        # The sentinel stops the worker after its current uninterruptible job.
        self._jobs.put(None)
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

    def _finish(self, result: PCMAuthorizationResult) -> PCMAuthorizationResult:
        self._last_result = result
        self.resultReady.emit(result)
        return result

    def _worker_loop(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            if job.cancelled.is_set():
                self._outcomes.put(_WorkerOutcome(job, "cancelled", "verification_cancelled",
                                                  "cancelled before verification started"))
                continue
            try:
                self._authorizer.verify_epoch_verification(
                    job.ticket, is_cancelled=job.cancelled.is_set)
            except PCMGrantError as exc:
                kind = "cancelled" if exc.code == "verification_cancelled" else "denied"
                self._outcomes.put(_WorkerOutcome(job, kind, exc.code, str(exc)))
            except BaseException as exc:
                self._outcomes.put(_WorkerOutcome(
                    job, "failed", "verification_exception", f"{type(exc).__name__}: {exc}"))
            else:
                self._outcomes.put(_WorkerOutcome(job, "verified"))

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
    "CoordinatedEpochPermit", "PCMAuthorizationCoordinator",
    "PCMAuthorizationResult",
]
