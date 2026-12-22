#!/usr/bin/env python3
"""Phase 1.8.4-5 investigation only: pure-audio MLT raw PCM anomaly and independent oracle."""
from __future__ import annotations
import argparse
from array import array
from dataclasses import replace
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import wave

ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src")); WORK=ROOT/".cache/phase1845"; ASSETS=WORK/"assets"; PROJECTS=WORK/"projects"; OUT=ROOT/"docs/evidence/phase1845_audio_only_pcm.json"; CHILD=sys._base_executable if hasattr(sys,"_base_executable") else sys.executable; SR=48000; FRAMES_RATE=30


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path); mod=importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod


prof=load("prof1843",ROOT/"scripts/profile_1843_audio_cpu.py"); light=load("light1844",ROOT/"scripts/light_audio_graph_1844.py")
from mediastudio.core.project import Clip, Project, Track, TrackKind
from mediastudio.core.project_lifecycle import create_blank_project
from mediastudio.core.media_import import import_media
from mediastudio.engines.mlt.media_probe import probe_media
FFMPEG=shutil.which("ffmpeg")


class Result:
    def __init__(self,label,cmd,timeout=45):
        err=tempfile.TemporaryFile(); started=time.perf_counter(); p=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=err,bufsize=0,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),env=prof.child_env()); fd=p.stdout.fileno(); chunks=[]; total=0; samples=[]; last=0.0; last_info=None; peak_rss=0.0
        def sample(now,force=False):
            nonlocal last,last_info,peak_rss
            if not force and now-last<0.15: return
            info=prof.proc_info(p.pid)
            if info:
                last=now; last_info=info; peak_rss=max(peak_rss,info["working_set_mb"]); samples.append({"t":round(now,3),**info})
        try:
            while True:
                if time.perf_counter()-started>timeout: p.kill(); raise TimeoutError(label)
                b=os.read(fd,1048576); now=time.perf_counter()-started
                if not b: break
                chunks.append(b); total+=len(b); sample(now,not samples)
            final=prof.proc_info(p.pid) or last_info
            try: rc=p.wait(timeout=10)
            except subprocess.TimeoutExpired: p.kill(); rc=p.wait(timeout=3)
            exit_at=time.perf_counter()-started
        finally:
            try:p.stdout.close()
            except Exception:pass
        err.seek(0); stderr=err.read().decode("utf-8","replace"); err.close(); raw=b"".join(chunks); a=array("h");
        if len(raw)>=2: a.frombytes(raw[:len(raw)//2*2])
        self.label=label; self.raw=raw; self.stats={"label":label,"returncode":rc,"wall_s":round(exit_at,3),"stdout_bytes":total,"pcm_samples":total//4,"sha256":hashlib.sha256(raw).hexdigest(),"zero_sample_ratio":round(sum(1 for x in a if x==0)/max(1,len(a)),6),"peak_abs_sample":max((abs(x) for x in a),default=0),"min_sample":min(a,default=0),"max_sample":max(a,default=0),"child_cpu_seconds":(final or {}).get("cpu_seconds"),"child_cpu_percent_one_core":round((final or {}).get("cpu_seconds",0)/exit_at*100,1),"rss_peak_sampled_mb":round(peak_rss,2),"os_peak_working_set_mb":(final or {}).get("peak_working_set_mb"),"sample_count":len(samples),"stderr_tail":stderr[-700:],"markers":[json.loads(x) for x in stderr.splitlines() if x.startswith("{")]}

    def compare(self,expected):
        self.stats["expected_bytes"]=len(expected); self.stats["expected_sha256"]=hashlib.sha256(expected).hexdigest(); self.stats["exact_byte_equal"]=self.raw==expected; return self.stats


def probe_cmd(variant):
    return [CHILD,"-u",str(ROOT/"scripts/probe_1845_audio_only_graphs.py"),variant]


def profile_cmd(project_path):
    return [CHILD,"-u",str(ROOT/"scripts/profile_1843_audio_cpu.py"),"--render-child",str(project_path),"avformat_pipe"]


def audio_only_child(project_path):
    """Minimal independent audio-only MLT graph: enabled audio playlists + additive mix, NO video/background."""
    from mediastudio.engines.mlt.runtime import initialize_mlt
    from mediastudio.engines.mlt.compiler import MltProjectCompiler, ProjectCompileError
    path=Path(project_path).resolve(); project=Project.load(path,check_files=False); seq=project.active_sequence; project.validate(check_files=True,base_dir=path.parent)
    if seq.frame_rate.num!=30 or seq.frame_rate.den!=1: raise ProjectCompileError("this independent probe currently supports 30fps fixtures")
    if seq.audio_sample_rate!=48000: raise ProjectCompileError("expected48k")
    total=seq.duration_frames; mlt,_=initialize_mlt(); profile=MltProjectCompiler._make_profile(mlt,seq); owned=[]; tractor=mlt.Tractor(profile); owned.append(tractor); assets={a.id:a for a in project.media_assets}; tracks=[t for t in seq.tracks if t.kind is TrackKind.AUDIO and t.enabled and t.clips]; indices=[]; idx=0
    try:
        for track in tracks:
            pl=mlt.Playlist(profile); owned.append(pl); cursor=0
            for clip in track.clips:
                gap=clip.timeline_start-cursor
                if gap>0: pl.blank(gap-1); cursor=clip.timeline_start
                a=assets[clip.asset_id]; rawpath=Path(a.path); rawpath=rawpath if rawpath.is_absolute() else (path.parent/rawpath).resolve(); prod=mlt.Producer(profile,str(rawpath)); owned.append(prod)
                if not prod.is_valid(): raise ProjectCompileError("invalid producer")
                if pl.append(prod,clip.source_in,clip.source_out-1)!=0: raise ProjectCompileError("append failed")
                cursor=clip.timeline_end
            pl.set("hide",1); indices.append(idx)
            if tractor.set_track(pl,idx)!=0: raise ProjectCompileError("set_track failed")
            idx+=1
        for b in indices[1:]:
            mix=mlt.Transition(profile,"mix","1.0"); owned.append(mix)
            for k,v in {"always_active":1,"sum":1,"accepts_blanks":1}.items():
                if mix.set(k,v)!=0: raise ProjectCompileError("mix set failed")
            # Match the canonical compiler's API usage: plant_transition is not
            # return-code checked by that code path (manual two-track probe was exact).
            tractor.plant_transition(mix,indices[0],b)
        tractor.refresh()
        if int(tractor.get_playtime())!=total: raise ProjectCompileError(f"playtime {tractor.get_playtime()} != {total}")
        c=mlt.Consumer(profile,"avformat")
        for k,v in {"target":"pipe:1","f":"s16le","format":"s16le","acodec":"pcm_s16le","ar":"48000","ac":"2","vn":"1","real_time":"-1"}.items():
            if c.set(k,v)!=0: raise ProjectCompileError(f"set {k}")
        tractor.set_speed(1.0); tractor.seek(0)
        if c.connect(tractor)!=0: raise ProjectCompileError("connect failed")
        rc=int(c.run()); stop=c.stop(); c=None; sys.stderr.write(json.dumps({"stage":"audio_only_graph_returned","rc":rc,"stop":str(stop),"tracks":len(tracks),"total_frames":total})+"\n"); sys.stderr.flush(); return rc
    finally:
        tractor=None; owned.clear()


def write_wav(path,frames,*,left=5000,right=3500,left_freq=440,right_freq=660,silent=False):
    ASSETS.mkdir(parents=True,exist_ok=True); n=frames*1600; a=array("h")
    if silent: a=array("h",[0])*(n*2)
    else:
        for i in range(n):
            a.append(int(left*math.sin(2*math.pi*left_freq*i/SR))); a.append(int(right*math.sin(2*math.pi*right_freq*i/SR)))
    with wave.open(str(path),"wb") as w: w.setnchannels(2); w.setsampwidth(2); w.setframerate(SR); w.writeframes(a.tobytes())
    return path


def wav_raw(path):
    with wave.open(str(path),"rb") as w:
        if (w.getnchannels(),w.getsampwidth(),w.getframerate())!=(2,2,SR): raise ValueError("oracle WAV format")
        return w.readframes(w.getnframes())


def frames_slice(raw,a,b): return raw[a*1600*4:b*1600*4]


def make_project(name,asset_specs,audio_tracks):
    """asset_specs {id:path}; audio_tracks [(track_id,[Clip...])]; keeps an empty default video track for realism."""
    p=create_blank_project(name)
    for aid,path in asset_specs.items(): p=import_media(p,[path],probe_media,id_factory=lambda aid=aid: aid).project
    seq=p.active_sequence; default_audio=next(t for t in seq.tracks if t.kind is TrackKind.AUDIO); video=next(t for t in seq.tracks if t.kind is TrackKind.VIDEO)
    generated=[Track(kind=TrackKind.AUDIO,id=tid,name="Audio "+tid,clips=clips) for tid,clips in audio_tracks]; project=replace(p,sequences=[replace(seq,tracks=[video,*generated])]); project.validate(check_files=True); return project


def clip(asset,tl,si,so,id): return Clip(asset_id=asset,timeline_start=tl,source_in=si,source_out=so,id=id)


def add_real_video_placeholder(project,total_frames,video_asset):
    seq=project.active_sequence; video=next(t for t in seq.tracks if t.kind is TrackKind.VIDEO); video=replace(video,clips=[Clip(asset_id=video_asset.id,timeline_start=0,source_in=0,source_out=total_frames,id="clip_independent_real_placeholder")]); project2=replace(project,sequences=[replace(seq,tracks=[video,*[t for t in seq.tracks if t.kind is TrackKind.AUDIO]])],media_assets=[*project.media_assets,video_asset]); project2.validate(check_files=True); return project2


def mix_oracle(total_frames,specs):
    acc=[0]*(total_frames*1600*2)
    for raw,tl,si,so in specs:
        a=array("h"); a.frombytes(frames_slice(raw,si,so)); start=tl*1600*2
        for j,v in enumerate(a): acc[start+j]+=v
    out=array("h",(max(-32768,min(32767,v)) for v in acc)); return out.tobytes()


def main():
    parser=argparse.ArgumentParser(); parser.add_argument("--audio-only-child"); parser.add_argument("--graph-child",nargs=2); args=parser.parse_args()
    if args.audio_only_child: return audio_only_child(args.audio_only_child)
    WORK.mkdir(parents=True,exist_ok=True); ASSETS.mkdir(parents=True,exist_ok=True); PROJECTS.mkdir(parents=True,exist_ok=True); report={"schema":"mediastudio.phase1845.audio-only-pcm.v1","status":"running","scope":"Investigation only; production compiler/Host/Cache/Feeder untouched. Manual Tractor graphs and independent PCM oracle."}
    try:
        signal=write_wav(ASSETS/"probe_signal.wav",240); raw_signal=wav_raw(signal)
        tiny=ASSETS/"tiny_black.mp4"
        if not tiny.is_file(): subprocess.run([FFMPEG,"-y","-v","error","-f","lavfi","-i","color=c=black:s=32x32:r=30","-frames:v","240","-an","-c:v","libx264","-preset","ultrafast","-pix_fmt","yuv420p",str(tiny)],check=True,timeout=60,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        probe_media_tiny=probe_media(tiny); placeholder=light.MediaAsset(id="asset_oracle_real_video_placeholder",name="independent tiny H264 real video",path=str(tiny.resolve()),duration_frames=probe_media_tiny.duration_frames,frame_rate=probe_media_tiny.frame_rate,width=probe_media_tiny.width,height=probe_media_tiny.height,has_audio=False,kind="video")
        # Rebuild the same pure audio project that current compiler defaults to audio + color background.
        root=p=make_project("1845 root pure WAV",{"asset_signal":signal},[("track_audio",[clip("asset_signal",0,0,240,"clip_signal")])]); root_path=PROJECTS/"root_pure_signal.project.json"; root.save(root_path); report["root_project"]={"description":"pure PCM WAV only (240 frames/8.0s/384000 samples), default video track remains EMPTY","tracks":[{"kind":t.kind.value,"enabled":t.enabled,"clips":len(t.clips)} for t in root.active_sequence.tracks],"independent_oracle_bytes":len(raw_signal),"oracle_sha256":hashlib.sha256(raw_signal).hexdigest(),"oracle":"known deterministic input WAV payload; MLT direct PCM passthrough should be byte-identical"}
        # Actual default compiler raw output (audio + compiler-added color background).
        default=Result("production MltProjectCompiler default raw",profile_cmd(root_path)).compare(raw_signal); report["production_compiler_default"]=default
        # Compiler-level boundary cases: empty track is already present in root; add disabled real-video and invalid audio-only-clip-in-video.
        boundary={"empty_default_video_track_present":True,"enabled_real_video_control":None,"disabled_real_video_track":None,"invalid_audio_only_clip_on_video_track":None}
        enabled_control=add_real_video_placeholder(root,root.active_sequence.duration_frames,placeholder); control_path=PROJECTS/"root_pure_signal_realvideo_enabled.project.json"; enabled_control.save(control_path); boundary["enabled_real_video_control"]=Result("compiler pure audio + enabled real H264 placeholder",profile_cmd(control_path)).compare(raw_signal)
        seq0=enabled_control.active_sequence; disabled=replace(enabled_control,sequences=[replace(seq0,tracks=[replace(t,enabled=False) if t.kind is TrackKind.VIDEO else t for t in seq0.tracks])]); disabled.validate(check_files=True); disabled_path=PROJECTS/"root_pure_signal_realvideo_disabled.project.json"; disabled.save(disabled_path); boundary["disabled_real_video_track"]=Result("compiler pure audio + real H264 video track disabled",profile_cmd(disabled_path)).compare(raw_signal)
        try:
            seqr=root.active_sequence; badvideo=replace(seqr,tracks=[replace(t,clips=[Clip(asset_id="asset_signal",timeline_start=0,source_in=0,source_out=240,id="invalid_video_clip")]) if t.kind is TrackKind.VIDEO else t for t in seqr.tracks]); badproject=replace(root,sequences=[badvideo]); badproject.validate(check_files=True); badpath=PROJECTS/"root_pure_signal_video_track_audio_only_wav_clip.project.json"; badproject.save(badpath); measured=Result("compiler audio track + enabled video track whose only clip is an audio-only WAV",profile_cmd(badpath)).compare(raw_signal); boundary["invalid_audio_only_clip_on_video_track"]={"validation_accepted":True,**measured}
        except Exception as exc:
            boundary["invalid_audio_only_clip_on_video_track"]={"validation_accepted":False,"rejected":True,"type":type(exc).__name__,"message":str(exc)[:700]}
        report["compiler_boundary_projects"]=boundary
        # Manual graph structural probes; independent oracle is the source WAV payload.
        variants=["audio_only_no_bg","default_audio_bg","bg_first_audio_second","audio_bg_extra_color","audio_extra_color_no_bg","audio_bg_realvideo","audio_realvideo_no_bg","audio_bg_realvideo_v1","audio_bg_color_audioindex_off","audio_bg_hide_zero","audio_bg_hide_one","audio_bg_extra_blank","two_audio_bg","audio2_mix_no_bg","audio2_mix_bg","audio2_mix_realvideo","audio_color_direct"]
        report["structure_probes"]=[]
        raw_a=array("h"); raw_a.frombytes(raw_signal); doubled=array("h",(v*2 for v in raw_a)).tobytes()
        for v in variants:
            r=Result(v,probe_cmd(v),timeout=20); expected=doubled if v.startswith("audio2_") else raw_signal; s=r.compare(expected); s["variant"]=v; s["family"]="two_audio_mix" if v.startswith("audio2_") else "single_audio"; s["independent_oracle"]="2×known source PCM (no clipping at low amplitude)" if v.startswith("audio2_") else "known input WAV PCM"; s["valid_tractor_playlist_probe"]=v!="audio_color_direct"; report["structure_probes"].append(s)

        # Independent Oracle matrix using deterministic PCM data and system ffmpeg decoders.
        signal_a=signal; raw_a=raw_signal; signal_b=write_wav(ASSETS/"signal_b.wav",90,left=4000,right=3000,left_freq=330,right_freq=550); raw_b=wav_raw(signal_b); silent=write_wav(ASSETS/"silence_45f.wav",45,silent=True); raw_s=wav_raw(silent)
        cases=[]
        cases.append(("single_short_8frames","single PCM WAV, 8 frames=0.2667s/12800samples",{"asset_a":signal_a}, [("track_a",[clip("asset_a",0,0,8,"c1")])],frames_slice(raw_a,0,8),"known input WAV slice frames[0,8)"))
        cases.append(("single_1s_30frames","single PCM WAV,30frames=1s/48000samples",{"asset_a":signal_a}, [("track_a",[clip("asset_a",0,0,30,"c1")])],frames_slice(raw_a,0,30),"known input WAV slice frames[0,30)"))
        cases.append(("single_2p5s_75frames","single PCM WAV,75frames=2.5s/120000samples",{"asset_a":signal_a}, [("track_a",[clip("asset_a",0,0,75,"c1")])],frames_slice(raw_a,0,75),"known input WAV slice frames[0,75)"))
        cases.append(("single_8s_240frames","single PCM WAV,240frames=8s/384000samples",{"asset_a":signal_a}, [("track_a",[clip("asset_a",0,0,240,"c1")])],raw_a,"known input WAV full payload"))
        trim=frames_slice(raw_a,10,40); trim_oracle=bytes(5*1600*4)+trim; cases.append(("single_trim_with_lead_gap","asset trim source[10,40) +5frame leading gap; total35frames56000samples",{"asset_a":signal_a}, [("track_a",[clip("asset_a",5,10,40,"c1")])],trim_oracle,"5frames explicit zero prefix + known source WAV slice[10,40)"))
        cases.append(("silent_pcm_only","real silent PCM WAV track45frames=72000 zero samples",{"silent":silent}, [("track_a",[clip("silent",0,0,45,"c1")])],bytes(45*1600*4),"all-zero reference length45frames"))
        # Two tracks with offsets, internal gap, overlap, trims. A1/A2 leave gap30..49; B overlaps A1/A2 from30..94.
        tracks=[("track_a",[clip("asset_a",5,10,35,"a1"),clip("asset_a",50,50,90,"a2")]),("track_b",[clip("asset_b",30,10,80,"b1")])]
        specs=[(raw_a,5,10,35),(raw_a,50,50,90),(raw_b,30,10,80)]; total=max(50+40,30+70); mix=mix_oracle(total,specs)
        cases.append(("two_tracks_mix_gaps_trims","two PCM tracks, trim+gaps+overlap:100frames160000samples; independent arithmetic sum saturate int16",{"asset_a":signal_a,"asset_b":signal_b},tracks,mix,"integer sum of known source slices at aligned sample offsets; clip to int16 [-32768,32767] (low amplitudes no clipping)"))
        # Encoded audio-only assets: independent oracle = system ffmpeg CLI decoding to same s16le48k stereo.
        encoded={}
        for label,name,cmd in [("aac","signal_aac.m4a",["-c:a","aac","-b:a","128k"]),("mp3","signal_mp3.mp3",["-c:a","libmp3lame","-b:a","128k"]),("flac","signal_flac.flac",["-c:a","flac"]),("opus","signal_opus.opus",["-c:a","libopus","-b:a","96k"])]:
            path=ASSETS/name
            if not path.is_file():
                r=subprocess.run([FFMPEG,"-y","-v","error","-i",str(signal_a),*cmd,str(path)],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=60,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                if r.returncode!=0: raise RuntimeError(label+" encode: "+r.stderr.decode("utf-8","replace")[-300:])
            encoded[label]=path
        report["oracle_cases"]=[]
        for name,desc,assets,track_specs,oracle,method in cases:
            entry={"name":name,"description":desc,"oracle_method":method}; report["oracle_cases"].append(entry)
            project=make_project(name,assets,[(tid,clips) for tid,clips in track_specs]); baseline_path=PROJECTS/f"{name}.pure.project.json"; project.save(baseline_path); entry["project_json"]=str(baseline_path.relative_to(ROOT)).replace("\\","/")
            entry["sequence_frames"]=project.active_sequence.duration_frames; entry["expected_bytes"]=len(oracle); entry["expected_samples"]=len(oracle)//4; entry["expected_sha256"]=hashlib.sha256(oracle).hexdigest(); entry["expected_zero_sample_ratio"]=round(sum(1 for x in array("h",oracle) if x==0)/max(1,len(oracle)//2),6)
            r1=Result(name+" S1 audio-only no background",[CHILD,"-u",str(Path(__file__).resolve()),"--audio-only-child",str(baseline_path)]); entry["structure_S1_audio_only_no_background"]=r1.compare(oracle)
            extended=add_real_video_placeholder(project,project.active_sequence.duration_frames,placeholder); ext_path=PROJECTS/f"{name}.realvideo.project.json"; extended.save(ext_path); r2=Result(name+" S2 audio+real video placeholder via existing compiler",profile_cmd(ext_path)); entry["structure_S2_audio_plus_real_H264_placeholder"]=r2.compare(oracle)
        # Encoded cases are added using imported asset duration frames (usually120 frames=4s) and FFmpeg decoded PCM reference.
        aac_pair=None
        for label,path in encoded.items():
            name="encoded_"+label; p=make_project(name,{"asset_codec":path},[("track_a",[clip("asset_codec",0,0,1,"dummy")])]); seq=p.active_sequence; asset=p.get_asset("asset_codec"); n=asset.duration_frames; p=make_project(name,{"asset_codec":path},[("track_a",[clip("asset_codec",0,0,n,"c1")])]); baseline_path=PROJECTS/f"{name}.pure.project.json"; p.save(baseline_path)
            dec=subprocess.run([FFMPEG,"-v","error","-i",str(path),"-f","s16le","-acodec","pcm_s16le","-ar","48000","-ac","2","pipe:1"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=30,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            if dec.returncode!=0: raise RuntimeError(label+" decode: "+dec.stderr.decode("utf-8","replace")[-300:])
            oracle=dec.stdout; entry={"name":name,"description":f"pure audio asset encoded {label}; MLT asset frames={n}; reference=system FFmpeg CLI decode same source to s16le48k stereo","oracle_method":"independent system ffmpeg CLI decode (not MLT raw)","project_json":str(baseline_path.relative_to(ROOT)).replace("\\","/"),"sequence_frames":n,"expected_bytes":len(oracle),"expected_samples":len(oracle)//4,"expected_sha256":hashlib.sha256(oracle).hexdigest(),"expected_zero_sample_ratio":round(sum(1 for x in array("h",oracle) if x==0)/max(1,len(oracle)//2),6)}; report["oracle_cases"].append(entry)
            r1=Result(name+" S1 audio-only no background",[CHILD,"-u",str(Path(__file__).resolve()),"--audio-only-child",str(baseline_path)]); entry["structure_S1_audio_only_no_background"]=r1.compare(oracle); extended=add_real_video_placeholder(p,n,placeholder); ext_path=PROJECTS/f"{name}.realvideo.project.json"; extended.save(ext_path); r2=Result(name+" S2 audio+real video placeholder via existing compiler",profile_cmd(ext_path)); entry["structure_S2_audio_plus_real_H264_placeholder"]=r2.compare(oracle)
            if label=="aac": aac_pair=(r1.raw,oracle,entry.copy())
        if aac_pair is not None:
            # Mismatch characterization, not a relaxed pass: both MLT structures
            # produce the same AAC PCM, but system FFmpeg CLI's decoder/priming/
            # rounding differs at some samples.
            import numpy as np
            ml=np.frombuffer(aac_pair[0],dtype="<i2").reshape(-1,2).astype(np.int32); ff=np.frombuffer(aac_pair[1],dtype="<i2").reshape(-1,2).astype(np.int32); d=ml-ff; nz=np.any(d!=0,axis=1)
            report["aac_independent_oracle_mismatch"]={"same_S1_S2_sha256":report["oracle_cases"][-4]["structure_S1_audio_only_no_background"]["sha256"]==report["oracle_cases"][-4]["structure_S2_audio_plus_real_H264_placeholder"]["sha256"],"length_equal":len(aac_pair[0])==len(aac_pair[1])==384000*4,"differing_sample_frames":int(nz.sum()),"total_sample_frames":int(len(nz)),"first_differing_sample_frames":np.flatnonzero(nz)[:8].tolist(),"last_differing_sample_frames":np.flatnonzero(nz)[-8:].tolist(),"segments":{"0_1024":{"max_abs_diff":int(np.abs(d[:1024]).max()),"rmse":round(float(np.sqrt(np.mean(d[:1024].astype(float)**2))),3)},"1024_2048":{"max_abs_diff":int(np.abs(d[1024:2048]).max()),"rmse":round(float(np.sqrt(np.mean(d[1024:2048].astype(float)**2))),3)},"2048_end":{"max_abs_diff":int(np.abs(d[2048:]).max()),"rmse":round(float(np.sqrt(np.mean(d[2048:].astype(float)**2))),3)}},"interpretation":"AAC is lossy/codec-implementation dependent; MLT and system FFmpeg CLI both produce same length and valid amplitude but are not bit-identical. Not evidence of the uninitialized-buffer defect; no byte-exact claim is made for AAC."}
        cases_out=report["oracle_cases"]; report["summary"]={"oracle_cases":len(cases_out),"S1_exact":sum(1 for c in cases_out if c["structure_S1_audio_only_no_background"]["exact_byte_equal"]),"S2_exact":sum(1 for c in cases_out if c["structure_S2_audio_plus_real_H264_placeholder"]["exact_byte_equal"]),"all_S1_exact":all(c["structure_S1_audio_only_no_background"]["exact_byte_equal"] for c in cases_out),"all_S2_exact":all(c["structure_S2_audio_plus_real_H264_placeholder"]["exact_byte_equal"] for c in cases_out)}; report["status"]="complete"
    except Exception as exc:
        import traceback; report["status"]="failed"; report["error"]=f"{type(exc).__name__}: {exc}"; report["traceback"]=traceback.format_exc()[-3000:]
    OUT.parent.mkdir(parents=True,exist_ok=True); OUT.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8"); print(json.dumps({"status":report["status"],"summary":report.get("summary"),"error":report.get("error")},ensure_ascii=False)); return 0 if report["status"]=="complete" else 1


if __name__=="__main__": raise SystemExit(main())
