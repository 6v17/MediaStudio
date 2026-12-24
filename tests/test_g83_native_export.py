from __future__ import annotations

import json
from pathlib import Path
import subprocess
import time

import pytest
from PySide6.QtWidgets import QApplication

from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.native_spike import NativeSpikeWindow
import mediastudio.native_spike as native_spike_module


ROOT = Path(__file__).resolve().parents[1]
VIDEO = (ROOT / "samples" / "phase12" / "a1_blue_440.mp4").resolve()


def _wait(predicate, label: str, timeout: float = 90.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timeout waiting for {label}")


def _make_export_window(tmp_path: Path, *, frames: int, name: str) -> tuple[NativeSpikeWindow, Path, Path]:
    asset = MediaAsset(
        id=f"asset_{name}_blue", name="Blue export source", path=str(VIDEO), duration_frames=240,
        frame_rate=FrameRate(30, 1), width=320, height=180, has_audio=True,
    )
    tracks = [
        Track(id=f"track_{name}_v1", name="V1", kind=TrackKind.VIDEO,
              clips=[Clip(id=f"clip_{name}_v1", asset_id=asset.id, timeline_start=0, source_in=0, source_out=frames)]),
        Track(id=f"track_{name}_a1", name="A1", kind=TrackKind.AUDIO,
              clips=[Clip(id=f"clip_{name}_a1", asset_id=asset.id, timeline_start=0, source_in=0, source_out=frames)]),
    ]
    project = Project(
        id=f"project_{name}", name=f"G8.3 Export {name}", settings=ProjectSettings(width=320, height=180),
        media_assets=[asset],
        sequences=[Sequence(id=f"sequence_{name}", name="Export sequence", frame_rate=FrameRate(30, 1),
                            width=320, height=180, tracks=tracks)],
        active_sequence_id=f"sequence_{name}",
    )
    path = tmp_path / f"{name}.project.json"
    project.save(path)
    window = NativeSpikeWindow(project, base_dir=path.parent, project_path=path, playhead_frame=0, preview_width=320)
    window.show()
    _wait(lambda: window.timeline.width() > 500 and window.preview_image is not None
          and json.loads(window.host.getPreviewPipelineState())["coordinator"]["state"] == "idle",
          f"G83 {name} window ready")
    return window, path, path


def _terminal(window: NativeSpikeWindow) -> dict:
    return window._export_status


def _wait_export_terminal(window: NativeSpikeWindow, label: str, timeout: float = 90.0) -> dict:
    _wait(lambda: window._export_status.get("state") not in ("running", "cancelling")
          and window.host._export_proc is None, label, timeout)
    return dict(window._export_status)


def _ffprobe(path: Path) -> dict:
    return json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
    ).stdout)


def _record_export(window: NativeSpikeWindow, label: str, extra: dict | None = None) -> None:
    payload = {
        "scenario": label,
        "state": window._export_status.get("state"),
        "stage": window._export_status.get("stage"),
        "output_name": window._export_status.get("output_name"),
        "elapsed_seconds": window._export_status.get("elapsed_seconds"),
        "progress": window._export_status.get("progress"),
        "status_label": window.export_status_label.text(),
        "progress_bar": [window.export_progress.minimum(), window.export_progress.maximum(), window.export_progress.value()],
        "footer": window.footer_status.text(),
        "ui": {
            "export_button_enabled": window.export_button.isEnabled(),
            "export_button_text": window.export_button.text(),
            "cancel_export_enabled": window.cancel_export_button.isEnabled(),
            "import_button_enabled": window.import_button.isEnabled(),
            "save_button_enabled": window.save_button.isEnabled(),
            "play_button_enabled": window.play_button.isEnabled(),
            "undo_button_enabled": window.undo_button.isEnabled(),
            "redo_button_enabled": window.redo_button.isEnabled(),
            "delete_button_enabled": window.delete_button.isEnabled(),
            "pip_button_enabled": window.pip_button.isEnabled(),
            "add_button_enabled": window.add_at_playhead_button.isEnabled(),
            "append_button_enabled": window.append_button.isEnabled(),
            "timeline_edit_locked": window.timeline.is_edit_locked,
            "edit_controls_blocked": window._edit_controls_blocked(),
        },
        "revision": window.host.current_snapshot["revision"],
        **(extra or {}),
    }
    print("G83_RECORD " + json.dumps(payload, ensure_ascii=False), flush=True)


