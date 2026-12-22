"""Phase 1.8.4-7B-1: independent production builder for the S1 audio-only graph.

Only pure-audio S1 plans are built. This module never adds the canonical
compiler's color/video background and never creates a video placeholder. It
does not implement S2, continuous stdout export, a worker session, Host
integration, caching or playback.

All native MLT objects are caller/worker-thread owned. Callers must ``close()``
the graph (or use it as a context manager). The later audio export session
batch owns renderer/consumer lifecycle.
"""
from __future__ import annotations

from dataclasses import dataclass
import gc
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
from mediastudio.engines.mlt.runtime import RuntimeLayout, initialize_mlt


class S1AudioGraphError(RuntimeError):
    """S1 graph could not be built from an eligible plan."""


class S1AudioGraphNotEligible(S1AudioGraphError):
    """The plan mode/reason is not an eligible S1 audio-only plan."""

    def __init__(self, plan: AudioExportPlan) -> None:
        self.plan = plan
        super().__init__(f"S1 builder requires eligible s1_audio_only plan, got mode={plan.mode.value!r}, reason={plan.reason.value!r}")


@dataclass(frozen=True)
class S1AudioGraphInfo:
    graph_kind: str
    project_id: str
    sequence_id: str
    sequence_name: str
    total_frames: int
    audio_sample_rate: int
    fps_num: int
    fps_den: int
    audio_track_ids: tuple[str, ...]
    clip_count: int
    audio_mix_transition_count: int
    ignored_transition_ids: tuple[str, ...]
    runtime_version: str
    binding_version: str
    has_video_graph: bool = False
    has_color_background: bool = False


class S1AudioGraph:
    """Opaque native S1 graph; no preview/video/export-session methods."""

    def __init__(
        self,
        *, mlt: Any, profile: Any, tractor: Any, owned: list[Any], info: S1AudioGraphInfo, plan: AudioExportPlan,
    ) -> None:
        self._mlt = mlt
        self._profile = profile
        self._tractor = tractor
        self._owned = owned
        self.info = info
        self.plan = plan
        self.closed = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        # Native MLT objects are released in reverse dependency order by the
        # existing compiler's same ownership discipline.
        self._tractor = None
        self._owned.clear()
        self._profile = None
        self._mlt = None
        gc.collect()

    def __enter__(self) -> S1AudioGraph:
        if self.closed:
            raise S1AudioGraphError("cannot enter a closed S1 audio graph")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _resolve_asset_path(asset: MediaAsset, base_dir: str | Path | None) -> Path:
    raw = Path(asset.path).expanduser()
    if not raw.is_absolute():
        raw = (Path(base_dir) if base_dir is not None else Path.cwd()) / raw
    return raw.resolve()


