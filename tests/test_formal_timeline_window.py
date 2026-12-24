"""Real production TimelineWindow + React bundle smoke for the Batch 3 protocol."""
from __future__ import annotations
import base64
from copy import deepcopy
import json
from pathlib import Path
import threading
import time

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QImage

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


def _js(window: TimelineWindow, code: str) -> object:
    loop = QEventLoop(); out: dict = {}; timer = QTimer()
    timer.setSingleShot(True); timer.timeout.connect(loop.quit)
    def done(value):
        out["value"] = value; loop.quit()
    window.view.page().runJavaScript(code, done)
    timer.start(8000); loop.exec(); timer.stop()
    if "value" not in out:
        raise AssertionError("timeout waiting for QWebEngine JavaScript")
    return out["value"]


_STAGE_STATE = """JSON.stringify((()=>{const s=document.querySelector('.timeline-stage');const d=s?.dataset||{};return {ready:d.ready||'',selected:d.selectedClip||'',pending:d.pending||'',px:Number(d.pxPerFrame||0),scrollFrame:Number(d.scrollFrame||0)};})())"""
_INSPECTOR_STATE = """JSON.stringify((()=>{const e=document.querySelector('[data-testid="clip-inspector"]');if(!e)return null;const v=n=>e.querySelector('[data-testid="clip-property-'+n+'"]')?.value??null;return {timelineStart:v('timeline-start'),sourceIn:v('source-in'),sourceOut:v('source-out'),alert:e.querySelector('[role="alert"]')?.textContent||''};})())"""


def _stage(window: TimelineWindow) -> dict:
    return json.loads(_js(window, _STAGE_STATE) or "{}")


def _inspector(window: TimelineWindow) -> dict | None:
    return json.loads(_js(window, _INSPECTOR_STATE) or "null")


def _preview_rgb(window: TimelineWindow) -> tuple[int, int, int]:
    payload = json.loads(window.host.getPreview())
    image = QImage.fromData(base64.b64decode(payload["data_url"].split(",", 1)[1]), "PNG")
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    return color.red(), color.green(), color.blue()


def _set_inspector(window: TimelineWindow, field: str, value: str) -> None:
    selector = f'[data-testid="clip-property-{field}"]'
    code = (
        "(()=>{const e=document.querySelector(" + json.dumps(selector) + ");"
        "if(!e)return false;const set=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;"
        "set.call(e," + json.dumps(value) + ");e.dispatchEvent(new Event('input',{bubbles:true}));return true;})()"
    )
    assert _js(window, code) is True
    _pump(80)
    focus_code = (
        "(()=>{const e=document.querySelector(" + json.dumps(selector) + ");"
        "if(!e)return false;e.focus();e.blur();return true;})()"
    )
    assert _js(window, focus_code) is True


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


