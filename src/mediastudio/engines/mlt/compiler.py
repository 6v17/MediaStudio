"""Compile the editing Project/Sequence model into an MLT graph.

This is the bridge from ``core.project`` (the JSON source of truth) to MLT.
What it builds:

* video tracks are opaque layers; later video tracks in ``Sequence.tracks``
  are on top.  Missing/disabled layers reveal the next active layer below and
  ultimately a synthetic black background;
* video tracks contribute video only and audio tracks contribute audio only
  (``hide`` bitmask 2 / 1).  This prevents a clip's embedded audio from leaking
  into the mix just because its asset happens to carry an audio stream;
* multiple enabled, non-empty audio tracks are mixed by MLT's native ``mix``
  transition in additive mode (``sum=1``), with the first audio track as the
  mix bus;
* untransformed clips of one asset on one track share one decoder (the playlist
  cuts each entry out of it); a transformed clip opens its own so that its
  affine filter applies to that clip only.  Sharing never crosses a track, so
  one file used as picture on one track and as sound on another keeps two
  decoders that cannot disturb each other's position.  A clip with its own
  volume or fades opens its own decoder for the same reason.  The decoders a
  graph needs are opened side by side before anything is built (``open_threads``),
  then handed over to the compiling thread;
* a clip's ``ClipAudio`` (volume, fade in, fade out; audio tracks only) is
  rendered with MLT's ``avfilter`` wrapper around ffmpeg's ``volume`` and
  ``afade``.  Those filters read the frame's position, so a seek into the
  middle of a fade lands on the right level;
* a Sequence's ``SubtitleOverlay`` burns one SRT or ASS file into the picture
  with ``avfilter.subtitles`` / ``avfilter.ass``, attached to the tractor so
  it sits above every track, in preview and in export alike;
* a non-identity ``ClipTransform`` gets a ``filter affine`` of its own, which
  scales the clip into its rectangle and leaves the rest of the frame
  transparent.  While no clip carries a transform the video tracks simply
  stack; once one does, every video roll gets an always-active identity
  ``transition affine`` that composites it onto the black background frame,
  planted bottom track first so that a higher track's picture lands on top.
  Any number of transformed clips may be on screen at once;
* a ``Transition`` of kind ``dissolve`` renders as a cross-fade between two
  adjacent clips of one track: the track becomes an A/B roll pair and both
  rolls go over the top of the layer below.

Every object is owned by one caller/worker thread, the side-by-side opening
above being the one exception.  No UI code should touch the MLT handles in
:class:`MltProjectSession`; it is intentionally a backend API.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from dataclasses import asdict, dataclass
import gc
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

from ...core.export_settings import VIDEO_CODECS, ExportSettings
from ...core.media_engine import FramePacket
from ...core.project import (
    Clip,
    FrameRate,
    MediaAsset,
    Project,
    Sequence,
    SubtitleOverlay,
    Track,
    TrackKind,
    Transition,
)
from .runtime import RuntimeLayout, initialize_mlt
from .still_cache import StillVideoError, ensure_still_video, still_cache_dir as default_still_cache_dir


class ProjectCompileError(RuntimeError):
    """The project cannot be compiled to a usable MLT graph."""


def _clip_transform_rect_string(transform: Any) -> str:
    return (
        f"{transform.x * 100:.6f}%/{transform.y * 100:.6f}%:"
        f"{transform.width * 100:.6f}%x{transform.height * 100:.6f}%:100.000000%"
    )


def _seconds(frames: int, frame_rate: FrameRate) -> str:
    return f"{frames * frame_rate.den / frame_rate.num:.6f}"


# libass measures font sizes in rows of the subtitle script, and falls back to
# this many when the file does not say.
_SUBTITLE_DEFAULT_ROWS = 288


def _subtitle_rows(path: Path) -> int:
    """Rows of the subtitle script: what ASS files call ``PlayResY``.

    SRT files have no such header and always use the default.  Only the ASCII
    digits matter, so the file is read as Latin-1 whatever its real encoding.
    """
    try:
        text = path.read_bytes().decode("latin-1")
    except OSError:
        return _SUBTITLE_DEFAULT_ROWS
    match = re.search(r"^\s*PlayResY:\s*(\d+)", text, re.MULTILINE)
    return int(match.group(1)) if match else _SUBTITLE_DEFAULT_ROWS


def _subtitle_force_style(overlay: SubtitleOverlay, path: Path) -> str:
    """The ``force_style`` string that applies what the overlay overrides."""
    fields = []
    if overlay.font_family:
        fields.append(f"FontName={overlay.font_family}")
    if overlay.font_size > 0:
        fields.append(f"FontSize={overlay.font_size * _subtitle_rows(path) / 100:.2f}")
    return ",".join(fields)


# How many asset decoders are opened at once while compiling.
_OPEN_THREADS = 8


def _decoder_key(track: Track, clip: Clip) -> tuple[str, str, str]:
    """Name the decoder a clip will use.

    A clip that carries its own filters needs a decoder of its own; plain clips of
    one asset on one track share one.  Clips that come out under the same key share
    a decoder.
    """
    own = not clip.transform.is_identity() if track.kind is TrackKind.VIDEO else not clip.audio.is_default()
    return (clip.id, "", "") if own else ("", track.id, clip.asset_id)


@dataclass(frozen=True)
class _TrackRollPlan:
    """A/B-roll placement for one model track that carries transitions.

    Clips alternate rolls by their order on the track (A, B, A, B, ...).  A clip
    with an incoming transition starts ``duration_frames`` early on its roll, so
    it plays over the outgoing clip's tail; the overlap gets a "luma" transition
    (video) or crossfade fades plus the summing mix (audio).  Every clip is
    placed exactly once, so program duration never changes.
    """

    placements: dict[str, tuple[bool, int]]     # clip_id -> (roll_b, roll_start)
    incoming: dict[str, int]                    # clip_id -> transition duration_frames
    outgoing: dict[str, int]                    # clip_id -> transition duration_frames
    ranges: tuple[tuple[int, int], ...]         # (mlt in, mlt out inclusive) per transition
    transition_ids: tuple[str, ...]             # ids of the transitions this plan renders


def _plan_track_rolls(track: Track, transitions: tuple[Transition, ...]) -> _TrackRollPlan | None:
    clip_ids = {clip.id for clip in track.clips}
    active = [
        t for t in transitions
        if t.duration_frames > 0 and t.from_clip_id in clip_ids and t.to_clip_id in clip_ids
    ]
    if not active:
        return None
    for transition in active:
        if transition.kind != "dissolve":
            raise ProjectCompileError(
                f"transition {transition.id!r} has unsupported kind {transition.kind!r}; only 'dissolve' renders"
            )
    by_id = {clip.id: clip for clip in track.clips}
    placements: dict[str, tuple[bool, int]] = {}
    incoming: dict[str, int] = {}
    outgoing: dict[str, int] = {}
    ranges: list[tuple[int, int]] = []
    for index, clip in enumerate(track.clips):
        duration = incoming.get(clip.id, 0)
        placements[clip.id] = (index % 2 == 1, clip.timeline_start - duration)
    for transition in active:
        source, target = by_id[transition.from_clip_id], by_id[transition.to_clip_id]
        outgoing[source.id] = transition.duration_frames
        incoming[target.id] = transition.duration_frames
        boundary = target.timeline_start
        ranges.append((boundary - transition.duration_frames, boundary - 1))
        placements[target.id] = (placements[target.id][0], source.timeline_end - transition.duration_frames)
    return _TrackRollPlan(
        placements=placements, incoming=incoming, outgoing=outgoing,
        ranges=tuple(ranges), transition_ids=tuple(t.id for t in active),
    )


def _decoder_problem(producer: Any, asset: MediaAsset, path: Path) -> str | None:
    """Why a freshly opened decoder cannot be used, or ``None`` if it can."""
    if not producer.is_valid():
        return f"MLT cannot open asset {asset.id!r}: {path}"
    actual_length = int(producer.get_length())
    if actual_length != asset.duration_frames:
        return (
            f"asset {asset.id!r} metadata mismatch: model duration_frames={asset.duration_frames}, "
            f"MLT reports {actual_length} frames for {path}"
        )
    return None


def _open_decoders(
    mlt: Any,
    profile: Any,
    needs: dict[tuple[str, str, str], tuple[MediaAsset, Path]],
    threads: int,
    cache_dir: Path,
    pool: DecoderPool | None,
    profile_sig: tuple[int, int, int, int],
) -> dict[tuple[str, str, str], Any]:
    """Open every decoder the graph needs, several at a time.

    Opening files is where compiling a long timeline spends its time (measured: about
    6 ms per small clip, 50 ms per long one), and the opens do not depend on each
    other, so they run side by side.  An MLT decoder is not bound to the thread that
    opened it; it only has to be used by one thread at a time, and from here on that
    is the compiling thread.  Image assets open through their cached CFR derivative
    (see :mod:`.still_cache`), so the "file" here is an MP4 like any other.
    Shared (per-track, per-asset) decoders come from the pool when one is given;
    per-clip decoders are reopened every compile because they carry filters.
    """

    def open_one(need: tuple[MediaAsset, Path], poolable: bool, slot: tuple[str, str, str]) -> Any:
        asset, path = need
        if asset.kind == "image":
            # Stills render through a cached video so every frame decodes alike.
            try:
                path = ensure_still_video(asset, cache_dir)
            except StillVideoError as exc:
                raise ProjectCompileError(f"asset {asset.id!r}: {exc}") from exc
        pool_key = slot + (os.path.normcase(str(path)), asset.duration_frames) + profile_sig

        def do_open() -> Any:
            if not path.is_file():
                raise ProjectCompileError(f"asset {asset.id!r} file is missing: {path}")
            producer = mlt.Producer(profile, str(path))
            problem = _decoder_problem(producer, asset, path)
            if problem is not None:
                # Let go of it here: the error keeps this frame alive, and the
                # frame would keep the decoder.
                producer = None
                raise ProjectCompileError(problem)
            return producer

        if pool is not None and poolable:
            return pool.acquire(pool_key, do_open, profile)
        return do_open()

    items = list(needs.items())
    if threads <= 1 or len(items) < 4:
        return {key: open_one(need, key[0] == "", key) for key, need in items}
    results: dict[tuple[str, str, str], Any] = {}
    failure: BaseException | None = None
    with ThreadPoolExecutor(max_workers=min(threads, len(items))) as executor:
        futures = [(key, executor.submit(open_one, need, key[0] == "", key)) for key, need in items]
        for key, future in futures:
            try:
                results[key] = future.result()
            except Exception as exc:
                if failure is None:          # report the first one, in the order asked
                    failure = exc
    if failure is not None:
        # The decoders that did open are not attached to anything yet.  Drop the
        # last references here and now: the error keeps every frame it went
        # through alive, and those frames hold the decoders until somebody drops
        # the error or the garbage collector runs.  Decoders the pool keeps stay
        # open on purpose, for the next compile.
        results.clear()
        futures.clear()
        del future
        raise failure
    return results


class DecoderPool:
    """Plain asset decoders kept open across compiles.

    Only *shared* decoders are pooled: plain clips of one asset on one track,
    opened without filters.  Per-clip decoders carry attached filters (volume,
    fades, affine) and are always reopened.  Every key also carries the graph
    slot (track and asset), the resolved file path, the asset length and the
    sequence profile, so a replaced file, changed metadata, different profile
    or different slot never reuses a stale decoder.

    Thread rule: a decoder is used by one thread at a time, the session's.  The
    pool itself may be asked from several threads at once, because the compiler
    opens decoders side by side; its bookkeeping is locked for that, but a file
    is never opened under the lock.  ``MltProjectEngine`` owns one on its worker
    thread and releases it when the engine closes; files stay open (and locked
    on Windows) until then.  Call ``release_all`` when nothing is compiling.
    """

    def __init__(self) -> None:
        self._decoders: dict[tuple[Any, ...], tuple[Any, Any]] = {}
        self._lock = threading.Lock()
        # Files actually opened through the pool; reuse is visible as a stable
        # count across recompiles.  Also handy for diagnostics.
        self.opens = 0

    def acquire(self, key: tuple[Any, ...], opener: Callable[[], Any], profile: Any) -> Any:
        """Return the pooled decoder for ``key``, opening it on first use.

        Opening a file is the slow part of compiling and the compiler does it
        from several threads at once, so it happens outside the lock.

        The decoder's profile is retained with it: a producer references its
        profile internally, and the session that created the profile may close
        before the pool lets the decoder go.
        """
        with self._lock:
            entry = self._decoders.get(key)
        if entry is None:
            entry = self._keep(key, opener(), profile)
        return entry[0]

    def _keep(self, key: tuple[Any, ...], opened: Any, profile: Any) -> tuple[Any, Any]:
        """Hold ``opened`` for ``key``, unless another thread got there first.

        The loser is dropped on the spot: nothing else refers to it yet.
        """
        with self._lock:
            entry = self._decoders.setdefault(key, (opened, profile))
            if entry[0] is opened:
                self.opens += 1
        return entry

    def __len__(self) -> int:
        return len(self._decoders)

    def release_all(self) -> None:
        with self._lock:
            self._decoders.clear()
        gc.collect()


@dataclass(frozen=True)
class CompiledTrack:
    track_id: str
    name: str
    kind: str
    mlt_track_index: int
    clip_ids: tuple[str, ...]
    # Second MLT track index when the track carries transitions and renders as
    # an A/B roll pair; None for a plain single-playlist track.
    mlt_track_index_b: int | None = None


@dataclass(frozen=True)
class CompiledProjectInfo:
    """Serialisable description of the generated MLT graph (not an MLT object)."""

    project_id: str
    sequence_id: str
    sequence_name: str
    width: int
    height: int
    fps_num: int
    fps_den: int
    total_frames: int
    audio_sample_rate: int
    preview_width: int
    preview_height: int
    runtime_version: str
    binding_version: str
    tracks: tuple[CompiledTrack, ...]
    background_track_index: int
    disabled_or_empty_track_ids: tuple[str, ...]
    audio_mix_transition_count: int
    ignored_transition_ids: tuple[str, ...]
    # Dissolve transitions actually rendered as A/B-roll overlaps.
    rendered_transition_ids: tuple[str, ...] = ()
    # Asset decoders the graph opened. Untransformed clips of one asset on one
    # track share a decoder, so this is usually far smaller than the clip count.
    decoders_opened: int = 0
    # Whether a subtitle file is burned into the picture.
    has_subtitles: bool = False

    @property
    def fps(self) -> float:
        return self.fps_num / self.fps_den

    @property
    def has_audio(self) -> bool:
        return any(track.kind == "audio" for track in self.tracks)

    @property
    def audio_track_count(self) -> int:
        return sum(1 for track in self.tracks if track.kind == "audio")

    @property
    def duration_ms(self) -> int:
        return round(self.total_frames * 1000.0 * self.fps_den / self.fps_num)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class _PreparedTrack:
    source: Track
    mlt_index: int


class MltProjectSession:
    """A compiled, single-thread-owned MLT graph for one Sequence."""

    def __init__(
        self,
        *,
        mlt: Any,
        profile: Any,
        tractor: Any,
        info: CompiledProjectInfo,
        audio_sample_rate: int,
        owned: list[Any],
    ) -> None:
        self._mlt = mlt
        self._profile = profile
        self._tractor = tractor
        self._owned = owned
        self.info = info
        self.audio_sample_rate = audio_sample_rate
        self.closed = False

    def _pulled_frame(self) -> Any:
        """The tractor's next frame, told to scale the way a consumer would.

        A consumer marks every frame with ``consumer.rescale``.  Frames pulled
        straight from the tractor carry none, and MLT's transitions then scale
        with nearest-neighbour, which leaves a downscaled preview jagged.
        """
        frame = self._tractor.get_frame()
        frame.set("consumer.rescale", "bilinear")
        return frame

    def render(
        self,
        position: int,
        width: int | None = None,
        height: int | None = None,
    ) -> FramePacket:
        """Pull one composed video frame (RGBA) at a Sequence frame index."""

        if self.closed:
            raise RuntimeError("MLT project session is closed")
        pos = max(0, min(int(position), self.info.total_frames - 1))
        w = int(width or self.info.preview_width)
        h = int(height or self.info.preview_height)
        if w <= 0 or h <= 0:
            raise ValueError("render width/height must be positive")
        self._tractor.seek(pos)
        frame = self._pulled_frame()
        image = frame.get_image(self._mlt.mlt_image_rgba, w, h)
        expected = w * h * 4
        if image is None or len(image) != expected:
            raise RuntimeError(
                f"MLT returned an invalid RGBA frame: {0 if image is None else len(image)} != {expected} bytes"
            )
        return FramePacket(
            rgba=bytes(image),
            width=w,
            height=h,
            position=pos,
            total_frames=self.info.total_frames,
            fps_num=self.info.fps_num,
            fps_den=self.info.fps_den,
        )

    def samples_for_frame(self, position: int) -> int:
        """How many audio samples one frame carries.

        Frames of a rational frame rate do not all carry the same count, so the
        caller and MLT have to agree on it frame by frame.
        """
        rate = self.audio_sample_rate * self.info.fps_den
        position = int(position)
        return ((position + 1) * rate) // self.info.fps_num - (position * rate) // self.info.fps_num

    def seek(self, position: int) -> None:
        """Rewind the stream so that the next ``read_next`` returns this frame."""
        if self.closed:
            raise RuntimeError("MLT project session is closed")
        # A tractor that ran to its last frame stops itself (speed 0) and would
        # hand out that frame forever.
        self._tractor.set_speed(1.0)
        self._tractor.seek(max(0, min(int(position), self.info.total_frames - 1)))

    def read_next(
        self,
        *,
        width: int | None = None,
        height: int | None = None,
        image: bool = True,
        audio: bool = True,
    ) -> FramePacket:
        """Pull the next frame in playback order without seeking.

        Picture and sound come out of one MLT frame, so they are the same instant.
        The caller sets the pace.  After the last frame MLT stands still and keeps
        returning that frame until ``seek`` rewinds the stream.
        """
        if self.closed:
            raise RuntimeError("MLT project session is closed")
        w = int(width or self.info.preview_width)
        h = int(height or self.info.preview_height)
        if w <= 0 or h <= 0:
            raise ValueError("render width/height must be positive")
        frame = self._pulled_frame()
        position = int(frame.get_position())
        rgba = None
        if image:
            data = frame.get_image(self._mlt.mlt_image_rgba, w, h)
            if data is None or len(data) != w * h * 4:
                raise RuntimeError(
                    f"MLT returned an invalid RGBA frame: {0 if data is None else len(data)} != {w * h * 4} bytes"
                )
            rgba = bytes(data)
        pcm = None
        if audio:
            samples = self.samples_for_frame(position)
            data = frame.get_audio(self.audio_sample_rate, 2, samples)
            expected = samples * 2 * 2
            # MLT counts a clip's samples from the clip's own source position and rounds a
            # fractional frame rate to the nearest sample; samples_for_frame counts from the
            # timeline's start and rounds down. At 29.97 fps (1601.6 samples a frame) the two
            # differ by one sample on a clip's first frame, and one sample is all they can
            # differ by. What MLT hands back is the sound of the frame; FramePacket.samples
            # follows it.
            if data is None or len(data) % 4 != 0 or abs(len(data) - expected) > 4:
                raise RuntimeError(
                    f"MLT returned invalid s16 audio for frame {position}: "
                    f"{0 if data is None else len(data)} != {expected} bytes"
                )
            pcm = bytes(data)
        return FramePacket(
            rgba=rgba,
            width=w,
            height=h,
            position=position,
            total_frames=self.info.total_frames,
            fps_num=self.info.fps_num,
            fps_den=self.info.fps_den,
            pcm=pcm,
            sample_rate=self.audio_sample_rate if pcm is not None else 0,
            channels=2 if pcm is not None else 0,
        )

    def _consumer_video_settings(self, settings: ExportSettings | None) -> dict[str, str]:
        """Encoder properties for an export; the picture size is only set when it differs."""
        chosen = settings if settings is not None else ExportSettings()
        properties = {
            "vcodec": chosen.video_codec,
            "pix_fmt": "yuv420p",
            "real_time": "-1",
            "movflags": "+faststart",
        }
        if chosen.video_codec in VIDEO_CODECS:
            # preset/crf are libx264/libx265 private options; hardware encoders
            # take neither (validated in ExportSettings, encoder defaults apply).
            properties.update({"preset": chosen.preset, "crf": str(chosen.crf)})
        width, height = chosen.output_size(self.info.width, self.info.height)
        if (width, height) != (self.info.width, self.info.height):
            properties.update({"width": str(width), "height": str(height)})
        return properties

    def export(
        self,
        output_path: str | os.PathLike[str],
        settings: ExportSettings | None = None,
        *,
        progress: Callable[[int, int], bool | None] | None = None,
    ) -> int:
        """Render the sequence to an MP4 file.

        ``settings`` picks the encoder (H.264 by default), quality, picture size,
        audio bitrate and the half-open frame range to export (the default 0/0
        is the whole sequence); see
        :class:`~mediastudio.core.export_settings.ExportSettings`.  With
        ``progress``, the consumer runs without blocking and the callback is
        called as ``(frames_rendered, total_frames)`` while it advances;
        returning ``False`` cancels the export and raises ``ProjectCompileError``.
        Audio is included only if at least one enabled audio track with clips was
        compiled.  Video-track assets' embedded audio is never exported.
        """

        if self.closed:
            raise RuntimeError("MLT project session is closed")
        out = Path(output_path).expanduser().resolve()
        if out.suffix.lower() != ".mp4":
            raise ProjectCompileError("export supports .mp4 only")
        chosen = settings if settings is not None else ExportSettings()
        total = self.info.total_frames
        start = chosen.start_frame
        end = chosen.end_frame or total
        if start >= end or end > total:
            raise ProjectCompileError(
                f"export range [{start}, {end}) is outside the sequence's {total} frames"
            )
        consumer_settings = self._consumer_video_settings(chosen)
        out.parent.mkdir(parents=True, exist_ok=True)
        partial = out.with_name(f".{out.stem}.{os.getpid()}.partial.mp4")
        consumer = None
        source = None
        try:
            if partial.exists():
                partial.unlink()
            consumer = self._mlt.Consumer(self._profile, "avformat")
            if not consumer.is_valid():
                raise ProjectCompileError("MLT avformat consumer is unavailable")
            consumer_settings.update({"target": str(partial), "format": "mp4"})
            if self.info.has_audio:
                consumer_settings.update(
                    {
                        "acodec": "aac",
                        "ab": f"{chosen.audio_bitrate_kbps}k",
                        "ar": str(self.audio_sample_rate),
                    }
                )
            else:
                consumer_settings["an"] = "1"
            for key, value in consumer_settings.items():
                if consumer.set(key, value) != 0:
                    raise ProjectCompileError(f"MLT consumer rejected property {key}={value!r}")
            # Consumers drive the tractor at its current speed. A preview that
            # reached the out point (or a previous export) can leave speed at 0,
            # in which case avformat would produce an empty container. Restore
            # normal playback speed before rewinding.
            self._tractor.set_speed(1.0)
            if start or end != total:
                # A cut of the tractor: the consumer renders exactly this range
                # and the preview position is untouched.
                source = self._tractor.cut(start, end - 1)
            else:
                source = self._tractor
                self._tractor.seek(0)
            if consumer.connect(source) != 0:
                raise ProjectCompileError("avformat consumer could not connect to compiled tractor")
            if progress is None:
                return_code = int(consumer.run())
            else:
                return_code = self._run_consumer_with_progress(consumer, end - start, progress)
            if return_code != 0:
                raise ProjectCompileError(f"MLT export returned {return_code}")
            if not partial.is_file() or partial.stat().st_size <= 0:
                raise ProjectCompileError("MLT export ended without a non-empty output file")
            os.replace(partial, out)
            return return_code
        except ProjectCompileError:
            raise
        except Exception as exc:
            raise ProjectCompileError(f"MLT export failed: {exc}") from exc
        finally:
            # mlt_consumer_run() returns after the consumer reports stopped, but
            # the native handle can still be torn down by its worker thread.
            # Explicit stop() waits for that teardown before the SWIG wrapper
            # deletes the consumer; otherwise Consumer destruction is
            # intermittently fatal (0xC0000374/0xC0000005) after a successful run.
            if consumer is not None:
                try:
                    consumer.stop()
                except Exception:
                    pass
            consumer = None
            source = None
            try:
                if partial.exists():
                    partial.unlink()
            except OSError:
                pass

    @staticmethod
    def _run_consumer_with_progress(
        consumer: Any, frames: int, progress: Callable[[int, int], bool | None]
    ) -> int:
        """Drive a connected consumer without blocking; report progress, allow cancel.

        Runs on the session's own thread, so the consumer keeps its single-owner
        guarantee.  ``progress`` returning ``False`` stops the consumer and raises.
        """
        consumer.start()
        reported = -1
        while not consumer.is_stopped():
            try:
                position = int(consumer.position())
            except Exception:
                position = reported
            if position != reported:
                reported = position
                try:
                    keep_going = progress(position, frames)
                except Exception:
                    consumer.stop()
                    raise
                if keep_going is False:
                    consumer.stop()
                    raise ProjectCompileError("export cancelled by the caller")
            time.sleep(0.05)
        return 0

    def export_audio_wav(self, output_path: str | os.PathLike[str]) -> int:
        """Render the same compiled audio mix as 16-bit PCM WAV for preview monitoring."""
        if self.closed:
            raise RuntimeError("MLT project session is closed")
        if not self.info.has_audio:
            raise ProjectCompileError("compiled sequence has no enabled audio tracks")
        out = Path(output_path).expanduser().resolve()
        if out.suffix.lower() != ".wav":
            raise ProjectCompileError("preview monitor export supports .wav only")
        out.parent.mkdir(parents=True, exist_ok=True)
        partial = out.with_name(f".{out.stem}.{os.getpid()}.partial.wav")
        consumer = None
        try:
            if partial.exists():
                partial.unlink()
            consumer = self._mlt.Consumer(self._profile, "avformat")
            if not consumer.is_valid():
                raise ProjectCompileError("MLT avformat consumer is unavailable")
            for key, value in {
                "target": str(partial), "format": "wav", "acodec": "pcm_s16le",
                "ar": str(self.audio_sample_rate), "ac": "2", "vn": "1",
                # "vn" only disables the video encoder; "video_off" also stops the
                # consumer from decoding every picture, which is most of the cost.
                "video_off": "1", "real_time": "-1",
            }.items():
                if consumer.set(key, value) != 0:
                    raise ProjectCompileError(f"MLT consumer rejected property {key}={value!r}")
            self._tractor.set_speed(1.0)
            self._tractor.seek(0)
            if consumer.connect(self._tractor) != 0:
                raise ProjectCompileError("avformat consumer could not connect to compiled tractor")
            code = int(consumer.run())
            if code != 0:
                raise ProjectCompileError(f"MLT audio monitor export returned {code}")
            if not partial.is_file() or partial.stat().st_size <= 44:
                raise ProjectCompileError("audio monitor export produced no PCM samples")
            os.replace(partial, out)
            return code
        except ProjectCompileError:
            raise
        except Exception as exc:
            raise ProjectCompileError(f"MLT monitor audio export failed: {exc}") from exc
        finally:
            if consumer is not None:
                try:
                    consumer.stop()
                except Exception:
                    pass
            consumer = None
            try:
                if partial.exists():
                    partial.unlink()
            except OSError:
                pass

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        # MLT closes in reverse dependency order via SWIG destructors.
        self._tractor = None
        self._owned.clear()
        self._profile = None
        self._mlt = None
        gc.collect()


class MltProjectCompiler:
    """Build :class:`MltProjectSession` objects from project JSON."""

    def __init__(
        self,
        *,
        preview_width: int = 960,
        layout: RuntimeLayout | None = None,
        open_threads: int | None = None,
        still_cache_dir: str | Path | None = None,
        decoder_pool: DecoderPool | None = None,
    ) -> None:
        self._preview_width = preview_width
        self._layout = layout
        # How many asset decoders may be opened at once while compiling.
        self._open_threads = _OPEN_THREADS if open_threads is None else max(1, int(open_threads))
        # Where still-image derivatives are cached; None derives it from base_dir.
        self._still_cache_dir = Path(still_cache_dir) if still_cache_dir is not None else None
        # Shared plain decoders kept open across compiles (engine-owned); None
        # opens everything fresh and closes it with the session as before.
        self._decoder_pool = decoder_pool

    def _select_sequence(self, project: Project, sequence_id: str | None) -> Sequence:
        if sequence_id is not None:
            try:
                return project.get_sequence(sequence_id)
            except KeyError as exc:
                raise ProjectCompileError(f"unknown sequence_id {sequence_id!r}") from exc
        if project.active_sequence_id is not None:
            return project.get_sequence(project.active_sequence_id)
        if len(project.sequences) == 1:
            return project.sequences[0]
        if not project.sequences:
            raise ProjectCompileError("project has no sequences")
        raise ProjectCompileError(
            "project has multiple sequences and no active_sequence_id; pass sequence_id explicitly"
        )

    @staticmethod
    def _asset_path(asset: MediaAsset, base_dir: str | Path | None) -> Path:
        raw = Path(asset.path).expanduser()
        if not raw.is_absolute():
            raw = (Path(base_dir) if base_dir is not None else Path.cwd()) / raw
        return raw.resolve()

    def compile(
        self,
        project: Project,
        *,
        sequence_id: str | None = None,
        base_dir: str | Path | None = None,
    ) -> MltProjectSession:
        # Compilation reads asset files; this is stricter than pure data validation.
        project.validate(check_files=True, base_dir=base_dir)
        sequence = self._select_sequence(project, sequence_id)
        total_frames = sequence.duration_frames
        if total_frames <= 0:
            raise ProjectCompileError(
                f"sequence {sequence.id!r} has no clips (duration_frames=0); nothing to compile"
            )
        mlt, _repository = initialize_mlt(self._layout)
        profile = self._make_profile(mlt, sequence)

        enabled_audio = [
            track
            for track in sequence.tracks
            if track.kind is TrackKind.AUDIO and track.enabled and track.clips
        ]
        enabled_video = [
            track
            for track in sequence.tracks
            if track.kind is TrackKind.VIDEO and track.enabled and track.clips
        ]
        skipped = tuple(
            track.id
            for track in sequence.tracks
            if track not in enabled_audio and track not in enabled_video
        )
        has_transform = any(
            not clip.transform.is_identity() for track in enabled_video for clip in track.clips
        )

        # The affine services scale and blend on this many threads.  With two, a
        # 960x540 preview with two small pictures on screen falls short of 24
        # frames a second (measured); with eight it keeps up.
        threads = max(2, min(8, os.cpu_count() or 2))
        owned: list[Any] = []
        tractor = mlt.Tractor(profile)
        owned.append(tractor)
        compiled_tracks: list[CompiledTrack] = []
        mlt_index = 0
        assets_by_id = {asset.id: asset for asset in project.media_assets}

        # Decide which decoders the graph needs, then open them all before anything
        # is built.  A clip that carries its own filters gets a decoder of its own so
        # that the filter attached afterwards applies to this clip only.  Plain clips
        # of one asset on one track share a decoder; the playlist cuts each entry out
        # of it.  Sharing stops at the track: one file on two tracks keeps two
        # decoders, so they never seek each other's position.
        needs: dict[tuple[str, str, str], tuple[MediaAsset, Path]] = {}
        for track in (*enabled_audio, *enabled_video):
            for clip in track.clips:
                key = _decoder_key(track, clip)
                if key not in needs:
                    asset = assets_by_id[clip.asset_id]
                    needs[key] = (asset, self._asset_path(asset, base_dir))
        cache_dir = self._still_cache_dir or default_still_cache_dir(base_dir)
        profile_sig = (sequence.frame_rate.num, sequence.frame_rate.den, sequence.width, sequence.height)
        opened = _open_decoders(mlt, profile, needs, self._open_threads, cache_dir, self._decoder_pool, profile_sig)
        decoders_opened = len(opened)
        owned.extend(opened[key] for key in opened)

        def attach_filter(producer: Any, service: str, properties: dict[str, Any], clip: Clip, what: str) -> None:
            mlt_filter = mlt.Filter(profile, service)
            owned.append(mlt_filter)
            if not mlt_filter.is_valid():
                raise ProjectCompileError(
                    f"MLT filter {service} is unavailable (needed for the {what} of clip {clip.id!r})"
                )
            for key, value in properties.items():
                if mlt_filter.set(key, value) != 0:
                    raise ProjectCompileError(f"MLT filter {service} rejected property {key} for clip {clip.id!r}")
            if producer.attach(mlt_filter) != 0:
                raise ProjectCompileError(f"could not attach {service} to clip {clip.id!r}")

        def attach_clip_audio_filters(producer: Any, clip: Clip, start: int, end: int) -> None:
            audio = clip.audio
            fade_in, fade_out = audio.fade_in_frames, audio.fade_out_frames
            if audio.volume != 1.0:
                attach_filter(producer, "avfilter.volume", {"av.volume": repr(float(audio.volume))}, clip, "volume")
            # The playlist stamps each frame with its position on the track, and that
            # is the time the fade filters count from, so fades are placed in track
            # time.  Each ends where the clip's own ends are.
            if fade_in:
                attach_filter(
                    producer, "avfilter.afade",
                    {"av.type": "in", "av.start_time": _seconds(start, sequence.frame_rate),
                     "av.duration": _seconds(fade_in, sequence.frame_rate)},
                    clip, "fade in",
                )
            if fade_out:
                attach_filter(
                    producer, "avfilter.afade",
                    {
                        "av.type": "out",
                        "av.start_time": _seconds(end - fade_out, sequence.frame_rate),
                        "av.duration": _seconds(fade_out, sequence.frame_rate),
                    },
                    clip, "fade out",
                )

        def attach_transition_fades(producer: Any, clip: Clip, plan: _TrackRollPlan, start: int, end: int) -> None:
            """Crossfade gains for a clip that participates in a dissolve."""
            duration_in = plan.incoming.get(clip.id, 0)
            if duration_in:
                attach_filter(
                    producer, "avfilter.afade",
                    {"av.type": "in", "av.start_time": _seconds(start, sequence.frame_rate),
                     "av.duration": _seconds(duration_in, sequence.frame_rate)},
                    clip, "transition fade in",
                )
            duration_out = plan.outgoing.get(clip.id, 0)
            if duration_out:
                attach_filter(
                    producer, "avfilter.afade",
                    {
                        "av.type": "out",
                        "av.start_time": _seconds(end - duration_out, sequence.frame_rate),
                        "av.duration": _seconds(duration_out, sequence.frame_rate),
                    },
                    clip, "transition fade out",
                )

        def attach_clip_transform_filter(producer: Any, clip: Clip) -> None:
            transform_filter = mlt.Filter(profile, "affine")
            owned.append(transform_filter)
            if not transform_filter.is_valid():
                raise ProjectCompileError(
                    f"MLT clip affine filter is unavailable for clip {clip.id!r} "
                    "(plus/filter_affine.yml is required)")
            for key, value in {
                "transition.rect": _clip_transform_rect_string(clip.transform),
                "transition.distort": 1,
                "transition.fill": 1,
                "transition.threads": threads,
            }.items():
                if transform_filter.set(key, value) != 0:
                    raise ProjectCompileError(
                        f"MLT clip affine filter rejected property {key} for clip {clip.id!r}")
            if producer.attach(transform_filter) != 0:
                raise ProjectCompileError(f"could not attach affine filter to clip {clip.id!r}")

        def build_playlist(track: Track, plan: _TrackRollPlan | None, roll_b: bool) -> Any:
            playlist = mlt.Playlist(profile)
            owned.append(playlist)
            cursor = 0
            for clip in track.clips:
                if plan is not None:
                    clip_roll_b, start = plan.placements[clip.id]
                    if clip_roll_b is not roll_b:
                        continue
                else:
                    start = clip.timeline_start
                gap = start - cursor
                if gap > 0:
                    if playlist.blank(gap - 1) != 0:
                        raise ProjectCompileError(f"could not add {gap}-frame gap for clip {clip.id!r}")
                    cursor = start
                producer = opened[_decoder_key(track, clip)]     # the same decoder for every plain clip of this asset
                end = start + (clip.timeline_end - clip.timeline_start)
                if track.kind is TrackKind.VIDEO:
                    if not clip.transform.is_identity():
                        attach_clip_transform_filter(producer, clip)
                else:
                    if not clip.audio.is_default():
                        attach_clip_audio_filters(producer, clip, start, end)
                    if plan is not None:
                        attach_transition_fades(producer, clip, plan, start, end)
                if playlist.append(producer, clip.source_in, clip.source_out - 1) != 0:
                    raise ProjectCompileError(f"MLT could not append clip {clip.id!r}")
                cursor = end
            return playlist

        def mount_playlist(playlist: Any, hide: int, what: str) -> int:
            nonlocal mlt_index
            if playlist.set("hide", hide) != 0:
                raise ProjectCompileError(f"could not set hide={hide} on {what}")
            if tractor.set_track(playlist, mlt_index) != 0:
                raise ProjectCompileError(f"could not add MLT track {mlt_index} for {what}")
            index = mlt_index
            mlt_index += 1
            return index

        # Dissolve plans per track; tracks without transitions stay single-playlist.
        sequence_transitions = tuple(sequence.transitions)
        plans: dict[str, _TrackRollPlan] = {}
        for track in (*enabled_audio, *enabled_video):
            plan = _plan_track_rolls(track, sequence_transitions)
            if plan is not None:
                plans[track.id] = plan
        rendered_transition_ids = tuple(
            tid for track_plan in plans.values() for tid in track_plan.transition_ids
        )

        def compiled_entry(track: Track, indices: list[int]) -> CompiledTrack:
            return CompiledTrack(
                track_id=track.id,
                name=track.name,
                kind=track.kind.value,
                mlt_track_index=indices[0],
                clip_ids=tuple(clip.id for clip in track.clips),
                mlt_track_index_b=(indices[1] if len(indices) > 1 else None),
            )

        # Audio tracks come first so the first one is MLT's mix base (a_track=0).
        audio_layers: list[list[int]] = []
        for track in enabled_audio:
            plan = plans.get(track.id)
            indices = [mount_playlist(build_playlist(track, plan, False), hide=1, what=track.id)]
            if plan is not None:
                indices.append(mount_playlist(build_playlist(track, plan, True), hide=1, what=f"{track.id} (roll B)"))
            audio_layers.append(indices)
            compiled_tracks.append(compiled_entry(track, indices))

        # Always add a real black video background: MLT otherwise emits a white
        # test card at gaps where no video track is active (or when all video
        # tracks are disabled).
        background = mlt.Producer(profile, "color", "black")
        owned.append(background)
        if not background.is_valid():
            raise ProjectCompileError("MLT color producer could not create the black background")
        background_playlist = mlt.Playlist(profile)
        owned.append(background_playlist)
        if background_playlist.append(background, 0, total_frames - 1) != 0:
            raise ProjectCompileError("could not trim the black background to the sequence duration")
        if background_playlist.set("hide", 2) != 0:
            raise ProjectCompileError("could not configure the black background as video-only")
        background_index = mlt_index
        if tractor.set_track(background_playlist, background_index) != 0:
            raise ProjectCompileError("could not add the MLT black background track")
        mlt_index += 1

        # Track order == bottom-to-top layer order. Higher MLT index wins.
        video_layers: list[list[int]] = []
        for track in enabled_video:
            plan = plans.get(track.id)
            indices = [mount_playlist(build_playlist(track, plan, False), hide=2, what=track.id)]
            if plan is not None:
                indices.append(mount_playlist(build_playlist(track, plan, True), hide=2, what=f"{track.id} (roll B)"))
            video_layers.append(indices)
            compiled_tracks.append(compiled_entry(track, indices))

        # Mix every extra audio playlist into the first one.  Setting a
        # numeric start enables the transition; sum=1 is plain additive mixing.
        # A track split for transitions contributes both of its rolls.
        mix_count = 0
        if audio_layers:
            mix_base = audio_layers[0][0]
            for indices in audio_layers:
                for b_track in indices:
                    if b_track == mix_base:
                        continue
                    mix = mlt.Transition(profile, "mix", "1.0")
                    owned.append(mix)
                    if not mix.is_valid():
                        raise ProjectCompileError("MLT mix transition is unavailable")
                    for key, value in {
                        "always_active": 1,
                        "sum": 1,
                        "accepts_blanks": 1,
                    }.items():
                        if mix.set(key, value) != 0:
                            raise ProjectCompileError(f"MLT mix transition rejected property {key}")
                    tractor.plant_transition(mix, mix_base, b_track)
                    mix_count += 1

        # Video dissolves: a "luma" transition per overlap between the two rolls
        # of a split track.  With no luma map it is a straight crossfade; the
        # implicit higher-track coverage handles every non-overlap frame.
        for track, indices in zip(enabled_video, video_layers):
            plan = plans.get(track.id)
            if plan is None:
                continue
            for start, end in plan.ranges:
                luma = mlt.Transition(profile, "luma")
                owned.append(luma)
                if not luma.is_valid():
                    raise ProjectCompileError("MLT luma transition is unavailable (needed for a dissolve)")
                for key, value in {"always_active": 0, "in": start, "out": end}.items():
                    if luma.set(key, value) != 0:
                        raise ProjectCompileError(f"MLT luma transition rejected property {key}")
                tractor.plant_transition(luma, indices[0], indices[1])

        # Video as layers.  With no transform anywhere the tracks just stack: a
        # higher track's opaque picture covers the lower ones.  Once any clip
        # carries a transform, every video roll is composited onto the black
        # background frame instead: one always-active identity affine
        # transition per roll, planted bottom track first, so a later
        # transition's picture lands on top of the earlier ones'.  MLT leaves a
        # transition idle while its upper frame is a blank, so an empty stretch
        # adds nothing, and it skips a frame a dissolve already took over (the
        # luma transition hid it), so a cross-fade below a transformed clip
        # still shows.
        if has_transform:
            for indices in video_layers:
                for b_track in indices:
                    composite = mlt.Transition(profile, "affine")
                    owned.append(composite)
                    if not composite.is_valid():
                        raise ProjectCompileError("MLT clip affine transition is unavailable")
                    for key, value in {
                        "rect": "0%/0%:100%x100%:100%",
                        "distort": 1,
                        "fill": 1,
                        "always_active": 1,
                        "threads": threads,
                    }.items():
                        if composite.set(key, value) != 0:
                            raise ProjectCompileError(
                                f"MLT clip affine transition rejected property {key}")
                    tractor.plant_transition(composite, background_index, b_track)

        # Subtitles go on the tractor itself, above every track and transition, so
        # preview and export read the same picture.  List order is the draw order:
        # a later overlay burns over an earlier one.
        subtitle_overlays = [overlay for overlay in sequence.subtitles if overlay.enabled]
        has_subtitles = bool(subtitle_overlays)
        for overlay in subtitle_overlays:
            subtitle_path = Path(overlay.path).expanduser()
            if not subtitle_path.is_absolute():
                subtitle_path = (Path(base_dir) if base_dir is not None else Path.cwd()) / subtitle_path
            subtitle_path = subtitle_path.resolve()
            service = "avfilter.ass" if subtitle_path.suffix.lower() == ".ass" else "avfilter.subtitles"
            subtitle_filter = mlt.Filter(profile, service)
            owned.append(subtitle_filter)
            if not subtitle_filter.is_valid():
                raise ProjectCompileError(
                    f"MLT filter {service} is unavailable (needed for the subtitles {overlay.path!r})"
                )
            properties = {"av.filename": str(subtitle_path)}
            force_style = _subtitle_force_style(overlay, subtitle_path)
            if force_style:
                properties["av.force_style"] = force_style
            for key, value in properties.items():
                if subtitle_filter.set(key, value) != 0:
                    raise ProjectCompileError(
                        f"MLT filter {service} rejected property {key} for the subtitles {overlay.path!r}"
                    )
            if tractor.attach(subtitle_filter) != 0:
                raise ProjectCompileError("could not attach the subtitle filter to the composition")

        tractor.refresh()
        actual_frames = int(tractor.get_playtime())
        if actual_frames != total_frames:
            raise ProjectCompileError(
                f"compiled MLT tractor playtime {actual_frames} != sequence duration_frames {total_frames}"
            )

        preview_width = min(sequence.width, self._preview_width)
        preview_width -= preview_width % 2
        preview_height = round(preview_width * sequence.height / sequence.width)
        preview_height -= preview_height % 2
        if preview_width <= 0 or preview_height <= 0:
            raise ProjectCompileError("invalid preview dimensions")
        try:
            runtime_version = str(mlt.mlt_version_get_string())
        except Exception:
            runtime_version = "unknown"
        info = CompiledProjectInfo(
            project_id=project.id,
            sequence_id=sequence.id,
            sequence_name=sequence.name,
            width=sequence.width,
            height=sequence.height,
            fps_num=sequence.frame_rate.num,
            fps_den=sequence.frame_rate.den,
            total_frames=total_frames,
            audio_sample_rate=sequence.audio_sample_rate,
            preview_width=preview_width,
            preview_height=preview_height,
            runtime_version=runtime_version,
            binding_version=str(getattr(mlt, "LIBMLT_VERSION", "unknown")),
            tracks=tuple(compiled_tracks),
            background_track_index=background_index,
            disabled_or_empty_track_ids=skipped,
            audio_mix_transition_count=mix_count,
            ignored_transition_ids=tuple(
                transition.id
                for transition in sequence_transitions
                if transition.id not in set(rendered_transition_ids)
            ),
            rendered_transition_ids=rendered_transition_ids,
            decoders_opened=decoders_opened,
            has_subtitles=has_subtitles,
        )
        return MltProjectSession(
            mlt=mlt,
            profile=profile,
            tractor=tractor,
            info=info,
            audio_sample_rate=sequence.audio_sample_rate,
            owned=owned,
        )

    @staticmethod
    def _make_profile(mlt: Any, sequence: Sequence) -> Any:
        profile = mlt.Profile()
        profile.set_width(sequence.width)
        profile.set_height(sequence.height)
        profile.set_frame_rate(sequence.frame_rate.num, sequence.frame_rate.den)
        profile.set_progressive(1)
        profile.set_sample_aspect(1, 1)
        divisor = math.gcd(sequence.width, sequence.height)
        profile.set_display_aspect(sequence.width // divisor, sequence.height // divisor)
        return profile
