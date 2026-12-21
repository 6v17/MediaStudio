#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.7.3: canonical asset library, real thumbnails, views, removal protection, undo/redo/save."""
from __future__ import annotations
import json, os, shutil, sys, time
from dataclasses import replace
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
import mediastudio.ui.timeline_window as window_module
SCRATCH=ROOT/".cache/phase173"; SCRATCH.mkdir(parents=True,exist_ok=True)
PROJECT=SCRATCH/"library.project.json"; EXTRA=SCRATCH/"unused_extra.mp4"; AUTO=Path(str(PROJECT)+".autosave.json")
SHOT=ROOT/"docs/evidence/phase173_library.png"; REPORT=ROOT/"docs/evidence/phase173_report.json"
checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    for stale in (PROJECT,AUTO):
        if stale.exists(): stale.unlink()
    original_path=ROOT/"samples/phase12/phase12_demo.project.json"; project=Project.load(original_path,check_files=True)
    project.media_assets=[replace(a,path=str((original_path.parent/a.path).resolve())) for a in project.media_assets]
    shutil.copy2(ROOT/"samples/v1_base.mp4",EXTRA)
    from mediastudio.core.project import MediaAsset
    project.media_assets.append(MediaAsset(id="asset_unused",name="Unused Extra",path=str(EXTRA),duration_frames=240,frame_rate=project.media_assets[0].frame_rate,width=1280,height=720,has_audio=False))
    project.save(PROJECT)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    w=TimelineWindow(project,base_dir=PROJECT.parent,playhead_frame=75,preview_width=320,project_path=PROJECT); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},lib=document.querySelector('[data-testid=\"asset-library\"]'),det=document.querySelector('[data-testid=\"asset-detail\"]');const imgs=lib?[...lib.querySelectorAll('img')]:[];return {ready:a.uiReady,connection:a.connection,revision:a.revision,libraryOpen:!!lib,cards:lib?lib.querySelectorAll('.asset-card').length:0,rows:lib?lib.querySelectorAll('.asset-row').length:0,view:lib?.querySelector('[data-view]')?.getAttribute('data-view')||'',imgsReady:imgs.filter(i=>i.complete&&i.naturalWidth===320&&i.naturalHeight===180).length,detail:det?det.textContent.replace(/\\s+/g,' ').trim():'',removeDisabled:det?.querySelector('button[aria-label=\"Remove asset from project\"]')?.disabled??null,revealDisabled:det?.querySelector('button[aria-label=\"Reveal asset in file manager\"]')?.disabled??null,saved:document.querySelector('.save-button')?.textContent?.trim()||'',playButton:document.querySelector('.play-button')?.textContent?.trim()||''};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=20):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(80)
        raise AssertionError(f"timeout {label}: {last}; hostrev={w.host.current_snapshot['revision']} assets={len(w.host._project.media_assets)}")
    def click(sel): js(f"document.querySelector({json.dumps(sel)}).click();true")
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("connection")=="connected","ready",30)
        click("button[aria-label=\"Toggle media library\"]")
        opened=wait(lambda s:s.get("libraryOpen") and s.get("cards")==4,"library panel",5)
        check("MEDIA button opens canonical library with all 4 assets in thumbnail grid",opened["cards"]==4 and opened["view"]=="grid",opened)
        ready=wait(lambda s:s.get("imgsReady",0)>=4,"4 real FFmpeg thumbnails",20)
        check("all four 320×180 real thumbnails arrive asynchronously",ready["imgsReady"]==4,ready)
        cache=list((SCRATCH/".mediastudio-cache"/"thumbnails").glob("*.jpg")); check("thumbnail cache exists on disk with JPEG files",len(cache)>=4 and all(p.read_bytes()[:2]==b"\xff\xd8" for p in cache),[p.name for p in cache])
        click("button[aria-label=\"Select asset V1 Base\"]"); selected=wait(lambda s:"V1 Base" in s.get("detail","") and "IN USE" in s.get("detail",""),"select V1")
        check("selecting shows metadata and protects referenced asset",all(x in selected["detail"] for x in ["8.00 s","1280×720","30/1 fps CFR","Referenced by 1 timeline clip"]) and selected["removeDisabled"] is True,selected["detail"])
        click("button[aria-label=\"List view\"]"); listed=wait(lambda s:s.get("view")=="list" and s.get("rows")==4,"list view",5)
        check("List view renders 4 rows",listed["rows"]==4,listed)
        click("button[aria-label=\"Thumbnail view\"]"); wait(lambda s:s.get("view")=="grid" and s.get("cards")==4,"grid view",5)
        click("button[aria-label=\"Select asset Blue 440\"]"); wait(lambda s:"Blue 440" in s.get("detail","") and "IN USE" in s.get("detail",""),"select a1")
        pump(200); check("native library screenshot with real thumbnails and selected info saved",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>200000,SHOT.name)
        launches=[]; original_popen=window_module.subprocess.Popen; window_module.subprocess.Popen=lambda args,*a,**k: launches.append(list(args))
        try:
            click("button[aria-label=\"Reveal asset in file manager\"]"); pump(300)
            check("Reveal file invokes OS explorer /select for real source path",len(launches)==1 and launches[0][0]=="explorer" and "/select," in launches[0],launches)
        finally:
            window_module.subprocess.Popen=original_popen
        click("button[aria-label=\"Select asset Unused Extra\"]"); unused=wait(lambda s:"Unused Extra" in s.get("detail","") and "UNUSED" in s.get("detail",""),"select unused")
        check("unused asset has enabled removal and disk-safe explanation","never deleted" in unused["detail"] and unused["removeDisabled"] is False,unused["detail"])
        click("button[aria-label=\"Remove asset from project\"]"); removed=wait(lambda s:s.get("cards")==3 and s.get("revision")=="2","remove from library",8)
        check("Remove changes only library: asset gone, Clip count still5, source file still on disk",w.host.current_snapshot["revision"]==2 and len(w.host._project.media_assets)==3 and EXTRA.is_file() and sum(len(t.clips) for t in w.host._project.sequences[0].tracks)==5,removed)
        check("snapshot-driven UI marks removal unsaved with history Undo1",w.host.current_snapshot["history"]["undo_depth"]==1 and removed["saved"]=="SAVE ●",removed["saved"])
        check("removal did not touch main file before Save",len(Project.load(PROJECT,check_files=True).media_assets)==4)
        click("button[aria-label=\"Undo\"]"); restored=wait(lambda s:s.get("cards")==4 and s.get("revision")=="3","undo library remove",8)
        check("Undo synchronizes library list back to 4 assets from authoritative snapshot",any(a.id=="asset_unused" for a in w.host._project.media_assets),restored["revision"])
        click("button[aria-label=\"Redo\"]"); wait(lambda s:s.get("cards")==3 and s.get("revision")=="4","redo library remove",8)
        check("Redo reapplies removal in UI and authority",len(w.host._project.media_assets)==3 and EXTRA.is_file())
        remaining_unused=next((a for a in w.host._project.media_assets if a.id=="asset_unused"),None); check("source remains untouched after committed removal",remaining_unused is None and EXTRA.is_file())
        click("button[aria-label=\"Save project\"]"); saved=wait(lambda s:s.get("saved")=="SAVED ✓","save library",10)
        reopened=Project.load(PROJECT,check_files=True)
        check("Save writes 3-asset canonical library and disk source survives",len(reopened.media_assets)==3 and all(a.id!="asset_unused" for a in reopened.media_assets) and EXTRA.is_file(),saved["saved"])
    finally:
        w.close(); pump(120)
    # Reopen same project path: thumbnail cache is reused immediately with cached=True.
    project2=Project.load(PROJECT,check_files=True); w2=TimelineWindow(project2,base_dir=PROJECT.parent,playhead_frame=75,preview_width=320,project_path=PROJECT); w2.show()
    try:
        pump(250)
        cached=json.loads(w2.host.getAssetThumbnail(json.dumps({"asset_id":"asset_v1"})))
        check("reopened project reuses cached thumbnail immediately",cached["status"]=="ready" and cached["cached"] is True,cached.get("status"))
    finally:
        w2.close(); pump(80)
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase173.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"description":"real Qt WebEngine + real FFmpeg thumbnails; Reveal Popen monkeypatched only to capture explorer args; no drag-drop yet"},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.7.3 real UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
