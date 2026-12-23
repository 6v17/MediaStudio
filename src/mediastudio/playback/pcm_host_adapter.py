"""Pure-Python Host adapter for the verified production PCM pipeline.

This module is intentionally not connected to TimelineHost or any Qt widget.
The Host owns the adapter and calls its methods from the host thread; all
authorization work happens on background threads and is observed via poll().
"""
from __future__ import annotations

from dataclasses import dataclass
import copy
import os
from pathlib import Path
import queue
import threading
from typing import Any, Callable

from mediastudio.engines.mlt.pcm_authorization import PCMGrantError
from mediastudio.playback.pcm_authorization_coordinator import PCMAuthorizationCoordinator
from mediastudio.playback.pcm_pending_bridge import (
    PCMPendingPlaybackBridge,
)
from mediastudio.playback.pcm_production import ProductionPCMPlayback


class PCMHostAdapterError(RuntimeError):
    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


class PCMHostAdapterThreadError(PCMHostAdapterError):
    def __init__(self) -> None:
        super().__init__("host_adapter_wrong_thread",
                         "PCMHostAdapter state must only be touched on its owning thread")


@dataclass(frozen=True)
class HostPCMCommand:
    state: str
    context_generation: int
    intent_generation: int
    kind: str
    frame: int
    request_id: int | None = None


@dataclass(frozen=True)
class HostPCMEvent:
    kind: str
    context_generation: int
    intent_generation: int | None = None
    token: int | None = None
    permit_id: str | None = None
    code: str | None = None
    message: str | None = None
    bridge_intent_generation: int | None = None


@dataclass(frozen=True)
class _ContextSpec:
    generation: int
    project: Any
    canonical_json: str
    sequence_id: str | None
    base_dir: str
    placeholder_path: str | None


@dataclass
class _GrantTask:
    context: _ContextSpec
    result: queue.SimpleQueue[tuple[str, Any]]


@dataclass
class _Intent:
    generation: int
    context_generation: int
    kind: str
    frame: int
    request_id: int | None = None


@dataclass
class _Binding:
    pipeline: Any
    grant: Any
    context: _ContextSpec
    project_digest: str


class _RealHostPipeline:
    """Default binding of the already-verified core components."""

    def __init__(self, authorizer: Any, grant: Any, context: _ContextSpec) -> None:
        self.authorizer = authorizer
        self.grant = grant
        self.context = context
        self.coordinator = PCMAuthorizationCoordinator(authorizer, poll_interval_ms=0)
        self.playback = ProductionPCMPlayback(
            authorizer, grant, context.project, base_dir=context.base_dir,
            placeholder_path=context.placeholder_path,
        )
        self.bridge = PCMPendingPlaybackBridge(
            self.coordinator, self.playback,
            release_unstarted_permit=authorizer.release_unstarted_permit,
        )
        self.bridge.set_context(grant, project_revision=context.generation)

    @property
    def state(self) -> str: return self.bridge.state
    @property
    def heavy_in_progress(self) -> bool: return self.coordinator.work_in_progress
    @property
    def closed_settled(self) -> bool:
        snap = self.authorizer.snapshot(self.grant)
        return (self.bridge.state == "closed"
                and not self.coordinator.worker_alive
                and not self.coordinator.work_in_progress
                and snap.active_epochs == 0 and snap.lifecycle == "CLOSED"
                and snap.lock_count == 0)

    def poll(self) -> list[Any]: return self.bridge.poll()
    def request_play(self, frame: int) -> Any:
        return self.bridge.request_play(frame, project_revision=self.context.generation)
    def request_seek(self, frame: int) -> Any:
        return self.bridge.request_seek(frame, project_revision=self.context.generation)
    def pause(self, reason: str) -> None: self.bridge.pause(reason)
    def retry_cleanup(self) -> bool: return self.playback.retry_cleanup()
    def close(self, timeout_s: float = 20.0) -> Any: return self.bridge.close(timeout_s=timeout_s)


def _build_default_pipeline(authorizer: Any, grant: Any, context: _ContextSpec) -> Any:
    return _RealHostPipeline(authorizer, grant, context)


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


