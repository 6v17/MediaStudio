from __future__ import annotations
import json
from pathlib import Path
import subprocess
import time
import wave
from PySide6.QtCore import QEventLoop, QTimer
from mediastudio.core.editing import apply_clip_edit
from mediastudio.core.media_import import import_media
from mediastudio.core.project_lifecycle import create_blank_project
from mediastudio.ui.timeline_window import TimelineHost
import mediastudio.ui.timeline_window as window_module


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait(pred, timeout: float = 10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        _pump(40)
        if pred(): return
    raise AssertionError("monitor wait timeout")


def _audio_project(tmp_path: Path) -> Path:
    wav = tmp_path / "narrator.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=550:duration=1.5", "-c:a", "pcm_s16le", str(wav)], check=True)
    imported = import_media(create_blank_project("Narration"), [wav], __import__("mediastudio.engines.mlt.media_probe", fromlist=["probe_media"]).probe_media, id_factory=lambda: "asset_narrator").project
    seq = imported.active_sequence
    project, _ = apply_clip_edit(imported, seq.id, {"type": "addClip", "assetId": "asset_narrator", "trackId": seq.audio_tracks[0].id, "timelineStart": 0, "newClipId": "clip_narration"})
    path = tmp_path / "narration.project.json"; project.save(path); return path


def test_host_monitor_real_pcm_play_pause_seek_end_and_invalidate(qapp, tmp_path: Path) -> None:
    path = _audio_project(tmp_path)
    from mediastudio.core.project import Project
    host = TimelineHost(Project.load(path, check_files=True), project_path=path, playhead_frame=0, preview_width=240)
    events = []
    host.audioMonitorChanged.connect(lambda raw: events.append(json.loads(raw)))
    try:
        started = json.loads(host.playbackCommand(json.dumps({"action": "play"})))
        assert started["ok"]
        try:
            _wait(lambda: host.getPlayback() and json.loads(host.getPlayback())["state"] == "playing", 12)
        except AssertionError as exc:
            status_file = host._monitor_gen_status
            worker = status_file.read_text(encoding="utf-8") if status_file is not None and status_file.is_file() else None
            raise AssertionError(f"play did not start: pb={host.getPlayback()} audio={host.getAudioMonitorStatus()} worker={worker} gen={host._monitor_gen_proc.poll() if host._monitor_gen_proc is not None else None}") from exc
        status = json.loads(host.getAudioMonitorStatus())
        assert status["state"] in ("playing", "ready") and status["backend"] == "ffplay" or status.get("message") == "audio device output ended"
        if status["state"] != "playing":
            # Very fast automation can consume the 1.5s clip before polling; restart from0 for pause/seek assertions.
            _pump(20); host.playbackCommand(json.dumps({"action": "seek", "frame": 0})); host.playbackCommand(json.dumps({"action": "play"}))
            _wait(lambda: json.loads(host.getAudioMonitorStatus())["state"] == "playing", 5)
        wav_path = Path(json.loads(host.getAudioMonitorStatus())["wav_path"])
        assert wav_path.is_file() and wav_path.parent == host._monitor_cache_dir
        with wave.open(str(wav_path), "rb") as wav:
            assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (2, 2, 48000)
            assert wav.getnframes() == round(45 / 30 * 48000)
        assert host._monitor_proc is not None and host._monitor_proc.poll() is None
        _pump(260)
        playing = json.loads(host.getPlayback()); assert playing["state"] == "playing" and playing["frame"] > 0
        # Seek while playing restarts audio at the exact target-frame offset.
        host.playbackCommand(json.dumps({"action": "seek", "frame": 20}))
        status = json.loads(host.getAudioMonitorStatus()); assert status["state"] == "playing" and abs(status["audio_offset_seconds"] - 20 / 30) < 0.0002
        assert host._monitor_proc is not None and host._monitor_proc.poll() is None
        # Pause stops ffplay, leaves prepared WAV cache for immediate resume.
        host.playbackCommand(json.dumps({"action": "pause"}))
        assert json.loads(host.getPlayback())["state"] == "paused" and host._monitor_proc is None
        status = json.loads(host.getAudioMonitorStatus()); assert status["state"] == "ready"
        before_events = len(events)
        host.playbackCommand(json.dumps({"action": "play"}))
        _wait(lambda: json.loads(host.getAudioMonitorStatus())["state"] == "playing", 3)
        assert host._monitor_gen_proc is None  # cached PCM resumes without regeneration
        _wait(lambda: json.loads(host.getPlayback())["state"] == "paused", 6)
        final = json.loads(host.getPlayback()); assert final["frame"] == final["total_frames"] - 1
        assert host._monitor_proc is None and json.loads(host.getAudioMonitorStatus())["state"] == "ready"
        # A creative commit invalidates the cached mix/key and stops audio.
        host.playbackCommand(json.dumps({"action": "seek", "frame": 0})); host.playbackCommand(json.dumps({"action": "play"})); _pump(180)
        seq = host._project.active_sequence
        changed = json.loads(host.addTrack(json.dumps({"kind": "video", "base_revision": host._revision})))
        assert changed["ok"] and json.loads(host.getPlayback())["state"] == "paused" and host._monitor_proc is None
        assert json.loads(host.getAudioMonitorStatus())["state"] == "idle"
    finally:
        host.close()


