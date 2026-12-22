#!/usr/bin/env python3
"""Phase 1.8.4-7B-3 verification-only S1/S2 semantic difference matrix.

No production module is modified. S2 video projects are compared byte-for-byte
with the unmodified canonical compiler on the same Project. S1 pure-audio
projects cannot use the unmodified canonical compiler as an oracle (known
Phase 1845 color-background PCM defect): they are compared with an independent
PCM arithmetic/source oracle and with canonical on a test-only rescued clone
that adds a valid real video track to avoid the defect.
"""
from __future__ import annotations

from array import array
import copy
from dataclasses import replace
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt.audio_export_plan import AudioExportMode, AudioExportPolicy, AudioExportReason, plan_audio_export
from mediastudio.engines.mlt.audio_export_s1 import S1AudioGraphError, S1AudioGraphNotEligible, build_s1_audio_graph
from mediastudio.engines.mlt.audio_export_s2 import S2AudioGraphError, S2AudioGraphNotEligible, S2PlaceholderRejected, build_s2_audio_graph
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.engines.mlt.media_probe import probe_media

FFMPEG = shutil.which("ffmpeg")
WORK = ROOT / ".cache" / "phase1847b3"
MEDIA = WORK / "media"
OUTPUTS = WORK / "outputs"
OUT = ROOT / "docs/evidence/phase1847b3_audio_builder_matrix.json"
FPS30 = FrameRate(30, 1)


class MatrixFailure(RuntimeError):
    pass


def _tone(samples: int, *, left: int, right: int, lf: int, rf: int) -> bytes:
    a = array("h")
    for i in range(samples):
        a.append(int(left * math.sin(2 * math.pi * lf * i / 48000)))
        a.append(int(right * math.sin(2 * math.pi * rf * i / 48000)))
    return a.tobytes()


def _write_wav(path: Path, raw: bytes) -> bytes:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(raw)
    return raw


