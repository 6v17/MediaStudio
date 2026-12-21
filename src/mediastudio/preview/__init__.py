"""Formal preview pipeline foundation (Phase 1.8.3-A).

The public surface is intentionally small: :class:`PreviewWorker` owns MLT
sessions on one QThread, while :class:`PreviewSessionCoordinator` owns the
main-thread transaction/session-generation protocol.  Nothing here is wired
into TimelineHost in Batch 1, and this package never imports experiments.
"""
from .contracts import PreviewFrame, PreviewTicket, TransactionState, ValidatedCandidate
from .coordinator import PreviewSessionCoordinator, PreviewWorkerError
from .worker import PreviewWorker

__all__ = [
    "PreviewFrame", "PreviewTicket", "PreviewWorkerError", "PreviewSessionCoordinator",
    "PreviewWorker", "TransactionState", "ValidatedCandidate",
]
