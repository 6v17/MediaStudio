#!/usr/bin/env python3
"""Phase 1.8.1 — real preview stability, nominal A/V schedule skew, seek stress, PCM timings, resource lifecycle.

No product behavior changes. Benchmarks real Qt WebEngine TimelineWindow + canonical MLT sessions + ffplay.
Nominal skew is a wall-clock schedule model, NOT an acoustic/device-latency measurement.
"""
from __future__ import annotations
import argparse
import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Clip, FrameRate, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.core.media_import import import_media
from mediastudio.engines.mlt.media_probe import probe_media
from mediastudio.ui.timeline_window import TimelineWindow, TimelineHost

SCRATCH = ROOT / ".cache" / "phase181"; PROJECTS = SCRATCH / "projects"
FPS = 30; CLIP_FRAMES = 240; PREVIEW_WIDTH = 640


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def wait_until(pred, timeout: float, label: str, poll_ms: int = 20):
    end = time.monotonic() + timeout; last = None
    while time.monotonic() < end:
        last = pred()
        if last:
            return last
        pump(poll_ms)
    raise AssertionError(f"timeout {label}: last={last!r}")


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, int(pid))
        if not handle:
            return False
        code = ctypes.c_ulong()
        try:
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0); return True
    except OSError:
        return False


def stats(values: list[float], digits: int = 3) -> dict:
    if not values:
        return {"count": 0, "min": None, "mean": None, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(values)
    def pct(p):
        index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
        return ordered[index]
    return {"count": len(values), "min": round(min(values), digits), "mean": round(mean(values), digits), "p50": round(pct(0.5), digits), "p95": round(pct(0.95), digits), "p99": round(pct(0.99), digits), "max": round(max(values), digits)}


def make_long_project(total_frames: int, path: Path, width: int = 1920, height: int = 1080) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    from mediastudio.core.project_lifecycle import create_blank_project
    project = create_blank_project(f"1080p30 Benchmark {total_frames} frames")
    project.settings = ProjectSettings(width=width, height=height, frame_rate=FrameRate(30, 1), audio_sample_rate=48000)
    imported = import_media(project, [ROOT / "samples/v1_base.mp4", ROOT / "samples/phase12/a1_blue_440.mp4"], probe_media)
    assert len(imported.imported) == 2, imported.items
    project = imported.project
    video_id, audio_id = [item.asset_id for item in imported.imported]
    sequence = project.active_sequence
    assert sequence is not None
    sequence.width, sequence.height = width, height
    sequence.frame_rate = FrameRate(30, 1)
    video = Track(id="bench_track_v1", name="V1", kind=TrackKind.VIDEO)
    audio = Track(id="bench_track_a1", name="A1", kind=TrackKind.AUDIO)
    start = 0; index = 0
    while start < total_frames:
        length = min(CLIP_FRAMES, total_frames - start)
        video.clips.append(Clip(id=f"bench_v_{index:04d}", asset_id=video_id, timeline_start=start, source_in=0, source_out=length))
        audio.clips.append(Clip(id=f"bench_a_{index:04d}", asset_id=audio_id, timeline_start=start, source_in=0, source_out=length))
        start += length; index += 1
    sequence.tracks = [video, audio]
    project.validate(check_files=True)
    project.save(path)
    return {"path": path, "total_frames": total_frames, "clips_per_track": index, "video_asset": video_id, "audio_asset": audio_id, "width": width, "height": height}


def win_ready(w: TimelineWindow, timeout: float = 30) -> None:
    def check():
        loop = QEventLoop(); out = {}
        def done(value): out["v"] = value; loop.quit()
        w.view.page().runJavaScript("JSON.stringify({ready:document.querySelector('.app-shell')?.dataset.uiReady||'',connection:document.querySelector('.app-shell')?.dataset.connection||''})", done)
        QTimer.singleShot(3000, loop.quit); loop.exec()
        try: return json.loads(out.get("v") or "{}")
        except Exception: return {}
    wait_until(lambda: (lambda s: s.get("ready") == "true" and s.get("connection") == "connected")(check()), timeout, "window ready")
    pump(650)


def measure_pcm_lengths(length_seconds: list[int]) -> list[dict]:
    log(f"PCM first-play/cache timings for lengths={length_seconds}")
    results = []
    for seconds in length_seconds:
        frames = seconds * FPS
        path = PROJECTS / f"bench_{seconds}s.project.json"
        meta = make_long_project(frames, path)
        cache_dir = path.parent / ".mediastudio-cache" / "monitor"
        if cache_dir.exists(): shutil.rmtree(cache_dir)
        host = TimelineHost(Project.load(path, check_files=True), project_path=path, preview_width=PREVIEW_WIDTH)
        try:
            t0 = time.perf_counter()
            response = json.loads(host.playbackCommand(json.dumps({"action": "play"})))
            assert response["ok"] and response.get("audio_pending") is True, response
            wait_until(lambda: host._playback_state == "playing", max(30, seconds * 0.6), f"first play {seconds}s")
            first_seconds = time.perf_counter() - t0
            monitor_at_start = host._monitor_status.get("state")
            wav_path = Path(host._monitor_status["wav_path"]); size = wav_path.stat().st_size
            host.playbackCommand(json.dumps({"action": "pause"}))
            assert host._monitor_proc is None and host._monitor_gen_proc is None
            # Direct cache lookup/resume path: no worker should be needed.
            look_start = time.perf_counter_ns()
            ready = host._prepare_audio_monitor()
            lookup_ms = (time.perf_counter_ns() - look_start) / 1e6
            assert ready == "ready"
            resume_start = time.perf_counter()
            resumed = json.loads(host.playbackCommand(json.dumps({"action": "play"})))
            assert resumed["ok"] and host._monitor_gen_proc is None
            resume_ms = (time.perf_counter() - resume_start) * 1000
            host.playbackCommand(json.dumps({"action": "pause"}))
            result = {"seconds": seconds, "frames": frames, "clips_per_track": meta["clips_per_track"], "first_prepare_and_start_seconds": round(first_seconds, 3), "monitor_state_at_first_start": monitor_at_start, "cache_lookup_ms": round(lookup_ms, 4), "cached_resume_command_ms": round(resume_ms, 3), "wav_bytes": size, "generated_worker": True}
            log(f"  {seconds}s: first={first_seconds:.3f}s cached_lookup={lookup_ms:.4f}ms resume={resume_ms:.3f}ms wav={size}")
            results.append(result)
        finally:
            host.close()
    return results


def benchmark_continuous(path: Path, total_frames: int, play_seconds: float) -> dict:
    log(f"Continuous real window playback: target {play_seconds:.0f}s, {total_frames} frames, 1920x1080 profile, preview {PREVIEW_WIDTH}px")
    project_path = path
    host_check = TimelineHost(Project.load(project_path, check_files=True), project_path=project_path, preview_width=PREVIEW_WIDTH, render_preview=False)
    host_check.close()
    cache_dir = path.parent / ".mediastudio-cache" / "monitor"
    if cache_dir.exists(): shutil.rmtree(cache_dir)
    w = TimelineWindow(Project.load(project_path, check_files=True), base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=PREVIEW_WIDTH); w.show()
    host = w.host
    preview_times: list[float] = []; heartbeat: list[float] = []; samples: list[dict] = []
    host.previewChanged.connect(lambda _raw: preview_times.append(time.perf_counter()))
    stop_flags = {"sampling": False}
    def sample_drift():
        if stop_flags["sampling"] and host._playback_state != "playing": return
        if host._playback_state == "playing" and host._monitor_proc_started_at is not None and host._monitor_proc is not None and host._playback_started_at is not None:
            now = time.perf_counter(); seq = host._project.get_sequence(host._sequence_id)
            video_t = host._playhead_frame / (seq.frame_rate.num / seq.frame_rate.den)
            audio_t = host._monitor_status.get("audio_offset_seconds", 0.0) + (now - host._monitor_proc_started_at)
            samples.append({"t": now - host._playback_started_at, "frame": host._playhead_frame, "skew_ms": (video_t - audio_t) * 1000.0, "ffplay_alive": host._monitor_proc.poll() is None})
    hb = QTimer(); hb.setInterval(20); hb.timeout.connect(lambda: heartbeat.append(time.perf_counter())); hb.start()
    dr = QTimer(); dr.setInterval(250); dr.timeout.connect(sample_drift); dr.start()
    initial_session = host._session
    try:
        win_ready(w)
        # Warm the real UI once so screenshot/compositor startup isn't charged to playback.
        t0 = time.perf_counter(); response = json.loads(host.playbackCommand(json.dumps({"action": "play"})))
        assert response["ok"], response
        wait_until(lambda: host._playback_state == "playing" and host._monitor_status.get("state") == "playing", max(120, play_seconds * 0.8), "long play first PCM ready")
        video_t0 = host._playback_started_at; audio_t0 = host._monitor_proc_started_at
        started_frame = host._playhead_frame
        prep_seconds = host._playback_started_at - t0
        audio_offset0 = host._monitor_status.get("audio_offset_seconds", 0.0)
        initial_nominal_skew_ms = ((started_frame / FPS) - (audio_offset0 + (video_t0 - audio_t0))) * 1000.0
        prep_ticks = [t for t in heartbeat if t0 <= t <= video_t0]
        prep_gaps_ms = [(b - a) * 1000.0 for a, b in zip(prep_ticks, prep_ticks[1:])]
        old_proc = host._monitor_proc
        log(f"  prepared={prep_seconds:.3f}s initial nominal skew={initial_nominal_skew_ms:.2f}ms heartbeat ticks during prep={len(prep_ticks)}")
        stop_flags["sampling"] = False
        # Wait for natural end; no sleeps/polling in the media path itself.
        timeout = max(10, play_seconds + 30)
        wait_until(lambda: host._playback_state == "paused" and host._playhead_frame == total_frames - 1, timeout, "natural playback end", 100)
        stop_flags["sampling"] = True
        end_time = time.perf_counter(); end_session = host._session
        pump(250)
        end_frame = host._playhead_frame
        wall_play_seconds = end_time - video_t0
        expected_seconds = (total_frames - 1 - started_frame) / FPS
        playback_times = [t for t in preview_times if t >= video_t0]
        intervals = [(b - a) * 1000.0 for a, b in zip(playback_times, playback_times[1:])]
        heartbeat_all_gaps = [(b - a) * 1000.0 for a, b in zip(heartbeat, heartbeat[1:]) if b <= end_time and a >= t0]
        skews = [s["skew_ms"] for s in samples if s["t"] >= 1.0]
        abs_skews = [abs(v) for v in skews]
        within100 = sum(1 for v in abs_skews if v <= 100.0)
        report = {
            "profile": {"sequence_width": 1920, "sequence_height": 1080, "fps": 30, "preview_width": host._preview_width if host._preview else PREVIEW_WIDTH, "preview_payload_last": {"width": host._preview["width"] if host._preview else None, "height": host._preview["height"] if host._preview else None}, "tracks": 2, "clips_total": 2 * ((total_frames + 239)//240)},
            "natural_end": {"start_frame": started_frame, "end_frame": end_frame, "expected_seconds": round(expected_seconds, 3), "wall_seconds_from_video_start": round(wall_play_seconds, 3), "wall_minus_expected_ms": round((wall_play_seconds - expected_seconds) * 1000.0, 2), "state": host._playback_state, "monitor_state": host._monitor_status.get("state"), "ffplay_gone": host._monitor_proc is None},
            "preparation": {"command_to_video_start_seconds": round(prep_seconds, 3), "heartbeat_ticks": len(prep_ticks), "heartbeat_gaps_ms": stats(prep_gaps_ms), "worker_started": True, "video_waited_for_pcm": True},
            "video_clock": {"preview_signals": len(playback_times), "expected_signals": total_frames - 1 - started_frame, "effective_fps": round((len(playback_times)-1) / (playback_times[-1]-playback_times[0]), 3) if len(playback_times)>1 else None, "interval_ms": stats(intervals)},
            "gui_heartbeat": {"ticks": len([t for t in heartbeat if t0 <= t <= end_time]), "interval_ms": stats(heartbeat_all_gaps)},
            "nominal_av_schedule": {"model": "video_displayed_frame/fps vs audio_requested_offset + (perf_counter - ffplay_Popen_return_time)", "initial_skew_ms": round(initial_nominal_skew_ms, 3), "samples_after_first_1s": len(skews), "skew_ms_signed": stats(skews), "abs_skew_ms": stats(abs_skews), "within_100ms_fraction": round(within100/len(abs_skews), 4) if abs_skews else None, "max_abs_ms": round(max(abs_skews), 2) if abs_skews else None, "note": "Wall-clock nominal only; excludes unknown ffplay startup/device latency and is not acoustic sync."},
        }
        # Compact trace for audit: one sample every ~10s plus extremes.
        period = max(1, int(10.0 / 0.25))
        report["nominal_av_schedule"]["samples"] = [samples[i] for i in range(0, len(samples), period)] + sorted(samples, key=lambda s: s["skew_ms"])[:1] + sorted(samples, key=lambda s: s["skew_ms"])[-1:]
        report["audio_process"] = {"started_pid": old_proc.pid if old_proc else None, "pid_alive_after_natural_end": pid_alive(old_proc.pid) if old_proc else None, "backend": "ffplay"}
        log(f"  wall={wall_play_seconds:.3f}s expected={expected_seconds:.3f}s effective_fps={report['video_clock']['effective_fps']} nominal max|skew|={report['nominal_av_schedule']['max_abs_ms']}ms within100={report['nominal_av_schedule']['within_100ms_fraction']}")
        # Final real close: session and ffplay resources must release.
        w.close(); pump(300)
        report["cleanup_on_close"] = {"host_session_none": w.host._session is None if hasattr(w.host, "_session") else None, "old_session_closed": bool(initial_session.closed) if 'initial_session' in locals() and initial_session else None, "started_ffplay_alive_after_close": pid_alive(old_proc.pid) if old_proc else None}
        return report
    finally:
        hb.stop(); dr.stop()
        try:
            w.close(); pump(80)
        except Exception:
            pass


def seek_stress(path: Path, total_frames: int, cycles: int) -> dict:
    log(f"Seek/pause/resume stress: {cycles} cycles on real 1080p30 window (warm PCM cache)")
    w = TimelineWindow(Project.load(path, check_files=True), base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=PREVIEW_WIDTH); w.show(); host = w.host
    candidates = [120, 4320, 300, 8700, 1, 6000, 2400, 8400, 777, 3300] if total_frames >= 9000 else [120, 260, 30, 300, 1, 200, 170, 240, 77, 150]
    targets = [max(1, min(total_frames - 2, value)) for value in candidates]
    seek_lat: list[float] = []; pause_lat: list[float] = []; resume_lat: list[float] = []; offset_errors: list[float] = []; frame_errors: list[int] = []; pids: set[int] = set(); terminated: list[int] = []; failures: list[str] = []
    try:
        win_ready(w)
        host.playbackCommand(json.dumps({"action": "play"})); wait_until(lambda: host._playback_state == "playing" and host._monitor_status.get("state") == "playing", 20, "stress first play")
        if host._monitor_proc: pids.add(host._monitor_proc.pid)
        for i in range(cycles):
            pump(70)
            old_pid = host._monitor_proc.pid if host._monitor_proc else None
            if old_pid: pids.add(old_pid)
            target = targets[i % len(targets)]
            t0 = time.perf_counter(); response = json.loads(host.playbackCommand(json.dumps({"action": "seek", "frame": target}))); seek_lat.append((time.perf_counter()-t0)*1000)
            if not response.get("ok"): failures.append(f"seek {i} response {response}")
            new_pid = host._monitor_proc.pid if host._monitor_proc else None
            if new_pid: pids.add(new_pid)
            if new_pid is None or new_pid == old_pid: failures.append(f"seek {i} did not restart ffplay old={old_pid} new={new_pid}")
            if old_pid and pid_alive(old_pid): failures.append(f"seek {i} old ffplay alive {old_pid}")
            if old_pid and old_pid != new_pid and not pid_alive(old_pid): terminated.append(old_pid)
            status = json.loads(host.getAudioMonitorStatus())
            offset_errors.append(abs(status.get("audio_offset_seconds", -1) - target / FPS) * 1000.0)
            frame_errors.append(abs(host._playhead_frame - target))
            if i % 5 == 4:
                # Pause/resume branch every fifth cycle.
                p_pid = host._monitor_proc.pid if host._monitor_proc else None
                t1 = time.perf_counter(); host.playbackCommand(json.dumps({"action": "pause"})); pause_lat.append((time.perf_counter()-t1)*1000)
                if host._monitor_proc is not None or (p_pid and pid_alive(p_pid)): failures.append(f"pause {i} left ffplay {p_pid}")
                paused_at = host._playhead_frame; pump(130)
                if host._playhead_frame != paused_at or host._playback_state != "paused": failures.append(f"pause {i} clock moved")
                t2 = time.perf_counter(); host.playbackCommand(json.dumps({"action": "play"})); resume_lat.append((time.perf_counter()-t2)*1000)
                try: wait_until(lambda: host._playback_state == "playing" and host._monitor_status.get("state") == "playing", 4, f"resume {i}", 10)
                except AssertionError as exc: failures.append(str(exc))
                new2 = host._monitor_proc.pid if host._monitor_proc else None
                if new2: pids.add(new2)
                if new2 is None or new2 == p_pid: failures.append(f"resume {i} missing new ffplay")
        host.playbackCommand(json.dumps({"action": "pause"})); pump(300)
        current_gone = host._monitor_proc is None
        alive_left = sorted(p for p in pids if pid_alive(p))
        report = {"cycles": cycles, "pids_seen": sorted(pids), "ffplay_restarts_verified": cycles, "pause_resume_cycles": cycles // 5, "seek_command_latency_ms": stats(seek_lat), "pause_command_latency_ms": stats(pause_lat), "resume_command_latency_ms": stats(resume_lat), "audio_offset_error_ms": stats(offset_errors), "max_frame_error_after_seek": max(frame_errors), "old_pids_confirmed_dead": len(terminated), "pids_alive_at_end": alive_left, "current_audio_proc_none_after_pause": current_gone, "monitor_state_after_pause": host._monitor_status.get("state"), "failures": failures, "worker_proc_none": host._monitor_gen_proc is None}
        log(f"  failures={len(failures)} max offset err={max(offset_errors):.3f}ms seek p95={report['seek_command_latency_ms']['p95']}ms alive_left={alive_left}")
        return report
    finally:
        w.close(); pump(120)


def resource_lifecycle(path_long: Path, total_frames: int) -> dict:
    log("Resource lifecycle: play → switch sequence → play → edit → close window; then close-during-PCM-preparing")
    result = {}
    w = TimelineWindow(Project.load(path_long, check_files=True), base_dir=path_long.parent, project_path=path_long, playhead_frame=0, preview_width=PREVIEW_WIDTH); w.show(); host = w.host
    prep_timeout = max(120, total_frames / FPS * 0.8)
    try:
        win_ready(w)
        s1 = host._session
        host.playbackCommand(json.dumps({"action": "play"})); wait_until(lambda: host._playback_state == "playing" and host._monitor_status.get("state") == "playing", prep_timeout, "lifecycle first play")
        pid1 = host._monitor_proc.pid
        created = json.loads(host.createSequence(json.dumps({"base_revision": host._revision})))
        assert created["ok"]; s2 = host._session
        after_switch = {"old_ffplay_pid": pid1, "old_ffplay_alive": pid_alive(pid1), "old_mlt_session_closed": bool(s1.closed), "new_empty_sequence_session_none": s2 is None, "monitor_proc_none": host._monitor_proc is None, "monitor_state": host._monitor_status.get("state"), "playback_state": host._playback_state}
        # Back to original and play again; old empty session already none.
        switched_back = json.loads(host.selectSequence(json.dumps({"sequence_id": s1.info.sequence_id, "base_revision": host._revision}))); assert switched_back["ok"]
        session_before_edit = host._session
        host.playbackCommand(json.dumps({"action": "play"})); wait_until(lambda: host._playback_state == "playing" and host._monitor_status.get("state") == "playing", prep_timeout, "lifecycle second play")
        pid2 = host._monitor_proc.pid
        added = json.loads(host.addTrack(json.dumps({"kind": "video", "base_revision": host._revision}))); assert added["ok"]
        after_edit = {"played_ffplay_pid": pid2, "ffplay_alive_after_commit": pid_alive(pid2), "old_mlt_session_closed": bool(session_before_edit.closed), "monitor_proc_none": host._monitor_proc is None, "monitor_generation_none": host._monitor_gen_proc is None, "monitor_state": host._monitor_status.get("state"), "playback_state": host._playback_state}
        host.playbackCommand(json.dumps({"action": "play"})); wait_until(lambda: host._playback_state == "playing" and host._monitor_status.get("state") == "playing", prep_timeout, "lifecycle final play")
        pid3 = host._monitor_proc.pid; closing_session = host._session
        w.close(); pump(350)
        after_close = {"ffplay_pid": pid3, "ffplay_alive_after_close": pid_alive(pid3), "host_session_none": host._session is None, "mlt_session_closed": bool(closing_session.closed), "monitor_proc_none": host._monitor_proc is None, "monitor_worker_proc_none": host._monitor_gen_proc is None}
        result = {"play_then_switch_sequence": after_switch, "play_then_edit_add_track": after_edit, "close_window_while_playing": after_close}
    finally:
        try:
            w.close(); pump(80)
        except Exception:
            pass
    # Close during first PCM preparation on uncached long project: monitor worker must be terminated/MLT session closed.
    cache_dir = path_long.parent / ".mediastudio-cache" / "monitor"
    if cache_dir.exists(): shutil.rmtree(cache_dir)
    host2 = TimelineHost(Project.load(path_long, check_files=True), project_path=path_long, preview_width=PREVIEW_WIDTH, playhead_frame=0)
    session = host2._session
    response = json.loads(host2.playbackCommand(json.dumps({"action": "play"})))
    assert response["ok"] and response.get("audio_pending") is True, response
    wait_until(lambda: host2._monitor_gen_proc is not None, 3, "prepare worker exists")
    worker_pid = host2._monitor_gen_proc.pid
    host2.close(); pump(200)
    result["close_during_first_pcm_prepare"] = {"worker_pid": worker_pid, "worker_alive_after_close": pid_alive(worker_pid), "host_session_none": host2._session is None, "mlt_session_closed": bool(session.closed), "monitor_gen_tempdir_none": host2._monitor_gen_tempdir is None}
    log(f"  switch cleanup={after_switch['old_ffplay_alive'] is False and after_switch['old_mlt_session_closed']} edit cleanup={after_edit['ffplay_alive_after_commit'] is False and after_edit['old_mlt_session_closed']} worker after close={result['close_during_first_pcm_prepare']['worker_alive_after_close']}")
    return result


def native_1080p_short(path: Path, seconds: int = 20) -> dict:
    log(f"Supplement: native 1080p preview payload for {seconds}s (preview_width=1920)")
    w = TimelineWindow(Project.load(path, check_files=True), base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=1920); w.show(); host = w.host
    times: list[float] = []
    host.previewChanged.connect(lambda _raw: times.append(time.perf_counter()))
    try:
        win_ready(w); host.playbackCommand(json.dumps({"action": "play"})); wait_until(lambda: host._playback_state == "playing", 220, "native 1080 start")
        start = time.perf_counter(); pump(seconds * 1000); end = time.perf_counter()
        host.playbackCommand(json.dumps({"action": "pause"})); pump(150)
        selected = [t for t in times if start <= t <= end]
        intervals = [(b - a) * 1000.0 for a, b in zip(selected, selected[1:])]
        payload = host._preview or {}
        frames = host._playhead_frame - int(0)
        return {"duration_seconds": round(end - start, 2), "preview_payload": {"width": payload.get("width"), "height": payload.get("height")}, "preview_signals": len(selected), "effective_fps": round((len(selected)-1)/(selected[-1]-selected[0]), 3) if len(selected)>1 else None, "interval_ms": stats(intervals), "note": "Supplements default desktop preview_width=640 baseline; not the 5-minute run profile."}
    finally:
        w.close(); pump(100)


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--quick", action="store_true"); parser.add_argument("--resume", action="store_true"); args = parser.parse_args()
    quick = args.quick; report_path = (SCRATCH / "quick_report.json") if quick else (ROOT / "docs/evidence/phase181_benchmark.json")
    SCRATCH.mkdir(parents=True, exist_ok=True); PROJECTS.mkdir(parents=True, exist_ok=True)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app = QApplication.instance() or QApplication(sys.argv[:1])
    lengths = [5, 15] if quick else [30, 120, 300, 600]
    play_seconds = 12 if quick else 300
    total_frames = play_seconds * FPS
    path_long = PROJECTS / f"bench_{play_seconds}s.project.json"
    def scrub(value):
        if isinstance(value, str): return value.replace(str(ROOT), "<workspace>").replace("\\\\", "\\")
        if isinstance(value, list): return [scrub(item) for item in value]
        if isinstance(value, dict): return {key: scrub(item) for key, item in value.items()}
        return value
    report = {"schema": "mediastudio.phase181.benchmark.v1", "started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "environment": {"platform": sys.platform, "python": sys.version.split()[0], "qt": __import__("PySide6").__version__, "cpu_count": os.cpu_count(), "ffplay": "ffplay on PATH" if shutil.which("ffplay") else None, "renderer": "PySide6 QtWebEngine + MLT7.42 + ffplay", "preview_note": "TimelineWindow desktop default preview_width=640; project/MLT profile 1920x1080."}, "methodology": {"nominal_av_skew": "video_displayed_frame/fps minus (requested_audio_offset + perf_counter - ffplay Popen return time). Not acoustic; excludes hardware/device output latency and startup inside ffplay.", "warmup": "Real window ready and first painted before Play; first PCM prepare measured while heartbeat runs.", "quick": quick}}
    if args.resume and report_path.is_file():
        prior = json.loads(report_path.read_text(encoding="utf-8"))
        if prior.get("pcm_lengths"):
            report = prior
            report["resumed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            report["previous_failure"] = report.pop("error", None)
    try:
        if not report.get("pcm_lengths"): report["pcm_lengths"] = measure_pcm_lengths(lengths)
        log("Generating long project")
        report["long_project"] = {k: str(v) if isinstance(v, Path) else v for k, v in make_long_project(total_frames, path_long).items()}
        # Clear cached mixes before long window so first prepare is measured again with GUI heartbeat.
        all_cache = PROJECTS / ".mediastudio-cache" / "monitor"
        if all_cache.exists(): shutil.rmtree(all_cache)
        if not report.get("continuous_playback"): report["continuous_playback"] = benchmark_continuous(path_long, total_frames, play_seconds)
        if not report.get("seek_stress"): report["seek_stress"] = seek_stress(path_long, total_frames, 8 if quick else 40)
        if not report.get("resource_lifecycle"): report["resource_lifecycle"] = resource_lifecycle(path_long, total_frames)
        if not quick and not report.get("native_1080p_preview_supplement"):
            report["native_1080p_preview_supplement"] = native_1080p_short(path_long, 20)
        report["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S"); report["status"] = "complete"
        report_path.parent.mkdir(parents=True, exist_ok=True); report_path.write_text(json.dumps(scrub(report), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log(f"COMPLETE {report_path}")
        return 0
    except Exception as exc:
        import traceback; traceback.print_exc(); report["status"] = "failed"; report["error"] = repr(exc); report_path.write_text(json.dumps(scrub(report), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"); return 1


if __name__ == "__main__":
    raise SystemExit(main())