def _raw_file(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (2, 2, 48000), w.getparams()
        return w.readframes(w.getnframes())


def _pcm_summary(raw: bytes) -> dict:
    a = array("h"); a.frombytes(raw)
    return {"bytes": len(raw), "sample_frames": len(raw) // 4, "sha256": hashlib.sha256(raw).hexdigest(), "all_zero": all(v == 0 for v in a), "peak_abs": max((abs(v) for v in a), default=0)}


def _asset_audio(asset_id: str, path: Path, frames: int, fps: FrameRate = FPS30) -> MediaAsset:
    return MediaAsset(id=asset_id, name=asset_id, path=str(path), duration_frames=frames, frame_rate=fps, width=0, height=0, has_audio=True, kind="audio")


def _asset_video(asset_id: str, path: Path, frames: int, *, fps: FrameRate = FPS30, width: int = 32, height: int = 32, has_audio: bool = False, kind: str = "video") -> MediaAsset:
    return MediaAsset(id=asset_id, name=asset_id, path=str(path), duration_frames=frames, frame_rate=fps, width=width, height=height, has_audio=has_audio, kind=kind)


def _clip(asset_id: str, clip_id: str, start: int, source_in: int, source_out: int) -> Clip:
    return Clip(asset_id=asset_id, id=clip_id, timeline_start=start, source_in=source_in, source_out=source_out)


def _track(track_id: str, kind: TrackKind, clips: list[Clip], *, enabled: bool = True) -> Track:
    return Track(id=track_id, name=track_id, kind=kind, clips=clips, enabled=enabled)


def _project(name: str, assets: list[MediaAsset], tracks: list[Track], *, fps: FrameRate = FPS30, sample_rate: int = 48000) -> Project:
    seq = Sequence(id=f"seq_{name}", name=name, frame_rate=fps, width=1280, height=720, audio_sample_rate=sample_rate, tracks=tracks)
    p = Project(id=f"project_{name}", name=name, settings=ProjectSettings(frame_rate=fps, audio_sample_rate=sample_rate), media_assets=assets, sequences=[seq], active_sequence_id=seq.id)
    p.validate(check_files=True)
    return p


def _mix_oracle(total_frames: int, specs: list[tuple[bytes, int, int, int]], samples_per_frame: int = 1600) -> bytes:
    acc = [0] * (total_frames * samples_per_frame * 2)
    for raw, start, source_in, source_out in specs:
        a = array("h"); a.frombytes(raw[source_in * samples_per_frame * 4:source_out * samples_per_frame * 4])
        base = start * samples_per_frame * 2
        for i, v in enumerate(a):
            acc[base + i] += v
    return array("h", (max(-32768, min(32767, v)) for v in acc)).tobytes()


def _ensure_video(path: Path, fps_expr: str, frames: int) -> Path:
    if path.is_file():
        probe = probe_media(path)
        if probe.video_codec == "h264" and not probe.has_audio and probe.duration_frames == frames and probe.frame_rate == _ratio(fps_expr):
            return path
    if FFMPEG is None:
        raise MatrixFailure("ffmpeg unavailable for verification fixtures")
    args = [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s=32x32:r={fps_expr}", "-frames:v", str(frames), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(args, check=True, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return path


def _ratio(text: str) -> FrameRate:
    a, b = text.split("/") if "/" in text else (text, "1")
    return FrameRate(int(a), int(b))


def _absolute(p: Project, base: Path) -> Project:
    assets = []
    for a in p.media_assets:
        raw = Path(a.path).expanduser()
        assets.append(replace(a, path=str(raw if raw.is_absolute() else (base / raw).resolve())))
    return replace(p, media_assets=assets)


def _phase12() -> Project:
    path = ROOT / "samples/phase12/phase12_demo.project.json"
    p = _absolute(Project.load(path, check_files=False), path.parent)
    p.validate(check_files=True)
    return p


def _phase12_trimmed() -> Project:
    p = _phase12(); seq = p.active_sequence; tracks = []
    for t in seq.tracks:
        if t.id == "track_a1":
            t = replace(t, clips=[
                _clip("asset_a1", "clip_a1_trim1", 15, 30, 100),
                _clip("asset_a1", "clip_a1_trim2", 100, 120, 200),
            ])
        elif t.id == "track_a2":
            t = replace(t, clips=[_clip("asset_a2", "clip_a2_trim", 50, 10, 70)])
        tracks.append(t)
    p = replace(p, sequences=[replace(seq, tracks=tracks)]); p.validate(check_files=True); return p


def _phase12_reordered() -> Project:
    p = _phase12(); seq = p.active_sequence; by = {t.id: t for t in seq.tracks}
    p = replace(p, sequences=[replace(seq, tracks=[by[x] for x in ("track_v2", "track_a2", "track_v3", "track_a1", "track_v1")])]); p.validate(check_files=True); return p


def _phase12_disabled_audio() -> Project:
    p = _phase12(); seq = p.active_sequence
    p = replace(p, sequences=[replace(seq, tracks=[replace(t, enabled=False) if t.id == "track_a2" else t for t in seq.tracks])]); p.validate(check_files=True); return p


def _phase12_disabled_empty_video() -> Project:
    p = _phase12(); seq = p.active_sequence; tracks = []
    for t in seq.tracks:
        tracks.append(replace(t, enabled=False) if t.id == "track_v3" else t)
    tracks.append(_track("video_empty_enabled", TrackKind.VIDEO, []))
    tracks.append(_track("video_disabled_extra", TrackKind.VIDEO, [_clip("asset_a1", "clip_disabled_video", 0, 0, 30)], enabled=False))
    p = replace(p, sequences=[replace(seq, tracks=tracks)]); p.validate(check_files=True); return p


def _s1_audio_project(media: dict, name: str) -> tuple[Project, bytes]:
    """Three audio tracks, six clips: trims, leading/internal gap, overlaps, varied clip counts."""
    a, b, c = media["A"], media["B"], media["C"]
    assets = [_asset_audio("audio_a", a["path"], 240), _asset_audio("audio_b", b["path"], 180), _asset_audio("audio_c", c["path"], 150)]
    ta = _track("track_a", TrackKind.AUDIO, [_clip("audio_a", "a1", 0, 10, 50), _clip("audio_a", "a2", 45, 60, 90)])
    tb = _track("track_b", TrackKind.AUDIO, [_clip("audio_b", "b1", 15, 0, 60), _clip("audio_b", "b2", 85, 100, 120)])
    tc = _track("track_c", TrackKind.AUDIO, [_clip("audio_c", "c1", 30, 5, 50), _clip("audio_c", "c2", 80, 80, 120)])
    p = _project(name, assets, [ta, tb, tc])
    specs = [(a["raw"], 0, 10, 50), (a["raw"], 45, 60, 90), (b["raw"], 15, 0, 60), (b["raw"], 85, 100, 120), (c["raw"], 30, 5, 50), (c["raw"], 80, 80, 120)]
    return p, _mix_oracle(120, specs)


def _s1_reordered_project(media: dict) -> Project:
    p, _ = _s1_audio_project(media, "s1_reordered_disabled")
    by = {t.id: t for t in p.sequences[0].tracks}
    # Reorder lanes; then the middle original B lane is disabled.
    tracks = [by["track_c"], replace(by["track_b"], enabled=False), by["track_a"]]
    return _project("s1_reordered_disabled", list(p.media_assets), tracks)


def _s1_tail_project(media: dict) -> tuple[Project, bytes]:
    a, b, silent = media["A"], media["B"], media["SILENT"]
    assets = [_asset_audio("audio_a", a["path"], 240), _asset_audio("audio_b", b["path"], 180), _asset_audio("audio_silent", silent["path"], 300)]
    ta = _track("track_a", TrackKind.AUDIO, [_clip("audio_a", "a1", 0, 10, 50), _clip("audio_a", "a2", 45, 60, 90)])
    tb = _track("track_b", TrackKind.AUDIO, [_clip("audio_b", "b1", 15, 0, 60), _clip("audio_b", "b2", 85, 100, 120)])
    ts = _track("track_silent", TrackKind.AUDIO, [_clip("audio_silent", "cs", 110, 0, 10)])
    p = _project("s1_tail_silence", assets, [ta, tb, ts])
    specs = [(a["raw"], 0, 10, 50), (a["raw"], 45, 60, 90), (b["raw"], 15, 0, 60), (b["raw"], 85, 100, 120)]
    return p, _mix_oracle(120, specs)


def _s1_single_trim(media: dict) -> tuple[Project, bytes]:
    a = media["A"]
    p = _project("s1_single_trim", [_asset_audio("audio_a", a["path"], 240)], [_track("track_a", TrackKind.AUDIO, [_clip("audio_a", "a1", 7, 10, 50)])])
    return p, _mix_oracle(47, [(a["raw"], 7, 10, 50)])


def _add_rescue_video(project: Project, video_path: Path, video_frames: int) -> Project:
    """Verification-only clone: add real video so canonical avoids pure-audio defect.

    The rescued clone is never saved to Project/Source and is only an independent
    canonical reference for the original audio tracks.
    """
    seq = project.active_sequence; assert seq is not None
    p = copy.deepcopy(project)
    fps = seq.frame_rate
    asset = _asset_video("__matrix_rescue_video", video_path, video_frames, fps=fps)
    track = _track("__matrix_rescue_video_track", TrackKind.VIDEO, [_clip(asset.id, "__matrix_rescue_video_clip", 0, 0, seq.duration_frames)])
    p.media_assets.append(asset); p.sequences[0].tracks.append(track); p.validate(check_files=True)
    return p


def _export_graph(graph, path: Path) -> bytes:
    if path.exists():
        path.unlink()
    consumer = graph._mlt.Consumer(graph._profile, "avformat")
    try:
        if not consumer.is_valid():
            raise MatrixFailure("MLT avformat consumer is unavailable")
        for k, v in {"target": str(path), "format": "wav", "acodec": "pcm_s16le", "ar": "48000", "ac": "2", "vn": "1", "real_time": "-1"}.items():
            if consumer.set(k, v) != 0:
                raise MatrixFailure(f"consumer rejected {k}={v}")
        graph._tractor.set_speed(1.0); graph._tractor.seek(0)
        if consumer.connect(graph._tractor) != 0:
            raise MatrixFailure("consumer could not connect to graph")
        rc = int(consumer.run())
        consumer.stop()
        if rc != 0:
            raise MatrixFailure(f"consumer.run returned {rc}")
    finally:
        try:
            consumer.stop()
        except Exception:
            pass
        consumer = None
    return _raw_file(path)


def _close_checks(obj) -> dict:
    return {"closed": bool(obj.closed), "tractor_released": getattr(obj, "_tractor", "missing") is None, "profile_released": getattr(obj, "_profile", "missing") is None, "mlt_released": getattr(obj, "_mlt", "missing") is None, "owned_count": len(getattr(obj, "_owned", []))}


def _canonical(project: Project, output_name: str) -> tuple[bytes, dict]:
    path = OUTPUTS / output_name
    if path.exists():
        path.unlink()
    session = None
    try:
        session = MltProjectCompiler(preview_width=240).compile(project, sequence_id=project.active_sequence_id, base_dir=ROOT)
        session.export_audio_wav(path)
        raw = _raw_file(path)
        return raw, {"kind": "canonical_compiler_same_project", "pcm": _pcm_summary(raw)}
    finally:
        if session is not None:
            session.close()
            checks = _close_checks(session)
            if not all([checks["closed"], checks["tractor_released"], checks["profile_released"], checks["mlt_released"]]):
                raise MatrixFailure(f"canonical native release check failed: {checks}")


def _s1_case(report: dict, case_id: str, description: str, tags: list[str], project: Project, expected: bytes, *, video_path: Path, video_frames: int) -> dict:
    plan = plan_audio_export(project, check_files=True)
    if plan.mode is not AudioExportMode.S1_AUDIO_ONLY:
        raise MatrixFailure(f"{case_id}: expected S1 plan, got {plan.mode}/{plan.reason}")
    graph = None
    try:
        graph = build_s1_audio_graph(project, base_dir=ROOT)
        raw = _export_graph(graph, OUTPUTS / f"{case_id}_s1.wav")
    finally:
        if graph is not None:
            graph.close()
    graph_close = _close_checks(graph)
    if not all([graph_close["closed"], graph_close["tractor_released"], graph_close["profile_released"], graph_close["mlt_released"]]) or graph_close["owned_count"] != 0:
        raise MatrixFailure(f"{case_id}: S1 native release failed {graph_close}")
    rescued = _add_rescue_video(project, video_path, video_frames)
    rescued_plan = plan_audio_export(rescued, check_files=True)
    if rescued_plan.mode is not AudioExportMode.S2_VIDEO_PLACEHOLDER:
        raise MatrixFailure(f"{case_id}: rescued canonical clone unexpectedly {rescued_plan.mode}/{rescued_plan.reason}")
    rescued_raw, canonical_meta = _canonical(rescued, f"{case_id}_canonical_rescued.wav")
    entry = {
        "id": case_id, "family": "S1_independent_oracle_and_rescued_canonical", "description": description, "tags": tags,
        "project": _project_summary(project),
        "s1_pcm": _pcm_summary(raw), "independent_oracle": _pcm_summary(expected), "canonical_rescued_pcm": _pcm_summary(rescued_raw),
        "comparisons": {"s1_eq_independent_oracle": raw == expected, "canonical_rescued_eq_independent_oracle": rescued_raw == expected, "s1_eq_canonical_rescued": raw == rescued_raw},
        "oracle_note": "Canonical is run on a test-only copy adding a real video track solely to avoid the known original pure-audio color-background PCM defect. The original Project is not modified and S1 never sees the rescuer.",
        "native_release": {"s1": graph_close}, "canonical_reference": canonical_meta,
    }
    if not all(entry["comparisons"].values()):
        raise MatrixFailure(f"{case_id}: comparison failed {entry['comparisons']}")
    report["cases"].append(entry); return entry


def _s2_case(report: dict, case_id: str, description: str, tags: list[str], project: Project, placeholder: Path, *, independent_expected: bytes | None = None) -> dict:
    plan = plan_audio_export(project, check_files=True)
    if plan.mode is not AudioExportMode.S2_VIDEO_PLACEHOLDER:
        raise MatrixFailure(f"{case_id}: expected S2 plan, got {plan.mode}/{plan.reason}")
    graph = None
    try:
        graph = build_s2_audio_graph(project, placeholder_path=placeholder, base_dir=ROOT)
        inf = graph.info
        raw = _export_graph(graph, OUTPUTS / f"{case_id}_s2.wav")
    finally:
        if graph is not None:
            graph.close()
    graph_close = _close_checks(graph)
    if not all([graph_close["closed"], graph_close["tractor_released"], graph_close["profile_released"], graph_close["mlt_released"]]) or graph_close["owned_count"] != 0:
        raise MatrixFailure(f"{case_id}: S2 native release failed {graph_close}")
    canonical_raw, canonical_meta = _canonical(project, f"{case_id}_canonical.wav")
    entry = {
        "id": case_id, "family": "S2_direct_same_project_canonical", "description": description, "tags": tags,
        "project": _project_summary(project), "s2_pcm": _pcm_summary(raw), "canonical_pcm": _pcm_summary(canonical_raw),
        "comparisons": {"s2_eq_canonical_same_project": raw == canonical_raw},
        "s2_graph": {"audio_tracks": list(inf.audio_track_ids), "video_tracks": list(inf.video_track_ids), "audio_clip_count": inf.audio_clip_count, "video_placeholder_clip_count": inf.video_placeholder_clip_count, "original_video_clip_count_replaced": inf.original_video_clip_count_replaced, "audio_mix_transition_count": inf.audio_mix_transition_count, "ignored_video_track_ids": list(inf.ignored_video_track_ids), "placeholder": {"codec": inf.placeholder.codec, "has_audio": inf.placeholder.has_audio, "fps_num": inf.placeholder.fps_num, "fps_den": inf.placeholder.fps_den, "frames": inf.placeholder.frames, "mlt_length_frames": inf.placeholder.mlt_length_frames, "sha256": inf.placeholder.sha256}, "uses_color_as_placeholder": inf.uses_color_as_placeholder, "has_color_background": inf.has_color_background},
        "native_release": {"s2": graph_close}, "canonical_reference": canonical_meta,
    }
    if independent_expected is not None:
        entry["independent_audio_oracle"] = _pcm_summary(independent_expected)
        entry["comparisons"]["s2_eq_independent_audio_oracle"] = raw == independent_expected
        entry["comparisons"]["canonical_eq_independent_audio_oracle"] = canonical_raw == independent_expected
    if not all(entry["comparisons"].values()):
        raise MatrixFailure(f"{case_id}: comparison failed {entry['comparisons']}")
    report["cases"].append(entry); return entry


def _project_summary(p: Project) -> dict:
    seq = p.active_sequence
    return {"name": p.name, "sequence_frames": seq.duration_frames, "fps": f"{seq.frame_rate.num}/{seq.frame_rate.den}", "sample_rate": seq.audio_sample_rate, "enabled_audio_tracks": [t.id for t in seq.tracks if t.kind is TrackKind.AUDIO and t.enabled and t.clips], "enabled_video_tracks": [t.id for t in seq.tracks if t.kind is TrackKind.VIDEO and t.enabled and t.clips], "disabled_or_empty_video_tracks": [t.id for t in seq.tracks if t.kind is TrackKind.VIDEO and (not t.enabled or not t.clips)], "audio_clips": sum(len(t.clips) for t in seq.tracks if t.kind is TrackKind.AUDIO and t.enabled), "video_clips": sum(len(t.clips) for t in seq.tracks if t.kind is TrackKind.VIDEO and t.enabled), "tracks_in_project_order": [f"{t.id}:{t.kind.value}:{'enabled' if t.enabled else 'disabled'}:{len(t.clips)}" for t in seq.tracks]}


def _setup_media() -> tuple[dict, dict]:
    if FFMPEG is None:
        raise MatrixFailure("ffmpeg not found")
    MEDIA.mkdir(parents=True, exist_ok=True); OUTPUTS.mkdir(parents=True, exist_ok=True)
    specs = {
        "A": dict(frames=240, left=3000, right=2000, lf=440, rf=660),
        "B": dict(frames=180, left=2500, right=1800, lf=330, rf=550),
        "C": dict(frames=150, left=1500, right=1000, lf=220, rf=775),
        "SILENT": dict(frames=300, left=0, right=0, lf=440, rf=660),
    }
    media = {}
    for name, spec in specs.items():
        frames = spec.pop("frames"); path = MEDIA / f"{name}.wav"
        raw = _tone(frames * 1600, **spec) if frames < 300 else bytes(frames * 1600 * 4)
        _write_wav(path, raw); media[name] = {"path": path, "raw": raw, "frames": frames, "sha256": hashlib.sha256(raw).hexdigest()}
    videos = {"30/1": _ensure_video(MEDIA / "orig30_240.mp4", "30", 240)}
    fps_info = {}
    fps_specs = [("30/1", 30, 1, 30), ("25/1", 25, 1, 30), ("24/1", 24, 1, 30), ("60/1", 60, 1, 60), ("30000/1001", 30000, 1001, 30), ("24000/1001", 24000, 1001, 24), ("27000/1001", 27000, 1001, 27)]
    for label, num, den, frames in fps_specs:
        fps = FrameRate(num, den)
        samples_fraction = frames * den * 48000
        if samples_fraction % num != 0:
            raise MatrixFailure(f"non-integer samples for fps {label}")
        samples = samples_fraction // num
        raw = _tone(samples, left=2600, right=1700, lf=410, rf=690)
        wav = MEDIA / f"rate_{num}x{den}_{frames}f.wav"; _write_wav(wav, raw)
        video = videos[label] if label == "30/1" else _ensure_video(MEDIA / f"orig{num}x{den}_{frames}f.mp4", label, frames)
        probe = probe_media(video)
        if probe.video_codec != "h264" or probe.has_audio or probe.duration_frames != (240 if label == "30/1" else frames) or probe.frame_rate != fps:
            raise MatrixFailure(f"verification video fixture contract failed for {label}: {probe}")
        fps_info[label] = {"label": label, "fps": fps, "frames": frames, "samples": samples, "wav": wav, "raw": raw, "video": video, "video_frames": probe.duration_frames}
    return media, fps_info


def _boundary_cases(media: dict, fps_info: dict) -> list[dict]:
    out = []
    good_s1, expected = _s1_single_trim(media)
    good_s2 = _fps_s2_project(fps_info["30/1"])
    ph = fps_info["30/1"]["video"]
    # Known original canonical pure-audio defect is recorded, never used as oracle.
    try:
        original_canonical, _ = _canonical(good_s1, "boundary_original_pure_audio_canonical.wav")
        original = {"canonical_original_completed": True, "canonical_original_matches_independent_oracle": original_canonical == expected, "canonical_sha256": hashlib.sha256(original_canonical).hexdigest(), "independent_oracle_sha256": hashlib.sha256(expected).hexdigest()}
    except Exception as exc:
        original = {"canonical_original_completed": False, "error": f"{type(exc).__name__}: {exc}"}
    out.append({"id": "original_pure_audio_canonical_not_oracle", "status": "known_defect_recorded", **original, "policy": "S1 primary reference is independent PCM oracle plus canonical on test-only rescued clone; original pure-audio canonical output is never accepted as correctness oracle."})
    # Non-48k default policy refusal for both graph shapes.
    for mode, p in [("S1", good_s1), ("S2", good_s2)]:
        bad = copy.deepcopy(p); seq = bad.active_sequence
        bad = replace(bad, settings=replace(bad.settings, audio_sample_rate=44100), sequences=[replace(seq, audio_sample_rate=44100)])
        plan = plan_audio_export(bad, check_files=True)
        refused = None
        try:
            if mode == "S1": build_s1_audio_graph(bad, base_dir=ROOT)
            else: build_s2_audio_graph(bad, placeholder_path=ph, base_dir=ROOT)
        except Exception as exc:
            refused = {"type": type(exc).__name__, "reason": getattr(getattr(exc, "plan", None), "reason", None).value if getattr(getattr(exc, "plan", None), "reason", None) is not None else None}
        out.append({"id": f"non_48000hz_{mode}", "status": "rejected_default_policy", "plan_mode": plan.mode.value, "plan_reason": plan.reason.value, "builder_refusal": refused, "note": "44.1kHz is implemented in the model/compiler but outside the 7B-3 verified default whitelist; explicit policy override is not certified by this matrix."})
        if plan.reason is not AudioExportReason.UNSUPPORTED_AUDIO_SAMPLE_RATE or refused is None:
            raise MatrixFailure(f"non48k {mode} not explicitly rejected")
    # 4 audio tracks / 4 video tracks outside conservative policy.
    assets = [_asset_audio("audio_a", media["A"]["path"], 240)]
    tracks = [_track(f"audio_{i}", TrackKind.AUDIO, [_clip("audio_a", f"ac{i}", 0, 0, 30)]) for i in range(4)]
    p4a = _project("boundary_four_audio", assets, tracks); plan4a = plan_audio_export(p4a, check_files=True)
    try: build_s1_audio_graph(p4a, base_dir=ROOT); refused = None
    except Exception as exc: refused = type(exc).__name__
    out.append({"id": "four_audio_tracks", "status": "rejected_default_policy", "plan_mode": plan4a.mode.value, "plan_reason": plan4a.reason.value, "builder_refusal": refused})
    if plan4a.reason is not AudioExportReason.UNSUPPORTED_AUDIO_TRACK_COUNT or refused is None: raise MatrixFailure("four audio tracks not rejected")
    base = _fps_s2_project(fps_info["30/1"]); seq = base.active_sequence
    video_asset = next(a for a in base.media_assets if a.kind == "video")
    vtracks = [_track(f"video_{i}", TrackKind.VIDEO, [_clip(video_asset.id, f"vc{i}", 0, 0, 30)]) for i in range(4)]
    p4v = _project("boundary_four_video", list(base.media_assets), vtracks + [t for t in seq.tracks if t.kind is TrackKind.AUDIO])
    plan4v = plan_audio_export(p4v, check_files=True)
    try: build_s2_audio_graph(p4v, placeholder_path=ph, base_dir=ROOT); refused = None
    except Exception as exc: refused = type(exc).__name__
    out.append({"id": "four_video_tracks", "status": "rejected_default_policy", "plan_mode": plan4v.mode.value, "plan_reason": plan4v.reason.value, "builder_refusal": refused})
    if plan4v.reason is not AudioExportReason.UNSUPPORTED_VIDEO_TRACK_COUNT or refused is None: raise MatrixFailure("four video tracks not rejected")
    # Audio-only asset on an enabled video lane: canonical model validation accepts; planner must reject.
    pbad = _project("boundary_audio_asset_on_video_track", [_asset_audio("audio_a", media["A"]["path"], 240)], [_track("bad_video", TrackKind.VIDEO, [_clip("audio_a", "badv", 0, 0, 30)]), _track("audio_good", TrackKind.AUDIO, [_clip("audio_a", "gooda", 0, 0, 30)])])
    planbad = plan_audio_export(pbad, check_files=True)
    try: build_s2_audio_graph(pbad, placeholder_path=ph, base_dir=ROOT); refused = None
    except Exception as exc: refused = type(exc).__name__
    out.append({"id": "audio_only_asset_on_video_track", "status": "rejected_unsupported_structure", "canonical_validation_issues": pbad.issues(), "plan_mode": planbad.mode.value, "plan_reason": planbad.reason.value, "issue_paths": [i.path for i in planbad.eligibility.issues], "builder_refusal": refused})
    if planbad.reason is not AudioExportReason.UNSUPPORTED_VIDEO_TRACK_ASSET or refused is None: raise MatrixFailure("audio-only asset on video track not rejected")
    # Silent = no audible track; neither builder may emit PCM.
    vpath = fps_info["30/1"]["video"]; sil = _project("boundary_silent", [_asset_video("video_only", vpath, 240)], [_track("video_only_track", TrackKind.VIDEO, [_clip("video_only", "vonly", 0, 0, 30)])])
    plans = plan_audio_export(sil, check_files=True)
    refusals = []
    for fn in [lambda: build_s1_audio_graph(sil, base_dir=ROOT), lambda: build_s2_audio_graph(sil, placeholder_path=ph, base_dir=ROOT)]:
        try: fn(); refusals.append(None)
        except Exception as exc: refusals.append(type(exc).__name__)
    out.append({"id": "silent_no_audio", "status": "no_pcm_no_graph", "plan_mode": plans.mode.value, "plan_reason": plans.reason.value, "builder_refusals": refusals})
    if plans.mode is not AudioExportMode.SILENT or any(r is None for r in refusals): raise MatrixFailure("silent not handled")
    # AAC boundary recorded from tracked evidence, not silently promoted to byte-exact support.
    aac_path = ROOT / "docs/evidence/phase1846_boundaries.json"
    a = json.loads(aac_path.read_text(encoding="utf-8"))["AAC_detailed_alignment"]
    out.append({"id": "aac_encoded_m4a_unverified_profile", "status": "not_declared_byte_exact_supported", "source_evidence": "docs/evidence/phase1846_boundaries.json#AAC_detailed_alignment", "s1_eq_s2": a["MLT_S1_S2_equal"], "mlt_sha256": a["S1_sha256"], "system_cli_sha256": a["CLI_sha256"], "differing_sample_frames": a["differing_sample_frames"], "first_mlt_nonzero_sample_frame": a["first_MLT_nonzero_sample_frame"], "post_2048_best_rmse_shift": a["post_2048_best_rmse_shifts_top5"], "note": "Generated AAC M4A S1=S2 but not byte-equal independent CLI; decoder priming/rounding characterized, no tolerance used. Runtime decode_profile_authorized remains mandatory. Real a1_blue AV AAC audio-track sample matched CLI in 1846/7B-1/2, but that is fixture evidence, not all-AAC authorization."})
    return out


def _fps_s1_project(info: dict) -> Project:
    label = info["label"].replace("/", "_")
    return _project(f"s1_fps_{label}", [_asset_audio("audio_rate", info["wav"], info["frames"], fps=info["fps"])], [_track("track_audio", TrackKind.AUDIO, [_clip("audio_rate", "clip_rate", 0, 0, info["frames"])])], fps=info["fps"])


def _fps_s2_project(info: dict) -> Project:
    label = info["label"].replace("/", "_"); fps = info["fps"]; n = info["frames"]
    assets = [_asset_video("video_orig", info["video"], info["video_frames"], fps=fps), _asset_audio("audio_rate", info["wav"], n, fps=fps)]
    tracks = [_track("track_video", TrackKind.VIDEO, [_clip("video_orig", "clip_video", 0, 0, n)]), _track("track_audio", TrackKind.AUDIO, [_clip("audio_rate", "clip_rate", 0, 0, n)])]
    return _project(f"s2_fps_{label}", assets, tracks, fps=fps)


def _lifecycle(media: dict, fps_info: dict, report: dict) -> dict:
    info = fps_info["30/1"]; expected = info["raw"]
    s1 = _fps_s1_project(info); s2 = _fps_s2_project(info); ph = info["video"]
    s1_ok = []; s2_ok = []
    for i in range(5):
        g = build_s1_audio_graph(s1, base_dir=ROOT)
        try: raw = _export_graph(g, OUTPUTS / f"lifecycle_s1_{i}.wav")
        finally: g.close()
        chk = _close_checks(g); s1_ok.append({"iteration": i + 1, "exact": raw == expected, "release": chk})
        if raw != expected or not chk["closed"] or chk["tractor_released"] is not True or chk["owned_count"] != 0: raise MatrixFailure("S1 continuous lifecycle failed")
    for i in range(3):
        g = build_s2_audio_graph(s2, placeholder_path=ph, base_dir=ROOT)
        try: raw = _export_graph(g, OUTPUTS / f"lifecycle_s2_{i}.wav")
        finally: g.close()
        chk = _close_checks(g); can, _ = _canonical(s2, f"lifecycle_s2_canonical_{i}.wav") if i == 0 else (canonical_reference, {})
        if i == 0: canonical_reference = can
        s2_ok.append({"iteration": i + 1, "exact_canonical": raw == canonical_reference, "exact_independent_source": raw == expected, "release": chk})
        if raw != canonical_reference or raw != expected or not chk["closed"] or chk["tractor_released"] is not True or chk["owned_count"] != 0: raise MatrixFailure("S2 continuous lifecycle failed")
    # Native partial failure then recovery: actual WAV has30 frames, model/asset/clip says29.
    bad_s1 = _project("lifecycle_bad_s1", [_asset_audio("bad_audio", info["wav"], 29)], [_track("audio_bad", TrackKind.AUDIO, [_clip("bad_audio", "badclip", 0, 0, 29)])])
    error_s1 = None
    try: build_s1_audio_graph(bad_s1, base_dir=ROOT)
    except Exception as exc: error_s1 = {"type": type(exc).__name__, "is_expected": isinstance(exc, S1AudioGraphError), "message": str(exc)[:240]}
    bad_s2 = _project("lifecycle_bad_s2", [_asset_video("orig_video", ph, 240), _asset_audio("bad_audio", info["wav"], 29)], [_track("video_bad", TrackKind.VIDEO, [_clip("orig_video", "vc", 0, 0, 30)]), _track("audio_bad", TrackKind.AUDIO, [_clip("bad_audio", "badclip", 0, 0, 29)])])
    error_s2 = None
    try: build_s2_audio_graph(bad_s2, placeholder_path=ph, base_dir=ROOT)
    except Exception as exc: error_s2 = {"type": type(exc).__name__, "is_expected": isinstance(exc, S2AudioGraphError), "message": str(exc)[:240]}
    if not error_s1 or not error_s1["is_expected"] or not error_s2 or not error_s2["is_expected"]: raise MatrixFailure(f"failure injection did not reject: {error_s1}, {error_s2}")
    g1 = build_s1_audio_graph(s1, base_dir=ROOT)
    try: recover_s1 = _export_graph(g1, OUTPUTS / "lifecycle_recover_s1.wav")
    finally: g1.close()
    g2 = build_s2_audio_graph(s2, placeholder_path=ph, base_dir=ROOT)
    try: recover_s2 = _export_graph(g2, OUTPUTS / "lifecycle_recover_s2.wav")
    finally: g2.close()
    if recover_s1 != expected or recover_s2 != canonical_reference: raise MatrixFailure("post-failure recovery PCM mismatch")
    return {"s1_consecutive_successful_builds": s1_ok, "s2_consecutive_successful_builds": s2_ok, "failure_injection": {"s1_audio_metadata_mismatch": error_s1, "s2_audio_metadata_mismatch": error_s2}, "recovery_after_failure": {"s1": {"exact_oracle": recover_s1 == expected, "release": _close_checks(g1)}, "s2": {"exact_canonical": recover_s2 == canonical_reference, "release": _close_checks(g2)}}, "output_files_written_by_builders": False}


def main() -> int:
    report = {"schema": "mediastudio.phase1847b3.audio-builder-matrix.v1", "status": "running", "scope": "Verification only. No production files changed by this script; real MLT WAV raw PCM byte comparisons. S2 video projects use unmodified canonical compiler on same Project. S1 pure audio cannot use unmodified canonical (known color-background defect) and uses independent source/arithmetic oracle plus canonical on a test-only rescued clone."}
    try:
        media, fps_info = _setup_media()
        report["support_policy"] = {"sample_rates": [48000], "max_audio_tracks": 3, "max_video_tracks": 3, "pcm_format": "stereo s16le 48000Hz raw WAV payload", "placeholder": "caller-provided real H.264, no audio, CFR exact fps, >= full timeline", "runtime_precondition": "decode_profile_authorized remains required"}
        report["fixtures"] = {"audio": {k: {"frames": v["frames"], "sha256": v["sha256"]} for k, v in media.items()}, "fps": {k: {"fps": str(v["fps"]), "frames": v["frames"], "samples": v["samples"], "audio_sha256": hashlib.sha256(v["raw"]).hexdigest(), "video": v["video"].name, "video_frames": v["video_frames"]} for k, v in fps_info.items()}}
        report["cases"] = []
        # ---- S1 pure audio: independent Oracle + test-only rescued canonical reference.
        s1, expected = _s1_audio_project(media, "s1_three_tracks")
        _s1_case(report, "s1_three_tracks_trim_gap_overlap", "3 audio tracks /6 clips with source trims, leading+internal gaps, staggered overlap, differing clip counts", ["multi-audio", "multi-clip", "trim", "gap", "overlap"], s1, expected, video_path=fps_info["30/1"]["video"], video_frames=240)
        p = _s1_reordered_project(media); a, b, c = media["A"], media["B"], media["C"]
        expected = _mix_oracle(120, [(a["raw"], 0, 10, 50), (a["raw"], 45, 60, 90), (c["raw"], 30, 5, 50), (c["raw"], 80, 80, 120)])
        _s1_case(report, "s1_reordered_disabled_middle", "Project lane order C,B(disabled),A; enabled relative order C+A contribute only; enabled C second clip and disabled B trailing clip both reach120 frames but B is ignored", ["multi-audio", "reordered", "disabled track", "internal gap", "overlap"], p, expected, video_path=fps_info["30/1"]["video"], video_frames=240)
        p, expected = _s1_tail_project(media)
        _s1_case(report, "s1_silent_track_tail", "Two tone audio tracks contribute through frame104; enabled all-zero PCM third lane extends project to120 frames, giving real tail zeros", ["multi-audio", "silent PCM", "tail silence", "multi-clip"], p, expected, video_path=fps_info["30/1"]["video"], video_frames=240)
        p, expected = _s1_single_trim(media)
        _s1_case(report, "s1_single_leading_gap_trim", "Single audio track,7-frame leading gap and source trim10..50", ["single audio", "gap", "trim"], p, expected, video_path=fps_info["30/1"]["video"], video_frames=240)
        av_path = ROOT / "samples/phase12/a1_blue_440.mp4"
        av_asset = _asset_video("av_audio", av_path, 240, width=320, height=180, has_audio=True)
        pav = _project("s1_av_audio_only", [av_asset], [_track("audio_only", TrackKind.AUDIO, [_clip("av_audio", "avclip", 0, 0, 240)])])
        ff = subprocess.run([FFMPEG, "-v", "error", "-i", str(av_path), "-vn", "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=30)
        av_expected = ff.stdout
        _s1_case(report, "s1_av_only_on_audio_track", "AV MP4 with H264+AAC only on an audio track of an audio-only project; S1 retains audio stream, no video track", ["AV audio", "audio-only project", "independent FFmpeg CLI decode oracle"], pav, av_expected, video_path=fps_info["30/1"]["video"], video_frames=240)
        for label, info in fps_info.items():
            _s1_case(report, "s1_fps_" + info["label"].replace("/", "_"), f"S1 pure audio known PCM at {info['label']}, {info['frames']} frames/{info['samples']} samples", ["fps " + info["label"], "single audio", "known source PCM"], _fps_s1_project(info), info["raw"], video_path=info["video"], video_frames=info["video_frames"])
        # ---- S2 video projects: direct same-Project canonical + independent arithmetic where available.
        ph30 = fps_info["30/1"]["video"]
        _s2_case(report, "s2_phase12_real_full", "Real phase12: 3 video lanes incl embedded-audio AV, 2 AV audio tracks with offset", ["phase12", "multi-video", "multi-audio", "AV embedded exclusion"], _phase12(), ph30)
        _s2_case(report, "s2_phase12_trimmed_split_gaps", "Real phase12 with A1 split/trimmed clips and gaps, A2 trimmed/offset, short/overlap/tail", ["phase12", "multi-video", "multi-audio", "multi-clip", "trim", "gap", "overlap"], _phase12_trimmed(), ph30)
        _s2_case(report, "s2_phase12_reordered", "Real phase12 interleaved video/audio project order", ["phase12", "reordered tracks", "multi-video", "multi-audio"], _phase12_reordered(), ph30)
        _s2_case(report, "s2_phase12_disabled_audio", "Real phase12 A2 disabled; only A1 should contribute", ["phase12", "disabled audio", "multi-video"], _phase12_disabled_audio(), ph30)
        _s2_case(report, "s2_phase12_disabled_empty_video", "Real phase12 V3 disabled + enabled empty video lane + disabled extra video lane", ["phase12", "disabled video", "empty video", "multi-video", "multi-audio"], _phase12_disabled_empty_video(), ph30)
        # Synthetic 3 audio +3 video, 6 audio clips and varied video clip counts; interleaved project order.
        s1rich, rich_expected = _s1_audio_project(media, "matrix_rich")
        av1 = _asset_video("av1", ROOT / "samples/phase12/a1_blue_440.mp4", 240, width=320, height=180, has_audio=True)
        av2 = _asset_video("av2", ROOT / "samples/phase12/a2_green_660.mp4", 240, width=320, height=180, has_audio=True)
        pure30 = _asset_video("pure30", ph30, 240)
        by = {t.id: t for t in s1rich.sequences[0].tracks}
        v1 = _track("video_pure", TrackKind.VIDEO, [_clip("pure30", "pv1", 0, 0, 120)])
        v2 = _track("video_av1", TrackKind.VIDEO, [_clip("av1", "avv2", 10, 0, 90)])
        v3 = _track("video_av2", TrackKind.VIDEO, [_clip("av2", "avv3", 25, 0, 60)])
        prich = _project("s2_three_audio_three_video", list(s1rich.media_assets) + [av1, av2, pure30], [v1, by["track_a"], v2, by["track_b"], v3, by["track_c"]])
        _s2_case(report, "s2_three_audio_three_video_trims", "3 audio tracks/6 clips +3 video lanes (pure H264 and two AV with embedded AAC), interleaved lanes, trims/gaps/overlaps", ["multi-audio", "multi-video", "multi-clip", "trim", "gap", "overlap", "AV embedded exclusion"], prich, ph30, independent_expected=rich_expected)
        a, b = media["A"], media["B"]
        pavonly = _project("s2_av_only_on_video", [_asset_audio("audio_a", a["path"], 240), _asset_audio("audio_b", b["path"], 180), av1], [_track("audio_a_track", TrackKind.AUDIO, [_clip("audio_a", "aa", 5, 10, 50)]), _track("video_av_only", TrackKind.VIDEO, [_clip("av1", "vav", 0, 0, 90)]), _track("audio_b_track", TrackKind.AUDIO, [_clip("audio_b", "bb", 20, 0, 40)])])
        pav_expected = _mix_oracle(90, [(a["raw"], 5, 10, 50), (b["raw"], 20, 0, 40)])
        _s2_case(report, "s2_av_only_on_video_track", "Only AV asset (H264+AAC) is on a video lane; audio consists of two independent WAV tracks trim/gap/tail", ["AV only on video", "embedded AAC exclusion", "multi-audio", "trim", "gap", "overlap", "tail silence"], pavonly, ph30, independent_expected=pav_expected)
        for label, info in fps_info.items():
            _s2_case(report, "s2_fps_" + info["label"].replace("/", "_"), f"S2 real H264 placeholder at {info['label']}, {info['frames']} frames/{info['samples']} samples, known PCM", ["fps " + info["label"], "real H264", "known PCM"], _fps_s2_project(info), info["video"], independent_expected=info["raw"])
        boundaries = _boundary_cases(media, fps_info)
        report["boundaries"] = boundaries
        report["lifecycle"] = _lifecycle(media, fps_info, report)
        report["summary"] = {"total_pcm_cases": len(report["cases"]), "s1_cases": sum(c["family"].startswith("S1") for c in report["cases"]), "s2_cases": sum(c["family"].startswith("S2") for c in report["cases"]), "s1_all_oracle_and_rescued_canonical_exact": all(c["comparisons"]["s1_eq_independent_oracle"] and c["comparisons"]["s1_eq_canonical_rescued"] for c in report["cases"] if c["family"].startswith("S1")), "s2_all_canonical_same_project_exact": all(c["comparisons"]["s2_eq_canonical_same_project"] for c in report["cases"] if c["family"].startswith("S2")), "all_comparisons_passed": all(all(c["comparisons"].values()) for c in report["cases"]), "boundaries_recorded": len(boundaries), "verdict": "PASS_declared_7B3_matrix_only"}
        report["status"] = "complete"
    except Exception as exc:
        import traceback
        report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-3000:]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if report["status"] != "complete":
        print(json.dumps({"status": report["status"], "error": report.get("error"), "traceback_tail": report.get("traceback_tail")}, ensure_ascii=False)); return 1
    print(json.dumps(report["summary"], ensure_ascii=False)); return 0


if __name__ == "__main__":
    raise SystemExit(main())
