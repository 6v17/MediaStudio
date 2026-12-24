"""G6.4d.2: real production Worker chain acceptance for the narrow transform graph."""
from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import wave

import numpy as np
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QImage

from mediastudio.core.project import Clip, ClipTransform
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.preview import PreviewSessionCoordinator
from mediastudio.ui.timeline_window import TimelineHost

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"
QUARTER = ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)

FRAMES = [0, 19, 20, 25, 39, 40, 44, 45, 50, 54, 55, 59]
EXPECTED = {
    0: ("BASE", "BASE"), 19: ("BASE", "BASE"),
    20: ("BLUE", "BASE"), 25: ("BLUE", "BASE"), 39: ("BLUE", "BASE"),
    40: ("BLUE", "BLUE"), 44: ("BLUE", "BLUE"),
    45: ("GREEN", "BLUE"), 50: ("GREEN", "BLUE"), 54: ("GREEN", "BLUE"),
    55: ("BLUE", "BLUE"), 59: ("BLUE", "BLUE"),
}
BASELINE_SAME_FRAMES = [0, 19, 40, 44, 55, 59]


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait(predicate, label: str, timeout: float = 30.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        _pump(10)
    raise AssertionError(f"timeout waiting for {label}")


def _structure_project(phase12_project):
    """60-frame sequence: transformed V2, transformed sequential V3, unfiltered V2 cover, two audio tracks."""
    project = deepcopy(phase12_project)
    sequence = project.get_sequence(project.active_sequence_id)
    sequence.width = 320
    sequence.height = 180
    tracks = {track.id: track for track in sequence.tracks}
    clip_v1 = tracks["track_v1"].clips[0]
    clip_v1.timeline_start = 0; clip_v1.source_in = 0; clip_v1.source_out = 60
    clip_v2 = tracks["track_v2"].clips[0]
    clip_v2.timeline_start = 20; clip_v2.source_in = 0; clip_v2.source_out = 20
    tracks["track_v2"].clips.append(Clip(
        id="clip_v2_cover", name="", asset_id="asset_a1",
        timeline_start=40, source_in=20, source_out=40,
    ))
    clip_v3 = tracks["track_v3"].clips[0]
    clip_v3.timeline_start = 45; clip_v3.source_in = 0; clip_v3.source_out = 10
    clip_a1 = tracks["track_a1"].clips[0]
    clip_a1.timeline_start = 0; clip_a1.source_in = 0; clip_a1.source_out = 60
    clip_a2 = tracks["track_a2"].clips[0]
    clip_a2.timeline_start = 20; clip_a2.source_in = 0; clip_a2.source_out = 30
    project.validate()
    return project


def _transformed_acceptance_project(phase12_project):
    project = _structure_project(phase12_project)
    for clip in (c for t in project.active_sequence.tracks for c in t.clips):
        if clip.id in ("clip_v2", "clip_v3"):
            clip.transform = QUARTER
    project.validate()
    return project


def _classify(rgba):
    r, g, b = (int(v) for v in rgba[:3])
    if b > 200 and 80 < g < 145 and r < 80:
        return "BLUE"
    if g > 130 and r < 100 and b < 130:
        return "GREEN"
    if 0 < r < 50 and 20 < g < 115 and 45 < b < 155 and b > g > r:
        return "BASE"
    if r < 8 and g < 8 and b < 8:
        return "BLACK"
    return f"OTHER({r},{g},{b})"


def _center_corner(image):
    h, w = image.shape[:2]
    return image[h // 2, w // 2], image[int((h - 1) * 0.12), int((w - 1) * 0.12)]


class _PreviewEvents:
    def __init__(self, coordinator: PreviewSessionCoordinator) -> None:
        self.ready: list[dict] = []
        self.frames: list = []
        self.failed: list[dict] = []
        self.worker_errors: list[dict] = []
        coordinator.ready.connect(self.ready.append)
        coordinator.frameReady.connect(self.frames.append)
        coordinator.frameFailed.connect(self.failed.append)
        coordinator.workerError.connect(self.worker_errors.append)


def _preview_frames(project, frames):
    coordinator = PreviewSessionCoordinator(
        deepcopy(project), base_dir=str(BASE), preview_width=320)
    events = _PreviewEvents(coordinator)
    requested: dict[int, object] = {}
    try:
        _wait(lambda: coordinator.worker_available, "formal preview worker ready")
        assert events.ready and events.ready[0]["has_session"] is True
        for frame in frames:
            before = len(events.frames)
            result = coordinator.request_frame(frame)
            assert result["ok"], result
            _wait(lambda: len(events.frames) > before, f"formal preview frame {frame}")
            got = events.frames[before]
            assert got.ticket.frame == frame
            requested[frame] = got
        assert not events.failed and not events.worker_errors
    finally:
        closed = coordinator.close()
    assert closed["all_created_sessions_closed"] is True and closed["thread_finished"] is True
    return requested


def _decode_preview(frame) -> np.ndarray:
    raw = base64.b64decode(frame.data_url.split(",", 1)[1])
    image = QImage.fromData(raw, "PNG").convertToFormat(QImage.Format_RGBA8888)
    assert (image.width(), image.height()) == (frame.width, frame.height) == (320, 180)
    pixels = bytes(image.constBits())
    assert hashlib.sha256(pixels).hexdigest() == frame.rgba_sha256
    return np.frombuffer(pixels, dtype=np.uint8).reshape(frame.height, frame.width, 4).copy()


def _direct_compiler_rgba(project, frames):
    session = MltProjectCompiler(preview_width=320).compile(project, base_dir=BASE)
    try:
        return {f: np.frombuffer(session.render(f, 320, 180).rgba, dtype=np.uint8).reshape(180, 320, 4).copy()
                for f in frames}
    finally:
        session.close()


def test_real_preview_worker_transform_png_pixels_and_boundaries(qapp, phase12_project) -> None:
    project = _transformed_acceptance_project(phase12_project)
    frames = _preview_frames(project, FRAMES)
    decoded: dict[int, np.ndarray] = {}
    for frame, got in frames.items():
        image = _decode_preview(got)
        decoded[frame] = image
        assert np.unique(image[..., 3]).tolist() == [255], frame
        center, corner = _center_corner(image)
        assert (_classify(center), _classify(corner)) == EXPECTED[frame], (frame, center, corner)
    assert tuple(_center_corner(decoded[20])[0][:3]) != tuple(_center_corner(decoded[19])[0][:3])
    baseline = _structure_project(phase12_project)
    base_rgba = _direct_compiler_rgba(baseline, BASELINE_SAME_FRAMES)
    for frame in BASELINE_SAME_FRAMES:
        assert frames[frame].rgba_sha256 == hashlib.sha256(base_rgba[frame].tobytes()).hexdigest(), frame


def _wait_export_done(host: TimelineHost, timeout: float = 90.0) -> dict:
    deadline = time.monotonic() + timeout
    status: dict = {}
    while time.monotonic() < deadline:
        _pump(50)
        status = json.loads(host.getExportStatus())
        if status.get("state") not in ("running", "cancelling"):
            return status
    raise AssertionError(f"export worker timeout: {status}")


def _decode_rgb_frame(path: Path, frame: int) -> np.ndarray:
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path),
         "-vf", f"select=eq(n\\,{frame})", "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True, timeout=60,
    )
    assert len(result.stdout) == 320 * 180 * 3, (frame, len(result.stdout))
    return np.frombuffer(result.stdout, dtype=np.uint8).reshape(180, 320, 3).copy()


