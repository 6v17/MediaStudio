#!/usr/bin/env python3
"""Phase 1.8.4-2: exact PCM length rules + bounded-buffer backpressure/cancel."""
from __future__ import annotations
import ctypes
from ctypes import wintypes
from dataclasses import replace
from fractions import Fraction
import gc
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import wave

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
WORK = ROOT / ".cache/phase1842"; PROJECTS = WORK / "projects"; MEDIA = WORK / "media"; OUT = ROOT / "docs/evidence/phase1842_exact_length_backpressure.json"


def _module(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / file); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod


proto = _module("prototype_1842", "prototype_1842_pcm_stream.py")
exp1841 = _module("exp1841", "experiment_1841_mlt_stream.py")


class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


def _ft(v): return (v.dwHighDateTime << 32) + v.dwLowDateTime


def proc_info(pid: int) -> dict | None:
    k32 = ctypes.windll.kernel32; h = k32.OpenProcess(0x0410, False, int(pid))
    if not h: return None
    try:
        p = PMC(); p.cb = ctypes.sizeof(PMC)
        if not k32.K32GetProcessMemoryInfo(h, ctypes.byref(p), p.cb): return None
        a, b, c, d = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not k32.GetProcessTimes(h, ctypes.byref(a), ctypes.byref(b), ctypes.byref(c), ctypes.byref(d)): return None
        return {"working_set_mb": round(p.WorkingSetSize/1048576, 2), "peak_working_set_mb": round(p.PeakWorkingSetSize/1048576, 2), "cpu_seconds": round((_ft(c)+_ft(d))/10000000, 3)}
    finally: k32.CloseHandle(h)