class PCMHostAdapter:
    """Owner-thread facade; all heavy work is delegated to serial workers."""

    def __init__(self, authorizer: Any, *,
                 pipeline_factory: Callable[[Any, Any, _ContextSpec], Any] | None = None) -> None:
        self._authorizer = authorizer
        self._pipeline_factory = pipeline_factory or _build_default_pipeline
        self._owner_thread_id = threading.get_ident()
        self._closed = False
        self._context_generation = 0
        self._latest_context: _ContextSpec | None = None
        self._grant_task: _GrantTask | None = None
        self._attempted_generation: int | None = None
        self._context_outcome: str | None = None
        self._context_code: str | None = None
        self._last_error: str | None = None
        self._grant_digest: str | None = None
        self._current: _Binding | None = None
        self._retiring: _Binding | None = None
        self._pending_intent: _Intent | None = None
        self._intent_seq = 0
        self._intent_map: dict[Any, int] = {}
        self._stale_grants_revoked = 0

    # -- read-only diagnostics ------------------------------------------------
    @property
    def closed(self) -> bool: return self._closed
    @property
    def context_generation(self) -> int: return self._context_generation
    @property
    def grant_digest(self) -> str | None: return self._grant_digest
    @property
    def stale_grants_revoked(self) -> int: return self._stale_grants_revoked

    @property
    def heavy_phase(self) -> str:
        if self._grant_task is not None:
            return "grant_authorizing"
        for binding in (self._retiring, self._current):
            if binding is not None and bool(getattr(binding.pipeline, "heavy_in_progress", False)):
                return "epoch_verifying"
        return "idle"

    @property
    def phase(self) -> str:
        if self._closed:
            return "closed" if self._settled_closed() else "closing"
        if self._grant_task is not None:
            return "grant_authorizing"
        if self._retiring is not None:
            return "retiring"
        if self._current is not None:
            return "epoch_verifying" if bool(
                getattr(self._current.pipeline, "heavy_in_progress", False)) else "ready"
        if self._latest_context is not None:
            return self._context_outcome or "waiting"
        return "idle"

    state = phase

    def snapshot(self) -> dict[str, Any]:
        return {
            "backend": "experimental_production_pcm",
            "closed": self._closed, "phase": self.phase, "heavy_phase": self.heavy_phase,
            "context_generation": self._context_generation,
            "latest_context_generation": None if self._latest_context is None else self._latest_context.generation,
            "current_context_generation": None if self._current is None else self._current.context.generation,
            "retiring": self._retiring is not None,
            "grant_digest": self._grant_digest,
            "pending_intent": None if self._pending_intent is None else {
                "generation": self._pending_intent.generation,
                "context_generation": self._pending_intent.context_generation,
                "kind": self._pending_intent.kind, "frame": self._pending_intent.frame,
            },
            "context_outcome": self._context_outcome, "context_code": self._context_code,
            "last_error": self._last_error,
            "current_state": None if self._current is None else self._current.pipeline.state,
            "retiring_state": None if self._retiring is None else self._retiring.pipeline.state,
        }

    # -- commands -------------------------------------------------------------
    def begin_context(self, project_snapshot: Any, *, sequence_id: str | None = None,
                      base_dir: str | os.PathLike[str] | None = None,
                      placeholder_path: str | os.PathLike[str] | None = None) -> int:
        self._assert_owner_thread(); self._ensure_open()
        snapshot = copy.deepcopy(project_snapshot)
        canonical = snapshot.to_json()
        base_root = Path(base_dir).expanduser().resolve() if base_dir is not None else Path.cwd().resolve()
        placeholder = None if placeholder_path is None else str(Path(placeholder_path).expanduser().resolve())
        self._context_generation += 1
        context = _ContextSpec(self._context_generation, snapshot, canonical, sequence_id,
                               str(base_root), placeholder)
        self._latest_context = context
        self._attempted_generation = None
        self._context_outcome = None
        self._context_code = None
        self._last_error = None
        self._pending_intent = None
        self._intent_map.clear()
        self._retire_current("context_changed")
        self._maybe_start_grant()
        return self._context_generation

    def invalidate_context(self, reason: str = "context_changed") -> int:
        self._assert_owner_thread()
        if self._closed:
            return self._context_generation
        self._context_generation += 1
        self._latest_context = None
        self._attempted_generation = None
        self._context_outcome = None
        self._context_code = None
        self._pending_intent = None
        self._intent_map.clear()
        self._retire_current(reason)
        return self._context_generation

    def request_play(self, frame: int) -> HostPCMCommand:
        return self._request("play", frame)

    def request_seek(self, frame: int) -> HostPCMCommand:
        return self._request("seek", frame)

    def pause(self, reason: str = "pause") -> None:
        self._assert_owner_thread()
        self._pending_intent = None
        if self._current is not None and self._current.context.generation == self._context_generation:
            self._current.pipeline.pause(reason)
            self._intent_map.clear()

    def retry_cleanup(self) -> bool:
        self._assert_owner_thread()
        binding = self._current if self._current is not None else self._retiring
        if binding is None:
            return False
        return bool(binding.pipeline.retry_cleanup())

    def close(self, timeout_s: float = 20.0) -> dict[str, Any]:
        self._assert_owner_thread()
        if self._closed:
            return self.snapshot()
        self._closed = True
        self._latest_context = None
        self._pending_intent = None
        self._intent_map.clear()
        self._retire_current("host_adapter_closed", timeout_s=timeout_s)
        return self.snapshot()

    # -- unified main-thread polling -----------------------------------------
    def poll(self) -> list[HostPCMEvent]:
        self._assert_owner_thread()
        events: list[HostPCMEvent] = []
        self._collect_grant_result(events)
        if self._retiring is not None:
            self._poll_binding(self._retiring, events, retiring=True)
            if self._retiring.pipeline.closed_settled:
                self._retiring = None
        if self._current is not None:
            self._poll_binding(self._current, events, retiring=False)
        self._maybe_start_grant()
        return events

    # -- owner / state helpers ------------------------------------------------
    def _assert_owner_thread(self) -> None:
        if threading.get_ident() != self._owner_thread_id:
            raise PCMHostAdapterThreadError()

    def _ensure_open(self) -> None:
        if self._closed:
            raise PCMHostAdapterError("host_adapter_closed", "PCMHostAdapter is closed")

    def _settled_closed(self) -> bool:
        return (self._grant_task is None and self._current is None and self._retiring is None)

    def _request(self, kind: str, frame: int) -> HostPCMCommand:
        self._assert_owner_thread(); self._ensure_open()
        if not isinstance(frame, int) or isinstance(frame, bool) or frame < 0:
            raise PCMHostAdapterError("invalid_frame", "frame must be a non-negative integer")
        if self._latest_context is None:
            raise PCMHostAdapterError("no_context", "no project context is bound")
        self._intent_seq += 1
        intent = _Intent(self._intent_seq, self._context_generation, kind, frame)
        if (self._current is not None
                and self._current.context.generation == self._context_generation):
            result = self._dispatch_to_pipeline(self._current, intent)
            return HostPCMCommand(
                "audio_pending", self._context_generation, intent.generation, kind, frame,
                request_id=getattr(result, "request_id", None),
            )
        self._pending_intent = intent
        return HostPCMCommand("audio_pending", self._context_generation,
                              intent.generation, kind, frame)

    def _dispatch_to_pipeline(self, binding: _Binding, intent: _Intent) -> Any:
        if intent.kind == "play":
            result = binding.pipeline.request_play(intent.frame)
        else:
            result = binding.pipeline.request_seek(intent.frame)
        bridge_generation = getattr(result, "intent_generation", None)
        if bridge_generation is not None:
            self._intent_map[bridge_generation] = intent.generation
        intent.request_id = getattr(result, "request_id", None)
        return result

    # -- grant acquisition / pipeline lifecycle -------------------------------
    def _maybe_start_grant(self) -> None:
        if self._closed or self._grant_task is not None or self._retiring is not None:
            return
        context = self._latest_context
        if context is None or self._current is not None:
            return
        if self._attempted_generation == context.generation:
            return
        # This adapter owns the only background grant task. It is started only
        # when no retiring pipeline/coordinator worker exists; epoch
        # verification lives in the current pipeline and is retired first.
        self._attempted_generation = context.generation
        self._context_outcome = "grant_authorizing"
        task = _GrantTask(context, queue.SimpleQueue())
        self._grant_task = task

        def run() -> None:
            try:
                decision = self._authorizer.authorize(
                    context.project, sequence_id=context.sequence_id,
                    base_dir=context.base_dir, placeholder_path=context.placeholder_path)
            except BaseException as exc:
                task.result.put(("error", exc))
            else:
                task.result.put(("decision", decision))

        threading.Thread(target=run, name="pcm-host-grant-authorizer", daemon=True).start()

    def _collect_grant_result(self, events: list[HostPCMEvent]) -> None:
        task = self._grant_task
        if task is None:
            return
        try:
            kind, value = task.result.get_nowait()
        except queue.Empty:
            return
        self._grant_task = None
        context = task.context
        latest = (context.generation == self._context_generation
                  and context is self._latest_context and not self._closed)
        if kind == "error":
            if latest:
                self._context_outcome = "failed"; self._context_code = "authorization_failed"
                self._last_error = f"{type(value).__name__}: {value}"
                self._pending_intent = None
                events.append(HostPCMEvent("context_failed", context.generation,
                                           code=self._context_code, message=self._last_error))
            return
        decision = value
        allowed = bool(getattr(decision, "allowed", False))
        grant = getattr(decision, "grant", None) if allowed else None
        if not latest:
            if grant is not None:
                self._revoke_stale(grant, "stale_context_authorization")
            return
        if not allowed or grant is None:
            denial = getattr(decision, "denial", None)
            raw_code = getattr(denial, "code", None)
            self._context_code = str(getattr(raw_code, "value", raw_code) or "authorization_denied")
            self._context_outcome = "denied"
            self._pending_intent = None
            events.append(HostPCMEvent("context_denied", context.generation,
                                       code=self._context_code,
                                       message=getattr(denial, "message", None)))
            return
        try:
            snapshot = self._authorizer.validate_grant_context(
                grant, project=context.project, sequence_id=context.sequence_id,
                base_dir=context.base_dir, placeholder_path=context.placeholder_path)
            digest = snapshot.project_digest
            self._grant_digest = digest
            pipeline = self._pipeline_factory(self._authorizer, grant, context)
        except BaseException as exc:
            self._revoke_stale(grant, "context_validation_failed")
            self._context_outcome = "failed"; self._context_code = "context_validation_failed"
            self._last_error = f"{type(exc).__name__}: {exc}"
            self._pending_intent = None
            events.append(HostPCMEvent("context_failed", context.generation,
                                       code=self._context_code, message=self._last_error))
            return
        binding = _Binding(pipeline=pipeline, grant=grant, context=context, project_digest=digest)
        self._current = binding
        self._context_outcome = "ready"
        self._context_code = None
        self._intent_map.clear()
        events.append(HostPCMEvent("context_ready", context.generation))
        pending = self._pending_intent
        self._pending_intent = None
        if pending is not None and pending.context_generation == context.generation:
            try:
                self._dispatch_to_pipeline(binding, pending)
            except BaseException as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
                self._context_outcome = "failed"; self._context_code = "request_dispatch_failed"
                self._retire_current("request_dispatch_failed")
                events.append(HostPCMEvent("context_failed", context.generation,
                                           code="request_dispatch_failed", message=self._last_error))

    def _revoke_stale(self, grant: Any, reason: str) -> None:
        try:
            self._authorizer.revoke(grant, reason=reason)
            self._stale_grants_revoked += 1
        except BaseException as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"

    def _retire_current(self, reason: str, timeout_s: float = 20.0) -> None:
        binding = self._current
        if binding is None:
            return
        if self._retiring is not None:
            raise PCMHostAdapterError("retire_conflict", "a pipeline is already retiring")
        self._current = None
        self._retiring = binding
        self._close_binding(binding, reason, timeout_s)

    def _close_binding(self, binding: _Binding, reason: str, timeout_s: float) -> None:
        try:
            binding.pipeline.close(timeout_s=timeout_s)
        except BaseException as exc:
            self._last_error = f"pipeline.close: {type(exc).__name__}: {exc}"
        try:
            self._authorizer.revoke(binding.grant, reason=reason)
        except BaseException as exc:
            self._last_error = f"authorizer.revoke: {type(exc).__name__}: {exc}"

    def _poll_binding(self, binding: _Binding, events: list[HostPCMEvent], *, retiring: bool) -> None:
        try:
            raw_events = binding.pipeline.poll() or []
        except BaseException as exc:
            self._last_error = f"pipeline.poll: {type(exc).__name__}: {exc}"
            return
        for raw in raw_events:
            kind = getattr(raw, "kind", None)
            if retiring and kind not in ("cleanup_failed", "ownership_uncertain",
                                         "close_timeout", "closed"):
                continue
            bridge_generation = getattr(raw, "intent_generation", None)
            adapter_generation = self._intent_map.get(bridge_generation, bridge_generation)
            events.append(HostPCMEvent(
                kind=str(kind), context_generation=binding.context.generation,
                intent_generation=adapter_generation,
                token=getattr(raw, "token", None), permit_id=getattr(raw, "permit_id", None),
                code=getattr(raw, "code", None), message=getattr(raw, "message", None),
                bridge_intent_generation=bridge_generation,
            ))


__all__ = [
    "HostPCMCommand", "HostPCMEvent", "PCMHostAdapter", "PCMHostAdapterError",
    "PCMHostAdapterThreadError",
]
