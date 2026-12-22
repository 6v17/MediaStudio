#!/usr/bin/env python3
"""Phase 1.8.4-2: production preview + PCM reader in a separate bridge process.

This is the second integration-prototype variant after same-process Python
reader threads failed the full300s preview gate. Qt host does only UI/timers
and tiny JSON IPC; MLT child + pipe reader + realtime sink live elsewhere.
"""
from __future__ import annotations
import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
spec = importlib.util.spec_from_file_location("vc1842_old", ROOT / "scripts/verify_1842_preview_concurrency.py"); vc = importlib.util.module_from_spec(spec); spec.loader.exec_module(vc)
proto = vc.proto
PySide6 = None


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--quick", action="store_true"); parser.add_argument("--priority", choices=["normal","idle"], default="normal"); parser.add_argument("--max-buffer-bytes", type=int, default=384000); args = parser.parse_args(); quick = args.quick; cap = args.max_buffer_bytes
    project_path = ROOT / (".cache/phase181/projects/bench_12s.project.json" if quick else ".cache/phase181/projects/bench_300s.project.json"); stream_project = ROOT / ".cache/phase181/projects/bench_300s.project.json"; output = ROOT / (".cache/phase1842_concurrency_process_quick.json" if quick else "docs/evidence/phase1842_preview_concurrency_process.json")
    app = vc.QApplication.instance() or vc.QApplication(sys.argv[:1]); project = vc.Project.load(project_path, check_files=True); window = vc.TimelineWindow(project, base_dir=project_path.parent, project_path=project_path, playhead_frame=0, preview_width=640, width=1440, height=900); h = window.host
    changed = []; displayed = []; heartbeat: list[float] = []; resources: list[dict] = []; bridge = None
    def on_changed(raw):
        frame = json.loads(raw); frame.pop("data_url", None); changed.append((time.perf_counter(), frame))
    def on_displayed(raw): displayed.append(json.loads(raw))
    h.previewChanged.connect(on_changed); h.previewDisplayed.connect(on_displayed)
    report: dict = {"schema": "mediastudio.phase1842.preview-concurrency-process.v1", "quick": quick, "priority": args.priority, "max_buffer_bytes": cap, "profile": {"preview_project": project_path.name, "generation_project": stream_project.name, "preview_width": 640, "fps": 30}, "prototype_variant": "separate reader-bridge process: MLT grandchild -> bounded buffer/reader thread -> realtime hash sink; Qt host has no PCM-reading Python threads", "scope": "Production TimelineWindow/React formal video + unchanged warm whole-WAV old audio path + independent out-of-process bounded PCM sidecar; prototype PCM is NOT connected to Feeder and does not replace old audio."}
    try:
        window.show(); deadline = time.monotonic()+40
        while time.monotonic()<deadline and not (h._formal_displayed_count>=1 and h._preview is not None): vc.pump(25)
        if h._formal_displayed_count<1: raise AssertionError("production React initial formal frame missing")
        pipeline = json.loads(h.getPreviewPipelineState()); assert pipeline["pipeline"]=="formal" and pipeline["preview_encoder"]=="fast_zlib", pipeline; report["pipeline"] = pipeline
        vc.pump(450)
        err_file = tempfile.TemporaryFile(); bridge_cmd = [proto.CHILD_PYTHON, "-u", str(ROOT / "scripts/prototype_1842_reader_bridge.py"), str(stream_project), str(cap), "12" if quick else "300", "quick" if quick else "full"]; bridge = subprocess.Popen(bridge_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_file, text=True, bufsize=1, env=proto.child_env(), creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        t_bridge_spawn = time.perf_counter(); ready_line = bridge.stdout.readline()
        if not ready_line: raise AssertionError(f"bridge failed before ready: {err_file.read().decode('utf-8','replace')[-1000:]}")
        ready = json.loads(ready_line)
        if ready.get("event") != "ready": raise AssertionError(f"bridge ready failed: {ready}")
        gen_pid = ready["pid"]; report["prototype_startup"] = {**ready["startup"], "spawned_before_play": True, "bridge_pid": bridge.pid, "bridge_ready_wall_ms": round((time.perf_counter()-t_bridge_spawn)*1000,3)}
        heartbeat_timer = vc.QTimer(); heartbeat_timer.setInterval(20); heartbeat_timer.timeout.connect(lambda: heartbeat.append(time.perf_counter()))
        res_timer = vc.QTimer(); res_timer.setInterval(500); t0_holder = {"t0": time.perf_counter()}
        def sample_resources():
            now = time.perf_counter(); info = vc.proc_info(gen_pid)
            resources.append({"t": round(now-t0_holder["t0"],3), "host_working_set_mb": vc.host_rss_mb(), "generator_working_set_mb": info["working_set_mb"] if info else None, "generator_peak_working_set_mb": info["peak_working_set_mb"] if info else None, "generator_cpu_seconds": info["cpu_seconds"] if info else None})
        res_timer.timeout.connect(sample_resources); t_play_request = time.perf_counter(); play_response = json.loads(h.playbackCommand(json.dumps({"action":"play"})))
        if not play_response.get("ok"): raise AssertionError(f"play failed: {play_response}")
        deadline = time.monotonic()+30
        while time.monotonic()<deadline and h._playback_state != "playing": vc.pump(10)
        if h._playback_state != "playing": raise AssertionError(f"old warm audio/video did not start: {h.getAudioMonitorStatus()}")
        t0 = h._playback_started_at or time.perf_counter(); t0_holder["t0"]=t0; audio_wait = t0-t_play_request; cpu_host0 = time.process_time(); child0 = vc.proc_info(gen_pid); heartbeat_timer.start(); res_timer.start(); sample_resources()
        # Start realtime drain only after production playback is actually running, as a future buffered audio start would.
        bridge.stdin.write("start\n"); bridge.stdin.flush()
        started_line = bridge.stdout.readline()
        if not started_line: raise AssertionError(f"bridge did not acknowledge start: stderr={err_file.read().decode('utf-8','replace')[-1000:]}")
        started_event = json.loads(started_line)
        if started_event.get("event") != "started": raise AssertionError(f"unexpected bridge line after start: {started_event}")
        report["prototype_bridge_started"] = {"event": started_event.get("event"), "t0_delta_from_host_ms": round((started_event.get("t0_perf",0)-t0)*1000,3)}
        last_frame = h._project.get_sequence(h._sequence_id).duration_frames-1; expected = (last_frame+1)*6400
        deadline = time.monotonic()+h._project.get_sequence(h._sequence_id).duration_frames/30.0+45; final_ack = False
        while time.monotonic()<deadline:
            if h._playback_state=="paused" and h._playhead_frame==last_frame:
                final_ack = any(a.get("ticket",{}).get("frame")==last_frame and a.get("ticket",{}).get("epoch")==h._preview_coordinator.epoch for a in displayed)
                if final_ack: break
            vc.pump(15)
        t_end_play = time.perf_counter(); cpu_host1 = time.process_time(); heartbeat_timer.stop(); res_timer.stop()
        if not final_ack: raise AssertionError(f"natural end/final React ack missing state={h._playback_state} frame={h._playhead_frame}")
        # Tiny JSON completion line; block briefly if the realtime sink is consuming the last samples.
        completion_line = bridge.stdout.readline()
        if not completion_line: raise AssertionError(f"bridge did not emit completion: stderr={err_file.read().decode('utf-8','replace')[-1000:]}")
        completed = json.loads(completion_line); bridge.wait(timeout=10); err_file.seek(0); bridge_stderr=err_file.read().decode("utf-8","replace")[-1000:]; bridge.stdin.close(); bridge.stdout.close(); err_file.close()
        report["prototype_host_end_s"] = round(t_end_play-t0,3); report["prototype_completion"] = {**completed, "bridge_returncode": bridge.returncode, "bridge_stderr_tail": bridge_stderr}
        vc.pump(350); dom_out = {}; loop = vc.QEventLoop()
        def done(v): dom_out["v"] = v; loop.quit()
        window.view.page().runJavaScript("JSON.stringify(document.querySelector('.app-shell')?.dataset||{})", done); vc.QTimer.singleShot(3000, loop.quit); loop.exec(); dom = json.loads(dom_out.get("v") or "{}"); report["dom"] = dom
        pub = [(ts,f) for ts,f in changed if ts>=t0]; acks = [a for a in displayed if a.get("host_ack_at",0)>=t0]; ack_times = [a["host_ack_at"] for a in acks]; fps = (len(acks)-1)/(ack_times[-1]-ack_times[0]) if len(acks)>1 else None
        lat = [(a["host_ack_at"]-a["ticket"]["requested_at"])*1000 for a in acks if a["ticket"].get("requested_at",0)>0]; gaps = [(b-a)*1000 for a,b in zip(ack_times,ack_times[1:])]; hb = [t for t in heartbeat if t0<=t<=t_end_play]; hb_gaps = [(b-a)*1000 for a,b in zip(hb,hb[1:])]; lag = [float(a.get("clock_lag_frames",0)) for a in acks]; wall=t_end_play-t0; host_cpu=cpu_host1-cpu_host0
        gen_rss=[r["generator_working_set_mb"] for r in resources if r["generator_working_set_mb"] is not None]; gen_cpu=[r["generator_cpu_seconds"] for r in resources if r["generator_cpu_seconds"] is not None]; gen_cpu_window=(gen_cpu[-1]-gen_cpu[0]) if len(gen_cpu)>1 else None; gen_wall=(resources[-1]["t"]-resources[0]["t"]) if len(resources)>1 else None
        report["concurrency"]={"playback_wall_s":round(wall,3),"expected_last_frame_s":round(last_frame/30.0,3),"final_frame":h._playhead_frame,"final_state":h._playback_state,"react_displayed_acks":len(acks),"previewChanged_notifications":len(pub),"effective_react_display_fps":round(fps,3) if fps is not None else None,"ack_interval_ms":vc.summary(gaps),"gui_heartbeat_20ms":{"ticks":len(hb),"interval_ms":vc.summary(hb_gaps)},"request_to_react_display_ack_ms":vc.summary(lat),"clock_lag_frames":vc.summary(lag),"react_rejected":int(dom.get("previewRejected","0") or 0),"dom_previewAccepted":dom.get("previewAccepted"),"host_process":{"cpu_seconds":round(host_cpu,3),"cpu_percent_one_core":round(host_cpu/wall*100,1),"scope":"Qt host only: Qt main + production preview worker + tiny JSON bridge parent. PCM pipe reader/sink and MLT child are separate OS processes, so their CPU is excluded."},"generator_child":{"pid":gen_pid,"priority":args.priority,"sampled_peak_working_set_mb":max(gen_rss) if gen_rss else None,"sampled_first_working_set_mb":gen_rss[0] if gen_rss else None,"sampled_last_working_set_mb":gen_rss[-1] if gen_rss else None,"cpu_seconds_window":round(gen_cpu_window,3) if gen_cpu_window is not None else None,"cpu_percent_one_core_window":round(gen_cpu_window/gen_wall*100,1) if gen_cpu_window is not None and gen_wall else None,"resource_samples_count":len(resources)},"sampled_resources_at_500ms":resources[::max(1,len(resources)//30)],"audio_old_path":{"audio_wait_before_video_start_s":round(audio_wait,3),"status_at_end":h.getAudioMonitorStatus()}}
        gates={"fps_ge_29":fps is not None and fps>=29.0,"heartbeat_p95_le_25ms":vc.summary(hb_gaps)["p95"] is not None and vc.summary(hb_gaps)["p95"]<=25.0,"heartbeat_max_le_50ms":vc.summary(hb_gaps)["max"] is not None and vc.summary(hb_gaps)["max"]<=50.0,"request_display_mean_le_40ms":vc.summary(lat)["mean"] is not None and vc.summary(lat)["mean"]<=40.0,"request_display_p95_le_50ms":vc.summary(lat)["p95"] is not None and vc.summary(lat)["p95"]<=50.0,"lag_p95_le_2":vc.summary(lag)["p95"] is not None and vc.summary(lag)["p95"]<=2.0,"lag_max_le_4":vc.summary(lag)["max"] is not None and vc.summary(lag)["max"]<=4.0,"react_rejected_zero":int(dom.get("previewRejected","0") or 0)==0,"natural_end_last_frame_displayed":bool(final_ack and h._playhead_frame==last_frame and h._playback_state=="paused")}
        if not quick:
            fin=completed.get("stream",{}); gates.update({"prototype_full_pcm_exact": fin.get("returncode")==0 and fin.get("total_received_bytes")==expected and fin.get("total_consumed_bytes")==expected and fin.get("received_remainder_mod4")==0 and fin.get("received_sha256")==completed.get("expected_sha256"),"prototype_zero_starvation_while_realtime_sink":completed.get("sink_starvation_ticks")==0,"prototype_buffer_bounded":fin.get("buffer_never_exceeded_capacity") is True})
        report["gates"]=gates; report["all_proposed_gates_pass"]=all(gates.values()); report["status"]="complete" if not quick else "quick_preflight"; report["limitations"]=["Prototype PCM remains sidecar to unchanged warm whole-WAV old path and Feeder; not audible next-stage audio yet.","Realtime sink uses wall clock into SHA sink, not acoustic/AV-lock measurement.","Host CPU excludes separate MLT generator and separate reader-bridge process; generator child CPU/RSS sampled.", "Quick mode is preflight only."]
        window.close(); vc.pump(350); info=h._formal_closed_info or {}; report["preview_cleanup"]={k:info.get(k) for k in ("thread_finished","thread_running_after_wait","sessions_created","sessions_closed","live_sessions","max_live_sessions","same_thread_as_create")}
        output.parent.mkdir(parents=True,exist_ok=True); output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        print(json.dumps({"status":report["status"],"out":str(output.relative_to(ROOT)),"priority":args.priority,"fps":report["concurrency"]["effective_react_display_fps"],"acks":report["concurrency"]["react_displayed_acks"],"heartbeat":report["concurrency"]["gui_heartbeat_20ms"],"latency":report["concurrency"]["request_to_react_display_ack_ms"],"lag":report["concurrency"]["clock_lag_frames"],"host_process":report["concurrency"]["host_process"],"generator_child":report["concurrency"]["generator_child"],"startup":report["prototype_startup"],"completion":{k:completed.get(k) for k in ("mode","sink_consumed_bytes","sink_starvation_ticks","max_lag_bytes","elapsed_s","expected_pcm_bytes")},"stream_rc":completed.get("stream",{}).get("returncode"),"stream_sha":completed.get("stream",{}).get("received_sha256"),"gates":gates,"all_pass":report["all_proposed_gates_pass"]},ensure_ascii=False,indent=2)); return 0
    finally:
        try:
            if bridge is not None and bridge.poll() is None: bridge.kill(); bridge.wait(timeout=3)
        except Exception: pass
        try:
            if window is not None and not getattr(window,"_closed",False): window.close(); vc.pump(250)
        except Exception: pass


if __name__ == "__main__":
    raise SystemExit(main())
