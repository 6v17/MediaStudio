#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.7.7: missing-source project opens, visible warning/library badge, relink validation/restore."""
from __future__ import annotations
import base64, json, os, shutil, subprocess, sys, time
from dataclasses import replace
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication,QFileDialog
from mediastudio.core.media_library import missing_media_assets
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
SCRATCH=ROOT/".cache/phase177"; SCRATCH.mkdir(parents=True,exist_ok=True)
PROJECT=SCRATCH/"missing.project.json"; GONE=SCRATCH/"moved_away_a1.mp4"; FOUND=SCRATCH/"relocated_a1.mp4"
SHOT=ROOT/"docs/evidence/phase177_missing_media.png"; REPORT=ROOT/"docs/evidence/phase177_report.json"; checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    for p in (PROJECT,GONE,Path(str(PROJECT)+".autosave.json"),FOUND):
        if p.exists(): p.unlink()
    orig=ROOT/"samples/phase12/phase12_demo.project.json"; project=Project.load(orig,check_files=True)
    project.media_assets=[replace(a,path=str((orig.parent/a.path).resolve())) for a in project.media_assets]
    project.media_assets=[replace(a,path=str(GONE)) if a.id=="asset_a1" else a for a in project.media_assets]
    project.save(PROJECT); shutil.copy2(ROOT/"samples/phase12/a1_blue_440.mp4",FOUND)
    assert not GONE.exists()
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    answers=iter([str(ROOT/"samples/v1_base.mp4"),str(FOUND)]); calls=[]; original_open=QFileDialog.getOpenFileName
    def fake_open(*a,**k): calls.append((a,k)); return next(answers),"Video files"
    QFileDialog.getOpenFileName=staticmethod(fake_open)
    w=TimelineWindow(Project.load(PROJECT,check_files=False),base_dir=SCRATCH,project_path=PROJECT,playhead_frame=75,preview_width=320); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},b=document.querySelector('[data-testid=\"missing-banner\"]'),lib=document.querySelector('[data-testid=\"asset-library\"]'),det=document.querySelector('[data-testid=\"asset-detail\"]');return {ready:a.uiReady,connection:a.connection,revision:Number(a.revision||0),clips:Number(document.querySelector('.timeline-stage')?.dataset.clipCount||0),banner:b?b.textContent.replace(/\\s+/g,' ').trim():'',library:!!lib,cards:lib?lib.querySelectorAll('.asset-card').length:0,missingBadges:lib?lib.querySelectorAll('.asset-missing-badge').length:0,detail:det?det.textContent.replace(/\\s+/g,' ').trim():'',relinkButton:!!det?.querySelector('button[aria-label=\"Relink missing asset\"]'),previewAlt:document.querySelector('.preview-viewport img')?.getAttribute('alt')||'',saved:document.querySelector('.save-button')?.textContent?.trim()||''};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=15):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(80)
        raise AssertionError(f"timeout {label}: {last}; hostrev={w.host._revision} missing={w.host.current_snapshot.get('media_health')} err={w.host.preview_error}")
    def click(sel): js(f"document.querySelector({json.dumps(sel)}).click();true")
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("revision")==1,"missing project ready",30)
        check("project with missing referenced media still opens, canonical 5 clips loaded",init["clips"]==5 and w.host._project.get_asset("asset_a1").path==str(GONE) and len(w.host._project.sequences[0].tracks)==5,init)
        check("missing file yields explicit media_health, null preview and no stale frame",w.host.session is None and json.loads(w.host.getPreview())["frame"] is None and w.host.current_snapshot["media_health"]["count"]==1 and init["previewAlt"]=="",init["previewAlt"])
        check("visible warning banner counts missing media and explains references remain", "1 missing media file" in init["banner"] and "clip references are still loaded" in init["banner"],init["banner"])
        click("button[aria-label=\"Open missing media in library\"]"); opened=wait(lambda s:s.get("library") and s.get("cards")==3 and "MISSING FILE" in s.get("detail",""),"missing asset detail",8)
        check("library highlights missing asset and exposes Relink action",opened["missingBadges"]==1 and opened["relinkButton"] is True and "Relink a compatible file" in opened["detail"],opened)
        pump(900); check("native missing-media warning/library screenshot saved",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>100000,SHOT.name)
        click("button[aria-label=\"Relink missing asset\"]"); bad=wait(lambda s:"relink_incompatible" in s.get("detail","") and s.get("revision")==1,"incompatible relink feedback",8)
        check("video-only wrong replacement rejected: existing audio-track Clip requires audio",w.host._revision==1 and w.host.current_snapshot["media_health"]["count"]==1 and w.host.session is None and len(calls)==1,bad["detail"])
        click("button[aria-label=\"Relink missing asset\"]"); fixed=wait(lambda s:s.get("revision")==2 and s.get("previewAlt")=="Canonical MLT preview at sequence frame 75" and s.get("missingBadges")==0,"relink restore",15)
        asset=w.host._project.get_asset("asset_a1"); check("second Relink dialog choice accepted; asset path and authoritative project updated",Path(asset.path)==FOUND.resolve() and len(calls)==2 and w.host.current_snapshot["media_health"]["count"]==0 and fixed["banner"]=="")
        check("relink with real compatible probe restores MLT session, error cleared, real frame75",w.host.session is not None and w.host.preview_error is None and w.host.current_snapshot["persistence"]["dirty"] is True and w.host.current_snapshot["persistence"]["error"] is None)
        raw=json.loads(w.host.getPreview()); im=QImage.fromData(base64.b64decode(raw["data_url"].split(",",1)[1]),"PNG"); c=im.pixelColor(im.width()//2,im.height()//2)
        check("restored preview is authentic rendered frame (green V3 at frame75)",not im.isNull() and c.green()>c.red() and c.green()>c.blue(),(c.red(),c.green(),c.blue()))
        click("button[aria-label=\"Save project\"]"); wait(lambda s:s.get("saved")=="SAVED ✓","save relinked project",10)
        saved=Project.load(PROJECT,check_files=True)
        check("Save after relink writes new path; project reopens with no missing files",Path(saved.get_asset("asset_a1").path)==FOUND.resolve() and missing_media_assets(saved,SCRATCH)==[] and GONE.exists() is False)
        check("relink repair clears creative history (no invalid Undo to broken paths)",json.loads(w.host.undo(json.dumps({"base_revision":w.host._revision,"playhead_frame":75})))["code"]=="nothing_to_undo")
    finally:
        w.close(); pump(100); QFileDialog.getOpenFileName=original_open
    PROJECT_REPORT=json.loads(PROJECT.read_text(encoding="utf-8"))
    check("saved canonical file remains valid JSON with relocated reference",PROJECT_REPORT["media_assets"][1]["path"]==str(FOUND.resolve()))
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase177.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"description":"missing referenced a1 copy opened from disk without check_files; real Qt/WebEngine banner/library; relink Qt dialog return mocked only; actual probe/media compatibility and MLT preview restored; no source deletion"},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.7.7 real UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
