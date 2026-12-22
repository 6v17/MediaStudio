#!/usr/bin/env python3
"""Phase 1.8.4-2 prototype: put bounded PCM Reader + realtime sink in a SEPARATE process.

This process owns only the MLT child pipe/buffer/threads. It communicates with
the Qt preview host over a tiny line-JSON stdin/stdout protocol, so blocking
pipe IO and Python byte handling never execute in the Qt host process/GIL.
"""
from __future__ import annotations
import importlib.util
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("prototype_1842_bridge", ROOT / "scripts/prototype_1842_pcm_stream.py"); proto = importlib.util.module_from_spec(spec); spec.loader.exec_module(proto)


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n"); sys.stdout.flush()


def main() -> int:
    if len(sys.argv) != 5: raise SystemExit("usage: prototype_1842_reader_bridge.py project max_buffer_bytes duration_s full|quick")
    project, cap_text, duration_text, mode = sys.argv[1:5]; cap = int(cap_text); duration = float(duration_text); full = mode == "full"; expected = int(duration*192000)
    stream = proto.BoundedPcmStream(project, max_buffer_bytes=cap, label=f"bridge-{mode}-{cap}"); deadline = time.monotonic()+20
    while stream.peak_buffer_bytes < cap and not stream._eof and time.monotonic() < deadline: time.sleep(0.01)
    if stream.peak_buffer_bytes < cap:
        cancelled = stream.cancel(); emit({"event":"failed","error":"prebuffer did not fill","result":cancelled}); return 1
    emit({"event":"ready","pid":stream.pid,"startup": {"first_pcm_available_ms_from_spawn": round(stream.arrival_events[0][0]*1000,3), "time_to_fill_prebuffer_ms": round((time.perf_counter()-stream.spawned_at)*1000,3), "prebuffer_target_bytes":cap, "prebuffer_seconds_audio":cap/192000, "buffer_len_at_play":len(stream._buffer), "reader_thread_alive":stream.thread.is_alive(), "child_pid":stream.pid}})
    command = sys.stdin.readline().strip()
    if command != "start":
        cancelled = stream.cancel(); emit({"event":"completed","mode":"cancelled","cancel":cancelled}); return 0
    t0 = time.perf_counter(); emit({"event":"started","t0_perf":t0}); consumed = 0; starve_ticks = 0; first_starve_at = None; max_lag_bytes = 0
    while True:
        elapsed = time.perf_counter()-t0; target = min(expected, int(elapsed*192000))
        if target > consumed:
            data = stream.drain_some_available(min(target-consumed, 262144))
            if data: consumed += len(data)
            else:
                starve_ticks += 1
                if first_starve_at is None: first_starve_at = elapsed
                time.sleep(0.002)
        else: time.sleep(0.002)
        max_lag_bytes = max(max_lag_bytes, target-consumed)
        if full:
            if consumed >= expected and stream._eof and not stream.thread.is_alive(): break
            # EOF means the producer ended; it does NOT mean a paced consumer
            # has drained the bytes already in the bounded buffer. Keep pacing
            # until consumed==expected. A real failure is handled by timeout or
            # by finish()/received-vs-consumed verification below.
        elif consumed >= expected: break
        if elapsed > duration+20: break
    if full:
        finish = stream.finish(); stream.close_files(); emit({"event":"completed","mode":"full","t0_perf":t0,"sink_consumed_bytes":consumed,"sink_starvation_ticks":starve_ticks,"first_starve_at_s":first_starve_at,"max_lag_bytes":max_lag_bytes,"elapsed_s":round(time.perf_counter()-t0,3),"expected_pcm_bytes":expected,"expected_sha256":"32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10","stream":finish}); return 0
    cancelled = stream.cancel(); stream.close_files(); emit({"event":"completed","mode":"quick","t0_perf":t0,"sink_consumed_bytes":consumed,"sink_starvation_ticks":starve_ticks,"first_starve_at_s":first_starve_at,"max_lag_bytes":max_lag_bytes,"elapsed_s":round(time.perf_counter()-t0,3),"expected_pcm_bytes":expected,"cancel":cancelled}); return 0


if __name__ == "__main__":
    raise SystemExit(main())
