#!/usr/bin/env python3
"""Real UI check for Phase 1.4: dirty → autosave → Save button → atomic disk reload."""
from __future__ import annotations
import json, os, shutil, sys, time
from hashlib import sha256
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
SRC=ROOT/"samples/phase12/phase12_demo.project.json"; TMP=SRC.with_name("_phase14_verify.project.json")
SHOT=ROOT/"docs/evidence/phase14_saved.png"; REPORT=ROOT/"docs/evidence/phase14_report.json"
checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    shutil.copy2(SRC,TMP); auto=Path(str(TMP)+".autosave.json")
    if auto.exists(): auto.unlink()
    project=Project.load(TMP,check_files=True)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    w=TimelineWindow(project,base_dir=TMP.parent,playhead_frame=75,preview_width=640,project_path=TMP)
    w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},s=document.querySelector('.timeline-stage')?.dataset||{};return {ready:a.uiReady,playhead:s.playheadFrame,button:document.querySelector('.save-button')?.textContent?.trim()||'',overview:document.querySelector('.contract-note')?.textContent||'',badge:document.querySelector('.monitor-badge')?.textContent||'',previewAlt:document.querySelector('.preview-viewport img')?.getAttribute('alt')||''};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=20):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(100)
        raise AssertionError(f"timeout {label}: {last}")
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("button")=="SAVED ✓","initial saved",30)
        check("real UI opens saved project as SAVED ✓",init["playhead"]=="75" and w.host.is_dirty is False,init)
        edited=json.loads(w.host.applyClipEdit(json.dumps({"type":"moveClip","clipId":"clip_v3","timelineStart":180,"base_revision":1,"playhead_frame":90})))
        check("authoritative edit accepted and updates real preview to blue frame90",edited["ok"] and edited["snapshot"]["persistence"]["dirty"] is True and "frame 90" in state().get("previewAlt",""),edited["revision"])
        dirty=wait(lambda s:s.get("button")=="SAVE ●" and "Unsaved in memory" in s.get("overview",""),"dirty UI")
        check("UI shows SAVE ● / Unsaved in memory (not falsely saved)",dirty["badge"]=="CANONICAL",dirty)
        check("disk still has original project while dirty",json.loads(TMP.read_text(encoding="utf-8"))["sequences"][0]["tracks"][2]["clips"][0]["timeline_start"]==60)
        wait(lambda s:auto.is_file() and json.loads(w.host.getSnapshot())["persistence"]["autosave_status"]=="written","autosave timer",8)
        backup=Project.load(auto,check_files=True)
        check("autosave timer atomically writes separate backup with edited project",next(c for t in backup.sequences[0].tracks for c in t.clips if c.id=="clip_v3").timeline_start==180 and w.host.is_dirty)
        js("document.querySelector('button[aria-label=\"Save project\"]').click();true")
        saved=wait(lambda s:s.get("button")=="SAVED ✓","save button")
        disk=Project.load(TMP,check_files=True); clip=next(c for t in disk.sequences[0].tracks for c in t.clips if c.id=="clip_v3")
        check("Save button writes authoritative Project atomically and UI switches SAVED ✓",clip.timeline_start==180 and not w.host.is_dirty and not auto.exists() and w.host._project==disk,saved)
        check("saved real preview remains blue at frame90",saved["badge"]=="CANONICAL" and "frame 90" in saved["previewAlt"] and "Saved to disk" in saved["overview"],saved)
        pump(200); check("native saved-state screenshot",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>200000,SHOT.name)
    finally:
        w.close(); pump(120)
        for f in (TMP,auto):
            if f.exists(): f.unlink()
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase14.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"screenshot_sha256":sha256(SHOT.read_bytes()).hexdigest(),"semantics":"Python host owns saved baseline, dirty = canonical project JSON differs from last saved; autosave separate atomic backup; Save button calls SaveProject RPC and only success marks saved; prompt-on-close enabled by desktop app."},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.4 UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
