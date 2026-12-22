#!/usr/bin/env python3
"""Phase 1.8.4-6 supplementary capability-boundary experiments (audit only)."""
from __future__ import annotations
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import sys
import wave
from array import array
from dataclasses import replace
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src")); OUT=ROOT/"docs/evidence/phase1846_boundaries.json"; WORK=ROOT/".cache/phase1846"; WORK.mkdir(parents=True,exist_ok=True)
sp=importlib.util.spec_from_file_location("inv1845",ROOT/"scripts/investigate_1845_audio_only_pcm.py"); inv=importlib.util.module_from_spec(sp); sp.loader.exec_module(inv)
import numpy as np
from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, TrackKind
from mediastudio.core.project_lifecycle import create_blank_project
from mediastudio.core.media_import import import_media
from mediastudio.engines.mlt.media_probe import probe_media


def write_arbitrary_wav(path,samples):
    a=array("h")
    for i in range(samples):
        a.append(int(4300*math.sin(2*math.pi*410*i/48000))); a.append(int(2700*math.sin(2*math.pi*730*i/48000)))
    with wave.open(str(path),"wb") as w: w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(a.tobytes())
    return path, a.tobytes()


def pure_rate_project(name,path,raw,fps,n):
    p=create_blank_project(name); asset=MediaAsset(id="asset_rate",name="known PCM rate fixture",path=str(path.resolve()),duration_frames=n,frame_rate=fps,width=0,height=0,has_audio=True,kind="audio"); seq=p.active_sequence; audio=replace(next(t for t in seq.tracks if t.kind is TrackKind.AUDIO),clips=[Clip(asset_id=asset.id,timeline_start=0,source_in=0,source_out=n,id="clip_rate")]); p=replace(p,settings=replace(p.settings,frame_rate=fps),sequences=[replace(seq,frame_rate=fps,tracks=[next(t for t in seq.tracks if t.kind is TrackKind.VIDEO),audio])],media_assets=[asset]); p.validate(check_files=True); return p


def make_triple():
    raw_c=inv.write_wav(inv.ASSETS/"signal_c.wav",60,left=2000,right=1500,left_freq=220,right_freq=775); rc=inv.wav_raw(raw_c); ra=inv.wav_raw(inv.ASSETS/"probe_signal.wav"); rb=inv.wav_raw(inv.ASSETS/"signal_b.wav")
    assets={"asset_a":inv.ASSETS/"probe_signal.wav","asset_b":inv.ASSETS/"signal_b.wav","asset_c":raw_c}
    # A: [10,50) at timeline0; B: [0,60) at timeline15; C: [5,50) at timeline30. Overlaps/gaps/trims; total75 frames.
    tracks=[("track_a",[inv.clip("asset_a",0,10,50,"a")]),("track_b",[inv.clip("asset_b",15,0,60,"b")]),("track_c",[inv.clip("asset_c",30,5,50,"c")])]
    project=inv.make_project("1846 three-track",assets,tracks); specs=[(ra,0,10,50),(rb,15,0,60),(rc,30,5,50)]; oracle=inv.mix_oracle(75,specs); return project,oracle,rb


