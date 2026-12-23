"""Pure-Python tests for the PCMHostAdapter with controlled dependencies."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from mediastudio.engines.mlt.pcm_authorization import PCMGrantError
from mediastudio.playback import pcm_host_adapter
from mediastudio.playback.pcm_host_adapter import (
    HostPCMEvent, PCMHostAdapter, PCMHostAdapterError, PCMHostAdapterThreadError,
)
from mediastudio.playback.pcm_pending_bridge import BridgeEvent


class _FakeProject:
    def __init__(self, name: str):
        self.name = name

    def to_json(self) -> str:
        return f'{{"name":"{self.name}"}}'


@dataclass
class _FakeGrant:
    grant_id: str
    project_name: str
    project_digest: str


@dataclass
class _FakeSnapshot:
    project_digest: str
    active_epochs: int = 0
    lifecycle: str = "OPEN"
    lock_count: int = 1


class _AuthCall:
    def __init__(self, project, sequence_id, base_dir, placeholder_path):
        self.project = project
        self.sequence_id = sequence_id
        self.base_dir = base_dir
        self.placeholder_path = placeholder_path
        self.started = threading.Event()
        self._release = threading.Event()
        self._outcome = None
        self._error = None

    def complete(self, decision=None, *, error=None):
        self._outcome = decision
        self._error = error
        self._release.set()

    def wait(self):
        assert self._release.wait(5)
        if self._error is not None:
            raise self._error
        return self._outcome


class _FakeAuthorizer:
    def __init__(self):
        self.calls = []
        self.revoked = []
        self.validations = []
        self.validation_error = None
        self.revoke_failures = 0
        self.revoke_attempts = 0
        self._counter = 0

    def authorize(self, project, *, sequence_id=None, base_dir=None, placeholder_path=None):
        call = _AuthCall(project, sequence_id, base_dir, placeholder_path)
        self.calls.append(call)
        call.started.set()
        return call.wait()

    def allowed(self, call=None, *, digest=None):
        call = call or self.calls[-1]
        self._counter += 1
        grant = _FakeGrant(
            f"grant-{self._counter}", call.project.name,
            digest or f"authoritative-digest:{call.project.name}",
        )
        return SimpleNamespace(allowed=True, grant=grant, denial=None)

    def denied(self):
        return SimpleNamespace(
            allowed=False, grant=None,
            denial=SimpleNamespace(code="plan_not_eligible", message="not eligible"),
        )

    def validate_grant_context(self, grant, *, project, sequence_id=None, base_dir=None,
                               placeholder_path=None):
        self.validations.append((grant, project, sequence_id, base_dir, placeholder_path))
        if self.validation_error is not None:
            raise self.validation_error
        return _FakeSnapshot(grant.project_digest)

    def revoke(self, grant, *, reason="revoked_by_owner"):
        self.revoke_attempts += 1
        if self.revoke_failures > 0:
            self.revoke_failures -= 1
            raise RuntimeError("injected grant revoke failure")
        self.revoked.append((grant, reason))
        return _FakeSnapshot(grant.project_digest, lifecycle="CLOSED", lock_count=0)


class _FakePipeline:
    def __init__(self, factory, authorizer, grant, context):
        self.factory = factory
        self.authorizer = authorizer
        self.grant = grant
        self.context = context
        self.state = "idle"
        self.heavy_in_progress = False
        self.closed_settled = False
        self.requests = []
        self.paused = []
        self.retry_calls = 0
        self.closed = []
        self.events = []

    def poll(self):
        events, self.events = self.events, []
        return events

    def _next_command(self, kind, frame):
        self.factory._bridge_counter += 1
        self.requests.append((kind, frame))
        self.heavy_in_progress = True
        self.state = "verifying"
        return SimpleNamespace(intent_generation=self.factory._bridge_counter,
                               request_id=len(self.requests), state="audio_pending", frame=frame)

    def request_play(self, frame):
        return self._next_command("play", frame)

    def request_seek(self, frame):
        return self._next_command("seek", frame)

    def pause(self, reason):
        self.paused.append(reason)

    def retry_cleanup(self):
        self.retry_calls += 1
        return True

    def close(self, timeout_s=20.0):
        self.closed.append(timeout_s)
        self.state = "closing"
        return {"state": "closing"}


class _FakePipelineFactory:
    def __init__(self):
        self.pipelines = []
        self._bridge_counter = 100

    def __call__(self, authorizer, grant, context):
        pipeline = _FakePipeline(self, authorizer, grant, context)
        self.pipelines.append(pipeline)
        return pipeline


def _wait_call(authorizer, index, timeout=5):
    deadline = time.monotonic() + timeout
    while len(authorizer.calls) <= index and time.monotonic() < deadline:
        time.sleep(0.002)
    assert len(authorizer.calls) > index
    call = authorizer.calls[index]
    assert call.started.wait(5)
    return call


def _drive(adapter, predicate, timeout=3):
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events.extend(adapter.poll())
        if predicate():
            return events
        time.sleep(0.002)
    raise AssertionError(adapter.snapshot())


def _adapter():
    authorizer = _FakeAuthorizer()
    factory = _FakePipelineFactory()
    adapter = PCMHostAdapter(authorizer, pipeline_factory=factory)
    return adapter, authorizer, factory


def _ready_pipeline(adapter, authorizer, factory, name="A"):
    adapter.begin_context(_FakeProject(name), sequence_id="seq", base_dir="/tmp/base")
    call = _wait_call(authorizer, len(authorizer.calls) - 1)
    call.complete(authorizer.allowed(call))
    _drive(adapter, lambda: factory.pipelines and adapter.phase == "ready")
    return factory.pipelines[-1]


def test_adapter_enforces_owner_thread_before_any_state_or_dependency_change():
    adapter, authorizer, factory = _adapter()
    adapter.begin_context(_FakeProject("A"), sequence_id="seq", base_dir="/tmp/base")
    _wait_call(authorizer, 0)
    before = adapter.snapshot()
    calls_before = len(authorizer.calls)
    errors = {}

    def off_thread():
        calls = {
            "begin_context": lambda: adapter.begin_context(_FakeProject("B"),
                                                           sequence_id="seq", base_dir="/tmp/base"),
            "invalidate_context": lambda: adapter.invalidate_context("wrong"),
            "request_play": lambda: adapter.request_play(0),
            "request_seek": lambda: adapter.request_seek(1),
            "pause": lambda: adapter.pause("wrong"),
            "retry_cleanup": lambda: adapter.retry_cleanup(),
            "close": lambda: adapter.close(),
            "poll": lambda: adapter.poll(),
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
    assert set(errors) == {"begin_context", "invalidate_context", "request_play", "request_seek",
                           "pause", "retry_cleanup", "close", "poll"}
    assert all(isinstance(exc, PCMHostAdapterThreadError) for exc in errors.values())
    assert all(exc.code == "host_adapter_wrong_thread" for exc in errors.values())
    assert adapter.snapshot() == before
    assert len(authorizer.calls) == calls_before and authorizer.revoked == [] and factory.pipelines == []
    authorizer.calls[0].complete(authorizer.allowed(authorizer.calls[0]))
    _drive(adapter, lambda: len(factory.pipelines) == 1)
    assert adapter.phase == "ready"


def test_grant_authorization_is_background_and_single_latest_pending_intent_is_dispatched():
    adapter, authorizer, factory = _adapter()
    started = time.monotonic()
    generation = adapter.begin_context(_FakeProject("A"), sequence_id="seqA__", base_dir="/tmp/base")
    assert time.monotonic() - started < 1.0
    call = _wait_call(authorizer, 0)
    assert factory.pipelines == [] and adapter.phase == "grant_authorizing"
    assert adapter.heavy_phase == "grant_authorizing"
    command1 = adapter.request_play(1)
    command2 = adapter.request_seek(2)
    command3 = adapter.request_play(3)
    assert command1.state == command2.state == command3.state == "audio_pending"
    assert len({command1.intent_generation, command2.intent_generation, command3.intent_generation}) == 3
    assert adapter.snapshot()["pending_intent"]["frame"] == 3
    assert authorizer.calls[0].project.name == "A"
    assert authorizer.calls[0].sequence_id == "seqA__"
    assert authorizer.calls[0].base_dir == str(Path("/tmp/base").expanduser().resolve())
    assert factory.pipelines == []
    grant = authorizer.allowed(call)
    call.complete(grant)
    events = _drive(adapter, lambda: len(factory.pipelines) == 1)
    assert "context_ready" in [e.kind for e in events]
    pipeline = factory.pipelines[0]
    assert pipeline.requests == [("play", 3)]  # only the latest pending intent
    assert pipeline.context.generation == generation
    assert pipeline.grant is grant.grant
    assert adapter.grant_digest == grant.grant.project_digest
    assert authorizer.validations and authorizer.validations[-1][0] is grant.grant
    assert adapter.snapshot()["pending_intent"] is None
    # Bridge-event intent generation maps back to the adapter intent.
    bridge_generation = pipeline.factory._bridge_counter
    pipeline.events.append(BridgeEvent("audio_ready", intent_generation=bridge_generation, token=7))
    events = adapter.poll()
    ready = [e for e in events if e.kind == "audio_ready"]
    assert len(ready) == 1 and ready[0].context_generation == generation
    assert ready[0].intent_generation == command3.intent_generation


def test_stale_grant_is_revoked_and_only_new_context_is_authorized():
    adapter, authorizer, factory = _adapter()
    adapter.begin_context(_FakeProject("A"), sequence_id="seqA", base_dir="/tmp/base")
    call_a = _wait_call(authorizer, 0)
    adapter.begin_context(_FakeProject("B"), sequence_id="seqB", base_dir="/tmp/base")
    assert len(authorizer.calls) == 1  # B must wait for the one serial grant task
    call_a.complete(authorizer.allowed(call_a))
    events = _drive(adapter, lambda: len(authorizer.calls) == 2)
    # A returned allowed, but its context is stale: revoke, never build a pipeline.
    assert len(authorizer.revoked) == 1
    assert authorizer.revoked[0][0].project_name == "A"
    assert authorizer.revoked[0][1] == "stale_context_authorization"
    assert factory.pipelines == []
    assert adapter.stale_grants_revoked == 1
    call_b = _wait_call(authorizer, 1)
    assert call_b.project.name == "B" and call_b.sequence_id == "seqB"
    call_b.complete(authorizer.allowed(call_b))
    events = _drive(adapter, lambda: len(factory.pipelines) == 1)
    assert factory.pipelines[0].context.project.name == "B"
    assert factory.pipelines[0].context.generation == adapter.context_generation
    assert adapter.grant_digest == factory.pipelines[0].grant.project_digest


def test_grant_context_validation_failure_revokes_without_pipeline():
    adapter, authorizer, factory = _adapter()
    adapter.begin_context(_FakeProject("A"), sequence_id="seq", base_dir="/tmp/base")
    call = _wait_call(authorizer, 0)
    authorizer.validation_error = PCMGrantError("project_context_mismatch", "mismatch")
    call.complete(authorizer.allowed(call))
    events = _drive(adapter, lambda: adapter.phase == "failed")
    kinds = [e.kind for e in events]
    assert "context_failed" in kinds and "context_ready" not in kinds
    assert factory.pipelines == []
    assert authorizer.revoked and authorizer.revoked[-1][1] == "context_validation_failed"
    assert adapter.grant_digest is None


def test_many_context_switches_during_retirement_only_authorize_latest():
    adapter, authorizer, factory = _adapter()
    old_pipeline = _ready_pipeline(adapter, authorizer, factory, "A")
    assert adapter.grant_digest is not None
    old_pipeline.closed_settled = False
    old_pipeline.events.append(BridgeEvent("audio_ready", intent_generation=None, token=1))
    adapter.begin_context(_FakeProject("B"), sequence_id="seq", base_dir="/tmp/base")
    assert adapter.grant_digest is None  # old context digest must not leak into B
    adapter.begin_context(_FakeProject("C"), sequence_id="seq", base_dir="/tmp/base")
    adapter.begin_context(_FakeProject("D"), sequence_id="seq", base_dir="/tmp/base")
    assert len(authorizer.calls) == 1 and len(factory.pipelines) == 1
    # Retiring pipeline cleanup_failed: cannot authorize any newer context.
    events = adapter.poll()  # A's pending audio_ready must not be forwarded as playable
    assert all(e.kind != "audio_ready" for e in events)
    assert authorizer.calls[0].project.name == "A"
    assert adapter.phase == "retiring" and adapter.snapshot()["pending_intent"] is None
    old_pipeline.closed_settled = True
    _drive(adapter, lambda: len(authorizer.calls) == 2)
    latest = _wait_call(authorizer, 1)
    assert latest.project.name == "D" and latest.sequence_id == "seq"
    latest.complete(authorizer.allowed(latest))
    _drive(adapter, lambda: len(factory.pipelines) == 2)
    assert [p.context.project.name for p in factory.pipelines] == ["A", "D"]
    assert adapter.phase == "ready"
    assert len(authorizer.revoked) == 1 and authorizer.revoked[0][1] == "context_changed"
    assert adapter.grant_digest is not None
    adapter.invalidate_context("digest_clear_check")
    assert adapter.grant_digest is None


def test_unified_heavy_phase_blocks_grant_authorization_until_old_epoch_verify_finishes():
    adapter, authorizer, factory = _adapter()
    old_pipeline = _ready_pipeline(adapter, authorizer, factory, "A")
    adapter.request_play(0)
    assert old_pipeline.heavy_in_progress is True
    assert adapter.heavy_phase == "epoch_verifying"
    adapter.begin_context(_FakeProject("B"), sequence_id="seq", base_dir="/tmp/base")
    # Old epoch verification is still physically running while retiring.
    assert old_pipeline.closed_settled is False
    adapter.poll()
    assert adapter.heavy_phase == "epoch_verifying"
    assert len(authorizer.calls) == 1
    old_pipeline.heavy_in_progress = False
    adapter.poll()
    assert adapter.heavy_phase == "idle"  # still retiring/cleanup, not authorizing yet
    assert len(authorizer.calls) == 1
    old_pipeline.closed_settled = True
    _drive(adapter, lambda: len(authorizer.calls) == 2)
    assert adapter.heavy_phase == "grant_authorizing"
    assert authorizer.calls[1].project.name == "B"
    call = authorizer.calls[1]
    call.complete(authorizer.allowed(call))
    _drive(adapter, lambda: len(factory.pipelines) == 2)
    assert adapter.heavy_phase == "idle"


def test_no_context_and_closed_adapter_fail_explicitly():
    adapter, authorizer, factory = _adapter()
    with pytest.raises(PCMHostAdapterError) as raised:
        adapter.request_play(0)
    assert raised.value.code == "no_context"
    adapter.close()
    with pytest.raises(PCMHostAdapterError) as raised:
        adapter.begin_context(_FakeProject("A"), sequence_id="seq", base_dir="/tmp/base")
    assert raised.value.code == "host_adapter_closed"
    assert adapter.phase == "closed" and adapter.heavy_phase == "idle"


def test_close_while_grant_authorizing_revokes_late_grant_and_finally_reaches_closed():
    adapter, authorizer, factory = _adapter()
    adapter.begin_context(_FakeProject("A"), sequence_id="seq", base_dir="/tmp/base")
    call = _wait_call(authorizer, 0)
    snapshot = adapter.close()
    assert snapshot["closed"] is True and adapter.closed is True
    assert adapter.phase == "closing" and adapter.heavy_phase == "grant_authorizing"
    call.complete(authorizer.allowed(call))
    _drive(adapter, lambda: adapter.phase == "closed")
    assert authorizer.revoked and authorizer.revoked[-1][0].project_name == "A"
    assert authorizer.revoked[-1][1] == "stale_context_authorization"
    assert factory.pipelines == [] and adapter.heavy_phase == "idle"


def test_revoke_failure_blocks_new_grants_and_only_latest_context_resumes_after_recovery():
    adapter, authorizer, factory = _adapter()
    adapter.begin_context(_FakeProject("A"), sequence_id="seq", base_dir="/tmp/base")
    call_a = _wait_call(authorizer, 0)
    adapter.begin_context(_FakeProject("B"), sequence_id="seq", base_dir="/tmp/base")
    adapter.begin_context(_FakeProject("C"), sequence_id="seq", base_dir="/tmp/base")
    authorizer.revoke_failures = 1
    call_a.complete(authorizer.allowed(call_a))
    events = _drive(adapter, lambda: adapter.phase == "revoking")
    assert adapter.phase == "revoking"
    assert authorizer.revoke_attempts == 1 and authorizer.revoked == []
    assert len(authorizer.calls) == 1  # neither B nor C started while A unconfirmed
    assert factory.pipelines == [] and adapter.heavy_phase == "idle"
    assert all(e.kind != "revocation_failed" for e in events)
    # Next poll confirms A's revoke. Only the latest context C may start.
    events = adapter.poll()
    _drive(adapter, lambda: len(authorizer.calls) == 2)
    call_c = _wait_call(authorizer, 1)
    assert call_c.project.name == "C"
    assert authorizer.revoked[0][0].project_name == "A"
    assert authorizer.revoked[0][1] == "stale_context_authorization"
    assert all(call.project.name != "B" for call in authorizer.calls)
    call_c.complete(authorizer.allowed(call_c))
    _drive(adapter, lambda: len(factory.pipelines) == 1)
    assert [p.context.project.name for p in factory.pipelines] == ["C"]


def test_revoke_retry_exhaustion_is_explicit_and_manual_revoke_retry_recovers():
    adapter, authorizer, factory = _adapter()
    adapter.begin_context(_FakeProject("A"), sequence_id="seq", base_dir="/tmp/base")
    call_a = _wait_call(authorizer, 0)
    adapter.begin_context(_FakeProject("B"), sequence_id="seq", base_dir="/tmp/base")
    authorizer.revoke_failures = 100
    call_a.complete(authorizer.allowed(call_a))
    events = _drive(adapter, lambda: adapter.phase == "revoking")  # attempt 1
    events.extend(adapter.poll())  # attempt 2
    assert adapter.phase == "revoking" and authorizer.revoke_attempts == 2
    events.extend(adapter.poll())  # attempt 3 -> exhausted
    assert adapter.phase == "revoke_failed"
    assert authorizer.revoke_attempts == 3
    assert len(authorizer.calls) == 1 and factory.pipelines == []
    assert any(e.kind == "revocation_failed" for e in events)
    # No silent infinite retry.
    adapter.poll()
    assert authorizer.revoke_attempts == 3
    assert len(authorizer.calls) == 1 and adapter.phase == "revoke_failed"
    # Explicit recovery reopens a finite attempt budget.
    authorizer.revoke_failures = 0
    assert adapter.retry_revocations() is True
    events = adapter.poll()
    _drive(adapter, lambda: len(authorizer.calls) == 2)
    call_b = _wait_call(authorizer, 1)
    assert call_b.project.name == "B"
    assert authorizer.revoked and authorizer.revoked[-1][0].project_name == "A"
    assert adapter.stale_grants_revoked == 1
    call_b.complete(authorizer.allowed(call_b))
    _drive(adapter, lambda: len(factory.pipelines) == 1)
    assert factory.pipelines[0].context.project.name == "B"


def test_pause_retains_old_intent_mapping_and_unknown_generation_cannot_alias_new_pending():
    adapter, authorizer, factory = _adapter()
    pipeline = _ready_pipeline(adapter, authorizer, factory, "A")
    # Choose bridge generations that would collide with adapter intent numbers
    # if pause cleared the mapping and the adapter fell back to raw numbers.
    factory._bridge_counter = 1
    first = adapter.request_play(0)
    assert first.intent_generation == 1
    old_bridge_generation = factory._bridge_counter
    assert old_bridge_generation == 2
    adapter.pause("navigation")
    second = adapter.request_play(1)
    assert second.intent_generation == 2
    assert factory._bridge_counter == 3  # new bridge generation is distinct
    pipeline.events.extend([
        BridgeEvent("cancelled", intent_generation=old_bridge_generation, code="navigation"),
        BridgeEvent("audio_ready", intent_generation=old_bridge_generation, token=70),
        BridgeEvent("audio_ready", intent_generation=999999, token=71),
    ])
    events = adapter.poll()
    cancelled = [e for e in events if e.kind == "cancelled"]
    ready = [e for e in events if e.kind == "audio_ready"]
    assert cancelled and cancelled[-1].intent_generation == first.intent_generation
    old_ready = [e for e in ready if e.bridge_intent_generation == old_bridge_generation]
    assert old_ready and old_ready[-1].intent_generation == first.intent_generation
    assert all(e.intent_generation != second.intent_generation for e in ready)
    unknown = [e for e in ready if e.bridge_intent_generation == 999999]
    assert unknown and unknown[-1].intent_generation is None
