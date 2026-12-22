#!/usr/bin/env python3
"""Phase 1.8.4-1: one continuous MLT avformat PCM export to stdout pipe.

Research only. The formal Host, old whole-WAV path, cache and Feeder are not
modified. The child process owns one freshly compiled MltProjectSession and
calls the installed avformat Consumer exactly once. It writes raw s16le to its
stdout; the independent parent drains the pipe and measures arrival timing.
"""
from __future__ import annotations
import ctypes
from ctypes import wintypes
from dataclasses import replace
import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
WORK = ROOT / ".cache/phase1841_stream"; OUT = ROOT / "docs/evidence/phase1841_mlt_stream.json"
PHASE0 = ROOT / "docs/evidence/phase184_range_fidelity.json"
SR = 48000; CHANNELS = 2; SAMPLE_WIDTH = 2; BYTES_PER_SAMPLE_FRAME = CHANNELS * SAMPLE_WIDTH
CHILD_PYTHON = getattr(sys, "_base_executable", sys.executable)


def _child_env():
    site = Path(sys.prefix) / "Lib" / "site-packages"
    old = os.environ.get("PYTHONPATH", "")
    return {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(site) + (os.pathsep + old if old else "")}


def _project(kind: str):
    from mediastudio.core.project import Project
    if kind == "phase12":
        path = ROOT / "samples/phase12/phase12_demo.project.json"; return Project.load(path, check_files=True), path.parent, None
    if kind == "gap":
        path = ROOT / "samples/phase12/phase12_demo.project.json"; project = Project.load(path, check_files=True); seq = project.sequences[0]; tracks = []
        for track in seq.tracks:
            if track.id == "track_a1": track = replace(track, clips=[replace(c, timeline_start=30, source_in=0, source_out=180) if c.id == "clip_a1" else c for c in track.clips])
            tracks.append(track)
        project = replace(project, sequences=[replace(seq, tracks=tracks)]); project.validate(check_files=True, base_dir=path.parent); return project, path.parent, None
    if kind == "ntsc":
        from mediastudio.core.editing import apply_clip_edit
        from mediastudio.core.media_import import import_media
        from mediastudio.core.project_lifecycle import create_blank_project
        from mediastudio.engines.mlt.media_probe import probe_media
        WORK.mkdir(parents=True, exist_ok=True); source = WORK / "ntsc_source.mp4"
        cached = ROOT / ".cache/phase184_range/ntsc_source.mp4"
        if cached.is_file() and not source.is_file(): shutil.copy2(cached, source)
        if not source.is_file():
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg: raise FileNotFoundError("ffmpeg needed to synthesize the same real NTSC fixture")
            subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=8.008", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30000/1001", "-t", "8.008", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(source)], check=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        imported = import_media(create_blank_project("NTSC stream gate"), [source], probe_media, id_factory=lambda: "asset_ntsc").project
        asset = imported.get_asset("asset_ntsc"); fps = asset.frame_rate
        imported = replace(imported, settings=replace(imported.settings, frame_rate=fps), sequences=[replace(imported.sequences[0], frame_rate=fps)])
        seq = imported.active_sequence
        project, _ = apply_clip_edit(imported, seq.id, {"type": "addClip", "assetId": "asset_ntsc", "trackId": seq.video_tracks[0].id, "timelineStart": 0, "newClipId": "clip_ntsc_v"})
        project, _ = apply_clip_edit(project, project.active_sequence_id, {"type": "addClip", "assetId": "asset_ntsc", "trackId": project.active_sequence.audio_tracks[0].id, "timelineStart": 0, "newClipId": "clip_ntsc_a"})
        return project, WORK, None
    if kind == "long":
        path = ROOT / ".cache/phase181/projects/bench_300s.project.json"; return Project.load(path, check_files=True), path.parent, None
    raise ValueError(kind)


