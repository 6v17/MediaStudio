"""G6.6 real editing workflow acceptance: import, arrange, multi-move, transform, save/reopen, preview/export."""
from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import time

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QImage
import pytest

from mediastudio.core.project import Project
from mediastudio.core.project_lifecycle import add_track, create_blank_project
from mediastudio.ui.timeline_window import TimelineHost, TimelineWindow

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def _wait(predicate, label: str, timeout: float = 30.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        _pump(15)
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


_STAGE = """JSON.stringify((()=>{const s=document.querySelector('.timeline-stage');const d=s?.dataset||{};return {ready:d.ready||'',selected:d.selectedClip||'',selectedCount:Number(d.selectedCount||0),pending:d.pending||'',moveBlocked:d.moveBlocked||''};})())"""


def _stage(window: TimelineWindow) -> dict:
    return json.loads(_js(window, _STAGE) or "{}")


def _pointer(window: TimelineWindow, kind: str, frame: int, y: int, pointer_id: int,
             *, ctrl: bool = False, buttons: int = 0) -> None:
    code = (
        "(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;"
        f"const x=232+({frame}-Number(d.scrollFrame))*Number(d.pxPerFrame),y={y};"
        "s.dispatchEvent(new PointerEvent(" + json.dumps(kind) + ",{bubbles:true,cancelable:true,"
        "clientX:r.left+x,clientY:r.top+y,pointerId:" + str(pointer_id) + ",pointerType:'mouse',isPrimary:true,"
        "button:0,buttons:" + str(buttons) + ",ctrlKey:" + ("true" if ctrl else "false") + ",metaKey:false}));return true;})()"
    )
    assert _js(window, code) is True


def _set_inspector(window: TimelineWindow, field: str, value: str) -> None:
    selector = f'[data-testid="clip-property-{field}"]'
    code = (
        "(()=>{const e=document.querySelector(" + json.dumps(selector) + ");"
        "if(!e)return false;const set=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;"
        "set.call(e," + json.dumps(value) + ");e.dispatchEvent(new Event('input',{bubbles:true}));return true;})()"
    )
    assert _js(window, code) is True
    _pump(80)
    focus = (
        "(()=>{const e=document.querySelector(" + json.dumps(selector) + ");"
        "if(!e)return false;e.focus();e.blur();return true;})()"
    )
    assert _js(window, focus) is True


def _transform_fields(window: TimelineWindow) -> dict:
    return json.loads(_js(window, """JSON.stringify((()=>{const e=document.querySelector('[data-testid="clip-inspector"]');if(!e)return null;const v=n=>e.querySelector('[data-testid="clip-property-transform-'+n+'"]')?.value??null;return {x:v('x'),y:v('y'),width:v('width'),height:v('height')};})())""") or "null")


def _multi_text(window: TimelineWindow) -> str:
    return str(_js(window, """document.querySelector('[data-testid="clip-inspector-multi"]')?.textContent||''""") or "")


def _preview_pixel(window: TimelineWindow, fx: float, fy: float) -> tuple[int, int, int]:
    payload = json.loads(window.host.getPreview())
    image = QImage.fromData(base64.b64decode(payload["data_url"].split(",", 1)[1]), "PNG")
    color = image.pixelColor(int((image.width() - 1) * fx), int((image.height() - 1) * fy))
    return color.red(), color.green(), color.blue()


def _clip(project: Project, clip_id: str):
    return next(c for s in project.sequences for t in s.tracks for c in t.clips if c.id == clip_id)


def _track(project: Project, key: str):
    return next(t for t in project.active_sequence.tracks if t.id == key or t.name == key)


def _edit(host: TimelineHost, command: dict) -> None:
    rev = host.current_snapshot["revision"]
    result = json.loads(host.applyClipEdit(json.dumps({**command, "base_revision": rev, "playhead_frame": 0})))
    assert result["ok"] and result["changed"], (command, result)


def test_real_editing_workflow_import_arrange_group_move_transform_save_reopen_preview_export(
        qapp, tmp_path: Path) -> None:
    project_path = tmp_path / "workflow.project.json"
    out_path = tmp_path / "workflow_export.mp4"
    project = create_blank_project("G6.6 Workflow")
    sequence = project.active_sequence
    sequence.width = 320
    sequence.height = 180
    project.settings = replace(project.settings, width=320, height=180)
    project, v2_id = add_track(project, sequence.id, "video", "V2")
    project.save(project_path)

    # Import three real sample files through the production background import worker.
    setup = TimelineHost(project, base_dir=tmp_path, project_path=project_path, preview_width=320)
    try:
        sources = [SAMPLES / "v1_base.mp4", SAMPLES / "phase12" / "a1_blue_440.mp4", SAMPLES / "phase12" / "a2_green_660.mp4"]
        started = json.loads(setup.importFiles(json.dumps({"paths": [str(p) for p in sources]})))
        assert started["ok"] and started["state"] == "probing"
        _wait(lambda: not setup._import_busy and setup.getMediaImportStatus()
              and json.loads(setup.getMediaImportStatus()).get("state") == "done", "three real asset probes/import")
        import_status = json.loads(setup.getMediaImportStatus())
        assert import_status["counts"] == {"imported": 3, "duplicate": 0, "rejected": 0}
        assets = {a.name: a.id for a in setup._project.media_assets}
        assert {"v1_base", "a1_blue_440", "a2_green_660"} <= set(assets)
        tracks = {t.name: t.id for t in setup._project.active_sequence.tracks}
        # Arrange imported sources as a real editable project: base + two V2 clips + audio.
        _edit(setup, {"type": "addClip", "assetId": assets["v1_base"], "trackId": tracks["V1"], "timelineStart": 0, "newClipId": "wf_base"})
        _edit(setup, {"type": "trimClipEnd", "clipId": "wf_base", "timelineEnd": 90})
        _edit(setup, {"type": "addClip", "assetId": assets["a1_blue_440"], "trackId": tracks["V2"], "timelineStart": 0, "newClipId": "wf_blue"})
        _edit(setup, {"type": "trimClipEnd", "clipId": "wf_blue", "timelineEnd": 45})
        _edit(setup, {"type": "addClip", "assetId": assets["a2_green_660"], "trackId": tracks["V2"], "timelineStart": 55, "newClipId": "wf_green"})
        _edit(setup, {"type": "trimClipEnd", "clipId": "wf_green", "timelineEnd": 85})
        _edit(setup, {"type": "addClip", "assetId": assets["a1_blue_440"], "trackId": tracks["A1"], "timelineStart": 0, "newClipId": "wf_audio"})
        _edit(setup, {"type": "trimClipEnd", "clipId": "wf_audio", "timelineEnd": 90})
        saved = json.loads(setup.saveProject(""))
        assert saved["ok"]
        persisted = Project.load(project_path, check_files=True)
        assert persisted.active_sequence.duration_frames == 90
        assert len([c for t in persisted.active_sequence.tracks for c in t.clips]) == 4
        assert _clip(persisted, "wf_base").timeline_start == 0
        assert _clip(persisted, "wf_blue").timeline_start == 0
        assert _clip(persisted, "wf_green").timeline_start == 55
        assert _clip(persisted, "wf_audio").timeline_start == 0
    finally:
        setup.close()

    # Reopen the saved project through the production React/Qt window (formal Preview Worker).
    window = TimelineWindow(Project.load(project_path, check_files=True), base_dir=tmp_path, project_path=project_path,
                            playhead_frame=20, preview_width=320)
    host = window.host
    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React timeline ready after reopen")
        _wait(lambda: _dom(window).get("previewFrame") == "20" and int(_dom(window).get("previewAccepted", "0") or 0) >= 1,
              "reopened initial preview")
        # Select wf_blue (V2 top row y70) and Ctrl-click wf_green at frame70.
        _pointer(window, "pointerdown", 20, 70, 100, buttons=1)
        _pointer(window, "pointerup", 20, 70, 100)
        _wait(lambda: _stage(window).get("selected") == "wf_blue", "select wf_blue")
        _pointer(window, "pointerdown", 70, 70, 101, ctrl=True, buttons=1)
        _pointer(window, "pointerup", 70, 70, 101, ctrl=True)
        _wait(lambda: _stage(window).get("selected") == "wf_blue wf_green" and _stage(window).get("selectedCount") == 2
              and "2 CLIPS SELECTED" in _multi_text(window), "Ctrl multiselect on reopened project")
        # Group drag +5 as one moveClips command.
        _pointer(window, "pointerdown", 20, 70, 102, buttons=1)
        _pointer(window, "pointermove", 25, 70, 102, buttons=1)
        _pointer(window, "pointerup", 25, 70, 102)
        _wait(lambda: host.current_snapshot["revision"] == 2 and _stage(window).get("pending") == "false"
              and _clip(host._project, "wf_blue").timeline_start == 5
              and _clip(host._project, "wf_green").timeline_start == 60, "group move persisted in reopened formal host")
        # Toggle back to single Clip and edit x/y/width/height through the numeric Inspector.
        _pointer(window, "pointerdown", 70, 70, 103, ctrl=True, buttons=1)
        _pointer(window, "pointerup", 70, 70, 103, ctrl=True)
        _wait(lambda: _stage(window).get("selected") == "wf_blue" and _transform_fields(window) is not None,
              "single Clip transform Inspector after toggle-out")
        for field, value, revision in [
            ("transform-width", "0.5", 3), ("transform-x", "0.25", 4),
            ("transform-height", "0.5", 5), ("transform-y", "0.25", 6),
        ]:
            _set_inspector(window, field, value)
            _wait(lambda r=revision: host.current_snapshot["revision"] == r and _stage(window).get("pending") == "false",
                  f"workflow transform revision {revision}")
        assert _clip(host._project, "wf_blue").transform.to_dict() == {
            "x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5,
        }
        _wait(lambda: _dom(window).get("previewGeneration") == "6"
              and int(_dom(window).get("previewAccepted", "0") or 0) >= 6 and host._formal_displayed_count >= 6,
              "preview after workflow transform edits")
        _wait(lambda: _stage(window).get("pending") == "false", "formal host idle before workflow save")
        saved = json.loads(host.saveProject())
        assert saved["ok"] and not saved.get("deferred")
        disk = Project.load(project_path, check_files=True)
        assert _clip(disk, "wf_blue").transform.to_dict() == {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5}
        assert (_clip(disk, "wf_blue").timeline_start, _clip(disk, "wf_green").timeline_start) == (5, 60)
    finally:
        window.close(); _pump(250)

    # Reopen again: saved transform and timeline placement must survive, and UI shows it.
    window2 = TimelineWindow(Project.load(project_path, check_files=True), base_dir=tmp_path, project_path=project_path,
                             playhead_frame=20, preview_width=320)
    host2 = window2.host
    try:
        window2.show()
        _wait(lambda: _dom(window2).get("connection") == "connected" and _stage(window2).get("ready") == "true",
              "second reopen ready")
        _wait(lambda: _dom(window2).get("previewFrame") == "20" and int(_dom(window2).get("previewAccepted", "0") or 0) >= 1,
              "second reopen preview")
        assert host2.current_snapshot["revision"] == 1
        assert _clip(host2._project, "wf_blue").transform.to_dict() == {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5}
        _pointer(window2, "pointerdown", 20, 70, 110, buttons=1)
        _pointer(window2, "pointerup", 20, 70, 110)
        _wait(lambda: _stage(window2).get("selected") == "wf_blue" and _transform_fields(window2) is not None,
              "reopened transform Inspector shows saved transform")
        fields = _transform_fields(window2)
        assert fields == {"x": "0.25", "y": "0.25", "width": "0.5", "height": "0.5"}, fields
        center, corner = _preview_pixel(window2, 0.5, 0.5), _preview_pixel(window2, 0.12, 0.12)
        assert center[2] > 200 and corner[2] < 150, (center, corner)

        revision = host2.current_snapshot["revision"]
        started = json.loads(host2.exportMp4At(json.dumps({"path": str(out_path), "base_revision": revision})))
        assert started["ok"] and started["status"]["state"] == "running"
        status: dict = {}
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            _pump(50); status = json.loads(host2.getExportStatus())
            if status.get("state") not in ("running", "cancelling"):
                break
        assert status.get("state") == "done" and status.get("return_code") == 0, status
        assert out_path.is_file() and out_path.stat().st_size > 5000
        probe = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out_path)],
            capture_output=True, text=True, encoding="utf-8", check=True).stdout)
        video = next(s for s in probe["streams"] if s["codec_type"] == "video")
        assert (video["width"], video["height"], video["codec_name"]) == (320, 180, "h264")
        assert any(s["codec_type"] == "audio" and s["codec_name"] == "aac" for s in probe["streams"])
        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(out_path), "-vf", "select=eq(n\\,20)", "-frames:v", "1",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
        assert len(decoded) == 320 * 180 * 3
        def pixel(fx: float, fy: float) -> tuple[int, int, int]:
            x = int((320 - 1) * fx); y = int((180 - 1) * fy); i = (y * 320 + x) * 3
            return decoded[i], decoded[i + 1], decoded[i + 2]
        c, k = pixel(0.5, 0.5), pixel(0.12, 0.12)
        assert c[2] > 200 and k[2] < 150, (c, k)
    finally:
        window2.close(); _pump(250)


