"""Minimal production-authorized PCM playback adapter (no UI wiring).

Wraps the existing PCMPlaybackController/Feeder.  Each epoch has a distinct
EpochPermit; the observer records real terminal cleanup events, and only the
main-thread poll() translates confirmed cleanup into permit release.
"""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import queue
import threading
from typing import Any, Callable

from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt.audio_export_session import expected_pcm_sample_frames
from mediastudio.engines.mlt.pcm_authorization import (
    CleanupEvidence,
    EpochPermit,
    PCMGrantError,
    ProductionPCMAuthorizer,
    ProductionPCMGrant,
)
from mediastudio.engines.mlt.pcm_stream import PCMStreamConfig, start_pcm_stream
from mediastudio.playback.pcm_feeder import (
    PCMOpenedStream,
    PCMPlaybackController,
    PCMPlaybackFeeder,
    default_ffplay_factory,
)


class _ObservedPCMPlaybackController(PCMPlaybackController):
    """PCMPlaybackController with a non-intrusive all-epoch Feeder observer."""

    def __init__(self, opener: Callable[[int, Any], PCMOpenedStream], *,
                 ffplay_factory: Callable[[], Any], feeder_signal: Callable[[str, int, Any], None],
                 prebuffer_bytes: int, prebuffer_timeout_s: float) -> None:
        self._feeder_signal = feeder_signal
        super().__init__(opener, ffplay_factory=ffplay_factory,
                         prebuffer_bytes=prebuffer_bytes, prebuffer_timeout_s=prebuffer_timeout_s)

    def _new_feeder(self, token: int, frame: int, context: Any) -> PCMPlaybackFeeder:
        base_factory = self._ffplay_factory

        def observed_ffplay_factory() -> Any:
            proc = base_factory()
            self._feeder_signal("ffplay", token, proc)
            return proc

        return PCMPlaybackFeeder(
            token, frame, opener=lambda: self._opener(frame, context),
            ffplay_factory=observed_ffplay_factory, event_sink=self._feeder_event,
            prebuffer_bytes=self._prebuffer_bytes, prebuffer_timeout_s=self._prebuffer_timeout_s,
        )

    def _feeder_event(self, event: dict[str, Any]) -> None:
        self._feeder_signal("event", int(event["token"]), event)
        self._inbox.put(event)


