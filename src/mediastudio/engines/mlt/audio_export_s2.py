"""Phase 1.8.4-7B-2: independent production builder for S2 video-placeholder audio graphs.

This module builds audio tracks plus real caller-provided H.264 video-only
placeholder clips and the canonical black background. It does not generate,
download or cache placeholders, decode original video clips, export PCM, own a
Consumer/session, or change the canonical compiler/Host playback path.
"""
from __future__ import annotations

from dataclasses import dataclass
import gc
import hashlib
from pathlib import Path
from typing import Any

from mediastudio.core.project import MediaAsset, Project, Sequence, TrackKind
from mediastudio.engines.mlt.audio_export_plan import (
    AudioExportMode,
    AudioExportPlan,
    AudioExportPolicy,
    plan_audio_export,
)
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.engines.mlt.media_probe import MediaProbe, probe_media
from mediastudio.engines.mlt.pcm_ffprobe_contract import FFProbeLaunch
from mediastudio.engines.mlt.runtime import RuntimeLayout, initialize_mlt


class S2AudioGraphError(RuntimeError):
    """S2 graph/placeholder could not be built."""


class S2AudioGraphNotEligible(S2AudioGraphError):
    """The plan mode/reason is not an eligible S2 video-placeholder plan."""

    def __init__(self, plan: AudioExportPlan) -> None:
        self.plan = plan
        super().__init__(f"S2 builder requires eligible s2_video_placeholder plan, got mode={plan.mode.value!r}, reason={plan.reason.value!r}")


