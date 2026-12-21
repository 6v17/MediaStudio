#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.7.9: Play prepares real mixed PCM, launches ffplay audio output in sync, seek restarts, pause stops, cached resume."""
from __future__ import annotations
import json, os, re, subprocess, sys, time, wave
from dataclasses import replace
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtWidgets import QApplication
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
SCRATCH=ROOT/".cache/phase179"; SCRATCH.mkdir(parents=True,exist_ok=True); PROJECT=SCRATCH/"monitor.project.json"
SHOT=ROOT/"docs/evidence/phase179_audio_monitor.png"; REPORT=ROOT/"docs/evidence/phase179_report.json"; checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    original=ROOT/"samples/phase12/phase12_demo.project.json"; project=Project.load(original,check_files=True)
    project.media_assets=[replace(a,path=str((original.parent/a.path).resolve())) for a in project.media_assets]; project.save(PROJECT)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    w=TimelineWindow(project,base_dir=SCRATCH,project_path=PROJECT,playhead_frame=75,preview_width=320); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},b=document.querySelector('[data-testid=\"audio-monitor-badge\"]');return {ready:a.uiReady,connection:a.connection,playback:a.playbackState,frame:Number(a.playbackFrame||0),audio:a.audioMonitor||'',revision:Number(a.revision||0),previewAlt:document.querySelector('.preview-viewport img')?.getAttribute('alt')||'',playLabel:document.querySelector('.play-button')?.getAttribute('aria-label')||'',badge:b?b.textContent.trim():'',badgeTitle:b?.getAttribute('title')||'',saved:document.querySelector('.save-button')?.textContent?.trim()||''};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=15):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(30)
        raise AssertionError(f"timeout {label}: {last}; audio={w.host._monitor_status} hostpb={w.host._playback_state}")
    def click(sel): js(f"document.querySelector({json.dumps(sel)}).click();true")
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("connection")=="connected" and s.get("playback")=="paused","ready",30)
        check("real window starts paused with no monitor owning an audio process",init["audio"] in ("","idle") and w.host._monitor_proc is None and w.host._monitor_gen_proc is None,init)
        pump(900)  # let the freshly rebuilt QtWebEngine renderer composite its first full UI frame
        click("button[aria-label=\"Play timeline\"]")
        playing=wait(lambda s:s.get("playback")=="playing" and s.get("audio")=="playing" and s.get("badge")=="AUDIO ON","playing with audio",12)
        status=json.loads(w.host.getAudioMonitorStatus()); wav=Path(status["wav_path"])
        check("Play generated mixed PCM asynchronously, started real ffplay, UI shows AUDIO ON",status["backend"]=="ffplay" and w.host._monitor_proc is not None and w.host._monitor_proc.poll() is None and playing["playLabel"]=="Pause playback",(status,playing))
        with wave.open(str(wav),"rb") as f:
            params=(f.getnchannels(),f.getsampwidth(),f.getframerate(),f.getnframes()); duration=f.getnframes()/f.getframerate()
        check("monitor WAV is stereo 16-bit 48k PCM matching canonical duration 8.000s",params==(2,2,48000,384000) and abs(duration-8.0)<0.001,params)
        analysis=subprocess.run(["ffmpeg","-hide_banner","-i",str(wav),"-af","volumedetect","-f","null","-"],capture_output=True,text=True,encoding="utf-8",errors="replace")
        m=re.search(r"mean_volume: ([-\d.]+) dB",analysis.stderr); mean=float(m.group(1)) if m else -999
        check("mixed PCM contains real non-silent project audio, not a silent progress stub",mean>-60,mean)
        pump(320); advanced=state(); host_frame=json.loads(w.host.getPlayback())["frame"]
        check("video clock advances while ffplay remains the separate real audio process",advanced["playback"]=="playing" and host_frame>75 and w.host._monitor_proc is not None and w.host._monitor_proc.poll() is None,(advanced,host_frame))
        check("native live audio monitor screenshot saved during playback",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>100000,SHOT.name)
        # Click ruler at frame120 through React onSeek while playing -> audio process restarts at 4.000s.
        js("(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset,x=232+(120-Number(d.scrollFrame))*Number(d.pxPerFrame);s.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+16,pointerId:49,pointerType:'mouse',isPrimary:true,button:0}));s.dispatchEvent(new PointerEvent('pointerup',{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+16,pointerId:49,pointerType:'mouse',isPrimary:true,button:0}));return true;})()")
        seeked=wait(lambda s:s.get("playback")=="playing" and s.get("frame",0)>=120 and s.get("audio")=="playing","seek while playing",6)
        seek_status=json.loads(w.host.getAudioMonitorStatus())
        check("seek while playing restarts ffplay from target offset 120/30=4.000s",abs(seek_status["audio_offset_seconds"]-4.0)<0.001 and w.host._monitor_proc is not None and w.host._monitor_proc.poll() is None,seek_status)
        click("button[aria-label=\"Pause playback\"]")
        paused=wait(lambda s:s.get("playback")=="paused" and s.get("audio")=="ready","pause stops audio",6)
        check("Pause stops ffplay, keeps prepared WAV cache ready and video paused",w.host._monitor_proc is None and wav.is_file() and paused["playLabel"]=="Play timeline",paused)
        click("button[aria-label=\"Play timeline\"]")
        wait(lambda s:s.get("playback")=="playing" and s.get("audio")=="playing","resume",6)
        check("resume uses cached PCM immediately, no mixdown worker regenerated",w.host._monitor_gen_proc is None and w.host._monitor_proc is not None,w.host._monitor_status)
        click("button[aria-label=\"Pause playback\"]"); wait(lambda s:s.get("playback")=="paused" and s.get("audio")=="ready","final pause",5)
        check("authority project revision remains1 and preview/export unaffected by monitor",w.host._revision==1 and w.host.is_dirty is False and w.host._session is not None and w.host.preview_error is None and w.host._monitor_proc is None)
    finally:
        w.close(); pump(120)
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase179.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"audio":{"backend":"ffplay","pcm":{"channels":2,"sample_rate":48000,"sample_width":2,"frames":384000,"duration_seconds":duration},"mean_volume_db":mean,"wav_cache":"<project>/.mediastudio-cache/monitor/"+wav.name},"description":"real Qt WebEngine Play/Pause/seek with real ffplay audio output process and real MLT PCM mixdown; automation cannot acoustically measure speakers, so evidence is real PCM volume, live ffplay process lifecycle, offsets and UI state."},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.7.9 real UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
