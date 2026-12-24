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

from mediastudio.core.project import Clip, ClipTransform, Project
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


_STAGE_STATE = """JSON.stringify((()=>{const s=document.querySelector('.timeline-stage');const d=s?.dataset||{};return {ready:d.ready||'',selected:d.selectedClip||'',selectedCount:Number(d.selectedCount||0),moveBlocked:d.moveBlocked||'',pending:d.pending||'',px:Number(d.pxPerFrame||0),scrollFrame:Number(d.scrollFrame||0)};})())"""
_INSPECTOR_STATE = """JSON.stringify((()=>{const e=document.querySelector('[data-testid="clip-inspector"]');if(!e)return null;const v=n=>e.querySelector('[data-testid="clip-property-'+n+'"]')?.value??null;return {timelineStart:v('timeline-start'),sourceIn:v('source-in'),sourceOut:v('source-out'),alert:e.querySelector('[role="alert"]')?.textContent||''};})())"""
_TRANSFORM_INSPECTOR_STATE = """JSON.stringify((()=>{const e=document.querySelector('[data-testid="clip-inspector"]');if(!e)return null;const v=n=>e.querySelector('[data-testid="clip-property-transform-'+n+'"]')?.value??null;const x=e.querySelector('[data-testid="clip-property-transform-x"]');return {x:v('x'),y:v('y'),width:v('width'),height:v('height'),step:x?.getAttribute('step')||'',inputMode:x?.getAttribute('inputmode')||'',min:x?.getAttribute('min')||'',max:x?.getAttribute('max')||'',disabled:!!x?.disabled,invalid:x?.getAttribute('aria-invalid')||'',alert:e.querySelector('[role="alert"]')?.textContent||''};})())"""


def _stage(window: TimelineWindow) -> dict:
    return json.loads(_js(window, _STAGE_STATE) or "{}")


def _inspector(window: TimelineWindow) -> dict | None:
    return json.loads(_js(window, _INSPECTOR_STATE) or "null")


def _transform_inspector(window: TimelineWindow) -> dict | None:
    return json.loads(_js(window, _TRANSFORM_INSPECTOR_STATE) or "null")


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


def _pointer_event(window: TimelineWindow, kind: str, frame: int, y: int, pointer_id: int,
                   *, ctrl: bool = False, buttons: int = 0) -> bool:
    code = (
        "(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;"
        f"const x=232+({frame}-Number(d.scrollFrame))*Number(d.pxPerFrame),y={y};"
        "s.dispatchEvent(new PointerEvent(" + json.dumps(kind) + ",{bubbles:true,cancelable:true,"
        "clientX:r.left+x,clientY:r.top+y,pointerId:" + str(pointer_id) + ",pointerType:'mouse',isPrimary:true,"
        "button:0,buttons:" + str(buttons) + ",ctrlKey:" + ("true" if ctrl else "false") + ",metaKey:false}));return true;})()"
    )
    return bool(_js(window, code))


def _multi_inspector(window: TimelineWindow) -> dict | None:
    code = """JSON.stringify((()=>{const e=document.querySelector('[data-testid="clip-inspector-multi"]');if(!e)return null;return {text:e.textContent||'',stats:Array.from(e.querySelectorAll('.clip-inspector-multi-stats strong')).map(x=>x.textContent||'')};})())"""
    return json.loads(_js(window, code) or "null")


def _asset_placement(window: TimelineWindow) -> dict:
    code = """JSON.stringify((()=>{const a=document.querySelector('[data-testid="asset-add-at-playhead"]'),p=document.querySelector('[data-testid="asset-append"]'),n=document.querySelector('[data-testid="asset-placement-note"]');return {hasAdd:!!a,addDisabled:a?.disabled??null,addTitle:a?.title||'',appendDisabled:p?.disabled??null,appendTitle:p?.title||'',note:n?.textContent||''};})())"""
    return json.loads(_js(window, code) or "{}")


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


