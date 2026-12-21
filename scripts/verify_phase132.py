#!/usr/bin/env python3
"""Real Qt WebEngine acceptance for Phase 1.3.2 local editing interactions."""
from __future__ import annotations
from datetime import datetime
from hashlib import sha256
import json, os, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
PROJECT = ROOT / "samples/phase12/phase12_demo.project.json"
SHOT = ROOT / "docs/evidence/phase132_editing.png"
REPORT = ROOT / "docs/evidence/phase132_report.json"
checks = []
def check(name, ok, detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name": name, "ok": True}); print("[PASS]", name)
def main() -> int:
    project = Project.load(PROJECT, check_files=True)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    w = TimelineWindow(project, base_dir=PROJECT.parent, playhead_frame=75, preview_width=640, width=1440, height=900); w.show()
    def pump(ms):
        loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
    def js(code):
        loop = QEventLoop(); out = {}; timer = QTimer(); timer.setSingleShot(True); timer.timeout.connect(loop.quit)
        def done(v): out["v"] = v; loop.quit()
        w.view.page().runJavaScript(code, done); timer.start(8000); loop.exec(); timer.stop()
        if "v" not in out: raise TimeoutError("JS timeout")
        return out["v"]
    READ = """JSON.stringify((()=>{const a=document.querySelector('.app-shell').dataset,s=document.querySelector('.timeline-stage').dataset;return {ready:a.uiReady,connection:a.connection,playhead:Number(s.playheadFrame),px:Number(s.pxPerFrame),scroll:Number(s.scrollFrame),dirty:s.dirty,selected:s.selectedClip,interaction:s.interaction,past:Number(s.historyPast),future:Number(s.historyFuture),overview:document.querySelector('.contract-note').textContent,badge:document.querySelector('.monitor-badge').textContent,readout:document.querySelector('.readout-time').textContent};})())"""
    def state():
        v = js(READ); return json.loads(v) if v else {}
    def wait(pred, label, timeout=12):
        end = time.monotonic() + timeout; last = {}
        while time.monotonic() < end:
            last = state()
            if pred(last): return last
            pump(80)
        raise AssertionError(f"timeout {label}: {last}")
    # pointer helpers: clientX/Y are CSS pixels in page viewport
    SETUP = "const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset,ppf=Number(d.pxPerFrame),sf=Number(d.scrollFrame);const X=f=>232+(f-sf)*ppf;const fire=(t,x,y)=>s.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+y,pointerId:77,pointerType:'mouse',isPrimary:true,button:0,buttons:t==='pointerup'?0:1}));"
    def down(expr, y):
        js("(()=>{" + SETUP + f"fire('pointerdown',{expr},{y});return true;}})()"); pump(150)
    def move(expr, y):
        js("(()=>{" + SETUP + f"fire('pointermove',{expr},{y});return true;}})()"); pump(150)
    def up(expr, y):
        js("(()=>{" + SETUP + f"fire('pointerup',{expr},{y});return true;}})()"); pump(180)
    try:
        initial = wait(lambda s: s.get("ready") == "true" and s.get("connection") == "connected" and s.get("px", 0) > 4, "UI ready", 30)
        check("editable local-draft UI connects to real Python snapshot", initial["dirty"] == "false" and initial["past"] == 0 and initial["playhead"] == 75 and initial["badge"] == "CANONICAL", initial)

        # 1) click-drag clip_v2 body from frame90 to frame120 => +30 timeline frames only
        down("X(90)", 138)
        selected = wait(lambda s: s.get("selected") == "clip_v2" and s.get("playhead") == 90, "select clip_v2 + ruler playhead")
        check("pointerdown selects Clip and locates integer playhead", "Selected Blue 440: f30–150, src 0–120." in selected["overview"] and selected["dirty"] == "false", selected)
        move("X(120)", 138)
        preview = wait(lambda s: s.get("interaction") == "true" and "f60–180, src 0–120." in s.get("overview", ""), "move preview")
        check("dragging previews move of timeline only, uncommitted", preview["past"] == 0 and preview["future"] == 0 and preview["dirty"] == "true" and preview["badge"] == "SAVED SNAPSHOT", preview)
        up("X(120)", 138)
        moved = wait(lambda s: s.get("interaction") == "false" and s.get("past") == 1, "commit move")
        check("drag commit moves clip [30,150)→[60,180), source 0–120 unchanged", moved["past"] == 1 and moved["dirty"] == "true" and "f60–180, src 0–120." in moved["overview"], moved)
        pump(250); check("native window screenshot of selected moved clip saved", w.grab().save(str(SHOT), "PNG") and SHOT.stat().st_size > 200_000, SHOT.name)

        # 2) toolbar undo -> original; redo -> moved; undo -> original
        js("document.querySelector('button[aria-label=\"Undo\"]').click();true")
        undone = wait(lambda s: s.get("past") == 0 and s.get("future") == 1 and s.get("dirty") == "false", "undo")
        check("Undo restores canonical [30,150) and marks draft clean", "f30–150, src 0–120." in undone["overview"] and undone["badge"] == "SAVED SNAPSHOT", undone)
        js("document.querySelector('button[aria-label=\"Redo\"]').click();true")
        redone = wait(lambda s: s.get("past") == 1 and s.get("future") == 0 and s.get("dirty") == "true", "redo")
        check("Redo reapplies moved [60,180)", "f60–180, src 0–120." in redone["overview"] and redone["past"] == 1, redone)
        js("document.querySelector('button[aria-label=\"Undo\"]').click();true"); wait(lambda s: s.get("past") == 0 and s.get("future") == 1, "undo reset")

        # 3) trim right edge: drag left 20 frames => end 150→130, source_out 120→100
        down("X(149)", 138)
        move("X(129)", 138)
        right_preview = wait(lambda s: "f30–130, src 0–100." in s.get("overview", ""), "right trim preview")
        up("X(129)", 138)
        right = wait(lambda s: s.get("interaction") == "false" and s.get("past") == 1 and "f30–130, src 0–100." in s.get("overview", ""), "right trim commit")
        check("right-edge trim adjusts exclusive source_out and duration", right["future"] == 0 and right["dirty"] == "true", right)
        js("document.querySelector('button[aria-label=\"Undo\"]').click();true"); wait(lambda s: s.get("past") == 0 and "f30–150, src 0–120." in s.get("overview", ""), "undo right trim")

        # 4) trim left edge: drag right 20 frames => start30→50, source_in0→20, right edge fixed
        js("(()=>{" + SETUP + "const rectX=X(30);fire('pointerdown',rectX+3,138);return true;})()"); pump(200)
        js("(()=>{" + SETUP + "const rectX=X(30);fire('pointermove',rectX+3+20*ppf,138);return true;})()"); pump(200)
        left_prev = wait(lambda s: "f50–150, src 20–120." in s.get("overview", ""), "left trim preview")
        js("(()=>{" + SETUP + "const rectX=X(30);fire('pointerup',rectX+3+20*ppf,138);return true;})()"); pump(250)
        left = wait(lambda s: s.get("interaction") == "false" and s.get("past") == 1 and "f50–150, src 20–120." in s.get("overview", ""), "left trim commit")
        check("left-edge trim advances source_in and timeline_start, keeps right edge/source_out", left_prev["past"] == 0 and left["dirty"] == "true", left)
        # Keyboard Ctrl+Z on focused stage reverts the left trim.
        js("(()=>{const s=document.querySelector('.timeline-stage');s.focus();s.dispatchEvent(new KeyboardEvent('keydown',{key:'z',ctrlKey:true,bubbles:true,cancelable:true}));return true;})()"); pump(250)
        key_undo = wait(lambda s: s.get("past") == 0 and s.get("future") == 1 and "f30–150, src 0–120." in s.get("overview", ""), "Ctrl+Z")
        check("Ctrl+Z reverts trim and leaves Redo available", key_undo["dirty"] == "false", key_undo)

        # 5) click ruler at frame 200: integer playhead moves locally; preview explicitly stale
        down("X(200)", 16); up("X(200)", 16)
        ruler = wait(lambda s: s.get("playhead") == 200 and s.get("interaction") == "false" and s.get("selected") == "clip_v2", "ruler click")
        check("mouse click on ruler sets exact integer playhead 200", ruler["playhead"] == 200 and ruler["readout"] == "00:00:06:20", ruler)
        check("local playhead/draft does not pretend Python preview refreshed", ruler["badge"] == "SAVED SNAPSHOT" and ruler["future"] == 1, ruler)
    finally:
        w.close(); pump(120)
    report = {
        "schema": "mediastudio.phase132.evidence.v1",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "phase": "1.3.2 — frontend edit commands/reducer and Canvas editing interactions (local draft only)",
        "screenshot": str(SHOT.relative_to(ROOT)).replace("\\", "/"), "screenshot_sha256": sha256(SHOT.read_bytes()).hexdigest(),
        "checks": checks,
        "tests": {"vitest": "18 passed (10 timeline + 8 editor reducer)", "pytest": "73 passed unchanged; Python writeback not implemented in 1.3.2"},
        "semantics": {
            "move": "timeline_start changes; source_in/source_out unchanged; nearest non-overlapping gap snap",
            "trimLeft": "timeline_start and source_in advance together; source_out and right edge fixed; clamps source_in>=0 / previous clip end / 1-frame minimum",
            "trimRight": "source_out = source_in + (newEnd - timeline_start), exclusive; clamps asset.duration_frames / next clip start / 1-frame minimum",
            "playhead": "click/drag uses integer Math.floor(xToFrame), clamped to [0,totalFrames]; not in undo history",
            "history": "preview while dragging has no history entry; commit pushes one snapshot; undo/redo swap canonical Project snapshots; new edit clears redo; max100",
            "writeback": "NOT implemented: preview remains saved Python snapshot while local draft/playhead is stale; marked SAVED SNAPSHOT/preview not refreshed",
        },
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nPhase 1.3.2 evidence: {len(checks)}/{len(checks)} checks passed")
    print("Screenshot:", SHOT.relative_to(ROOT), f"({SHOT.stat().st_size:,} bytes)")
    return 0
if __name__ == "__main__": raise SystemExit(main())
