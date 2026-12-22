#!/usr/bin/env python3
"""Phase 1.8.4-0 Gate 2: independent Windows ffplay streaming-WAV pipe feasibility."""
from __future__ import annotations
from array import array
import json
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]; OUT = ROOT / "docs/evidence/phase184_gapless_feeder.json"
FFPLAY = shutil.which("ffplay"); SR = 48000; CHANNELS = 2; SAMPLE_WIDTH = 2; CHUNK_SAMPLES = SR


def pcm_sine(seconds: float, freq: float = 440.0) -> bytes:
    n = round(seconds * SR); samples = array("h")
    for i in range(n):
        value = int(8000 * math.sin(2 * math.pi * freq * i / SR)); samples.append(value); samples.append(value)
    return samples.tobytes()


def split_chunks(raw: bytes) -> list[bytes]:
    stride = CHUNK_SAMPLES * CHANNELS * SAMPLE_WIDTH
    return [raw[i:i+stride] for i in range(0, len(raw), stride)]


def wav_header(total_data_bytes: int, sample_rate: int = SR, channels: int = CHANNELS, bits: int = SAMPLE_WIDTH * 8) -> bytes:
    block_align = channels * SAMPLE_WIDTH
    return (
        b"RIFF" + struct.pack("<I", 36 + total_data_bytes) + b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, sample_rate, sample_rate * block_align, block_align, bits)
        + b"data" + struct.pack("<I", total_data_bytes)
    )


