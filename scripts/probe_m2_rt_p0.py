#!/usr/bin/env python3
"""M2-RT-P0: ffplay instrument-validation probe. Diagnostic only.

Four independent ffplay processes:
  * canonical WAV file direct (device-path baseline),
  * healthy streaming WAV over stdin (natural write backpressure),
  * streaming with one deliberate injected 1.0 s supply gap,
  * streaming with an early stdin close and fewer bytes than declared.

The last two are negative controls, not success paths. ffplay rc=0 and empty
stderr do not prove that the audio device experienced no underrun; the device
layer is explicitly not measured here. This probe does not import MediaStudio,
start a PCM Worker, change TEMP, or call the historic experiment's main().
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# Reuse the already-proven writer thread, stdin pipe management and helpers.
# Importing does not run the historic script; its main() is guarded.
import experiment_184_gapless_feeder as legacy  # noqa: E402


SCHEMA = "mediastudio.m2_rt_p0.v1"
DEFAULT_OUT = ROOT / "docs" / "evidence" / "m2_rt_p0.json"
DEFAULT_CANONICAL = ROOT / ".cache" / "phase1841_stream" / "phase12_canonical.wav"
EXPECTED_CANONICAL_WAV_SHA256 = "6ea6c3f53da6127ffa78fa42035a797577515e91ec8d167883a3e78da5cf74dd"
EXPECTED_CANONICAL_PCM_SHA256 = "22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653"
SAMPLE_RATE = legacy.SR
CHANNELS = legacy.CHANNELS
SAMPLE_WIDTH = legacy.SAMPLE_WIDTH
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH
CHUNK_BYTES = legacy.CHUNK_SAMPLES * CHANNELS * SAMPLE_WIDTH
HEADER_BYTES = 44
POLL_INTERVAL_S = 0.03
FFPLAY_BASE_ARGS = ("-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit")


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


def inspect_ffplay() -> dict:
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
    version_output = (version_run.stdout + version_run.stderr).decode("utf-8", errors="replace")
    version_lines = [line.strip() for line in version_output.splitlines() if line.strip()]
    info = {
        "requested_name": "ffplay",
        "shutil_which": which,
        "resolved_path": str(resolved),
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": sha256_file(resolved),
        "version_exit_code": version_run.returncode,
        "version_first_line": version_lines[0] if version_lines else None,
        "version_output_tail": "\n".join(version_lines[-4:]),
        "sdl_audiodriver_env": os.environ.get("SDL_AUDIODRIVER"),
        "explicit_audio_buffer_size_option": None,
        "invocation": {
            "stream": [str(resolved), *FFPLAY_BASE_ARGS, "-i", "pipe:0"],
            "file": [str(resolved), *FFPLAY_BASE_ARGS, "-i", "<canonical-wav>"],
        },
    }
    # PipeSession reads this module global. Pin it to the identity just audited.
    legacy.FFPLAY = str(resolved)
    return info


def inspect_canonical_wav(path: Path) -> tuple[dict, bytes]:
    if not path.is_file():
        raise FileNotFoundError(f"canonical WAV baseline is missing: {path}")
    with wave.open(str(path), "rb") as wav:
        params = wav.getparams()
        raw = wav.readframes(wav.getnframes())
    wav_sha = sha256_file(path)
    pcm_sha = hashlib.sha256(raw).hexdigest()
    info = {
        "path": str(path.resolve()),
        "source_note": "existing gitignored phase1841 stream canonical WAV; copied into P0 evidence, not regenerated here",
        "size_bytes": path.stat().st_size,
        "wav_sha256": wav_sha,
        "pcm_sha256": pcm_sha,
        "pcm_bytes": len(raw),
        "channels": params.nchannels,
        "sample_width_bytes": params.sampwidth,
        "sample_rate": params.framerate,
        "sample_frames": params.nframes,
        "compression": params.comptype,
        "duration_seconds": params.nframes / params.framerate,
        "pcm_start_offset_bytes": path.stat().st_size - len(raw),
        "matches_known_canonical_wav_sha256": wav_sha == EXPECTED_CANONICAL_WAV_SHA256,
        "matches_known_canonical_pcm_sha256": pcm_sha == EXPECTED_CANONICAL_PCM_SHA256,
    }
    if not info["matches_known_canonical_wav_sha256"] or not info["matches_known_canonical_pcm_sha256"]:
        raise RuntimeError("canonical WAV/PCM identity does not match the known phase12 reference")
    return info, raw


def run_wav_file_baseline(ffplay: Path, canonical_path: Path, canonical_info: dict, timeout_s: float) -> dict:
    cmd = [str(ffplay), *FFPLAY_BASE_ARGS, "-i", str(canonical_path)]
    stderr_file = tempfile.TemporaryFile()
    t0_ns = time.perf_counter_ns()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=stderr_file,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    popen_returned_ns = time.perf_counter_ns()
    alive_offsets_ms: list[float] = []
    timed_out = False
    while proc.poll() is None:
        now_ns = time.perf_counter_ns()
        if now_ns - t0_ns >= int(timeout_s * 1_000_000_000):
            timed_out = True
            proc.kill()
            break
        alive_offsets_ms.append(round((now_ns - t0_ns) / 1_000_000, 3))
        time.sleep(POLL_INTERVAL_S)
    try:
        returncode = proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        returncode = proc.wait(timeout=3.0)
        timed_out = True
    exited_ns = time.perf_counter_ns()
    stderr_file.seek(0)
    stderr_text = clean_stderr(stderr_file.read())
    stderr_closed_before = bool(stderr_file.closed)
    stderr_file.close()
    wall_s = (exited_ns - t0_ns) / 1_000_000_000
    return {
        "case": "wav_file_baseline",
        "transport": "direct canonical WAV file (no stdin streaming)",
        "command": cmd,
        "pid": proc.pid,
        "started_t0_perf_counter_ns": t0_ns,
        "popen_returned_offset_ms": round((popen_returned_ns - t0_ns) / 1_000_000, 3),
        "alive_poll_count": len(alive_offsets_ms),
        "first_alive_offset_ms": alive_offsets_ms[0] if alive_offsets_ms else None,
        "last_alive_offset_ms": alive_offsets_ms[-1] if alive_offsets_ms else None,
        "returncode": returncode,
        "timed_out": timed_out,
        "exited": proc.poll() is not None,
        "wall_s": round(wall_s, 6),
        "expected_audio_duration_s": canonical_info["duration_seconds"],
        "wall_minus_audio_duration_ms": round((wall_s - canonical_info["duration_seconds"]) * 1000, 3),
        "stderr_nonempty": bool(stderr_text),
        "stderr": stderr_text[:4000],
        "byte_ledger": {
            "input": "file path",
            "pcm_bytes_expected": canonical_info["pcm_bytes"],
            "wav_bytes": canonical_info["size_bytes"],
        },
        "cleanup": {
            "process_exited": proc.poll() is not None,
            "stderr_tempfile_closed_before_explicit_close": stderr_closed_before,
            "stderr_tempfile_closed_after_explicit_close": bool(stderr_file.closed),
        },
    }


def _expected_stream(raw: bytes, declared_data_bytes: int) -> dict:
    header = legacy.wav_header(declared_data_bytes)
    return {
        "header_bytes": len(header),
        "expected_header_hex": header.hex(),
        "expected_written_total_bytes": len(header) + len(raw),
        "expected_payload_sha256": hashlib.sha256(raw).hexdigest(),
        "expected_stream_sha256": hashlib.sha256(header + raw).hexdigest(),
    }


def run_stream_case(
    case: str,
    *,
    ffplay: Path,
    raw: bytes,
    chunks: list[bytes],
    declared_data_bytes: int,
    timeout_s: float,
    delays_before: dict[int, float] | None = None,
) -> tuple[dict, legacy.PipeSession]:
    if not legacy.FFPLAY or Path(legacy.FFPLAY).resolve() != ffplay.resolve():
        raise RuntimeError("legacy PipeSession is not bound to the audited ffplay path")
    session = legacy.PipeSession(
        chunks,
        declared_data_bytes=declared_data_bytes,
        delays_before=delays_before or {},
        label=case,
    )
    raw_result = session.wait(timeout_s)
    stderr_text = session.stderr_text()
    events = raw_result.pop("chunk_write_events", [])
    timeline = []
    for event in events:
        timeline.append(
            {
                "index": event["index"],
                "bytes": event["bytes"],
                "write_start_offset_ms": round((event["write_started_at"] - session.t0) * 1000, 3),
                "write_done_offset_ms": round((event["write_done_at"] - session.t0) * 1000, 3),
                "write_wall_ms": round((event["write_done_at"] - event["write_started_at"]) * 1000, 3),
            }
        )
    inter_chunk_gaps_ms = [
        round(timeline[i]["write_start_offset_ms"] - timeline[i - 1]["write_done_offset_ms"], 3)
        for i in range(1, len(timeline))
    ]
    sent_payload = b"".join(chunks)
    expected = _expected_stream(sent_payload, declared_data_bytes)
    expected["header_sha256"] = hashlib.sha256(legacy.wav_header(declared_data_bytes)).hexdigest()
    expected["all_declared_bytes_provided_by_case"] = declared_data_bytes == len(sent_payload)
    total_written = raw_result["bytes_written_total_including_header"]
    payload_written = total_written - HEADER_BYTES if total_written >= HEADER_BYTES else None
    stdin_closed = bool(session.proc.stdin.closed)
    stderr_file = session.stderr_file
    stderr_open_before = not stderr_file.closed
    stderr_file.close()
    result = {
        "case": case,
        "transport": "single 44-byte RIFF/WAV header declaring full data length, followed by raw s16le 48k stereo chunks on stdin",
        "command": raw_result.get("command", getattr(session, "cmd", None)),
        "pid": raw_result["pid"],
        "t0_perf_counter": session.t0,
        "declared_data_bytes": declared_data_bytes,
        "declared_payload_duration_s": declared_data_bytes / BYTES_PER_SECOND,
        "provided_payload_bytes": len(sent_payload),
        "provided_payload_duration_s": len(sent_payload) / BYTES_PER_SECOND,
        "provided_chunks": len(chunks),
        "header_bytes": HEADER_BYTES,
        "header_and_first_chunk_start_offset_ms": timeline[0]["write_start_offset_ms"] if timeline else None,
        "write_timeline": timeline,
        "inter_chunk_gap_ms": inter_chunk_gaps_ms,
        "injected_delays_before_chunk_s": {
            str(key): value for key, value in (delays_before or {}).items()
        },
        "measured_injected_gap_ms": (
            round(timeline[1]["write_start_offset_ms"] - timeline[0]["write_done_offset_ms"], 3)
            if len(timeline) > 1 and delays_before and 1 in delays_before else None
        ),
        "expected": expected,
        "ledger": {
            "bytes_written_total_including_header": total_written,
            "payload_bytes_written": payload_written,
            "payload_duration_written_s": None if payload_written is None else payload_written / BYTES_PER_SECOND,
            "chunks_completed": raw_result["chunks_completed"],
            "input_chunks_provided": raw_result["chunks_expected"],
            "provided_chunks_not_written": max(0, len(chunks) - raw_result["chunks_completed"]),
            "declared_chunks_required": (declared_data_bytes + CHUNK_BYTES - 1) // CHUNK_BYTES,
            "declared_chunks_not_provided": max(
                0,
                (declared_data_bytes + CHUNK_BYTES - 1) // CHUNK_BYTES - len(chunks),
            ),
            "all_declared_payload_written": raw_result["all_declared_payload_written"],
            "all_provided_chunk_bytes_accounted": total_written == expected["expected_written_total_bytes"],
            "stream_sha256_actual_written": raw_result["stream_sha256"],
            "stream_sha256_expected": expected["expected_stream_sha256"],
            "stream_sha256_matches_expected_written_bytes": raw_result["stream_sha256"] == expected["expected_stream_sha256"],
            "feed_reason": raw_result["feed_reason"],
            "feed_error": raw_result.get("feed_error"),
        },
        "returncode": raw_result["returncode"],
        "timed_out": raw_result["timed_out"],
        "process_exited": session.proc.poll() is not None,
        "wall_s": raw_result["wall_s"],
        "audio_duration_s": len(raw) / BYTES_PER_SECOND,
        "wall_minus_audio_duration_ms": round((raw_result["wall_s"] - len(raw) / BYTES_PER_SECOND) * 1000, 3),
        "process_alive_samples": raw_result["process_alive_samples"],
        "writer_thread_exited": raw_result["thread_exited"],
        "writer_thread_done_offset_ms": raw_result["thread_join_wait_ms"],
        "stderr_nonempty": bool(stderr_text),
        "stderr": stderr_text[:4000],
        "cleanup": {
            "process_exited": session.proc.poll() is not None,
            "stdin_closed_after_wait": stdin_closed,
            "stderr_tempfile_open_before_explicit_close": stderr_open_before,
            "stderr_tempfile_closed_after_explicit_close": bool(stderr_file.closed),
            "writer_thread_alive_after_wait": session.thread.is_alive(),
        },
    }
    return result, session


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M2-RT-P0 ffplay instrument-validation probe")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--canonical-wav", type=Path, default=DEFAULT_CANONICAL)
    args = parser.parse_args(argv)

    started_utc = datetime.now(timezone.utc).isoformat()
    tool = inspect_ffplay()
    ffplay = Path(tool["resolved_path"])
    canonical_info, canonical_raw = inspect_canonical_wav(args.canonical_wav)
    report: dict = {
        "schema": SCHEMA,
        "purpose": "M2-RT-P0 ffplay instrument validation only; no MediaStudio PCM Worker, no formal acceptance verdict",
        "started_utc": started_utc,
        "probe": {
            "script": str(Path(__file__).resolve()),
            "script_sha256": sha256_file(Path(__file__).resolve()),
            "python_executable": sys.executable,
            "python_version": sys.version,
            "platform": platform.platform(),
            "cwd": os.getcwd(),
            "cwd_used_for_relative_paths": False,
            "env_TEMP": os.environ.get("TEMP"),
            "env_TMP": os.environ.get("TMP"),
            "env_PYTHONPATH": os.environ.get("PYTHONPATH"),
        },
        "tool": tool,
        "reused_legacy_writer": {
            "module_file": str(Path(legacy.__file__).resolve()),
            "module_sha256": sha256_file(Path(legacy.__file__).resolve()),
            "usage": "imported PipeSession, wav_header, pcm_sine and split_chunks; historic main() not called",
        },
        "canonical_wav": canonical_info,
        "scope": {
            "device_output_underrun": "not_measured",
            "audible_sound_verified": False,
            "meaning_of_stream_rc0": "process exit only; not proof of delivery completeness, audio continuity or device underrun",
            "healthy_gap_controls_are_separate_ffplay_processes": True,
            "normal_healthy_feed_pacing": "natural blocking pipe backpressure in a writer thread; no sleep pacing",
            "gap_control_only": "deliberate sleep before the second 1-second chunk",
        },
        "cases": {},
    }

    baseline = run_wav_file_baseline(ffplay, args.canonical_wav.resolve(), canonical_info, timeout_s=30.0)
    report["cases"]["wav_file_baseline"] = baseline

    healthy_raw = legacy.pcm_sine(5.5, 440.0)
    healthy_chunks = legacy.split_chunks(healthy_raw)
    healthy, healthy_session = run_stream_case(
        "healthy_stream",
        ffplay=ffplay,
        raw=healthy_raw,
        chunks=healthy_chunks,
        declared_data_bytes=len(healthy_raw),
        timeout_s=20.0,
    )
    report["cases"]["healthy_stream"] = healthy

    gap, gap_session = run_stream_case(
        "one_second_gap",
        ffplay=ffplay,
        raw=healthy_raw,
        chunks=legacy.split_chunks(healthy_raw),
        declared_data_bytes=len(healthy_raw),
        timeout_s=20.0,
        delays_before={1: 1.0},
    )
    report["cases"]["one_second_gap"] = gap

    early, early_session = run_stream_case(
        "early_eof",
        ffplay=ffplay,
        raw=healthy_raw,
        chunks=healthy_chunks[:1],
        declared_data_bytes=len(healthy_raw),
        timeout_s=20.0,
    )
    report["cases"]["early_eof"] = early

    stream_sessions = {
        "healthy_stream": healthy_session,
        "one_second_gap": gap_session,
        "early_eof": early_session,
    }
    case_pids = [c["pid"] for c in report["cases"].values()]

    report["after_all_cases"] = {
        "case_pids": case_pids,
        "case_pid_count": len(case_pids),
        "all_case_pids_unique": len(case_pids) == len(set(case_pids)),
        "active_legacy_feeder_threads": [
            t.name for t in threading.enumerate() if t.name.startswith("Phase184-PCM-Feeder")
        ],
        "baseline_process_exited": report["cases"]["wav_file_baseline"]["exited"],
        "stream_processes_exited": {
            name: session.proc.poll() is not None for name, session in stream_sessions.items()
        },
        "writer_threads_exited": {
            name: not session.thread.is_alive() for name, session in stream_sessions.items()
        },
        "all_case_processes_exited": report["cases"]["wav_file_baseline"]["exited"]
        and all(session.proc.poll() is not None for session in stream_sessions.values()),
        "all_writer_threads_exited": all(
            not session.thread.is_alive() for session in stream_sessions.values()
        ),
    }
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {
        "output_json": str(args.out),
        "tool": {"path": tool["resolved_path"], "sha256": tool["sha256"], "version": tool["version_first_line"]},
        "cases": {
            name: {
                "pid": c.get("pid"),
                "returncode": c["returncode"],
                "timed_out": c["timed_out"],
                "wall_s": c["wall_s"],
                "stderr_nonempty": c["stderr_nonempty"],
            }
            for name, c in report["cases"].items()
        },
        "after_all_cases": report["after_all_cases"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
