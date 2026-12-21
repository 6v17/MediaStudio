#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.7.8: import WAV → audio library card → drag to A1 → black-frame MLT preview → export with audible signal."""
from __future__ import annotations
import base64, json, os, re, subprocess, sys, time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication,QFileDialog
from mediastudio.core.project import Project
from mediastudio.core.project_lifecycle import create_blank_project
from mediastudio.ui.timeline_window import TimelineWindow
SCRATCH=ROOT/".cache/phase178"; SCRATCH.mkdir(parents=True,exist_ok=True)
PROJECT=SCRATCH/"AudioDesk.project.json"; WAV=SCRATCH/"tone_440.wav"; OUT=ROOT/"exports/mediastudio_phase178_audio_only.mp4"
SHOT=ROOT/"docs/evidence/phase178_audio_import.png"; REPORT=ROOT/"docs/evidence/phase178_report.json"; checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    for p in (PROJECT,WAV,OUT,Path(str(PROJECT)+".autosave.json")):
        if p.exists(): p.unlink()
    subprocess.run(["ffmpeg","-y","-v","error","-f","lavfi","-i","sine=frequency=440:duration=1.5","-c:a","pcm_s16le",str(WAV)],check=True)
    project=create_blank_project("Audio Desk"); project.save(PROJECT)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    orig_files=QFileDialog.getOpenFileNames; orig_save=QFileDialog.getSaveFileName; dialog_calls=[]
    def fake_files(*a,**k): dialog_calls.append("files"); return [str(WAV)],"Video files (*.mp4);;All files (*.*)"
    def fake_save(*a,**k): dialog_calls.append("save"); return str(OUT),"MPEG-4 video (*.mp4)"
    QFileDialog.getOpenFileNames=staticmethod(fake_files); QFileDialog.getSaveFileName=staticmethod(fake_save)
    w=TimelineWindow(project,base_dir=SCRATCH,project_path=PROJECT,playhead_frame=0,preview_width=320); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},s=document.querySelector('.timeline-stage')?.dataset||{},imp=document.querySelector('[data-testid=\"import-panel\"]'),exp=document.querySelector('[data-testid=\"export-panel\"]'),lib=document.querySelector('[data-testid=\"asset-library\"]'),g=document.querySelector('[data-testid=\"drop-ghost\"]'),det=document.querySelector('[data-testid=\"asset-detail\"]');return {ready:a.uiReady,connection:a.connection,revision:Number(a.revision||0),clips:Number(s.clipCount||0),total:Number(s.totalFrames||0),pending:s.pending||'',dragged:a.draggedAsset||'',cards:lib?lib.querySelectorAll('.asset-card').length:0,library:!!lib,audioPlaceholder:lib?.querySelector('.asset-thumb-placeholder small')?.textContent||'',detail:det?det.textContent.replace(/\\s+/g,' ').trim():'',importPanel:imp?imp.textContent.replace(/\\s+/g,' ').trim():'',exportPanel:exp?exp.textContent.replace(/\\s+/g,' ').trim():'',ghost:g?{valid:g.dataset.valid,track:g.dataset.trackId,frame:Number(g.dataset.frame),code:g.dataset.code}:null,previewAlt:document.querySelector('.preview-viewport img')?.getAttribute('alt')||'',saved:document.querySelector('.save-button')?.textContent?.trim()||''};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=20):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(70)
        raise AssertionError(f"timeout {label}: {last}; hostrev={w.host._revision} assets={[a.to_dict() for a in w.host._project.media_assets]} err={w.host.preview_error}")
    def click(sel): js(f"document.querySelector({json.dumps(sel)}).click();true")
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("connection")=="connected" and s.get("clips")==0,"blank ready",30)
        click("button[aria-label=\"Import media files\"]")
        imported=wait(lambda s:"Import complete" in s.get("importPanel","") and "1 imported" in s.get("importPanel","") and s.get("cards")==1,"audio import",25)
        asset=w.host._project.media_assets[0]
        check("Import dialog accepts real WAV from All files; background probe/import adds audio library entry",len(dialog_calls)==1 and dialog_calls[0]=="files" and asset.kind=="audio" and asset.path==str(WAV.resolve()),asset.to_dict())
        check("audio-only asset canonical metadata: 45 frames at project 30fps, 0×0, has_audio true",(asset.duration_frames,asset.frame_rate.num,asset.frame_rate.den,asset.width,asset.height,asset.has_audio)==(45,30,1,0,0,True))
        check("React library shows audio-only placeholder and metadata instead of missing thumbnail",imported["audioPlaceholder"]=="audio only" and imported["cards"]==1,imported)
        check("background import committed authoritatively revision2, clean timeline 0 clips",imported["revision"]==2 and w.host._revision==2 and imported["total"]==0,imported)
        click("button[aria-label=\"Select asset tone_440\"]"); detail=wait(lambda s:"Audio only" in s.get("detail","") and "AUDIO" in s.get("detail",""),"audio detail",6)
        check("selected detail labels audio-only asset and project grid", "45 frames" in detail["detail"] or "1.50 s" in detail["detail"],detail["detail"])
        dismiss=js("(()=>{const b=document.querySelector('button[aria-label=\"Dismiss import report\"]');if(b)b.click();return !!b;})()")
        pump(250)
        # Synthetic HTML5 drag on real React handlers; blank seq rows: V1 y42..102, A1 y108..160.
        js("(()=>{const src=document.querySelector('[aria-label=\"Select asset tone_440\"]');const dt=new DataTransfer();window.__audiodt=dt;src.dispatchEvent(new DragEvent('dragstart',{bubbles:true,cancelable:true,dataTransfer:dt}));return true;})()"); pump(250)
        def drag(kind,frame,y):
            js("(()=>{const s=document.querySelector('.timeline-stage'),r=s.getBoundingClientRect(),d=s.dataset;const x=232+(%d-Number(d.scrollFrame))*Number(d.pxPerFrame);s.dispatchEvent(new DragEvent('%s',{bubbles:true,cancelable:true,clientX:r.left+x,clientY:r.top+%d,dataTransfer:window.__audiodt}));return true;})()"%(frame,kind,y)); pump(250)
        drag("dragover",1,134)
        audio_track_id=w.host._project.get_sequence(w.host._sequence_id).audio_tracks[0].id
        ghost=wait(lambda s:s.get("ghost") and s["ghost"]["valid"]=="true" and s["ghost"]["track"]==audio_track_id,"valid audio drop ghost",5)
        check("audio asset can be dropped on audio track at integer frame1",ghost["ghost"]["valid"]=="true" and ghost["ghost"]["frame"]==1,ghost)
        drag("drop",1,134); placed=wait(lambda s:s.get("revision")==3 and s.get("clips")==1 and s.get("total")==46 and s.get("previewAlt")=="Canonical MLT preview at sequence frame 0","audio clip placed",12)
        seq=w.host._project.get_sequence(w.host._sequence_id); clip=seq.audio_tracks[0].clips[0]
        check("drop creates authoritative Clip on A1 only, source0..45, no video-track Clip",len(seq.video_tracks[0].clips)==0 and clip.asset_id==asset.id and (clip.timeline_start,clip.source_in,clip.source_out)==(1,0,45),(clip.id,clip.source_out))
        raw=json.loads(w.host.getPreview()); im=QImage.fromData(base64.b64decode(raw["data_url"].split(",",1)[1]),"PNG"); c=im.pixelColor(im.width()//2,im.height()//2)
        check("audio-only timeline compiles real MLT black video background (0,0,0) with session",w.host.session is not None and w.host.session.info.has_audio is True and (c.red(),c.green(),c.blue())==(0,0,0),(c.red(),c.green(),c.blue()))
        pump(350); check("native audio asset + A1 clip screenshot saved",w.grab().save(str(SHOT),"PNG") and SHOT.stat().st_size>100000,SHOT.name)
        # Desktop export via real button and dialog: black H264 + audible AAC sine from audio-only track.
        click("button[aria-label=\"Export MP4\"]"); done=wait(lambda s:"Export complete" in s.get("exportPanel","") and "MP4 saved" in s.get("exportPanel",""),"audio-only export done",30)
        probe=json.loads(subprocess.run(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(OUT)],capture_output=True,text=True,encoding="utf-8",check=True).stdout)
        codecs={s["codec_type"]:s["codec_name"] for s in probe["streams"]}
        check("desktop export of audio-only timeline writes real H264/AAC MP4 (46 frames, ~1.53s)",len(dialog_calls)==2 and dialog_calls[1]=="save" and codecs=={"video":"h264","audio":"aac"} and abs(float(probe["format"]["duration"])-46/30)<0.15 and OUT.stat().st_size>10000,(codecs,OUT.stat().st_size,probe["format"].get("duration")))
        analysis=subprocess.run(["ffmpeg","-hide_banner","-i",str(OUT),"-af","volumedetect","-f","null","-"],capture_output=True,text=True,encoding="utf-8",errors="replace")
        match=re.search(r"mean_volume: ([-\d.]+) dB",analysis.stderr)
        check("exported AAC is not silence: generated 440Hz tone survives real MLT mix",match is not None and float(match.group(1))>-40.0,match.group(0) if match else analysis.stderr[-300:])
        check("export/leave editing state leaves project revision3 and real preview intact",w.host._revision==3 and w.host.current_snapshot["media_assets"] if False else w.host._revision==3 and w.host.session is not None and w.host.preview_error is None)
        click("button[aria-label=\"Save project\"]"); saved=wait(lambda s:s.get("saved")=="SAVED ✓","save audio project",10)
        disk=Project.load(PROJECT,check_files=True); saved_asset=disk.media_assets[0]; saved_clip=disk.active_sequence.audio_tracks[0].clips[0]
        serialized=json.loads(PROJECT.read_text(encoding="utf-8"))
        check("Save/load preserves audio kind JSON and its independent audio-track Clip",serialized["media_assets"][0]["kind"]=="audio" and saved_asset.kind=="audio" and saved_asset.duration_frames==45 and saved_clip.source_out==45,saved_asset.to_dict())
    finally:
        w.close(); pump(100); QFileDialog.getOpenFileNames=orig_files; QFileDialog.getSaveFileName=orig_save
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase178.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"export":{"file":str(OUT.relative_to(ROOT)).replace("\\","/"),"size_bytes":OUT.stat().st_size if OUT.exists() else 0,"codecs":codecs if 'codecs' in locals() else None,"mean_volume_db":float(match.group(1)) if 'match' in locals() and match else None},"description":"real Qt WebEngine WAV import via mocked Qt dialog return, real ffprobe/background import, real HTML5 drag to A1, real MLT session/black frame, real desktop export H264/AAC and volumedetect. audio playback monitoring not implemented."},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.7.8 real UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