def test_react_clip_inspector_numeric_edits_are_authoritative_and_undoable(qapp, phase12_project: Project) -> None:
    window = TimelineWindow(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320)
    host = window.host
    def clip() -> object:
        return next(c for s in host._project.sequences for t in s.tracks for c in t.clips if c.id == "clip_v2")
    def host_values() -> list[int]:
        current = clip()
        return [current.timeline_start, current.source_in, current.source_out]
    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React timeline ready for inspector")
        # Reuse the real canvas pointer path to select V2 Blue at frame 90.
        _js(window, """(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=232+(90-Number(d.scrollFrame))*Number(d.pxPerFrame),y=138;const fire=t=>s.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+y,pointerId:63,pointerType:'mouse',isPrimary:true,button:0,buttons:t==='pointerup'?0:1}));fire('pointerdown');fire('pointerup');return true;})()""")
        _wait(lambda: _stage(window).get("selected") == "clip_v2" and _inspector(window) is not None,
              "ClipInspector appears after real clip selection")
        assert _inspector(window) == {"timelineStart": "30", "sourceIn": "0", "sourceOut": "120", "alert": ""}
        assert host_values() == [30, 0, 120]

        _set_inspector(window, "timeline-start", "40")
        _wait(lambda: host.current_snapshot["revision"] == 2 and _stage(window).get("pending") == "false"
              and host_values() == [40, 0, 120], "timeline_start numeric move commit")
        _wait(lambda: (_inspector(window) or {}).get("timelineStart") == "40",
              "ClipInspector displays committed timeline_start")

        _set_inspector(window, "source-in", "10")
        _wait(lambda: host.current_snapshot["revision"] == 3 and _stage(window).get("pending") == "false"
              and host_values() == [50, 10, 120], "source_in left trim commit preserves timeline end")
        _wait(lambda: (_inspector(window) or {}).get("timelineStart") == "50"
              and (_inspector(window) or {}).get("sourceIn") == "10",
              "ClipInspector displays committed source_in and derived timeline_start")

        _set_inspector(window, "source-out", "100")
        _wait(lambda: host.current_snapshot["revision"] == 4 and _stage(window).get("pending") == "false"
              and host_values() == [50, 10, 100], "source_out right trim commit")
        _wait(lambda: (_inspector(window) or {}).get("sourceOut") == "100",
              "ClipInspector displays committed source_out")
        _wait(lambda: _dom(window).get("previewGeneration") == "4"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 4
              and host._formal_displayed_count >= 4,
              "formal preview caught up after inspector edits")

        _wait(lambda: json.loads(_js(window, """JSON.stringify((()=>{const b=document.querySelector('button[aria-label^="Undo"]');return b?{disabled:b.disabled}:null;})())""") or "null") == {"disabled": False},
              "Undo button enabled after inspector edits")
        click_undo = """document.querySelector('button[aria-label^="Undo"]')?.click();true"""
        _js(window, click_undo)
        _pump(700)
        _wait(lambda: host.current_snapshot["revision"] == 5 and _stage(window).get("pending") == "false"
              and host_values() == [50, 10, 120], "Undo restores the inspector's source_out edit")
        _wait(lambda: (_inspector(window) or {}).get("sourceOut") == "120",
              "ClipInspector displays Undo restored source_out")
        assert host.current_snapshot["history"]["undo_depth"] == 2
    finally:
        window.close(); _pump(250)