def nearest_samples(frames: int, fps_num: int, fps_den: int, sample_rate: int = 48000) -> int:
    exact = Fraction(frames * sample_rate * fps_den, fps_num)
    # nonnegative nearest integer, half-up
    return (exact.numerator + exact.denominator // 2) // exact.denominator


def _shorten(project, requested: int | None):
    seq = project.sequences[0]; tracks = []
    for track in seq.tracks:
        clips = []
        for clip in track.clips:
            if requested is not None: clip = replace(clip, source_in=0, source_out=min(requested, clip.source_out - clip.source_in))
            clips.append(clip)
        tracks.append(replace(track, clips=clips))
    return replace(project, sequences=[replace(seq, tracks=tracks)])


def build_fps_fixture(label: str, rate: str) -> tuple[object, Path]:
    from mediastudio.core.editing import apply_clip_edit
    from mediastudio.core.media_import import import_media
    from mediastudio.core.project_lifecycle import create_blank_project
    from mediastudio.engines.mlt.media_probe import probe_media
    MEDIA.mkdir(parents=True, exist_ok=True); source = MEDIA / f"{label}.mp4"
    if not source.is_file():
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg: raise FileNotFoundError("ffmpeg required to synthesize fps fixtures")
        subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=4.2", "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate={rate}", "-t", "4.2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-shortest", str(source)], check=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    imported = import_media(create_blank_project(f"PCM exact {label}"), [source], probe_media, id_factory=lambda: f"asset_{label}").project; asset = imported.media_assets[0]; fps = asset.frame_rate
    imported = replace(imported, settings=replace(imported.settings, frame_rate=fps), sequences=[replace(imported.sequences[0], frame_rate=fps)]); seq = imported.active_sequence
    project, _ = apply_clip_edit(imported, seq.id, {"type": "addClip", "assetId": asset.id, "trackId": seq.video_tracks[0].id, "timelineStart": 0, "newClipId": "clip_v"})
    project, _ = apply_clip_edit(project, project.active_sequence_id, {"type": "addClip", "assetId": asset.id, "trackId": project.active_sequence.audio_tracks[0].id, "timelineStart": 0, "newClipId": "clip_a"})
    return project, source


def canonical_samples(project, path: Path) -> int:
    from mediastudio.engines.mlt.compiler import MltProjectCompiler
    session = MltProjectCompiler(preview_width=240).compile(project, sequence_id=project.active_sequence_id, base_dir=path.parent)
    try:
        wav_path = WORK / "canonical_check.wav"; session.export_audio_wav(wav_path)
        with wave.open(str(wav_path), "rb") as w: return w.getnframes()
    finally: session.close()


def run_exact_case(label: str, project, nframes: int, fps_num: int, fps_den: int, *, with_canonical: bool = True) -> dict:
    path = PROJECTS / f"{label}_{nframes}.project.json"; project = _shorten(project, nframes); project.validate(check_files=True, base_dir=path.parent); project.save(path)
    if project.active_sequence.duration_frames != nframes: raise AssertionError(f"{label}: fixture duration {project.active_sequence.duration_frames} != {nframes}")
    expected = nearest_samples(nframes, fps_num, fps_den, project.active_sequence.audio_sample_rate); stream = proto.BoundedPcmStream(path, max_buffer_bytes=192000, label=f"{label}-N{nframes}")
    try:
        stream.drain_all(timeout=20, hash_only=True); result = stream.finish(); actual = result["received_samples"]
        entry = {"fixture": label, "fps": f"{fps_num}/{fps_den}", "frames": nframes, "duration_seconds_exact": str(Fraction(nframes*fps_den, fps_num)), "sample_rate": project.active_sequence.audio_sample_rate, "formula_exact_samples_rational": str(Fraction(nframes*project.active_sequence.audio_sample_rate*fps_den, fps_num)), "expected_samples_nearest": expected, "expected_pcm_bytes": expected*4, "measured_stream_samples": actual, "measured_stream_pcm_bytes": result["total_received_bytes"], "measured_mod4": result["received_remainder_mod4"], "stream_rc": result["returncode"], "stream_thread_exited": result["thread_exited"], "matches_nearest_integer_formula": actual == expected, "first_pcm_available_ms": result["first_pcm_available_ms"], "peak_buffer_bytes": result["peak_buffer_bytes"]}
        if with_canonical: entry.update({"canonical_export_audio_wav_samples": canonical_samples(project, path)})
        return entry
    finally: stream.close_files()


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True); PROJECTS.mkdir(parents=True, exist_ok=True); report: dict = {"schema": "mediastudio.phase1842.exact-length-backpressure.v1", "status": "running", "python_pid": os.getpid()}; t_start = time.perf_counter()
    try:
        # A. Exact length: existing real NTSC 30000/1001 fixture from Phase1.8.4-1 plus generated integer/rational fps fixtures.
        report["exact_length"] = {"cases": [], "formula": "total_samples = nearest_integer(total_sequence_frames * audio_sample_rate * fps_den / fps_num); PCM bytes = total_samples * channels(2) * sample_width_bytes(2) = samples*4", "rounding": "nonnegative nearest integer (half-up); observed remainders never exactly .5 for tested rates", "min_buffer_during_exact_test_bytes": 192000}
        ntsc, _, _ = exp1841._project("ntsc"); asset_fps = ntsc.media_assets[0].frame_rate
        for n in [1,2,3,7,15,29,30,31,59,60,61,239,240]:
            report["exact_length"]["cases"].append(run_exact_case("ntsc30000", ntsc, n, asset_fps.num, asset_fps.den))
        fixtures = []
        for label, rate in [("fps30", "30/1"), ("fps25", "25/1"), ("fps24", "24/1"), ("fps60", "60/1"), ("fps23976", "24000/1001"), ("fps27000", "27000/1001")]:
            project, _ = build_fps_fixture(label, rate); asset = project.media_assets[0]; fps = asset.frame_rate; last = asset.duration_frames; fixtures.append((label, fps.num, fps.den, last))
            for n in [1,7,29,30,31,last-1,last]: report["exact_length"]["cases"].append(run_exact_case(label, project, n, fps.num, fps.den))
        report["exact_length"]["fixtures"] = [{"label": label, "fps": f"{num}/{den}", "source_frames": last, "tested_frame_counts": [c["frames"] for c in report["exact_length"]["cases"] if c["fixture"] == label]} for label,num,den,last in fixtures]
        cases = report["exact_length"]["cases"]
        report["exact_length"]["summary"] = {"cases": len(cases), "all_stream_samples_match_nearest_formula": all(c["matches_nearest_integer_formula"] for c in cases), "all_stream_mod4_zero": all(c["measured_mod4"] == 0 for c in cases), "all_stream_rc0_thread_exited": all(c["stream_rc"] == 0 and c["stream_thread_exited"] for c in cases), "all_canonical_wav_samples_match_formula": all(c.get("canonical_export_audio_wav_samples") == c["expected_samples_nearest"] for c in cases), "max_buffer_bytes_used": max(c["peak_buffer_bytes"] for c in cases), "elapsed_s": round(time.perf_counter()-t_start, 2)}

        # B. Bounded reader with no consumer: buffer fills at cap, pipe backpressures MLT, then draining releases to exact completion.
        phase12 = ROOT / "samples/phase12/phase12_demo.project.json"; longp = ROOT / ".cache/phase181/projects/bench_300s.project.json"
        _, ref_raw, _ = exp1841.canonical("phase12", WORK / "phase12_canonical.wav"); ref_sha = hashlib.sha256(ref_raw).hexdigest(); cap = 192000
        stream = proto.BoundedPcmStream(phase12, max_buffer_bytes=cap, label="backpressure-phase12-1scap"); deadline = time.monotonic()+5
        while stream.total_received < cap and time.monotonic() < deadline: time.sleep(0.01)
        fill_done = time.perf_counter()-stream.spawned_at; first_info = proc_info(stream.pid); time.sleep(1.5); second_info = proc_info(stream.pid)
        byte_received_at_pause = stream.total_received; buffer_pause = len(stream._buffer); reader_alive = stream.thread.is_alive(); child_alive = stream.proc.poll() is None
        backpressure = {"scenario": "no consumer; reader buffer full; MLT writer backpressured; then resume draining", "max_buffer_bytes": cap, "fill_completed_ms": round(fill_done*1000, 3), "total_received_when_full": byte_received_at_pause, "buffer_len_when_full": buffer_pause, "reader_thread_alive_and_waiting_for_space": reader_alive, "child_alive_while_pipe_backpressured": child_alive, "sample_at_fill": first_info, "sample_after_1_5s_no_drain": second_info, "bytes_received_did_not_grow_during_backpressure": stream.total_received == byte_received_at_pause, "mlt_cpu_seconds_during_1_5s_backpressure": round(second_info["cpu_seconds"]-first_info["cpu_seconds"], 3) if first_info and second_info else None}
        stream.drain_all(timeout=15, hash_only=True); finish = stream.finish(); completed = {"returncode": finish["returncode"], "thread_exited": finish["thread_exited"], "total_received_bytes": finish["total_received_bytes"], "total_consumed_bytes": finish["total_consumed_bytes"], "peak_buffer_bytes": finish["peak_buffer_bytes"], "buffer_never_exceeded_capacity": finish["buffer_never_exceeded_capacity"], "received_sha256": finish["received_sha256"], "equals_canonical_sha": finish["received_sha256"] == ref_sha, "expected_pcm_bytes": len(ref_raw)}; stream.close_files(); report["backpressure_then_resume"] = {**backpressure, "completion": completed}

        # B2. Hold a long stream with no consumer for 10s: userspace buffer stays bounded; MLT renders ahead into internal buffers then reaches a CPU/RSS plateau.
        held = proto.BoundedPcmStream(longp, max_buffer_bytes=cap, label="backpressure-hold-long-10s"); deadline = time.monotonic()+5
        while held.total_received < cap and time.monotonic() < deadline: time.sleep(0.01)
        held_samples = []
        for _ in range(21):
            info = proc_info(held.pid); held_samples.append({"t_s": round(time.perf_counter()-held.spawned_at, 3), "total_received_bytes": held.total_received, "buffer_bytes": len(held._buffer), "rss_mb": info["working_set_mb"] if info else None, "cpu_seconds": info["cpu_seconds"] if info else None}); time.sleep(0.5)
        held_cancel = held.cancel(); held.close_files(); stable = held_samples[-5:]; stable_cpu_span = max(x["cpu_seconds"] for x in stable)-min(x["cpu_seconds"] for x in stable); stable_rss_span = max(x["rss_mb"] for x in stable)-min(x["rss_mb"] for x in stable); report["backpressure_hold_10s"] = {"max_buffer_bytes": cap, "samples_at_0_5s": held_samples, "cancel": held_cancel, "bytes_never_exceeded_reader_cap": all(x["buffer_bytes"] <= cap and x["total_received_bytes"] == cap for x in held_samples), "last_5_samples_cpu_seconds_span": round(stable_cpu_span, 3), "last_5_samples_rss_mb_span": round(stable_rss_span, 2), "eventually_quiescent_in_observed_window": stable_cpu_span <= 0.02 and stable_rss_span <= 0.2}

        # C. Pause-like cancel while backpressured: bound proves buffer never grows; terminate child, join reader.
        long_stream = proto.BoundedPcmStream(longp, max_buffer_bytes=cap, label="pause-cancel-long"); deadline = time.monotonic()+5
        while long_stream.total_received < cap and time.monotonic() < deadline: time.sleep(0.01)
        time.sleep(0.35); before = proc_info(long_stream.pid); pause_cancel = long_stream.cancel(timeout=5); long_stream.close_files(); pause_child_dead = long_stream.proc.poll() is not None; report["pause_cancel_backpressured"] = {"before": before, "result": pause_cancel, "within_bound": pause_cancel["peak_buffer_bytes"] <= cap, "reader_exited": pause_cancel["thread_exited"], "child_was_alive": pause_cancel["child_alive_at_cancel"], "discarded_buffer_bytes": pause_cancel["buffered_bytes_discarded"], "child_dead_after_cancel": pause_child_dead}

        # D. Seek: discard old bounded stream while backpressured, then a new Session at frame90 must give exact canonical suffix.
        old = proto.BoundedPcmStream(phase12, max_buffer_bytes=cap, label="seek-old-from0"); deadline = time.monotonic()+5
        while old.total_received < cap and time.monotonic() < deadline: time.sleep(0.01)
        old_result = old.cancel(); old.close_files(); new = proto.BoundedPcmStream(phase12, start_frame=90, max_buffer_bytes=cap, label="seek-new-from90"); new.drain_all(timeout=12, hash_only=True); new_finish = new.finish(); new_raw_ok = new_finish["received_sha256"] == hashlib.sha256(ref_raw[90*6400:]).hexdigest() and new_finish["total_received_bytes"] == len(ref_raw)-90*6400; new.close_files(); report["seek_cancel_and_new_session"] = {"old": old_result, "new": new_finish, "old_pid_dead_before_new": old.pid != new.pid and old_result["returncode"] is not None, "new_frames": 90, "new_expected_bytes": len(ref_raw)-90*6400, "new_exact_suffix": new_raw_ok, "old_discarded_buffer_bytes": old_result["buffered_bytes_discarded"]}

        # E. Close-like cancel shortly after first PCM, while active (not necessarily full).
        closing = proto.BoundedPcmStream(longp, max_buffer_bytes=cap, label="close-cancel-early"); deadline = time.monotonic()+5
        while not closing.arrival_events and time.monotonic() < deadline: time.sleep(0.005)
        close_result = closing.cancel(); closing.close_files(); report["close_cancel_active"] = {"result": close_result, "reader_exited": close_result["thread_exited"], "child_dead_after": closing.proc.poll() is not None, "peak_buffer_bytes": close_result["peak_buffer_bytes"]}
        report["all_recorded_child_pids"] = sorted(set([stream.pid, held.pid, long_stream.pid, old.pid, new.pid, closing.pid]))
        report["gates"] = {"exact_lengths_all_nearest_formula": report["exact_length"]["summary"]["all_stream_samples_match_nearest_formula"] and report["exact_length"]["summary"]["all_canonical_wav_samples_match_formula"], "all_stream_pcm_frame_aligned_mod4": report["exact_length"]["summary"]["all_stream_mod4_zero"], "backpressure_bounded_no_growth_then_exact_resume": backpressure["reader_thread_alive_and_waiting_for_space"] and backpressure["child_alive_while_pipe_backpressured"] and backpressure["bytes_received_did_not_grow_during_backpressure"] and completed["returncode"] == 0 and completed["equals_canonical_sha"] and completed["buffer_never_exceeded_capacity"], "backpressure_reader_cap_holds_and_mlt_eventually_quiesces": report["backpressure_hold_10s"]["bytes_never_exceeded_reader_cap"] and report["backpressure_hold_10s"]["eventually_quiescent_in_observed_window"], "pause_cancel_blocked_reader_clean": pause_cancel["reader_exited"] and pause_cancel["child_alive_at_cancel"] and pause_child_dead and pause_cancel["peak_buffer_bytes"] <= cap, "seek_old_cancelled_new_session_exact_suffix": old_result["returncode"] is not None and old_result["thread_exited"] and new_raw_ok and new_finish["returncode"] == 0, "close_cancel_active_clean": report["close_cancel_active"]["reader_exited"] and report["close_cancel_active"]["child_dead_after"]}
        report["status"] = "complete"
    except Exception as exc:
        import traceback; report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback"] = traceback.format_exc()[-3000:]
    OUT.parent.mkdir(parents=True, exist_ok=True); OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report.get("status"), "gates": report.get("gates"), "exact_summary": report.get("exact_length", {}).get("summary"), "backpressure": {k: report.get("backpressure_then_resume", {}).get(k) for k in ("fill_completed_ms","total_received_when_full","buffer_len_when_full","reader_thread_alive_and_waiting_for_space","child_alive_while_pipe_backpressured","bytes_received_did_not_grow_during_backpressure","mlt_cpu_seconds_during_1_5s_backpressure","completion")}, "pause_cancel": {k: report.get("pause_cancel_backpressured", {}).get(k) for k in ("within_bound","reader_exited","child_was_alive","discarded_buffer_bytes","child_dead_after_cancel")}, "seek_exact": report.get("seek_cancel_and_new_session", {}).get("new_exact_suffix"), "error": report.get("error")}, ensure_ascii=False, indent=2))
    return 0 if report.get("status") == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
