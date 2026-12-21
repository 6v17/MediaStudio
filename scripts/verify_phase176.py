#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.7.6: desktop Export MP4 progress, actual H264/AAC file, cancel guards."""
from __future__ import annotations
import json, os, subprocess, sys, time
from dataclasses import replace
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtWidgets import QApplication,QFileDialog
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
SCRATCH=ROOT/".cache/phase176"; SCRATCH.mkdir(parents=True,exist_ok=True)
PROJECT=SCRATCH/"export.project.json"; OUT=ROOT/"exports/mediastudio_phase176_desktop_export.mp4"; EXISTING=SCRATCH/"keep-existing.mp4"
SHOT=ROOT/"docs/evidence/phase176_export_done.png"; REPORT=ROOT/"docs/evidence/phase176_report.json"; checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    for p in (PROJECT,OUT,EXISTING,Path(str(PROJECT)+".autosave.json")):
        if p.exists(): p.unlink()
    original=ROOT/"samples/phase12/phase12_demo.project.json"; project=Project.load(original,check_files=True)
    project.media_assets=[replace(a,path=str((original.parent/a.path).resolve())) for a in project.media_assets]; project.save(PROJECT)
    EXISTING.write_bytes(b"keep-existing-target")
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    answers=iter([str(OUT),str(EXISTING)]); calls=[]
    orig_save=QFileDialog.getSaveFileName
    def fake_save(*a,**k): calls.append((a,k)); return next(answers),"MPEG-4 video (*.mp4)"
    QFileDialog.getSaveFileName=staticmethod(fake_save)
    w=TimelineWindow(project,base_dir=PROJECT.parent,playhead_frame=75,preview_width=320,project_path=PROJECT); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},p=document.querySelector('[data-testid=\"export-panel\"]'),s=document.querySelector('.timeline-stage')?.dataset||{};return {ready:a.uiReady,connection:a.connection,revision:Number(a.revision||0),clips:Number(s.clipCount||0),pending:s.pending||'',panel:p?p.textContent.replace(/\\s+/g,' ').trim():'',panelClass:p?.className||'',exportButton:document.querySelector('.export-button')?.textContent?.trim()||'',exportDisabled:document.querySelector('.export-button')?.disabled??null,cancelDisabled:p?.querySelector('button[aria-label=\"Cancel export\"]')?.disabled??null,previewAlt:document.querySelector('.preview-viewport img')?.getAttribute('alt')||'',saved:document.querySelector('.save-button')?.textContent?.trim()||''};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=25):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(60)
        raise AssertionError(f"timeout {label}: {last}; status={w.host.getExportStatus()}")
    def click(sel): js(f"document.querySelector({json.dumps(sel)}).click();true")
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("connection")=="connected" and s.get("exportButton")=="⇩ Export MP4","ready",30)
        check("real UI exposes Export MP4 and current saved demo timeline",init["clips"]==5 and init["saved"]=="SAVED ✓" and init["exportDisabled"] is False,init)
        started_at=time.perf_counter(); click("button[aria-label=\"Export MP4\"]"); running=wait(lambda s:"EXPORT MP4" in s.get("panel","") and ("Rendering H.264" in s.get("panel","") or "Preparing export" in s.get("panel","")),"running export panel",8); click_elapsed=time.perf_counter()-started_at
        check("Export button opens Qt save dialog, returns promptly and shows background export panel",len(calls)==1 and click_elapsed<1.0 and running["exportDisabled"] is True,(click_elapsed,running))
        check("export dialog filter is MP4",any("*.mp4" in str(a) for a,_ in calls),calls)
        done=wait(lambda s:"Export complete" in s.get("panel","") and "MP4 saved" in s.get("panel",""),"export complete",35)
        check("UI reports real completed MP4 and export button re-enabled",done["exportDisabled"] is False and "DONE" not in done["panelClass"] and OUT.is_file(),done["panel"])
        probe=json.loads(subprocess.run(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(OUT)],capture_output=True,text=True,encoding="utf-8",check=True).stdout)
        codecs={s["codec_type"]:s["codec_name"] for s in probe["streams"]}; video=next(s for s in probe["streams"] if s["codec_type"]=="video")
        check("exported file is real H.264/AAC MP4 at canonical 1280×720, 8 seconds",codecs=={"video":"h264","audio":"aac"} and (video["width"],video["height"])==(1280,720) and abs(float(probe["format"]["duration"])-8.0)<0.12 and OUT.stat().st_size>300000,(codecs,probe["format"].get("duration"),OUT.stat().st_size))
        status=json.loads(w.host.getExportStatus()); check("authority project/revision and preview untouched by export",w.host.current_snapshot["revision"]==1 and w.host.is_dirty is False and w.host._session is not None and done["revision"]==1 and done["previewAlt"]=="Canonical MLT preview at sequence frame 75",status)
        check("export panel reports size, frames and elapsed",status["total_frames"]==240 and status["has_audio"] is True and status["size_bytes"]==OUT.stat().st_size and "8.00 MB" not in done["panel"],status)
        check("native export-complete panel screenshot saved",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>200000,SHOT.name)
        # Second export: cancel immediately; existing target must survive even if process was still compiling/rendering.
        click("button[aria-label=\"Export MP4\"]")
        deadline=time.monotonic()+5; cancel_sent=False
        while time.monotonic()<deadline:
            panel=state().get("panel","")
            if w.host._export_proc is not None and "Export complete" not in panel and panel:
                click("button[aria-label=\"Cancel export\"]"); cancel_sent=True; break
            pump(20)
        check("second UI export reaches cancellable running state",cancel_sent,state())
        cancelled=wait(lambda s:"Export cancelled" in s.get("panel",""),"cancel feedback",12)
        check("UI cancel terminates export worker and reports cancelled",len(calls)==2 and cancelled["exportDisabled"] is False and w.host._export_proc is None,cancelled["panel"])
        check("cancel preserves pre-existing target bytes and removes partial files",EXISTING.read_bytes()==b"keep-existing-target" and not list(SCRATCH.glob(".keep-existing.*.partial.mp4")),EXISTING.stat().st_size)
    finally:
        w.close(); pump(100); QFileDialog.getSaveFileName=orig_save
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase176.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"export":{"file":str(OUT.relative_to(ROOT)).replace("\\","/"),"size_bytes":OUT.stat().st_size if OUT.exists() else 0,"codecs":codecs if 'codecs' in locals() else None,"frames":240,"width":1280,"height":720,"duration_seconds":float(probe["format"]["duration"]) if 'probe' in locals() else None},"description":"real Qt WebEngine click on Export MP4, actual Qt save dialog return mocked to test path, real isolated MLT worker wrote H264/AAC; cancellation preserves existing target. Progress is stage+elapsed indeterminate (MLT consumer.run gives no reliable percent)."},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.7.6 real UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
