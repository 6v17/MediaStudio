#!/usr/bin/env python3
"""Phase 1.8.4-2: production preview window + continuous bounded PCM sidecar.

Research harness only. Production TimelineWindow/React formal video pipeline
and the existing warm whole-WAV audio path remain untouched. The prototype PCM
stream runs beside them and is drained at real-time pace into a hash sink; it
does not feed or replace ffplay yet.
"""
from __future__ import annotations
import argparse
import ctypes
from ctypes import wintypes
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / file); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod


proto = _load("prototype_1842_concurrency", "prototype_1842_pcm_stream.py")


class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


def _ft(v): return (v.dwHighDateTime << 32) + v.dwLowDateTime


def host_rss_mb() -> float:
    info = proc_info(os.getpid())
    if info is None: raise OSError("K32GetProcessMemoryInfo failed for current process")
    return info["working_set_mb"]


def proc_info(pid: int) -> dict | None:
    k32 = ctypes.windll.kernel32; h = k32.OpenProcess(0x0410, False, int(pid))
    if not h: return None
    try:
        p = PMC(); p.cb = ctypes.sizeof(PMC)
        if not k32.K32GetProcessMemoryInfo(h, ctypes.byref(p), p.cb): return None
        a,b,c,d = FILETIME(),FILETIME(),FILETIME(),FILETIME()
        if not k32.GetProcessTimes(h, ctypes.byref(a), ctypes.byref(b), ctypes.byref(c), ctypes.byref(d)): return None
        return {"working_set_mb": round(p.WorkingSetSize/1048576, 2), "peak_working_set_mb": round(p.PeakWorkingSetSize/1048576, 2), "cpu_seconds": round((_ft(c)+_ft(d))/10000000, 3)}
    finally: k32.CloseHandle(h)


