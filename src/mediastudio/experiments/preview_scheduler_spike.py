"""Phase 1.8.2 Step 2 — independent bounded latest-wins preview scheduler spike.

NOT used by TimelineHost/TimelineWindow. This scheduler only decides which frame
request is allowed to reach a backend and whether a returned result is still
current for the simulated view. It does not render, encode, transmit or mutate
the canonical project/playhead authority.
"""
from __future__ import annotations
from collections import Counter
from dataclasses import dataclass, asdict
import json
import threading
import time
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal


@dataclass(frozen=True)
class PreviewRequest:
    job_id: int
    generation: int
    sequence_id: str
    revision: int
    epoch: int
    frame: int
    requested_at: float

    def ticket(self) -> dict[str, Any]:
        return asdict(self)


class PreviewSchedulerSpike(QObject):
    """Main-thread-only state machine for a bounded preview experiment.

    At most one request is handed to the backend and at most one newest request
    waits behind it. Correctness is decided by token fields, never by arrival
    timing. The real project/revision/playhead remain outside this experiment.
    """

    accepted = Signal(str)
    rejected = Signal(str)
    dispatched = Signal(str)
    pauseSettled = Signal(str)
    backendFailed = Signal(str)

    def __init__(
        self,
        send_request: Callable[[PreviewRequest], None],
        *,
        sequence_id: str = "seq_spike",
        revision: int = 1,
        max_lag_frames: int | None = None,
        retain_results: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.main_thread_id = threading.get_native_id()
        self._send_request = send_request
        self.max_lag_frames = max_lag_frames
        self.retain_results = retain_results
        self.closed = False
        self.sequence_id = sequence_id
        self.revision = revision
        self.generation = 1
        self.epoch = 1
        self.mode = "idle"  # idle | playing | paused
        self.in_flight: PreviewRequest | None = None
        self.pending_latest: PreviewRequest | None = None
        self.last_requested_frame: int | None = None
        self.last_accepted: dict[str, Any] | None = None
        self._last_accepted_by_epoch: tuple[int, int] | None = None
        self._next_job_id = 0
        self.pause_target: int | None = None
        self.pause_settled = True
        self.counters: Counter[str] = Counter()
        self.rejections: list[dict[str, Any]] = []
        self.acceptances: list[dict[str, Any]] = []
        self._max_in_flight = 0
        self._max_pending_latest = 0

    # -- context / epochs ---------------------------------------------------
    def switch_context(self, sequence_id: str, revision: int) -> None:
        """Revision/sequence change invalidates every old ticket and pending request."""
        if self.closed:
            raise RuntimeError("scheduler is closed")
        self.generation += 1
        self.epoch += 1
        self.sequence_id = sequence_id
        self.revision = revision
        self.mode = "idle"
        self._discard_pending("context_switch")
        self.last_requested_frame = None
        self.pause_target = None
        self.pause_settled = True
        # in_flight is deliberately left occupied until the backend returns it;
        # no second request can be sent concurrently and its result is stale.

    def begin_play(self, initial_frame: int | None = None) -> None:
        self._require_open()
        self.mode = "playing"
        self.epoch += 1
        self._discard_pending("begin_play")
        self.last_requested_frame = None
        self.pause_target = None
        self.pause_settled = True
        if initial_frame is not None:
            self.tick(initial_frame)

    def tick(self, frame: int) -> bool:
        """A playback clock update; ignored when the simulated state is not playing."""
        self._require_open()
        if self.mode != "playing":
            self.counters["ticks_ignored_not_playing"] += 1
            return False
        return self._request(frame)

    def seek(self, frame: int) -> bool:
        """New view epoch; old in-flight results can no longer be accepted."""
        self._require_open()
        if self.mode == "idle":
            self.mode = "paused"
        self.epoch += 1
        self._discard_pending("seek")
        self.last_requested_frame = None
        if self.mode == "paused":
            self.pause_target = self._check_frame(frame)
            self.pause_settled = False
        return self._request(frame)

    def pause(self, frozen_frame: int) -> None:
        """Freeze the authoritative position, invalidate old results, demand settle frame."""
        self._require_open()
        frame = self._check_frame(frozen_frame)
        self.mode = "paused"
        self.pause_target = frame
        self.pause_settled = False
        self.epoch += 1
        self._discard_pending("pause")
        self.last_requested_frame = None
        self._request(frame)

    # -- request scheduling -------------------------------------------------
    def _require_open(self) -> None:
        if self.closed:
            raise RuntimeError("scheduler is closed")

    @staticmethod
    def _check_frame(frame: int) -> int:
        if not isinstance(frame, int) or isinstance(frame, bool) or frame < 0:
            raise ValueError("frame must be a non-negative integer")
        return frame

    def _discard_pending(self, reason: str) -> None:
        if self.pending_latest is not None:
            self.counters[f"pending_discarded_{reason}"] += 1
            self.pending_latest = None

    def _request(self, frame: int) -> bool:
        frame = self._check_frame(frame)
        if self.last_requested_frame is not None:
            if frame == self.last_requested_frame:
                self.counters["duplicate_tick_suppressed"] += 1
                return False
            if frame < self.last_requested_frame:
                self.counters["out_of_order_tick_ignored"] += 1
                return False
        request = PreviewRequest(
            job_id=self._next_job_id, generation=self.generation, sequence_id=self.sequence_id,
            revision=self.revision, epoch=self.epoch, frame=frame, requested_at=time.perf_counter(),
        )
        self._next_job_id += 1
        self.last_requested_frame = frame
        if self.pending_latest is not None:
            self.counters["pending_overwritten"] += 1
        self.pending_latest = request
        self.counters["requests_enqueued"] += 1
        self._max_pending_latest = max(self._max_pending_latest, int(self.pending_latest is not None))
        self._pump()
        return True

    def _pump(self) -> None:
        if self.closed or self.in_flight is not None or self.pending_latest is None:
            return
        request = self.pending_latest
        self.pending_latest = None
        self.in_flight = request
        self._max_in_flight = max(self._max_in_flight, 1)
        self.counters["requests_dispatched"] += 1
        self.dispatched.emit(json.dumps(request.ticket()))
        try:
            self._send_request(request)
        except Exception as exc:
            self._in_flight_received(request.ticket(), None, f"backend_send_failed: {type(exc).__name__}: {exc}")

    # -- result gate --------------------------------------------------------
    def _reject(self, reason: str, ticket: dict[str, Any] | None, *, counts_as_inflight_release: bool = False) -> None:
        self.counters[f"rejected_{reason}"] += 1
        entry = {"reason": reason, "ticket": ticket, "backend_released": counts_as_inflight_release}
        self.rejections.append(entry)
        self.rejected.emit(json.dumps(entry))

    def _validity_reason(self, request: PreviewRequest, ticket: dict[str, Any], result: dict[str, Any]) -> str | None:
        if self.closed:
            return "closed"
        if ticket.get("sequence_id") != self.sequence_id or request.sequence_id != self.sequence_id:
            return "wrong_sequence"
        if ticket.get("revision") != self.revision or request.revision != self.revision:
            return "wrong_revision"
        if ticket.get("generation") != self.generation or request.generation != self.generation:
            return "wrong_generation"
        if ticket.get("epoch") != self.epoch or request.epoch != self.epoch:
            return "wrong_epoch"
        if self.mode not in ("playing", "paused"):
            return "inactive_mode"
        if ticket.get("frame") != request.frame:
            return "ticket_frame_changed"
        if ticket.get("job_id") != request.job_id:
            return "wrong_job"
        if result.get("frame") != ticket.get("frame"):
            return "result_ticket_frame_mismatch"
        if self._last_accepted_by_epoch is not None:
            last_epoch, last_frame = self._last_accepted_by_epoch
            if last_epoch == self.epoch and ticket["frame"] <= last_frame:
                return "duplicate_or_older_frame"
        if self.max_lag_frames is not None and self.mode == "playing" and self.last_requested_frame is not None:
            if self.last_requested_frame - ticket["frame"] > self.max_lag_frames:
                return "too_late"
        return None

    def on_result(self, ticket: dict[str, Any], result: dict[str, Any]) -> bool:
        """Backend result entry. Returns True only when the frame was accepted."""
        active = self.in_flight
        if active is None:
            self._reject("no_active_inflight", ticket)
            return False
        # A result for an older job must not release the active newer job.
        if ticket.get("job_id") != active.job_id:
            self._reject("wrong_job", ticket)
            return False
        self.in_flight = None
        reason = self._validity_reason(active, ticket, result)
        if reason is None and ticket != active.ticket():
            reason = "ticket_changed"
        if reason is not None:
            self._reject(reason, ticket, counts_as_inflight_release=True)
            self._pump()
            return False
        frame = int(ticket["frame"])
        envelope = {"ticket": ticket, "result": result}
        if self.retain_results:
            stored = envelope
        else:
            stored = {"ticket": ticket, "result": {key: value for key, value in result.items() if key != "data_url"}, "data_url_retained": False}
        self.last_accepted = stored
        self._last_accepted_by_epoch = (ticket["epoch"], frame)
        self.acceptances.append(stored)
        self.counters["results_accepted"] += 1
        self.accepted.emit(json.dumps(envelope))
        if self.mode == "paused" and self.pause_target == frame and not self.pause_settled:
            self.pause_settled = True
            self.counters["pause_settled"] += 1
            self.pauseSettled.emit(json.dumps({"epoch": self.epoch, "frame": frame, "ticket": ticket}))
        self._pump()
        return True

    def _in_flight_received(self, ticket: dict[str, Any], result: dict[str, Any] | None, error: str | None = None) -> None:
        if error is not None:
            self.on_backend_error(ticket, error)
        elif result is not None:
            self.on_result(ticket, result)

    def on_backend_error(self, ticket: dict[str, Any], message: str) -> None:
        active = self.in_flight
        if active is None:
            self._reject("backend_error_without_inflight", ticket)
            return
        if ticket.get("job_id") != active.job_id:
            self._reject("backend_error_for_old_job", ticket)
            return
        self.in_flight = None
        self._reject("backend_error", ticket, counts_as_inflight_release=True)
        self.backendFailed.emit(json.dumps({"ticket": ticket, "message": message}))
        self._pump()

    def close(self) -> None:
        if self.closed:
            return
        self._discard_pending("close")
        self.closed = True
        self.mode = "idle"
        self.pause_settled = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "mode": self.mode, "closed": self.closed,
            "context": {"generation": self.generation, "sequence_id": self.sequence_id, "revision": self.revision, "epoch": self.epoch},
            "in_flight": self.in_flight.ticket() if self.in_flight is not None else None,
            "pending_latest": self.pending_latest.ticket() if self.pending_latest is not None else None,
            "max_in_flight_observed": self._max_in_flight, "max_pending_latest_observed": self._max_pending_latest,
            "last_requested_frame": self.last_requested_frame,
            "last_accepted": self.last_accepted,
            "pause": {"target_frame": self.pause_target, "settled": self.pause_settled},
            "counters": dict(self.counters), "rejections": self.rejections,
        }
