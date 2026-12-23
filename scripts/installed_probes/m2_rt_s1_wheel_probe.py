#!/usr/bin/env python3
"""M2-RT-S1: installed-wheel S1 PCM Worker -> PCMChunkReader -> ffplay stdin.

External installed-state diagnostic driver only. No repository source is put on
sys.path. A 30-second deterministic stereo WAV is rendered by the existing S1
Worker; a single writer thread owns PCMChunkReader and uses natural blocking
stdin backpressure to ffplay. Device-level underrun and audibility are not
measured. This script does not modify MediaStudio or start the UI.
"""
from __future__ import annotations

import argparse
from array import array
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import wave


DEPLOY_ROOT = Path(__file__).resolve().parent
SITE_PACKAGES = Path(sys.prefix).resolve() / "Lib" / "site-packages"
DEFAULT_OUT = DEPLOY_ROOT / "m2_rt_s1_result.json"

# Import only from the installed wheel. Do not mutate sys.path in this driver.
import mediastudio  # noqa: E402
import importlib.metadata as metadata  # noqa: E402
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
from mediastudio.engines.mlt import pcm_stream  # noqa: E402
from mediastudio.engines.mlt.pcm_stream import (  # noqa: E402
    PCMStreamConfig,
    PCMStreamOutcome,
    PCMStreamState,
)


FPS_NUM = 30
FPS_DEN = 1
TOTAL_FRAMES = 30 * FPS_NUM  # 30 seconds at 30 fps
SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_WIDTH = 2
BYTES_PER_SAMPLE_FRAME = CHANNELS * SAMPLE_WIDTH
EXPECTED_SAMPLE_FRAMES = 30 * SAMPLE_RATE
EXPECTED_PCM_BYTES = EXPECTED_SAMPLE_FRAMES * BYTES_PER_SAMPLE_FRAME
READ_CHUNK_BYTES = 32_768
MAX_BUFFER_BYTES = 384_000
PREBUFFER_TARGET_BYTES = 96_000
PREBUFFER_TIMEOUT_S = 30.0
READ_TIMEOUT_S = 30.0
FFPLAY_TIMEOUT_S = 55.0
FFPLAY_VOLUME = 20
POLL_INTERVAL_S = 0.03
POLL_BUFFER_INTERVAL_S = 0.001
FFPLAY_BASE_ARGS = ("-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit", "-volume", str(FFPLAY_VOLUME), "-i", "pipe:0")