class PipeSession:
    """One ffplay process consuming one continuous RIFF/WAV stream over stdin.

    The file header declares the full expected PCM byte length. Each chunk is raw
    little-endian s16le stereo PCM appended without per-chunk headers/restarts.
    """
    def __init__(self, chunks: list[bytes], *, declared_data_bytes: int | None = None, delays_before: dict[int, float] | None = None, label: str = "") -> None:
        self.label = label; self.chunks = chunks; self.delays = delays_before or {}
        self.declared_bytes = declared_data_bytes if declared_data_bytes is not None else sum(len(c) for c in chunks)
        self.t0 = time.perf_counter(); self.chunk_events: list[dict] = []; self.bytes_written = 0; self.reason = "not_started"; self.error: str | None = None
        self.stream_hasher = hashlib.sha256()
        self.thread_done_at: float | None = None; self.header_bytes = 44
        self.stderr_file = tempfile.TemporaryFile()
        cmd = [FFPLAY, "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit", "-i", "pipe:0"]
        self.cmd = cmd
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.stderr_file, bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.pid = self.proc.pid; self.thread = threading.Thread(target=self._feed, name="Phase184-PCM-Feeder", daemon=True); self.thread.start()

    def _write_all(self, data: bytes) -> int:
        fd = self.proc.stdin.fileno(); view = memoryview(data); offset = 0
        while offset < len(view):
            n = os.write(fd, view[offset:offset + 262144]); offset += n; self.bytes_written += n; self.stream_hasher.update(view[offset-n:offset])
        return offset

    def _feed(self) -> None:
        try:
            self._write_all(wav_header(self.declared_bytes))
            for index, data in enumerate(self.chunks):
                delay = self.delays.get(index, 0.0)
                if delay > 0: time.sleep(delay)
                started = time.perf_counter()
                self._write_all(data)
                self.chunk_events.append({"index": index, "bytes": len(data), "write_started_at": started, "write_done_at": time.perf_counter(), "elapsed_ms": round((time.perf_counter()-started)*1000, 3)})
            self.reason = "complete"
        except (BrokenPipeError, OSError, ValueError) as exc:
            self.reason = type(exc).__name__; self.error = str(exc)
        finally:
            try: self.proc.stdin.close()
            except Exception: pass
            self.thread_done_at = time.perf_counter()

    def stderr_text(self) -> str:
        try:
            self.stderr_file.seek(0); text = self.stderr_file.read().decode("utf-8", "replace")
            return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).strip()
        except Exception: return ""

    def wait(self, timeout: float, *, collect_during: bool = False) -> dict:
        alive_during: list[bool] = []; deadline = time.monotonic() + timeout
        while self.proc.poll() is None and time.monotonic() < deadline:
            alive_during.append(True); time.sleep(0.03)
        rc = self.proc.poll()
        if rc is None:
            self.proc.kill(); rc = self.proc.wait(timeout=3); timed_out = True
        else: timed_out = False
        self.thread.join(timeout=3); exited_at = time.perf_counter()
        err = self.stderr_text()
        return {"label": self.label, "pid": self.pid, "returncode": rc, "timed_out": timed_out, "wall_s": round(exited_at-self.t0, 3), "stderr": err[:1200], "stderr_nonempty": bool(err), "feed_reason": self.reason, "feed_error": self.error, "thread_exited": not self.thread.is_alive(), "thread_join_wait_ms": round(((self.thread_done_at or exited_at)-self.t0)*1000, 3), "bytes_written_total_including_header": self.bytes_written, "stream_sha256": self.stream_hasher.hexdigest(), "chunks_completed": len(self.chunk_events), "chunks_expected": len(self.chunks), "all_declared_payload_written": self.bytes_written == self.header_bytes + self.declared_bytes, "process_alive_samples": len(alive_during), "chunk_write_events": self.chunk_events}

    def request_stop(self, *, kill: bool = False, timeout: float = 5.0) -> dict:
        stop_at = time.perf_counter(); alive_before = self.proc.poll() is None; writer_was_alive = self.thread.is_alive()
        if alive_before:
            (self.proc.kill if kill else self.proc.terminate)()
        exit_wall = time.perf_counter(); rc = self.proc.poll()
        if rc is None:
            try: rc = self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill(); rc = self.proc.wait(timeout=3)
        exited_at = time.perf_counter(); self.thread.join(timeout=timeout); joined_at = time.perf_counter()
        err = self.stderr_text()
        return {"pid": self.pid, "process_alive_before_stop": alive_before, "writer_thread_alive_before_stop": writer_was_alive, "stop_kind": "kill" if kill else "terminate", "returncode": rc, "process_exit_wall_ms": round((exited_at-stop_at)*1000, 3), "writer_thread_exited": not self.thread.is_alive(), "writer_thread_join_ms": round((joined_at-stop_at)*1000, 3), "feed_reason": self.reason, "feed_error": self.error, "bytes_written_including_header": self.bytes_written, "chunks_started": len(self.chunk_events), "stderr": err[:800]}