def test_export_worker_real_mp4_decodes_to_preview_semantics(qapp, tmp_path: Path, phase12_project) -> None:
    project = _transformed_acceptance_project(phase12_project)
    reference = _direct_compiler_rgba(project, FRAMES)
    host = TimelineHost(deepcopy(project), base_dir=BASE, playhead_frame=0, preview_width=320)
    out = tmp_path / "g64d2_transform.mp4"
    try:
        revision = host.current_snapshot["revision"]
        original_json = host._project.to_json()
        started = json.loads(host.exportMp4At(json.dumps({"path": str(out), "base_revision": revision})))
        assert started["ok"] and started["status"]["state"] == "running", started
        status = _wait_export_done(host)
        assert status["state"] == "done", {k: status.get(k) for k in ("state", "stage", "code", "message")}
        assert status["return_code"] == 0 and status["progress"] == 100
        assert status["total_frames"] == 60 and status["has_audio"] is True
        assert out.is_file() and out.stat().st_size == status["size_bytes"] and out.stat().st_size > 5000
        probe = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out)],
            capture_output=True, text=True, encoding="utf-8", check=True).stdout)
        codecs = {s["codec_type"]: s["codec_name"] for s in probe["streams"]}
        assert codecs == {"video": "h264", "audio": "aac"}
        video = next(s for s in probe["streams"] if s["codec_type"] == "video")
        assert (video["width"], video["height"]) == (320, 180)
        for frame in FRAMES:
            decoded = _decode_rgb_frame(out, frame)
            center, corner = _center_corner(decoded)
            assert (_classify(center), _classify(corner)) == EXPECTED[frame], (frame, center, corner)
            reference_rgb = reference[frame][..., :3].astype(np.int16)
            diff = np.abs(decoded.astype(np.int16) - reference_rgb)
            assert float(diff.mean()) <= 12.0, (frame, float(diff.mean()))
            ref_center, ref_corner = _center_corner(reference[frame])
            assert int(np.abs(center[:3].astype(int) - ref_center[:3].astype(int)).max()) <= 24, frame
            assert int(np.abs(corner[:3].astype(int) - ref_corner[:3].astype(int)).max()) <= 24, frame
        assert host.current_snapshot["revision"] == revision and host._project.to_json() == original_json
        assert host._session is not None
    finally:
        host.close()


def _run_monitor_worker(project, tmp_path: Path, name: str) -> tuple[tuple, bytes]:
    snapshot = tmp_path / f"{name}.snapshot.json"
    output = tmp_path / f"{name}.wav"
    status = tmp_path / f"{name}.status.json"
    snapshot.write_text(project.to_json(), encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "src")] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    result = subprocess.run(
        [sys.executable, "-m", "mediastudio.monitor_worker", "--snapshot", str(snapshot),
         "--base-dir", str(BASE), "--sequence-id", project.active_sequence_id,
         "--output", str(output), "--status", str(status)],
        capture_output=True, text=True, encoding="utf-8", timeout=90, env=env,
    )
    payload = json.loads(status.read_text(encoding="utf-8")) if status.is_file() else {}
    assert result.returncode == 0 and payload.get("stage") == "done", (result.returncode, payload, result.stderr[-2000:])
    with wave.open(str(output), "rb") as wav:
        params = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes())
        pcm = wav.readframes(wav.getnframes())
    assert params[3] > 0 and len(pcm) == params[3] * params[0] * params[1]
    return params, pcm


def test_real_monitor_worker_audio_is_byte_identical_with_video_transforms(tmp_path: Path, phase12_project) -> None:
    baseline = _structure_project(phase12_project)
    transformed = _transformed_acceptance_project(phase12_project)
    base_params, base_pcm = _run_monitor_worker(baseline, tmp_path, "monitor_identity")
    trans_params, trans_pcm = _run_monitor_worker(transformed, tmp_path, "monitor_transformed")
    assert trans_params == base_params
    assert trans_pcm == base_pcm
    assert any(byte != 0 for byte in base_pcm)