def build_s1_audio_graph(
    project: Project,
    *,
    sequence_id: str | None = None,
    base_dir: str | Path | None = None,
    policy: AudioExportPolicy | None = None,
    layout: RuntimeLayout | None = None,
) -> S1AudioGraph:
    """Build the independent audio-only S1 graph for a structurally eligible Project.

    The function re-runs the structural planner with file checks, then mirrors
    the canonical compiler's enabled-audio track order, clip gap/trim append
    and native additive ``mix`` transitions only. It adds **no** color
    background, video track or placeholder.
    """

    plan = plan_audio_export(project, sequence_id=sequence_id, base_dir=base_dir, check_files=True, policy=policy)
    if plan.mode is not AudioExportMode.S1_AUDIO_ONLY:
        raise S1AudioGraphNotEligible(plan)
    assert plan.sequence_id is not None
    sequence: Sequence = project.get_sequence(plan.sequence_id)
    assets = {asset.id: asset for asset in project.media_assets}
    mlt, _repository = initialize_mlt(layout)
    profile = MltProjectCompiler._make_profile(mlt, sequence)
    owned: list[Any] = []
    tractor: Any = None
    try:
        tractor = mlt.Tractor(profile)
        owned.append(tractor)
        audio_indices: list[int] = []
        checked_assets: dict[str, int] = {}
        clip_count = 0
        for track_id in plan.enabled_audio_track_ids:
            track = sequence.get_track(track_id)
            if track.kind is not TrackKind.AUDIO or not track.enabled or not track.clips:
                raise S1AudioGraphError(f"plan track {track_id!r} is not an enabled non-empty audio track")
            playlist = mlt.Playlist(profile)
            owned.append(playlist)
            cursor = 0
            for clip in track.clips:
                gap = clip.timeline_start - cursor
                if gap > 0:
                    if playlist.blank(gap - 1) != 0:
                        raise S1AudioGraphError(f"could not add {gap}-frame gap for clip {clip.id!r}")
                    cursor = clip.timeline_start
                asset = assets[clip.asset_id]
                path = _resolve_asset_path(asset, base_dir)
                if not path.is_file():
                    raise S1AudioGraphError(f"audio asset {asset.id!r} file is missing: {path}")
                producer = mlt.Producer(profile, str(path))
                owned.append(producer)
                if not producer.is_valid():
                    raise S1AudioGraphError(f"MLT cannot open audio asset {asset.id!r}: {path}")
                actual_length = int(producer.get_length())
                if asset.id not in checked_assets:
                    if actual_length != asset.duration_frames:
                        raise S1AudioGraphError(f"audio asset {asset.id!r} metadata mismatch: model duration_frames={asset.duration_frames}, MLT reports {actual_length}")
                    checked_assets[asset.id] = actual_length
                if playlist.append(producer, clip.source_in, clip.source_out - 1) != 0:
                    raise S1AudioGraphError(f"MLT could not append clip {clip.id!r}")
                cursor = clip.timeline_end
                clip_count += 1
            if playlist.set("hide", 1) != 0:  # same audio-only hide semantics as canonical compiler
                raise S1AudioGraphError(f"could not set hide=1 on audio track {track.id!r}")
            index = len(audio_indices)
            if tractor.set_track(playlist, index) != 0:
                raise S1AudioGraphError(f"could not add MLT audio track {index} for {track.id!r}")
            audio_indices.append(index)
        # Native additive mixing for every extra enabled audio track; no video/background track exists.
        mix_count = 0
        for b_track in audio_indices[1:]:
            mix = mlt.Transition(profile, "mix", "1.0")
            owned.append(mix)
            if not mix.is_valid():
                raise S1AudioGraphError("native MLT mix transition is unavailable")
            for key, value in {"always_active": 1, "sum": 1, "accepts_blanks": 1}.items():
                if mix.set(key, value) != 0:
                    raise S1AudioGraphError(f"MLT mix transition rejected property {key}={value!r}")
            tractor.plant_transition(mix, audio_indices[0], b_track)
            mix_count += 1
        tractor.refresh()
        actual_frames = int(tractor.get_playtime())
        if actual_frames != sequence.duration_frames:
            raise S1AudioGraphError(f"S1 audio tractor playtime {actual_frames} != canonical duration_frames {sequence.duration_frames}")
        info = S1AudioGraphInfo(
            graph_kind="s1_audio_only", project_id=project.id, sequence_id=sequence.id, sequence_name=sequence.name,
            total_frames=sequence.duration_frames, audio_sample_rate=sequence.audio_sample_rate,
            fps_num=sequence.frame_rate.num, fps_den=sequence.frame_rate.den,
            audio_track_ids=plan.enabled_audio_track_ids, clip_count=clip_count,
            audio_mix_transition_count=mix_count, ignored_transition_ids=plan.ignored_transition_ids,
            runtime_version=str(mlt.mlt_version_get_string()), binding_version=str(getattr(mlt, "LIBMLT_VERSION", "unknown")),
        )
        return S1AudioGraph(mlt=mlt, profile=profile, tractor=tractor, owned=owned, info=info, plan=plan)
    except Exception as exc:
        # Native ownership is released on every failed build; never leak partial graph.
        tractor = None
        owned.clear()
        gc.collect()
        if isinstance(exc, S1AudioGraphError):
            raise
        raise S1AudioGraphError(f"S1 audio graph build failed: {type(exc).__name__}: {exc}") from exc


__all__ = [
    "S1AudioGraph",
    "S1AudioGraphError",
    "S1AudioGraphInfo",
    "S1AudioGraphNotEligible",
    "build_s1_audio_graph",
]
