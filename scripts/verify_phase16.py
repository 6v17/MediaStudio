#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.6: SPLIT / DELETE / RIPPLE buttons + authoritative preview."""
from __future__ import annotations
import base64, json, os, sys, time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
PROJECT=ROOT/"samples/phase12/phase12_demo.project.json"; REPORT=ROOT/"docs/evidence/phase16_report.json"; SHOT=ROOT/"docs/evidence/phase16_split.png"
checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    project=Project.load(PROJECT,check_files=True); QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    w=TimelineWindow(project,base_dir=PROJECT.parent,playhead_frame=75,preview_width=320); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},s=document.querySelector('.timeline-stage')?.dataset||{};return {ready:a.uiReady,connection:a.connection,px:Number(s.pxPerFrame||0),playhead:Number(s.playheadFrame),selected:s.selectedClip,clips:Number(s.clipCount),past:Number(s.historyPast),future:Number(s.historyFuture),pending:s.pending,previewAlt:document.querySelector('.preview-viewport img')?.getAttribute('alt')||'',badge:document.querySelector('.monitor-badge')?.textContent||''};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=15):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(80)
        raise AssertionError(f"timeout {label}: {last}; host={w.host.current_snapshot['revision']} err={w.host.preview_error}")
    def pointer(frame,y,down_only=False):
        js("(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=232+(%d-Number(d.scrollFrame))*Number(d.pxPerFrame),fy=%d;const fire=t=>s.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+fy,pointerId:63,pointerType:'mouse',isPrimary:true,button:0,buttons:t==='pointerup'?0:1}));fire('pointerdown');fire('pointerup');return true;})()"%(frame,y)); pump(240)
    def click(sel): js(f"document.querySelector({json.dumps(sel)}).click();true")
    def clip_rows():
        return [(c.id,c.timeline_start,c.source_in,c.source_out) for t in w.host._project.sequences[0].tracks if t.id=="track_v2" for c in t.clips]
    def rgb():
        data=json.loads(w.host.getPreview()); im=QImage.fromData(base64.b64decode(data["data_url"].split(",",1)[1]),"PNG"); c=im.pixelColor(im.width()//2,im.height()//2); return (c.red(),c.green(),c.blue())
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("px",0)>3,"ready",30)
        check("initial UI counts 5 clips",init["clips"]==5 and init["playhead"]==75,init)
        pointer(90,138)  # select V2 Blue clip + seek frame90
        sel=wait(lambda s:s.get("selected")=="clip_v2" and s.get("playhead")==90,"select V2")
        check("click selects V2 and seeks real preview to frame90",sel["clips"]==5,sel)
        click("button[aria-label=\"Split clip at playhead\"]")
        split=wait(lambda s:s.get("clips")==6 and s.get("past")==1 and s.get("pending")=="false" and s.get("selected")=="clip_v2","split commit")
        rows=clip_rows()
        check("SPLIT button at frame90 creates contiguous timeline/source halves",len(rows)==2 and rows[0][:2]==("clip_v2",30) and (rows[0][2],rows[0][3])==(0,60) and rows[1][1]==90 and (rows[1][2],rows[1][3])==(60,120),rows)
        new_id=rows[1][0]; check("split uses generated unique right Clip id",new_id.startswith("clip_") and new_id not in ("clip_v2",),new_id)
        pointer(130,16); at130=wait(lambda s:s.get("playhead")==130 and s.get("previewAlt")=="Canonical MLT preview at sequence frame 130","seek130")
        r,g,b=rgb(); check("after split at130 real preview is blue V2 right half (V3 ended at120)",b>180 and g>70 and r<80,(r,g,b))
        click("button[aria-label=\"Ripple delete clip\"]")
        rip=wait(lambda s:s.get("clips")==5 and s.get("past")==2 and s.get("pending")=="false","ripple commit")
        rows2=clip_rows(); check("RIPPLE deletes left half and shifts right half 90→30 preserving source60–120",len(rows2)==1 and rows2[0]==(new_id,30,60,120),rows2)
        r,g,b=rgb(); check("ripple at130 real preview falls through to dark V1 (V2 ended90)",b<150 and g<110 and r<50,(r,g,b))
        click("button[aria-label=\"Undo\"]"); undone=wait(lambda s:s.get("clips")==6 and s.get("future")==1 and s.get("pending")=="false","undo ripple")
        r,g,b=rgb(); check("Undo restores split two halves and blue preview at130",len(clip_rows())==2 and b>180,(r,g,b))
        click("button[aria-label=\"Redo\"]"); redone=wait(lambda s:s.get("clips")==5 and s.get("future")==0 and s.get("pending")=="false","redo ripple")
        check("Redo reapplies ripple state",len(clip_rows())==1 and clip_rows()[0]==(new_id,30,60,120),clip_rows())
        click("button[aria-label=\"Undo\"]"); wait(lambda s:s.get("clips")==6 and s.get("past")==1,"undo for delete test")
        pointer(120,138); right=wait(lambda s:s.get("selected")==new_id and s.get("playhead")==120,"select right half")
        r,g,b=rgb(); check("selecting right half at120 shows blue V2",b>180,(r,g,b))
        click("button[aria-label=\"Delete clip leaving gap\"]"); lifted=wait(lambda s:s.get("clips")==5 and s.get("pending")=="false" and s.get("selected")=="","lift commit")
        rows3=clip_rows(); check("DELETE lifts right half, leaves left unchanged and gap untouched",len(rows3)==1 and rows3[0]==("clip_v2",30,0,60),rows3)
        r,g,b=rgb(); check("lift at120 real preview becomes dark V1",b<150 and g<110,(r,g,b))
        click("button[aria-label=\"Undo\"]"); yes=wait(lambda s:s.get("clips")==6 and s.get("pending")=="false","undo lift")
        r,g,b=rgb(); check("Undo lift restores blue right half",len(clip_rows())==2 and b>180,(r,g,b))
        # select right half again for screenshot
        pointer(120,138); wait(lambda s:s.get("selected")==new_id,"reselect for screenshot"); pump(200)
        check("native screenshot of actual split result saved",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>200000,SHOT.name)
    finally:
        w.close(); pump(120)
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase16.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"render_note":"all preview colors read from real host QImage PNG after MLT recompile; UI assertions read actual Qt WebEngine DOM; no mock"},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.6 real UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
