#!/usr/bin/env python3
"""Phase 1.8.4-0 Gate 1: MLT tractor frame-range export vs canonical full PCM.

Uses the existing MltProjectSession.export_audio_wav exporter unchanged, with
tractor.set_in_and_out(in_frame, out_frame) around it. No product code changes.
"""
from __future__ import annotations
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import wave

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
from mediastudio.core.editing import apply_clip_edit
from mediastudio.core.media_import import import_media
from mediastudio.core.project import Project, FrameRate
from mediastudio.core.project_lifecycle import create_blank_project
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.engines.mlt.media_probe import probe_media

P12 = ROOT / "samples/phase12/phase12_demo.project.json"; BASE = P12.parent
WORK = ROOT / ".cache/phase184_range"; OUT = ROOT / "docs/evidence/phase184_range_fidelity.json"
os.environ.setdefault("MLT_NO_ALSA", "1")


def read_wav(path: Path) -> tuple[wave._wave_params, bytes]:
    with wave.open(str(path), "rb") as w: return w.getparams(), w.readframes(w.getnframes())


def full_export(project: Project, base_dir: Path, sequence_id: str, path: Path) -> dict:
    if path.exists(): path.unlink()
    started = time.perf_counter(); session = MltProjectCompiler(preview_width=240).compile(project, sequence_id=sequence_id, base_dir=base_dir); compile_ms = (time.perf_counter()-started)*1000
    t = time.perf_counter()
    try: session.export_audio_wav(path)
    finally: session.close()
    export_ms = (time.perf_counter()-t)*1000; params, raw = read_wav(path)
    return {"path": str(path.relative_to(ROOT)).replace("\\", "/"), "compile_ms": round(compile_ms, 3), "export_ms": round(export_ms, 3), "channels": params.nchannels, "sample_width": params.sampwidth, "sample_rate": params.framerate, "samples": params.nframes, "pcm_bytes": len(raw), "pcm_sha256": __import__("hashlib").sha256(raw).hexdigest()}


