#!/usr/bin/env python3
"""Independent Phase 1.8.4-4 diagnostic light audio graph builder.

This module is NOT imported by production code. It clones the canonical Project
in memory, keeps every audio track/clip/asset and the canonical compiler's mix
semantics intact, and substitutes only enabled video-track clips with a tiny
video-only black placeholder of the same frame grid/source ranges. Then it
uses the unchanged MltProjectCompiler.

It deliberately refuses a sequence with no enabled non-empty real video track:
the installed MLT raw-audio path produced invalid/uninitialized PCM in that
case, so silently emitting audio there would be unsafe.
"""
from __future__ import annotations
from dataclasses import fields, replace
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
from mediastudio.core.project import Clip, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind, Transition
from mediastudio.engines.mlt.compiler import MltProjectCompiler, MltProjectSession, ProjectCompileError
from mediastudio.engines.mlt.media_probe import probe_media


class LightAudioGraphUnsupported(ProjectCompileError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def _placeholder(sequence, frames: int, directory: Path) -> MediaAsset:
    directory.mkdir(parents=True, exist_ok=True)
    fps = sequence.frame_rate; name = f"black32_{fps.num}x{fps.den}_{frames}f.mp4"; path = directory / name
    if not path.is_file():
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            raise LightAudioGraphUnsupported("placeholder_encoder_unavailable", "ffmpeg is required to generate the diagnostic black placeholder")
        cmd = [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s=32x32:r={fps.num}/{fps.den}", "-frames:v", str(frames), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)]
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode != 0:
            path.unlink(missing_ok=True)
            raise LightAudioGraphUnsupported("placeholder_generation_failed", result.stderr.decode("utf-8", "replace")[-500:])
    probed = probe_media(path)
    if not probed.supported or probed.kind != "video" or probed.has_audio or probed.has_video is not True:
        raise LightAudioGraphUnsupported("placeholder_invalid", f"probe returned kind={probed.kind} video={probed.has_video} audio={probed.has_audio}")
    if probed.frame_rate != fps:
        raise LightAudioGraphUnsupported("placeholder_fps_mismatch", f"requested {fps}, probe reported {probed.frame_rate}")
    if probed.duration_frames < frames:
        raise LightAudioGraphUnsupported("placeholder_too_short", f"needed {frames} frames, probe reported {probed.duration_frames}")
    return MediaAsset(id="", name="diagnostic lightweight video placeholder", path=str(path.resolve()), duration_frames=probed.duration_frames, frame_rate=probed.frame_rate, width=probed.width, height=probed.height, has_audio=False, kind="video")


def build_light_audio_project(project: Project, *, sequence_id: str | None = None, base_dir: str | Path | None = None, placeholder_dir: str | Path | None = None) -> tuple[Project, dict]:
    """Return a transformed in-memory Project; never mutate the input project."""
    # Fail closed on a future model shape: speed/audio-filter/nesting semantics
    # must be explicitly audited before this diagnostic may claim support.
    audited_shapes = {
        Project: "name settings media_assets sequences active_sequence_id id schema_version",
        ProjectSettings: "width height frame_rate audio_sample_rate",
        Sequence: "name frame_rate width height audio_sample_rate tracks transitions id",
        Track: "kind id name clips enabled locked",
        Clip: "asset_id timeline_start source_in source_out name id",
        MediaAsset: "id name path duration_frames frame_rate width height has_audio kind",
        Transition: "from_clip_id to_clip_id kind duration_frames id",
    }
    for cls, expected in audited_shapes.items():
        actual = " ".join(item.name for item in fields(cls))
        if actual != expected:
            raise LightAudioGraphUnsupported("unsupported_project_model_shape", f"{cls.__name__} fields changed: audited {expected!r}, got {actual!r}; no automatic semantic carry-over is assumed")
    project.validate(check_files=True, base_dir=base_dir)
    compiler = MltProjectCompiler(preview_width=240); sequence = compiler._select_sequence(project, sequence_id)
    enabled_audio = [t for t in sequence.tracks if t.kind is TrackKind.AUDIO and t.enabled and t.clips]
    enabled_video = [t for t in sequence.tracks if t.kind is TrackKind.VIDEO and t.enabled and t.clips]
    if not enabled_audio:
        raise LightAudioGraphUnsupported("no_enabled_nonempty_audio_track", "sequence has no audible PCM to compare; pure video/silent graph has no PCM output")
    if not enabled_video:
        raise LightAudioGraphUnsupported("no_enabled_nonempty_video_track", "installed MLT raw-audio output was invalid/uninitialized without a non-empty video producer in the graph; diagnostic refuses this structure")
    frames = max(clip.source_out for track in enabled_video for clip in track.clips)
    if frames <= 0: raise LightAudioGraphUnsupported("invalid_video_source_range", "video clips have no positive source range")
    directory = Path(placeholder_dir) if placeholder_dir is not None else ROOT / ".cache/phase1844/placeholders"
    # Keep the diagnostic clip at least one output frame-grid second where
    # practical; avoids fragile 1-frame H264 clips while staying tiny.
    generation_frames = max(frames, round(sequence.frame_rate.num / sequence.frame_rate.den))
    base_placeholder = _placeholder(sequence, generation_frames, directory)
    used_ids = {asset.id for asset in project.media_assets}; placeholder_id = f"asset_light_placeholder_{sequence.frame_rate.num}_{sequence.frame_rate.den}_{base_placeholder.duration_frames}"; candidate = placeholder_id; suffix = 1
    while candidate in used_ids:
        candidate = f"{placeholder_id}_{suffix}"; suffix += 1
    placeholder = replace(base_placeholder, id=candidate)
    new_tracks = []; replaced_clips = 0
    for track in sequence.tracks:
        if track.kind is TrackKind.VIDEO and track.enabled and track.clips:
            new_tracks.append(replace(track, clips=[replace(clip, asset_id=placeholder.id) for clip in track.clips])); replaced_clips += len(track.clips)
        else:
            new_tracks.append(track)
    new_sequence = replace(sequence, tracks=new_tracks)
    # The clone is also saved as a standalone diagnostic project. Resolve the
    # original kept audio/video asset paths so it remains valid when written
    # outside the original project directory. The input Project is untouched.
    base = Path(base_dir) if base_dir is not None else Path.cwd()
    normalized_assets = []
    for asset in project.media_assets:
        original = Path(asset.path).expanduser()
        resolved = original if original.is_absolute() else (base / original).resolve()
        normalized_assets.append(replace(asset, path=str(resolved)))
    transformed = replace(project, sequences=[new_sequence if item.id == sequence.id else item for item in project.sequences], media_assets=[*normalized_assets, placeholder])
    # Validate the transformed clone; a future asset/rate mismatch is explicit.
    transformed.validate(check_files=True, base_dir=base_dir)
    metadata = {"original_video_track_ids": [t.id for t in enabled_video], "original_audio_track_ids": [t.id for t in enabled_audio], "video_tracks_replaced": len(enabled_video), "video_clips_replaced": replaced_clips, "audio_clips_preserved": sum(len(t.clips) for t in enabled_audio), "audio_asset_ids_preserved": sorted({c.asset_id for t in enabled_audio for c in t.clips}), "audio_track_order_preserved": [t.id for t in new_tracks if t.kind is TrackKind.AUDIO], "placeholder_asset_id": placeholder.id, "placeholder_file": path_name(placeholder.path), "placeholder_frames": placeholder.duration_frames, "placeholder_fps": str(placeholder.frame_rate), "placeholder_sha256": hashlib.sha256(Path(placeholder.path).read_bytes()).hexdigest(), "original_video_max_source_out": frames, "placeholder_generation_requested_frames": generation_frames, "reserved_transitions_copied_unchanged": len(sequence.transitions)}
    return transformed, metadata


def path_name(path: str) -> str:
    return Path(path).name


def compile_light_audio_graph(project: Project, *, sequence_id: str | None = None, base_dir: str | Path | None = None, placeholder_dir: str | Path | None = None, preview_width: int = 240) -> tuple[MltProjectSession, dict]:
    transformed, metadata = build_light_audio_project(project, sequence_id=sequence_id, base_dir=base_dir, placeholder_dir=placeholder_dir)
    session = MltProjectCompiler(preview_width=preview_width).compile(transformed, sequence_id=sequence_id, base_dir=base_dir)
    return session, metadata