def main() -> int:
    if not FFPLAY: raise FileNotFoundError("ffplay")
    out: dict = {"schema": "mediastudio.phase184.gapless-feeder.v1", "ffplay": Path(FFPLAY).name, "ffplay_found_on_path": True, "python_pid": os.getpid(), "command": "ffplay -hide_banner -loglevel error -nodisp -autoexit -i pipe:0", "transport": "single RIFF/WAV header declaring full PCM byte length on stdin, followed by raw s16le stereo 48k chunks (no headers between chunks, no restart)"}
    # Environment API check: ffplay does not expose raw-PCM demuxer -ar/-ac flags; a WAV header on stdin is accepted.
    probe = subprocess.run([FFPLAY, "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit", "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "pipe:0"], input=b"", stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out["environment_probe"] = {"raw_flags_returncode": probe.returncode, "raw_flags_stderr": probe.stderr.decode("utf-8", "replace").strip()[:400], "finding": "ffplay 9.0.1 does not accept -ar/-ac raw input options; streaming WAV header over stdin is used and validated instead."}
    # 1. Normal continuous multi-chunk stream: 5.5 s = five 1s chunks + short 0.5s tail.
    raw = pcm_sine(5.5); chunks = split_chunks(raw); normal = PipeSession(chunks, label="normal_5.5s_6chunks"); normal_result = normal.wait(12)
    normal_result.update({"elapsed_minus_audio_s": round(normal_result["wall_s"]-5.5, 3), "single_pid_observed": normal_result["pid"] == normal.pid, "expected_pcm_bytes": len(raw), "payload_bytes": sum(len(c) for c in chunks), "all_chunks_written": normal_result["chunks_completed"] == len(chunks), "pid_alive_until_feed_complete": normal_result["returncode"] == 0 and normal_result["feed_reason"] == "complete"}); out["normal"] = normal_result
    # 2. Pause-like stop while a long feeder may be blocked by downstream backpressure.
    block = pcm_sine(1.0); long_chunks = [block] * 600; large = PipeSession(long_chunks, label="stop_blocked_writer_600s")
    time.sleep(0.9); before = {"process_alive": large.proc.poll() is None, "writer_alive": large.thread.is_alive(), "bytes_written": large.bytes_written, "chunks_completed": len(large.chunk_events)}
    pause = large.request_stop(kill=False, timeout=5); pause.update({"before_stop": before}); out["pause_terminate"] = pause
    # 3. Crash-like kill while writer active.
    crash = PipeSession([block] * 600, label="crash_blocked_writer_600s"); time.sleep(0.9)
    before = {"process_alive": crash.proc.poll() is None, "writer_alive": crash.thread.is_alive(), "bytes_written": crash.bytes_written, "chunks_completed": len(crash.chunk_events)}
    killed = crash.request_stop(kill=True, timeout=5); killed.update({"before_stop": before}); out["crash_kill"] = killed
    # 4. Seek = abandon old process/pipe/epoch, then new process receives WAV header for exact new sample slice.
    old_raw = pcm_sine(8.0, 330); seek_target_sample = 2 * SR
    old = PipeSession(split_chunks(old_raw), label="seek_old_8s"); time.sleep(0.75); old_stop = old.request_stop(kill=False, timeout=5)
    new_slice = old_raw[seek_target_sample*4:]; new = PipeSession(split_chunks(new_slice), label="seek_new_from_sample96000")
    new_result = new.wait(8); first_bytes_event = new.chunk_events[0] if new.chunk_events else None
    expected_stream_sha = hashlib.sha256(wav_header(len(new_slice)) + new_slice).hexdigest()
    out["seek_epoch_replace"] = {"old": old_stop, "new": new_result, "old_pid": old.pid, "new_pid": new.pid, "new_pid_differs": old.pid != new.pid, "target_sample": seek_target_sample, "expected_new_pcm_bytes": len(new_slice), "expected_stream_sha256": expected_stream_sha, "new_pcm_matches_exact_target_slice": new_result["chunks_completed"] == len(split_chunks(new_slice)) and new_result["stream_sha256"] == expected_stream_sha and len(new_slice) == len(old_raw[seek_target_sample*4:]), "old_process_dead_before_new_completion": old.proc.poll() is not None}
    # 5. Deliberate producer starvation after first second, then resume on same pipe.
    slow_raw = pcm_sine(3.0, 550); slow_chunks = split_chunks(slow_raw); slow = PipeSession(slow_chunks, delays_before={1: 1.8}, label="starvation_1.8s_gap_after_first_chunk")
    deadline = time.monotonic()+2; alive_during_starve = []
    while slow.thread.is_alive() and len(slow.chunk_events) < 2 and time.monotonic() < deadline:
        alive_during_starve.append(slow.proc.poll() is None); time.sleep(0.05)
    slow_result = slow.wait(9); slow_result.update({"forced_starvation_s": 1.8, "process_alive_samples_during_starve": sum(alive_during_starve), "process_exit_samples_during_starve": alive_during_starve.count(False), "forced_start_delay_minimum_elapsed_s": round(slow_result["chunk_write_events"][1]["write_started_at"]-slow_result["chunk_write_events"][0]["write_done_at"], 3) if len(slow_result["chunk_write_events"])>1 else None}); out["starvation"] = slow_result
    # 6. Early EOF: header promises 4s, close stdin after 1s. ffplay rc0 does NOT prove stream complete.
    eof_raw = pcm_sine(4.0, 660); eof = PipeSession(split_chunks(eof_raw)[:1], declared_data_bytes=len(eof_raw), label="early_eof_declared_4s_sent_1s"); eof_result = eof.wait(6); eof_result.update({"declared_pcm_bytes": len(eof_raw), "payload_bytes_sent": sum(len(c) for c in split_chunks(eof_raw)[:1]), "all_declared_sent": False}); out["early_eof"] = eof_result
    out["findings"] = {"normal": "single PID consumed all contiguous chunks+short tail; complete feed closed stdin then autoexit rc0", "pipe_backpressure": "writer thread may block in os.write while ffplay buffer is full; terminate/kill must release it", "pause": "terminate releases blocked feeder and exits thread; no in-place pause of stream tested", "seek": "must destroy old ffplay/pipe epoch and start new process with WAV header declaring remaining PCM bytes from exact target sample", "starvation": "open stdin with no data does not necessarily end ffplay; it waits; ffplay rc0 cannot distinguish complete versus early EOF", "conclusion_scope": "transport/process feasibility only: does not acoustically capture speaker output, so sample-gapless audible quality still depends on continuous raw stream and zero underrun scheduling."}
    out["gates"] = {
        "normal_single_pid_all_chunks_rc0": normal_result["returncode"] == 0 and normal_result["feed_reason"] == "complete" and normal_result["chunks_completed"] == len(chunks) and normal_result["all_declared_payload_written"] and normal_result["thread_exited"],
        "normal_no_stderr_error": not normal_result["stderr_nonempty"],
        "pause_terminate_releases_blocked_writer": pause["writer_thread_exited"],
        "crash_kill_releases_writer": killed["writer_thread_exited"],
        "seek_new_pid_exact_target_slice_completes": old.pid != new.pid and new_result["returncode"] == 0 and new_result["feed_reason"] == "complete" and out["seek_epoch_replace"]["new_pcm_matches_exact_target_slice"],
        "starvation_process_did_not_abnormally_exit": slow_result["returncode"] == 0 and slow_result["feed_reason"] == "complete" and slow_result["process_exit_samples_during_starve"] == 0 and slow_result["thread_exited"],
        "early_eof_rc0_is_ambiguous_recorded": eof_result["returncode"] == 0 and not eof_result["all_declared_payload_written"],
    }
    OUT.parent.mkdir(parents=True, exist_ok=True); OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"normal": {k: normal_result.get(k) for k in ("pid","returncode","wall_s","chunks_completed","chunks_expected","all_declared_payload_written","feed_reason","stderr")}, "normal_write_events_ms": [e["elapsed_ms"] for e in normal.chunk_events], "pause": {k: pause.get(k) for k in ("before_stop","writer_thread_exited","writer_thread_join_ms","process_exit_wall_ms","feed_reason")}, "crash": {k: killed.get(k) for k in ("before_stop","writer_thread_exited","writer_thread_join_ms","process_exit_wall_ms","feed_reason")}, "seek": {"old_pid": old.pid,"new_pid": new.pid,"new_rc":new_result["returncode"],"new_s":new_result["wall_s"],"exact":out["seek_epoch_replace"]["new_pcm_matches_exact_target_slice"]}, "starve": {"alive": slow_result["process_alive_samples_during_starve"], "dead":slow_result["process_exit_samples_during_starve"], "delay":slow_result["forced_start_delay_minimum_elapsed_s"],"rc":slow_result["returncode"]}, "early_eof":{"rc":eof_result["returncode"],"sent":eof_result["bytes_written_total_including_header"],"declared_bytes":len(eof_raw),"all_declared":eof_result["all_declared_payload_written"]}, "gates":out["gates"]}, ensure_ascii=False, indent=2))
    return 0 if all(out["gates"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