def summary(values: list[float]) -> dict:
    if not values: return {"count": 0, "mean": None, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(values); pc = lambda p: ordered[min(len(ordered)-1, max(0, int(round((len(ordered)-1)*p))))]
    return {"count": len(values), "mean": round(sum(values)/len(values), 3), "p50": round(pc(.5), 3), "p95": round(pc(.95), 3), "p99": round(pc(.99), 3), "max": round(max(values), 3)}


def pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


class RealtimeSink(threading.Thread):
    """Consume prototype PCM at audio realtime pace into the prototype's SHA sink."""
    def __init__(self, stream, t0: float, bytes_per_second: int = 192000, expected_bytes: int | None = None):
        super().__init__(name="Phase1842-realtime-sink", daemon=True); self.stream = stream; self.t0 = t0; self.bytes_per_second = bytes_per_second; self.expected_bytes = expected_bytes; self.consumed = 0; self.stop_event = threading.Event(); self.starve_ticks = 0; self.first_starve_at_s = None; self.bytes_at_first_starve = None; self.max_lag_bytes = 0; self.sleep_ticks = 0
    def run(self):
        while not self.stop_event.is_set():
            elapsed = time.perf_counter()-self.t0; target = int(elapsed*self.bytes_per_second)
            if self.expected_bytes is not None: target = min(target, self.expected_bytes)
            need = target-self.consumed
            if need > 0:
                data = self.stream.drain_some_available(min(need, 262144))
                if data: self.consumed += len(data)
                else:
                    self.starve_ticks += 1
                    if self.first_starve_at_s is None: self.first_starve_at_s = elapsed; self.bytes_at_first_starve = self.consumed
                    self.stop_event.wait(0.002); continue
            else: self.sleep_ticks += 1; self.stop_event.wait(0.002)
            self.max_lag_bytes = max(self.max_lag_bytes, target-self.consumed)


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--quick", action="store_true"); parser.add_argument("--priority", choices=["normal","below_normal","idle"], default="normal"); parser.add_argument("--max-buffer-bytes", type=int, default=384000); parser.add_argument("--stream-project", default=None); parser.add_argument("--output", default=None); args = parser.parse_args()
    quick = args.quick; project_path = ROOT / (".cache/phase181/projects/bench_12s.project.json" if quick else ".cache/phase181/projects/bench_300s.project.json"); stream_project = ROOT / args.stream_project if args.stream_project else ROOT / ".cache/phase181/projects/bench_300s.project.json"; output = ROOT / args.output if args.output else ROOT / (".cache/phase1842_concurrency_quick.json" if quick else "docs/evidence/phase1842_preview_concurrency.json")
    app = QApplication.instance() or QApplication(sys.argv[:1]); project = Project.load(project_path, check_files=True); window = TimelineWindow(project, base_dir=project_path.parent, project_path=project_path, playhead_frame=0, preview_width=640, width=1440, height=900); h = window.host
    changed = []; displayed = []; heartbeat: list[float] = []; resources: list[dict] = []; stream = None
    def on_changed(raw):
        frame = json.loads(raw); frame.pop("data_url", None); changed.append((time.perf_counter(), frame))
    def on_displayed(raw): displayed.append(json.loads(raw))
    h.previewChanged.connect(on_changed); h.previewDisplayed.connect(on_displayed)
    report: dict = {"schema": "mediastudio.phase1842.preview-concurrency.v1", "quick": quick, "priority": args.priority, "max_buffer_bytes": args.max_buffer_bytes, "profile": {"preview_project": project_path.name, "generation_project": stream_project.name, "preview_width": 640, "fps": 30}, "scope": "Production TimelineWindow/React formal video + unchanged warm whole-WAV old audio path + independent bounded continuous MLT raw PCM sidecar drained at realtime into hash sink; prototype PCM is NOT connected to Feeder and does not replace old audio."}
    try:
        window.show(); deadline = time.monotonic()+40
        while time.monotonic()<deadline and not (h._formal_displayed_count>=1 and h._preview is not None): pump(25)
        if h._formal_displayed_count<1: raise AssertionError("production React initial formal frame missing")
        pipeline = json.loads(h.getPreviewPipelineState()); assert pipeline["pipeline"]=="formal" and pipeline["preview_encoder"]=="fast_zlib", pipeline; report["pipeline"] = pipeline
        pump(450); prefreeze = {"working_set_mb": host_rss_mb()}
        stream = proto.BoundedPcmStream(stream_project, max_buffer_bytes=args.max_buffer_bytes, priority=args.priority, label=f"concurrency-{args.priority}"); stream_spawned = stream.spawned_at
        deadline = time.monotonic()+20
        while time.monotonic()<deadline and stream.peak_buffer_bytes < args.max_buffer_bytes and not stream._eof: pump(20)
        prebuffer_elapsed = time.perf_counter()-stream_spawned; prebuffer_full = stream.peak_buffer_bytes >= args.max_buffer_bytes
        if not prebuffer_full: raise AssertionError(f"prototype PCM did not fill prebuffer: received={stream.total_received} eof={stream._eof} err={stream._reader_error}")
        report["prototype_startup"] = {"spawned_before_play": True, "prebuffer_target_bytes": args.max_buffer_bytes, "prebuffer_seconds_audio": args.max_buffer_bytes/192000, "time_to_fill_prebuffer_ms": round(prebuffer_elapsed*1000, 3), "first_pcm_available_ms_from_spawn": round(stream.arrival_events[0][0]*1000, 3) if stream.arrival_events else None, "buffer_len_at_play": len(stream._buffer), "reader_thread_alive": stream.thread.is_alive(), "child_pid": stream.pid}
        heartbeat_timer = QTimer(); heartbeat_timer.setInterval(20); heartbeat_timer.timeout.connect(lambda: heartbeat.append(time.perf_counter()))
        res_timer = QTimer(); res_timer.setInterval(500)
        def sample_resources():
            now = time.perf_counter(); info = proc_info(stream.pid) if stream is not None else None
            resources.append({"t": round(now-t0, 3), "host_working_set_mb": host_rss_mb(), "generator_working_set_mb": info["working_set_mb"] if info else None, "generator_peak_working_set_mb": info["peak_working_set_mb"] if info else None, "generator_cpu_seconds": info["cpu_seconds"] if info else None})
        res_timer.timeout.connect(sample_resources)
        t_play_request = time.perf_counter(); play_response = json.loads(h.playbackCommand(json.dumps({"action":"play"})))
        if not play_response.get("ok"): raise AssertionError(f"play failed: {play_response}")
        deadline = time.monotonic()+30
        while time.monotonic()<deadline and h._playback_state != "playing": pump(10)
        if h._playback_state != "playing": raise AssertionError(f"audio did not start / not playing: {h.getAudioMonitorStatus()}")
        t0 = h._playback_started_at or time.perf_counter(); audio_wait = t0-t_play_request
        cpu_host0 = time.process_time(); child0 = proc_info(stream.pid); heartbeat_timer.start(); res_timer.start(); sample_resources()
        total_expected = h._project.get_sequence(h._sequence_id).duration_frames*6400; sink = RealtimeSink(stream, t0, expected_bytes=total_expected); sink.start(); last_frame = h._project.get_sequence(h._sequence_id).duration_frames-1
        deadline = time.monotonic()+h._project.get_sequence(h._sequence_id).duration_frames/30.0+45; final_ack = False
        while time.monotonic()<deadline:
            if h._playback_state=="paused" and h._playhead_frame==last_frame:
                final_ack = any(a.get("ticket",{}).get("frame")==last_frame and a.get("ticket",{}).get("epoch")==h._preview_coordinator.epoch for a in displayed)
                if final_ack: break
            pump(15)
        t_end_play = time.perf_counter(); cpu_host1 = time.process_time(); child1 = proc_info(stream.pid); heartbeat_timer.stop(); res_timer.stop()
        if not final_ack: raise AssertionError(f"natural end/final React ack missing state={h._playback_state} frame={h._playhead_frame}")
        report["prototype_stream_after_play"] = {"host_ended_at_s": round(t_end_play-t0, 3), "sink_consumed_bytes_at_host_end": sink.consumed, "stream_received_bytes_at_host_end": stream.total_received, "stream_eof_at_host_end": stream._eof, "sink_starvation_ticks_at_host_end": sink.starve_ticks, "first_starve_at_s": sink.first_starve_at_s, "child_alive_at_host_end": stream.proc.poll() is None}
        if quick:
            sink.stop_event.set(); sink.join(timeout=2); cancelled = stream.cancel(); stream.close_files(); report["prototype_completion"] = {"quick_preflight_cancelled": True, "cancel": cancelled}; report["status"] = "quick_preflight"
        else:
            # Continue the real-time sink briefly until the prototype has consumed all 300s PCM and its child exits/EOF.
            deadline = time.monotonic()+20
            while time.monotonic()<deadline and not (stream._eof and not stream.thread.is_alive() and sink.consumed >= total_expected): pump(20)
            sink.stop_event.set(); sink.join(timeout=3); finish = stream.finish(); stream.close_files(); report["prototype_completion"] = {"sink_consumed_bytes": sink.consumed, "sink_starvation_ticks": sink.starve_ticks, "first_starve_at_s": sink.first_starve_at_s, "max_lag_bytes": sink.max_lag_bytes, "stream": finish, "expected_pcm_bytes": total_expected, "expected_sha256": "32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10"}
            report["status"] = "complete"
        pump(350); dom_out = {}; loop = QEventLoop()
        def done(v): dom_out["v"] = v; loop.quit()
        window.view.page().runJavaScript("JSON.stringify(document.querySelector('.app-shell')?.dataset||{})", done); QTimer.singleShot(3000, loop.quit); loop.exec(); dom = json.loads(dom_out.get("v") or "{}"); report["dom"] = dom
        pub = [(ts,f) for ts,f in changed if ts>=t0]; acks = [a for a in displayed if a.get("host_ack_at",0)>=t0]; ack_times = [a["host_ack_at"] for a in acks]; fps = (len(acks)-1)/(ack_times[-1]-ack_times[0]) if len(acks)>1 else None
        lat = [(a["host_ack_at"]-a["ticket"]["requested_at"])*1000 for a in acks if a["ticket"].get("requested_at",0)>0]; gaps = [(b-a)*1000 for a,b in zip(ack_times,ack_times[1:])]; hb = [t for t in heartbeat if t0<=t<=t_end_play]; hb_gaps = [(b-a)*1000 for a,b in zip(hb,hb[1:])]; lag = [float(a.get("clock_lag_frames",0)) for a in acks]; wall = t_end_play-t0; host_cpu = cpu_host1-cpu_host0
        host_rss_values = [r["host_working_set_mb"] for r in resources]; gen_rss_values = [r["generator_working_set_mb"] for r in resources if r["generator_working_set_mb"] is not None]; gen_cpu_values = [r["generator_cpu_seconds"] for r in resources if r["generator_cpu_seconds"] is not None]
        gen_cpu_window = (gen_cpu_values[-1]-gen_cpu_values[0]) if len(gen_cpu_values)>1 else None; gen_cpu_wall = (resources[-1]["t"]-resources[0]["t"]) if len(resources)>1 else None
        report["concurrency"] = {"playback_wall_s": round(wall, 3), "expected_last_frame_s": round((last_frame)/30.0, 3), "final_frame": h._playhead_frame, "final_state": h._playback_state, "react_displayed_acks": len(acks), "previewChanged_notifications": len(pub), "effective_react_display_fps": round(fps, 3) if fps is not None else None, "ack_interval_ms": summary(gaps), "gui_heartbeat_20ms": {"ticks": len(hb), "interval_ms": summary(hb_gaps)}, "request_to_react_display_ack_ms": summary(lat), "clock_lag_frames": summary(lag), "react_rejected": int(dom.get("previewRejected","0") or 0), "dom_previewAccepted": dom.get("previewAccepted"), "host_process": {"cpu_seconds": round(host_cpu, 3), "cpu_percent_one_core": round(host_cpu/wall*100, 1), "scope": "Qt main + production preview worker + Python prototype reader/sink threads; excludes separate QtWebEngine renderer/GPU/ffplay/MLT generator child"}, "generator_child": {"pid": stream.pid, "priority": args.priority, "sampled_peak_working_set_mb": max(gen_rss_values) if gen_rss_values else None, "sampled_first_working_set_mb": gen_rss_values[0] if gen_rss_values else None, "sampled_last_working_set_mb": gen_rss_values[-1] if gen_rss_values else None, "cpu_seconds_window": round(gen_cpu_window, 3) if gen_cpu_window is not None else None, "cpu_percent_one_core_window": round(gen_cpu_window/gen_cpu_wall*100, 1) if gen_cpu_window is not None and gen_cpu_wall else None, "resource_samples_count": len(resources)}, "sampled_resources_at_500ms": resources[::max(1,len(resources)//30)], "audio_old_path": {"audio_wait_before_video_start_s": round(audio_wait,3), "status_at_end": h.getAudioMonitorStatus()}}
        gates = {"fps_ge_29": fps is not None and fps>=29.0, "heartbeat_p95_le_25ms": summary(hb_gaps)["p95"] is not None and summary(hb_gaps)["p95"]<=25.0, "heartbeat_max_le_50ms": summary(hb_gaps)["max"] is not None and summary(hb_gaps)["max"]<=50.0, "request_display_mean_le_40ms": summary(lat)["mean"] is not None and summary(lat)["mean"]<=40.0, "request_display_p95_le_50ms": summary(lat)["p95"] is not None and summary(lat)["p95"]<=50.0, "lag_p95_le_2": summary(lag)["p95"] is not None and summary(lag)["p95"]<=2.0, "lag_max_le_4": summary(lag)["max"] is not None and summary(lag)["max"]<=4.0, "react_rejected_zero": int(dom.get("previewRejected","0") or 0)==0, "natural_end_last_frame_displayed": bool(final_ack and h._playhead_frame==last_frame and h._playback_state=="paused"), "prototype_buffer_never_exceeded_capacity": stream.peak_buffer_bytes<=args.max_buffer_bytes}
        if not quick:
            fin = report["prototype_completion"]["stream"]; comp = report["prototype_completion"]; gates.update({"prototype_full_pcm_exact": fin["total_received_bytes"]==total_expected and fin["total_consumed_bytes"]==total_expected and fin["received_remainder_mod4"]==0 and fin["returncode"]==0 and (comp.get("expected_sha256") is None or fin["received_sha256"]==comp["expected_sha256"]), "prototype_zero_starvation_while_realtime_sink": sink.starve_ticks==0})
        report["gates"] = gates; report["all_proposed_gates_pass"] = all(gates.values()); report["limitations"] = ["Warm PCM cache old path is still active; prototype PCM is not connected to Feeder/audio output yet.", "Prototype consumes PCM at wall-clock real-time into SHA sink; no acoustic or AV-lock measurement.", "Host CPU excludes separate QtWebEngine renderer/GPU/ffplay/MLT generator. RSS sampled every500ms.", "Quick mode is preflight only; full mode required for acceptance."]
        w_close = not quick; window.close(); pump(350)
        if w_close:
            info = h._formal_closed_info or {}; report["preview_cleanup"] = {k: info.get(k) for k in ("thread_finished","thread_running_after_wait","sessions_created","sessions_closed","live_sessions","max_live_sessions","same_thread_as_create")}
        output.parent.mkdir(parents=True, exist_ok=True); output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
        print(json.dumps({"status": report["status"], "out": str(output.relative_to(ROOT)), "priority": args.priority, "fps": report["concurrency"]["effective_react_display_fps"], "acks": report["concurrency"]["react_displayed_acks"], "heartbeat": report["concurrency"]["gui_heartbeat_20ms"], "latency": report["concurrency"]["request_to_react_display_ack_ms"], "lag": report["concurrency"]["clock_lag_frames"], "host_process": report["concurrency"]["host_process"], "generator_child": report["concurrency"]["generator_child"], "prototype_startup": report["prototype_startup"], "prototype_completion": {k: report["prototype_completion"].get(k) for k in ("sink_consumed_bytes","sink_starvation_ticks","first_starve_at_s","max_lag_bytes")}, "gates": report["gates"], "all_pass": report["all_proposed_gates_pass"]}, ensure_ascii=False, indent=2))
        return 0
    finally:
        try:
            if stream is not None and stream.proc.poll() is None:
                if not quick and 'finish' in locals(): pass
                else: stream.cancel(); stream.close_files()
        except Exception: pass
        try:
            if window is not None and not getattr(window, "_closed", False): window.close(); pump(250)
        except Exception: pass


if __name__ == "__main__":
    raise SystemExit(main())
