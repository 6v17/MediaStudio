from __future__ import annotations
import json
from pathlib import Path
import subprocess
import time
import pytest
import ctypes
from PySide6.QtCore import QEventLoop, QTimer
from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.ui.timeline_window import TimelineHost


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _small_project(tmp_path: Path) -> Path:
    root = Path(__file__).resolve().parents[1]
    asset = MediaAsset(id="asset_export_blue", name="Blue export source", path=str(root / "samples/phase12/a1_blue_440.mp4"), duration_frames=240, frame_rate=FrameRate(30, 1), width=320, height=180, has_audio=True)
    tracks = [
        Track(id="track_export_v1", name="V1", kind=TrackKind.VIDEO, clips=[Clip(id="clip_export_v1", asset_id=asset.id, timeline_start=0, source_in=0, source_out=30)]),
        Track(id="track_export_a1", name="A1", kind=TrackKind.AUDIO, clips=[Clip(id="clip_export_a1", asset_id=asset.id, timeline_start=0, source_in=0, source_out=30)]),
    ]
    project = Project(id="project_export_test", name="Export smoke", settings=ProjectSettings(width=320, height=180), media_assets=[asset], sequences=[Sequence(id="sequence_export", name="Export seq", frame_rate=FrameRate(30, 1), width=320, height=180, tracks=tracks)], active_sequence_id="sequence_export")
    path = tmp_path / "export.project.json"; project.save(path); return path


def _wait_finished(host: TimelineHost, timeout: float = 30.0) -> dict:
    status = {}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _pump(50); status = json.loads(host.getExportStatus())
        if status.get("state") not in ("running", "cancelling"):
            return status
    raise AssertionError(f"export timeout: {status}")


def _pid_alive(pid: int) -> bool:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, int(pid))
    if not handle:
        return False
    code = ctypes.c_ulong()
    try:
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return code.value == 259
    finally:
        kernel32.CloseHandle(handle)


def test_desktop_export_background_progress_real_h264_aac_and_no_authority_mutation(qapp, tmp_path: Path) -> None:
    host = TimelineHost(Project.load(_small_project(tmp_path), check_files=True), project_path=tmp_path / "export.project.json", preview_width=320)
    events: list[dict] = []
    host.exportChanged.connect(lambda raw: events.append(json.loads(raw)))
    out = tmp_path / "exports" / "结果.mp4"
    try:
        before = host.current_snapshot["revision"]
        started = json.loads(host.exportMp4At(json.dumps({"path": str(out)})))
        assert started["ok"] and started["status"]["state"] == "running"
        assert started["status"]["total_frames"] == 30 and started["status"]["has_audio"] is True and started["status"]["progress"] is None
        assert json.loads(host.exportMp4At(json.dumps({"path": str(tmp_path / "other.mp4")})))["code"] == "export_in_progress"
        status = _wait_finished(host, 40)
        assert status["state"] == "done" and status["progress"] == 100 and status["return_code"] == 0, {k: status.get(k) for k in ("state", "stage", "code", "message", "return_code")}
        assert Path(status["output_path"]) == out.resolve() and out.stat().st_size == status["size_bytes"] and out.stat().st_size > 5000
        assert events[-1]["state"] == "done" and any(e.get("state") == "running" for e in events)
        probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out)], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
        codecs = {s["codec_type"]: s["codec_name"] for s in probe["streams"]}
        assert codecs == {"video": "h264", "audio": "aac"}
        assert float(probe["format"]["duration"]) == pytest.approx(1.0, abs=0.12)
        video = next(s for s in probe["streams"] if s["codec_type"] == "video")
        assert (video["width"], video["height"]) == (320, 180)
        assert host.current_snapshot["revision"] == before and host._project.id == "project_export_test"
        assert host._session is not None and json.loads(host.getPreview())["frame"] == 0
        assert not list(out.parent.glob(".*.partial.mp4"))
        assert json.loads(host.getExportStatus())["state"] == "done"
    finally:
        host.close()


def test_export_validation_and_cancel_preserves_existing_target(qapp, tmp_path: Path) -> None:
    project = Project.load(_small_project(tmp_path), check_files=True); host = TimelineHost(project, project_path=tmp_path / "export.project.json", preview_width=240)
    try:
        assert json.loads(host.exportMp4At(json.dumps({"path": str(tmp_path / "movie.mov")})))["code"] == "invalid_output_path"
        assert json.loads(host.exportMp4At(json.dumps({"path": str(project.media_assets[0].path)})))["code"] == "output_is_source"
        # Empty sequence is a structured rejection, not a worker crash.
        blank = json.loads(host.createSequence(json.dumps({"base_revision": host._revision})))
        assert blank["ok"]
        empty = json.loads(host.exportMp4At(json.dumps({"path": str(tmp_path / "empty.mp4")})))
        assert empty["ok"] is False and empty["code"] == "empty_timeline"
        # Create a longer timeline for a cancel race against a real MLT process.
        import copy
        phase = copy.deepcopy(project)
        for track in phase.sequences[0].tracks:
            for clip in track.clips: clip.source_out = 240
        phase.save(tmp_path / "long.project.json")
        long_host = TimelineHost(phase, project_path=tmp_path / "long.project.json", preview_width=240)
        target = tmp_path / "existing.mp4"; target.write_bytes(b"existing-target-must-survive")
        try:
            started = json.loads(long_host.exportMp4At(json.dumps({"path": str(target)})))
            assert started["ok"]
            worker_pid = long_host._export_proc.pid
            cancelled = json.loads(long_host.cancelExport())
            assert cancelled["ok"] is True and cancelled["state"] == "cancelling"
            final = _wait_finished(long_host, 20)
            assert final["state"] == "cancelled" and target.read_bytes() == b"existing-target-must-survive"
            assert not _pid_alive(worker_pid), "export worker process survived cancellation"
            assert not list(tmp_path.glob(".existing.*.partial.mp4"))
            assert json.loads(long_host.cancelExport())["code"] == "no_active_export"
            assert long_host._session is not None and json.loads(long_host.getPreview())["frame"] == 0
            assert json.loads(long_host.openProjectAt(json.dumps({"path": str(tmp_path / "long.project.json")})))["ok"]
        finally:
            long_host.close()
    finally:
        host.close()
