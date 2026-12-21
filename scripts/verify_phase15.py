#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.5 playback controls / frame-synced preview acceptance."""
from __future__ import annotations
import json, os, sys, time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
PROJECT=ROOT/"samples/phase12/phase12_demo.project.json"; REPORT=ROOT/"docs/evidence/phase15_report.json"; SHOT=ROOT/"docs/evidence/phase15_playing.png"
checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    project=Project.load(PROJECT,check_files=True); QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    w=TimelineWindow(project,base_dir=PROJECT.parent,playhead_frame=75,preview_width=480,project_path=None); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},s=document.querySelector('.timeline-stage')?.dataset||{};return {ready:a.uiReady,state:a.playbackState,pframe:Number(a.playbackFrame),playhead:Number(s.playheadFrame),px:Number(s.pxPerFrame||0),button:document.querySelector('.play-button')?.textContent?.trim()||'',badge:document.querySelector('.monitor-badge')?.textContent||'',previewAlt:document.querySelector('.preview-viewport img')?.getAttribute('alt')||'',readout:document.querySelector('.readout-time')?.textContent||''};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=15):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(40)
        raise AssertionError(f"timeout {label}: {last} host={w.host._playback_payload()} err={w.host.preview_error}")
    def click(sel): js(f"document.querySelector({json.dumps(sel)}).click();true")
    def seek(frame):
        js("(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=232+(%d-Number(d.scrollFrame))*Number(d.pxPerFrame);const y=16;s.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+y,pointerId:91,pointerType:'mouse',isPrimary:true,button:0,buttons:1}));s.dispatchEvent(new PointerEvent('pointerup',{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+y,pointerId:91,pointerType:'mouse',isPrimary:true,button:0,buttons:0}));return true;})()"%frame)
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("px",0)>3,"ready",30)
        check("initial paused playback state and Play button",init["state"]=="paused" and init["playhead"]==75 and "Play" in init["button"],init)
        click(".play-button")
        playing=wait(lambda s:s.get("state")=="playing" and s.get("pframe",0)>=78,"playing advances",5)
        t0=time.perf_counter(); f0=playing["pframe"]; pump(700); later=state(); dt=time.perf_counter()-t0; df=later["pframe"]-f0
        check("Play advances shared timeline playhead and real frame preview",later["state"]=="playing" and df>=8 and "frame "+str(later["pframe"]) in later["previewAlt"] and later["playhead"]==later["pframe"],(df,dt,later))
        check("wall-clock frame rate is near 30 fps",abs(df/dt-30)<12,(df,dt,df/dt))
        pump(120); check("playing native window screenshot",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>200000,SHOT.name)
        click(".play-button"); paused=wait(lambda s:s.get("state")=="paused","pause",3); held=paused["pframe"]; pump(320); still=state()
        check("Pause freezes frame and playhead",still["state"]=="paused" and still["pframe"]==held and still["playhead"]==held and "Play" in still["button"],(paused,still))
        seek(200); sought=wait(lambda s:s.get("pframe")==200 and s.get("playhead")==200 and s.get("previewAlt")=="Canonical MLT preview at sequence frame 200","ruler seek",5)
        check("ruler pointer Seek updates authoritative host preview and playhead",sought["state"]=="paused" and sought["readout"]=="00:00:06:20" and sought["badge"]=="CANONICAL",sought)
        click(".play-button"); wait(lambda s:s.get("state")=="playing" and s.get("pframe",0)>202,"play from seek",4); seek(30)
        repl=wait(lambda s:s.get("state")=="playing" and 30<=s.get("pframe",0)<=42 and s.get("previewAlt")=="Canonical MLT preview at sequence frame "+str(s.get("pframe")),"play continues after seek",4)
        check("Seek while playing repositions and keeps playing",repl["pframe"]<100 and repl["playhead"]==repl["pframe"],repl)
        click(".play-button"); wait(lambda s:s.get("state")=="paused","pause again",3); seek(236)
        click(".play-button"); end=wait(lambda s:s.get("state")=="paused" and s.get("pframe")==239,"auto pause at end",5)
        check("playback stops paused on exclusive-end last frame239",end["pframe"]==239 and end["playhead"]==239 and "frame 239" in end["previewAlt"],end)
        click(".play-button"); restart=wait(lambda s:s.get("state")=="playing" and s.get("pframe",999)<20,"replay from end",4)
        check("Play at end restarts from frame0 and advances",restart["pframe"]<20 and restart["state"]=="playing",restart)
        # Editing while playing pauses transport and preserves authoritative/model sync.
        edit=json.loads(w.host.applyClipEdit(json.dumps({"type":"moveClip","clipId":"clip_v3","timelineStart":180,"base_revision":w.host.current_snapshot["revision"],"playhead_frame":w.host._playhead_frame})))
        wait(lambda s:s.get("state")=="paused","edit pauses playback",3)
        check("edit transaction pauses playback before revising project",edit["ok"] and w.host._playback_state=="paused",edit.get("revision"))
    finally:
        w.close(); pump(100)
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase15.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"playback":{"fps":30,"timer":"QTimer PreciseTimer 5ms with wall-clock due time","tick":"advances by elapsed periods, renders real MltProjectSession frame, previewChanged+playbackChanged; paused at last frame; play at end restarts0; edits pause first"}},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.5 evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
