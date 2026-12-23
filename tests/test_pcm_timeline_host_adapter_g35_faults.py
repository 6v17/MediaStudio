"""G3.5: TimelineHost with the real PCMHostAdapter and fault-injected resources."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import time

from mediastudio.playback.pcm_host_adapter import PCMHostAdapter
from mediastudio.playback.pcm_pending_bridge import BridgeEvent
from mediastudio.ui.timeline_window import TimelineHost

from test_pcm_host_adapter import (
    _FakeAuthorizer, _FakePipelineFactory, _FakeSnapshot, _wait_call,
)
from test_pcm_timeline_host_adapter_context import _DummySession


BASE = Path(__file__).resolve().parents[1] / "samples" / "phase12"


class _OwnershipAuthorizer(_FakeAuthorizer):
    """Controllable real-adapter dependency that keeps a Grant/lease open until
    the test explicitly confirms real cleanup."""

    def __init__(self):
        super().__init__()
        self.ownership = {}

    def allowed(self, call=None, *, digest=None):
        decision = super().allowed(call, digest=digest)
        self.ownership[decision.grant.grant_id] = {
            "lifecycle": "OPEN", "active": 1, "lock_count": 1,
        }
        return decision

    def revoke(self, grant, *, reason="revoked_by_owner"):
        self.revoke_attempts += 1
        state = self.ownership[grant.grant_id]
        if state["lifecycle"] != "CLOSED":
            state["lifecycle"] = "REVOKING"
        self.revoked.append((grant, reason))
        return self.snapshot(grant)

    def snapshot(self, grant):
        state = self.ownership[grant.grant_id]
        return _FakeSnapshot(
            grant.project_digest, active_epochs=state["active"],
            lifecycle=state["lifecycle"], lock_count=state["lock_count"],
        )

    def cleanup_confirmed(self, grant):
        state = self.ownership[grant.grant_id]
        state.update({"lifecycle": "CLOSED", "active": 0, "lock_count": 0})


def _pump_until(qapp, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("Qt event pump timeout")


def _make_rig(phase12_project):
    authorizer = _OwnershipAuthorizer()
    factory = _FakePipelineFactory()
    adapter = PCMHostAdapter(authorizer, pipeline_factory=factory)
    host = TimelineHost(
        deepcopy(phase12_project), base_dir=BASE, preview_pipeline="legacy",
        preview_width=160, render_preview=False, pcm_host_adapter=adapter,
    )
    host._session = _DummySession()
    host._render_payload = lambda frame: None
    return host, adapter, authorizer, factory


def _prepare_initial(qapp, authorizer, factory):
    call = _wait_call(authorizer, 0)
    decision = authorizer.allowed(call)
    call.complete(decision)
    _pump_until(qapp, lambda: len(factory.pipelines) == 1)
    return factory.pipelines[0], decision.grant


def _play_to_ready(qapp, host, factory):
    reply = json.loads(host.playbackCommand('{"action":"play"}'))
    assert reply["ok"] is True and reply["audio_pending"] is True
    pipeline = factory.pipelines[-1]
    bridge_generation = factory._bridge_counter
    pipeline.heavy_in_progress = False
    pipeline.events.append(BridgeEvent("audio_ready", intent_generation=bridge_generation, token=77))
    _pump_until(qapp, lambda: host._playback_state == "playing")
    host._playback_timer.stop()
    return pipeline, bridge_generation


def _commit_named(host, name):
    candidate = deepcopy(host._project)
    candidate.name = name
    assert host._commit_transaction(candidate, [], [], 0) is True
    host._session = _DummySession()
    host._render_payload = lambda frame: None
    return candidate


def _cleanup_all(qapp, host, authorizer, factory):
    for pipeline in factory.pipelines:
        pipeline.closed_settled = True
        if pipeline.grant.grant_id in authorizer.ownership:
            authorizer.cleanup_confirmed(pipeline.grant)
    if not host._pcm_close_requested:
        host.close()
    try:
        _pump_until(qapp, lambda: host._pcm_host_adapter.phase == "closed", timeout=5)
    finally:
        host._playback_timer.stop()


def test_g35_a_b_c_switches_authorize_only_latest_after_old_grant_and_cleanup_close(
        qapp, phase12_project):
    host, adapter, authorizer, factory = _make_rig(phase12_project)
    try:
        pipeline_a, grant_a = _prepare_initial(qapp, authorizer, factory)
        _play_to_ready(qapp, host, factory)
        assert authorizer.snapshot(grant_a).lifecycle == "OPEN"
        _commit_named(host, "G35 B")
        assert host._pcm_adapter_context_generation == 2
        _commit_named(host, "G35 C")
        assert host._pcm_adapter_context_generation == 3
        _pump_until(qapp, lambda: authorizer.snapshot(grant_a).lifecycle == "REVOKING")
        # Host context was invalidated twice, but the old Grant is only REVOKING;
        # no new authorization may start for B or C.
        assert authorizer.snapshot(grant_a).active_epochs == 1
        assert authorizer.snapshot(grant_a).lock_count == 1
        assert len(authorizer.calls) == 1
        assert len(factory.pipelines) == 1
        assert host._playback_state == "paused" and host._pcm_adapter_pending is None
        # Confirm real cleanup only now. Only the latest context C may authorize.
        pipeline_a.closed_settled = True
        authorizer.cleanup_confirmed(grant_a)
        _pump_until(qapp, lambda: len(authorizer.calls) == 2)
        assert authorizer.calls[1].project.name == "G35 C"
        assert all(call.project.name != "G35 B" for call in authorizer.calls)
        call_c = _wait_call(authorizer, 1)
        call_c.complete(authorizer.allowed(call_c))
        _pump_until(qapp, lambda: len(factory.pipelines) == 2)
        assert factory.pipelines[-1].context.project.name == "G35 C"
        assert authorizer.snapshot(grant_a).lifecycle == "CLOSED"
        assert authorizer.snapshot(grant_a).active_epochs == 0
        assert authorizer.snapshot(grant_a).lock_count == 0
    finally:
        _cleanup_all(qapp, host, authorizer, factory)


def test_g35_cleanup_failed_keeps_old_ownership_and_blocks_new_grant_until_retry_and_cleanup(
        qapp, phase12_project):
    host, adapter, authorizer, factory = _make_rig(phase12_project)
    try:
        pipeline_a, grant_a = _prepare_initial(qapp, authorizer, factory)
        _play_to_ready(qapp, host, factory)
        _commit_named(host, "G35 cleanup B")
        _pump_until(qapp, lambda: authorizer.snapshot(grant_a).lifecycle == "REVOKING")
        host._session = _DummySession()
        pending_reply = json.loads(host.playbackCommand('{"action":"play"}'))
        assert pending_reply["ok"] is True and host._pcm_adapter_pending is not None
        # The old context reports a real cleanup failure; Host invalidates its
        # intent but must not pretend the old Permit/Grant is released.
        pipeline_a.events.append(BridgeEvent("cleanup_failed", intent_generation=None))
        _pump_until(qapp, lambda: host._pcm_adapter_pending is None)
        snap_old = authorizer.snapshot(grant_a)
        assert (snap_old.lifecycle, snap_old.active_epochs, snap_old.lock_count) == (
            "REVOKING", 1, 1)
        assert len(authorizer.calls) == 1 and len(factory.pipelines) == 1
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        # Explicit cleanup retry reaches the old pipeline only. Ownership remains
        # held; no new Grant authorization happens yet.
        retried = json.loads(host.retryPcmCleanup())
        assert retried["ok"] is True and pipeline_a.retry_calls == 1
        assert authorizer.snapshot(grant_a) == snap_old
        qapp.processEvents(); time.sleep(0.05); qapp.processEvents()
        assert len(authorizer.calls) == 1 and len(factory.pipelines) == 1
        # Only an actual cleanup confirmation closes the Grant and releases the
        # Adapter gate to authorize the new context.
        pipeline_a.closed_settled = True
        authorizer.cleanup_confirmed(grant_a)
        _pump_until(qapp, lambda: len(authorizer.calls) == 2)
        assert authorizer.calls[1].project.name == "G35 cleanup B"
        call_b = _wait_call(authorizer, 1)
        call_b.complete(authorizer.allowed(call_b))
        _pump_until(qapp, lambda: len(factory.pipelines) == 2)
        assert factory.pipelines[-1].context.project.name == "G35 cleanup B"
        closed = authorizer.snapshot(grant_a)
        assert (closed.lifecycle, closed.active_epochs, closed.lock_count) == ("CLOSED", 0, 0)
    finally:
        _cleanup_all(qapp, host, authorizer, factory)


def test_g35_ownership_uncertain_does_not_release_old_permit_or_grant(
        qapp, phase12_project):
    host, adapter, authorizer, factory = _make_rig(phase12_project)
    try:
        pipeline_a, grant_a = _prepare_initial(qapp, authorizer, factory)
        _play_to_ready(qapp, host, factory)
        _commit_named(host, "G35 uncertain B")
        _pump_until(qapp, lambda: authorizer.snapshot(grant_a).lifecycle == "REVOKING")
        host._session = _DummySession()
        assert json.loads(host.playbackCommand('{"action":"play"}'))["audio_pending"] is True
        pipeline_a.events.append(BridgeEvent(
            "ownership_uncertain", intent_generation=None,
            code="handoff_validation_release_unconfirmed",
        ))
        _pump_until(qapp, lambda: host._pcm_adapter_pending is None)
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        for _ in range(3):
            qapp.processEvents(); time.sleep(0.03); qapp.processEvents()
        snap = authorizer.snapshot(grant_a)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("REVOKING", 1, 1)
        assert len(authorizer.calls) == 1 and len(factory.pipelines) == 1
        assert host._pcm_adapter_context_generation == 2  # Host state changed...
        assert authorizer.snapshot(grant_a).lifecycle == "REVOKING"  # ...resources did not clear
        assert pipeline_a.retry_calls == 0  # no implicit cleanup success/guess
    finally:
        _cleanup_all(qapp, host, authorizer, factory)


def test_g35_same_context_pause_navigation_late_events_cannot_alias_new_pending_intent(
        qapp, phase12_project):
    host, adapter, authorizer, factory = _make_rig(phase12_project)
    try:
        _prepare_initial(qapp, authorizer, factory)
        factory._bridge_counter = 1  # first bridge gen=2, same as new adapter intent=2
        pipeline, old_bridge_generation = _play_to_ready(qapp, host, factory)
        assert old_bridge_generation == 2
        old_adapter_intent = host._pcm_adapter_active["intent_generation"]
        assert old_adapter_intent == 1
        host.set_playhead_frame(6)
        assert host._playback_state == "paused" and host._pcm_adapter_active is None
        assert host._playhead_frame == 6 and host._pcm_adapter_pending is None
        reply = json.loads(host.playbackCommand('{"action":"play"}'))
        assert reply["audio_pending"] is True
        pending = host._pcm_adapter_pending
        assert pending is not None and pending["intent_generation"] == 2
        new_bridge_generation = factory._bridge_counter
        assert new_bridge_generation == 3
        # These use the raw old Bridge generation=2. A cleared map would map it
        # to new adapter intent=2 and cancel/start the wrong Host playback.
        pipeline.events.extend([
            BridgeEvent("cancelled", intent_generation=old_bridge_generation, code="navigation"),
            BridgeEvent("audio_ready", intent_generation=old_bridge_generation, token=81),
            BridgeEvent("audio_failed", intent_generation=old_bridge_generation, code="late_old"),
        ])
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "audio_failed")
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        assert host._pcm_adapter_pending == pending
        # Unknown stale bridge generation also cannot masquerade as pending.
        pipeline.events.append(BridgeEvent("audio_ready", intent_generation=999999, token=82))
        _pump_until(qapp, lambda: host._pcm_last_event.get("kind") == "audio_ready")
        assert host._playback_state == "paused" and host._pcm_adapter_pending == pending
        # Only the new intent's real ready event starts the video again.
        pipeline.events.append(BridgeEvent(
            "audio_ready", intent_generation=new_bridge_generation, token=83))
        _pump_until(qapp, lambda: host._playback_state == "playing")
        assert host._pcm_adapter_active["intent_generation"] == 2
        assert host._pcm_adapter_pending is None and host._pcm_adapter_context_generation == 1
        host._playback_timer.stop()
    finally:
        _cleanup_all(qapp, host, authorizer, factory)


def test_g35_close_interleaved_with_switch_waits_for_old_real_cleanup_and_never_revives_audio(
        qapp, phase12_project):
    host, adapter, authorizer, factory = _make_rig(phase12_project)
    finished = []
    host.pcmCloseFinished.connect(finished.append)
    try:
        pipeline_a, grant_a = _prepare_initial(qapp, authorizer, factory)
        _, old_bridge_generation = _play_to_ready(qapp, host, factory)
        _commit_named(host, "G35 closing B")
        _pump_until(qapp, lambda: authorizer.snapshot(grant_a).lifecycle == "REVOKING")
        assert host._pcm_adapter_context_generation == 2
        start = time.perf_counter()
        host.close()
        assert time.perf_counter() - start < 0.5
        assert adapter.closed is True and adapter.phase == "closing"
        assert host._pcm_close_pending is True and host._pcm_poll_timer.isActive()
        assert finished == [] and host._pcm_adapter_pending is None
        # Late events from the old context cannot resurrect audio or video while
        # close is pending for the real cleanup.
        pipeline_a.events.extend([
            BridgeEvent("audio_ready", intent_generation=old_bridge_generation, token=88),
            BridgeEvent("cancelled", intent_generation=old_bridge_generation, code="old"),
            BridgeEvent("audio_failed", intent_generation=old_bridge_generation, code="old"),
        ])
        qapp.processEvents(); time.sleep(0.05); qapp.processEvents()
        assert finished == [] and host._pcm_close_pending is True
        assert host._playback_state == "paused" and not host._playback_timer.isActive()
        snap = authorizer.snapshot(grant_a)
        assert (snap.lifecycle, snap.active_epochs, snap.lock_count) == ("REVOKING", 1, 1)
        assert len(authorizer.calls) == 1 and len(factory.pipelines) == 1
        # Only now does the old resource cleanup actually complete. No B Grant
        # authorization may start: the adapter is closed, close can settle.
        pipeline_a.closed_settled = True
        authorizer.cleanup_confirmed(grant_a)
        _pump_until(qapp, lambda: finished == [True])
        assert adapter.phase == "closed" and host._pcm_close_pending is False
        assert host._pcm_poll_timer.isActive() is False
        assert len(authorizer.calls) == 1 and len(factory.pipelines) == 1
        closed = authorizer.snapshot(grant_a)
        assert (closed.lifecycle, closed.active_epochs, closed.lock_count) == ("CLOSED", 0, 0)
        assert host._playback_state == "paused"
    finally:
        _cleanup_all(qapp, host, authorizer, factory)
