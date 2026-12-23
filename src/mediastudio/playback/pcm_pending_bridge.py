"""Stage C: independent main-thread state machine for pending PCM playback.

No Qt, TimelineHost, Controller, Feeder or Worker is imported or modified here.
The bridge talks to a coordinator and a playback object through the small
interfaces described in docs/m2-pcm-authorization-bridge-design.md.  Tests use
controlled doubles for both; later integration binds the real components.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
import threading
from typing import Any, Callable

from mediastudio.engines.mlt.pcm_authorization import PCMGrantError


class PCMBridgeError(RuntimeError):
    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


class PCMBridgeThreadError(PCMBridgeError):
    def __init__(self) -> None:
        super().__init__("bridge_wrong_thread",
                         "PCMPendingPlaybackBridge state must only be touched on its owning thread")


class HandoffOutcome(str, Enum):
    REJECTED_BEFORE_CONTROLLER = "REJECTED_BEFORE_CONTROLLER"
    ACCEPTED = "ACCEPTED"
    OWNERSHIP_UNCERTAIN = "OWNERSHIP_UNCERTAIN"


@dataclass(frozen=True)
class HandoffResult:
    """Structured result returned by ProductionPCMPlayback.adopt_epoch_permit()."""
    outcome: HandoffOutcome
    token: int | None = None
    permit_id: str | None = None
    code: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class BridgeCommand:
    state: str
    intent_generation: int
    request_id: int
    frame: int
    project_revision: Any


@dataclass(frozen=True)
class BridgeEvent:
    kind: str
    intent_generation: int | None = None
    request_id: int | None = None
    token: int | None = None
    permit_id: str | None = None
    code: str | None = None
    message: str | None = None


@dataclass
class _Intent:
    generation: int
    request_id: int
    frame: int
    kind: str
    project_revision: Any
    grant_id: str | None
    state: str = "auth_pending"
    controller_token: int | None = None
    permit_id: str | None = None
    handoff_outcome: HandoffOutcome | None = None
    block_reason: str | None = None


class PCMPendingPlaybackBridge:
    """Pure main-thread coordinator → playback handoff state machine.

    State-mutating methods and poll() enforce the constructing Python thread
    and raise PCMBridgeThreadError before touching any dependency.

    Dependency interface expected from ``coordinator``:
      project_revision, grant_id, generation,
      set_context(grant, project_revision), request_epoch(...),
      invalidate(reason), poll() -> results, take_permit(), close().

    Dependency interface expected from ``playback``:
      poll() -> list[dict], cancel(reason), begin_close(timeout_s),
      handoff_block_reason() -> str|None,
      adopt_epoch_permit(permit, *, frame, request_generation, request_id,
                         project_revision) -> HandoffResult.
    """

    def __init__(self, coordinator: Any, playback: Any, *,
                 release_unstarted_permit: Callable[..., Any] | None = None) -> None:
        self._coordinator = coordinator
        self._playback = playback
        self._release_unstarted = release_unstarted_permit
        self._owner_thread_id = threading.get_ident()
        self._closed = False
        self._state = "idle"
        self._current: _Intent | None = None
        self._next_request_id = 0
        self._outbox: deque[BridgeEvent] = deque()
        self._ownership_uncertain = False
        self._playback_closed = False
        self._release_failures = 0
        self._last_block_reason: str | None = None

    # -- read-only inspection ------------------------------------------------
    @property
    def state(self) -> str: return self._state
    @property
    def closed(self) -> bool: return self._closed
    @property
    def ownership_uncertain(self) -> bool: return self._ownership_uncertain
    @property
    def release_failures(self) -> int: return self._release_failures
    @property
    def intent_generation(self) -> int | None:
        return None if self._current is None else self._current.generation

    def snapshot(self) -> dict[str, Any]:
        current = self._current
        return {
            "state": self._state, "closed": self._closed,
            "intent_generation": None if current is None else current.generation,
            "request_id": None if current is None else current.request_id,
            "frame": None if current is None else current.frame,
            "project_revision": None if current is None else current.project_revision,
            "grant_id": None if current is None else current.grant_id,
            "controller_token": None if current is None else current.controller_token,
            "permit_id": None if current is None else current.permit_id,
            "handoff_outcome": None if current is None or current.handoff_outcome is None
                               else current.handoff_outcome.value,
            "ownership_uncertain": self._ownership_uncertain,
            "release_failures": self._release_failures,
            "queued_events": len(self._outbox),
        }

    # -- host commands (main thread only; no Qt signal/thread code here) -----
    def set_context(self, grant: Any, *, project_revision: Any) -> int:
        self._assert_owner_thread()
        self._assert_open()
        self._cancel_previous("project_switched")
        generation = self._coordinator.set_context(grant, project_revision=project_revision)
        self._current = None
        self._state = "idle"
        return generation

    def request_play(self, frame: int, *, project_revision: Any) -> BridgeCommand:
        return self._begin_request("play", frame, project_revision)

    def request_seek(self, frame: int, *, project_revision: Any) -> BridgeCommand:
        return self._begin_request("seek", frame, project_revision)

    def pause(self, reason: str = "pause") -> int:
        self._assert_owner_thread()
        if self._closed:
            return self._coordinator.generation
        old = self._current
        generation = self._coordinator.invalidate(reason)
        self._playback.cancel(reason)
        if old is not None:
            old.state = "cancelled"
            self._emit(BridgeEvent("cancelled", old.generation, old.request_id,
                                   token=old.controller_token, permit_id=old.permit_id,
                                   code=reason))
        self._state = "cancelled"
        return generation

    def close(self, timeout_s: float = 20.0) -> dict[str, Any]:
        self._assert_owner_thread()
        if self._closed:
            return self.snapshot()
        old = self._current
        if old is not None and old.state == "auth_pending":
            old.state = "cancelled"
            self._emit(BridgeEvent("cancelled", old.generation, old.request_id, code="closed"))
        try:
            self._coordinator.close()
        finally:
            playback_status = self._playback.begin_close(timeout_s=timeout_s)
        self._closed = True
        self._state = "closed" if playback_status.get("state") == "closed" else "closing"
        return self.snapshot()

    # -- single main-thread driver ------------------------------------------
    def poll(self) -> list[BridgeEvent]:
        """First consume old Playback events, then maybe commit/handoff auth."""
        self._assert_owner_thread()
        events = self._drain_outbox()
        playback_events = self._process_playback_events(self._playback.poll())
        events.extend(playback_events)
        if self._closed:
            events.extend(self._drain_outbox())
            return events
        # If playback just revealed an old cleanup failure/close, invalidate the
        # pending authorization BEFORE coordinator.poll() can commit it.
        if self._invalidate_pending_if_playback_blocked():
            events.extend(self._drain_outbox())
        results = self._coordinator.poll()
        accepted = False
        for result in results:
            ok, did_accept = self._handle_auth_result(result)
            accepted = accepted or did_accept
            events.extend(ok)
        if accepted:
            # Optional same-tick drain of events produced after the new token
            # was accepted.  A ready event is mapped only for that token.
            events.extend(self._process_playback_events(self._playback.poll()))
        events.extend(self._drain_outbox())
        return events

    # -- command helpers -----------------------------------------------------
    def _assert_open(self) -> None:
        if self._closed:
            raise PCMBridgeError("bridge_closed", "PCM pending-playback bridge is closed")

    def _assert_owner_thread(self) -> None:
        if threading.get_ident() != self._owner_thread_id:
            raise PCMBridgeThreadError()

    def _begin_request(self, kind: str, frame: int, project_revision: Any) -> BridgeCommand:
        self._assert_owner_thread()
        self._assert_open()
        if not isinstance(frame, int) or isinstance(frame, bool) or frame < 0:
            raise PCMBridgeError("invalid_frame", "PCM playback requires a non-negative integer frame")
        if project_revision != self._coordinator.project_revision:
            raise PCMBridgeError("project_revision_mismatch",
                                 "request revision does not match the coordinator context")
        grant_id = self._coordinator.grant_id
        if grant_id is None:
            raise PCMBridgeError("no_authorization_context", "coordinator has no active grant context")
        self._cancel_previous("seek" if kind == "seek" else "superseded")
        self._next_request_id += 1
        request_id = self._next_request_id
        try:
            generation = self._coordinator.request_epoch(request_id=request_id)
        except PCMGrantError as exc:
            self._state = "denied"
            self._emit(BridgeEvent("authorization_denied", self._coordinator.generation,
                                   request_id, code=exc.code, message=str(exc)))
            raise
        current = _Intent(generation=generation, request_id=request_id, frame=frame, kind=kind,
                          project_revision=project_revision, grant_id=grant_id)
        self._current = current
        self._state = "auth_pending"
        self._emit(BridgeEvent("authorization_pending", generation, request_id))
        return BridgeCommand("audio_pending", generation, request_id, frame, project_revision)

    def _cancel_previous(self, reason: str) -> None:
        old = self._current
        self._playback.cancel(reason)
        if old is not None and old.state not in ("cancelled",):
            old.state = "cancelled"
            self._emit(BridgeEvent("cancelled", old.generation, old.request_id,
                                   token=old.controller_token, permit_id=old.permit_id,
                                   code=reason))

    def _emit(self, event: BridgeEvent) -> None:
        self._outbox.append(event)

    def _drain_outbox(self) -> list[BridgeEvent]:
        events = list(self._outbox)
        self._outbox.clear()
        return events

    # -- playback state/block helpers ---------------------------------------
    def _playback_block_reason(self) -> str | None:
        if self._playback_closed:
            return "closed"
        reason = self._playback.handoff_block_reason()
        if reason is not None:
            return str(reason)
        if self._ownership_uncertain:
            return "ownership_uncertain"
        return None

    def _invalidate_pending_if_playback_blocked(self) -> bool:
        current = self._current
        if current is None or current.state != "auth_pending":
            return False
        block = self._playback_block_reason()
        if block is None:
            return False
        new_generation = self._coordinator.invalidate(f"playback_{block}")
        current.state = "blocked"
        current.block_reason = block
        self._last_block_reason = block
        self._state = "blocked"
        self._emit(BridgeEvent("authorization_invalidated", current.generation, current.request_id,
                               code=block,
                               message=f"playback blocked by {block}; request invalidated before coordinator.poll"))
        return True

    def _process_playback_events(self, raw_events: list[dict[str, Any]]) -> list[BridgeEvent]:
        produced: list[BridgeEvent] = []
        current = self._current
        for raw in raw_events:
            if not isinstance(raw, dict):
                continue
            kind = str(raw.get("kind") or "")
            token = raw.get("token")
            code = raw.get("code")
            message = raw.get("message") or raw.get("error")
            if kind == "cleanup_failed":
                if current is not None and current.controller_token is not None and token == current.controller_token:
                    current.state = "cleanup_failed"
                    self._state = "cleanup_failed"
                produced.append(BridgeEvent("cleanup_failed",
                                            None if current is None else current.generation,
                                            None if current is None else current.request_id,
                                            token=token, permit_id=None if current is None else current.permit_id,
                                            code=code or "cleanup_failed", message=message))
                continue
            if kind == "closed":
                self._playback_closed = True
                self._state = "closed"
                produced.append(BridgeEvent("closed", None if current is None else current.generation,
                                            None if current is None else current.request_id, token=token,
                                            code=code, message=message))
                continue
            if current is None or current.controller_token is None or token != current.controller_token:
                continue  # old/stale token events never affect the current intent
            if kind == "ready":
                if self._closed:
                    continue  # close can never be followed by a playable ready event
                if current.state in ("controller_accepted", "audio_starting"):
                    current.state = "audio_ready"
                    self._state = "audio_ready"
                    produced.append(BridgeEvent("audio_ready", current.generation, current.request_id,
                                                token=token, permit_id=current.permit_id))
            elif kind == "failed":
                current.state = "audio_failed"
                self._state = "audio_failed"
                produced.append(BridgeEvent("audio_failed", current.generation, current.request_id,
                                            token=token, permit_id=current.permit_id,
                                            code=code, message=message))
            elif kind == "completed":
                current.state = "completed"
                self._state = "completed"
                produced.append(BridgeEvent("audio_completed", current.generation, current.request_id,
                                            token=token, permit_id=current.permit_id))
            elif kind == "cancelled":
                current.state = "cancelled"
                self._state = "cancelled"
                produced.append(BridgeEvent("audio_cancelled", current.generation, current.request_id,
                                            token=token, permit_id=current.permit_id, code=code))
            elif kind == "close_timeout":
                self._state = "close_timeout"
                produced.append(BridgeEvent("close_timeout", current.generation, current.request_id,
                                            token=token, permit_id=current.permit_id,
                                            code=code or "close_timeout", message=message))
        return produced

    # -- authorization result handling --------------------------------------
    def _handle_auth_result(self, result: Any) -> tuple[list[BridgeEvent], bool]:
        produced: list[BridgeEvent] = []
        current = self._current
        if current is None or result.request_generation != current.generation:
            return produced, False  # stale/foreign authorization result
        if result.state == "ready":
            return self._take_and_handoff(current)
        if result.state == "denied":
            current.state = "denied"
            self._state = "denied"
            produced.append(BridgeEvent("authorization_denied", current.generation, current.request_id,
                                        code=result.code, message=result.message))
        elif result.state == "failed":
            current.state = "failed"
            self._state = "failed"
            produced.append(BridgeEvent("authorization_failed", current.generation, current.request_id,
                                        code=result.code, message=result.message))
        elif result.state == "cancelled":
            current.state = "cancelled"
            self._state = "cancelled"
            produced.append(BridgeEvent("authorization_cancelled", current.generation, current.request_id,
                                        code=result.code, message=result.message))
        return produced, False

    def _release_unstarted_checked(self, permit: Any, reason: str) -> bool:
        if self._release_unstarted is None:
            self._release_failures += 1
            return False
        try:
            self._release_unstarted(permit, reason=reason)
            return True
        except Exception:
            self._release_failures += 1
            return False

    def _take_and_handoff(self, current: _Intent) -> tuple[list[BridgeEvent], bool]:
        produced: list[BridgeEvent] = []
        if self._closed or current.state != "auth_pending":
            return produced, False
        block = self._playback_block_reason()
        if block is not None:
            # playback became non-accepting after coordinator.poll committed;
            # invalidating the coordinator releases its unclaimed permit.
            self._coordinator.invalidate(f"playback_{block}")
            current.state = "blocked"
            current.block_reason = block
            self._last_block_reason = block
            self._state = "blocked"
            produced.append(BridgeEvent("authorization_invalidated", current.generation,
                                        current.request_id, code=block,
                                        message="playback is not accepting a handoff"))
            return produced, False
        taken = self._coordinator.take_permit()
        if taken is None:
            current.state = "failed"
            self._state = "failed"
            produced.append(BridgeEvent("authorization_failed", current.generation, current.request_id,
                                        code="permit_not_available",
                                        message="coordinator reported ready but take_permit returned None"))
            return produced, False
        permit = taken.permit
        permit_id = getattr(permit, "permit_id", None) or getattr(taken, "permit_id", None)
        if (taken.request_generation != current.generation or taken.request_id != current.request_id
                or taken.project_revision != current.project_revision
                or taken.grant_id != current.grant_id
                or self._coordinator.project_revision != current.project_revision
                or self._coordinator.grant_id != current.grant_id):
            released = self._release_unstarted_checked(permit, "handoff_validation_failed")
            if released:
                current.state = "handoff_rejected"
                self._state = "handoff_rejected"
                produced.append(BridgeEvent("handoff_rejected", current.generation, current.request_id,
                                            permit_id=permit_id, code="handoff_validation_failed"))
            else:
                self._mark_uncertain(current, permit_id, "handoff_validation_release_unconfirmed")
                produced.append(BridgeEvent("ownership_uncertain", current.generation, current.request_id,
                                            permit_id=permit_id, code="handoff_validation_release_unconfirmed"))
            return produced, False
        current.permit_id = permit_id
        try:
            handoff = self._playback.adopt_epoch_permit(
                permit, frame=current.frame, request_generation=current.generation,
                request_id=current.request_id, project_revision=current.project_revision)
        except Exception as exc:
            self._mark_uncertain(current, permit_id, "handoff_exception")
            produced.append(BridgeEvent("ownership_uncertain", current.generation, current.request_id,
                                        permit_id=permit_id, code="handoff_exception", message=str(exc)))
            return produced, False
        outcome = getattr(handoff, "outcome", None)
        if outcome == HandoffOutcome.ACCEPTED and getattr(handoff, "token", None) is not None:
            current.state = "controller_accepted"
            current.controller_token = handoff.token
            current.handoff_outcome = outcome
            current.permit_id = getattr(handoff, "permit_id", None) or permit_id
            self._state = "controller_accepted"
            produced.append(BridgeEvent("audio_starting", current.generation, current.request_id,
                                        token=handoff.token, permit_id=current.permit_id))
            return produced, True
        if outcome == HandoffOutcome.REJECTED_BEFORE_CONTROLLER:
            current.state = "handoff_rejected"
            current.handoff_outcome = outcome
            self._state = "handoff_rejected"
            produced.append(BridgeEvent("handoff_rejected", current.generation, current.request_id,
                                        permit_id=permit_id,
                                        code=getattr(handoff, "code", None),
                                        message=getattr(handoff, "message", None)))
            return produced, False
        # OWNERSHIP_UNCERTAIN, unknown outcome, ACCEPTED without token, or an
        # unexpected object from playback: never release the permit here.
        code = getattr(handoff, "code", None)
        if outcome == HandoffOutcome.ACCEPTED and getattr(handoff, "token", None) is None:
            code = "accepted_without_token"
        elif outcome not in (HandoffOutcome.OWNERSHIP_UNCERTAIN,
                             HandoffOutcome.ACCEPTED, HandoffOutcome.REJECTED_BEFORE_CONTROLLER):
            code = "unknown_handoff_outcome"
        self._mark_uncertain(current, permit_id, code or "ownership_uncertain")
        produced.append(BridgeEvent("ownership_uncertain", current.generation, current.request_id,
                                    permit_id=permit_id, code=code or "ownership_uncertain",
                                    message=getattr(handoff, "message", None)))
        return produced, False

    def _mark_uncertain(self, current: _Intent, permit_id: str | None, code: str) -> None:
        current.state = "ownership_uncertain"
        current.handoff_outcome = HandoffOutcome.OWNERSHIP_UNCERTAIN
        current.permit_id = permit_id
        self._ownership_uncertain = True
        self._state = "ownership_uncertain"


__all__ = [
    "BridgeCommand", "BridgeEvent", "HandoffOutcome", "HandoffResult",
    "PCMPendingPlaybackBridge", "PCMBridgeError", "PCMBridgeThreadError",
]