def test_monitor_silent_without_audio_and_unavailable_backend_degrades_gracefully(qapp, phase12_project, tmp_path: Path, monkeypatch) -> None:
    from mediastudio.core.project import Project
    # Silent video-only: video keeps playing; monitor says silent instead of pretending audio is on.
    video = phase12_project.media_assets[0]
    silent = create_blank_project("Silent video"); seq = silent.active_sequence
    from mediastudio.core.media_import import MediaProbe
    from dataclasses import replace
    silent.media_assets = [replace(video, id="asset_silent", path=str(Path(video.path).resolve()), name="Silent Video")] if not Path(video.path).is_absolute() else [replace(video, id="asset_silent")]
    silent, _ = apply_clip_edit(silent, seq.id, {"type": "addClip", "assetId": "asset_silent", "trackId": seq.video_tracks[0].id, "timelineStart": 0, "newClipId": "clip_silent", "base_revision": 1})
    path = tmp_path / "silent.project.json"; silent.save(path)
    host = TimelineHost(Project.load(path, check_files=True), project_path=path, playhead_frame=0, preview_width=240)
    try:
        assert json.loads(host.playbackCommand(json.dumps({"action": "play"})))["ok"]
        assert json.loads(host.getPlayback())["state"] == "playing" and json.loads(host.getAudioMonitorStatus())["state"] == "silent"
        assert host._monitor_proc is None and host._monitor_gen_proc is None
        host.playbackCommand(json.dumps({"action": "pause"}))
    finally:
        host.close()
    # Real audio project, ffplay missing: video still starts, UI receives honest unavailable status.
    audio_path = _audio_project(tmp_path)
    host2 = TimelineHost(Project.load(audio_path, check_files=True), project_path=audio_path, playhead_frame=0, preview_width=240)
    original_which = window_module.shutil.which
    monkeypatch.setattr(window_module.shutil, "which", lambda name: None if name == "ffplay" else original_which(name))
    try:
        result = json.loads(host2.playbackCommand(json.dumps({"action": "play"})))
        assert result["ok"] and json.loads(host2.getPlayback())["state"] == "playing"
        status = json.loads(host2.getAudioMonitorStatus()); assert status["state"] == "unavailable" and "ffplay" in status["message"] and host2._monitor_gen_proc is None
        host2.playbackCommand(json.dumps({"action": "pause"}))
    finally:
        host2.close(); monkeypatch.setattr(window_module.shutil, "which", original_which)


def test_cancel_monitor_generation_kills_worker_tree_and_removes_partial(qapp, tmp_path: Path) -> None:
    import copy
    import ctypes
    from mediastudio.core.project import Project
    path = _audio_project(tmp_path)
    project = Project.load(path, check_files=True)
    seq = project.active_sequence
    original = seq.audio_tracks[0].clips[0]
    seq.audio_tracks[0].clips = []
    for index in range(80):  # 120 s: long enough that close lands during PCM rendering
        clip = copy.deepcopy(original); clip.id = f"clip_long_{index:03d}"; clip.timeline_start = index * 45
        seq.audio_tracks[0].clips.append(clip)
    long_path = tmp_path / "long_monitor.project.json"; project.save(long_path)
    host = TimelineHost(Project.load(long_path, check_files=True), project_path=long_path, preview_width=240)
    try:
        started = json.loads(host.playbackCommand(json.dumps({"action": "play"})))
        assert started["ok"] and started.get("audio_pending") is True
        _wait(lambda: host._monitor_gen_proc is not None, 3)
        worker_pid = host._monitor_gen_proc.pid
        cache_dir = long_path.parent / ".mediastudio-cache" / "monitor"
        _wait(lambda: any(p.name.endswith(".partial.wav") for p in cache_dir.glob("*")), 5)
        host.close()
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, worker_pid)
        if handle:
            code = ctypes.c_ulong(); kernel32.GetExitCodeProcess(handle, ctypes.byref(code)); kernel32.CloseHandle(handle)
            assert code.value != 259, f"monitor worker {worker_pid} survived host close"
        assert not [p for p in cache_dir.glob("*") if p.name.endswith(".partial.wav")], "partial monitor WAV left behind"
        assert host._monitor_gen_tempdir is None and host._monitor_gen_proc is None
    finally:
        host.close()