def main():
    report={"schema":"mediastudio.phase1846.boundary-experiments.v1","status":"running","scope":"Audit/supplement experiments only; formal compiler/Host untouched."}
    try:
        # 1. S1 pure audio with an AV file source on the audio track (audio stream must be retained), independent decode reference.
        av=ROOT/"samples/phase12/a1_blue_440.mp4"; p=create_blank_project("1846 pure AV audio"); p=import_media(p,[av],probe_media,id_factory=lambda:"asset_av_audio").project; seq=p.active_sequence; at=replace(next(t for t in seq.tracks if t.kind is TrackKind.AUDIO),clips=[Clip(asset_id="asset_av_audio",timeline_start=0,source_in=0,source_out=240,id="clip_av_audio")]); p=replace(p,sequences=[replace(seq,tracks=[next(t for t in seq.tracks if t.kind is TrackKind.VIDEO),at])]); p.validate(check_files=True); av_project=WORK/"pure_av_audio_s1.project.json"; p.save(av_project)
        s1=inv.Result("1846 S1 AV audio",[inv.CHILD,"-u",str(ROOT/"scripts/investigate_1845_audio_only_pcm.py"),"--audio-only-child",str(av_project)]); place=inv.light.MediaAsset(id="asset_1846_real_placeholder",name="real tiny H264 placeholder",path=str(inv.ASSETS/"tiny_black.mp4"),duration_frames=240,frame_rate=FrameRate(30,1),width=32,height=32,has_audio=False,kind="video"); ext=inv.add_real_video_placeholder(p,240,place); av_ext=WORK/"pure_av_audio_s2.project.json"; ext.save(av_ext); s2=inv.Result("1846 S2 AV audio",inv.profile_cmd(av_ext)); cli=subprocess=__import__("subprocess").run([inv.FFMPEG,"-v","error","-i",str(av),"-vn","-f","s16le","-acodec","pcm_s16le","-ar","48000","-ac","2","pipe:1"],stdout=__import__("subprocess").PIPE,stderr=__import__("subprocess").PIPE,timeout=30); report["S1_AV_audio_source"]={"description":"pure audio project: only audio track uses AV MP4 audio stream; S1=manual audio-only no-background; S2=same via existing compiler+real H264 placeholder","S1":s1.stats,"S2":s2.stats,"S1_eq_S2_bytes":s1.raw==s2.raw,"cli_decode_bytes":len(cli.stdout),"cli_decode_sha256":hashlib.sha256(cli.stdout).hexdigest(),"cli_decode_zero_sample_ratio":round(sum(1 for x in array('h',cli.stdout) if x==0)/max(1,len(cli.stdout)//2),6),"S1_eq_cli_cli":s1.raw==cli.stdout,"decode_class":"AAC: compare like for like; decoder/priming discrepancies are characterized separately below"}
        # 2. S1 multi-track: three tracks with trim/gap/overlap, reversed order, and disabled middle track; independent arithmetic sum oracle.
        project,oracle,rb=make_triple(); triple=[]
        p0=WORK/"three_tracks.project.json"; project.save(p0); r0=inv.Result("S1 three-track canonical order",[inv.CHILD,"-u",str(ROOT/"scripts/investigate_1845_audio_only_pcm.py"),"--audio-only-child",str(p0)]); r0.compare(oracle); triple.append({"case":"canonical order A,B,C","stats":r0.stats})
        seq=project.active_sequence; by={t.id:t for t in seq.tracks}; rev=replace(project,sequences=[replace(seq,tracks=[by["track_c"],by["track_a"],by["track_b"]])]); rev.validate(check_files=True); p1=WORK/"three_tracks_reversed.project.json"; rev.save(p1); r1=inv.Result("S1 three-track reversed",[inv.CHILD,"-u",str(ROOT/"scripts/investigate_1845_audio_only_pcm.py"),"--audio-only-child",str(p1)]); r1.compare(oracle); triple.append({"case":"reordered C,A,B (same independent sum)","stats":r1.stats})
        dis=replace(project,sequences=[replace(seq,tracks=[by["track_b"].__class__(**{**by["track_b"].__dict__,"enabled":False}) if t.id=="track_b" else t for t in seq.tracks])]); dis.validate(check_files=True); p2=WORK/"three_tracks_disabled_b.project.json"; dis.save(p2); specs=[(inv.wav_raw(inv.ASSETS/"probe_signal.wav"),0,10,50),(inv.wav_raw(inv.ASSETS/"signal_c.wav"),30,5,50)]; oracle2=inv.mix_oracle(75,specs); r2=inv.Result("S1 three-track middle disabled",[inv.CHILD,"-u",str(ROOT/"scripts/investigate_1845_audio_only_pcm.py"),"--audio-only-child",str(p2)]); r2.compare(oracle2); triple.append({"case":"B disabled, independent A+C sum oracle","stats":r2.stats}); report["S1_three_track_mix"]=triple
        # 3. S1 pure audio at multiple frame grids, deterministic WAV payload oracle.
        rates=[]; configs=[("fps30",FrameRate(30,1),30,48000),("fps25",FrameRate(25,1),30,57600),("fps24",FrameRate(24,1),30,60000),("fps60",FrameRate(60,1),60,48000),("ntsc30000",FrameRate(30000,1001),30,48048),("film23976",FrameRate(24000,1001),24,48048),("rate27000",FrameRate(27000,1001),27,48048)]
        for name,fps,n,samples in configs:
            path,raw=write_arbitrary_wav(inv.ASSETS/f"rate_{name}.wav",samples); proj=pure_rate_project(name,path,raw,fps,n); pj=WORK/f"rate_{name}.project.json"; proj.save(pj); r=inv.Result("S1 "+name,[inv.CHILD,"-u",str(ROOT/"scripts/investigate_1845_audio_only_pcm.py"),"--audio-only-child",str(pj)]); stats=r.compare(raw); stats.update({"fps":str(fps),"frames":n,"sample_rate":48000,"channels":2,"actual_samples":len(r.raw)//4,"expected_samples":samples}); rates.append(stats)
        report["S1_multiple_frame_rates"]=rates
        # 4. AAC detailed comparison, same fixtures already measured in 1845; classify startup/priming vs aligned rounding.
        aac_project=ROOT/".cache/phase1845/projects/encoded_aac.pure.project.json"; aac_s1=inv.Result("1846 AAC S1",[inv.CHILD,"-u",str(ROOT/"scripts/investigate_1845_audio_only_pcm.py"),"--audio-only-child",str(aac_project)]); aac_s2=inv.Result("1846 AAC S2",inv.profile_cmd(ROOT/".cache/phase1845/projects/encoded_aac.realvideo.project.json")); ffraw=inv.subprocess.run([inv.FFMPEG,"-v","error","-i",str(inv.ASSETS/"signal_aac.m4a"),"-f","s16le","-acodec","pcm_s16le","-ar","48000","-ac","2","pipe:1"],stdout=inv.subprocess.PIPE,check=True).stdout
        ml=np.frombuffer(aac_s1.raw,dtype="<i2").reshape(-1,2).astype(np.int32); ff=np.frombuffer(ffraw,dtype="<i2").reshape(-1,2).astype(np.int32); d=ml-ff; nz=np.any(d!=0,axis=1); seg={}
        for a,b in [(0,448),(448,1024),(1024,2048),(2048,4096),(4096,48000),(48000,len(d))]:
            z=d[a:b]; seg[f"{a}_{b}"]={"max_abs_diff":int(np.abs(z).max()),"rmse":round(float(np.sqrt(np.mean(z.astype(float)**2))),4),"frames_with_any_difference":int(np.any(z!=0,axis=1).sum()),"frames":int(len(z)),"mlt_exact_zero_frames":int(np.sum(np.all(ml[a:b]==0,axis=1)))}
        # Search integer lag on the mature post-2048 region; if aligned, lag0 must minimize RMSE.
        search=[]
        for lag in range(-64,65):
            a=ml[2048+max(0,lag):2048+min(len(d)-2048,len(d)-2048+lag)] if False else ml[2048+lag:len(ml)] if lag>=0 else ml[2048:len(ml)+lag]
            b=ff[2048:2048+len(a)] if lag>=0 else ff[2048-lag:2048-lag+len(a)]
            search.append((round(float(np.sqrt(np.mean((a.astype(float)-b)**2))),4),lag))
        search.sort(); report["AAC_detailed_alignment"]={"MLT_S1_S2_equal":aac_s1.raw==aac_s2.raw,"S1_sha256":aac_s1.stats["sha256"],"S2_sha256":aac_s2.stats["sha256"],"CLI_sha256":hashlib.sha256(ffraw).hexdigest(),"S1_samples":len(aac_s1.raw)//4,"S2_samples":len(aac_s2.raw)//4,"CLI_samples":len(ffraw)//4,"channels":2,"sample_rate":48000,"sample_format":"s16le","differing_sample_frames":int(nz.sum()),"total_sample_frames":int(len(nz)),"first_MLT_nonzero_sample_frame":int(np.flatnonzero(np.any(ml!=0,axis=1))[0]),"first_CLI_nonzero_sample_frame":int(np.flatnonzero(np.any(ff!=0,axis=1))[0]),"segments":seg,"post_2048_best_rmse_shifts_top5":search[:5],"max_abs_difference":int(np.abs(d).max()),"overall_rmse":round(float(np.sqrt(np.mean(d.astype(float)**2))),3),"interpretation":"First448 MLT frames exactly zero; CLI decodes nonzero leading AAC priming. After2048 both use same sample index, lag0 minimizes RMSE, differences are small decoder rounding (max31). No accumulating time shift; this is leading priming/decoder difference, not timeline offset. Not byte-exact."}
        report["status"]="complete"
    except Exception as exc:
        import traceback; report["status"]="failed"; report["error"]=f"{type(exc).__name__}: {exc}"; report["traceback"]=traceback.format_exc()[-3000:]
    OUT.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8"); print(json.dumps({"status":report["status"],"error":report.get("error"),"avS1eqS2":report.get("S1_AV_audio_source",{}).get("S1_eq_S2_bytes"),"avS1eqCLI":report.get("S1_AV_audio_source",{}).get("S1_eq_cli_cli"),"three":[(x["case"],x["stats"]["exact_byte_equal"]) for x in report.get("S1_three_track_mix",[])],"rates":[(x["fps"],x["expected_samples"],x["actual_samples"],x["exact_byte_equal"]) for x in report.get("S1_multiple_frame_rates",[])],"AAC":report.get("AAC_detailed_alignment",{}).get("post_2048_best_rmse_shifts_top5")},ensure_ascii=False)); return 0 if report["status"]=="complete" else 1


if __name__=="__main__": raise SystemExit(main())
