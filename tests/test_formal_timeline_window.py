"""Real production TimelineWindow + React bundle smoke for the Batch 3 protocol."""
from __future__ import annotations
from copy import deepcopy
import json
from pathlib import Path
import threading
import time

from PySide6.QtCore import QEventLoop, QTimer

from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples/phase12"


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait(predicate, label: str, timeout: float = 30.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        _pump(25)
    raise AssertionError(f"timeout waiting for {label}")


def _dom(window: TimelineWindow) -> dict:
    loop = QEventLoop(); out: dict = {}
    def done(value): out["value"] = value; loop.quit()
    window.view.page().runJavaScript("JSON.stringify(document.querySelector('.app-shell')?.dataset||{})", done)
    QTimer.singleShot(2500, loop.quit); loop.exec()
    return json.loads(out.get("value") or "{}")


def test_production_window_defaults_to_formal_react_ticket_and_completed_command(qapp, phase12_project: Project) -> None:
    window = TimelineWindow(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320, width=1240, height=820)
    host = window.host
    try:
        assert host._preview_pipeline == "formal" and host._preview_encoder == "fast_zlib" and window.channel is not None
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _dom(window).get("uiReady") == "true", "production React WebChannel connected", 35)
        _wait(lambda: int(_dom(window).get("previewAccepted", "0") or 0) >= 1 and _dom(window).get("previewGeneration") == "1", "production React accepted first formal ticket")
        _wait(lambda: host._formal_displayed_count >= 1, "production React rAF preview display ack")
        boot = _dom(window)
        assert boot["revision"] == "1" and boot["previewFrame"] == "75" and boot["previewRejected"] == "0" and boot["dirty"] == "false"
        assert json.loads(host.getPreview())["ticket"]["generation"] == 1 and json.loads(host.getPreview())["encoder"] == "fast_zlib"
        # Exercise the formal Host through a real command and completion; React bridge
        # onCommandCompleted and snapshotChanged must update authority/preview.
        accepted = json.loads(host.applyClipEdit(json.dumps({"type": "moveClip", "clipId": "clip_v3", "timelineStart": 180, "base_revision": 1, "playhead_frame": 75})))
        assert accepted["ok"] and accepted["accepted"] and accepted["pending"]
        _wait(lambda: _dom(window).get("revision") == "2" and _dom(window).get("previewGeneration") == "2", "production React received committed snapshot/generation2", 20)
        _wait(lambda: int(_dom(window).get("previewAccepted", "0") or 0) >= 2, "production React accepted generation2 image after decode", 20)
        _wait(lambda: host._formal_displayed_count >= 2, "production React rAF generation2 display ack")
        mounted = _dom(window)
        assert mounted["previewFrame"] == "75" and mounted["revision"] == "2" and host.current_snapshot["history"]["undo_depth"] == 1
        # Click the real React Undo button. bridge.callHost must wait for
        # projectCommandCompleted(operation_id), not resolve on accepted/pending.
        def click_undo() -> None:
            loop = QEventLoop()
            window.view.page().runJavaScript("document.querySelector('button[aria-label^=\"Undo\"]')?.click(); true", lambda _value: loop.quit())
            QTimer.singleShot(2500, loop.quit); loop.exec()
        click_undo()
        _wait(lambda: _dom(window).get("revision") == "3" and _dom(window).get("previewGeneration") == "3", "React Undo awaited final command completion and displayed new generation", 25)
        _wait(lambda: int(_dom(window).get("previewAccepted", "0") or 0) >= 3, "React accepted generation3 preview")
        _wait(lambda: host._formal_displayed_count >= 3, "production React rAF generation3 display ack")
        final = _dom(window)
        assert final["previewRejected"] == "0" and host.current_snapshot["history"]["undo_depth"] == 0 and host.current_snapshot["history"]["redo_depth"] == 1
        restored_clip = next(c for s in host._project.sequences for t in s.tracks for c in t.clips if c.id == "clip_v3")
        assert restored_clip.timeline_start == 60
    finally:
        window.close(); _pump(250)
    info = host._formal_closed_info
    assert info is not None and info["thread_finished"] is True and info["live_sessions"] == 0 and info["sessions_created"] == info["sessions_closed"] and info["same_thread_as_create"] is True


def test_http_server_retirement_is_off_gui_thread_and_reports_its_join() -> None:
    from mediastudio.ui.timeline_window import _retire_http_server
    events = []
    class SlowServer:
        def shutdown(self):
            time.sleep(0.2); events.append(("shutdown", threading.current_thread().name))
        def server_close(self):
            events.append(("server_close", threading.current_thread().name))
    class ServerThread:
        def join(self, timeout=None):
            events.append(("join", timeout, threading.current_thread().name))
    t0 = time.monotonic()
    closer = _retire_http_server(SlowServer(), ServerThread())
    assert time.monotonic() - t0 < 0.1
    assert closer is not threading.current_thread()
    closer.join(timeout=2.0)
    assert not closer.is_alive() and closer.daemon is False
    assert [event[0] for event in events] == ["shutdown", "server_close", "join"]
    assert all(event[-1] == closer.name for event in events)