def build_oracle_pcm() -> bytes:
    """Deterministic, independent from MLT/Worker: L=220Hz, R=330Hz, s16le."""
    samples = array("h")
    append = samples.append
    for i in range(EXPECTED_SAMPLE_FRAMES):
        phase = 2.0 * math.pi * i / SAMPLE_RATE
        left = int(2_200.0 * math.sin(phase * 220.0))
        right = int(1_600.0 * math.sin(phase * 330.0))
        append(left)
        append(right)
    return samples.tobytes()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(4 * 1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def clean_stderr(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).strip()


def write_fixture_wav(path: Path, oracle: bytes) -> dict:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(oracle)
    with wave.open(str(path), "rb") as wav:
        params = {
            "channels": wav.getnchannels(),
            "sample_width_bytes": wav.getsampwidth(),
            "sample_rate": wav.getframerate(),
            "sample_frames": wav.getnframes(),
        }
        readback = wav.readframes(wav.getnframes())
    if readback != oracle:
        raise RuntimeError("fixture WAV readback differs from the independent Oracle")
    return {
        **params,
        "wav_bytes": path.stat().st_size,
        "wav_sha256": sha256_file(path),
        "pcm_bytes": len(readback),
        "pcm_sha256": hashlib.sha256(readback).hexdigest(),
        "byte_equal_to_oracle": readback == oracle,
    }


def make_project(source_path: Path) -> Project:
    fps = FrameRate(FPS_NUM, FPS_DEN)
    asset = MediaAsset(
        id="probe_a1",
        name="M2 RT-S1 deterministic 30-second audio",
        path=str(source_path),
        duration_frames=TOTAL_FRAMES,
        frame_rate=fps,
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
        source_out=TOTAL_FRAMES,
    )
    track = Track(id="probe_audio_track", name="A1 RT-S1 probe", kind=TrackKind.AUDIO, clips=[clip])
    sequence = Sequence(
        id="probe_sequence",
        name="M2 RT-S1 sequence",
        frame_rate=fps,
        width=1280,
        height=720,
        audio_sample_rate=SAMPLE_RATE,
        tracks=[track],
    )
    project = Project(
        id="probe_project",
        name="M2 installed-wheel RT-S1 PCM playback probe",
        settings=ProjectSettings(frame_rate=fps, audio_sample_rate=SAMPLE_RATE),
        media_assets=[asset],
        sequences=[sequence],
        active_sequence_id=sequence.id,
    )
    project.validate(check_files=True)
    return project


def inspect_ffplay() -> tuple[dict, Path]:
    which = shutil.which("ffplay")
    if not which:
        raise FileNotFoundError("ffplay is not on PATH")
    resolved = Path(which).resolve(strict=True)
    stat = resolved.stat()
    version_run = subprocess.run(
        [str(resolved), "-hide_banner", "-version"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    text = (version_run.stdout + version_run.stderr).decode("utf-8", errors="replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    info = {
        "resolved_path": str(resolved),
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": sha256_file(resolved),
        "version_exit_code": version_run.returncode,
        "version_first_line": lines[0] if lines else None,
        "sdl_audiodriver_env": os.environ.get("SDL_AUDIODRIVER"),
        "explicit_audio_buffer_size_option": None,
        "volume": FFPLAY_VOLUME,
        "command": [str(resolved), *FFPLAY_BASE_ARGS],
    }
    return info, resolved


def median_or_none(values: list[float]) -> float | None:
    return round(statistics.median(values), 3) if values else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M2-RT-S1 installed-wheel S1 PCM Worker -> ffplay probe")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    start_ns = time.perf_counter_ns()
    report: dict = {
        "schema": "mediastudio.m2_rt_s1.v1",
        "purpose": "installed-wheel S1 PCM Worker -> PCMChunkReader -> ffplay stdin functional playback probe",
        "started_utc": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "boundary": {
            "device_output_underrun": "not_measured",
            "audible_sound_verified": False,
            "first_write_is_not_audible_onset": True,
            "real_time_threshold_or_pass": False,
            "scope": "S1 audio-only actual playback path; no formal UI, no legacy WAV path, no video preview concurrency",
        },
    }
    properties = {
        "python": sys.version,
        "python_executable": sys.executable,
        "base_executable": getattr(sys, "_base_executable", None),
        "sys_prefix": sys.prefix,
        "sys_path": list(sys.path),
        "mediastudio_file": str(Path(mediastudio.__file__).resolve()),
        "mediastudio_installed_in_venv": Path(mediastudio.__file__).resolve().is_relative_to(SITE_PACKAGES),
        "distribution_version": metadata.version("mediastudio"),
        "distribution_path": str(metadata.distribution("mediastudio")._path),
        "module_file": str(Path(pcm_stream.__file__).resolve()),
        "module_installed_in_venv": Path(pcm_stream.__file__).resolve().is_relative_to(SITE_PACKAGES),
        "repo_src_in_sys_path": [p for p in sys.path if p and Path(p).resolve() == (DEPLOY_ROOT.parent / "MediaStudio" / "src").resolve()],
        "env_TEMP": os.environ.get("TEMP"),
        "env_TMP": os.environ.get("TMP"),
        "env_MEDIASTUDIO_RUNTIME_DIR": os.environ.get("MEDIASTUDIO_RUNTIME_DIR"),
        "env_PYTHONPATH": os.environ.get("PYTHONPATH"),
        "env_PYTHONHOME": os.environ.get("PYTHONHOME"),
        "cwd": os.getcwd(),
        "platform": platform.platform(),
    }
    report["probe_process"] = properties
    tool_info, ffplay = inspect_ffplay()
    report["ffplay"] = tool_info
    report["script"] = {
        "path": str(Path(__file__).resolve()),
        "sha256": sha256_file(Path(__file__).resolve()),
    }

    oracle = build_oracle_pcm()
    oracle_sha = hashlib.sha256(oracle).hexdigest()
    report["oracle"] = {
        "source": "pure-Python deterministic stereo s16le generator in this probe (220Hz left, 330Hz right); not Worker output",
        "bytes": len(oracle),
        "sha256": oracle_sha,
        "sample_rate": SAMPLE_RATE,
        "channels": CHANNELS,
        "sample_width_bytes": SAMPLE_WIDTH,
        "sample_frames": EXPECTED_SAMPLE_FRAMES,
        "duration_s": EXPECTED_SAMPLE_FRAMES / SAMPLE_RATE,
    }
    report["config"] = {
        "fps": f"{FPS_NUM}/{FPS_DEN}",
        "total_frames": TOTAL_FRAMES,
        "expected_sample_frames": EXPECTED_SAMPLE_FRAMES,
        "expected_pcm_bytes": EXPECTED_PCM_BYTES,
        "read_chunk_bytes": READ_CHUNK_BYTES,
        "max_buffer_bytes": MAX_BUFFER_BYTES,
        "prebuffer_target_bytes": PREBUFFER_TARGET_BYTES,
        "prebuffer_timeout_s": PREBUFFER_TIMEOUT_S,
        "read_timeout_s": READ_TIMEOUT_S,
        "ffplay_timeout_s": FFPLAY_TIMEOUT_S,
    }

    timing: dict = {}
    feed_state: dict = {}
    feed_done = threading.Event()
    feed_digest = hashlib.sha256()
    captured_worker: dict = {}
    handle = None
    proc = None
    writer = None
    stderr_file = None
    result = None
    failure = None
    timed_out = False
    killed = False
    finish_error = None
    close_error = None
    window_alive_samples = 0
    alive_offsets: list[float] = []
    prebuffer_reached = False
    prebuffer_buffered = 0
    first_observed_ns = None
    lease_names_before = {p.name for p in Path(tempfile.gettempdir()).glob("mediastudio-pcm-*")}

    def observe_worker_popen(*p_args, **p_kwargs):
        command = p_args[0] if p_args else p_kwargs.get("args")
        captured_worker["command"] = list(command) if isinstance(command, (list, tuple)) else command
        captured_worker["cwd"] = p_kwargs.get("cwd")
        captured_worker["env"] = dict(p_kwargs.get("env") or {})
        captured_worker["creationflags"] = p_kwargs.get("creationflags")
        return original_popen(*p_args, **p_kwargs)

    original_popen = subprocess.Popen
    try:
        with tempfile.TemporaryDirectory(prefix="mediastudio-m2-rt-s1-") as temporary:
            temp_dir = Path(temporary)
            source_wav = temp_dir / "oracle_source_30s.wav"
            fixture = write_fixture_wav(source_wav, oracle)
            report["fixture"] = {
                **fixture,
                "path": str(source_wav),
                "canonical_reference": "PCM payload of this deterministic WAV is the canonical reference; independent pure arithmetic oracle is byte-equal",
            }
            if fixture["pcm_sha256"] != oracle_sha or not fixture["byte_equal_to_oracle"]:
                raise RuntimeError("fixture WAV PCM differs from independent Oracle")
            project = make_project(source_wav)
            plan = plan_audio_export(project, check_files=True)
            report["plan"] = {
                "mode": plan.mode.value,
                "reason": plan.reason.value,
                "plan_id": plan.plan_id,
                "total_frames": plan.total_frames,
                "sample_rate": plan.sample_rate,
                "audio_track_ids": list(plan.enabled_audio_track_ids),
            }
            if plan.mode.value != "s1_audio_only":
                raise RuntimeError(f"unexpected plan mode: {plan.mode.value}/{plan.reason.value}")
            expected_frames = expected_pcm_sample_frames(
                plan.total_frames, plan.fps_num, plan.fps_den, plan.sample_rate
            )
            if expected_frames != EXPECTED_SAMPLE_FRAMES or expected_frames * 4 != len(oracle):
                raise RuntimeError("independent Oracle does not match production plan")
            authorization = AudioDecodeAuthorization(
                plan.plan_id,
                ("pcm_s16le",),
                "M2 standalone RT-S1 probe: deterministic 30s WAV decoded by pinned MLT avformat",
            )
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
            timing["start_call_ns"] = start_ns
            pcm_stream.subprocess.Popen = observe_worker_popen
            try:
                handle = AudioExportSession.start_pcm_stream(
                    project,
                    decode_authorization=authorization,
                    config=config,
                    sequence_id=plan.sequence_id,
                    base_dir=temp_dir,
                )
            finally:
                pcm_stream.subprocess.Popen = original_popen
            handle_returned_ns = time.perf_counter_ns()
            timing["handle_return_ns"] = handle_returned_ns

            # Wait for a small amount of PCM in the production Reader buffer
            # before opening ffplay. Polling bounded_bytes does not consume it.
            prebuffer_start_ns = time.perf_counter_ns()
            while True:
                buffered = handle.reader.buffered_bytes
                now_ns = time.perf_counter_ns()
                if first_observed_ns is None and buffered > 0:
                    first_observed_ns = now_ns
                if buffered >= PREBUFFER_TARGET_BYTES:
                    prebuffer_reached = True
                    prebuffer_buffered = buffered
                    timing["prebuffer_reached_ns"] = now_ns
                    break
                if handle.result is not None:
                    raise RuntimeError(f"PCM stream terminated before prebuffer: {handle.result.to_dict()}")
                if (now_ns - prebuffer_start_ns) / 1e9 >= PREBUFFER_TIMEOUT_S:
                    raise RuntimeError(f"prebuffer timeout: buffered={buffered}")
                time.sleep(POLL_BUFFER_INTERVAL_S)

            ffplay_stderr = tempfile.TemporaryFile()
            stderr_file = ffplay_stderr
            ffplay_cmd = [str(ffplay), "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit", "-volume", str(FFPLAY_VOLUME), "-i", "pipe:0"]
            ffplay_spawn_ns = time.perf_counter_ns()
            proc = subprocess.Popen(
                ffplay_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=ffplay_stderr,
                bufsize=0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            ffplay_popen_ns = time.perf_counter_ns()
            timing["ffplay_spawn_ns"] = ffplay_spawn_ns
            timing["ffplay_popen_ns"] = ffplay_popen_ns
            report["ffplay"]["pid"] = proc.pid
            report["ffplay"]["command_actual"] = ffplay_cmd

            fd = proc.stdin.fileno()
            chunks_done: list[dict] = []

            def write_all(data: bytes, *, payload: bool) -> tuple[int, int]:
                view = memoryview(data)
                offset = 0
                calls = 0
                while offset < len(view):
                    n = os.write(fd, view[offset:offset + 262144])
                    if n <= 0:
                        raise OSError("os.write returned no bytes")
                    if payload:
                        feed_digest.update(view[offset:offset + n])
                    offset += n
                    calls += 1
                return len(data), calls

            def feeder_main() -> None:
                try:
                    feed_state["thread_started_ns"] = time.perf_counter_ns()
                    header = (
                        b"RIFF" + struct.pack("<I", 36 + EXPECTED_PCM_BYTES) + b"WAVE"
                        + b"fmt " + struct.pack("<IHHIIHH", 16, 1, CHANNELS, SAMPLE_RATE,
                                                SAMPLE_RATE * BYTES_PER_SAMPLE_FRAME,
                                                BYTES_PER_SAMPLE_FRAME, SAMPLE_WIDTH * 8)
                        + b"data" + struct.pack("<I", EXPECTED_PCM_BYTES)
                    )
                    header_start = time.perf_counter_ns()
                    _, header_calls = write_all(header, payload=False)
                    header_done = time.perf_counter_ns()
                    feed_state["header_start_ns"] = header_start
                    feed_state["header_done_ns"] = header_done
                    feed_state["header_write_wall_ms"] = round((header_done - header_start) / 1_000_000, 3)
                    feed_state["header_os_write_calls"] = header_calls
                    feed_state["bytes_written_total"] = 44
                    while True:
                        read_start = time.perf_counter_ns()
                        chunk = handle.reader.read_chunk(timeout=READ_TIMEOUT_S)
                        read_done = time.perf_counter_ns()
                        if chunk == b"":
                            feed_state["source_eof_read_returned_ns"] = read_done
                            break
                        if not isinstance(chunk, (bytes, bytearray)) or len(chunk) % BYTES_PER_SAMPLE_FRAME:
                            raise RuntimeError(f"invalid PCM chunk type/alignment: {type(chunk).__name__} {len(chunk)}")
                        buffer_after = handle.reader.buffered_bytes
                        feed_state["bytes_read"] = feed_state.get("bytes_read", 0) + len(chunk)
                        write_start = time.perf_counter_ns()
                        n_written, calls = write_all(chunk, payload=True)
                        write_done = time.perf_counter_ns()
                        feed_state["bytes_written_total"] = feed_state.get("bytes_written_total", 0) + n_written
                        feed_state["bytes_written_payload"] = feed_state.get("bytes_written_payload", 0) + n_written
                        chunks_done.append({
                            "index": len(chunks_done),
                            "bytes": len(chunk),
                            "read_start_ns": read_start,
                            "read_done_ns": read_done,
                            "write_start_ns": write_start,
                            "write_done_ns": write_done,
                            "read_wall_ms": round((read_done - read_start) / 1_000_000, 3),
                            "write_wall_ms": round((write_done - write_start) / 1_000_000, 3),
                            "write_os_calls": calls,
                            "buffer_bytes_after_read": buffer_after,
                        })
                    feed_state["reason"] = "source_eof"
                except BaseException as exc:
                    feed_state["error_type"] = type(exc).__name__
                    feed_state["error_message"] = str(exc)
                    feed_state["error_traceback"] = traceback.format_exc()[-4000:]
                    feed_state["reason"] = type(exc).__name__
                finally:
                    feed_state["stdin_close_start_ns"] = time.perf_counter_ns()
                    try:
                        proc.stdin.close()
                    except BaseException as exc:
                        feed_state["stdin_close_error"] = f"{type(exc).__name__}: {exc}"
                    feed_state["stdin_close_done_ns"] = time.perf_counter_ns()
                    feed_state["done_ns"] = time.perf_counter_ns()
                    feed_done.set()

            writer = threading.Thread(target=feeder_main, name="M2RTS1-Feeder", daemon=True)
            writer.start()

            deadline_ns = ffplay_popen_ns + int(FFPLAY_TIMEOUT_S * 1_000_000_000)
            while True:
                rc = proc.poll()
                now_ns = time.perf_counter_ns()
                if rc is not None:
                    break
                if now_ns >= deadline_ns:
                    timed_out = True
                    break
                if feed_done.is_set() and feed_state.get("error_type"):
                    break
                alive_offsets.append(round((now_ns - start_ns) / 1_000_000, 3))
                window_alive_samples += 1
                time.sleep(POLL_INTERVAL_S)

            if proc.poll() is None and (timed_out or feed_state.get("error_type")):
                if handle.result is None:
                    handle.request_stop()
                try:
                    proc.kill()
                    killed = True
                except BaseException:
                    pass
            if proc.poll() is not None and not feed_done.is_set():
                if handle.result is None:
                    handle.request_stop()

            writer.join(timeout=15.0)
            if feed_state.get("error_type") and handle.result is None:
                handle.request_stop()
            if writer.is_alive():
                if handle.result is None:
                    handle.request_stop()
                if proc.poll() is None:
                    proc.kill()
                    killed = True
                writer.join(timeout=10.0)
            if proc.poll() is None:
                try:
                    proc.kill()
                    killed = True
                except BaseException:
                    pass
            try:
                returncode = proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                killed = True
                returncode = proc.wait(timeout=5.0)
            ffplay_exit_ns = time.perf_counter_ns()
            timing["ffplay_exit_ns"] = ffplay_exit_ns
            stderr_file.seek(0)
            stderr_raw = stderr_file.read()
            stderr_text = clean_stderr(stderr_raw)
            stderr_file.close()

            if handle.result is None:
                try:
                    result = handle.finish(timeout=30.0)
                except BaseException as exc:
                    finish_error = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-2000:]}
                    result = handle.result
            else:
                result = handle.result
            finish_returned_ns = time.perf_counter_ns()
            timing["finish_returned_ns"] = finish_returned_ns
            handle.close(timeout=30.0)
            close_returned_ns = time.perf_counter_ns()
            timing["handle_close_returned_ns"] = close_returned_ns
            result = handle.result if handle.result is not None else result

            def off(ns: int | None) -> float | None:
                return None if ns is None else round((ns - start_ns) / 1_000_000, 3)

            events = []
            for event in chunks_done:
                events.append({
                    "index": event["index"],
                    "bytes": event["bytes"],
                    "read_start_offset_ms": off(event["read_start_ns"]),
                    "read_done_offset_ms": off(event["read_done_ns"]),
                    "write_start_offset_ms": off(event["write_start_ns"]),
                    "write_done_offset_ms": off(event["write_done_ns"]),
                    "read_wall_ms": event["read_wall_ms"],
                    "write_wall_ms": event["write_wall_ms"],
                    "write_os_calls": event["write_os_calls"],
                    "buffer_bytes_after_read": event["buffer_bytes_after_read"],
                })
            read_walls = [event["read_wall_ms"] for event in events]
            write_walls = [event["write_wall_ms"] for event in events]
            report["actual"] = {
                "bytes_read_from_reader": feed_state.get("bytes_read", 0),
                "payload_bytes_written_to_ffplay_stdin": feed_state.get("bytes_written_payload", 0),
                "bytes_written_total_including_header": feed_state.get("bytes_written_total", 0),
                "chunks_read_written": len(events),
                "actual_pcm_sha256": feed_digest.hexdigest(),
                "oracle_sha256": oracle_sha,
                "actual_bytes_equal_oracle": feed_state.get("bytes_read", 0) == EXPECTED_PCM_BYTES
                and feed_state.get("bytes_written_payload", 0) == EXPECTED_PCM_BYTES
                and feed_digest.hexdigest() == oracle_sha,
                "first_chunk_read_return_offset_ms": off(chunks_done[0]["read_done_ns"]) if chunks_done else None,
                "read_wall_ms_min_median_max": [round(min(read_walls), 3), median_or_none(read_walls), round(max(read_walls), 3)] if read_walls else None,
                "write_wall_ms_min_median_max": [round(min(write_walls), 3), median_or_none(write_walls), round(max(write_walls), 3)] if write_walls else None,
                "total_os_write_wall_ms": round(sum(write_walls), 3),
                "longest_single_write_wall_ms": max(write_walls) if write_walls else None,
                "no_sleep_pacing_in_healthy_feed": True,
            }
            report["timing_ms"] = {
                "start_call_to_handle_return": round((handle_returned_ns - start_ns) / 1_000_000, 3),
                "start_call_to_first_observed_nonzero_buffered": off(first_observed_ns),
                "start_call_to_prebuffer_reached": off(timing.get("prebuffer_reached_ns")),
                "start_call_to_ffplay_spawn": off(ffplay_spawn_ns),
                "ffplay_spawn_to_popen_return": round((ffplay_popen_ns - ffplay_spawn_ns) / 1_000_000, 3),
                "start_call_to_first_chunk_read_return": off(chunks_done[0]["read_done_ns"]) if chunks_done else None,
                "start_call_to_first_chunk_write_done": off(chunks_done[0]["write_done_ns"]) if chunks_done else None,
                "first_chunk_read_return_to_first_write_done": round((chunks_done[0]["write_done_ns"] - chunks_done[0]["read_done_ns"]) / 1_000_000, 3) if chunks_done else None,
                "start_call_to_source_eof_read": off(feed_state.get("source_eof_read_returned_ns")),
                "start_call_to_stdin_close_done": off(feed_state.get("stdin_close_done_ns")),
                "start_call_to_ffplay_exit": off(ffplay_exit_ns),
                "ffplay_wall_s": round((ffplay_exit_ns - ffplay_spawn_ns) / 1_000_000_000, 6),
                "ffplay_wall_minus_audio_s": round((ffplay_exit_ns - ffplay_spawn_ns) / 1_000_000_000 - EXPECTED_PCM_BYTES / (SAMPLE_RATE * BYTES_PER_SAMPLE_FRAME), 3),
                "start_call_to_finish_returned": off(finish_returned_ns),
                "start_call_to_handle_close_returned": off(close_returned_ns),
                "prebuffer_wait_s": round((timing["prebuffer_reached_ns"] - prebuffer_start_ns) / 1_000_000_000, 6),
                "prebuffer_target_bytes": PREBUFFER_TARGET_BYTES,
                "buffered_bytes_at_prebuffer_reached": prebuffer_buffered,
                "first_nonzero_observed_was_polled": True,
                "audible_onset_measured": False,
            }
            report["feed"] = {
                "writer_thread_name": "M2RTS1-Feeder",
                "reason": feed_state.get("reason"),
                "error_type": feed_state.get("error_type"),
                "error_message": feed_state.get("error_message"),
                "error_traceback": feed_state.get("error_traceback"),
                "thread_start_offset_ms": off(feed_state.get("thread_started_ns")),
                "header_write_start_offset_ms": off(feed_state.get("header_start_ns")),
                "header_write_done_offset_ms": off(feed_state.get("header_done_ns")),
                "header_write_wall_ms": feed_state.get("header_write_wall_ms"),
                "header_os_write_calls": feed_state.get("header_os_write_calls"),
                "source_eof_read_offset_ms": off(feed_state.get("source_eof_read_returned_ns")),
                "stdin_close_start_offset_ms": off(feed_state.get("stdin_close_start_ns")),
                "stdin_close_done_offset_ms": off(feed_state.get("stdin_close_done_ns")),
                "stdin_close_error": feed_state.get("stdin_close_error"),
                "feeder_done_offset_ms": off(feed_state.get("done_ns")),
                "write_timeline": events,
            }
            report["ffplay_exit"] = {
                "returncode": returncode,
                "timed_out": timed_out,
                "killed_by_probe": killed,
                "process_exited": proc.poll() is not None,
                "stderr_nonempty": bool(stderr_text.strip()),
                "stderr_control_only": bool(stderr_raw.strip()) and not bool(stderr_text.strip()),
                "stderr_raw": stderr_raw.decode("utf-8", errors="replace")[:4000],
                "stderr": stderr_text[:4000],
                "alive_poll_count": window_alive_samples,
                "alive_first_offset_ms": alive_offsets[0] if alive_offsets else None,
                "alive_last_offset_ms": alive_offsets[-1] if alive_offsets else None,
            }
            report["cleanup"] = {
                "feeder_thread_alive_after_join": writer.is_alive(),
                "ffplay_stdin_closed": bool(proc.stdin.closed),
                "ffplay_stderr_tempfile_closed": bool(stderr_file.closed),
                "handle_closed_property": bool(handle.closed),
                "active_m2rt_feeder_threads": [t.name for t in threading.enumerate() if t.name == "M2RTS1-Feeder"],
                "remaining_pcm_reader_threads": [t.name for t in threading.enumerate() if t.name.startswith("PCMReader-")],
                "remaining_pcm_coord_threads": [t.name for t in threading.enumerate() if t.name.startswith("PCMCoord-")],
            }
            report["finish_error"] = finish_error
            report["worker_launch"] = {
                "command": captured_worker.get("command"),
                "cwd": str(captured_worker.get("cwd")),
                "cwd_exists_during_run": True if captured_worker.get("cwd") else None,
                "pythonpath_entries": [p for p in str(captured_worker.get("env", {}).get("PYTHONPATH", "")).split(os.pathsep) if p],
                "pythonpath_entries_are_installed_site_packages": all(
                    Path(p).resolve().is_relative_to(SITE_PACKAGES)
                    for p in str(captured_worker.get("env", {}).get("PYTHONPATH", "")).split(os.pathsep) if p
                ) if captured_worker.get("env", {}).get("PYTHONPATH") else False,
                "runtime_dir": captured_worker.get("env", {}).get("MEDIASTUDIO_RUNTIME_DIR"),
                "runtime_dir_matches_parent": captured_worker.get("env", {}).get("MEDIASTUDIO_RUNTIME_DIR") == os.environ.get("MEDIASTUDIO_RUNTIME_DIR"),
                "temp_equals_parent": captured_worker.get("env", {}).get("TEMP") == os.environ.get("TEMP"),
                "tmp_equals_parent": captured_worker.get("env", {}).get("TMP") == os.environ.get("TMP"),
                "qt_key_count": sum(1 for k in captured_worker.get("env", {}) if k.startswith(("QT_", "QTWEBENGINE"))),
                "worker_pid_returned": handle.worker_pid if handle is not None else None,
            }
            report["result"] = result.to_dict() if result is not None else None
            report["checks"] = {}
            if result is not None:
                report["checks"] = {
                    "installed_module_file": properties["mediastudio_installed_in_venv"] is True,
                    "installed_pcm_module_file": properties["module_installed_in_venv"] is True,
                    "no_repo_src_in_sys_path": not properties["repo_src_in_sys_path"],
                    "worker_used_installed_pythonpath": report["worker_launch"]["pythonpath_entries_are_installed_site_packages"] is True,
                    "worker_runtime_dir_matches_parent": report["worker_launch"]["runtime_dir_matches_parent"] is True,
                    "worker_temp_equals_parent": report["worker_launch"]["temp_equals_parent"] is True,
                    "worker_tmp_equals_parent": report["worker_launch"]["tmp_equals_parent"] is True,
                    "worker_no_qt_keys": report["worker_launch"]["qt_key_count"] == 0,
                    "prebuffer_reached": prebuffer_reached is True,
                    "feeder_no_error": feed_state.get("error_type") is None,
                    "feeder_reason_source_eof": feed_state.get("reason") == "source_eof",
                    "feeder_thread_exited": not writer.is_alive(),
                    "ffplay_returncode_zero": returncode == 0,
                    "ffplay_no_timeout": timed_out is False,
                    "ffplay_not_killed": killed is False,
                    "ffplay_stderr_empty": not bool(stderr_text.strip()),
                    "bytes_read_equal_expected": report["actual"]["bytes_read_from_reader"] == EXPECTED_PCM_BYTES,
                    "payload_bytes_written_equal_expected": report["actual"]["payload_bytes_written_to_ffplay_stdin"] == EXPECTED_PCM_BYTES,
                    "total_written_header_plus_payload": report["actual"]["bytes_written_total_including_header"] == EXPECTED_PCM_BYTES + 44,
                    "actual_sha256_equal_oracle": feed_digest.hexdigest() == oracle_sha,
                    "byte_equal_oracle": report["actual"]["actual_bytes_equal_oracle"] is True,
                    "all_chunks_frame_aligned": all(e["bytes"] % 4 == 0 for e in events),
                    "stdin_closed": bool(proc.stdin.closed),
                    "stderr_handle_closed": bool(stderr_file.closed),
                    "handle_closed": bool(handle.closed),
                    "no_feeder_threads_left": not report["cleanup"]["active_m2rt_feeder_threads"],
                    "no_pcm_reader_threads_left": not report["cleanup"]["remaining_pcm_reader_threads"],
                    "no_pcm_coord_threads_left": not report["cleanup"]["remaining_pcm_coord_threads"],
                }
                report["checks"].update({
                    "state_completed": result.state is PCMStreamState.COMPLETED,
                    "outcome_completed": result.outcome is PCMStreamOutcome.COMPLETED,
                    "expected_bytes_equal_oracle": result.expected_pcm_bytes == len(oracle),
                    "delivered_bytes_equal_oracle": result.delivered_pcm_bytes == len(oracle),
                    "consumed_bytes_equal_oracle": result.consumed_pcm_bytes == len(oracle),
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
                    "forced_terminated_false": result.forced_terminated is False,
                })
    except BaseException as exc:
        failure = {
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback_tail": traceback.format_exc()[-5000:],
        }
    finally:
        pcm_stream.subprocess.Popen = original_popen
        if handle is not None and handle.result is None:
            try:
                handle.request_stop()
            except BaseException:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                killed = True
                proc.wait(timeout=5)
            except BaseException:
                pass
        if writer is not None and writer.is_alive():
            writer.join(timeout=10.0)
        if handle is not None and result is None:
            result = handle.result
            if result is None:
                try:
                    result = handle.finish(timeout=30.0)
                except BaseException as exc:
                    finish_error = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-2000:]}
                    result = handle.result
        if handle is not None:
            try:
                handle.close(timeout=30.0)
            except BaseException as exc:
                close_error = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-2000:]}
            if result is None:
                result = handle.result
        if stderr_file is not None and not stderr_file.closed:
            try:
                stderr_file.close()
            except BaseException:
                pass

    report["failure"] = failure
    report["finish_error"] = finish_error
    report["close_error"] = close_error
    report["result"] = result.to_dict() if result is not None else report.get("result")
    if "actual" not in report:
        report["actual"] = {
            "bytes_read_from_reader": feed_state.get("bytes_read", 0),
            "payload_bytes_written_to_ffplay_stdin": feed_state.get("bytes_written_payload", 0),
            "bytes_written_total_including_header": feed_state.get("bytes_written_total", 0),
            "chunks_read_written": len(feed_state.get("chunks", [])),
            "actual_pcm_sha256": feed_digest.hexdigest(),
            "oracle_sha256": oracle_sha,
            "actual_bytes_equal_oracle": False,
            "feed": {k: v for k, v in feed_state.items() if k != "chunks"},
        }
    report["probe_process"]["probe_sha256"] = report["script"]["sha256"]
    report["ended_utc"] = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    lease_names_after = {p.name for p in Path(tempfile.gettempdir()).glob("mediastudio-pcm-*")}
    report["cleanup_final"] = {
        "processes_after": {
            "ffplay_pid": proc.pid if proc is not None else None,
            "ffplay_exited": proc.poll() is not None if proc is not None else None,
        },
        "feeder_threads_active": [t.name for t in threading.enumerate() if t.name == "M2RTS1-Feeder"],
        "pcm_reader_threads_active": [t.name for t in threading.enumerate() if t.name.startswith("PCMReader-")],
        "pcm_coord_threads_active": [t.name for t in threading.enumerate() if t.name.startswith("PCMCoord-")],
        "pcm_leases_before": sorted(lease_names_before),
        "pcm_leases_after": sorted(lease_names_after),
        "new_pcm_lease_residue": sorted(lease_names_after - lease_names_before),
    }
    report["all_probe_checks_ok"] = bool(
        report.get("checks")
        and all(report["checks"].values())
        and failure is None
        and finish_error is None
        and close_error is None
        and not report["cleanup_final"]["new_pcm_lease_residue"]
        and not report["cleanup_final"]["feeder_threads_active"]
        and not report["cleanup_final"]["pcm_reader_threads_active"]
        and not report["cleanup_final"]["pcm_coord_threads_active"]
        and report["cleanup_final"]["processes_after"]["ffplay_exited"] is True
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "out": str(args.out),
        "all_probe_checks_ok": report["all_probe_checks_ok"],
        "failure": failure,
        "actual": {k: report.get("actual", {}).get(k) for k in (
            "bytes_read_from_reader", "payload_bytes_written_to_ffplay_stdin",
            "bytes_written_total_including_header", "chunks_read_written",
            "actual_pcm_sha256", "actual_bytes_equal_oracle",
            "write_wall_ms_min_median_max",
        )},
        "timing_ms": report.get("timing_ms"),
        "ffplay_returncode": report.get("ffplay_exit", {}).get("returncode"),
        "worker_pid": report.get("worker_launch", {}).get("worker_pid_returned"),
        "after": report["cleanup_final"],
        "failed_checks": [k for k, v in report.get("checks", {}).items() if not v],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report["all_probe_checks_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