def test_g83_native_export_button_chooses_path_uses_host_worker_and_reexports(qapp, tmp_path: Path, monkeypatch) -> None:
    window, _path, _ = _make_export_window(tmp_path, frames=30, name="dialog_done")
    try:
        assert window.export_button.text() == "Export MP4…" and window.export_button.isEnabled()
        assert not window.cancel_export_button.isEnabled()
        assert window.export_status_label.text() == "Export: idle"
        assert window.export_progress.maximum() == 100 and window.export_progress.value() == 0

        calls: list[dict] = []
        selected = tmp_path / "dialog-selected.mp4"
        actions = iter([("", ""), (str(selected), "MPEG-4 video (*.mp4)")])

        def fake_dialog(parent, title, start, file_filter):
            calls.append({"title": title, "start": start, "filter": file_filter})
            return next(actions)

        monkeypatch.setattr(native_spike_module.QFileDialog, "getSaveFileName", fake_dialog)
        window.choose_export_path()
        assert len(calls) == 1 and window._export_status.get("state") == "idle"
        assert "cancelled before start" in window.footer_status.text()
        assert window.export_button.isEnabled() and not window._is_export_active()
        assert calls[0]["title"] == "Export MP4"
        assert str(calls[0]["start"]).endswith(".mp4") and "exports" in str(calls[0]["start"])
        assert "MPEG-4" in calls[0]["filter"]

        before_json = window.host._project.to_json()
        before_rev = window.host.current_snapshot["revision"]
        window.export_button.click()
        assert len(calls) == 2
        assert window._export_status.get("state") == "running"
        assert window._is_export_active() is True
        assert window.export_button.isEnabled() is False and window.export_button.text() == "Exporting…"
        assert window.cancel_export_button.isEnabled() is True
        assert window.export_status_label.text().startswith("Exporting dialog-selected.mp4")
        assert window.export_progress.minimum() == 0 and window.export_progress.maximum() == 0
        assert window.footer_status.text().startswith("Exporting dialog-selected.mp4")
        assert window._edit_controls_blocked() is True and window.timeline.is_edit_locked is True
        _record_export(window, "dialog_export_running", {"dialog_start": calls[0]["start"], "dialog_clicked": calls[1]})

        final = _wait_export_terminal(window, "G83 dialog export done", 60)
        assert final["state"] == "done" and final["stage"] == "done"
        assert final["progress"] == 100 and final["output_path"] == str(selected.resolve())
        assert window.export_status_label.text().startswith("Export complete · dialog-selected.mp4")
        assert window.footer_status.text().startswith("Export complete → dialog-selected.mp4")
        assert window.export_progress.maximum() == 100 and window.export_progress.value() == 100
        assert window.export_button.isEnabled() and window.export_button.text() == "Export MP4…"
        assert window.cancel_export_button.isEnabled() is False
        assert window._is_export_active() is False and window._edit_controls_blocked() is False
        assert window.timeline.is_edit_locked is False
        assert selected.is_file() and selected.stat().st_size > 1000
        assert selected.stat().st_size == final["size_bytes"]
        assert window.host.current_snapshot["revision"] == before_rev == 1
        assert window.host._project.to_json() == before_json
        assert window.preview_image is not None
        probe = _ffprobe(selected)
        streams = {s["codec_type"]: s for s in probe["streams"]}
        assert streams["video"]["codec_name"] == "h264" and streams["video"]["width"] == 320 and streams["video"]["height"] == 180
        assert streams["audio"]["codec_name"] == "aac"
        assert float(probe["format"]["duration"]) == pytest.approx(1.0, abs=0.12)
        _record_export(window, "dialog_export_done", {"size_bytes": final["size_bytes"], "ffmpeg_codecs": sorted(streams)})

        # Re-export after a completed export without reopening the window.
        again = tmp_path / "after-success.mp4"
        reply = window.export_to_path(again)
        assert reply.get("ok") and window._is_export_active()
        final2 = _wait_export_terminal(window, "G83 re-export after success", 60)
        assert final2["state"] == "done" and again.is_file() and again.stat().st_size > 1000
        assert window.host.current_snapshot["revision"] == before_rev
        assert window.export_button.isEnabled() and not window._is_export_active()
        _record_export(window, "reexport_after_success", {"file_bytes": again.stat().st_size})
    finally:
        window.close()
        QApplication.processEvents()