def test_react_track_lock_button_blocks_editing_and_unlock_restores_inspector(
        qapp, phase12_project: Project) -> None:
    window = TimelineWindow(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320)
    host = window.host
    def track_v2() -> object:
        return next(t for s in host._project.sequences for t in s.tracks if t.id == "track_v2")
    def clip_v2() -> object:
        return next(c for s in host._project.sequences for t in s.tracks for c in t.clips if c.id == "clip_v2")
    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React timeline ready for track lock")
        # Pick track_v2 in the existing TRACK selector, then select its clip on canvas.
        _js(window, """(()=>{const s=document.querySelector('#track-select');if(!s)return false;const set=Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set;set.call(s,'track_v2');s.dispatchEvent(new Event('change',{bubbles:true}));return true;})()""")
        _pump(120)
        _js(window, """(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=232+(90-Number(d.scrollFrame))*Number(d.pxPerFrame),y=138;const fire=t=>s.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+y,pointerId:67,pointerType:'mouse',isPrimary:true,button:0,buttons:t==='pointerup'?0:1}));fire('pointerdown');fire('pointerup');return true;})()""")
        _wait(lambda: _stage(window).get("selected") == "clip_v2" and _inspector(window) is not None,
              "clip_v2 selected before lock")
        _wait(lambda: json.loads(_js(window, "JSON.stringify((()=>{const b=document.querySelector('button[aria-label=\"Lock selected track\"]');return b?{disabled:b.disabled}:null;})())") or "null") == {"disabled": False},
              "Lock track button enabled")
        _js(window, """document.querySelector('button[aria-label="Lock selected track"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 2 and _stage(window).get("pending") == "false"
              and track_v2().locked is True, "lock track authoritative commit")
        _wait(lambda: _dom(window).get("previewGeneration") == "2"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 2
              and host._formal_displayed_count >= 2, "formal preview caught up after lock")
        lock_ui = json.loads(_js(window, """JSON.stringify((()=>{
          const unlocked=document.querySelector('button[aria-label="Unlock selected track"]');
          const del=document.querySelector('button[aria-label="Delete clip leaving gap"]');
          const rip=document.querySelector('button[aria-label="Ripple delete clip"]');
          const insp=document.querySelector('[data-testid="clip-inspector"]');
          const inp=document.querySelector('[data-testid="clip-property-timeline-start"]');
          return {unlock:!!unlocked,pressed:unlocked?.getAttribute('aria-pressed')||'',
            inspectorLocked:insp?.classList.contains('is-locked')||false,
            inspectorText:insp?.querySelector('.clip-inspector-foot')?.textContent||'',
            inputDisabled:!!inp?.disabled,deleteDisabled:!!del?.disabled,rippleDisabled:!!rip?.disabled};
        })())"""))
        assert lock_ui["unlock"] and lock_ui["pressed"] == "true" and lock_ui["inspectorLocked"]
        assert "TRACK LOCKED" in lock_ui["inspectorText"] and lock_ui["inputDisabled"]
        assert lock_ui["deleteDisabled"] and lock_ui["rippleDisabled"]
        baseline = json.loads(host.getSnapshot())
        # A real pointer drag attempt across the locked clip must be a client-side no-op
        # and leave the authoritative snapshot/revision/history untouched.
        _js(window, """(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=f=>232+(f-Number(d.scrollFrame))*Number(d.pxPerFrame),y=138;const fire=(t,f,buttons)=>s.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,clientX:r.left+x(f),clientY:r.top+y,pointerId:68,pointerType:'mouse',isPrimary:true,button:0,buttons}));fire('pointerdown',90,1);fire('pointermove',120,1);fire('pointerup',120,0);return true;})()""")
        _pump(250)
        assert json.loads(host.getSnapshot()) == baseline and clip_v2().timeline_start == 30
        assert host.current_snapshot["history"]["undo_depth"] == 1

        _js(window, """document.querySelector('button[aria-label="Unlock selected track"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 3 and _stage(window).get("pending") == "false"
              and track_v2().locked is False, "unlock track authoritative commit")
        _wait(lambda: _dom(window).get("previewGeneration") == "3"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 3
              and host._formal_displayed_count >= 3, "formal preview caught up after unlock")
        _wait(lambda: _js(window, "document.querySelector('[data-testid=\"clip-property-timeline-start\"]')?.disabled || false") is False,
              "inspector re-enabled after unlock")
        _set_inspector(window, "timeline-start", "40")
        _wait(lambda: host.current_snapshot["revision"] == 4 and _stage(window).get("pending") == "false"
              and clip_v2().timeline_start == 40, "inspector edit after unlock is authoritative")
        _wait(lambda: (_inspector(window) or {}).get("timelineStart") == "40",
              "inspector displays committed timeline_start after unlock")
    finally:
        window.close(); _pump(250)


