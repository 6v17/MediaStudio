#!/usr/bin/env python3
"""Reproduce Phase 1.2 canonical-project → MLT multi-track evidence.

Runs a real two-tone/two-layer project through ``MltProjectCompiler`` and the
asynchronous ``MltProjectEngine``, writes:
  exports/mediastudio_phase12_multitrack_demo.mp4
  docs/evidence/phase12_contact_sheet.png
  docs/evidence/phase12_report.json

It requires the locked MLT 7.42.0 runtime, ffmpeg/ffprobe on PATH, and the
Phase 1.2 A/V fixtures made by ``scripts/make_phase12_fixtures.py``.
"""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mediastudio.core.media_engine import ExportResult, FramePacket, PlaybackState  # noqa: E402
from mediastudio.core.project import (  # noqa: E402
    Clip,
    FrameRate,
    MediaAsset,
    Project,
    ProjectSettings,
    Sequence,
    Track,
    TrackKind,
)
from mediastudio.engines.mlt.compiler import CompiledProjectInfo, MltProjectCompiler  # noqa: E402
from mediastudio.engines.mlt.project_engine import MltProjectEngine  # noqa: E402

EXPORT = ROOT / "exports" / "mediastudio_phase12_multitrack_demo.mp4"
REPORT = ROOT / "docs" / "evidence" / "phase12_report.json"
SHEET = ROOT / "docs" / "evidence" / "phase12_contact_sheet.png"


def build_project() -> Project:
    fps = FrameRate(30, 1)
    s = ROOT / "samples"
    assets = [
        MediaAsset(id="asset_v1", name="V1 Base", path=str(s / "v1_base.mp4"), duration_frames=240, frame_rate=fps, width=1280, height=720),
        MediaAsset(id="asset_a1", name="Blue 440", path=str(s / "phase12" / "a1_blue_440.mp4"), duration_frames=240, frame_rate=fps, width=320, height=180, has_audio=True),
        MediaAsset(id="asset_a2", name="Green 660", path=str(s / "phase12" / "a2_green_660.mp4"), duration_frames=240, frame_rate=fps, width=320, height=180, has_audio=True),
    ]
    sequence = Sequence(
        id="seq_phase12_demo", name="Three video layers + two audio tracks", frame_rate=fps,
        width=1280, height=720, audio_sample_rate=48_000,
        tracks=[
            Track(id="track_v1", name="V1", kind=TrackKind.VIDEO, clips=[Clip(id="clip_v1", asset_id="asset_v1", timeline_start=0, source_in=0, source_out=240)]),
            Track(id="track_v2", name="V2", kind=TrackKind.VIDEO, clips=[Clip(id="clip_v2", asset_id="asset_a1", timeline_start=30, source_in=0, source_out=120)]),
            Track(id="track_v3", name="V3", kind=TrackKind.VIDEO, clips=[Clip(id="clip_v3", asset_id="asset_a2", timeline_start=60, source_in=0, source_out=60)]),
            Track(id="track_a1", name="A1", kind=TrackKind.AUDIO, clips=[Clip(id="clip_a1", asset_id="asset_a1", timeline_start=0, source_in=0, source_out=240)]),
            Track(id="track_a2", name="A2", kind=TrackKind.AUDIO, clips=[Clip(id="clip_a2", asset_id="asset_a2", timeline_start=30, source_in=0, source_out=120)]),
        ],
    )
    return Project(
        id="project_phase12_demo", name="Phase 1.2 — canonical multi-track demo",
        settings=ProjectSettings(width=1280, height=720, frame_rate=fps, audio_sample_rate=48_000),
        media_assets=assets, sequences=[sequence], active_sequence_id="seq_phase12_demo",
    )


CHECKS: list[dict] = []


def check(name: str, condition: bool, detail: object = "") -> None:
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    CHECKS.append({"name": name, "ok": True})
    print(f"[PASS] {name}")


def rgb_center(packet: FramePacket) -> list[float]:
    image = np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4)
    h, w = image.shape[:2]
    region = image[int(h * 0.35) : int(h * 0.65), int(w * 0.40) : int(w * 0.60), :3]
    return [round(float(v), 2) for v in region.mean(axis=(0, 1))]


def classify_color(packet: FramePacket) -> str:
    r, g, b = rgb_center(packet)
    if r == 0 and g == 0 and b == 0:
        return "black"
    if b > 200 and 80 < g < 140 and r < 70:
        return "blue"
    if g > 140 and r < 90 and b < 120:
        return "green"
    if 0 < r < 40 and 30 < g < 105 and 60 < b < 140:
        return "v1_base"
    return "unknown"


