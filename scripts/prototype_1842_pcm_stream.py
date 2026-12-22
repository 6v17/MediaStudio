#!/usr/bin/env python3
"""Phase 1.8.4-2 standalone bounded PCM reader prototype (research only).

The production Host/old WAV path/Cache/Feeder are untouched. A fresh MLT child
per stream emits one continuous raw s16le stdout stream. This module owns the
blocking pipe read on a normal Python thread and exposes at most max_buffer_bytes
of PCM to a consumer. Stopping the reader lets the OS pipe block the MLT writer:
no unbounded userspace buffering. Cancellation terminates the child and joins
the reader before returning.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
CHILD_PYTHON = getattr(sys, "_base_executable", sys.executable)
BYTES_PER_SAMPLE_FRAME = 4; SR = 48000
PRIORITY_FLAGS = {"normal": 0, "below_normal": 0x00004000, "idle": 0x00000040}


def child_env() -> dict:
    site = Path(sys.prefix) / "Lib" / "site-packages"; old = os.environ.get("PYTHONPATH", "")
    return {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(site) + (os.pathsep + old if old else "")}


def emit_child(project_path: str, start_frame: int) -> int:
    """Only stdout is binary PCM. Diagnostics are line-JSON on stderr."""
    from mediastudio.core.project import Project
    from mediastudio.engines.mlt.compiler import MltProjectCompiler
    def mark(stage, **extra): sys.stderr.write(json.dumps({"stage": stage, **extra}) + "\n"); sys.stderr.flush()
    path = Path(project_path).resolve(); project = Project.load(path, check_files=False); sequence = project.active_sequence
    session = MltProjectCompiler(preview_width=240).compile(project, sequence_id=sequence.id, base_dir=path.parent); consumer = None
    try:
        consumer = session._mlt.Consumer(session._profile, "avformat")
        if not consumer.is_valid(): raise RuntimeError("invalid avformat consumer")
        props = {"target": "pipe:1", "f": "s16le", "format": "s16le", "acodec": "pcm_s16le", "ar": str(session.audio_sample_rate), "ac": "2", "vn": "1", "real_time": "-1"}
        for key, value in props.items():
            rc = consumer.set(key, value)
            if rc != 0: raise RuntimeError(f"consumer.set({key}={value!r}) rc={rc}")
        session._tractor.set_speed(1.0); session._tractor.seek(int(start_frame))
        rc_connect = consumer.connect(session._tractor)
        if rc_connect != 0: raise RuntimeError(f"consumer.connect rc={rc_connect}")
        mark("stream_begin", pid=os.getpid(), start_frame=int(start_frame)); t = time.perf_counter(); rc_run = int(consumer.run()); run_ms = (time.perf_counter()-t)*1000
        mark("run_returned", rc=rc_run, run_ms=round(run_ms, 3))
        # Required cleanup order in this MLT build: stop BEFORE releasing Consumer.
        rc_stop = consumer.stop(); mark("post_run_consumer_stop", rc=str(rc_stop))
        consumer = None; mark("consumer_released"); session.close(); session = None; mark("session_closed")
        return rc_run
    finally:
        if session is not None:
            try: session.close()
            except Exception: pass


def parse_markers(stderr: str) -> list[dict]:
    result = []
    for line in stderr.splitlines():
        try:
            value = json.loads(line)
            if isinstance(value, dict) and "stage" in value: result.append(value)
        except ValueError: pass
    return result


class BoundedPcmStream:
    """One MLT child + dedicated blocking-reader thread + bounded byte buffer."""
    def __init__(self, project_path: str | Path, *, start_frame: int = 0, max_buffer_bytes: int = 192000, priority: str = "normal", label: str = "") -> None:
        if max_buffer_bytes < BYTES_PER_SAMPLE_FRAME or max_buffer_bytes % BYTES_PER_SAMPLE_FRAME: raise ValueError("max_buffer_bytes must be a positive multiple of 4")
        if priority not in PRIORITY_FLAGS: raise ValueError(priority)
        self.project_path = Path(project_path).resolve(); self.start_frame = int(start_frame); self.max_buffer_bytes = int(max_buffer_bytes); self.label = label or f"pcm-start-{start_frame}-buf-{max_buffer_bytes}"
        self._condition = threading.Condition(); self._buffer = bytearray(); self._stop = False; self._eof = False; self._reader_error: str | None = None
        self.total_received = 0; self.total_consumed = 0; self.peak_buffer_bytes = 0; self.reads = 0; self.reader_waits_for_space = 0; self.reader_waited_for_space_ms = 0.0
        self.arrival_events: list[tuple[float, int, int]] = []; self.bytes_by_second: list[dict] = []
        self.consumed_sha = hashlib.sha256(); self.received_sha = hashlib.sha256()
        self.stderr_file = tempfile.TemporaryFile(); started = time.perf_counter(); self.spawned_at = started
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | PRIORITY_FLAGS[priority]
        self.proc = subprocess.Popen([CHILD_PYTHON, "-u", str(Path(__file__).resolve()), "--emit-project", str(self.project_path), str(self.start_frame)], stdout=subprocess.PIPE, stderr=self.stderr_file, bufsize=0, creationflags=flags, env=child_env())
        self.pid = self.proc.pid; self.priority = priority; self.thread = threading.Thread(target=self._reader, name=f"PCMReader-{self.pid}", daemon=True); self.thread.start()
        self._started_reader = time.perf_counter()

    def _reader(self) -> None:
        fd = self.proc.stdout.fileno()
        try:
            while True:
                with self._condition:
                    while not self._stop and len(self._buffer) >= self.max_buffer_bytes: self._condition.wait()
                    if self._stop: break
                    capacity = self.max_buffer_bytes - len(self._buffer)
                t_wait = time.perf_counter()
                data = os.read(fd, min(262144, capacity))
                now = time.perf_counter()
                if data:
                    with self._condition:
                        self.total_received += len(data); self.received_sha.update(data); self.reads += 1
                        if not self.arrival_events and self._stop is False: self.arrival_events.append((now-self.spawned_at, len(data), self.total_received))
                        while self.total_received >= (len(self.bytes_by_second)+1)*SR*BYTES_PER_SAMPLE_FRAME:
                            second = len(self.bytes_by_second)+1; self.bytes_by_second.append({"audio_second": second, "available_at_ms": round((now-self.spawned_at)*1000, 3), "bytes_received_by_then": self.total_received})
                        self._buffer.extend(data); self.peak_buffer_bytes = max(self.peak_buffer_bytes, len(self._buffer)); self._condition.notify_all()
                else:
                    with self._condition: self._eof = True; self._condition.notify_all()
                    break
        except (OSError, ValueError) as exc:
            with self._condition:
                if not self._stop: self._reader_error = f"{type(exc).__name__}: {exc}"
                self._eof = True; self._condition.notify_all()
        finally:
            self.reader_exited_at = time.perf_counter()

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if max_bytes <= 0: return b""
        deadline = None if timeout is None else time.monotonic()+timeout
        with self._condition:
            while not self._buffer and not self._eof and not self._stop:
                remaining = None if deadline is None else deadline-time.monotonic()
                if remaining is not None and remaining <= 0: return b""
                self._condition.wait(timeout=remaining)
            if not self._buffer: return b""
            n = min(int(max_bytes), len(self._buffer)); data = bytes(self._buffer[:n]); del self._buffer[:n]
            self.total_consumed += n; self.consumed_sha.update(data); self._condition.notify_all(); return data

    def drain_all(self, *, timeout: float = 120.0, hash_only: bool = False) -> bytes | None:
        chunks = None if hash_only else bytearray(); deadline = time.monotonic()+timeout
        while True:
            remaining = deadline-time.monotonic()
            if remaining <= 0: raise TimeoutError(f"{self.label}: drain timeout")
            data = self.read(262144, timeout=remaining)
            if data:
                if chunks is not None: chunks.extend(data)
                continue
            with self._condition:
                if self._eof and not self._buffer: break
                if self._stop: break
        self.thread.join(timeout=5)
        return bytes(chunks) if chunks is not None else None

    def finish(self, *, timeout: float = 10.0) -> dict:
        self.thread.join(timeout=timeout)
        if self.thread.is_alive(): raise TimeoutError(f"{self.label}: reader did not exit after EOF")
        try: rc = self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired: self.proc.kill(); rc = self.proc.wait(timeout=3)
        return self._snapshot(rc)

    def cancel(self, *, timeout: float = 5.0) -> dict:
        t = time.perf_counter()
        with self._condition: self._stop = True; self._condition.notify_all()
        was_alive = self.proc.poll() is None
        if was_alive: self.proc.terminate()
        try: rc = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try: rc = self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired: rc = None
        proc_exit = time.perf_counter()
        self.thread.join(timeout=timeout); joined = time.perf_counter()
        result = self._snapshot(rc)
        result.update({"cancel_started_at_s": round(t-self.spawned_at, 3), "child_alive_at_cancel": was_alive, "child_exit_ms": round((proc_exit-t)*1000, 3), "reader_join_ms": round((joined-t)*1000, 3), "reader_exited": not self.thread.is_alive(), "buffered_bytes_discarded": len(self._buffer), "cancelled": True}); self._buffer.clear()
        return result

    def drain_some_available(self, max_bytes: int) -> bytes:
        with self._condition: n = min(int(max_bytes), len(self._buffer))
        return self.read(n) if n else b""

    def _snapshot(self, rc: int | None) -> dict:
        try:
            self.stderr_file.flush(); self.stderr_file.seek(0); stderr = self.stderr_file.read().decode("utf-8", "replace")
        except Exception: stderr = ""
        markers = parse_markers(stderr)
        first = self.arrival_events[0][0]*1000 if self.arrival_events else None
        return {"label": self.label, "pid": self.pid, "priority": self.priority, "start_frame": self.start_frame, "max_buffer_bytes": self.max_buffer_bytes, "returncode": rc, "returncode_hex": hex(rc & 0xFFFFFFFF) if rc is not None else None, "thread_exited": not self.thread.is_alive(), "reader_error": self._reader_error, "eof_seen": self._eof, "first_pcm_available_ms": round(first, 3) if first is not None else None, "total_received_bytes": self.total_received, "total_consumed_bytes": self.total_consumed, "received_samples": self.total_received // 4, "received_remainder_mod4": self.total_received % 4, "peak_buffer_bytes": self.peak_buffer_bytes, "buffer_never_exceeded_capacity": self.peak_buffer_bytes <= self.max_buffer_bytes, "read_calls": self.reads, "received_sha256": self.received_sha.hexdigest(), "consumed_sha256": self.consumed_sha.hexdigest(), "bytes_by_second": self.bytes_by_second, "child_elapsed_to_reader_exit_s": round((getattr(self, "reader_exited_at", time.perf_counter())-self.spawned_at), 3), "markers": markers, "stderr_tail": stderr[-1200:]}

    def close_files(self) -> None:
        try: self.proc.stdout.close()
        except Exception: pass
        try: self.stderr_file.close()
        except Exception: pass


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--emit-project": raise SystemExit(emit_child(sys.argv[2], int(sys.argv[3])))
    raise SystemExit("Use --emit-project <project.json> <start_frame> or import BoundedPcmStream")