def test_react_transform_inspector_numeric_fields_are_authoritative_undoable_and_persisted(
        qapp, tmp_path: Path, phase12_project: Project) -> None:
    project_path = tmp_path / "transform-inspector.project.json"
    project = deepcopy(phase12_project)
    project.save(project_path)
    window = TimelineWindow(project, base_dir=BASE, project_path=project_path, playhead_frame=45, preview_width=320)
    host = window.host

    def clip() -> object:
        return next(c for s in host._project.sequences for t in s.tracks for c in t.clips if c.id == "clip_v2")

    def preview_pixel(fx: float, fy: float) -> tuple[int, int, int]:
        payload = json.loads(window.host.getPreview())
        image = QImage.fromData(base64.b64decode(payload["data_url"].split(",", 1)[1]), "PNG")
        color = image.pixelColor(int((image.width() - 1) * fx), int((image.height() - 1) * fy))
        return color.red(), color.green(), color.blue()

    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React timeline ready for transform inspector")
        _wait(lambda: _dom(window).get("previewFrame") == "45" and int(_dom(window).get("previewAccepted", "0") or 0) >= 1,
              "initial preview at frame45")
        initial_center = preview_pixel(0.5, 0.5)
        initial_corner = preview_pixel(0.12, 0.12)
        assert initial_center[2] > 200 and initial_corner[2] > 200  # V2 blue covers full frame before transform
        # Reuse the real canvas pointer path to select V2 Blue at frame 45
        # (V3 has not started yet, so the transformed V2 is visible).
        _js(window, """(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=232+(45-Number(d.scrollFrame))*Number(d.pxPerFrame),y=138;const fire=t=>s.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+y,pointerId:64,pointerType:'mouse',isPrimary:true,button:0,buttons:t==='pointerup'?0:1}));fire('pointerdown');fire('pointerup');return true;})()""")
        _wait(lambda: _stage(window).get("selected") == "clip_v2" and _transform_inspector(window) is not None,
              "ClipInspector transform fields appear after clip selection")
        state = _transform_inspector(window)
        assert state == {
            "x": "0", "y": "0", "width": "1", "height": "1",
            "step": "any", "inputMode": "decimal", "min": "0", "max": "1",
            "disabled": False, "invalid": "", "alert": "",
        }, state
        assert clip().transform.to_dict() == {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}

        for field, value, x, y, width, height, revision in [
            ("transform-width", "0.5", "0", "0", "0.5", "1", 2),
            ("transform-x", "0.25", "0.25", "0", "0.5", "1", 3),
            ("transform-height", "0.5", "0.25", "0", "0.5", "0.5", 4),
            ("transform-y", "0.25", "0.25", "0.25", "0.5", "0.5", 5),
        ]:
            _set_inspector(window, field, value)
            _wait(lambda r=revision: host.current_snapshot["revision"] == r and _stage(window).get("pending") == "false",
                  f"transform inspector {field} commit revision {revision}")
            assert clip().transform.to_dict() == {"x": float(x), "y": float(y), "width": float(width), "height": float(height)}
            _wait(lambda: (_transform_inspector(window) or {}).get(field.removeprefix("transform-")) == value,
                  f"transform inspector displays committed {field}")
        assert (_transform_inspector(window) or {})["x"] == "0.25"
        _wait(lambda: _dom(window).get("previewGeneration") == "5" and int(_dom(window).get("previewAccepted", "0") or 0) >= 5
              and host._formal_displayed_count >= 5, "formal preview caught up after transform inspector edits")
        # V2 blue is now a quarter-size rectangle over V1 base: center blue, corner no longer blue.
        assert preview_pixel(0.5, 0.5)[2] > 200
        final_corner = preview_pixel(0.12, 0.12)
        assert final_corner != initial_corner and final_corner[2] < initial_corner[2] - 50, (initial_corner, final_corner)

        # Out-of-canvas edit is rejected inline and does not reach Host state.
        before_json = host._project.to_json()
        _set_inspector(window, "transform-x", "0.8")
        _wait(lambda: "x + width must be at most 1" in ((_transform_inspector(window) or {}).get("alert") or ""),
              "out-of-canvas transform inline alert")
        state = _transform_inspector(window)
        assert state and state["invalid"] == "true" and state["x"] == "0.8"
        assert host.current_snapshot["revision"] == 5 and clip().transform.x == 0.25
        assert host._project.to_json() == before_json
        _set_inspector(window, "transform-x", "0.25")
        _wait(lambda: (_transform_inspector(window) or {}).get("alert") == "" and (_transform_inspector(window) or {}).get("invalid") == "",
              "valid transform value clears inline alert")
        assert host.current_snapshot["revision"] == 5

        # Real React Undo/Redo buttons use the existing authoritative history chain.
        def history_button_enabled(prefix: str) -> bool:
            state = json.loads(_js(window, """JSON.stringify((()=>{const b=document.querySelector('button[aria-label^="%s"]');return b?{disabled:b.disabled}:null;})())""" % prefix) or "null")
            return state == {"disabled": False}

        _wait(lambda: _dom(window).get("revision") == "5" and history_button_enabled("Undo"),
              "Undo button enabled after transform edits")
        _js(window, """document.querySelector('button[aria-label^="Undo"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 6 and _stage(window).get("pending") == "false"
              and clip().transform.to_dict() == {"x": 0.25, "y": 0.0, "width": 0.5, "height": 0.5},
              "Undo reverts the last transform edit (y only)")
        _wait(lambda: (_transform_inspector(window) or {}).get("y") == "0", "inspector shows Undo-restored y")
        _wait(lambda: _dom(window).get("previewGeneration") == "6" and int(_dom(window).get("previewAccepted", "0") or 0) >= 6
              and host._formal_displayed_count >= 6, "formal preview caught up after Undo")
        _wait(lambda: _dom(window).get("revision") == "6" and history_button_enabled("Redo"),
              "Redo button enabled after Undo")
        _js(window, """document.querySelector('button[aria-label^="Redo"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 7 and _stage(window).get("pending") == "false"
              and clip().transform.to_dict() == {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5},
              "Redo restores the transform edit")
        _wait(lambda: (_transform_inspector(window) or {}).get("y") == "0.25", "inspector shows Redo-restored y")
        assert host.current_snapshot["history"]["undo_depth"] == 4 and host.current_snapshot["history"]["redo_depth"] == 0

        _wait(lambda: _dom(window).get("previewGeneration") == "7" and int(_dom(window).get("previewAccepted", "0") or 0) >= 7
              and host._formal_displayed_count >= 7, "formal preview caught up after undo/redo")
        _wait(lambda: _stage(window).get("pending") == "false", "formal host idle before save")
        saved = json.loads(host.saveProject())
        assert saved["ok"] and not saved.get("deferred"), saved
        reloaded = Project.load(project_path, check_files=False)
        reloaded_clip = next(c for s in reloaded.sequences for t in s.tracks for c in t.clips if c.id == "clip_v2")
        assert reloaded_clip.transform == ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)
        assert host.current_snapshot["revision"] == 7
    finally:
        window.close(); _pump(250)


