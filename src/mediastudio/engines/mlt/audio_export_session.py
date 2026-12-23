"""Phase 1.8.4-7C-1: independent one-shot audio export session.

The session takes ownership of a graph produced by the production S1/S2
builder and owns its MLT Consumer lifecycle. It provides only an atomic WAV
render used to establish that lifecycle boundary. Continuous PCM stdout,
backpressure, Seek epochs, workers, Feeder/Host integration and caching belong
to later batches and are intentionally absent here.

Every render requires an explicit plan-bound decode-profile attestation. The
7A structural plan is not render authorization and this module never opens a
codec allowlist because a correctness matrix passed.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import gc
import os
from pathlib import Path
import threading
import wave
from typing import Any

from mediastudio.engines.mlt.audio_export_s1 import S1AudioGraph
from mediastudio.engines.mlt.audio_export_s2 import S2AudioGraph


class AudioExportSessionError(RuntimeError):
    """Base error for the independent audio export session."""


class AudioExportSessionStateError(AudioExportSessionError):
    """Operation is invalid for the current session state."""


class AudioExportAuthorizationError(AudioExportSessionError):
    """The required explicit decode-profile runtime authorization is absent/invalid."""


class AudioExportRenderError(AudioExportSessionError):
    """Consumer setup/render/publish failed before a valid result was published."""


class AudioExportCompletenessError(AudioExportRenderError):
    """Expected sample count is not exactly computable or rendered PCM is incomplete."""


class AudioExportCancelled(AudioExportSessionError):
    """Stop was requested while the one-shot WAV render was in progress."""


class AudioExportSessionState(str, Enum):
    READY = "ready"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    CLOSED = "closed"


@dataclass(frozen=True)
class AudioDecodeAuthorization:
    """Explicit caller attestation for one plan; not proof or a security token.

    A future production profile verifier must mint these only after checking the
    actual media/decoder profiles. 7C-1 tests mint fixture-scoped attestations.
    AAC or other unverified profiles are never authorized by the planner or by
    a passing graph test alone.
    """

    plan_id: str
    profiles: tuple[str, ...]
    basis: str

    def __post_init__(self) -> None:
        if type(self.plan_id) is not str or not self.plan_id:
            raise ValueError("plan_id must be a non-empty string")
        if isinstance(self.profiles, (str, bytes)):
            raise TypeError("profiles must be an iterable of profile strings, not a single string")
        try:
            profiles = tuple(self.profiles)
        except TypeError as exc:
            raise TypeError("profiles must be a non-empty iterable of strings") from exc
        if not profiles or any(type(p) is not str or not p for p in profiles):
            raise ValueError("profiles must contain non-empty strings")
        if type(self.basis) is not str or not self.basis:
            raise ValueError("basis must be non-empty string")
        object.__setattr__(self, "profiles", profiles)


@dataclass(frozen=True)
class AudioExportResult:
    plan_id: str
    graph_kind: str
    output_path: str
    sample_rate: int
    channels: int
    sample_width_bytes: int
    sample_frames: int
    authorized_profiles: tuple[str, ...]
    authorization_basis: str

    @property
    def pcm_bytes(self) -> int:
        return self.sample_frames * self.channels * self.sample_width_bytes

    def to_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id, "graph_kind": self.graph_kind, "output_path": self.output_path,
            "sample_rate": self.sample_rate, "channels": self.channels, "sample_width_bytes": self.sample_width_bytes,
            "sample_frames": self.sample_frames, "pcm_bytes": self.pcm_bytes,
            "authorized_profiles": list(self.authorized_profiles), "authorization_basis": self.authorization_basis,
        }


def expected_pcm_sample_frames(total_frames: int, fps_num: int, fps_den: int, sample_rate: int) -> int:
    """Return exact expected PCM sample frames using rational/integer arithmetic only.

    MLT's WAV duration must be exactly representable on the sample grid. If the
    rational result is fractional, rounding would guess at the writer's boundary
    policy, so completeness cannot be established reliably and the session must
    refuse publication rather than accept a near count.
    """

    for name, value in (("total_frames", total_frames), ("fps_num", fps_num), ("fps_den", fps_den), ("sample_rate", sample_rate)):
        if type(value) is not int or value <= 0:
            raise AudioExportCompletenessError(f"{name} must be a positive int for exact sample-frame calculation")
    numerator = total_frames * sample_rate * fps_den
    frames, remainder = divmod(numerator, fps_num)
    if remainder != 0:
        raise AudioExportCompletenessError(
            f"expected PCM sample frames are not an exact integer: {total_frames}*{sample_rate}*{fps_den}/{fps_num} has remainder {remainder}"
        )
    if frames <= 0:
        raise AudioExportCompletenessError("expected PCM sample frames must be positive")
    return frames


class AudioExportSession:
    """Owns one S1/S2 graph and at most one one-shot WAV Consumer lifecycle.

    State transitions are protected by a re-entrant lock. ``stop`` is intended
    to be callable from another thread while the blocking Consumer.run is in
    progress; render/close ownership otherwise stays with one caller thread.
    A session is single-use: a second render is rejected. Create a new
    session/graph for a later epoch (the 7C-2 integration will do that).
    """

    def __init__(self, graph: S1AudioGraph | S2AudioGraph) -> None:
        if not isinstance(graph, (S1AudioGraph, S2AudioGraph)):
            raise TypeError("AudioExportSession requires S1AudioGraph or S2AudioGraph")
        if graph.closed:
            raise AudioExportSessionError("cannot adopt a closed audio graph")
        self._graph: S1AudioGraph | S2AudioGraph | None = graph
        self._state = AudioExportSessionState.READY
        self._consumer: Any = None
        self._stop_requested = False
        self._lock = threading.RLock()

    @property
    def state(self) -> AudioExportSessionState:
        with self._lock:
            return self._state

    @property
    def closed(self) -> bool:
        return self.state is AudioExportSessionState.CLOSED

    @property
    def consumer_attached(self) -> bool:
        with self._lock:
            return self._consumer is not None

    @property
    def stop_requested(self) -> bool:
        with self._lock:
            return self._stop_requested

    @property
    def info(self):
        graph = self._graph
        if graph is None:
            raise AudioExportSessionStateError("audio export session is closed")
        return graph.info

    @property
    def plan(self):
        graph = self._graph
        if graph is None:
            raise AudioExportSessionStateError("audio export session is closed")
        return graph.plan

    def render_wav(self, output_path: str | os.PathLike[str], *, decode_authorization: AudioDecodeAuthorization | None = None) -> AudioExportResult:
        """Render the whole graph once to a validated WAV, publishing atomically.

        No stdout/pipe support exists in 7C-1. Authorization is checked before a
        Consumer is created or an output partial path is touched.
        """

        output = Path(output_path).expanduser().resolve()
        with self._lock:
            if self._state is not AudioExportSessionState.READY:
                raise AudioExportSessionStateError(f"render_wav requires READY session, got {self._state.value}")
            graph = self._graph
            assert graph is not None
            if decode_authorization is None:
                raise AudioExportAuthorizationError("decode_profile_authorized is required before creating a Consumer")
            if not isinstance(decode_authorization, AudioDecodeAuthorization):
                raise AudioExportAuthorizationError("decode_authorization must be an AudioDecodeAuthorization")
            if decode_authorization.plan_id != graph.plan.plan_id:
                raise AudioExportAuthorizationError("decode authorization is bound to a different plan_id")
            if output.suffix.lower() != ".wav":
                raise AudioExportRenderError("7C-1 AudioExportSession renders .wav only; continuous PCM stdout is not implemented")
            # Mark RUNNING before creating native state so close cannot race a render.
            self._state = AudioExportSessionState.RUNNING
            self._stop_requested = False
            self._consumer = None
        try:
            expected_frames = expected_pcm_sample_frames(
                graph.info.total_frames, graph.info.fps_num, graph.info.fps_den, graph.info.audio_sample_rate,
            )
            output.parent.mkdir(parents=True, exist_ok=True)
        except AudioExportSessionError:
            with self._lock:
                self._state = AudioExportSessionState.FAILED
            raise
        except Exception as exc:
            with self._lock:
                self._state = AudioExportSessionState.FAILED
            raise AudioExportRenderError(f"output directory unavailable: {exc}") from exc
        partial = output.with_name(f".{output.stem}.{os.getpid()}.{id(self):x}.partial.wav")
        consumer = None
        try:
            try:
                partial.unlink()
            except FileNotFoundError:
                pass
            mlt = graph._mlt
            consumer = mlt.Consumer(graph._profile, "avformat")
            if not consumer.is_valid():
                raise AudioExportRenderError("MLT avformat Consumer is unavailable")
            with self._lock:
                self._consumer = consumer
                stopped = self._stop_requested
            if stopped:
                raise AudioExportCancelled("stop requested before Consumer setup completed")
            properties = {"target": str(partial), "format": "wav", "acodec": "pcm_s16le", "ar": str(graph.info.audio_sample_rate), "ac": "2", "vn": "1", "real_time": "-1"}
            for key, value in properties.items():
                if consumer.set(key, value) != 0:
                    raise AudioExportRenderError(f"Consumer rejected property {key}={value!r}")
            graph._tractor.set_speed(1.0)
            graph._tractor.seek(0)
            if consumer.connect(graph._tractor) != 0:
                raise AudioExportRenderError("Consumer could not connect to the S1/S2 graph")
            with self._lock:
                if self._stop_requested:
                    raise AudioExportCancelled("stop requested before render started")
            rc = int(consumer.run())
            with self._lock:
                stopped = self._stop_requested
            if stopped:
                raise AudioExportCancelled("stop requested during one-shot render")
            if rc != 0:
                raise AudioExportRenderError(f"Consumer.run returned {rc}")
            if not partial.is_file() or partial.stat().st_size <= 44:
                raise AudioExportRenderError("Consumer produced no usable WAV output")
            with wave.open(str(partial), "rb") as wav:
                channels, width, rate = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
                frames = wav.getnframes()
                if (channels, width, rate) != (2, 2, graph.info.audio_sample_rate) or frames <= 0:
                    raise AudioExportRenderError(f"rendered WAV contract mismatch: channels={channels}, width={width}, rate={rate}, frames={frames}")
                if frames != expected_frames:
                    raise AudioExportCompletenessError(f"rendered WAV sample_frames {frames} != expected {expected_frames}")
                expected_payload_bytes = expected_frames * channels * width
                payload_bytes = 0
                while True:
                    block = wav.readframes(65536)
                    if not block:
                        break
                    payload_bytes += len(block)
                if payload_bytes != expected_payload_bytes:
                    raise AudioExportCompletenessError(
                        f"rendered WAV PCM payload incomplete/mismatched: available {payload_bytes} bytes != expected {expected_payload_bytes} (declared_frames={frames}, expected_frames={expected_frames})"
                    )
            os.replace(partial, output)
            result = AudioExportResult(
                plan_id=graph.plan.plan_id, graph_kind=graph.info.graph_kind, output_path=str(output),
                sample_rate=rate, channels=channels, sample_width_bytes=width, sample_frames=frames,
                authorized_profiles=decode_authorization.profiles, authorization_basis=decode_authorization.basis,
            )
            with self._lock:
                self._state = AudioExportSessionState.COMPLETED
                self._consumer = None
            return result
        except AudioExportCancelled:
            with self._lock:
                self._state = AudioExportSessionState.CANCELLED
                self._consumer = None
            raise
        except BaseException as exc:
            with self._lock:
                self._state = AudioExportSessionState.FAILED
                self._consumer = None
            if isinstance(exc, AudioExportSessionError):
                raise
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise AudioExportRenderError(f"audio export failed: {type(exc).__name__}: {exc}") from exc
        finally:
            if consumer is not None:
                try:
                    consumer.stop()
                except Exception:
                    pass
                consumer = None
            try:
                partial.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass
            gc.collect()

    def stop(self) -> bool:
        """Request cancellation of the active one-shot render; no-op otherwise.

        Returns True when a running render was signalled. The signal is checked
        before/after run, and the blocking owner is responsible for observing
        the terminal CANCELLED/FAILED state. 7C-2 will add pipe-aware stop/EOF.
        """

        with self._lock:
            if self._state is not AudioExportSessionState.RUNNING:
                return False
            self._stop_requested = True
            consumer = self._consumer
        if consumer is not None:
            try:
                consumer.stop()
            except Exception:
                pass
        return True

    def close(self) -> None:
        """Release graph/native state after render; idempotent."""

        with self._lock:
            if self._state is AudioExportSessionState.CLOSED:
                return
            if self._state is AudioExportSessionState.RUNNING:
                raise AudioExportSessionStateError("cannot close while rendering; call stop, wait for terminal state, then close")
            graph = self._graph
            self._graph = None
            self._state = AudioExportSessionState.CLOSED
            self._consumer = None
        if graph is not None:
            graph.close()
        gc.collect()

    @classmethod
    def start_pcm_stream(
        cls,
        project,
        *,
        decode_authorization: AudioDecodeAuthorization | None,
        config=None,
        sequence_id: str | None = None,
        base_dir: str | os.PathLike[str] | None = None,
        placeholder_path: str | os.PathLike[str] | None = None,
        policy=None,
        runtime_root: str | os.PathLike[str] | None = None,
    ):
        """Launch a fresh producer process for one continuous PCM epoch.

        This is a class-level launcher, not an operation on an existing native
        graph-owning instance. See pcm_stream.PCMStreamHandle/PCMChunkReader.
        """

        from mediastudio.engines.mlt.pcm_stream import start_pcm_stream

        return start_pcm_stream(
            project, decode_authorization=decode_authorization, config=config,
            sequence_id=sequence_id, base_dir=base_dir, placeholder_path=placeholder_path, policy=policy,
            runtime_root=runtime_root,
        )

    def __enter__(self) -> AudioExportSession:
        if self.closed:
            raise AudioExportSessionStateError("cannot enter a closed audio export session")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.closed:
            self.close()


__all__ = [
    "AudioDecodeAuthorization", "AudioExportAuthorizationError", "AudioExportCancelled", "AudioExportCompletenessError", "AudioExportRenderError",
    "AudioExportResult", "AudioExportSession", "AudioExportSessionError", "AudioExportSessionState",
    "AudioExportSessionStateError", "expected_pcm_sample_frames",
]