def test_g83_export_locks_conflicts_cancel_preserves_target_and_allows_reexport(qapp, tmp_path: Path) -> None:
    window, _path, _ = _make_export_window(tmp_path, frames=240, name="cancel_locks")
    events: list[dict] = []
    window.host.exportChanged.connect(lambda raw: events.append(json.loads(raw)))
    try:
        # Make an editable selection before export so lock transitions are observable.
        window.asset_list.setCurrentRow(0)
        window.timeline.select_clip("clip_cancel_locks_v1")
        QApplication.processEvents()
        window._update_controls()
        assert window.pip_button.isEnabled() and window.delete_button.isEnabled()
        assert window.import_button.isEnabled() and window.save_button.isEnabled() and window.play_button.isEnabled()

        target = tmp_path / "existing-target.mp4"
        original_bytes = b"existing-target-must-survive-g83"
        target.write_bytes(original_bytes)
        before_json = window.host._project.to_json()
        before_rev = window.host.current_snapshot["revision"]
        reply = window.export_to_path(target)
        assert reply.get("ok") and window._export_status.get("state") == "running"
        assert window._is_export_active() is True
        assert window.export_button.isEnabled() is False
        assert window.cancel_export_button.isEnabled() is True
        for button in (window.import_button, window.save_button, window.play_button, window.pip_button,
                       window.delete_button, window.undo_button, window.redo_button,
                       window.add_at_playhead_button, window.append_button):
            assert button.isEnabled() is False, button.text()
        assert window.timeline.is_edit_locked is True and window._edit_controls_blocked() is True
        assert window.export_status_label.text().startswith("Exporting existing-target.mp4")
        _record_export(window, "export_locks_running")

        # Even direct request entry points (not just disabled buttons) must not mutate authority.
        window.import_paths([str(VIDEO)])
        window._request_add("append")
        window._request_save()
        window._request_playback_toggle()
        window._request_delete()
        window._request_pip_preset()
        window._request_move({"clipId": "clip_cancel_locks_v1", "timelineStart": 10})
        window._request_trim({"clipId": "clip_cancel_locks_v1", "edge": "end", "timelineEnd": 180})
        window._request_history(False)
        assert window.host._project.to_json() == before_json
        assert window.host.current_snapshot["revision"] == before_rev == 1
        assert window._playback.get("state") == "paused" and not window._playback_waiting
        assert window.host._import_busy is False and len(window.host._project.media_assets) == 1
        assert window._is_export_active() is True
        assert "Wait for export to finish or cancel it" in window.footer_status.text()

        window.cancel_export_button.click()
        final = _wait_export_terminal(window, "G83 native cancel terminal", 30)
        assert final["state"] == "cancelled" and final["stage"] == "cancelled"
        assert target.read_bytes() == original_bytes
        assert not list(tmp_path.glob(f".{target.stem}.*.partial.mp4"))
        assert window.export_status_label.text().startswith("Export cancelled · existing target preserved")
        assert "Export cancelled" in window.footer_status.text()
        assert window.export_progress.maximum() == 100 and window.export_progress.value() == 0
        assert window.export_button.isEnabled() and window.cancel_export_button.isEnabled() is False
        assert window._is_export_active() is False and window._edit_controls_blocked() is False
        assert window.timeline.is_edit_locked is False
        assert window.host.current_snapshot["revision"] == before_rev
        assert window.host._project.to_json() == before_json
        assert [e["state"] for e in events if e.get("state") in ("running", "cancelling", "cancelled")]
        assert any(e.get("state") == "running" for e in events) and any(e.get("state") == "cancelling" for e in events)
        _record_export(window, "export_cancelled_target_preserved",
                       {"target_preserved": True, "export_event_states": sorted({e.get("state") for e in events})})

        # A cancelled export must not poison the next export.
        again = tmp_path / "after-cancel.mp4"
        reply2 = window.export_to_path(again)
        assert reply2.get("ok") and window._is_export_active()
        final2 = _wait_export_terminal(window, "G83 re-export after cancel", 60)
        assert final2["state"] == "done" and again.is_file() and again.stat().st_size > 1000
        assert window.export_status_label.text().startswith("Export complete · after-cancel.mp4")
        assert window.export_button.isEnabled() and not window.cancel_export_button.isEnabled()
        assert window.host.current_snapshot["revision"] == before_rev
        _record_export(window, "reexport_after_cancel", {"file_bytes": again.stat().st_size})
    finally:
        window.close()
        QApplication.processEvents()


