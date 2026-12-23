"""Stage C: pure controlled-double tests for PCMPendingPlaybackBridge."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
from types import SimpleNamespace

import pytest

from mediastudio.playback.pcm_authorization_coordinator import PCMAuthorizationResult
from mediastudio.playback.pcm_pending_bridge import (
    BridgeEvent, HandoffOutcome, HandoffResult, PCMPendingPlaybackBridge, PCMBridgeError,
    PCMBridgeThreadError,
)


@dataclass(frozen=True)
class _Permit:
    permit_id: str
    grant_id: str


@dataclass(frozen=True)
class _Taken:
    permit: _Permit
    request_generation: int
    request_id: int
    grant_id: str
    project_revision: int


class _Coordinator:
    """Controllable coordinator double: no threads, no Authorizer."""

    def __init__(self, grant_id: str = "grant-1", project_revision: int = 1):
        self.grant_id = grant_id
        self.project_revision = project_revision
        self.generation = 0
        self.state = "idle"
        self._current = None
        self._outcomes = deque()
        self._owned = None
        self._permit_seq = 0
        self.requests = []
        self.invalidations = []
        self.take_calls = 0
        self.poll_calls = 0
        self.close_calls = 0

    def set_context(self, grant, *, project_revision):
        self.generation += 1
        self._owned = None
        self._current = None
        self.grant_id = None if grant is None else getattr(grant, "grant_id", str(grant))
        self.project_revision = project_revision
        self.state = "idle"
        return self.generation

    def request_epoch(self, *, request_id=None, ttl_seconds=None):
        self.generation += 1
        self._owned = None
        self._current = {"generation": self.generation, "request_id": request_id}
        self.requests.append(dict(self._current))
        self.state = "verifying"
        return self.generation

    def complete(self, state="ready", code=None, message=None, *, generation=None):
        self._outcomes.append((self.generation if generation is None else generation,
                               state, code, message))

    def complete_ready(self, *, generation=None):
        self.complete("ready", generation=generation)

    def poll(self):
        self.poll_calls += 1
        out = []
        while self._outcomes:
            generation, state, code, message = self._outcomes.popleft()
            current = self._current
            if current is None or generation != self.generation or generation != current["generation"]:
                continue
            if state == "ready":
                self._permit_seq += 1
                permit = _Permit(f"permit-{self._permit_seq}", self.grant_id)
                self._owned = _Taken(permit, generation, current["request_id"],
                                     self.grant_id, self.project_revision)
                self.state = "ready"
                out.append(PCMAuthorizationResult("ready", generation, current["request_id"]))
            else:
                self.state = state
                out.append(PCMAuthorizationResult(state, generation, current["request_id"], code, message))
        return out

    def take_permit(self):
        self.take_calls += 1
        if self._owned is None:
            return None
        taken, self._owned = self._owned, None
        self.state = "taken"
        return taken

    def invalidate(self, reason="cancelled"):
        self.generation += 1
        self._owned = None
        self._current = None
        self.state = "cancelled"
        self.invalidations.append(reason)
        return self.generation

    def close(self):
        self.close_calls += 1
        self.generation += 1
        self._owned = None
        self._current = None
        self.state = "closed"


class _Playback:
    """Controllable playback double implementing the bridge-facing interface."""

    def __init__(self):
        self.block_reason = None
        self._events = deque()
        self.cancel_calls = []
        self.adopt_calls = []
        self.next_outcome = HandoffOutcome.ACCEPTED
        self.return_override = None
        self.adopt_exception = None
        self.auto_ready = False
        self.token_seq = 0
        self.active_permits = {}
        self.released_before_controller = []
        self.begin_close_calls = []
        self.begin_close_state_override = None
        self.poll_calls = 0

    def handoff_block_reason(self):
        return self.block_reason

    def cancel(self, reason="cancel"):
        self.cancel_calls.append(reason)
        return len(self.cancel_calls)

    def adopt_epoch_permit(self, permit, **kwargs):
        self.adopt_calls.append({"permit": permit, **kwargs})
        if self.adopt_exception is not None:
            raise self.adopt_exception
        if self.return_override is not None:
            return self.return_override
        if self.next_outcome == HandoffOutcome.ACCEPTED:
            self.token_seq += 1
            token = self.token_seq
            self.active_permits[token] = permit.permit_id
            if self.auto_ready:
                self.push("ready", token=token)
            return HandoffResult(HandoffOutcome.ACCEPTED, token=token, permit_id=permit.permit_id)
        if self.next_outcome == HandoffOutcome.REJECTED_BEFORE_CONTROLLER:
            self.released_before_controller.append(permit.permit_id)
            return HandoffResult(self.next_outcome, permit_id=permit.permit_id, code="playback_rejected")
        self.block_reason = "ownership_uncertain"
        return HandoffResult(HandoffOutcome.OWNERSHIP_UNCERTAIN, permit_id=permit.permit_id,
                             code="controller_state_unknown")

    def push(self, kind, *, token=None, **extra):
        self._events.append({"kind": kind, "token": token, **extra})

    def poll(self):
        self.poll_calls += 1
        events = list(self._events)
        self._events.clear()
        return events

    def begin_close(self, timeout_s=20.0):
        self.begin_close_calls.append(timeout_s)
        if self.block_reason is None:
            self.block_reason = "closed"
        if self.begin_close_state_override is not None:
            state = self.begin_close_state_override
        else:
            state = "closing" if self.active_permits else "closed"
        return {"state": state}


def _setup():
    coordinator = _Coordinator()
    playback = _Playback()
    releases = []

    def release(permit, *, reason):
        releases.append((permit.permit_id, reason))

    bridge = PCMPendingPlaybackBridge(coordinator, playback, release_unstarted_permit=release)
    return bridge, coordinator, playback, releases


def _kinds(events):
    return [event.kind for event in events]


def _accept_current(bridge, coordinator, playback, frame=0):
    coordinator.complete_ready()
    events = bridge.poll()
    token = bridge.snapshot()["controller_token"]
    return events, token


def test_pending_and_authorization_ready_do_not_imply_audio_ready():
    bridge, coordinator, playback, releases = _setup()
    command = bridge.request_play(10, project_revision=1)
    assert command.state == "audio_pending"
    assert bridge.state == "auth_pending" and bridge.snapshot()["controller_token"] is None
    assert _kinds(bridge.poll()) == ["authorization_pending"]
    assert coordinator.take_calls == 0 and playback.adopt_calls == []

    coordinator.complete_ready()
    events = bridge.poll()
    assert "audio_starting" in _kinds(events) and "audio_ready" not in _kinds(events)
    assert bridge.state == "controller_accepted"
    assert len(playback.adopt_calls) == 1
    call = playback.adopt_calls[0]
    assert call["frame"] == 10 and call["request_generation"] == command.intent_generation
    assert call["request_id"] == command.request_id and call["project_revision"] == 1
    assert len(playback.active_permits) == 1 and releases == []
    assert coordinator.take_calls == 1 and coordinator._owned is None

    token = bridge.snapshot()["controller_token"]
    playback.push("ready", token=token)
    ready_events = bridge.poll()
    assert _kinds(ready_events) == ["audio_ready"]
    assert ready_events[0].token == token and ready_events[0].intent_generation == command.intent_generation
    assert bridge.state == "audio_ready"
    assert "audio_ready" not in _kinds(bridge.poll())
    assert releases == [] and len(playback.active_permits) == 1


def test_bridge_rejects_off_thread_calls_before_any_state_or_callback_change():
    bridge, coordinator, playback, releases = _setup()
    bridge.request_play(0, project_revision=1)
    before_bridge = bridge.snapshot()
    before_coordinator = (coordinator.generation, list(coordinator.requests),
                          list(coordinator.invalidations), coordinator.take_calls,
                          coordinator.poll_calls, coordinator.close_calls, coordinator.state)
    before_playback = (list(playback.cancel_calls), list(playback.adopt_calls),
                       list(playback.begin_close_calls), playback.poll_calls, playback.block_reason)
    errors = {}

    def off_thread():
        calls = {
            "set_context": lambda: bridge.set_context(SimpleNamespace(grant_id="g-other"), project_revision=2),
            "request_play": lambda: bridge.request_play(1, project_revision=1),
            "request_seek": lambda: bridge.request_seek(1, project_revision=1),
            "pause": lambda: bridge.pause("wrong-thread"),
            "close": lambda: bridge.close(),
            "poll": lambda: bridge.poll(),
        }
        for name, call in calls.items():
            try:
                call()
            except BaseException as exc:
                errors[name] = exc
            else:
                errors[name] = None

    thread = threading.Thread(target=off_thread); thread.start(); thread.join(5)
    assert not thread.is_alive()
    assert set(errors) == {"set_context", "request_play", "request_seek", "pause", "close", "poll"}
    assert all(isinstance(exc, PCMBridgeThreadError) for exc in errors.values())
    assert all(exc.code == "bridge_wrong_thread" for exc in errors.values())
    assert bridge.snapshot() == before_bridge
    assert (coordinator.generation, coordinator.requests, coordinator.invalidations,
            coordinator.take_calls, coordinator.poll_calls, coordinator.close_calls,
            coordinator.state) == before_coordinator
    assert coordinator.requests == before_coordinator[1]
    assert (playback.cancel_calls, playback.adopt_calls, playback.begin_close_calls,
            playback.poll_calls, playback.block_reason) == before_playback
    assert releases == []
    # The bridge is still usable on its owner thread.
    coordinator.complete_ready()
    accepted_events = bridge.poll()
    assert bridge.state == "controller_accepted" and "audio_starting" in _kinds(accepted_events)


def test_closed_event_alone_invalidates_pending_authorization_before_coordinator_poll():
    bridge, coordinator, playback, releases = _setup()
    bridge.request_play(0, project_revision=1)
    coordinator.complete_ready()
    playback.push("closed", token=None)
    assert playback.handoff_block_reason() is None  # must not rely on the separate block query
    events = bridge.poll()
    kinds = _kinds(events)
    assert "closed" in kinds and "authorization_invalidated" in kinds
    assert kinds.index("closed") < kinds.index("authorization_invalidated")
    assert bridge.state == "blocked"
    assert "playback_closed" in coordinator.invalidations
    assert coordinator.take_calls == 0 and coordinator._owned is None
    assert playback.adopt_calls == [] and releases == []
    assert "audio_starting" not in kinds and "audio_ready" not in kinds


def test_ready_but_cleanup_failed_already_queued_is_consumed_before_coordinator_poll():
    bridge, coordinator, playback, releases = _setup()
    first = bridge.request_play(0, project_revision=1)
    _accept_current(bridge, coordinator, playback, 0)
    old_token = bridge.snapshot()["controller_token"]
    playback.auto_ready = True
    # A new Play/Seek owns a new authorization, but old cleanup_failed is already
    # waiting in the playback inbox and old active permit must not be released.
    playback.push("cleanup_failed", token=old_token, message="old residue not cleaned")
    playback.block_reason = "cleanup_failed"
    second = bridge.request_seek(30, project_revision=1)
    coordinator.complete_ready()
    take_calls_before = coordinator.take_calls
    adoptions_before = len(playback.adopt_calls)
    events = bridge.poll()
    kinds = _kinds(events)
    assert "cleanup_failed" in kinds
    assert kinds.index("cleanup_failed") < kinds.index("authorization_invalidated")
    assert "audio_ready" not in kinds
    assert bridge.state == "blocked"
    assert coordinator.take_calls == take_calls_before  # no new permit was taken
    assert len(playback.adopt_calls) == adoptions_before  # no new handoff
    assert second.intent_generation != first.intent_generation
    assert releases == []
    assert playback.active_permits == {old_token: "permit-1"}
    assert coordinator._owned is None
    assert "playback_cleanup_failed" in coordinator.invalidations


@pytest.mark.parametrize("result_state,event_kind", [
    ("denied", "authorization_denied"),
    ("failed", "authorization_failed"),
    ("cancelled", "authorization_cancelled"),
])
def test_authorization_rejection_results_never_take_or_handoff(result_state, event_kind):
    bridge, coordinator, playback, releases = _setup()
    bridge.request_play(0, project_revision=1)
    coordinator.complete(result_state, code="authorization_rejected", message="no")
    events = bridge.poll()
    assert bridge.state == result_state
    assert event_kind in _kinds(events)
    assert "audio_starting" not in _kinds(events) and "audio_ready" not in _kinds(events)
    assert coordinator.take_calls == 0 and coordinator._owned is None
    assert playback.adopt_calls == [] and releases == []


def test_revision_changed_after_ready_is_rejected_before_controller():
    bridge, coordinator, playback, releases = _setup()
    bridge.request_play(0, project_revision=1)
    coordinator.complete_ready()
    coordinator.project_revision = 2  # the captured request revision is now stale
    events = bridge.poll()
    assert bridge.state == "handoff_rejected"
    assert "handoff_rejected" in _kinds(events)
    assert playback.adopt_calls == []
    assert releases == [("permit-1", "handoff_validation_failed")]
    assert coordinator.take_calls == 1


def test_completed_audio_does_not_let_bridge_release_started_permit():
    bridge, coordinator, playback, releases = _setup()
    playback.auto_ready = True
    bridge.request_play(0, project_revision=1)
    _accept_current(bridge, coordinator, playback, 0)
    token = bridge.snapshot()["controller_token"]
    playback.push("completed", token=token)
    events = bridge.poll()
    assert bridge.state == "completed" and "audio_completed" in _kinds(events)
    assert releases == [] and token in playback.active_permits
    # Only a confirmed ProductionPCMPlayback cleanup path may release it; the
    # Bridge does not infer release from completed/ready/terminal events.
    assert coordinator.take_calls == 1


def test_many_seeks_while_iterating_only_accept_latest_ready():
    bridge, coordinator, playback, releases = _setup()
    first = bridge.request_play(0, project_revision=1)
    coordinator.complete_ready()  # first result is ready but never polled
    latest = first
    for frame in range(1, 30):
        command = bridge.request_seek(frame, project_revision=1)
        latest = command
        coordinator.complete_ready()  # stale results pile up behind the bridge
    events = bridge.poll()
    assert bridge.state == "controller_accepted"
    assert len(playback.adopt_calls) == 1
    assert playback.adopt_calls[0]["frame"] == 29
    assert playback.adopt_calls[0]["request_generation"] == latest.intent_generation
    assert latest.intent_generation > first.intent_generation
    assert "audio_ready" not in _kinds(events)
    assert releases == [] and len(playback.active_permits) == 1


def test_cleanup_failed_after_handoff_blocks_new_auth_before_coordinator_poll():
    bridge, coordinator, playback, releases = _setup()
    bridge.request_play(0, project_revision=1)
    _accept_current(bridge, coordinator, playback, 0)
    token = bridge.snapshot()["controller_token"]
    playback.push("cleanup_failed", token=token, message="failed to confirm")
    playback.block_reason = "cleanup_failed"
    events = bridge.poll()
    assert "cleanup_failed" in _kinds(events)
    assert bridge.state == "cleanup_failed"
    assert releases == [] and token in playback.active_permits
    # A new request is still invalidated before the authorization can commit.
    command = bridge.request_play(5, project_revision=1)
    coordinator.complete_ready()
    new_events = bridge.poll()
    assert bridge.state == "blocked"
    assert "authorization_invalidated" in _kinds(new_events)
    assert "audio_ready" not in _kinds(new_events)
    assert len(playback.adopt_calls) == 1
    assert releases == []


def test_auth_ready_but_playback_becomes_blocked_before_take_refuses_handoff():
    bridge, coordinator, playback, releases = _setup()
    bridge.request_play(0, project_revision=1)
    original_poll = coordinator.poll

    def poll_then_block():
        results = original_poll()
        if results and results[0].state == "ready":
            playback.block_reason = "cleanup_failed"
        return results

    coordinator.poll = poll_then_block
    coordinator.complete_ready()
    events = bridge.poll()
    assert bridge.state == "blocked"
    assert coordinator.take_calls == 0
    assert playback.adopt_calls == []
    assert "authorization_invalidated" in _kinds(events)
    assert "audio_starting" not in _kinds(events) and "audio_ready" not in _kinds(events)
    assert releases == [] and coordinator._owned is None


def test_take_validation_mismatch_releases_unstarted_permit_once():
    bridge, coordinator, playback, releases = _setup()
    command = bridge.request_play(0, project_revision=1)
    coordinator.complete_ready()
    coordinator.grant_id = "different-grant"  # stale/wrong context at take
    events = bridge.poll()
    assert bridge.state == "handoff_rejected"
    assert "handoff_rejected" in _kinds(events)
    assert playback.adopt_calls == []
    assert releases == [("permit-1", "handoff_validation_failed")]
    assert coordinator.take_calls == 1
    assert len(playback.active_permits) == 0
    assert command.intent_generation == bridge.intent_generation


def test_rejected_before_controller_is_not_double_released_by_bridge():
    bridge, coordinator, playback, releases = _setup()
    playback.next_outcome = HandoffOutcome.REJECTED_BEFORE_CONTROLLER
    bridge.request_play(5, project_revision=1)
    coordinator.complete_ready()
    events = bridge.poll()
    assert bridge.state == "handoff_rejected"
    assert "handoff_rejected" in _kinds(events)
    assert len(playback.adopt_calls) == 1 and playback.active_permits == {}
    assert len(playback.released_before_controller) == 1
    assert releases == []  # Playback is the owner of release at this point


@pytest.mark.parametrize("mode", ["uncertain", "exception", "unknown", "accepted_without_token"])
def test_uncertain_handoff_keeps_permit_and_blocks_later_handoff(mode):
    bridge, coordinator, playback, releases = _setup()
    if mode == "uncertain":
        playback.next_outcome = HandoffOutcome.OWNERSHIP_UNCERTAIN
    elif mode == "exception":
        playback.adopt_exception = RuntimeError("controller crashed ambiguously")
    elif mode == "unknown":
        playback.return_override = SimpleNamespace(outcome="UNKNOWN_STATE", permit_id="permit-1")
    else:
        playback.return_override = HandoffResult(HandoffOutcome.ACCEPTED, token=None, permit_id="permit-1")
    bridge.request_play(0, project_revision=1)
    coordinator.complete_ready()
    events = bridge.poll()
    assert bridge.state == "ownership_uncertain" and bridge.ownership_uncertain
    assert "ownership_uncertain" in _kinds(events)
    assert releases == []
    assert bridge.snapshot()["controller_token"] is None
    assert bridge.snapshot()["permit_id"] == "permit-1"
    # No new handoff may occur while ownership is uncertain.
    bridge.request_play(1, project_revision=1)
    coordinator.complete_ready()
    events2 = bridge.poll()
    assert bridge.state == "blocked" and "authorization_invalidated" in _kinds(events2)
    assert len(playback.adopt_calls) == 1 and releases == []


def test_pause_pending_discards_verified_result_and_releases_nothing():
    bridge, coordinator, playback, releases = _setup()
    bridge.request_play(0, project_revision=1)
    coordinator.complete_ready()  # result becomes available behind the bridge
    generation = bridge.pause("pause")
    assert generation == coordinator.generation and bridge.state == "cancelled"
    events = bridge.poll()
    assert "cancelled" in _kinds(events)
    assert "audio_ready" not in _kinds(events) and "audio_starting" not in _kinds(events)
    assert playback.adopt_calls == [] and coordinator.take_calls == 0
    assert releases == [] and "pause" in playback.cancel_calls


def test_pause_after_audio_ready_cancels_token_but_does_not_release_permit():
    bridge, coordinator, playback, releases = _setup()
    playback.auto_ready = True
    bridge.request_play(0, project_revision=1)
    events, token = _accept_current(bridge, coordinator, playback, 0)
    assert "audio_ready" in _kinds(events)
    assert len(playback.active_permits) == 1
    bridge.pause("pause")
    assert "pause" in playback.cancel_calls
    assert releases == [] and len(playback.active_permits) == 1
    playback.push("ready", token=token)  # late ready for the cancelled token
    late = bridge.poll()
    assert "audio_ready" not in _kinds(late)
    assert "pause" in coordinator.invalidations


def test_seek_while_pending_only_accepts_latest_request_and_old_ready_is_stale():
    bridge, coordinator, playback, releases = _setup()
    first = bridge.request_play(0, project_revision=1)
    coordinator.complete_ready()  # old result queued before supersession
    second = bridge.request_seek(30, project_revision=1)
    coordinator.complete_ready()
    events = bridge.poll()
    assert bridge.state == "controller_accepted" and len(playback.adopt_calls) == 1
    call = playback.adopt_calls[0]
    assert call["frame"] == 30 and call["request_generation"] == second.intent_generation
    assert second.intent_generation > first.intent_generation
    assert "seek" in playback.cancel_calls
    assert releases == [] and len(playback.active_permits) == 1


def test_seek_after_audio_ready_cancels_old_token_but_keeps_old_permit_until_cleanup():
    bridge, coordinator, playback, releases = _setup()
    playback.auto_ready = True
    bridge.request_play(0, project_revision=1)
    first_events, old_token = _accept_current(bridge, coordinator, playback, 0)
    assert "audio_ready" in _kinds(first_events)
    bridge.request_seek(45, project_revision=1)
    assert playback.cancel_calls[-1] == "seek"
    coordinator.complete_ready()
    second_events = bridge.poll()
    new_token = bridge.snapshot()["controller_token"]
    assert new_token != old_token and bridge.state == "audio_ready"
    assert [event.kind for event in second_events if event.kind == "audio_ready"] == ["audio_ready"]
    assert playback.adopt_calls[-1]["frame"] == 45
    assert old_token in playback.active_permits and new_token in playback.active_permits
    playback.push("ready", token=old_token)  # late old worker ready
    late = bridge.poll()
    assert "audio_ready" not in _kinds(late)
    assert releases == []


def test_close_pending_invalidates_auth_then_uses_nonblocking_playback_close():
    bridge, coordinator, playback, releases = _setup()
    bridge.request_play(0, project_revision=1)
    coordinator.complete_ready()
    snapshot = bridge.close(timeout_s=3.5)
    assert snapshot["closed"] and bridge.state == "closed"
    assert coordinator.close_calls == 1 and playback.begin_close_calls == [3.5]
    events = bridge.poll()
    assert "cancelled" in _kinds(events)
    assert playback.adopt_calls == [] and coordinator.take_calls == 0
    assert releases == [] and playback.active_permits == {}
    with pytest.raises(PCMBridgeError) as raised:
        bridge.request_play(1, project_revision=1)
    assert raised.value.code == "bridge_closed"


def test_close_after_audio_ready_is_nonblocking_and_never_releases_permit_or_ready():
    bridge, coordinator, playback, releases = _setup()
    playback.auto_ready = True
    bridge.request_play(0, project_revision=1)
    _accept_current(bridge, coordinator, playback, 0)
    token = bridge.snapshot()["controller_token"]
    playback.begin_close_state_override = "closing"
    snapshot = bridge.close(timeout_s=4.0)
    assert snapshot["closed"] and bridge.state == "closing"
    assert playback.begin_close_calls == [4.0]
    assert releases == [] and token in playback.active_permits
    playback.push("ready", token=token)
    playback.push("closed", token=token)
    events = bridge.poll()
    assert "audio_ready" not in _kinds(events) and "closed" in _kinds(events)
    assert bridge.state == "closed"
    assert releases == [] and token in playback.active_permits


def test_project_switch_invalidates_old_request_and_uses_new_grant():
    bridge, coordinator, playback, releases = _setup()
    playback.auto_ready = True
    bridge.request_play(0, project_revision=1)
    _accept_current(bridge, coordinator, playback, 0)
    old_token = bridge.snapshot()["controller_token"]
    old_generation = bridge.intent_generation
    generation = bridge.set_context(SimpleNamespace(grant_id="grant-2"), project_revision=2)
    assert generation > old_generation and bridge.state == "idle"
    assert bridge.intent_generation is None
    assert "project_switched" in playback.cancel_calls
    assert releases == [] and old_token in playback.active_permits
    command = bridge.request_play(10, project_revision=2)
    coordinator.complete_ready()
    bridge.poll()
    assert playback.adopt_calls[-1]["project_revision"] == 2
    assert playback.adopt_calls[-1]["request_generation"] == command.intent_generation
    assert bridge.snapshot()["grant_id"] == "grant-2"
    assert releases == [] and old_token in playback.active_permits


def test_close_with_ready_permit_not_yet_taken_lets_coordinator_reclaim_it():
    # Simulate the narrow window where the coordinator has committed a permit
    # but the Bridge has not yet consumed its ready result.
    bridge, coordinator, playback, releases = _setup()
    bridge.request_play(0, project_revision=1)
    coordinator.complete_ready()
    results = coordinator.poll()
    assert results[0].state == "ready" and coordinator._owned is not None
    assert coordinator.take_calls == 0
    bridge.close()
    assert coordinator.close_calls == 1 and coordinator._owned is None
    assert playback.adopt_calls == [] and releases == []
    poll_calls_before = coordinator.poll_calls
    trailing = bridge.poll()
    assert coordinator.poll_calls == poll_calls_before  # closed bridge never polls auth again
    assert "audio_ready" not in _kinds(trailing)
    assert set(_kinds(trailing)) <= {"authorization_pending", "cancelled"}
    assert playback.adopt_calls == [] and releases == []