def ffprobe(path: Path) -> dict:
    raw = subprocess.run(
        [
            "ffprobe", "-v", "error", "-count_frames", "-show_entries",
            "stream=index,codec_name,codec_type,width,height,r_frame_rate,nb_read_frames,sample_rate,channels,duration:format=duration,size",
            "-of", "json", str(path),
        ],
        capture_output=True, check=True,
    ).stdout
    return json.loads(raw.decode("utf-8"))


def decode_audio(path: Path) -> np.ndarray:
    raw = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "2",
            "-ar", "48000", "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1",
        ],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2)


def magnitude(window: np.ndarray, frequency: float) -> float:
    spectrum = np.abs(np.fft.rfft(window * np.hanning(len(window))))
    frequencies = np.fft.rfftfreq(len(window), 1 / 48_000)
    return round(float(spectrum[np.argmin(np.abs(frequencies - frequency))]), 3)


def analyze_audio(path: Path) -> tuple[np.ndarray, list[dict]]:
    samples = decode_audio(path)
    windows: list[dict] = []
    for t in (0.25, 0.75, 1.25, 2.0, 3.0, 4.0, 4.8, 5.25, 6.0, 7.5):
        start = int(t * 48_000)
        window = samples[start : start + 4800, 0]
        m440, m660 = magnitude(window, 440), magnitude(window, 660)
        expected = "both" if 1.1 < t < 5.0 else "440_only"
        passed = m440 > 20 and (m660 > 20 if expected == "both" else m660 < 3)
        windows.append({
            "time_sec": t, "expected": expected, "mag_440": m440, "mag_660": m660,
            "peak": round(float(np.abs(window).max()), 6),
            "rms": round(float(np.sqrt(np.mean(window ** 2))), 6), "ok": passed,
        })
    return samples, windows