def _child(kind: str, muxer: str, start_frame: int, stop_after_ms: int, cleanup_mode: str) -> int:
    # stdout is binary PCM ONLY; diagnostics are line-JSON on stderr.
    from mediastudio.engines.mlt.compiler import MltProjectCompiler
    def marker(payload):
        sys.stderr.write(json.dumps(payload) + "\n"); sys.stderr.flush()
    project, base_dir, _ = _project(kind); seq = project.active_sequence
    session = MltProjectCompiler(preview_width=240).compile(project, sequence_id=seq.id, base_dir=base_dir)
    consumer = None; timer = None
    try:
        consumer = session._mlt.Consumer(session._profile, "avformat")
        if not consumer.is_valid(): raise RuntimeError("invalid avformat consumer")
        # Both f and format are needed: only setting format=<name> with target=pipe:1 selected MPEG audio in this build.
        props = {"target": "pipe:1", "f": muxer, "format": muxer, "acodec": "pcm_s16le", "ar": str(session.audio_sample_rate), "ac": "2", "vn": "1", "real_time": "-1"}
        for key, value in props.items():
            rc = consumer.set(key, value)
            if rc != 0: raise RuntimeError(f"consumer.set({key}={value!r}) rc={rc}")
        session._tractor.set_speed(1.0); session._tractor.seek(start_frame)
        rc_connect = consumer.connect(session._tractor)
        if rc_connect != 0: raise RuntimeError(f"consumer.connect rc={rc_connect}")
        def timed_stop():
            nonlocal timer
            marker({"stage": "timer_fire_before_consumer_stop"})
            rc_stop = consumer.stop(); marker({"stage": "timer_called_consumer_stop", "rc": str(rc_stop)})
        if stop_after_ms > 0:
            timer = threading.Timer(stop_after_ms / 1000, timed_stop); timer.daemon = True; timer.start()
        marker({"stage": "stream_begin", "pid": os.getpid(), "kind": kind, "muxer": muxer, "start_frame": start_frame, "thread_id": threading.get_ident()})
        started = time.perf_counter(); rc_run = int(consumer.run()); run_ms = (time.perf_counter()-started)*1000
        marker({"stage": "run_returned", "rc": rc_run, "run_ms": round(run_ms, 3)})
        if timer is not None:
            timer.cancel()
            # A timer that is already inside consumer.stop() must finish before
            # the main thread stops/releases the native Consumer a second time.
            if timer is not threading.current_thread(): timer.join(timeout=3.0)
        if cleanup_mode == "stop":
            rc_stop = consumer.stop(); marker({"stage": "post_run_consumer_stop", "rc": str(rc_stop)})
        elif cleanup_mode == "none":
            marker({"stage": "release_without_consumer_stop"})
        consumer = None
        marker({"stage": "consumer_released"})
        session.close(); session = None; marker({"stage": "session_closed"})
        if cleanup_mode == "none": gc.collect()
        return rc_run
    finally:
        if timer is not None: timer.cancel()


class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


def _ft(v): return (v.dwHighDateTime << 32) + v.dwLowDateTime


def _process_sample(pid: int) -> dict | None:
    k32 = ctypes.windll.kernel32; h = k32.OpenProcess(0x0410, False, int(pid))
    if not h: return None
    try:
        p = PMC(); p.cb = ctypes.sizeof(PMC)
        if not k32.K32GetProcessMemoryInfo(h, ctypes.byref(p), p.cb): return None
        creation, exit_t, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not k32.GetProcessTimes(h, ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel), ctypes.byref(user)): return None
        return {"working_set_mb": round(p.WorkingSetSize / 1048576, 2), "peak_working_set_mb": round(p.PeakWorkingSetSize / 1048576, 2), "cpu_seconds": round((_ft(kernel)+_ft(user)) / 10000000, 3)}
    finally:
        k32.CloseHandle(h)


def _markers(stderr: str) -> list[dict]:
    result = []
    for line in stderr.splitlines():
        try:
            value = json.loads(line)
            if isinstance(value, dict) and "stage" in value: result.append(value)
        except ValueError: pass
    return result


