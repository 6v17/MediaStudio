"""Media probing contract and Project asset import.

MediaAsset remains a library reference; no Clip or timeline state is created
by importing. Probe implementations are injected so this module stays pure.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
import os
from pathlib import Path
from typing import Any, Callable, Iterable
from .project import FrameRate, MediaAsset, Project, new_id


def _safe_probe(probe: Callable[[Path], MediaProbe], resolved: Path) -> tuple[str, Any]:
    """One probe call with its error mapping; runs on a pool thread."""
    try:
        return ("ok", probe(resolved))
    except MediaProbeError as exc:
        return ("error", (exc.code, str(exc)))
    except Exception as exc:
        return ("error", ("probe_failed", f"{type(exc).__name__}: {exc}"))


class MediaProbeError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class MediaProbe:
    path: str
    kind: str  # video | audio | image | unknown
    supported: bool
    reason: str | None = None
    duration_seconds: Fraction | None = None
    duration_frames: int | None = None
    frame_rate: FrameRate | None = None
    width: int | None = None
    height: int | None = None
    has_video: bool = False
    has_audio: bool = False
    video_codec: str | None = None
    audio_codec: str | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None
    variable_frame_rate: bool = False
    # Degrees the picture has to be turned to stand upright (0, 90, 180 or 270).
    # ``width`` and ``height`` are already the turned size.
    rotation: int = 0
    format_name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path, "kind": self.kind, "supported": self.supported, "reason": self.reason,
            "duration_seconds": float(self.duration_seconds) if self.duration_seconds is not None else None,
            "duration_frames": self.duration_frames,
            "frame_rate": self.frame_rate.to_dict() if self.frame_rate else None,
            "width": self.width, "height": self.height, "has_video": self.has_video, "has_audio": self.has_audio,
            "video_codec": self.video_codec, "audio_codec": self.audio_codec,
            "audio_sample_rate": self.audio_sample_rate, "audio_channels": self.audio_channels,
            "variable_frame_rate": self.variable_frame_rate, "rotation": self.rotation, "format_name": self.format_name,
        }


@dataclass(frozen=True)
class ImportItem:
    source_path: str
    status: str  # imported | duplicate | rejected
    code: str | None = None
    message: str | None = None
    asset_id: str | None = None
    probe: MediaProbe | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("imported", "duplicate")

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path, "status": self.status, "ok": self.ok, "code": self.code,
            "message": self.message, "asset_id": self.asset_id, "probe": self.probe.to_dict() if self.probe else None,
        }


@dataclass(frozen=True)
class MediaImportReport:
    project: Project
    items: tuple[ImportItem, ...]

    @property
    def imported(self) -> tuple[ImportItem, ...]:
        return tuple(item for item in self.items if item.status == "imported")

    @property
    def rejected(self) -> tuple[ImportItem, ...]:
        return tuple(item for item in self.items if item.status == "rejected")

    @property
    def duplicates(self) -> tuple[ImportItem, ...]:
        return tuple(item for item in self.items if item.status == "duplicate")


def _resolved_key(path: Path, base_dir: str | Path | None) -> str:
    if not path.is_absolute():
        path = (Path(base_dir) if base_dir is not None else Path.cwd()) / path
    return os.path.normcase(str(path.resolve()))


def import_media(
    project: Project,
    paths: Iterable[str | os.PathLike[str]],
    probe: Callable[[Path], MediaProbe],
    *,
    base_dir: str | Path | None = None,
    id_factory: Callable[[], str] | None = None,
    image_duration_frames: int | None = None,
) -> MediaImportReport:
    """Probe files and add supported MediaAssets to a copy of the Project.

    Missing/unsupported files are reported individually and do not abort valid
    siblings. No clips, tracks, playhead or selection are created.  Still images
    get ``image_duration_frames`` on the project grid (default: five seconds);
    a still has no length of its own, so the import assigns one.
    """
    project.validate()
    next_project = deepcopy(project)
    known: dict[str, str] = {_resolved_key(Path(asset.path), base_dir): asset.id for asset in next_project.media_assets}
    make_id = id_factory or (lambda: new_id("asset"))
    default_still = (
        image_duration_frames
        if image_duration_frames is not None
        else frames_on_grid(5, next_project.settings.frame_rate)
    )
    if not isinstance(default_still, int) or isinstance(default_still, bool) or default_still <= 0:
        raise ValueError(f"image_duration_frames must be a positive integer (got {default_still!r})")

    # Plan first (cheap filesystem checks, in order), then probe the survivors in
    # parallel: probing is subprocess- and MLT-bound, and the opens do not depend
    # on each other.  Results are applied strictly in input order, so ids and the
    # duplicate handling stay exactly as they were when probing was sequential.
    plan: list[tuple[str, Any]] = []
    pending: list[Path] = []
    for supplied in paths:
        raw = Path(supplied).expanduser()
        resolved = raw.resolve() if raw.is_absolute() else ((Path(base_dir) if base_dir is not None else Path.cwd()) / raw).resolve()
        if not resolved.is_file():
            plan.append(("item", ImportItem(str(resolved), "rejected", "missing_file", "file does not exist or is not a regular file")))
            continue
        key = os.path.normcase(str(resolved))
        if key in known:
            plan.append(("item", ImportItem(str(resolved), "duplicate", "duplicate_path", "file is already in the project media library", known[key])))
            continue
        plan.append(("probe", resolved))
        pending.append(resolved)
    probed: dict[str, tuple[str, Any]] = {}
    if pending:
        workers = min(8, len(pending))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {os.path.normcase(str(resolved)): pool.submit(_safe_probe, probe, resolved) for resolved in pending}
            for key, future in futures.items():
                probed[key] = future.result()

    items: list[ImportItem] = []
    for kind, payload in plan:
        if kind == "item":
            items.append(payload)
            continue
        resolved = payload
        key = os.path.normcase(str(resolved))
        if key in known:  # an earlier path in this same batch may have imported it
            items.append(ImportItem(str(resolved), "duplicate", "duplicate_path", "file is already in the project media library", known[key]))
            continue
        outcome, result = probed[key]
        if outcome == "error":
            code, message = result
            items.append(ImportItem(str(resolved), "rejected", code, message))
            continue
        if not result.supported:
            code = "unsupported_vfr" if result.variable_frame_rate else f"unsupported_{result.kind}"
            items.append(ImportItem(str(resolved), "rejected", code, result.reason or "media type is not supported by a MediaAsset", probe=result))
            continue
        if result.kind == "audio":
            if result.duration_seconds is None or result.duration_seconds <= 0:
                items.append(ImportItem(str(resolved), "rejected", "invalid_probe", "audio probe has no usable duration", probe=result))
                continue
            rate = next_project.settings.frame_rate
            duration_frames = int((result.duration_seconds * Fraction(rate.num, rate.den)) + Fraction(1, 2))
            if duration_frames <= 0:
                items.append(ImportItem(str(resolved), "rejected", "invalid_probe", "audio is shorter than one project frame", probe=result))
                continue
            asset = MediaAsset(
                id=make_id(), name=resolved.stem or resolved.name, path=str(resolved),
                duration_frames=duration_frames, frame_rate=FrameRate(rate.num, rate.den),
                width=0, height=0, has_audio=True, kind="audio",
            )
        elif result.kind == "image":
            if result.width is None or result.height is None or result.width <= 0 or result.height <= 0:
                items.append(ImportItem(str(resolved), "rejected", "invalid_probe", "image probe has no usable dimensions", probe=result))
                continue
            rate = next_project.settings.frame_rate
            asset = MediaAsset(
                id=make_id(), name=resolved.stem or resolved.name, path=str(resolved),
                duration_frames=default_still, frame_rate=FrameRate(rate.num, rate.den),
                width=result.width, height=result.height, has_audio=False, kind="image",
            )
        else:
            if result.kind != "video" or result.frame_rate is None or result.width is None or result.height is None or result.duration_frames is None or result.duration_frames <= 0:
                items.append(ImportItem(str(resolved), "rejected", "invalid_probe", "probe did not provide complete video metadata", probe=result))
                continue
            asset = MediaAsset(
                id=make_id(), name=resolved.stem or resolved.name, path=str(resolved),
                duration_frames=result.duration_frames, frame_rate=result.frame_rate,
                width=result.width, height=result.height, has_audio=result.has_audio, kind="video",
            )
        next_project.media_assets.append(asset)
        known[key] = asset.id
        items.append(ImportItem(str(resolved), "imported", asset_id=asset.id, probe=result))
    next_project.validate()
    return MediaImportReport(next_project, tuple(items))


def frames_on_grid(duration_seconds: Fraction | float, frame_rate: FrameRate) -> int:
    """A duration in seconds counted on a frame grid, rounded as MLT rounds a file's length."""
    return int(Fraction(duration_seconds) * Fraction(frame_rate.num, frame_rate.den) + Fraction(1, 2))