def test_formal_host_transform_constraint_rejection_rolls_back_group_preview(qapp, phase12_project: Project) -> None:
    project = deepcopy(phase12_project)
    from mediastudio.core.project import ClipTransform
    _clip(project, "clip_v2").transform = ClipTransform(x=0.25, y=0.25, width=0.5, height=0.5)
    project.validate()
    window = TimelineWindow(project, base_dir=ROOT / "samples/phase12", playhead_frame=75, preview_width=320)
    host = window.host
    try:
        window.show()
        _wait(lambda: _dom(window).get("connection") == "connected" and _stage(window).get("ready") == "true",
              "React ready for rejected transform batch")
        _pointer(window, "pointerdown", 75, 204, 120, buttons=1)
        _pointer(window, "pointerup", 75, 204, 120)
        _wait(lambda: _stage(window).get("selected") == "clip_v1", "select clip_v1")
        _pointer(window, "pointerdown", 75, 265, 121, ctrl=True, buttons=1)
        _pointer(window, "pointerup", 75, 265, 121, ctrl=True)
        _wait(lambda: _stage(window).get("selectedCount") == 2, "select clip_v1+clip_a1")
        # Frontend mirrors clip overlap/bounds/locked but not transform lower-coverage; this
        # group delta is accepted by the local preview, then rejected by the authoritative worker.
        _pointer(window, "pointerdown", 75, 204, 122, buttons=1)
        _pointer(window, "pointermove", 175, 204, 122, buttons=1)
        _wait(lambda: _js(window, """document.querySelector('.timeline-stage').dataset.interaction === 'true'""") is True,
              "preview shown before authoritative rejection")
        _pointer(window, "pointerup", 175, 204, 122)
        _wait(lambda: json.loads(_dom(window).get("revision") or "1") == 1
              and _stage(window).get("pending") == "false"
              and bool(_js(window, """document.querySelector('.error-toast')?.textContent||''""")),
              "formal rejection processed")
        error_text = str(_js(window, """document.querySelector('.error-toast')?.textContent||''""") or "")
        assert "transform_lower_layer_not_opaque" in error_text, error_text
        assert _clip(host._project, "clip_v1").timeline_start == 0
        assert _clip(host._project, "clip_a1").timeline_start == 0
        assert host.current_snapshot["revision"] == 1 and host.current_snapshot["history"]["undo_depth"] == 0
        assert _js(window, """document.querySelector('.timeline-stage').dataset.interaction === 'false'""") is True
        assert _js(window, """document.querySelector('.timeline-stage').dataset.pending === 'false'""") is True
        assert _stage(window).get("selectedCount") == 2
    finally:
        window.close(); _pump(250)


def test_move_clips_delta0_locked_requires_permission_and_unlocked_is_noop(phase12_project: Project) -> None:
    from mediastudio.core.editing import EditCommandError, apply_clip_edit
    command = {"type": "moveClips", "clipIds": ["clip_v2", "clip_v3"], "deltaFrames": 0}
    same, changed = apply_clip_edit(phase12_project, "seq_p12", command)
    assert changed is False and same is phase12_project
    locked = deepcopy(phase12_project)
    _track(locked, "track_v3").locked = True
    before = locked.to_json()
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(locked, "seq_p12", command)
    assert raised.value.code == "track_locked" and locked.to_json() == before
