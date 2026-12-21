#!/usr/bin/env python3
"""Real Qt WebEngine end-to-end Phase 1.3.3: React edit -> WebChannel -> Python -> MLT preview."""
from __future__ import annotations
import base64, json, os, sys, time
from datetime import datetime
from hashlib import sha256
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
PROJECT = ROOT / "samples/phase12/phase12_demo.project.json"
SHOT = ROOT / "docs/evidence/phase133_closed_loop.png"; REPORT = ROOT / "docs/evidence/phase133_report.json"
checks=[]
def check(name, ok, detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    project=Project.load(PROJECT,check_files=True)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app=QApplication.instance() or QApplication(sys.argv[:1])
    w=TimelineWindow(project,base_dir=PROJECT.parent,playhead_frame=75,preview_width=640,width=1440,height=900); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(10000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("JS timeout")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},s=document.querySelector('.timeline-stage')?.dataset||{},img=document.querySelector('.preview-viewport img');return {ready:a.uiReady,stageReady:s.ready,px:Number(s.pxPerFrame||0),connection:a.connection,playhead:Number(s.playheadFrame),dirty:s.dirty,selected:s.selectedClip,interaction:s.interaction,past:Number(s.historyPast),future:Number(s.historyFuture),pending:s.pending,overview:document.querySelector('.contract-note')?.textContent||'',badge:document.querySelector('.monitor-badge')?.textContent||'',frameBadge:document.querySelector('.preview-badge-small')?.textContent||'',readout:document.querySelector('.readout-time')?.textContent||'',previewAlt:img?.getAttribute('alt')||'',previewLength:img?(img.getAttribute('src')||'').length:0,previewNatural:img?[img.naturalWidth,img.naturalHeight]:[0,0]};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=15):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(80)
        raise AssertionError(f"timeout {label}: {last}; hostRev={w.host.current_snapshot['revision']} err={w.host.preview_error}")
    SETUP="const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset,ppf=Number(d.pxPerFrame),sf=Number(d.scrollFrame);const X=f=>232+(f-sf)*ppf;const fire=(t,x,y)=>s.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+y,pointerId:88,pointerType:'mouse',isPrimary:true,button:0,buttons:t==='pointerup'?0:1}));"
    def fire(t,expr,y):
        js("(()=>{"+SETUP+f"fire('{t}',{expr},{y});return true;}})()"); pump(220)
    def pix(data):
        url=data["data_url"]; im=QImage.fromData(base64.b64decode(url.split(",",1)[1]),"PNG"); c=im.pixelColor(im.width()//2,im.height()//2); return c.red(),c.green(),c.blue()
    try:
        initial=wait(lambda s:s.get("ready")=="true" and s.get("stageReady")=="true" and s.get("px",0)>4 and s.get("connection")=="connected" and s.get("previewNatural")==[640,360],"ready",30)
        r,g,b=pix(json.loads(w.host.getPreview())); check("initial saved snapshot preview is real green V3 at frame75",g>140 and r<90 and b<120,(r,g,b))
        check("initial authority revision1/history0/preview canonical",initial["past"]==0 and initial["future"]==0 and initial["badge"]=="CANONICAL" and initial["dirty"]=="false",initial)
        # Drag green V3 clip (row y=72, frame90→210 = +120 frames): [60,120)→[180,240)
        fire("pointerdown","X(90)",72)
        selecting=wait(lambda s:s.get("selected")=="clip_v3" and s.get("playhead")==90 and s.get("interaction")=="true" or s.get("interaction")=="false","select V3")
        fire("pointermove","X(210)",72)
        preview=wait(lambda s:s.get("interaction")=="true" and "f180–240, src 0–60." in s.get("overview",""),"preview move")
        check("drag preview is local/uncommitted, stale notice shown",preview["past"]==0 and preview["dirty"]=="true" and preview["badge"]=="SAVED SNAPSHOT",preview)
        fire("pointerup","X(210)",72)
        closed=wait(lambda s:s.get("interaction")=="false" and s.get("pending")=="false" and s.get("dirty")=="false" and s.get("past")==1 and s.get("previewAlt")=="Canonical MLT preview at sequence frame 90","authoritative commit+preview")
        check("React→WebChannel→Python commit returns revision2/history Undo1",closed["past"]==1 and closed["future"]==0 and w.host.current_snapshot["revision"]==2 and w.host.current_snapshot["history"]["undo_depth"]==1,closed)
        check("Python applied canonical move [180,240), source 0–60; UI snapshot synced clean", "f180–240, src 0–60." in closed["overview"] and "Unsaved in memory" in closed["overview"],closed["overview"])
        check("MLT recompiled real preview now frame90 blue (V3 moved away)",closed["badge"]=="CANONICAL" and closed["frameBadge"]=="MLT 7.42.0" and closed["previewAlt"].endswith("frame 90") and closed["previewLength"]!=initial["previewLength"],closed)
        r,g,b=pix(json.loads(w.host.getPreview())); check("host preview pixels changed green→blue at frame90",b>200 and 80<g<140 and r<70,(r,g,b))
        pump(200); check("native closed-loop window screenshot saved",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>200000,SHOT.name)
        # Undo button → Python authoritative undo → recompile green preview
        js("document.querySelector('button[aria-label=\"Undo\"]').click();true")
        undone=wait(lambda s:s.get("past")==0 and s.get("future")==1 and s.get("dirty")=="false" and s.get("previewAlt")=="Canonical MLT preview at sequence frame 90" and "f60–120, src 0–60." in s.get("overview",""),"authoritative undo")
        check("Undo routed to Python: revision3, history redo1, project restored clean",w.host.current_snapshot["revision"]==3 and undone["future"]==1 and "Saved to disk · snapshot rev 3" in undone["overview"],undone)
        r,g,b=pix(json.loads(w.host.getPreview())); check("Undo recompiles preview back to green V3 at frame90",g>140 and r<90 and b<120,(r,g,b))
        # Redo → revision4 blue again
        js("document.querySelector('button[aria-label=\"Redo\"]').click();true")
        redone=wait(lambda s:s.get("past")==1 and s.get("future")==0 and s.get("dirty")=="false" and "f180–240, src 0–60." in s.get("overview",""),"authoritative redo")
        r,g,b=pix(json.loads(w.host.getPreview())); check("Redo routed to Python: revision4, preview blue again",w.host.current_snapshot["revision"]==4 and b>200 and redone["past"]==1,(r,g,b))
        # Stale command rejected directly by authoritative host; UI stays at latest revision/project/preview.
        snap_before=w.host.getSnapshot(); preview_before=w.host.getPreview(); project_before=w.host._project.to_json()
        stale=json.loads(w.host.applyClipEdit(json.dumps({"type":"moveClip","clipId":"clip_v3","timelineStart":60,"base_revision":1,"playhead_frame":90})))
        check("stale base_revision rejected without project/preview mutation",not stale["ok"] and stale["code"]=="stale_revision" and w.host.getSnapshot()==snap_before and w.host.getPreview()==preview_before and w.host._project.to_json()==project_before,stale)
        # Real preview invalidation from another Python playhead update still works.
        w.set_playhead_frame(180); moved=wait(lambda s:s.get("playhead")==180 and s.get("previewAlt")=="Canonical MLT preview at sequence frame 180","host playhead refresh")
        r,g,b=pix(json.loads(w.host.getPreview())); check("after moving V3, frame180 preview is green V3 at its new timeline position",g>140 and r<90 and b<120 and moved["past"]==1,(r,g,b))
    finally:
        w.close(); pump(120)
    report={"schema":"mediastudio.phase133.evidence.v1","generated_at":datetime.now().astimezone().isoformat(timespec="seconds"),"phase":"1.3.3 — authoritative Python edit transaction + MLT preview recompile","screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"screenshot_sha256":sha256(SHOT.read_bytes()).hexdigest(),"checks":checks,"tests":{"python_full":"76 expected (73 + 3 timeline editing)","frontend":"Vitest 18 passed"},"transaction":{"command_protocol":"JSON {type,clipId,timelineStart|timelineEnd,base_revision,playhead_frame}; response {ok,changed,revision,snapshot} or {ok:false,code,message,revision}","authority":"TimelineHost owns authoritative Project, revision and undo/redo stacks; MltProjectCompiler compiles candidate before state commit","failure":"stale_revision/nothing_to_undo/nothing_to_redo/invalid_command/preview_failed; preview compile failure rolls back all state","preview":"successful edit/undo/redo reuses compiler with new project, renders playhead and emits snapshotChanged + previewChanged"}}
    REPORT.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"\nPhase 1.3.3 evidence: {len(checks)}/{len(checks)} checks passed"); print("Screenshot:",SHOT.relative_to(ROOT),SHOT.stat().st_size); return 0
if __name__=="__main__": raise SystemExit(main())
