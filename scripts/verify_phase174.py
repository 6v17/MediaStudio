#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.7.4: HTML5 drag asset card → Canvas track drop → authoritative addClip/real preview/undo."""
from __future__ import annotations
import base64, json, os, shutil, sys, time
from pathlib import Path
from dataclasses import replace
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project,MediaAsset,FrameRate
from mediastudio.ui.timeline_window import TimelineWindow
SCRATCH=ROOT/".cache/phase174"; SCRATCH.mkdir(parents=True,exist_ok=True); PROJECT=SCRATCH/"drop.project.json"; AUTO=Path(str(PROJECT)+".autosave.json")
SHOT=ROOT/"docs/evidence/phase174_drop.png"; REPORT=ROOT/"docs/evidence/phase174_report.json"; checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    for stale in (PROJECT,AUTO):
        if stale.exists(): stale.unlink()
    orig=ROOT/"samples/phase12/phase12_demo.project.json"; project=Project.load(orig,check_files=True)
    project.media_assets=[replace(a,path=str((orig.parent/a.path).resolve())) for a in project.media_assets]
    project.media_assets.append(MediaAsset(id="asset_25fps",name="25 fps Extra",path=project.media_assets[0].path,duration_frames=200,frame_rate=FrameRate(25,1),width=1280,height=720,has_audio=False))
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
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},s=document.querySelector('.timeline-stage')?.dataset||{},g=document.querySelector('[data-testid=\"drop-ghost\"]');return {ready:a.uiReady,connection:a.connection,revision:Number(a.revision||0),clips:Number(s.clipCount||0),playhead:Number(s.playheadFrame||0),cards:document.querySelectorAll('.asset-card').length,dragged:a.draggedAsset,ghost:g?{valid:g.dataset.valid,code:g.dataset.code,track:g.dataset.trackId,frame:Number(g.dataset.frame),text:g.textContent}:null,previewAlt:document.querySelector('.preview-viewport img')?.getAttribute('alt')||'',saved:document.querySelector('.save-button')?.textContent?.trim()||'',pending:s.pending,px:s.pxPerFrame,scroll:s.scrollFrame,scrollY:s.scrollY,viewport:s.viewportWidth};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=15):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(70)
        raise AssertionError(f"timeout {label}: {last}; hostrev={w.host._revision} clips={sum(len(t.clips) for t in w.host._project.sequences[0].tracks)}")
    def click(sel): js(f"document.querySelector({json.dumps(sel)}).click();true")
    def rgb():
        data=json.loads(w.host.getPreview()); im=QImage.fromData(base64.b64decode(data["data_url"].split(",",1)[1]),"PNG"); c=im.pixelColor(im.width()//2,im.height()//2); return (c.red(),c.green(),c.blue())
    def drag_start(name):
        result=js("(()=>{const src=document.querySelector(%s);if(!src)return 'missing';const dt=new DataTransfer();window.__verifyDragData=dt;src.dispatchEvent(new DragEvent('dragstart',{bubbles:true,cancelable:true,dataTransfer:dt}));return 'ok';})()"%json.dumps(f'[aria-label="Select asset {name}"]'))
        if result!="ok": raise AssertionError(f"drag source {name} not found")
        pump(220)
    def drag_at(kind,frame,y,do_pump=True):
        js("(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=232+(%d-Number(d.scrollFrame))*Number(d.pxPerFrame);s.dispatchEvent(new DragEvent('%s',{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+%d,dataTransfer:window.__verifyDragData}));return true;})()"%(frame,kind,y))
        if do_pump:pump(220)
    def track_clips(track_id): return next(t for t in w.host._project.sequences[0].tracks if t.id==track_id).clips
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("connection")=="connected","ready",30)
        click("button[aria-label=\"Toggle media library\"]"); library=wait(lambda s:s.get("cards")==4,"library open",8)
        check("library shows 4 canonical assets including 25fps probe asset",library["cards"]==4,library)
        w.host.playbackCommand(json.dumps({"action":"seek","frame":200})); wait(lambda s:s.get("playhead")==200 and s.get("previewAlt")=="Canonical MLT preview at sequence frame 200","seek200",8)
        dark=rgb(); check("baseline frame200 is dark V1",dark[2]<160 and dark[1]<120,dark)
        # Drag Blue440 (asset_a1, has audio, 30fps,240 frames) onto V3 at frame150.
        drag_start("Blue 440"); drag_at("dragover",150,72)
        ghost=wait(lambda s:s.get("ghost") and s["ghost"]["valid"]=="true","valid V3 ghost")
        check("dragover shows valid ghost on V3 at integer frame150",ghost["ghost"]["track"]=="track_v3" and ghost["ghost"]["frame"]==150,ghost["ghost"])
        drag_at("drop",150,72); committed=wait(lambda s:s.get("revision")==2 and s.get("clips")==6,"add V3 clip",10)
        v3=track_clips("track_v3"); added=v3[-1]
        check("drop calls authoritative addClip; full source becomes new independent Clip",[(c.id,c.timeline_start,c.source_in,c.source_out) for c in v3][-1][1:]==(150,0,240) and added.asset_id=="asset_a1" and added.id.startswith("clip_"),[(c.id,c.timeline_start,c.source_in,c.source_out) for c in v3])
        check("same asset reuse leaves existing clip_v2 placement untouched",track_clips("track_v2")[0].timeline_start==30)
        blue=rgb(); check("real MLT preview at frame200 updates dark V1 → added blue V3 clip",blue[2]>180 and blue[1]>80 and blue[0]<80,blue)
        click("button[aria-label=\"Undo\"]"); undone=wait(lambda s:s.get("revision")==3 and s.get("clips")==5,"undo add",8); dark2=rgb()
        check("Undo removes added Clip and real preview returns dark",all(c.id!=added.id for c in track_clips("track_v3")) and dark2[2]<160,dark2)
        click("button[aria-label=\"Redo\"]"); wait(lambda s:s.get("revision")==4 and s.get("clips")==6,"redo add",8); blue2=rgb()
        check("Redo restores added Clip and blue preview",blue2[2]>180,blue2)
        # Overlap: drag same asset onto V3 at frame200 -> invalid ghost, drop does nothing.
        drag_start("Blue 440"); drag_at("dragover",200,72)
        bad=wait(lambda s:s.get("ghost") and s["ghost"]["valid"]=="false" and s["ghost"]["code"]=="clip_overlap","overlap ghost")
        check("overlapping drop is rejected in UI with clip_overlap ghost",bad["ghost"]["code"]=="clip_overlap",bad["ghost"])
        drag_at("drop",200,72); pump(300); after_bad=state()
        check("invalid overlapping drop does not change revision/clip count",after_bad["revision"]==4 and after_bad["clips"]==6,after_bad)
        # FPS mismatch: drag 25fps unused asset onto V3 at frame0.
        drag_start("25 fps Extra"); drag_at("dragover",5,72)
        fps=wait(lambda s:s.get("ghost") and s["ghost"]["valid"]=="false" and s["ghost"]["code"]=="frame_rate_mismatch","fps ghost")
        check("25fps asset is rejected for 30fps sequence before drop",fps["ghost"]["code"]=="frame_rate_mismatch" and fps["ghost"]["valid"]=="false",fps["ghost"])
        drag_at("drop",5,72); pump(250); check("invalid fps drop leaves authority at revision4",state()["revision"]==4 and state()["clips"]==6)
        # Audio-bearing asset to A2 at frame150: existing A2 [30,150), new full [150,390) valid.
        drag_start("Blue 440"); drag_at("dragover",150,319)
        audio_ghost=wait(lambda s:s.get("ghost") and s["ghost"]["valid"]=="true" and s["ghost"]["track"]=="track_a2","audio ghost")
        check("audio-bearing asset shows valid ghost on audio track A2",audio_ghost["ghost"]["valid"]=="true",audio_ghost["ghost"])
        drag_at("drop",150,319); audio_added=wait(lambda s:s.get("revision")==5 and s.get("clips")==7,"audio addClip",10)
        a2=track_clips("track_a2"); check("audio-track drop creates another independent full-source Clip",len(a2)==2 and a2[-1].asset_id=="asset_a1" and a2[-1].timeline_start==150 and a2[-1].source_out==240,a2[-1].id)
        check("V2/V3 clips unchanged by audio-track drop",len(track_clips("track_v3"))==2 and len(track_clips("track_v2"))==1)
        pump(250); check("native drag/drop + library screenshot saved",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>200000,SHOT.name)
        click("button[aria-label=\"Save project\"]"); saved=wait(lambda s:s.get("saved")=="SAVED ✓","save",10)
        reopened=Project.load(PROJECT,check_files=True)
        check("Save/reopen preserves added Clip references to shared assets",len(reopened.sequences[0].tracks[2].clips)==2 and len(reopened.sequences[0].tracks[4].clips)==2 and reopened.media_assets[-1].id=="asset_25fps")
    finally:
        w.close(); pump(100)
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase174.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"description":"real Qt WebEngine synthetic DragEvent with DataTransfer through actual React handlers; authoritative addClip via WebChannel; real preview pixel and Undo/Redo verified; library drawer visible; no clip dragging/reorder"},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.7.4 real UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
