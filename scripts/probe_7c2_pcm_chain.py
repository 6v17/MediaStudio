#!/usr/bin/env python3
"""One-shot Windows probe of the existing 7C-2 continuous PCM chain.

This is a standalone prototype driver, not a pytest test and not an acceptance
runner. It builds either:

* s1: a deterministic one-track WAV plus its independent pure-Python PCM oracle;
* s2: the existing phase12 fixture, a validated silent H.264 placeholder, and
      the canonical compiler's full-WAV PCM as a separate-process-independent
      reference for this Worker-path probe.

It then runs the existing production supervisor/worker and consumes raw PCM
through PCMChunkReader on this thread. No Qt application is created. The Worker
never supplies the reference bytes.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import platform
import struct
import sys
import tempfile
import threading
import time
import traceback
import wave


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mediastudio.core.project import (  # noqa: E402
    Clip,
    FrameRate,
    MediaAsset,
    Project,
    ProjectSettings,
    Sequence,
    Track,
    TrackKind,
)
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export  # noqa: E402
from mediastudio.engines.mlt.audio_export_session import (  # noqa: E402
    AudioDecodeAuthorization,
    AudioExportSession,
    expected_pcm_sample_frames,
)
from mediastudio.engines.mlt.compiler import MltProjectCompiler  # noqa: E402
from mediastudio.engines.mlt.media_probe import probe_media  # noqa: E402
from mediastudio.engines.mlt.pcm_stream import (  # noqa: E402
    PCMStreamConfig,
    PCMStreamOutcome,
    PCMStreamState,
)


FPS = FrameRate(30, 1)
S1_TOTAL_FRAMES = 30
SAMPLE_RATE = 48_000
S1_EXPECTED_FRAMES = 48_000
S1_EXPECTED_BYTES = S1_EXPECTED_FRAMES * 4
READ_CHUNK_BYTES = 4_096
MAX_BUFFER_BYTES = 16_384
READ_TIMEOUT_SECONDS = 30.0

PHASE12_PROJECT = ROOT / "samples" / "phase12" / "phase12_demo.project.json"
PHASE12_PLACEHOLDER = ROOT / "samples" / "v1_base.mp4"
KNOWN_PHASE12_CANONICAL_SHA256 = (
    "22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653"
)


def build_oracle_pcm() -> bytes:
    """Pure-Python deterministic S1 PCM; neither MLT nor the Worker is involved."""
    out = bytearray()
    pack = struct.Struct("<hh").pack
    for i in range(S1_EXPECTED_FRAMES):
        left = ((i * 17 + 137) % 12_001) - 6_000
        right = ((i * 29 + 71) % 8_001) - 4_000
        out += pack(left, right)
    return bytes(out)


def write_fixture_wav(path: Path, oracle: bytes) -> dict:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(oracle)
    with wave.open(str(path), "rb") as wav:
        readback = wav.readframes(wav.getnframes())
        params = {
            "channels": wav.getnchannels(),
            "sample_width_bytes": wav.getsampwidth(),
            "sample_rate": wav.getframerate(),
            "sample_frames": wav.getnframes(),
        }
    if readback != oracle:
        raise RuntimeError("generated fixture WAV readback differs from the in-memory oracle")
    return params


def make_s1_project(source_path: Path) -> Project:
    asset = MediaAsset(
        id="probe_a1",
        name="probe deterministic S1 tone",
        path=str(source_path),
        duration_frames=S1_TOTAL_FRAMES,
        frame_rate=FPS,
        width=0,
        height=0,
        has_audio=True,
        kind="audio",
    )
    clip = Clip(
        id="probe_clip",
        asset_id=asset.id,
        timeline_start=0,
        source_in=0,
        source_out=S1_TOTAL_FRAMES,
    )
    track = Track(id="probe_audio_track", name="A1 probe", kind=TrackKind.AUDIO, clips=[clip])
    sequence = Sequence(
        id="probe_sequence",
        name="probe S1 sequence",
        frame_rate=FPS,
        width=1280,
        height=720,
        audio_sample_rate=SAMPLE_RATE,
        tracks=[track],
    )
    project = Project(
        id="probe_project",
        name="M2 S1 real Windows PCM probe",
        settings=ProjectSettings(frame_rate=FPS, audio_sample_rate=SAMPLE_RATE),
        media_assets=[asset],
        sequences=[sequence],
        active_sequence_id=sequence.id,
    )
    project.validate(check_files=True)
    return project


def load_phase12_project() -> Project:
    """Load the checked-in phase12 project and make its asset paths absolute."""
    base_dir = PHASE12_PROJECT.parent
    loaded = Project.load(PHASE12_PROJECT, check_files=False)
    assets = []
    for asset in loaded.media_assets:
        raw = Path(asset.path).expanduser()
        absolute = raw if raw.is_absolute() else (base_dir / raw).resolve()
        assets.append(replace(asset, path=str(absolute)))
    project = replace(loaded, media_assets=assets)
    project.validate(check_files=True)
    return project


def build_s2_canonical_oracle(project: Project, sequence_id: str) -> tuple[bytes, dict]:
    """Render canonical full-WAV reference before launching the Worker.

    This uses the separate canonical compiler path, not pcm_stream_worker or the
    S2 audio builder under test. The reference bytes stay in memory; the WAV is
    temporary. It must also match the historically recorded phase12 digest.
    """
    session = None
    with tempfile.TemporaryDirectory(prefix="mediastudio-m2-s2-oracle-") as temporary:
        reference = Path(temporary) / "phase12_canonical_reference.wav"
        try:
            session = MltProjectCompiler(preview_width=240).compile(
                project, sequence_id=sequence_id, base_dir=PHASE12_PROJECT.parent
            )
            session.export_audio_wav(reference)
            with wave.open(str(reference), "rb") as wav:
                params = {
                    "channels": wav.getnchannels(),
                    "sample_width_bytes": wav.getsampwidth(),
                    "sample_rate": wav.getframerate(),
                    "sample_frames": wav.getnframes(),
                }
                raw = wav.readframes(wav.getnframes())
            return raw, {
                "source": (
                    "canonical MltProjectCompiler full-WAV export rendered in this probe "
                    "process before starting the S2 audio Worker; Worker output is not used"
                ),
                "wav_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
                "wav_size_bytes": reference.stat().st_size,
                "wav": params,
            }
        finally:
            if session is not None:
                session.close()


def pcm_thread_names() -> list[str]:
    return sorted(
        thread.name
        for thread in threading.enumerate()
        if thread.name.startswith(("PCMReader-", "PCMCoord-"))
    )


def pcm_lease_names() -> set[str]:
    return {path.name for path in Path(tempfile.gettempdir()).glob("mediastudio-pcm-*")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One-shot 7C-2 PCM chain probe")
    parser.add_argument("--mode", choices=("s1", "s2"), default="s1")
    args = parser.parse_args(argv)
    mode = args.mode

    report: dict = {
        "probe": "scripts/probe_7c2_pcm_chain.py",
        "mode": mode,
        "python": sys.version,
        "executable": sys.executable,
        "platform": platform.platform(),
        "qt_imported_for_probe": "PySide6" in sys.modules,
    }
    handle = None
    result = None
    failure: dict | None = None
    oracle: bytes | None = None
    oracle_sha: str | None = None
    actual_bytes = 0
    report.update(
        {
            "oracle": None,
            "fixture": {},
            "config": {
                "max_buffer_bytes": MAX_BUFFER_BYTES,
                "read_chunk_bytes": READ_CHUNK_BYTES,
                "read_timeout_seconds": READ_TIMEOUT_SECONDS,
            },
            "timing_ms": {},
            "actual": {},
            "result": None,
            "cleanup": {},
            "checks": {},
        }
    )

    leases_before = pcm_lease_names()
    threads_before = pcm_thread_names()
    try:
        with tempfile.TemporaryDirectory(prefix=f"mediastudio-m2-{mode}-probe-") as temporary:
            fixture_dir = Path(temporary)
            if mode == "s1":
                oracle = build_oracle_pcm()
                oracle_sha = hashlib.sha256(oracle).hexdigest()
                report["oracle"] = {
                    "source": "pure-Python integer formula -> struct '<hh' little-endian stereo s16le; no MLT/Worker",
                    "bytes": len(oracle),
                    "sha256": oracle_sha,
                }
                report["fixture"] = {
                    "frames": S1_TOTAL_FRAMES,
                    "fps": "30/1",
                    "sample_rate": SAMPLE_RATE,
                    "channels": 2,
                    "sample_width_bytes": 2,
                    "expected_sample_frames": S1_EXPECTED_FRAMES,
                    "expected_pcm_bytes": S1_EXPECTED_BYTES,
                }
                source_path = fixture_dir / "oracle_source.wav"
                params = write_fixture_wav(source_path, oracle)
                report["fixture"]["wav"] = params
                report["fixture"]["wav_size_bytes"] = source_path.stat().st_size
                report["fixture"]["wav_sha256"] = hashlib.sha256(source_path.read_bytes()).hexdigest()
                project = make_s1_project(source_path)
                expected_plan_mode = "s1_audio_only"
                placeholder_path = None
                auth_profiles = ("pcm_s16le",)
                auth_basis = "M2 standalone S1 probe: deterministic WAV decoded by pinned MLT avformat"
            else:
                project = load_phase12_project()
                sequence = project.active_sequence
                if sequence is None:
                    raise RuntimeError("phase12 fixture has no active sequence")
                placeholder = PHASE12_PLACEHOLDER
                if not placeholder.is_file():
                    raise RuntimeError(f"phase12 placeholder is missing: {placeholder}")
                probe = probe_media(placeholder)
                if (
                    probe.video_codec != "h264"
                    or probe.has_audio
                    or probe.duration_frames < sequence.duration_frames
                    or probe.frame_rate != sequence.frame_rate
                ):
                    raise RuntimeError(f"placeholder contract mismatch: {probe!r}")
                report["fixture"] = {
                    "project_file": str(PHASE12_PROJECT),
                    "project_sha256": hashlib.sha256(PHASE12_PROJECT.read_bytes()).hexdigest(),
                    "project_id": project.id,
                    "sequence_id": sequence.id,
                    "sequence_name": sequence.name,
                    "frames": sequence.duration_frames,
                    "fps": f"{sequence.frame_rate.num}/{sequence.frame_rate.den}",
                    "sample_rate": sequence.audio_sample_rate,
                    "tracks": [
                        {
                            "id": track.id,
                            "kind": track.kind.value,
                            "enabled": track.enabled,
                            "clip_count": len(track.clips),
                        }
                        for track in sequence.tracks
                    ],
                }
                placeholder = placeholder.resolve()
                placeholder_path = placeholder
                report["fixture"]["placeholder"] = {
                    "path": str(placeholder),
                    "sha256": hashlib.sha256(placeholder.read_bytes()).hexdigest(),
                    "size_bytes": placeholder.stat().st_size,
                    "video_codec": probe.video_codec,
                    "has_audio": probe.has_audio,
                    "frame_rate": f"{probe.frame_rate.num}/{probe.frame_rate.den}",
                    "duration_frames": probe.duration_frames,
                }
                oracle, oracle_meta = build_s2_canonical_oracle(project, sequence.id)
                oracle_sha = hashlib.sha256(oracle).hexdigest()
                if oracle_sha != KNOWN_PHASE12_CANONICAL_SHA256:
                    raise RuntimeError(
                        f"canonical oracle sha {oracle_sha} != known phase12 reference "
                        f"{KNOWN_PHASE12_CANONICAL_SHA256}"
                    )
                report["oracle"] = {
                    **oracle_meta,
                    "bytes": len(oracle),
                    "sha256": oracle_sha,
                    "known_phase12_canonical_sha256_match": True,
                }
                report["fixture"]["expected_pcm_bytes"] = len(oracle)
                report["fixture"]["expected_sample_frames"] = len(oracle) // 4
                expected_plan_mode = "s2_video_placeholder"
                auth_profiles = ("phase12_aac_fixture_only",)
                auth_basis = (
                    "M2 standalone S2 probe: checked-in phase12 AAC fixtures under pinned MLT; "
                    "fixture-scoped only, not production AAC authorization"
                )

            plan = plan_audio_export(project, check_files=True)
            report["plan"] = {
                "mode": plan.mode.value,
                "reason": plan.reason.value,
                "plan_id": plan.plan_id,
                "total_frames": plan.total_frames,
                "sample_rate": plan.sample_rate,
                "audio_track_ids": list(plan.enabled_audio_track_ids),
                "video_track_ids": list(plan.enabled_video_track_ids),
            }
            if plan.mode.value != expected_plan_mode:
                raise RuntimeError(
                    f"fixture plan is {plan.mode.value}/{plan.reason.value}, expected {expected_plan_mode}"
                )
            planned_frames = expected_pcm_sample_frames(
                plan.total_frames - 0, plan.fps_num, plan.fps_den, plan.sample_rate
            )
            if oracle is None or planned_frames != len(oracle) // 4 or planned_frames * 4 != len(oracle):
                raise RuntimeError("independent oracle does not match the production plan")
            if mode == "s1" and planned_frames != S1_EXPECTED_FRAMES:
                raise RuntimeError("S1 oracle frame count does not match its fixture")

            authorization = AudioDecodeAuthorization(plan.plan_id, auth_profiles, auth_basis)
            report["authorization"] = {
                "plan_id": authorization.plan_id,
                "profiles": list(authorization.profiles),
                "basis": authorization.basis,
                "production_profile_verifier": False,
            }

            config = PCMStreamConfig(
                start_frame=0,
                max_buffer_bytes=MAX_BUFFER_BYTES,
                read_chunk_bytes=READ_CHUNK_BYTES,
            )
            digest = hashlib.sha256()
            chunks: list[int] = []
            first_chunk_at_ns: int | None = None
            eof_at_ns: int | None = None
            call_started_ns = time.perf_counter_ns()
            start_kwargs = {
                "decode_authorization": authorization,
                "config": config,
                "sequence_id": plan.sequence_id,
                "base_dir": PHASE12_PROJECT.parent if mode == "s2" else fixture_dir,
            }
            if mode == "s2":
                start_kwargs["placeholder_path"] = placeholder_path
            handle = AudioExportSession.start_pcm_stream(project, **start_kwargs)
            handle_returned_ns = time.perf_counter_ns()
            report["worker_pid_returned"] = handle.worker_pid

            while True:
                chunk = handle.reader.read_chunk(timeout=READ_TIMEOUT_SECONDS)
                now_ns = time.perf_counter_ns()
                if chunk == b"":
                    eof_at_ns = now_ns
                    break
                if first_chunk_at_ns is None:
                    first_chunk_at_ns = now_ns
                chunks.append(len(chunk))
                actual_bytes += len(chunk)
                digest.update(chunk)

            finish_started_ns = time.perf_counter_ns()
            result = handle.finish(timeout=READ_TIMEOUT_SECONDS)
            finish_returned_ns = time.perf_counter_ns()
            actual_sha = digest.hexdigest()
            report["actual"] = {
                "bytes": actual_bytes,
                "sha256": actual_sha,
                "chunk_count": len(chunks),
                "first_chunk_bytes": chunks[0] if chunks else None,
                "min_chunk_bytes": min(chunks) if chunks else None,
                "max_chunk_bytes": max(chunks) if chunks else None,
                "byte_equal": oracle is not None
                and actual_bytes == len(oracle)
                and digest.digest() == hashlib.sha256(oracle).digest(),
            }
            report["timing_ms"] = {
                "start_call_to_handle_return": (handle_returned_ns - call_started_ns) / 1_000_000,
                "start_call_to_first_nonempty_chunk": (
                    (first_chunk_at_ns - call_started_ns) / 1_000_000 if first_chunk_at_ns else None
                ),
                "handle_return_to_first_nonempty_chunk": (
                    (first_chunk_at_ns - handle_returned_ns) / 1_000_000 if first_chunk_at_ns else None
                ),
                "first_nonempty_chunk_to_eof": (
                    (eof_at_ns - first_chunk_at_ns) / 1_000_000
                    if first_chunk_at_ns is not None and eof_at_ns is not None
                    else None
                ),
                "start_call_to_eof": (
                    (eof_at_ns - call_started_ns) / 1_000_000 if eof_at_ns is not None else None
                ),
                "eof_to_finish_return": (
                    (finish_returned_ns - eof_at_ns) / 1_000_000 if eof_at_ns is not None else None
                ),
                "start_call_to_finish_return": (finish_returned_ns - call_started_ns) / 1_000_000,
            }
    except BaseException as exc:
        failure = {
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback_tail": traceback.format_exc()[-4000:],
        }
        try:
            if getattr(exc, "result", None) is not None:
                result = exc.result
            elif handle is not None:
                result = handle.result
        except BaseException:
            pass
    finally:
        close_started_ns = time.perf_counter_ns()
        close_error = None
        try:
            if handle is not None:
                handle.close(timeout=READ_TIMEOUT_SECONDS)
                result = handle.result if handle.result is not None else result
        except BaseException as exc:
            close_error = {
                "type": type(exc).__name__,
                "message": str(exc),
                "traceback_tail": traceback.format_exc()[-2000:],
            }
        close_returned_ns = time.perf_counter_ns()
        report["timing_ms"]["close_wait"] = (close_returned_ns - close_started_ns) / 1_000_000
        report["failure"] = failure
        report["close_error"] = close_error
        report["cleanup"] = {
            "handle_present": handle is not None,
            "handle_closed_property": None if handle is None else handle.closed,
            "reader_threads_before": threads_before,
            "reader_threads_after": pcm_thread_names(),
            "pcm_leases_before": sorted(leases_before),
            "pcm_leases_after": sorted(pcm_lease_names()),
            "new_pcm_lease_residue": sorted(pcm_lease_names() - leases_before),
        }
        if result is not None and oracle is not None:
            report["result"] = result.to_dict()
            report["checks"] = {
                "state_completed": result.state is PCMStreamState.COMPLETED,
                "outcome_completed": result.outcome is PCMStreamOutcome.COMPLETED,
                "no_failure": failure is None and close_error is None,
                "expected_bytes_equal_oracle": result.expected_pcm_bytes == len(oracle),
                "delivered_bytes_equal_oracle": result.delivered_pcm_bytes == len(oracle),
                "consumed_bytes_equal_oracle": result.consumed_pcm_bytes == len(oracle),
                "actual_bytes_equal_oracle": actual_bytes == len(oracle),
                "actual_sha256_equal_oracle": report["actual"].get("sha256") == oracle_sha,
                "byte_equal_oracle": report["actual"].get("byte_equal") is True,
                "no_excess": result.observed_excess_bytes == 0,
                "no_discard": result.discarded_buffer_bytes == 0,
                "buffer_within_cap": result.peak_buffer_bytes <= MAX_BUFFER_BYTES,
                "worker_exited": result.worker_exited is True,
                "worker_rc_zero": result.worker_returncode == 0,
                "consumer_run_rc_zero": result.consumer_run_rc == 0,
                "consumer_stop_called": result.consumer_stop_called is True,
                "worker_cleanup_verified": result.worker_cleanup_verified is True,
                "reader_exited": result.reader_exited is True,
                "pipe_closed": result.pipe_closed is True,
                "lease_cleanup_ok": result.lease_cleanup_ok is True,
                "cleanup_error_none": result.cleanup_error is None,
                "threads_gone": not report["cleanup"]["reader_threads_after"],
                "no_new_lease_residue": not report["cleanup"]["new_pcm_lease_residue"],
                "handle_closed_true": report["cleanup"]["handle_closed_property"] is True,
                "forced_terminated_false": result.forced_terminated is False,
            }
            if mode == "s2":
                report["checks"]["oracle_sha256_is_known_phase12_reference"] = (
                    oracle_sha == KNOWN_PHASE12_CANONICAL_SHA256
                )
        report["all_probe_checks_ok"] = bool(
            result is not None
            and oracle is not None
            and report["checks"]
            and all(report["checks"].values())
        )

    report["qt_imported_for_probe"] = "PySide6" in sys.modules
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("all_probe_checks_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
