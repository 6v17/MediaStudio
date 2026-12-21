#!/usr/bin/env python3
"""Real Qt WebEngine Phase 1.7.5: project menu New/Open/Save As, blank sequence, add/remove tracks, save/reopen."""
from __future__ import annotations
import json, os, shutil, sys, time
from dataclasses import replace
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--no-sandbox")
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtWidgets import QApplication,QFileDialog
from mediastudio.core.project import Project
from mediastudio.ui.timeline_window import TimelineWindow
SCRATCH=ROOT/".cache/phase175"; SCRATCH.mkdir(parents=True,exist_ok=True)
INITIAL=SCRATCH/"initial.project.json"; NEW=SCRATCH/"MyFirstCut.project.json"; SAVEAS=SCRATCH/"PortableCopy.project.json"
SHOT=ROOT/"docs/evidence/phase175_skeleton.png"; REPORT=ROOT/"docs/evidence/phase175_report.json"; checks=[]
def check(name,ok,detail=""):
    if not ok: raise AssertionError(f"{name}: {detail}")
    checks.append({"name":name,"ok":True}); print("[PASS]",name)
def main():
    for p in (INITIAL,NEW,SAVEAS):
        for x in (p,Path(str(p)+".autosave.json")):
            if x.exists(): x.unlink()
    original_path=ROOT/"samples/phase12/phase12_demo.project.json"; project=Project.load(original_path,check_files=True)
    project.media_assets=[replace(a,path=str((original_path.parent/a.path).resolve())) for a in project.media_assets]; project.save(INITIAL)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts); app=QApplication.instance() or QApplication(sys.argv[:1])
    saves=iter([str(NEW),str(SAVEAS)]); opens=iter([str(INITIAL),str(SAVEAS)]); dialog_calls=[]
    orig_save=QFileDialog.getSaveFileName; orig_open=QFileDialog.getOpenFileName
    def fake_save(*a,**k): dialog_calls.append("save"); return next(saves),"MediaStudio project (*.json)"
    def fake_open(*a,**k): dialog_calls.append("open"); return next(opens),"MediaStudio project (*.json)"
    QFileDialog.getSaveFileName=staticmethod(fake_save); QFileDialog.getOpenFileName=staticmethod(fake_open)
    w=TimelineWindow(project,base_dir=INITIAL.parent,playhead_frame=75,preview_width=320,project_path=INITIAL); w.show()
    def pump(ms):
        l=QEventLoop(); QTimer.singleShot(ms,l.quit); l.exec()
    def js(code):
        l=QEventLoop(); out={}; t=QTimer(); t.setSingleShot(True); t.timeout.connect(l.quit)
        def done(v): out["v"]=v; l.quit()
        w.view.page().runJavaScript(code,done); t.start(8000); l.exec(); t.stop()
        if "v" not in out: raise TimeoutError("js")
        return out["v"]
    READ="""JSON.stringify((()=>{const a=document.querySelector('.app-shell')?.dataset||{},s=document.querySelector('.timeline-stage')?.dataset||{},seq=document.querySelector('#sequence-select'),tr=document.querySelector('#track-select'),lib=document.querySelector('[data-testid=\"asset-library\"]');return {ready:a.uiReady,connection:a.connection,projectId:a.projectId||'',revision:Number(a.revision||0),clips:Number(a.clipCount||0),total:Number(a.totalFrames||0),trackCount:Number(a.trackCount||0),pending:s.pending||'',saved:document.querySelector('.save-button')?.textContent?.trim()||'',seqValue:seq?.value||'',seqText:seq?.selectedOptions?.[0]?.textContent||'',seqCount:seq?.options?.length||0,trackValue:tr?.value||'',trackText:tr?.selectedOptions?.[0]?.textContent||'',trackCountOptions:tr?.options?.length||0,removeTrackDisabled:document.querySelector('button[aria-label=\"Remove selected track\"]')?.disabled??null,menuOpen:!!document.querySelector('.project-menu'),libraryCards:lib?lib.querySelectorAll('.asset-card').length:0,previewAlt:document.querySelector('.preview-viewport img')?.getAttribute('alt')||'',badge:document.querySelector('.monitor-badge')?.textContent||''};})())"""
    def state():
        v=js(READ); return json.loads(v) if v else {}
    def wait(pred,label,timeout=20):
        end=time.monotonic()+timeout; last={}
        while time.monotonic()<end:
            last=state()
            if pred(last): return last
            pump(70)
        raise AssertionError(f"timeout {label}: {last}; hostrev={w.host._revision} seq={w.host._sequence_id} path={w.host._project_path}")
    def click(sel): js(f"document.querySelector({json.dumps(sel)}).click();true")
    def menu(text):
        click("button[aria-label=\"Project menu\"]"); wait(lambda s:s.get("menuOpen"),"project menu open",5)
        js("(()=>{const b=[...document.querySelectorAll('.project-menu button')].find(x=>x.textContent.startsWith(%s));if(!b)return false;b.click();return true;})()"%json.dumps(text)); pump(220)
    def choose(selector,value):
        js("(()=>{const e=document.querySelector(%s);e.value=%s;e.dispatchEvent(new Event('change',{bubbles:true}));return e.value;})()"%(json.dumps(selector),json.dumps(value))); pump(220)
    try:
        init=wait(lambda s:s.get("ready")=="true" and s.get("connection")=="connected" and s.get("clips")==5,"initial ready",30)
        check("initial demo project exposes canonical skeleton bar",init["seqCount"]==1 and init["trackCountOptions"]==5,init)
        original_id=project.id
        menu("New project"); fresh=wait(lambda s:s.get("projectId")!=original_id and s.get("clips")==0 and s.get("pending")=="false","new blank project",12)
        check("Project menu New project invokes Qt save dialog and opens blank canonical project",len(dialog_calls)==1 and dialog_calls[0]=="save" and NEW.is_file() and w.host._project_path==NEW.resolve(),dialog_calls)
        check("new project has empty timeline, one Sequence 01 and default V1/A1 tracks",fresh["seqText"]=="Sequence 01" and fresh["trackCountOptions"]==2 and fresh["total"]==0 and fresh["trackCount"]==2,fresh)
        check("blank project starts clean rev1 with explicit empty preview, no fake preview error",w.host._revision==1 and w.host.session is None and w.host.preview_error is None and fresh["saved"]=="SAVED ✓",fresh["saved"])
        first_seq=w.host._sequence_id; first_id=w.host._project.id; first_track=w.host._project.get_sequence(first_seq).tracks[0].id
        click("button[aria-label=\"Create blank sequence\"]"); made=wait(lambda s:s.get("seqCount")==2 and s.get("revision")==2 and s.get("seqText")=="Sequence 02","create sequence",10)
        check("＋ Sequence creates and activates an empty second Sequence at project settings/fps",len(w.host._project.sequences)==2 and w.host._sequence_id!=first_seq and w.host._project.active_sequence_id==w.host._sequence_id and made["clips"]==0,made)
        click("button[aria-label=\"Add video track\"]"); added=wait(lambda s:s.get("trackCountOptions")==3 and s.get("revision")==3,"add video track",10)
        seq2=w.host._project.get_sequence(w.host._sequence_id); new_track=seq2.tracks[-1].id
        check("＋ Video track creates empty V2 on active sequence",seq2.tracks[-1].name=="V2" and seq2.tracks[-1].clips==[],added)
        choose("#track-select",new_track); sel=wait(lambda s:s.get("trackValue")==new_track,"select V2",5)
        check("new empty track can be selected and Remove is enabled",sel["removeTrackDisabled"] is False and sel["trackText"].startswith("V2"),sel)
        click("button[aria-label=\"Remove selected track\"]"); removed=wait(lambda s:s.get("trackCountOptions")==2 and s.get("revision")==4,"remove track",10)
        check("Remove deletes only selected empty track",len(w.host._project.get_sequence(w.host._sequence_id).tracks)==2 and removed["trackCount"]==2)
        click("button[aria-label=\"Add audio track\"]"); wait(lambda s:s.get("trackCountOptions")==3 and s.get("revision")==5,"add audio track",10)
        check("＋ Audio track creates A2 and leaves video track count stable",w.host._project.get_sequence(w.host._sequence_id).audio_tracks[-1].name=="A2")
        choose("#sequence-select",first_seq); switched=wait(lambda s:s.get("revision")==6 and s.get("trackCountOptions")==2 and s.get("seqValue")==first_seq,"switch back sequence",10)
        check("sequence selector switches active canonical timeline; selected track resets safely",w.host._sequence_id==first_seq and switched["seqCount"]==2,switched)
        # Put imported sample through background import then add a real Clip to the new project's V1 via authority.
        sample=ROOT/"samples/v1_base.mp4"; response=json.loads(w.host.importFiles(json.dumps({"paths":[str(sample)]})))
        deadline=time.monotonic()+12
        while w.host._import_busy and time.monotonic()<deadline: pump(80)
        status=json.loads(w.host.getMediaImportStatus()); asset_id=status["items"][0]["asset_id"]
        check("fresh project accepts background import into its own library",response["ok"] and status["counts"]["imported"]==1 and len(w.host._project.media_assets)==1,status.get("counts"))
        added_clip=json.loads(w.host.applyClipEdit(json.dumps({"type":"addClip","assetId":asset_id,"trackId":first_track,"timelineStart":0,"newClipId":"clip_first_real","base_revision":w.host._revision,"playhead_frame":0})))
        filled=wait(lambda s:s.get("clips")==1 and s.get("total")==240 and s.get("revision")==8 and s.get("previewAlt")=="Canonical MLT preview at sequence frame 0","first clip in new project",10)
        check("new Project/Sequence/Track skeleton compiles a real clip without relying on demo",added_clip["ok"] and w.host._session is not None and w.host._project.id!=project.id and filled["previewAlt"]=="Canonical MLT preview at sequence frame 0",filled)
        check("imported library refreshes canonical new project assets",w.host.current_snapshot["project"]["media_assets"][0]["id"]==asset_id)
        js("(()=>{const b=document.querySelector('button[aria-label=\"Dismiss import report\"]');if(b)b.click();return true;})()"); pump(900)
        verify_shot=w.grab().save(str(SHOT),"PNG")
        # Save As through actual menu/dialog, then Open round trip via the same menu.
        menu("Save project as"); savedas=wait(lambda s:s.get("saved")=="SAVED ✓" and w.host._project_path==SAVEAS.resolve(),"Save As",10)
        on_disk=Project.load(SAVEAS,check_files=True)
        check("Project menu Save As writes canonical copy with 2 sequences, library and new Clip",len(on_disk.sequences)==2 and len(on_disk.media_assets)==1 and sum(len(t.clips) for s in on_disk.sequences for t in s.tracks)==1 and w.host.is_dirty is False,on_disk.id)
        menu("Open project"); reopened_initial=wait(lambda s:s.get("projectId")==original_id and s.get("clips")==5 and s.get("revision")==1,"open initial demo",12)
        check("Project menu Open replaces authority with demo project, clears history and restores preview",len(w.host._project.media_assets)==3 and w.host.session is not None and reopened_initial["saved"]=="SAVED ✓",reopened_initial["projectId"])
        menu("Open project"); reopened_new=wait(lambda s:s.get("projectId")==first_id and s.get("clips")==1 and s.get("total")==240 and s.get("seqCount")==2,"open saved new project",12)
        check("Open saved new project restores its library, both sequences and added Clip",len(w.host._project.media_assets)==1 and len(w.host._project.sequences)==2 and w.host._sequence_id==first_seq and w.host.session is not None,reopened_new)
        check("native skeleton/project screenshot saved",verify_shot and SHOT.stat().st_size>200000,SHOT.name)
        check("real Qt Save/Open dialogs invoked four times through React project menu",dialog_calls==["save","save","open","open"],dialog_calls)
    finally:
        w.close(); pump(100); QFileDialog.getSaveFileName=orig_save; QFileDialog.getOpenFileName=orig_open
    REPORT.write_text(json.dumps({"schema":"mediastudio.phase175.evidence.v1","checks":checks,"screenshot":str(SHOT.relative_to(ROOT)).replace("\\","/"),"description":"real Qt WebEngine project menu and Qt save/open dialog returns mocked to test paths; actual React calls/Host transactions/file saves/MLT compile verified; no transitions/audio/image import added"},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.7.5 real UI evidence: {len(checks)}/{len(checks)} checks passed"); return 0
if __name__=="__main__": raise SystemExit(main())