class ProductionPCMPlayback:
    """One authorized playback grant driven through real PCM Workers/ffplay."""

    def __init__(self, authorizer: ProductionPCMAuthorizer, grant: ProductionPCMGrant, project: Any, *,
                 base_dir: str | os.PathLike[str] | None = None,
                 placeholder_path: str | os.PathLike[str] | None = None,
                 config: PCMStreamConfig | None = None,
                 ffplay_factory: Callable[[], Any] | None = None,
                 prebuffer_bytes: int = 96_000, prebuffer_timeout_s: float = 30.0) -> None:
        if not isinstance(authorizer, ProductionPCMAuthorizer):
            raise TypeError("authorizer must be ProductionPCMAuthorizer")
        if not isinstance(grant, ProductionPCMGrant):
            raise TypeError("grant must be ProductionPCMGrant")
        if authorizer.snapshot(grant).lifecycle != "OPEN":
            raise PCMGrantError("grant_not_open", "production playback requires an OPEN grant")
        self._authorizer = authorizer
        self._grant = grant
        self._project = project
        self._base_dir = Path(base_dir).expanduser().resolve() if base_dir is not None else Path.cwd().resolve()
        self._placeholder_path = None if placeholder_path is None else str(Path(placeholder_path).expanduser().resolve())
        self._config = config if config is not None else PCMStreamConfig()
        self._ffplay_executable: str | None = None
        if ffplay_factory is None:
            # Bind execution to the exact ffplay file root that was verified in
            # the closure; never resolve ffplay again from mutable PATH at spawn.
            self._ffplay_executable = authorizer.runtime_closure.ffplay_path
            pinned_ffplay = self._ffplay_executable
            def ffplay_factory() -> Any:
                return default_ffplay_factory(pinned_ffplay)
        self._records: dict[int, dict[str, Any]] = {}
        self._confirmations: queue.SimpleQueue[int] = queue.SimpleQueue()
        self._lock = threading.RLock()
        self._controller = _ObservedPCMPlaybackController(
            self._open_epoch, ffplay_factory=ffplay_factory, feeder_signal=self._on_feeder_signal,
            prebuffer_bytes=prebuffer_bytes, prebuffer_timeout_s=prebuffer_timeout_s,
        )

    @property
    def controller(self) -> PCMPlaybackController:
        return self._controller

    def _record(self, token: int) -> dict[str, Any]:
        return self._records[int(token)]

    def _on_feeder_signal(self, kind: str, token: int, payload: Any) -> None:
        with self._lock:
            record = self._records.get(int(token))
            if record is None:
                return
            if kind == "ffplay":
                record["ffplay_proc"] = payload
                record["ffplay_started"] = True
                return
            event = payload
            event_kind = str(event.get("kind") or "")
            record["last_event"] = event_kind
            if event_kind == "cleanup_failed":
                record["cleanup_failed"] = True
                return
            if event_kind in ("completed", "cancelled", "failed") and event.get("cleanup_confirmed") is True:
                record["terminal_kind"] = event_kind
                record["terminal_event"] = event
                self._confirmations.put(int(token))

    def _open_epoch(self, frame: int, context: dict[str, Any]) -> PCMOpenedStream:
        token = int(context["token"])
        permit: EpochPermit = context["permit"]
        with self._lock:
            record = self._record(token)
            record["worker_start_attempted"] = True
        try:
            auth = self._authorizer.authorization_for_stream_start(
                permit, project=self._project, base_dir=self._base_dir,
                placeholder_path=self._placeholder_path,
            )
            config = replace(self._config, start_frame=int(frame))
            handle = start_pcm_stream(
                self._project, decode_authorization=auth, config=config,
                sequence_id=self._authorizer.snapshot(self._grant).sequence_id,
                base_dir=self._base_dir, placeholder_path=self._placeholder_path,
                runtime_root=self._authorizer.runtime_closure.runtime_root,
            )
            plan = plan_audio_export(self._project, sequence_id=self._authorizer.snapshot(self._grant).sequence_id,
                                     base_dir=self._base_dir, check_files=True)
            expected_bytes = expected_pcm_sample_frames(plan.total_frames - int(frame), plan.fps_num,
                                                        plan.fps_den, plan.sample_rate) * 4
        except BaseException as exc:
            with self._lock:
                record["start_error"] = f"{type(exc).__name__}: {exc}"
            # No permit release here: without a real handle/lifecycle terminal we
            # cannot confirm that no Worker/resource survived the failed start.
            raise
        with self._lock:
            record["handle"] = handle
            record["worker_started"] = True
        return PCMOpenedStream(handle, expected_bytes)

    def request_play(self, frame: int) -> dict[str, Any]:
        """Acquire a permit and request a new real PCM epoch."""
        if self._controller._closed:
            raise PCMGrantError("playback_closed", "cannot request play on a closed production playback session")
        if self._controller.state == "cleanup_failed":
            raise PCMGrantError("cleanup_failed", "cannot request a new epoch while cleanup is unconfirmed")
        permit = self._authorizer.acquire_epoch(self._grant)
        # The next controller.request_play increments token exactly once before
        # launching the feeder synchronously in this call.
        token = self._controller.token + 1
        with self._lock:
            self._records[token] = {"permit": permit, "frame": int(frame), "handle": None,
                                    "ffplay_proc": None, "ffplay_started": False, "released": False}
        try:
            return self._controller.request_play(frame, context={"token": token, "permit": permit})
        except BaseException:
            with self._lock:
                self._records.pop(token, None)
            # request_play raised before returning; the base implementation did
            # not start a feeder in that path. Confirm the absence explicitly.
            evidence = CleanupEvidence(
                permit_id=permit.permit_id, worker_started=False, worker_exited=True,
                worker_returncode=None, reader_exited=True, coordinator_exited=True,
                ffplay_started=False, ffplay_exited=True, pipe_closed=True,
                handle_closed=True, lease_cleanup_ok=True, cleanup_error=None,
            )
            try:
                self._authorizer.release_permit(permit, evidence)
            except PCMGrantError:
                pass
            raise

    def cancel(self, reason: str = "cancel") -> int:
        return self._controller.cancel(reason)

    def _cleanup_evidence(self, record: dict[str, Any]) -> CleanupEvidence | None:
        handle = record.get("handle")
        if handle is None:
            return None
        result = handle.result
        if result is None:
            return None
        proc = record.get("ffplay_proc")
        return CleanupEvidence(
            permit_id=record["permit"].permit_id,
            worker_started=True,
            worker_exited=result.worker_exited is True,
            worker_returncode=result.worker_returncode,
            reader_exited=not handle._reader_thread.is_alive(),
            coordinator_exited=not handle._coord_thread.is_alive(),
            ffplay_started=proc is not None,
            ffplay_exited=True if proc is None else proc.poll() is not None,
            pipe_closed=result.pipe_closed is True,
            handle_closed=handle.closed is True,
            lease_cleanup_ok=result.lease_cleanup_ok is True,
            cleanup_error=result.cleanup_error,
        )

    def _drain_confirmations(self) -> None:
        while True:
            try:
                token = self._confirmations.get_nowait()
            except queue.Empty:
                return
            with self._lock:
                record = self._records.get(token)
                if record is None or record.get("terminal_event") is None:
                    continue
                if record.get("released"):
                    continue
                evidence = self._cleanup_evidence(record)
                if evidence is None:
                    record["release_blocked"] = "no recorded handle/terminal cleanup to confirm"
                    continue
                try:
                    self._authorizer.release_permit(record["permit"], evidence)
                except PCMGrantError as exc:
                    record["release_error"] = f"{exc.code}: {exc}"
                    continue
                record["released"] = True
                record["released_cleanup_kind"] = record.get("terminal_kind")

    def poll(self) -> list[dict[str, Any]]:
        """Main-thread coordinator: apply events, then release only confirmed permits."""
        events = self._controller.poll()
        self._drain_confirmations()
        return events

    def begin_close(self, timeout_s: float = 20.0) -> dict[str, Any]:
        return self._controller.begin_close(timeout_s=timeout_s)

    def close(self, timeout: float = 20.0) -> bool:
        ok = self._controller.close(timeout=timeout)
        self._drain_confirmations()
        return ok and all(record.get("released") is True for record in self._records.values())

    def revoke(self, *, reason: str = "playback_session_ended") -> Any:
        return self._authorizer.revoke(self._grant, reason=reason)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            records = [{
                "token": token, "frame": record["frame"], "permit_id": record["permit"].permit_id,
                "handle_present": record.get("handle") is not None,
                "terminal_kind": record.get("terminal_kind"), "released": record.get("released", False),
                "cleanup_failed": record.get("cleanup_failed", False),
                "release_error": record.get("release_error"),
                "release_blocked": record.get("release_blocked"), "start_error": record.get("start_error"),
            } for token, record in sorted(self._records.items())]
        return {"grant": self._authorizer.snapshot(self._grant).to_dict(),
                "controller": self._controller.snapshot(),
                "ffplay_executable": self._ffplay_executable, "epochs": records}


__all__ = ["ProductionPCMPlayback"]