def test_g83_export_failure_shows_error_unlocks_and_retry_succeeds(qapp, tmp_path: Path) -> None:
    window, _path, _ = _make_export_window(tmp_path, frames=30, name="failure_retry")
    events: list[dict] = []
    window.host.exportChanged.connect(lambda raw: events.append(json.loads(raw)))
    try:
        before_json = window.host._project.to_json()
        before_rev = window.host.current_snapshot["revision"]
        bad = tmp_path / "not-an-mp4.mov"
        reply = window.export_to_path(bad)
        assert reply.get("ok") is False and reply.get("code") == "invalid_output_path"
        assert window._export_status["state"] == "failed" and window._export_status["code"] == "invalid_output_path"
        assert window.export_status_label.text().startswith("Export failed · invalid_output_path:")
        assert window.footer_status.text().startswith("Export failed:")
        assert window.export_progress.maximum() == 100 and window.export_progress.value() == 0
        assert window.export_button.isEnabled() and not window.cancel_export_button.isEnabled()
        assert window._is_export_active() is False and window._edit_controls_blocked() is False
        assert window.timeline.is_edit_locked is False
        assert not bad.exists()
        _record_export(window, "export_validation_failed", {"code": reply.get("code")})

        # Real worker terminal failure: start a real export, terminate its worker process.
        killed_target = tmp_path / "worker-killed.mp4"
        started = window.export_to_path(killed_target)
        assert started.get("ok") and window._is_export_active()
        proc = window.host._export_proc
        assert proc is not None
        proc.kill()
        failed = _wait_export_terminal(window, "G83 killed export terminal", 30)
        assert failed["state"] == "failed" and failed["stage"] == "failed"
        assert window.export_status_label.text().startswith("Export failed · export_failed:")
        assert window.footer_status.text().startswith("Export failed:")
        assert window.export_progress.maximum() == 100 and window.export_progress.value() == 0
        assert window.export_button.isEnabled() and not window.cancel_export_button.isEnabled()
        assert window._is_export_active() is False and window._edit_controls_blocked() is False
        assert window.timeline.is_edit_locked is False
        assert window.host._project.to_json() == before_json and window.host.current_snapshot["revision"] == before_rev
        assert not list(tmp_path.glob(f".{killed_target.stem}.*.partial.mp4"))
        _record_export(window, "export_worker_failed", {"message": failed.get("message"), "return_code": failed.get("return_code")})

        # Retry after a terminal worker failure using the normal export entry point.
        retry = tmp_path / "retry-success.mp4"
        reply2 = window.export_to_path(retry)
        assert reply2.get("ok") and window._is_export_active()
        done = _wait_export_terminal(window, "G83 retry after failed export", 60)
        assert done["state"] == "done" and retry.is_file() and retry.stat().st_size > 1000
        assert window.export_status_label.text().startswith("Export complete · retry-success.mp4")
        assert window.export_button.isEnabled() and not window.cancel_export_button.isEnabled()
        assert window._is_export_active() is False and window._edit_controls_blocked() is False
        assert window.host._project.to_json() == before_json and window.host.current_snapshot["revision"] == before_rev
        assert any(e.get("state") == "failed" for e in events) and any(e.get("state") == "done" for e in events)
        _record_export(window, "export_retry_done", {"file_bytes": retry.stat().st_size,
                                                     "export_event_states": sorted({e.get("state") for e in events})})
    finally:
        window.close()
        QApplication.processEvents()


def test_g83_repeated_real_native_exports_avoid_worker_status_replace_race(qapp, tmp_path: Path) -> None:
    window, _path, _ = _make_export_window(tmp_path, frames=30, name="repeat_stability")
    try:
        for index in range(20):
            out = tmp_path / f"repeat-{index:02d}.mp4"
            reply = window.export_to_path(out)
            assert reply.get("ok"), (index, reply)
            final = _wait_export_terminal(window, f"G83 repeated export {index}", 30)
            assert final["state"] == "done", (index, {k: final.get(k) for k in
                                                        ("state", "stage", "code", "message", "worker_message", "return_code")})
            assert out.is_file() and out.stat().st_size > 1000
            assert window.export_button.isEnabled() and window._is_export_active() is False
        print("G83_RECORD " + json.dumps({
            "scenario": "repeated_real_exports", "count": 20, "states": "all done",
            "revision": window.host.current_snapshot["revision"],
            "note": "regression for Host status.json read vs Worker os.replace PermissionError race",
        }), flush=True)
    finally:
        window.close()
        QApplication.processEvents()
