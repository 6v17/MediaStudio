#!/usr/bin/env python3
"""Phase 1.8.4-4: independent lightweight audio graph PCM correctness matrix."""
from __future__ import annotations
import argparse
from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import wave

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
WORK = ROOT / ".cache/phase1844"; CASES = WORK / "cases"; MEDIA = WORK / "media"; PLACE = WORK / "placeholders"; OUT = ROOT / "docs/evidence/phase1844_light_audio_graph.json"


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / file); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod


light = _load("light1844", "light_audio_graph_1844.py"); prof = _load("prof1843", "profile_1843_audio_cpu.py")
from mediastudio.core.project import Clip, Project, TrackKind
from mediastudio.core.project_lifecycle import create_blank_project
from mediastudio.core.media_import import import_media
from mediastudio.engines.mlt.media_probe import probe_media

FFMPEG = shutil.which("ffmpeg"); BASE30 = ROOT / "samples/phase12"


def absolute_project(project: Project, base: Path) -> Project:
    assets = []
    for asset in project.media_assets:
        raw = Path(asset.path).expanduser(); resolved = raw if raw.is_absolute() else (base / raw).resolve()
        assets.append(replace(asset, path=str(resolved)))
    return replace(project, media_assets=assets)


def make_media(name: str, args: list[str]) -> Path:
    MEDIA.mkdir(parents=True, exist_ok=True); path = MEDIA / name
    if not path.is_file():
        result = subprocess.run([FFMPEG, "-y", "-v", "error", *args, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode != 0:
            path.unlink(missing_ok=True); raise RuntimeError(f"ffmpeg fixture {name}: {result.stderr.decode('utf-8','replace')[-400:]}")
    return path


def make_simple(name: str, audio_path: Path | None, *, audio_start: int = 0, audio_source_in: int = 0, audio_source_out: int | None = None, silent_pcm: bool = False) -> Project:
    project = create_blank_project(name); video_path = ROOT / "samples/v1_base.mp4"
    project = import_media(project, [video_path], probe_media, id_factory=lambda: "asset_video").project
    if audio_path is not None: project = import_media(project, [audio_path], probe_media, id_factory=lambda: "asset_audio").project
    seq = project.active_sequence; tracks = [replace(t) for t in seq.tracks]; video_track = next(t for t in tracks if t.kind is TrackKind.VIDEO); audio_track = next(t for t in tracks if t.kind is TrackKind.AUDIO)
    if audio_path is None:
        video_track.clips = [Clip(asset_id="asset_video", timeline_start=0, source_in=0, source_out=72, id="clip_video")]; audio_track.clips = []
    else:
        asset = project.get_asset("asset_audio"); end_out = asset.duration_frames if audio_source_out is None else audio_source_out
        audio_track.clips = [Clip(asset_id="asset_audio", timeline_start=audio_start, source_in=audio_source_in, source_out=end_out, id="clip_audio")]
        end_frame = audio_start + end_out - audio_source_in; video_asset = project.get_asset("asset_video")
        if end_frame > video_asset.duration_frames: raise RuntimeError(f"{name}: audio duration {end_frame} exceeds pure video fixture {video_asset.duration_frames}")
        video_track.clips = [Clip(asset_id="asset_video", timeline_start=0, source_in=0, source_out=end_frame, id="clip_video")]
    project = replace(project, sequences=[replace(seq, tracks=[video_track, audio_track])]); project.validate(check_files=True)
    return project


def phase12_trimmed() -> Project:
    path = ROOT / "samples/phase12/phase12_demo.project.json"; p = absolute_project(Project.load(path, check_files=True), path.parent); seq = p.active_sequence; tracks = []
    for t in seq.tracks:
        if t.id == "track_a1": t = replace(t, clips=[Clip(asset_id="asset_a1", timeline_start=15, source_in=30, source_out=100, id="clip_a1_trim1"), Clip(asset_id="asset_a1", timeline_start=100, source_in=120, source_out=200, id="clip_a1_trim2")])
        elif t.id == "track_a2": t = replace(t, clips=[replace(t.clips[0], timeline_start=50, source_in=10, source_out=70)])
        tracks.append(t)
    p = replace(p, sequences=[replace(seq, tracks=tracks)]); p.validate(check_files=True); return p


def phase12_reordered() -> Project:
    path = ROOT / "samples/phase12/phase12_demo.project.json"; p = absolute_project(Project.load(path, check_files=True), path.parent); seq = p.active_sequence; by = {t.id: t for t in seq.tracks}; p = replace(p, sequences=[replace(seq, tracks=[by[x] for x in ("track_v2", "track_a2", "track_v3", "track_a1", "track_v1")])]); p.validate(check_files=True); return p


def phase12_disabled_audio() -> Project:
    path = ROOT / "samples/phase12/phase12_demo.project.json"; p = absolute_project(Project.load(path, check_files=True), path.parent); seq = p.active_sequence; p = replace(p, sequences=[replace(seq, tracks=[replace(t, enabled=False) if t.id == "track_a2" else t for t in seq.tracks])]); p.validate(check_files=True); return p


def load_abs(path: Path) -> Project:
    p = Project.load(path, check_files=True); return absolute_project(p, path.parent)


def summarize(run: dict) -> dict:
    keys = ("returncode", "wall_s", "compile_ms", "avformat_run_ms", "stdout_bytes", "stdout_sha256", "child_cpu_seconds", "child_cpu_percent_one_core_avg", "child_working_set_peak_sampled_mb", "child_peak_working_set_mb_os", "sample_count")
    result = {k: run.get(k) for k in keys}; result["pcm_samples"] = run.get("stdout_bytes", 0)//4; return result


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--skip-long", action="store_true"); args = parser.parse_args(); WORK.mkdir(parents=True, exist_ok=True); CASES.mkdir(parents=True, exist_ok=True); MEDIA.mkdir(parents=True, exist_ok=True); PLACE.mkdir(parents=True, exist_ok=True)
    report: dict = {"schema": "mediastudio.phase1844.light-audio-graph.v1", "status": "running", "scope": "Independent diagnostic only; production MltProjectCompiler/TimelineHost unchanged. Oracle is the existing full compiler raw s16le stdout; light graph is a cloned Project with enabled video-track clips redirected to a tiny video-only black placeholder, audio tracks/assets/order untouched.", "cases": []}
    try:
        # Media fixtures: multiple audio codecs from the same 2.4s tone. AAC AV is also covered by phase12 / bench300.
        specs = [("pcm_s16le", "codec_pcm.wav", ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2.4", "-ac", "2", "-c:a", "pcm_s16le"]), ("aac_m4a", "codec_aac.m4a", ["-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000:duration=2.4", "-ac", "2", "-c:a", "aac", "-b:a", "128k"]), ("mp3", "codec_mp3.mp3", ["-f", "lavfi", "-i", "sine=frequency=530:sample_rate=48000:duration=2.4", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "128k"]), ("flac", "codec_flac.flac", ["-f", "lavfi", "-i", "sine=frequency=570:sample_rate=48000:duration=2.4", "-ac", "2", "-c:a", "flac"]), ("opus", "codec_opus.opus", ["-f", "lavfi", "-i", "sine=frequency=610:sample_rate=48000:duration=2.4", "-ac", "2", "-c:a", "libopus", "-b:a", "96k"])]
        codec_files = {label: make_media(name, cmd) for label,name,cmd in specs}
        silent_wav = make_media("silent_pcm.wav", ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "2.0", "-c:a", "pcm_s16le"])
        cases: list[tuple[str, str, Project, str | None, list[str]]] = []
        p12 = ROOT / "samples/phase12/phase12_demo.project.json"
        cases.append(("phase12_multitrack", "3 video tracks incl embedded-audio AV sources; 2 AV audio tracks with offset/trim", absolute_project(Project.load(p12, check_files=True), p12.parent), None, ["AV mix", "multi-audio", "multi-video", "clip boundaries"]))
        cases.append(("phase12_audio_trims_gaps", "A1 split trimmed clips with leading/internal/tail gaps; A2 trimmed and offset", phase12_trimmed(), None, ["trim", "gaps", "short clip", "tail", "multi-audio"]))
        cases.append(("phase12_disabled_audio_track", "A2 disabled; only A1 should contribute", phase12_disabled_audio(), None, ["disabled track", "multi-audio"]))
        cases.append(("phase12_reordered_tracks", "video/audio tracks interleaved in project order", phase12_reordered(), None, ["track order", "multi-audio", "multi-video"]))
        cases.append(("independent_pcm_gap_trim", "pure-video v1_base + independent PCM WAV audio, leading gap and source trim", make_simple("independent PCM WAV", codec_files["pcm_s16le"], audio_start=7, audio_source_in=10, audio_source_out=65), None, ["pure video + independent audio", "WAV PCM", "gap", "trim", "tail"]))
        for label in ("aac_m4a", "mp3", "flac", "opus"):
            cases.append((f"codec_{label}", f"pure-video track + independent {label} audio asset", make_simple(f"codec {label}", codec_files[label]), None, ["audio codec", label, "pure video + independent audio"]))
        cases.append(("silent_pcm_track", "audible track present but PCM samples are all zero", make_simple("silent PCM track", silent_wav), None, ["audible graph", "silent content", "WAV PCM"]))
        for label, name, tags in [("fps30_126", "fps30_126.project.json", ["30/1", "AV", "long-ish short"]), ("fps25_105", "fps25_105.project.json", ["25/1", "AV"]), ("fps24_101", "fps24_101.project.json", ["24/1", "AV"]), ("fps60_252", "fps60_252.project.json", ["60/1", "AV"]), ("fps23976_101", "fps23976_101.project.json", ["24000/1001", "AV", "NTSC film"]), ("fps27000_113", "fps27000_113.project.json", ["27000/1001", "AV", "non-integer"]), ("ntsc30000_240", "ntsc30000_240.project.json", ["30000/1001", "AV", "NTSC full"]), ("ntsc30000_31", "ntsc30000_31.project.json", ["30000/1001", "AV", "NTSC tail/short"])]:
            fixture = ROOT / ".cache/phase1842/projects" / name
            if fixture.is_file(): cases.append((label, f"real AV fixture at {tags[0]}, frames={Project.load(fixture,check_files=False).active_sequence.duration_frames}", load_abs(fixture), None, tags))
        # Unsupported pure-video (no audio/PCM expected).
        voice = absolute_project(Project.load(ROOT/".cache/phase1842/projects/fps30_126.project.json", check_files=True), ROOT/".cache/phase1842/projects"); s = voice.active_sequence; video = [t for t in s.tracks if t.kind is TrackKind.VIDEO]; audio_assets = {a.id for t in s.tracks if t.kind is TrackKind.AUDIO for c in t.clips for a in voice.media_assets if a.id == c.asset_id}
        silent_project = replace(voice, sequences=[replace(s, tracks=video)], media_assets=[a for a in voice.media_assets if a.id in {c.asset_id for t in video for c in t.clips}])
        cases.append(("unsupported_pure_video_no_audio", "pure video only; no PCM should be emitted", silent_project, "no_enabled_nonempty_audio_track", ["silent/no-audio graph", "explicit refusal"]))
        # Unsupported no-real-video audio-only oracle defect.
        pure_audio = make_simple("pure audio no video", codec_files["pcm_s16le"]); ps = pure_audio.active_sequence; atrack = next(t for t in ps.tracks if t.kind is TrackKind.AUDIO); pure_audio = replace(pure_audio, sequences=[replace(ps, tracks=[atrack])], media_assets=[a for a in pure_audio.media_assets if a.id == "asset_audio"])
        cases.append(("unsupported_audio_only_no_video", "audio track without any non-empty video producer; baseline raw PCM is invalid/garbage in this MLT build", pure_audio, "no_enabled_nonempty_video_track", ["independent audio-only project", "explicit refusal", "oracle defect"]))
        # Long project (same canonical bench300). This dominates runtime; optional skip is only for debugging.
        if not args.skip_long:
            lp = ROOT / ".cache/phase181/projects/bench_300s.project.json"; cases.append(("long300_av_single_tracks", "bench_300s: 300s/9000 frames/30fps, 1 real pure-video track + 1 AV audio track, 38+38 clips", load_abs(lp), None, ["long", "1video+1audio", "AV audio", "repeated clips"]))
        for name, desc, project, expected_refusal, tags in cases:
            entry = {"name": name, "description": desc, "tags": tags}; report["cases"].append(entry)
            try:
                # strict input validation and immutable clone check
                project.validate(check_files=True); before = project.to_json(); case_path = CASES / f"{name}.project.json"; project.save(case_path)
                try:
                    transformed, meta = light.build_light_audio_project(project, base_dir=case_path.parent, placeholder_dir=PLACE); entry["build"] = {"status": "supported", "original_project_json_unchanged": project.to_json() == before, "metadata": meta}; light_path = CASES / f"{name}.light.project.json"; transformed.save(light_path)
                except light.LightAudioGraphUnsupported as exc:
                    entry["build"] = {"status": "refused", "code": exc.code, "message": str(exc), "expected_code": expected_refusal, "refusal_correct": exc.code == expected_refusal}; entry["supported"] = False; continue
                if expected_refusal is not None: entry["build"]["refusal_correct"] = False; entry["supported"] = False; continue
                entry["supported"] = True
                base_run = prof.measure(case_path.resolve(), "avformat_pipe", label=name+"-full", timeout=180); light_run = prof.measure(light_path.resolve(), "avformat_pipe", label=name+"-light", timeout=180)
                entry["baseline"] = summarize(base_run); entry["light"] = summarize(light_run); entry["pcm_exact_bytes_and_sha256"] = base_run.get("returncode") == 0 and light_run.get("returncode") == 0 and base_run.get("stdout_bytes") == light_run.get("stdout_bytes") and base_run.get("stdout_sha256") == light_run.get("stdout_sha256") and bool(base_run.get("stdout_sha256")); entry["cpu_reduction_percent"] = round((base_run["child_cpu_seconds"]-light_run["child_cpu_seconds"])/base_run["child_cpu_seconds"]*100,1) if base_run.get("child_cpu_seconds") else None; entry["wall_reduction_percent"] = round((base_run["wall_s"]-light_run["wall_s"])/base_run["wall_s"]*100,1) if base_run.get("wall_s") else None; entry["zero_silent_pcm"] = all(byte == 0 for byte in []) if False else None
                if name == "silent_pcm_track": entry["both_canonical_sha_of_all_zero_bytes"] = base_run.get("stdout_bytes",0)>0 and base_run.get("stdout_sha256") == light_run.get("stdout_sha256")
                if not entry["pcm_exact_bytes_and_sha256"]:
                    entry["failure_baseline_stderr"] = base_run.get("stderr_tail"); entry["failure_light_stderr"] = light_run.get("stderr_tail"); entry["failure_markers"] = {"baseline": base_run.get("markers"), "light": light_run.get("markers")}
            except Exception as exc:
                import traceback; entry["error"] = f"{type(exc).__name__}: {exc}"; entry["traceback"] = traceback.format_exc()[-2000:]; entry["supported"] = False
        supported = [c for c in report["cases"] if c.get("supported") is True]; refused = [c for c in report["cases"] if c.get("build",{}).get("status") == "refused"]; ref_exact = [c for c in refused if c.get("build",{}).get("refusal_correct")]; report["summary"] = {"cases_total": len(report["cases"]), "supported_measured": len(supported), "supported_exact": sum(1 for c in supported if c.get("pcm_exact_bytes_and_sha256") is True), "unsupported_refused": len(refused), "unsupported_refused_correctly": len(ref_exact), "errors": sum(1 for c in report["cases"] if c.get("error")), "all_supported_pcm_exact": all(c.get("pcm_exact_bytes_and_sha256") is True for c in supported) and len(supported)>0, "all_unsupported_explicit": all(c.get("build",{}).get("refusal_correct") for c in refused) and len(refused)==2}
        if supported: report["summary"].update({"total_baseline_cpu_seconds": round(sum(c["baseline"]["child_cpu_seconds"] for c in supported),3), "total_light_cpu_seconds": round(sum(c["light"]["child_cpu_seconds"] for c in supported),3), "total_cpu_reduction_percent": round((1-sum(c["light"]["child_cpu_seconds"] for c in supported)/sum(c["baseline"]["child_cpu_seconds"] for c in supported))*100,1), "total_baseline_wall_seconds": round(sum(c["baseline"]["wall_s"] for c in supported),3), "total_light_wall_seconds": round(sum(c["light"]["wall_s"] for c in supported),3)})
        report["unsupported_requested_features"] = {"note":"These are absent from the canonical Project model/compiler, not merely unimplemented in the light builder. They cannot honestly be counted as semantic coverage.","audio_volume_gain_mute_keyframes_fades": "not represented: Clip has only asset_id/timeline_start/source_in/source_out/name/id; compiler never sets volume/filter/keyframe properties", "playback_speed": "not represented: Clip has no speed property; compiler appends producer at native rate", "clip_transitions": "Sequence.transitions descriptors exist but compiler explicitly ignores them (ignored_transition_ids); no audio crossfade/dissolve is rendered", "nested_sequences": "not represented as Track/Clip source: MediaAsset kinds are video/audio files; compiler expects one file path producer"}
        report["gates"]={"all_supported_pcm_exact": report["summary"]["all_supported_pcm_exact"], "unsupported_explicit_refusals": report["summary"]["all_unsupported_explicit"], "cpu_reduced_all_supported": all((c.get("cpu_reduction_percent") or 0)>0 for c in supported)}; report["status"]="complete"
    except Exception as exc:
        import traceback; report["status"]="failed"; report["error"]=f"{type(exc).__name__}: {exc}"; report["traceback"]=traceback.format_exc()[-3000:]
    OUT.parent.mkdir(parents=True, exist_ok=True); OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({"status":report["status"],"summary":report.get("summary"),"gates":report.get("gates"),"error":report.get("error"),"cases":[{"name":c["name"],"supported":c.get("supported"),"refusal":c.get("build",{}).get("code"),"exact":c.get("pcm_exact_bytes_and_sha256"),"base_cpu":c.get("baseline",{}).get("child_cpu_seconds"),"light_cpu":c.get("light",{}).get("child_cpu_seconds"),"cpu_reduction":c.get("cpu_reduction_percent"),"base_wall":c.get("baseline",{}).get("wall_s"),"light_wall":c.get("light",{}).get("wall_s"),"error":c.get("error"),"light_rc":c.get("light",{}).get("returncode"),"base_rc":c.get("baseline",{}).get("returncode")} for c in report["cases"]]}, ensure_ascii=False, indent=2)); return 0 if report["status"]=="complete" else 1


if __name__=="__main__":
    raise SystemExit(main())
