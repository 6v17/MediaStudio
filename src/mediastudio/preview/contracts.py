"""Small, serializable contracts shared by the formal preview worker/coordinator."""
from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from typing import Any


class TransactionState(str, Enum):
    IDLE = "idle"
    PENDING = "pending"
    VALIDATING = "validating"
    COMMITTED = "committed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    WORKER_ERROR = "worker_error"
    CLOSING = "closing"


@dataclass(frozen=True)
class PreviewTicket:
    job_id: int
    generation: int
    sequence_id: str
    revision: int
    epoch: int
    frame: int
    requested_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id, "generation": self.generation, "sequence_id": self.sequence_id,
            "revision": self.revision, "epoch": self.epoch, "frame": self.frame, "requested_at": self.requested_at,
        }


@dataclass(frozen=True)
class PreviewFrame:
    """A fully encoded Qt-PNG data URL produced only on the preview worker thread."""
    ticket: PreviewTicket
    data_url: str
    width: int
    height: int
    rgba_sha256: str
    png_sha256: str
    png_bytes: int
    render_ms: float
    png_encode_ms: float
    base64_ms: float
    total_ms: float
    worker_thread_id: int
    encoder: str = "qt"

    def to_envelope(self) -> dict[str, Any]:
        return {"ticket": self.ticket.to_dict(), "data_url": self.data_url, "width": self.width, "height": self.height, "encoder": self.encoder}


@dataclass(frozen=True)
class ValidatedCandidate:
    """Commit descriptor passed synchronously to the Host callback after validation."""
    operation_id: int
    base_revision: int
    candidate_revision: int
    generation: int
    sequence_id: str
    validation_frame: int
    worker_thread_id: int
    validation_render_ms: float
    validation_total_ms: float
    preview_failed: bool = False
    preview_error: str | None = None
