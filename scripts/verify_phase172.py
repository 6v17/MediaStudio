#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.7.2: Import button → (mocked native dialog return) → background probe → feedback → authority → Save."""
from __future__ import annotations
import json, os, shutil, subprocess, sys, time
from dataclasses import replace
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtWidgets import QApplication,QFileDialog
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
SCRATCH=ROOT/".cache/phase172"; SCRATCH.mkdir(parents=True,exist_ok=True)
PROJECT=SCRATCH/"verify.project.json"; NEW=SCRATCH/"imported_clip.mp4"; WAV=SCRATCH/"tone.wav"; PNG=SCRATCH/"still.png"; AUTO=Path(str(PROJECT)+".autosave.json")
REPORT=ROOT/"docs/evidence/phase172_report.json"; SHOT=ROOT/"docs/evidence/phase172_import_panel.png"
checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    for stale in (PROJECT,AUTO):
        if stale.exists(): stale.unlink()
    original_project_path=ROOT/"samples/phase12/phase12_demo.project.json"
    original_project=Project.load(original_project_path,check_files=True)
    original_project.media_assets=[replace(a,path=str((original_project_path.parent/a.path).resolve())) for a in original_project.media_assets]
    original_project.save(PROJECT)
    shutil.copy2(ROOT/"samples/phase12/a1_blue_440.mp4",NEW)
    subprocess.run(["ffmpeg","-y","-v","error","-f","lavfi","-i","sine=duration=0.4",str(WAV)],check=True)
    subprocess.run(["ffmpeg","-y","-v","error","-f","lavfi","-i","color=c=orange:s=64x64:d=1","-frames:v","1",str(PNG)],check=True)
    project=Project.load(PROJECT,check_files=True)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    calls=[]
    original_dialog=QFileDialog.getOpenFileNames
    def fake_dialog(*args,**kwargs): calls.append(args); return [str(NEW),str(NEW),str(WAV),str(PNG)],"Video files"
    QFileDialog.getOpenFileNames=staticmethod(fake_dialog)
    w=TimelineWindow(project,base_dir=PROJECT.parent,playhead_frame=75,preview_width=320,project_path=PROJECT); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},p=document.querySelector('[data-testid=\"import-panel\"]');return {ready:a.uiReady,connection:a.connection,revision:a.revision,clips:Number(document.querySelector('.timeline-stage')?.dataset.clipCount||0),saved:document.querySelector('.save-button')?.textContent?.trim()||'',importButton:document.querySelector('.import-button')?.textContent?.trim()||'',panel:p?p.textContent.replace(/\\s+/g,' ').trim():'',panelItems:p?[...p.querySelectorAll('.import-item')].map(x=>x.textContent.replace(/\\s+/g,' ').trim()):[],panelRows:p?p.querySelectorAll('.import-item').length:0};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=20):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(80)
        raise AssertionError(f"timeout {label}: {last}; hostbusy={w.host._import_busy} status={w.host._import_status}")
    try:
        init=wait(lambda s:s.get("ready")=="true" and "Import media" in s.get("importButton","") and s.get("saved")=="SAVED ✓","ready",30)
        check("real UI exposes Import media button and saved initial authority",init["revision"]=="1" and init["clips"]==5,init)
        js("document.querySelector('.import-button').click();true")
        done=wait(lambda s:"Import complete" in s.get("panel","") and s.get("importButton","").find("Import media")>=0,"import done",30)
        check("native Qt multi-select dialog was invoked from React Import button",len(calls)==1 and any("*.mp4" in str(x) for x in calls[0]),(calls,))
        text=done["panel"]
        check("feedback panel lists success/duplicate/rejected reasons",done["panelRows"]==4 and "1 imported" in text and "1 duplicate" in text and "2 rejected" in text and "unsupported_audio" in text and "unsupported_image" in text,done["panelItems"])
        check("background import result adopted into authority revision2, no Clip created",w.host.current_snapshot["revision"]==2 and len(w.host._project.media_assets)==4 and done["clips"]==5 and w.host._import_busy is False,(w.host.current_snapshot["revision"],len(w.host._project.media_assets)))
        check("UI shows unsaved imported library and Save available",done["saved"]=="SAVE ●",done["saved"])
        asset=w.host._project.media_assets[-1]; check("imported asset metadata is real probed video",(asset.name,asset.duration_frames,asset.width,asset.height,asset.has_audio)==("imported_clip",240,320,180,True),asset.to_dict())
        pump(200); check("native screenshot shows real import feedback panel",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>200000,SHOT.name)
        js("document.querySelector('button[aria-label=\"Save project\"]').click();true")
        saved=wait(lambda s:s.get("saved")=="SAVED ✓","save imported library",10)
        disk=Project.load(PROJECT,check_files=True)
        check("Save persists media_assets and removes autosave; UI returns SAVED ✓",len(disk.media_assets)==4 and disk.media_assets[-1].id==asset.id and not AUTO.exists(),saved["saved"])
        status=json.loads(w.host.getMediaImportStatus()); check("host retains structured import report after completion",status["state"]=="done" and status["counts"]=={"imported":1,"duplicate":1,"rejected":2},status.get("counts"))
    finally:
        w.close(); pump(100); QFileDialog.getOpenFileNames=original_dialog
        for f in (AUTO,):
            if f.exists(): f.unlink()
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase172.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"description":"Qt file dialog return mocked only; real window/JS button/WebChannel/background probe/worker and real media files used. Import feedback reaches React via mediaImportChanged. Native dialog filter is asserted."},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.7.2 real UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