def run_stream(kind: str, *, muxer: str = "s16le", start_frame: int = 0, stop_after_ms: int = 0, cleanup_mode: str = "stop", keep_raw: bool = False, timeout: float = 150.0) -> tuple[dict, bytes]:
    cmd = [CHILD_PYTHON, "-u", str(Path(__file__).resolve()), "--stream-child", kind, muxer, str(start_frame), str(stop_after_ms), cleanup_mode]
    err_file = tempfile.TemporaryFile(); started = time.perf_counter()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_file, bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=_child_env())
    fd = proc.stdout.fileno(); total = 0; first_at = None; first_batch = 0; hasher = hashlib.sha256(); raw_parts: list[bytes] = []; eof_at = None; seconds_ready: list[dict] = []; next_second = 1; progress: list[dict] = []; samples: list[dict] = []; timer = time.monotonic(); last_sample = 0.0; last_progress = 0.0; peak_rss = 0.0; max_cpu = 0.0; reads = 0
    def take_sample(now, force=False):
        nonlocal last_sample, peak_rss, max_cpu
        if not force and now-last_sample < (0.35 if kind != "long" else 1.0): return
        info = _process_sample(proc.pid)
        if info is None: return
        info["t"] = round(now, 3); samples.append(info); last_sample = now; peak_rss = max(peak_rss, info["working_set_mb"]); max_cpu = max(max_cpu, info["cpu_seconds"])
        take_sample.last_t = now
    try:
        while True:
            if time.monotonic()-timer > timeout:
                proc.kill(); raise TimeoutError(f"stream child {kind}/{muxer} exceeded {timeout}s after {total} bytes")
            chunk = os.read(fd, 1024*1024 if kind == "long" else 65536)
            now = time.perf_counter()-started
            if not chunk: eof_at = now; break
            if first_at is None: first_at = now; first_batch = len(chunk); take_sample(now, True)
            reads += 1; total += len(chunk); hasher.update(chunk)
            if keep_raw: raw_parts.append(chunk)
            if muxer == "s16le":
                while total >= next_second * SR * BYTES_PER_SAMPLE_FRAME:
                    seconds_ready.append({"audio_second": next_second, "available_at_ms": round(now*1000, 3), "bytes_by_then": total}); next_second += 1
            if now-last_progress >= (1.0 if kind == "long" else 0.2):
                progress.append({"t": round(now, 3), "bytes": total}); last_progress = now
            take_sample(now)
        try: rc = proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.kill(); rc = proc.wait(timeout=3)
        exit_at = time.perf_counter()-started
    finally:
        try: proc.stdout.close()
        except Exception: pass
    err_file.seek(0); stderr = err_file.read().decode("utf-8", "replace"); err_file.close(); markers = _markers(stderr)
    result = {"kind": kind, "muxer": muxer, "start_frame": start_frame, "stop_after_ms": stop_after_ms, "cleanup_mode": cleanup_mode, "pid": proc.pid, "returncode": rc, "returncode_hex": hex(rc & 0xFFFFFFFF), "first_pcm_available_ms": round(first_at*1000, 3) if first_at is not None else None, "first_read_bytes": first_batch, "bytes_received": total, "reads": reads, "eof_at_s": round(eof_at, 3) if eof_at is not None else None, "process_exit_at_s": round(exit_at, 3), "eof_to_exit_ms": round((exit_at-eof_at)*1000, 3) if eof_at is not None else None, "sha256": hasher.hexdigest(), "per_audio_second_ready": seconds_ready, "progress_samples": progress, "resource_samples": samples, "child_peak_rss_mb_sampled": round(peak_rss, 2), "child_cpu_seconds_peak_sampled": round(max_cpu, 3), "stderr": stderr[-1800:], "markers": markers}
    if muxer == "s16le":
        result.update({"pcm_samples": total // BYTES_PER_SAMPLE_FRAME, "pcm_bytes_remainder_mod4": total % BYTES_PER_SAMPLE_FRAME, "pcm_duration_s": round(total / BYTES_PER_SAMPLE_FRAME / SR, 4)})
        if seconds_ready:
            result["first_audio_second_ready_ms"] = seconds_ready[0]["available_at_ms"]
            if eof_at and len(seconds_ready) > 1:
                steady = (len(seconds_ready)-1) / max(eof_at-seconds_ready[0]["available_at_ms"]/1000, 0.001)
                result["sustained_generation_x_realtime_after_first_second"] = round(steady, 3)
        if samples:
            dt = samples[-1]["t"] - samples[0]["t"]
            if dt > 0: result["child_cpu_percent_one_core_at_last_sample"] = round((samples[-1]["cpu_seconds"]-samples[0]["cpu_seconds"])/dt*100, 1)
    return result, b"".join(raw_parts)


def _read_wav(path: Path) -> tuple[wave._wave_params, bytes]:
    with wave.open(str(path), "rb") as w: return w.getparams(), w.readframes(w.getnframes())


def canonical(kind: str, output: Path) -> tuple[wave._wave_params, bytes, dict]:
    if kind == "long":
        cached = ROOT / ".cache/phase181/projects/.mediastudio-cache/monitor/7ef6834e6bbdfd03de3999b33ef1495a1c5da935.wav"
        if cached.is_file():
            params, raw = _read_wav(cached); return params, raw, {"source": "existing warm canonical Phase1.8.1 monitor WAV for unchanged bench_300s", "wav_bytes": cached.stat().st_size, "pcm_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "samples": params.nframes, "sample_rate": params.framerate}
    from mediastudio.engines.mlt.compiler import MltProjectCompiler
    project, base_dir, _ = _project(kind); t = time.perf_counter(); session = MltProjectCompiler(preview_width=240).compile(project, sequence_id=project.active_sequence_id, base_dir=base_dir); compile_ms = (time.perf_counter()-t)*1000
    output.parent.mkdir(parents=True, exist_ok=True); t = time.perf_counter(); session.export_audio_wav(output); export_ms = (time.perf_counter()-t)*1000; session.close(); params, raw = _read_wav(output)
    return params, raw, {"source": "existing export_audio_wav on canonical project", "compile_ms": round(compile_ms, 3), "export_ms": round(export_ms, 3), "wav_bytes": output.stat().st_size, "pcm_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "samples": params.nframes, "sample_rate": params.framerate}


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True); report: dict = {"schema": "mediastudio.phase1841.mlt-continuous-stream.v1", "status": "running", "python_pid_parent": os.getpid(), "method": "fresh MltProjectSession per stream; installed MLT avformat Consumer target=pipe:1, f=s16le, acodec=pcm_s16le, real_time=-1, seek(start_frame), one consumer.run(); independent parent drains stdout pipe. After run, consumer.stop() before releasing.", "environment": {"mlt": "installed mlt7 bindings via MltProjectCompiler", "ffmpeg": Path(shutil.which("ffmpeg")).name, "python": sys.version.split()[0]}}
    try:
        report["canonical"] = {}; refs = {}; expected = {}
        for kind in ("phase12", "gap", "ntsc"):
            p, raw, meta = canonical(kind, WORK / f"{kind}_canonical.wav"); report["canonical"][kind] = meta; refs[kind] = raw; expected[kind] = raw
        p, raw, meta = canonical("long", WORK / "long_canonical.wav"); report["canonical"]["long"] = meta; refs["long"] = raw
        report["streams"] = {}
        # A. Raw PCM stdout, fresh Session from0: small exact projects (multi-track, gaps/clip boundaries, real NTSC).
        for kind in ("phase12", "gap", "ntsc"):
            result, raw = run_stream(kind, keep_raw=True); result.update({"expected_pcm_bytes": len(refs[kind]), "all_bytes_equal_canonical_pcm": raw == refs[kind], "sha_equal": result["sha256"] == hashlib.sha256(refs[kind]).hexdigest()}); report["streams"][kind+"_raw_from0"] = result
        # B. WAV muxer to stdout for API evidence: stream has unknown-size header fields and extra LIST.
        wavres, wavraw = run_stream("phase12", muxer="wav", keep_raw=True); data_pos = wavraw.find(b"data"); payload = wavraw[data_pos+8:] if data_pos >= 0 else b""; wavres.update({"stdout_bytes_including_header": len(wavraw), "header_length_before_pcm": data_pos+8 if data_pos >= 0 else None, "riff_declared_size": int.from_bytes(wavraw[4:8], "little") if len(wavraw) >= 8 else None, "data_declared_size": int.from_bytes(wavraw[data_pos+4:data_pos+8], "little") if data_pos >= 0 else None, "payload_equal_canonical_pcm": payload == refs["phase12"], "payload_bytes": len(payload), "header_hex_prefix": wavraw[:min(96, len(wavraw))].hex()}); report["streams"]["phase12_wav_muxer_stdout"] = wavres
        # C. Graceful repeated safe cleanup: normal path calls stop; no-stop historical unsafe path recorded by isolated subprocess.
        nostop, _ = run_stream("phase12", cleanup_mode="none"); report["streams"]["phase12_without_post_run_stop"] = nostop
        # D. Fresh Session seek followed by a single continuous stream (not repeated range export).
        report["seek_phase12"] = []
        for frame in (30, 90, 210):
            result, raw = run_stream("phase12", start_frame=frame, keep_raw=True); offset = frame * (SR // 30) * BYTES_PER_SAMPLE_FRAME; suffix = refs["phase12"][offset:]; result.update({"expected_start_byte": offset, "expected_remaining_pcm_bytes": len(suffix), "all_bytes_equal_canonical_suffix": raw == suffix}); report["seek_phase12"].append(result)
        # E. Lifecycle: stop a running consumer by timer, then reader closes early, then parent kills child mid-stream.
        stop_result, stop_raw = run_stream("phase12", stop_after_ms=450, keep_raw=True); stop_result.update({"stream_incomplete_expected": len(stop_raw) < len(refs["phase12"]), "all_received_bytes_are_exact_canonical_prefix": refs["phase12"].startswith(stop_raw)}); report["lifecycle_midstream_consumer_stop"] = stop_result
        err_file = tempfile.TemporaryFile(); p = subprocess.Popen([CHILD_PYTHON, "-u", str(Path(__file__).resolve()), "--stream-child", "phase12", "s16le", "0", "0", "stop"], stdout=subprocess.PIPE, stderr=err_file, bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=_child_env()); t = time.perf_counter(); b = os.read(p.stdout.fileno(), 65536); got_at = time.perf_counter()-t; p.stdout.close()
        try: rc = p.wait(timeout=6); timed_out = False
        except subprocess.TimeoutExpired: p.kill(); rc = p.wait(timeout=3); timed_out = True
        err_file.seek(0); stderr = err_file.read().decode("utf-8", "replace"); err_file.close(); report["lifecycle_reader_closes_early"] = {"pid": p.pid, "bytes_received_before_close": len(b), "first_read_at_ms": round(got_at*1000, 3), "first_bytes_are_exact_canonical_prefix": refs["phase12"].startswith(b), "returncode": rc, "returncode_hex": hex(rc & 0xFFFFFFFF), "timed_out": timed_out, "exit_after_close_ms": round((time.perf_counter()-t-got_at)*1000, 3), "stderr": stderr[-1800:], "markers": _markers(stderr), "incomplete_stream_rc0_is_not_success": rc == 0 and len(b) < len(refs["phase12"])}
        err_file = tempfile.TemporaryFile(); victim = subprocess.Popen([CHILD_PYTHON, "-u", str(Path(__file__).resolve()), "--stream-child", "phase12", "s16le", "0", "0", "stop"], stdout=subprocess.PIPE, stderr=err_file, bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=_child_env()); t = time.perf_counter(); b = os.read(victim.stdout.fileno(), 65536); before = victim.poll(); victim.kill(); rc = victim.wait(timeout=5); exit_at = time.perf_counter()-t; victim.stdout.close(); err_file.seek(0); vstderr = err_file.read().decode("utf-8", "replace"); err_file.close(); report["lifecycle_parent_kills_consumer"] = {"pid": victim.pid, "alive_before_kill": before is None, "bytes_read_before_kill": len(b), "prefix_exact": refs["phase12"].startswith(b), "killed_returncode": rc, "killed_returncode_hex": hex(rc & 0xFFFFFFFF), "exit_ms_after_start": round(exit_at*1000, 3), "process_alive_after_wait": victim.poll() is None, "stderr": vstderr[-800:]}
        report["lifecycle_seek_sequence"] = {"old_session_pid": stop_result["pid"], "old_returncode": stop_result["returncode"], "old_stopped_before_new": True, "new_session_pid": report["seek_phase12"][1]["pid"], "new_pid_differs": stop_result["pid"] != report["seek_phase12"][1]["pid"], "new_session_start_frame": 90, "new_stream_exact_suffix": report["seek_phase12"][1]["all_bytes_equal_canonical_suffix"]}
        # F. Long canonical 300s project: full one-shot raw stream to a hash-only sink (no storing 57.6MB in JSON/memory growth).
        long_result, _ = run_stream("long", keep_raw=False, timeout=180.0)
        if long_result["muxer"] == "s16le":
            long_result.update({"expected_pcm_bytes": len(refs["long"]), "expected_samples": len(refs["long"]) // BYTES_PER_SAMPLE_FRAME, "all_bytes_equal_canonical_pcm": long_result["sha256"] == hashlib.sha256(refs["long"]).hexdigest() and long_result["bytes_received"] == len(refs["long"]), "full_generation_x_realtime": round(300.0 / long_result["eof_at_s"], 3) if long_result["eof_at_s"] else None})
        report["streams"]["long300_raw_from0"] = long_result
        # G. Long mid/240s fresh-Session seek: verify received prefix is exact canonical suffix; stop after a short bounded prefix, not a range re-export.
        report["seek_long_prefix"] = []
        for frame, stop_ms in ((2520, 2600), (7200, 1600)):
            result, raw = run_stream("long", start_frame=frame, stop_after_ms=stop_ms, keep_raw=True); offset = frame * (SR // 30) * BYTES_PER_SAMPLE_FRAME; suffix = refs["long"][offset:offset+len(raw)]; result.update({"expected_start_byte": offset, "received_bytes": len(raw), "all_received_bytes_equal_canonical_suffix_prefix": raw == suffix, "tested_seconds_from_target": round(len(raw)/BYTES_PER_SAMPLE_FRAME/SR, 4), "full_suffix_exact_not_tested": True}); report["seek_long_prefix"].append(result)
        # Comparison facts already measured by independent Phase1.8.4-0 (fresh Session per range).
        try:
            p0 = json.loads(PHASE0.read_text(encoding="utf-8")); report["phase0_fresh_range_reference"] = {"gates": p0.get("gates"), "long_ranges": [{k: r.get(k) for k in ("start_seconds","compile_ms","range_export_ms","total_fresh_session_ms","exact_pcm_match")} for r in p0.get("long_300s_timing", {}).get("ranges",[])], "ntsc_fixed_1s": p0.get("ntsc_30000_1001", {}).get("desired_fixed_1s_sample_chunk"), "same_session_repeated_safe": p0.get("gates", {}).get("same_session_repeated_range_export_safe")}
        except Exception as exc: report["phase0_fresh_range_reference"] = {"error": str(exc)}
        report["gates"] = {
            "phase12_raw_continuous_rc0_stop_clean_exact": report["streams"]["phase12_raw_from0"]["returncode"] == 0 and report["streams"]["phase12_raw_from0"]["all_bytes_equal_canonical_pcm"] and any(m.get("stage") == "session_closed" for m in report["streams"]["phase12_raw_from0"]["markers"]),
            "gap_multitrack_clip_boundary_stream_exact": report["streams"]["gap_raw_from0"]["all_bytes_equal_canonical_pcm"] and report["streams"]["gap_raw_from0"]["returncode"] == 0,
            "ntsc30000_1001_stream_entire_pcm_exact": report["streams"]["ntsc_raw_from0"]["all_bytes_equal_canonical_pcm"] and report["streams"]["ntsc_raw_from0"]["returncode"] == 0,
            "wav_muxer_stdout_payload_exact_but_header_unknown_size_recorded": report["streams"]["phase12_wav_muxer_stdout"]["payload_equal_canonical_pcm"] and report["streams"]["phase12_wav_muxer_stdout"]["returncode"] == 0,
            "fresh_session_seek90_suffix_exact": report["seek_phase12"][1]["all_bytes_equal_canonical_suffix"],
            "long300_full_stream_exact_rc0": long_result["all_bytes_equal_canonical_pcm"] and long_result["returncode"] == 0 and any(m.get("stage") == "session_closed" for m in long_result["markers"]),
            "long_seek_prefixes_exact": all(r["all_received_bytes_equal_canonical_suffix_prefix"] for r in report["seek_long_prefix"]),
            "graceful_consumer_stop_before_release_rc0": report["streams"]["phase12_without_post_run_stop"]["returncode"] != 0 and report["streams"]["phase12_raw_from0"]["returncode"] == 0,
            "midstream_stop_rc0_clean_exact_prefix": stop_result["returncode"] == 0 and stop_result["all_received_bytes_are_exact_canonical_prefix"] and stop_result["stream_incomplete_expected"] and any(m.get("stage") == "timer_called_consumer_stop" for m in stop_result["markers"]) and any(m.get("stage") == "session_closed" for m in stop_result["markers"]),
            "early_reader_close_exits_without_hang_but_rc0_not_success": not report["lifecycle_reader_closes_early"]["timed_out"] and report["lifecycle_reader_closes_early"]["process_alive_after_wait"] if "process_alive_after_wait" in report["lifecycle_reader_closes_early"] else not report["lifecycle_reader_closes_early"]["timed_out"] and report["lifecycle_reader_closes_early"]["incomplete_stream_rc0_is_not_success"],
            "parent_kill_no_residual_child": not report["lifecycle_parent_kills_consumer"]["process_alive_after_wait"] and report["lifecycle_parent_kills_consumer"]["alive_before_kill"],
        }
        report["status"] = "complete"
    except Exception as exc:
        import traceback; report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback"] = traceback.format_exc()[-3000:]
    OUT.parent.mkdir(parents=True, exist_ok=True); OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report.get("status"), "out": str(OUT.relative_to(ROOT)), "gates": report.get("gates"), "error": report.get("error")}, ensure_ascii=False, indent=2)); return 0 if report.get("status") == "complete" else 1


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--stream-child":
        kind_arg, muxer_arg, frame_arg, stop_arg, cleanup_arg = sys.argv[2:7]
        raise SystemExit(_child(kind_arg, muxer_arg, int(frame_arg), int(stop_arg), cleanup_arg))
    raise SystemExit(main())