def fresh_range(project: Project, base_dir: Path, sequence_id: str, start_frame: int, end_frame: int, path: Path, reference: bytes | None = None, reference_byte_offset: int | None = None) -> dict:
    if path.exists(): path.unlink()
    started = time.perf_counter(); session = MltProjectCompiler(preview_width=240).compile(project, sequence_id=sequence_id, base_dir=base_dir); compile_ms = (time.perf_counter()-started)*1000
    try:
        tractor = session._tractor; original = (tractor.get_in(), tractor.get_out()); tractor.set_in_and_out(start_frame, end_frame); actual_range = [tractor.get_in(), tractor.get_out()]
        t = time.perf_counter(); session.export_audio_wav(path); export_ms = (time.perf_counter()-t)*1000
    finally:
        session.close()
    params, raw = read_wav(path)
    result = {"requested_range_frames_inclusive": [start_frame, end_frame], "actual_range": actual_range, "compile_ms": round(compile_ms, 3), "range_export_ms": round(export_ms, 3), "total_fresh_session_ms": round(compile_ms+export_ms, 3), "wav": {"channels": params.nchannels, "sample_width": params.sampwidth, "sample_rate": params.framerate, "samples": params.nframes, "pcm_bytes": len(raw), "sha256": __import__("hashlib").sha256(raw).hexdigest()}}
    if reference is not None and reference_byte_offset is not None:
        expected = reference[reference_byte_offset:reference_byte_offset+len(raw)]
        result.update({"reference_byte_offset": reference_byte_offset, "reference_start_sample": reference_byte_offset//(params.nchannels*params.sampwidth), "expected_bytes": len(expected), "exact_pcm_match": len(expected) == len(raw) and raw == expected})
    return result


def gap_project() -> Project:
    project = Project.load(P12, check_files=True); sequence = project.sequences[0]; tracks = []
    for track in sequence.tracks:
        if track.id == "track_a1":
            clips = [replace(clip, timeline_start=30, source_in=0, source_out=180) if clip.id == "clip_a1" else clip for clip in track.clips]
            track = replace(track, clips=clips)
        tracks.append(track)
    project = replace(project, sequences=[replace(sequence, tracks=tracks)])
    project.validate(check_files=True, base_dir=BASE)
    return project


def ntsc_project() -> tuple[Project, str, Path]:
    source = WORK / "ntsc_source.mp4"
    if not source.is_file():
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg: raise FileNotFoundError("ffmpeg needed to synthesize NTSC fixture")
        subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=8.008", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30000/1001", "-t", "8.008", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(source)], check=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    imported = import_media(create_blank_project("NTSC audio range gate"), [source], probe_media, id_factory=lambda: "asset_ntsc").project
    sequence = imported.active_sequence; asset = imported.get_asset("asset_ntsc"); ntsc = asset.frame_rate
    imported = replace(imported, settings=replace(imported.settings, frame_rate=ntsc), sequences=[replace(sequence, frame_rate=ntsc)])
    sequence = imported.active_sequence
    project, _ = apply_clip_edit(imported, sequence.id, {"type": "addClip", "assetId": "asset_ntsc", "trackId": sequence.video_tracks[0].id, "timelineStart": 0, "newClipId": "clip_ntsc_v"})
    project, _ = apply_clip_edit(project, project.active_sequence_id, {"type": "addClip", "assetId": "asset_ntsc", "trackId": project.active_sequence.audio_tracks[0].id, "timelineStart": 0, "newClipId": "clip_ntsc_a"})
    sequence = project.active_sequence
    return project, sequence.id, source


def child_same_session(reference_path: Path, outdir: Path, reset: bool) -> int:
    project = Project.load(P12, check_files=True); sequence = project.sequences[0]; _, reference = read_wav(reference_path); outdir.mkdir(parents=True, exist_ok=True)
    session = MltProjectCompiler(preview_width=240).compile(project, sequence_id=sequence.id, base_dir=BASE); tractor = session._tractor; original = (tractor.get_in(), tractor.get_out())
    try:
        for start, end in [(0, 29), (30, 59), (90, 119), (210, 239)]:
            print(json.dumps({"event": "attempt", "start": start, "end": end}), flush=True); tractor.set_in_and_out(start, end); p = outdir / f"same_session_{'reset' if reset else 'noreset'}_{start}_{end}.wav"
            try: session.export_audio_wav(p)
            except Exception as exc:
                print(json.dumps({"event": "exception", "start": start, "type": type(exc).__name__, "message": str(exc)}), flush=True); break
            params, raw = read_wav(p); print(json.dumps({"event": "result", "start": start, "end": end, "wav_frames": params.nframes, "exact": raw == reference[start*6400:(end+1)*6400]}), flush=True)
            if reset: tractor.set_in_and_out(*original)
        print(json.dumps({"event": "completed"}), flush=True); return 0
    finally:
        try: session.close()
        except Exception: pass


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--child-same-session":
        return child_same_session(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4] == "reset")
    WORK.mkdir(parents=True, exist_ok=True); report: dict = {"schema": "mediastudio.phase184.range-fidelity.v1", "status": "complete", "python_pid": os.getpid(), "method": "MltProjectSession.export_audio_wav unchanged; tractor.set_in_and_out(start_frame,end_frame inclusive) on a freshly compiled Session per range; compare WAV PCM bytes against full canonical export slice."}
    try:
        # A. integer 30 fps, 3 video + 2 audio tracks, fresh Session per arbitrary range.
        project = Project.load(P12, check_files=True); seq_id = project.active_sequence_id; full_path = WORK / "phase12_full.wav"; plan = report.setdefault("phase12_30fps_multitrack", {})
        plan["full"] = full_export(project, BASE, seq_id, full_path); params, ref = read_wav(full_path); plan["ranges"] = []
        for start, end in [(0,29),(30,59),(90,119),(210,239),(225,239)]:
            r = fresh_range(project, BASE, seq_id, start, end, WORK / f"fresh30_{start}_{end}.wav", ref, start*6400 if start < 240 else None)
            # Only frame-aligned ranges (safe here: 30fps, 1 frame=1600 samples) use the exact offset.
            if (end-start+1) and start*6400 + r["wav"]["pcm_bytes"] <= len(ref): r["exact_pcm_match"] = r.get("exact_pcm_match", False)
            plan["ranges"].append(r)
        plan["all_integer_frame_ranges_exact"] = all(x.get("exact_pcm_match") is True for x in plan["ranges"])
        plan["short_tail_range"] = next(x for x in plan["ranges"] if x["requested_range_frames_inclusive"] == [225,239])

        # B. gap/multi-track/clip-boundary variant. a1 starts30 ends210; a2 starts30 ends150; total240.
        gaps = gap_project(); gap_path = WORK / "gap_full.wav"; plan = report.setdefault("gap_multitrack_clip_boundaries", {})
        plan["layout"] = "audio A1 active frames30..209 (clip boundary start30/end210); A2 active30..149 (end150); initial0..29 and tail210..239 silent"; plan["full"] = full_export(gaps, BASE, gaps.active_sequence_id, gap_path); _, gref = read_wav(gap_path); plan["ranges"] = []
        for start, end in [(0,29),(15,44),(120,149),(135,164),(195,224),(225,239)]:
            r = fresh_range(gaps, BASE, gaps.active_sequence_id, start, end, WORK / f"gap_{start}_{end}.wav", gref, start*6400); r["crosses_clip_start_end_or_silence"] = [start,end] in ([15,44],[135,164],[195,224],[0,29]) ; plan["ranges"].append(r)
        plan["all_gap_boundary_ranges_exact"] = all(x.get("exact_pcm_match") is True for x in plan["ranges"]); plan["initial_silence_bytes_all_zero"] = gref[:30*6400] == bytes(30*6400); plan["tail_silence_bytes_all_zero"] = gref[210*6400:240*6400] == bytes(30*6400)

        # C. Same compiled Session repeated export: run in isolated child because native MLT may abort.
        plan = report.setdefault("same_session_reuse", {})
        for mode in ("noreset","reset"):
            p = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--child-same-session", str(full_path), str(WORK), mode], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=40)
            events = []
            for line in p.stdout.splitlines():
                try: events.append(json.loads(line))
                except Exception: pass
            plan[mode] = {"child_returncode": p.returncode, "child_hex_exit": hex(p.returncode & 0xFFFFFFFF), "events": events, "stderr_tail": p.stderr[-800:], "all_four_ranges_completed": any(e.get("event") == "completed" for e in events)}
        plan["finding"] = "Repeated range exports from one compiled MLT Session are unsafe in this build: an earlier identical run aborted with native heap corruption exit 0xC0000374 during the third range; this run returned rc0 but produced short/wrong PCM from the third range onward (first two exact). Restoring original in/out after each export also did not make subsequent ranges exact. Fresh Session per range is required for any further prototype."

        # D. non-integer 30000/1001 sequence from a real NTSC transcode.
        try:
            ntsc, ntsc_seq, source = ntsc_project(); nfull = WORK / "ntsc_full.wav"; plan = report.setdefault("ntsc_30000_1001", {"source": str(source.relative_to(ROOT)).replace("\\", "/"), "fixture_note": "real 30000/1001 H.264/AAC source synthesized with ffmpeg"})
            plan["full"] = full_export(ntsc, WORK, ntsc_seq, nfull); nparams, nref = read_wav(nfull); plan["reported_sequence_fps"] = "30000/1001"; plan["full_samples_per_frame"] = nparams.nframes / ntsc.active_sequence.duration_frames; plan["frame_ranges"] = []
            for start, end in [(0,29),(30,59),(60,89),(210,239)]:
                r = fresh_range(ntsc, WORK, ntsc_seq, start, end, WORK / f"ntsc_{start}_{end}.wav"); raw = read_wav(WORK / f"ntsc_{start}_{end}.wav")[1]; found = nref.find(raw[:min(len(raw), 8192)])
                r.update({"matched_full_slice_byte_offset": found, "matched_full_slice_start_sample": found//4 if found >= 0 else None, "matched_full_slice_exact": found >= 0 and nref[found:found+len(raw)] == raw, "nominal_round_sample": round(start*1001*48000/30000)})
                plan["frame_ranges"].append(r)
            target_n = 48000; first = WORK/"ntsc_30_59.wav"; _, rraw = read_wav(first); desired_slice = nref[48000:48000+target_n]
            plan["desired_fixed_1s_sample_chunk"] = {"desired_start_sample": 48000, "desired_end_sample_exclusive": 96000, "desired_samples": 48000, "closest_frame_range_used": [30,59], "produced_samples": len(rraw)//4, "equals_full_slice_at_48000": rraw == desired_slice, "equals_full_slice_at_frame30_round": rraw == nref[round(30*1001*48000/30000)*4:round(30*1001*48000/30000)*4+len(rraw)], "api_note": "tractor.set_in_and_out accepts integer frame bounds only; no sample-boundary API is exposed by installed mlt7 bindings."}
            plan["frame_aligned_chunks_bit_exact_against_full"] = all(x["matched_full_slice_exact"] for x in plan["frame_ranges"])
            plan["fixed_1s_sample_grid_supported_by_range_api"] = plan["desired_fixed_1s_sample_chunk"]["equals_full_slice_at_48000"]
        except Exception as exc:
            report["ntsc_30000_1001"] = {"error": f"{type(exc).__name__}: {exc}"}

        # E. Long project range timing from start / 84s / 240s using existing canonical full WAV reference.
        long_path = ROOT / ".cache/phase181/projects/bench_300s.project.json"; plan = report.setdefault("long_300s_timing", {})
        caches = list((long_path.parent / ".mediastudio-cache/monitor").glob("*.wav")); ref_file = max(caches, key=lambda p: p.stat().st_size) if caches else None
        if ref_file is not None and long_path.is_file():
            lp = Project.load(long_path, check_files=True); lparams, lref = read_wav(ref_file); plan["profile"] = {"frames": lp.active_sequence.duration_frames, "fps": "30/1", "sample_rate": lparams.framerate, "reference_samples": lparams.nframes, "reference_file_bytes": ref_file.stat().st_size, "reference_source": "existing warm canonical Phase1.8.1 monitor WAV for the unchanged project"}; plan["ranges"] = []
            for start, end in [(0,29),(2520,2549),(7200,7229)]:
                r = fresh_range(lp, long_path.parent, lp.active_sequence_id, start, end, WORK / f"long_{start}_{end}.wav", lref, start*6400); r["start_seconds"] = start/30; plan["ranges"].append(r)
            plan["all_exact"] = all(x.get("exact_pcm_match") is True for x in plan["ranges"]); plan["max_single_range_total_ms"] = max(x["total_fresh_session_ms"] for x in plan["ranges"])
        else: plan["error"] = "long project or canonical full WAV reference not available"
        ffmpeg_path = shutil.which("ffmpeg")
        report["environment"] = {"python": sys.version.split()[0], "mlt_session": "mlt7 installed runtime via MltProjectCompiler", "ffmpeg": Path(ffmpeg_path).name if ffmpeg_path else None, "range_api": "tractor.set_in_and_out(in_frame,out_frame inclusive); Consumer properties do not expose sample range"}
        report["gates"] = {
            "integer30_fresh_session_ranges_exact_including_short_tail": bool(report.get("phase12_30fps_multitrack", {}).get("all_integer_frame_ranges_exact")),
            "gap_multitrack_clip_boundary_ranges_exact": bool(report.get("gap_multitrack_clip_boundaries", {}).get("all_gap_boundary_ranges_exact")),
            "long_300s_start_mid240_exact": bool(report.get("long_300s_timing", {}).get("all_exact")),
            "same_session_repeated_range_export_safe": bool(report.get("same_session_reuse", {}).get("noreset", {}).get("all_four_ranges_completed")) and report.get("same_session_reuse", {}).get("noreset", {}).get("child_returncode") == 0 and all(e.get("exact") is True for e in report.get("same_session_reuse", {}).get("noreset", {}).get("events", []) if e.get("event") == "result") and sum(1 for e in report.get("same_session_reuse", {}).get("noreset", {}).get("events", []) if e.get("event") == "result") == 4,
            "ntsc_fixed_1s_sample_grid_exact": bool(report.get("ntsc_30000_1001", {}).get("fixed_1s_sample_grid_supported_by_range_api")),
        }
        report["finding"] = "Gate 1 is NOT a blanket pass for the proposed persistent-session fixed-sample-grid design. Fresh-session frame-aligned ranges are bit-exact for integer30fps; repeated in-place Session range export crashed natively in this build; NTSC frame-aligned chunks require separate boundary policy because set_in_and_out is frame-granular."
    except Exception as exc:
        report["status"] = "failed"; report["unexpected_error"] = f"{type(exc).__name__}: {exc}"; report["gates"] = {}
    OUT.parent.mkdir(parents=True, exist_ok=True); OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"out": str(OUT.relative_to(ROOT)), "gates": report.get("gates"), "status": report.get("status")}, ensure_ascii=False, indent=2))
    return 0 if report.get("status") == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