def test_react_transform_inspector_reads_existing_transform_and_reset_button_undoes(
        qapp, tmp_path: Path, phase12_project: Project) -> None:
    project_path = tmp_path / "reset-transform.project.json"
    project = deepcopy(phase12_project)
    preset = next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == "clip_v2")
    preset.transform = ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)
    project.validate()
    project.save(project_path)
    window = TimelineWindow(project, base_dir=BASE, project_path=project_path, playhead_frame=45, preview_width=320)
    host = window.host

    def clip() -> object:
        return next(c for s in host._project.sequences for t in s.tracks for c in t.clips if c.id == "clip_v2")

    def preview_pixel(fx: float, fy: float) -> tuple[int, int, int]:
        payload = json.loads(host.getPreview())
        image = QImage.fromData(base64.b64decode(payload["data_url"].split(",", 1)[1]), "PNG")
        color = image.pixelColor(int((image.width() - 1) * fx), int((image.height() - 1) * fy))
        return color.red(), color.green(), color.blue()

    def reset_state() -> dict | None:
        return json.loads(_js(window, """JSON.stringify((()=>{const b=document.querySelector('[data-testid="clip-transform-reset"]');return b?{disabled:b.disabled,text:b.textContent||'',aria:b.getAttribute('aria-label')||''}:null;})())""") or "null")

    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React timeline ready for reset transform inspector")
        _wait(lambda: _dom(window).get("previewFrame") == "45" and int(_dom(window).get("previewAccepted", "0") or 0) >= 1,
              "initial transformed preview")
        assert preview_pixel(0.5, 0.5)[2] > 200 and preview_pixel(0.12, 0.12)[2] < 150
        _js(window, """(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=232+(45-Number(d.scrollFrame))*Number(d.pxPerFrame),y=138;const fire=t=>s.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+y,pointerId:65,pointerType:'mouse',isPrimary:true,button:0,buttons:t==='pointerup'?0:1}));fire('pointerdown');fire('pointerup');return true;})()""")
        _wait(lambda: _stage(window).get("selected") == "clip_v2" and _transform_inspector(window) is not None,
              "Inspector appears for pre-transformed clip")
        state = _transform_inspector(window)
        assert state is not None and all(state[key] == value for key, value in {
            "x": "0.25", "y": "0.25", "width": "0.5", "height": "0.5", "disabled": False, "invalid": "", "alert": "",
        }.items()), state
        hint = _js(window, """document.querySelector('[data-testid="clip-inspector-transform-hint"]')?.textContent||''""")
        assert "Normalized 0" in hint and "X/Y = top-left" in hint and "W/H = size" in hint
        assert "Shrink W/H before moving X/Y" in hint
        button = reset_state()
        assert button == {"disabled": False, "text": "RESET TRANSFORM", "aria": "Reset transform to full frame"}, button
        assert clip().transform.to_dict() == {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5}

        _js(window, """document.querySelector('[data-testid="clip-transform-reset"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 2 and _stage(window).get("pending") == "false"
              and clip().transform.to_dict() == {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0},
              "Reset Transform commits full-frame identity")
        _wait(lambda: (_transform_inspector(window) or {}).get("width") == "1"
              and (_transform_inspector(window) or {}).get("height") == "1"
              and (_transform_inspector(window) or {}).get("x") == "0"
              and (_transform_inspector(window) or {}).get("y") == "0", "Inspector displays reset identity fields")
        _wait(lambda: (reset_state() or {}).get("disabled") is True, "Reset Transform disabled at identity")
        _wait(lambda: _dom(window).get("previewGeneration") == "2" and int(_dom(window).get("previewAccepted", "0") or 0) >= 2
              and host._formal_displayed_count >= 2, "formal preview caught up after Reset Transform")
        assert preview_pixel(0.5, 0.5)[2] > 200 and preview_pixel(0.12, 0.12)[2] > 200

        _wait(lambda: _dom(window).get("revision") == "2", "React revision2 after Reset Transform")
        _js(window, """document.querySelector('button[aria-label^="Undo"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 3 and _stage(window).get("pending") == "false"
              and clip().transform.to_dict() == {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5},
              "Undo restores pre-Reset transform")
        _wait(lambda: (_transform_inspector(window) or {}).get("width") == "0.5"
              and (_transform_inspector(window) or {}).get("height") == "0.5", "Inspector displays Undo-restored transform")
        _wait(lambda: (reset_state() or {}).get("disabled") is False, "Reset Transform enabled again after Undo")
        _wait(lambda: _dom(window).get("previewGeneration") == "3" and int(_dom(window).get("previewAccepted", "0") or 0) >= 3
              and host._formal_displayed_count >= 3, "formal preview caught up after Reset Undo")
        assert preview_pixel(0.12, 0.12)[2] < 150
        assert host.current_snapshot["revision"] == 3
    finally:
        window.close(); _pump(250)


def test_react_ctrl_multiselect_group_drag_summary_history_and_collapse(qapp, phase12_project: Project) -> None:
    window = TimelineWindow(deepcopy(phase12_project), base_dir=BASE, playhead_frame=75, preview_width=320)
    host = window.host

    def clip(clip_id: str) -> object:
        return next(c for s in host._project.sequences for t in s.tracks for c in t.clips if c.id == clip_id)

    def history_button_enabled(prefix: str) -> bool:
        state = json.loads(_js(window, """JSON.stringify((()=>{const b=document.querySelector('button[aria-label^="%s"]');return b?{disabled:b.disabled}:null;})())""" % prefix) or "null")
        return state == {"disabled": False}

    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React timeline ready for multiselect")
        _wait(lambda: _dom(window).get("previewFrame") == "75" and int(_dom(window).get("previewAccepted", "0") or 0) >= 1,
              "initial preview at frame75")
        # Plain click single-selects V2 at frame75 (V2 row y=138).
        _pointer_event(window, "pointerdown", 75, 138, 80, buttons=1)
        _pointer_event(window, "pointerup", 75, 138, 80)
        _wait(lambda: _stage(window).get("selected") == "clip_v2" and _stage(window).get("selectedCount") == 1
              and _inspector(window) is not None, "plain single selection of clip_v2")
        # Ctrl-click toggles V3 at frame75 (top video row y=70) into selection.
        _pointer_event(window, "pointerdown", 75, 70, 81, ctrl=True, buttons=1)
        _pointer_event(window, "pointerup", 75, 70, 81, ctrl=True)
        _wait(lambda: _stage(window).get("selected") == "clip_v2 clip_v3" and _stage(window).get("selectedCount") == 2
              and _multi_inspector(window) is not None, "Ctrl-click multi selection and summary")
        assert _inspector(window) is None
        assert _js(window, """document.querySelector('[data-testid="clip-property-transform-x"]') === null""") is True
        summary = _multi_inspector(window)
        assert summary is not None and summary["stats"] == ["2", "180f", "f30-150"], summary
        assert "2 CLIPS SELECTED" in summary["text"]
        assert host.current_snapshot["revision"] == 1

        # Group drag body of V2 by +10 frames: plain pointerdown on an already-selected
        # clip preserves the group until pointerup; one moveClips command is submitted.
        _pointer_event(window, "pointerdown", 75, 138, 82, buttons=1)
        _pointer_event(window, "pointermove", 85, 138, 82, buttons=1)
        _wait(lambda: host.current_snapshot["revision"] == 1
              and _js(window, """document.querySelector('.timeline-stage').dataset.interaction === 'true'""") is True,
              "group drag preview without authority mutation")
        assert clip("clip_v2").timeline_start == 30 and clip("clip_v3").timeline_start == 60
        _pointer_event(window, "pointerup", 85, 138, 82)
        _wait(lambda: host.current_snapshot["revision"] == 2 and _stage(window).get("pending") == "false"
              and clip("clip_v2").timeline_start == 40 and clip("clip_v3").timeline_start == 70,
              "one group-drag moveClips commit")
        assert _stage(window).get("selectedCount") == 2
        assert host.current_snapshot["history"] == {
            "undo_depth": 1, "redo_depth": 0, "can_undo": True, "can_redo": False,
        }
        _wait(lambda: _dom(window).get("previewGeneration") == "2"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 2 and host._formal_displayed_count >= 2,
              "formal preview generation2 after group move")

        _wait(lambda: history_button_enabled("Undo"), "Undo button enabled after group move")
        _js(window, """document.querySelector('button[aria-label^="Undo"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 3 and _stage(window).get("pending") == "false"
              and clip("clip_v2").timeline_start == 30 and clip("clip_v3").timeline_start == 60,
              "Undo restores all clips as one group")
        assert _stage(window).get("selectedCount") == 2
        _wait(lambda: _dom(window).get("previewGeneration") == "3"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 3 and host._formal_displayed_count >= 3,
              "formal preview generation3 after group Undo")
        _wait(lambda: history_button_enabled("Redo"), "Redo button enabled after group Undo")
        _js(window, """document.querySelector('button[aria-label^="Redo"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 4 and _stage(window).get("pending") == "false"
              and clip("clip_v2").timeline_start == 40 and clip("clip_v3").timeline_start == 70,
              "Redo restores all clips")
        _wait(lambda: _dom(window).get("previewGeneration") == "4"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 4 and host._formal_displayed_count >= 4,
              "formal preview generation4 after group Redo")

        # Ctrl-click toggles V3 out: the original single-clip editable Inspector returns.
        _pointer_event(window, "pointerdown", 75, 70, 83, ctrl=True, buttons=1)
        _pointer_event(window, "pointerup", 75, 70, 83, ctrl=True)
        _wait(lambda: _stage(window).get("selected") == "clip_v2" and _stage(window).get("selectedCount") == 1
              and _multi_inspector(window) is None and _inspector(window) is not None,
              "Ctrl-click toggles out and restores single Clip Inspector")
        assert (_inspector(window) or {}).get("timelineStart") == "40"
    finally:
        window.close(); _pump(250)


def test_react_group_drag_collision_blocked_preview_does_not_commit_or_move(qapp, phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    track = next(t for t in project.active_sequence.tracks if t.id == "track_v2")
    track.clips.append(Clip(id="late_blocker", name="", asset_id="asset_a1", timeline_start=180, source_in=0, source_out=30))
    project.validate()
    window = TimelineWindow(project, base_dir=BASE, playhead_frame=75, preview_width=320)
    host = window.host
    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React timeline ready for blocked group drag")
        _pointer_event(window, "pointerdown", 75, 138, 90, buttons=1)
        _pointer_event(window, "pointerup", 75, 138, 90)
        _wait(lambda: _stage(window).get("selected") == "clip_v2", "select clip_v2 for blocked drag")
        _pointer_event(window, "pointerdown", 75, 70, 91, ctrl=True, buttons=1)
        _pointer_event(window, "pointerup", 75, 70, 91, ctrl=True)
        _wait(lambda: _stage(window).get("selectedCount") == 2 and _multi_inspector(window) is not None,
              "select clip_v2+clip_v3 for collision drag")
        # +40 frames would move clip_v2 right edge from 150 to 190, overlapping the
        # unselected late_blocker [180,210). The strict group delta must not be changed.
        _pointer_event(window, "pointerdown", 75, 138, 92, buttons=1)
        _pointer_event(window, "pointermove", 115, 138, 92, buttons=1)
        _wait(lambda: _stage(window).get("moveBlocked") == "true", "group drag blocked preview state")
        assert _js(window, """document.querySelector('[data-testid="move-blocked"]')?.textContent||''""") == "MOVE BLOCKED · no change committed"
        assert host.current_snapshot["revision"] == 1 and host.current_snapshot["history"]["undo_depth"] == 0
        assert clip_timeline_start(host, "clip_v2") == 30 and clip_timeline_start(host, "clip_v3") == 60
        assert clip_timeline_start(host, "late_blocker") == 180
        _pointer_event(window, "pointerup", 115, 138, 92)
        _wait(lambda: _js(window, """document.querySelector('.timeline-stage').dataset.interaction === 'false'""") is True,
              "blocked preview cancels to base on pointerup")
        assert _stage(window).get("moveBlocked") == "true" and _stage(window).get("selectedCount") == 2
        assert host.current_snapshot["revision"] == 1 and host.current_snapshot["history"]["undo_depth"] == 0
        assert clip_timeline_start(host, "clip_v2") == 30 and clip_timeline_start(host, "clip_v3") == 60
        # Next plain click clears the blocked marker, collapses group to single, and restores Inspector.
        _pointer_event(window, "pointerdown", 75, 138, 93, buttons=1)
        _pointer_event(window, "pointerup", 75, 138, 93)
        _wait(lambda: _stage(window).get("selected") == "clip_v2" and _stage(window).get("moveBlocked") == "false"
              and _stage(window).get("selectedCount") == 1 and _inspector(window) is not None,
              "next click clears blocked state and collapses to single selection")
    finally:
        window.close(); _pump(250)


def clip_timeline_start(host, clip_id: str) -> int:
    return next(c.timeline_start for s in host._project.sequences for t in s.tracks for c in t.clips if c.id == clip_id)


def test_react_asset_library_add_at_playhead_and_append(qapp, phase12_project: Project) -> None:
    window = TimelineWindow(deepcopy(phase12_project), base_dir=BASE, playhead_frame=150, preview_width=320)
    host = window.host

    def all_clips() -> list[tuple[str, str, str, int, str]]:
        result = []
        for sequence in host._project.sequences:
            for track in sequence.tracks:
                for clip in track.clips:
                    result.append((clip.id, track.id, clip.asset_id, clip.timeline_start, clip.name))
        return result

    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React timeline ready for asset placement")
        _js(window, """document.querySelector('button[aria-label="Toggle media library"]')?.click();true""")
        _wait(lambda: _js(window, """document.querySelector('[data-testid="asset-library"]') !== null""") is True,
              "asset library opened")
        assert _asset_placement(window)["hasAdd"] is False
        _js(window, """document.querySelector('button[aria-label="Select asset Green 660"]')?.click();true""")
        _wait(lambda: _asset_placement(window).get("hasAdd") is True, "selected asset shows placement controls")
        place = _asset_placement(window)
        assert place["addDisabled"] is False and place["appendDisabled"] is False, place
        assert "Playhead -> V2 @ f150" in place["note"] and "Append -> V1 @ f240" in place["note"], place
        assert "frame 150 on V2" in place["addTitle"] and "end frame 240 on V1" in place["appendTitle"], place
        before_ids = {clip_id for clip_id, *_ in all_clips()}
        assert host.current_snapshot["revision"] == 1
        _js(window, """document.querySelector('[data-testid="asset-add-at-playhead"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 2 and _stage(window).get("pending") == "false"
              and len(all_clips()) == len(before_ids) + 1, "Add at Playhead commit")
        after_add = [entry for entry in all_clips() if entry[0] not in before_ids]
        assert len(after_add) == 1
        clip_id, track_id, asset_id, timeline_start, _name = after_add[0]
        assert (track_id, asset_id, timeline_start) == ("track_v2", "asset_a2", 150)
        assert host.current_snapshot["history"] == {
            "undo_depth": 1, "redo_depth": 0, "can_undo": True, "can_redo": False,
        }
        # After the add, V2 is occupied at playhead150; placement recalculates to V3,
        # and Append continues at the new sequence end (390) on the longest track V2.
        _wait(lambda: "Playhead -> V3 @ f150" in _asset_placement(window).get("note", "")
              and "Append -> V2 @ f390" in _asset_placement(window).get("note", ""),
              "placement targets updated after Add at Playhead")
        place = _asset_placement(window)
        assert place["addDisabled"] is False and place["appendDisabled"] is False
        ids_after_add = {entry[0] for entry in all_clips()}
        _js(window, """document.querySelector('[data-testid="asset-append"]')?.click();true""")
        _wait(lambda: host.current_snapshot["revision"] == 3 and _stage(window).get("pending") == "false"
              and len(all_clips()) == len(ids_after_add) + 1, "Append commit")
        appended = [entry for entry in all_clips() if entry[0] not in ids_after_add]
        assert len(appended) == 1
        assert appended[0][1:4] == ("track_v2", "asset_a2", 390), appended
        assert host.current_snapshot["history"] == {
            "undo_depth": 2, "redo_depth": 0, "can_undo": True, "can_redo": False,
        }
        assert host._project.active_sequence.duration_frames == 630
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