def asset_on_grid(
    path: str | os.PathLike[str],
    *,
    frame_rate: FrameRate,
    duration_frames: int,
    width: int,
    height: int,
    has_audio: bool = False,
    name: str | None = None,
) -> MediaAsset:
    """Describe a video for a sequence whose frame rate is not the file's own.

    MLT converts the frame rate when it renders, so a 25 fps shot and a 29.97 fps
    shot can sit on one 30 fps sequence.  Such an asset counts its frames on the
    sequence's grid, and so do the ``source_in`` / ``source_out`` of its clips.
    ``duration_frames`` has to be what MLT counts for the file
    (``engines.mlt.media_probe.length_on_grid``), because the compiler refuses an
    asset whose length does not match.  A variable-rate file is accepted as well and
    flagged (``MediaProbe.variable_frame_rate``): MLT places its frames by their
    timestamps, with the picture after a missing frame a frame early, which is why a
    constant-rate copy is still the tidier thing to edit.
    """
    resolved = Path(path).expanduser().resolve()
    return MediaAsset(
        id=new_id("asset"), name=name or resolved.stem or resolved.name, path=str(resolved),
        duration_frames=duration_frames, frame_rate=FrameRate(frame_rate.num, frame_rate.den),
        width=width, height=height, has_audio=has_audio, kind="video",
    )