class S2PlaceholderRejected(S2AudioGraphError):
    """Caller-provided placeholder is unusable or violates the verified contract."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class S2PlaceholderInfo:
    path: str
    sha256: str
    codec: str
    width: int
    height: int
    frames: int
    fps_num: int
    fps_den: int
    has_audio: bool
    variable_frame_rate: bool
    format_name: str
    mlt_length_frames: int


@dataclass(frozen=True)
class S2AudioGraphInfo:
    graph_kind: str
    project_id: str
    sequence_id: str
    sequence_name: str
    total_frames: int
    audio_sample_rate: int
    fps_num: int
    fps_den: int
    audio_track_ids: tuple[str, ...]
    video_track_ids: tuple[str, ...]
    audio_clip_count: int
    video_placeholder_clip_count: int
    original_video_clip_count_replaced: int
    audio_mix_transition_count: int
    ignored_transition_ids: tuple[str, ...]
    ignored_video_track_ids: tuple[str, ...]
    placeholder: S2PlaceholderInfo
    runtime_version: str
    binding_version: str
    has_video_graph: bool = True
    has_color_background: bool = True
    uses_color_as_placeholder: bool = False


class S2AudioGraph:
    """Opaque S2 native graph; no preview/export/consumer/session methods."""

    def __init__(self, *, mlt: Any, profile: Any, tractor: Any, owned: list[Any], info: S2AudioGraphInfo, plan: AudioExportPlan) -> None:
        self._mlt = mlt; self._profile = profile; self._tractor = tractor; self._owned = owned
        self.info = info; self.plan = plan; self.closed = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._tractor = None
        self._owned.clear()
        self._profile = None
        self._mlt = None
        gc.collect()

    def __enter__(self) -> S2AudioGraph:
        if self.closed:
            raise S2AudioGraphError("cannot enter a closed S2 audio graph")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _resolve_asset_path(asset: MediaAsset, base_dir: str | Path | None) -> Path:
    raw = Path(asset.path).expanduser()
    if not raw.is_absolute():
        raw = (Path(base_dir) if base_dir is not None else Path.cwd()) / raw
    return raw.resolve()


def _validate_placeholder(path: Path, sequence: Sequence, required_frames: int, *,
                          layout: RuntimeLayout | None = None,
                          ffprobe_launch: FFProbeLaunch | None = None) -> tuple[S2PlaceholderInfo, MediaProbe]:
    if not path.is_file():
        raise S2PlaceholderRejected("missing_file", f"placeholder file does not exist: {path}")
    try:
        probe = probe_media(path, layout=layout, ffprobe_launch=ffprobe_launch)
    except Exception as exc:
        raise S2PlaceholderRejected("probe_failed", f"media probe raised {type(exc).__name__}: {exc}") from exc
    if not probe.supported or probe.has_video is not True or probe.kind != "video":
        raise S2PlaceholderRejected("not_video", f"placeholder must be a supported video file; probe kind={probe.kind!r}, supported={probe.supported}, has_video={probe.has_video}")
    if probe.video_codec != "h264":
        raise S2PlaceholderRejected("not_h264", f"placeholder must be real H.264 video, got codec {probe.video_codec!r}")
    if probe.has_audio or probe.audio_codec is not None:
        raise S2PlaceholderRejected("has_audio", f"placeholder must be video-only without an audio stream; has_audio={probe.has_audio}, audio_codec={probe.audio_codec!r}")
    if probe.variable_frame_rate:
        raise S2PlaceholderRejected("variable_frame_rate", "placeholder must be CFR")
    if probe.frame_rate is None or probe.frame_rate != sequence.frame_rate:
        raise S2PlaceholderRejected("fps_mismatch", f"placeholder fps {probe.frame_rate} != sequence fps {sequence.frame_rate}")
    if probe.width is None or probe.height is None or probe.width <= 0 or probe.height <= 0:
        raise S2PlaceholderRejected("invalid_dimensions", f"placeholder dimensions {probe.width}x{probe.height} are invalid")
    if probe.duration_frames is None or probe.duration_frames < required_frames:
        raise S2PlaceholderRejected("too_short", f"placeholder has {probe.duration_frames} frames, needs >= {required_frames} to cover full timeline/source ranges")
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            block = f.read(1024 * 1024)
            if not block:
                break
            h.update(block)
    info = S2PlaceholderInfo(path=str(path), sha256=h.hexdigest(), codec=str(probe.video_codec), width=int(probe.width), height=int(probe.height), frames=int(probe.duration_frames), fps_num=probe.frame_rate.num, fps_den=probe.frame_rate.den, has_audio=bool(probe.has_audio), variable_frame_rate=bool(probe.variable_frame_rate), format_name=str(probe.format_name), mlt_length_frames=0)
    return info, probe


def build_s2_audio_graph(
    project: Project,
    *,
    placeholder_path: str | Path,
    sequence_id: str | None = None,
    base_dir: str | Path | None = None,
    policy: AudioExportPolicy | None = None,
    layout: RuntimeLayout | None = None,
    ffprobe_launch: FFProbeLaunch | None = None,
) -> S2AudioGraph:
    """Build S2 audio graph using a caller-provided, validated H.264 placeholder.

    No media is generated or cached here. Original video clips/assets are never
    opened; only audio-track files and the placeholder are opened as Producers.
    """

    plan = plan_audio_export(project, sequence_id=sequence_id, base_dir=base_dir, check_files=True, policy=policy)
    if plan.mode is not AudioExportMode.S2_VIDEO_PLACEHOLDER:
        raise S2AudioGraphNotEligible(plan)
    assert plan.sequence_id is not None
    sequence: Sequence = project.get_sequence(plan.sequence_id)
    # Each enabled video lane becomes a continuous real H.264 placeholder
    # track over the entire sequence. Original video clip gaps must not leave
    # the color background as the only active video source (which can corrupt PCM).
    required_frames = plan.total_frames or 0
    placeholder_path_resolved = Path(placeholder_path).expanduser().resolve()
    placeholder_info, _probe = _validate_placeholder(
        placeholder_path_resolved, sequence, required_frames,
        ffprobe_launch=ffprobe_launch,
    )
    assets = {asset.id: asset for asset in project.media_assets}
    mlt, _repository = initialize_mlt(layout)
    profile = MltProjectCompiler._make_profile(mlt, sequence)
    owned: list[Any] = []
    tractor: Any = None
    try:
        tractor = mlt.Tractor(profile); owned.append(tractor)
        audio_indices: list[int] = []
        checked_audio_assets: dict[str, int] = {}
        audio_clip_count = 0
        # 1. Enabled audio tracks first, identical canonical producer/trim/gap/hide semantics.
        for track_id in plan.enabled_audio_track_ids:
            track = sequence.get_track(track_id)
            if track.kind is not TrackKind.AUDIO or not track.enabled or not track.clips:
                raise S2AudioGraphError(f"plan track {track_id!r} is not an enabled non-empty audio track")
            playlist = mlt.Playlist(profile); owned.append(playlist); cursor = 0
            for clip in track.clips:
                gap = clip.timeline_start - cursor
                if gap > 0:
                    if playlist.blank(gap - 1) != 0:
                        raise S2AudioGraphError(f"could not add {gap}-frame gap for clip {clip.id!r}")
                    cursor = clip.timeline_start
                asset = assets[clip.asset_id]; path = _resolve_asset_path(asset, base_dir)
                if not path.is_file():
                    raise S2AudioGraphError(f"audio asset {asset.id!r} file is missing: {path}")
                producer = mlt.Producer(profile, str(path)); owned.append(producer)
                if not producer.is_valid():
                    raise S2AudioGraphError(f"MLT cannot open audio asset {asset.id!r}: {path}")
                actual_length = int(producer.get_length())
                if asset.id not in checked_audio_assets:
                    if actual_length != asset.duration_frames:
                        raise S2AudioGraphError(f"audio asset {asset.id!r} metadata mismatch: model duration_frames={asset.duration_frames}, MLT reports {actual_length}")
                    checked_audio_assets[asset.id] = actual_length
                if playlist.append(producer, clip.source_in, clip.source_out - 1) != 0:
                    raise S2AudioGraphError(f"MLT could not append audio clip {clip.id!r}")
                cursor = clip.timeline_end; audio_clip_count += 1
            if playlist.set("hide", 1) != 0:
                raise S2AudioGraphError(f"could not set hide=1 on audio track {track.id!r}")
            index = len(audio_indices)
            if tractor.set_track(playlist, index) != 0:
                raise S2AudioGraphError(f"could not add MLT audio track {index} for {track.id!r}")
            audio_indices.append(index)
        next_index = len(audio_indices)
        # 2. Canonical black video background (not the placeholder); it is safe because real video frames are present above it.
        background = mlt.Producer(profile, "color", "black"); owned.append(background)
        if not background.is_valid():
            raise S2AudioGraphError("MLT black background producer is unavailable")
        background_playlist = mlt.Playlist(profile); owned.append(background_playlist)
        if background_playlist.append(background, 0, sequence.duration_frames - 1) != 0:
            raise S2AudioGraphError("could not append MLT black background")
        if background_playlist.set("hide", 2) != 0:
            raise S2AudioGraphError("could not set hide=2 on MLT background")
        if tractor.set_track(background_playlist, next_index) != 0:
            raise S2AudioGraphError("could not add MLT background track")
        next_index += 1
        # 3. Each enabled video lane becomes one continuous caller-provided
        # REAL H.264 placeholder clip over [0,total_frames-1]. This covers all
        # color-background gaps; original video cuts are not copied into audio graph.
        placeholder_mlt_length: int | None = None
        video_clip_count = 0
        original_video_clip_count = 0
        for track_id in plan.enabled_video_track_ids:
            track = sequence.get_track(track_id)
            if track.kind is not TrackKind.VIDEO or not track.enabled or not track.clips:
                raise S2AudioGraphError(f"plan track {track_id!r} is not an enabled non-empty video track")
            original_video_clip_count += len(track.clips)
            playlist = mlt.Playlist(profile); owned.append(playlist)
            producer = mlt.Producer(profile, str(placeholder_path_resolved)); owned.append(producer)
            if not producer.is_valid():
                raise S2AudioGraphError(f"MLT cannot open caller-provided placeholder {placeholder_path_resolved}")
            actual_length = int(producer.get_length())
            if placeholder_mlt_length is None:
                placeholder_mlt_length = actual_length
                if actual_length < required_frames:
                    raise S2PlaceholderRejected("mlt_too_short", f"MLT reports placeholder length {actual_length} < required {required_frames}")
            elif actual_length != placeholder_mlt_length:
                raise S2AudioGraphError(f"placeholder producer lengths differ: {actual_length} != {placeholder_mlt_length}")
            if playlist.append(producer, 0, sequence.duration_frames - 1) != 0:
                raise S2AudioGraphError(f"MLT could not append continuous placeholder on video lane {track.id!r}")
            video_clip_count += 1
            if playlist.set("hide", 2) != 0:
                raise S2AudioGraphError(f"could not set hide=2 on video placeholder track {track.id!r}")
            if tractor.set_track(playlist, next_index) != 0:
                raise S2AudioGraphError(f"could not add MLT placeholder video track {next_index} for {track.id!r}")
            next_index += 1
        # 4. Native additive mixing exactly like canonical compiler.
        mix_count = 0
        for b_track in audio_indices[1:]:
            mix = mlt.Transition(profile, "mix", "1.0"); owned.append(mix)
            if not mix.is_valid():
                raise S2AudioGraphError("native MLT mix transition is unavailable")
            for key, value in {"always_active": 1, "sum": 1, "accepts_blanks": 1}.items():
                if mix.set(key, value) != 0:
                    raise S2AudioGraphError(f"MLT mix transition rejected property {key}={value!r}")
            tractor.plant_transition(mix, audio_indices[0], b_track); mix_count += 1
        tractor.refresh()
        actual_frames = int(tractor.get_playtime())
        if actual_frames != sequence.duration_frames:
            raise S2AudioGraphError(f"S2 audio tractor playtime {actual_frames} != canonical duration_frames {sequence.duration_frames}")
        placeholder_info = S2PlaceholderInfo(**{**placeholder_info.__dict__, "mlt_length_frames": int(placeholder_mlt_length or 0)})
        info = S2AudioGraphInfo(
            graph_kind="s2_video_placeholder", project_id=project.id, sequence_id=sequence.id, sequence_name=sequence.name,
            total_frames=sequence.duration_frames, audio_sample_rate=sequence.audio_sample_rate,
            fps_num=sequence.frame_rate.num, fps_den=sequence.frame_rate.den,
            audio_track_ids=plan.enabled_audio_track_ids, video_track_ids=plan.enabled_video_track_ids,
            audio_clip_count=audio_clip_count, video_placeholder_clip_count=video_clip_count,
            original_video_clip_count_replaced=original_video_clip_count,
            audio_mix_transition_count=mix_count, ignored_transition_ids=plan.ignored_transition_ids,
            ignored_video_track_ids=plan.ignored_video_track_ids, placeholder=placeholder_info,
            runtime_version=str(mlt.mlt_version_get_string()), binding_version=str(getattr(mlt, "LIBMLT_VERSION", "unknown")),
        )
        return S2AudioGraph(mlt=mlt, profile=profile, tractor=tractor, owned=owned, info=info, plan=plan)
    except Exception as exc:
        tractor = None
        owned.clear()
        gc.collect()
        if isinstance(exc, S2AudioGraphError):
            raise
        raise S2AudioGraphError(f"S2 audio graph build failed: {type(exc).__name__}: {exc}") from exc


__all__ = [
    "S2AudioGraph", "S2AudioGraphError", "S2AudioGraphInfo", "S2AudioGraphNotEligible",
    "S2PlaceholderInfo", "S2PlaceholderRejected", "build_s2_audio_graph",
]