def make_contact_sheet(frames: list[tuple[int, str, bytes, int, int]], out: Path) -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if os.name == "nt" and Path(r"C:\Windows\Fonts").is_dir():
        os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter

    app = QGuiApplication.instance() or QGuiApplication(["phase12-evidence"])
    cell_w, cell_h, label_h, margin, title_h = 480, 270, 34, 16, 58
    width = 2 * cell_w + 3 * margin
    height = title_h + 3 * (cell_h + label_h) + 4 * margin
    sheet = QImage(width, height, QImage.Format_RGB32)
    sheet.fill(QColor("#10151f"))
    painter = QPainter(sheet)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    painter.setPen(QColor("#f4f7fb"))
    painter.setFont(QFont("Segoe UI", 16, QFont.Bold))
    painter.drawText(margin, 34, "MediaStudio Phase 1.2  ·  canonical Project / Sequence → MLT multi-track")
    painter.setFont(QFont("Segoe UI", 10))
    for index, (position, label, raw, w, h) in enumerate(frames):
        row, col = divmod(index, 2)
        x = margin + col * (cell_w + margin)
        y = title_h + margin + row * (cell_h + label_h + margin)
        image = QImage(raw, w, h, w * 4, QImage.Format_RGBA8888).copy()
        painter.drawImage(x, y, image.scaled(cell_w, cell_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
        painter.setPen(QColor("#dce6f2"))
        painter.drawText(x + 2, y + cell_h + 24, label)
    painter.end()
    sheet.save(str(out), "PNG")
    assert app is not None


class EventLog:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.frames = 0
        self.last_frame: FramePacket | None = None
        self.info: CompiledProjectInfo | None = None
        self.state: PlaybackState | None = None
        self.position = 0
        self.exports: list[ExportResult] = []
        self.errors: list[str] = []

    def on_frame(self, packet: FramePacket) -> None:
        with self.cond:
            self.frames += 1
            self.last_frame = packet
            self.cond.notify_all()

    def on_composition_loaded(self, info: CompiledProjectInfo) -> None:
        with self.cond:
            self.info = info
            self.cond.notify_all()

    def on_state_changed(self, state: PlaybackState, position: int) -> None:
        with self.cond:
            self.state, self.position = state, position
            self.cond.notify_all()

    def on_export_finished(self, result: ExportResult) -> None:
        with self.cond:
            self.exports.append(result)
            self.cond.notify_all()

    def on_engine_error(self, message: str) -> None:
        with self.cond:
            self.errors.append(message)
            self.cond.notify_all()

    def wait(self, predicate, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        with self.cond:
            while not predicate():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"engine wait timed out; state={self.state}, pos={self.position}, errors={self.errors}")
                self.cond.wait(min(0.1, remaining))


def main() -> int:
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            print(f"{tool} was not found on PATH", file=sys.stderr)
            return 1
    EXPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    project = build_project()
    project.validate(check_files=True)
    print(f"Phase 1.2 verification · {project.name}")
    compiler = MltProjectCompiler()
    session = compiler.compile(project)
    scratch = ROOT / ".cache" / "phase12_verify"
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        info = session.info
        check("canonical project compiles with locked MLT 7.42.0", info.runtime_version == "7.42.0" and info.binding_version == "7.42.0", info)
        check("two audio buses + black background + three video layers mapped", [(t.kind, t.mlt_track_index) for t in info.tracks] == [("audio", 0), ("audio", 1), ("video", 3), ("video", 4), ("video", 5)], info.tracks)
        expected_layers = {
            0: "v1_base", 29: "v1_base", 30: "blue", 45: "blue", 59: "blue",
            60: "green", 75: "green", 89: "green", 90: "green", 119: "green",
            120: "blue", 135: "blue", 149: "blue", 150: "v1_base", 180: "v1_base", 239: "v1_base",
        }
        layer_evidence = {}
        for position, expected in expected_layers.items():
            packet = session.render(position)
            actual = classify_color(packet)
            check(f"layer at frame {position} -> {expected}", actual == expected, (actual, rgb_center(packet)))
            layer_evidence[str(position)] = {"expected": expected, "actual": actual, "center_rgb": rgb_center(packet)}
        rng = np.random.default_rng(20261221)
        for position in [0, 239] + rng.integers(0, 240, size=48).tolist():
            packet = session.render(int(position))
            assert packet.position == int(position) and packet.rgba[3] == 255 and len(packet.rgba) == 960 * 540 * 4
        check("50 random/non-monotonic preview pulls remain valid RGBA", True)

        # Contact sheet comes from canonical compiled frames.
        sheet_specs = [
            (0, "0.00 s  frame 0  ·  V1 base only"),
            (45, "1.50 s  frame 45  ·  V2 blue over V1"),
            (75, "2.50 s  frame 75  ·  V3 green on top"),
            (135, "4.50 s  frame 135  ·  V3 ended, V2 shows again"),
            (180, "6.00 s  frame 180  ·  back to V1 base"),
            (239, "7.97 s  frame 239  ·  last frame"),
        ]
        sheet_frames = []
        for position, label in sheet_specs:
            packet = session.render(position)
            sheet_frames.append((position, label, packet.rgba, packet.width, packet.height))
        make_contact_sheet(sheet_frames, SHEET)
        check("canonical frame contact sheet written", SHEET.is_file())

        if EXPORT.exists():
            EXPORT.unlink()
        export_started = time.perf_counter()
        rc = session.export(EXPORT)
        export_seconds = time.perf_counter() - export_started
        check("canonical session exports H.264/AAC MP4", rc == 0 and EXPORT.is_file() and EXPORT.stat().st_size > 300_000, (rc, EXPORT.stat().st_size if EXPORT.exists() else None))
        probe = ffprobe(EXPORT)
        streams = {stream["codec_type"]: stream for stream in probe["streams"]}
        video, audio = streams["video"], streams["audio"]
        check("export video 1280x720/30 fps/240 frames", (video["codec_name"], int(video["width"]), int(video["height"]), video["r_frame_rate"], int(video["nb_read_frames"])) == ("h264", 1280, 720, "30/1", 240), video)
        check("export audio AAC stereo 48 kHz/8.0 s", (audio["codec_name"], audio["sample_rate"], audio["channels"]) == ("aac", "48000", 2) and abs(float(probe["format"]["duration"]) - 8.0) < 0.05, audio)
        samples, windows = analyze_audio(EXPORT)
        check("audio windows contain expected tones", all(window["ok"] for window in windows), windows)
        check("decoded audio is full 384000 stereo samples", len(samples) == 384_000 and np.isfinite(samples).all(), len(samples))
        solo = samples[int(0.25 * 48_000) : int(0.75 * 48_000), 0]
        mixed = samples[int(1.25 * 48_000) : int(4.8 * 48_000), 0]
        peak_ratio = round(float(np.abs(mixed).max() / np.abs(solo).max()), 3)
        rms_ratio = round(float(np.sqrt(np.mean(mixed ** 2)) / np.sqrt(np.mean(solo ** 2))), 3)
        check("overlap is additive sum (peak/RMS grow over solo)", peak_ratio > 1.6 and rms_ratio > 1.25, (peak_ratio, rms_ratio))
        file_sha = sha256(EXPORT.read_bytes()).hexdigest()

        # Also prove the asynchronous engine path uses the canonical model.
        engine = MltProjectEngine(preview_width=480)
        log = EventLog()
        engine.set_listener(log)
        try:
            engine.start(project)
            log.wait(lambda: log.info is not None and log.frames > 0 and log.state == PlaybackState.PAUSED)
            check("engine loads canonical CompiledProjectInfo in worker", log.info is not None and log.info.total_frames == 240 and log.info.preview_width == 480, log.info)
            first_frame = log.last_frame
            assert first_frame is not None
            engine.play()
            log.wait(lambda: log.state == PlaybackState.PLAYING and log.last_frame is not None and log.last_frame.position >= 7)
            played_to = log.last_frame.position if log.last_frame else -1
            engine.pause()
            log.wait(lambda: log.state == PlaybackState.PAUSED)
            paused_at = log.last_frame.position if log.last_frame else -1
            check("engine play/pause advances frames and stops on pause", played_to >= 7 and paused_at >= played_to, (played_to, paused_at))
            seek_expected = {59: "blue", 60: "green", 120: "blue", 150: "v1_base", 0: "v1_base", 239: "v1_base"}
            for position, expected in seek_expected.items():
                engine.seek(position)
                log.wait(lambda p=position: log.last_frame is not None and log.last_frame.position == p)
                assert log.last_frame is not None
                actual = classify_color(log.last_frame)
                check(f"engine Seek({position}) renders {expected}", actual == expected, actual)
            engine_export = scratch / "engine_export.mp4"
            if engine_export.exists():
                engine_export.unlink()
            before = log.frames
            started = time.perf_counter()
            engine.export_video(str(engine_export))
            dispatch_seconds = time.perf_counter() - started
            log.wait(lambda: len(log.exports) == 1, timeout=30)
            result = log.exports[0]
            log.wait(lambda: log.frames > before and log.last_frame is not None and log.last_frame.position == 239)
            check("engine export_video is asynchronous and succeeds", dispatch_seconds < 0.5 and result.ok and result.return_code == 0 and engine_export.stat().st_size > 300_000, result)
            check("engine restores pre-export preview at Seek(239)", log.last_frame is not None and log.last_frame.position == 239 and log.state == PlaybackState.PAUSED)
            assert not log.errors, log.errors
        finally:
            engine.close()
        check("engine worker closes cleanly", not engine.worker_alive)
    finally:
        session.close()

    report = {
        "schema": "mediastudio.phase12.evidence.v1",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "phase": "1.2 — canonical Project/Sequence -> MLT compiler and project engine",
        "runtime": {"mlt": info.runtime_version, "binding": info.binding_version},
        "canonical_info": info.to_dict(),
        "layers": layer_evidence,
        "audio": {
            "sample_rate": 48_000, "channels": 2, "decoded_samples": len(samples),
            "window_samples": 4800, "windows": windows,
            "overlap_peak_growth_ratio": peak_ratio, "overlap_rms_growth_ratio": rms_ratio,
            "note": "A1 440 Hz plays [0,8)s; A2 660 Hz plays timeline frames [30,150). Tracks are summed additively by MLT mix(sum=1).",
        },
        "export": {"path": EXPORT.relative_to(ROOT).as_posix(), "bytes": EXPORT.stat().st_size, "sha256": file_sha, "seconds": round(export_seconds, 3), "ffprobe": probe},
        "engine": {"worker_thread": "MediaStudio-MLT-Project", "played_to_frame": played_to, "paused_at_frame": paused_at, "seek_positions_checked": sorted(seek_expected), "dispatch_seconds": round(dispatch_seconds, 4), "export_return_code": result.return_code, "export_seconds": round(result.elapsed_seconds, 3), "export_bytes": engine_export.stat().st_size, "restored_frame": log.last_frame.position},
        "artifacts": {"contact_sheet": SHEET.relative_to(ROOT).as_posix()},
        "tests": {"note": "See docs/evidence/pytest-summary.txt for the full pytest run."},
        "checks": CHECKS,
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nPhase 1.2 evidence: {len(CHECKS)}/{len(CHECKS)} checks passed")
    print(f"Export: {EXPORT.relative_to(ROOT)} ({EXPORT.stat().st_size:,} bytes) sha256={file_sha}")
    print(f"Report: {REPORT.relative_to(ROOT)}")
    print(f"Sheet : {SHEET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