def test_react_track_enable_button_updates_preview_and_keeps_disabled_clip_editable(
        qapp, phase12_project: Project) -> None:
    window = TimelineWindow(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320)
    host = window.host
    def track_v3() -> object:
        return next(t for s in host._project.sequences for t in s.tracks if t.id == "track_v3")
    def clip_v3() -> object:
        return next(c for s in host._project.sequences for t in s.tracks for c in t.clips if c.id == "clip_v3")
    def preview_payload() -> dict:
        return json.loads(host.getPreview())
    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React timeline ready for track enabled")
        _js(window, """(()=>{const s=document.querySelector('#track-select');if(!s)return false;const set=Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set;set.call(s,'track_v3');s.dispatchEvent(new Event('change',{bubbles:true}));return true;})()""")
        _pump(120)
        # Select V3 green at frame 90 (top video row starts at ruler 38 + padding 4).
        _js(window, """(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=232+(90-Number(d.scrollFrame))*Number(d.pxPerFrame),y=70;const fire=t=>s.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+y,pointerId:71,pointerType:'mouse',isPrimary:true,button:0,buttons:t==='pointerup'?0:1}));fire('pointerdown');fire('pointerup');return true;})()""")
        _wait(lambda: _stage(window).get("selected") == "clip_v3" and _inspector(window) is not None,
              "clip_v3 selected before disabling its track")
        _wait(lambda: preview_payload().get("frame") == 90 and _preview_rgb(window)[1] > 140,
              "initial frame90 preview shows enabled V3 green")
        assert _js(window, """document.querySelector('button[aria-label="Disable selected track"]') !== null""") is True
        _js(window, """document.querySelector('button[aria-label="Disable selected track"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 2 and _stage(window).get("pending") == "false"
              and track_v3().enabled is False, "disable track authoritative commit")
        _wait(lambda: _dom(window).get("previewGeneration") == "2"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 2
              and host._formal_displayed_count >= 2, "formal preview generation 2 after disable")
        _wait(lambda: preview_payload().get("frame") == 90 and _preview_rgb(window)[2] > 200 and _preview_rgb(window)[0] < 70,
              "disabled V3 reveals blue V2 in real preview")
        ui = json.loads(_js(window, """JSON.stringify((()=>{
          const enable=document.querySelector('button[aria-label="Enable selected track"]');
          const select=document.querySelector('#track-select');
          const inp=document.querySelector('[data-testid="clip-property-timeline-start"]');
          const insp=document.querySelector('[data-testid="clip-inspector"]');
          return {enable:!!enable,pressed:enable?.getAttribute('aria-pressed')||'',option:select?.selectedOptions?.[0]?.textContent||'',
            inspectorLocked:insp?.classList.contains('is-locked')||false,inputDisabled:!!inp?.disabled};
        })())"""))
        assert ui["enable"] and ui["pressed"] == "true" and "OFF" in ui["option"]
        assert ui["inspectorLocked"] is False and ui["inputDisabled"] is False
        _set_inspector(window, "timeline-start", "80")
        _wait(lambda: host.current_snapshot["revision"] == 3 and _stage(window).get("pending") == "false"
              and clip_v3().timeline_start == 80 and track_v3().enabled is False,
              "disabled track remains editable through Inspector")
        _wait(lambda: _dom(window).get("previewGeneration") == "3"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 3
              and host._formal_displayed_count >= 3, "formal preview generation 3 after disabled-track edit")
        _wait(lambda: preview_payload().get("frame") == 90 and _preview_rgb(window)[2] > 200,
              "disabled V3 remains excluded after its clip moves to start80")
        _wait(lambda: (_inspector(window) or {}).get("timelineStart") == "80",
              "Inspector displays committed timeline_start on disabled track")
        _js(window, """document.querySelector('button[aria-label="Enable selected track"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 4 and _stage(window).get("pending") == "false"
              and track_v3().enabled is True, "enable track authoritative commit")
        _wait(lambda: _dom(window).get("previewGeneration") == "4"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 4
              and host._formal_displayed_count >= 4, "formal preview generation 4 after enable")
        _wait(lambda: preview_payload().get("frame") == 90 and _preview_rgb(window)[1] > 140 and _preview_rgb(window)[2] < 120,
              "enabled V3 returns green to real preview")
        enabled_ui = json.loads(_js(window, """JSON.stringify((()=>{const b=document.querySelector('button[aria-label="Disable selected track"]');const s=document.querySelector('#track-select');return {disable:!!b,pressed:b?.getAttribute('aria-pressed')||'',option:s?.selectedOptions?.[0]?.textContent||''};})())"""))
        assert enabled_ui["disable"] and enabled_ui["pressed"] == "false" and "OFF" not in enabled_ui["option"]
    finally:
        window.close(); _pump(250)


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
