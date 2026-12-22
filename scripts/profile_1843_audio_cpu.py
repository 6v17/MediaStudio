#!/usr/bin/env python3
"""Phase 1.8.4-3 research: standalone MLT audio CPU cost attribution."""
from __future__ import annotations
import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT / "src")); WORK = ROOT / ".cache/phase1843"; OUT = ROOT / "docs/evidence/phase1843_audio_cpu_breakdown.json"
CHILD_PYTHON = getattr(sys, "_base_executable", sys.executable); CANONICAL_SHA = "32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10"


class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


def _ft(v): return (v.dwHighDateTime << 32) + v.dwLowDateTime


def proc_info(pid: int):
    k32 = ctypes.windll.kernel32; h = k32.OpenProcess(0x0410, False, int(pid))
    if not h: return None
    try:
        p = PMC(); p.cb = ctypes.sizeof(PMC)
        if not k32.K32GetProcessMemoryInfo(h, ctypes.byref(p), p.cb): return None
        a,b,c,d = FILETIME(),FILETIME(),FILETIME(),FILETIME()
        if not k32.GetProcessTimes(h, ctypes.byref(a), ctypes.byref(b), ctypes.byref(c), ctypes.byref(d)): return None
        return {"working_set_mb": round(p.WorkingSetSize/1048576,2), "peak_working_set_mb": round(p.PeakWorkingSetSize/1048576,2), "cpu_seconds": round((_ft(c)+_ft(d))/10000000,3)}
    finally: k32.CloseHandle(h)


def child_env():
    site = Path(sys.prefix)/"Lib"/"site-packages"; old=os.environ.get("PYTHONPATH","")
    return {**os.environ,"PYTHONUTF8":"1","PYTHONIOENCODING":"utf-8","PYTHONPATH":str(site)+(os.pathsep+old if old else "")}


def child(project_path: str, mode: str) -> int:
    from mediastudio.core.project import Project
    from mediastudio.engines.mlt.compiler import MltProjectCompiler
    def mark(stage, **extra): sys.stderr.write(json.dumps({"stage":stage,**extra})+"\n"); sys.stderr.flush()
    path=Path(project_path).resolve(); project=Project.load(path,check_files=False); seq=project.active_sequence; t0=time.perf_counter(); session=MltProjectCompiler(preview_width=240).compile(project,sequence_id=seq.id,base_dir=path.parent); mark("compiled",compile_ms=round((time.perf_counter()-t0)*1000,3),tracks=[t.kind.value for t in seq.tracks]); consumer=None
    try:
        if mode in ("avformat_pipe","avformat_nul"):
            consumer=session._mlt.Consumer(session._profile,"avformat")
            if not consumer.is_valid(): raise RuntimeError("invalid avformat consumer")
            props={"target":("pipe:1" if mode=="avformat_pipe" else "NUL"),"f":"s16le","format":"s16le","acodec":"pcm_s16le","ar":str(session.audio_sample_rate),"ac":"2","vn":"1","real_time":"-1"}
        elif mode=="null_consumer":
            consumer=session._mlt.Consumer(session._profile,"null")
            if not consumer.is_valid(): raise RuntimeError("invalid null consumer")
            props={"real_time":"-1","terminate_on_pause":"1"}
        else: raise ValueError(mode)
        for k,v in props.items():
            rc=consumer.set(k,v)
            if rc!=0: raise RuntimeError(f"set {k}={v!r} rc={rc}")
        session._tractor.set_speed(1.0); session._tractor.seek(0)
        rc_connect=consumer.connect(session._tractor)
        if rc_connect!=0: raise RuntimeError(f"connect rc={rc_connect}")
        mark("stream_begin",pid=os.getpid(),mode=mode); t=time.perf_counter(); rc_run=int(consumer.run()); run_ms=(time.perf_counter()-t)*1000; mark("run_returned",rc_run=rc_run,run_ms=round(run_ms,3)); rc_stop=consumer.stop(); mark("consumer_stopped",rc=str(rc_stop)); consumer=None; mark("consumer_released"); session.close(); session=None; mark("session_closed"); return rc_run
    finally:
        if session is not None:
            try: session.close()
            except Exception: pass


def measure(project_path: Path, mode: str, *, label: str, timeout: float = 180.0, hash_output: bool = True) -> dict:
    cmd=[CHILD_PYTHON,"-u",str(Path(__file__).resolve()),"--render-child",str(project_path),mode]; err_file=tempfile.TemporaryFile(); started=time.perf_counter(); proc=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=err_file,bufsize=0,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),env=child_env()); fd=proc.stdout.fileno(); total=0; hasher=hashlib.sha256(); samples=[]; last_sample=0.0; peak_rss=0.0; max_cpu=0.0; last_info=None; eof_at=None
    def sample(force=False):
        nonlocal last_sample,last_info,peak_rss,max_cpu
        now=time.perf_counter()-started
        if not force and now-last_sample<0.2: return
        info=proc_info(proc.pid)
        if info is None: return
        last_sample=now; last_info=info; peak_rss=max(peak_rss,info["working_set_mb"]); max_cpu=max(max_cpu,info["cpu_seconds"]); samples.append({"t":round(now,3),**info}); sample.last_t=now
    try:
        while True:
            if time.perf_counter()-started>timeout: proc.kill(); raise TimeoutError(f"{label} exceeded {timeout}s")
            chunk=os.read(fd,1048576); now=time.perf_counter()-started
            if not chunk: eof_at=now; break
            total+=len(chunk)
            if hash_output: hasher.update(chunk)
            sample(now)
        final_info=proc_info(proc.pid) or last_info
        try: rc=proc.wait(timeout=10)
        except subprocess.TimeoutExpired: proc.kill(); rc=proc.wait(timeout=3)
        exit_at=time.perf_counter()-started
    finally:
        try: proc.stdout.close()
        except Exception: pass
    err_file.seek(0); stderr=err_file.read().decode("utf-8","replace"); err_file.close(); markers=[]
    for line in stderr.splitlines():
        try:
            x=json.loads(line)
            if isinstance(x,dict) and "stage" in x: markers.append(x)
        except ValueError: pass
    cpu_total=(final_info or {}).get("cpu_seconds",max_cpu); compile_ms=next((m.get("compile_ms") for m in markers if m.get("stage")=="compiled"),None); run_ms=next((m.get("run_ms") for m in markers if m.get("stage")=="run_returned"),None)
    result={"label":label,"project_file":str(project_path.relative_to(ROOT)).replace("\\","/"),"mode":mode,"pid":proc.pid,"returncode":rc,"wall_s":round(exit_at,3),"eof_s":round(eof_at,3) if eof_at else None,"compile_ms":compile_ms,"avformat_run_ms":run_ms,"stdout_bytes":total,"pcm_samples":total//4 if mode=="avformat_pipe" else None,"stdout_sha256":hasher.hexdigest() if hash_output and mode=="avformat_pipe" else None,"matches_canonical_sha":hasher.hexdigest()==CANONICAL_SHA if hash_output and mode=="avformat_pipe" else None,"child_cpu_seconds":cpu_total,"child_cpu_percent_one_core_avg":round(cpu_total/exit_at*100,1) if cpu_total is not None else None,"child_cpu_seconds_peak_sampled":max_cpu,"child_working_set_peak_sampled_mb":round(peak_rss,2),"child_peak_working_set_mb_os":(final_info or {}).get("peak_working_set_mb"),"sample_count":len(samples),"samples":samples[::max(1,len(samples)//20)] if len(samples)>30 else samples,"markers":markers,"stderr_tail":stderr[-800:]}
    return result


def main() -> int:
    parser=argparse.ArgumentParser(); parser.add_argument("--render-child",nargs=2); parser.add_argument("--single",nargs=2); args=parser.parse_args()
    if args.render_child: return child(args.render_child[0],args.render_child[1])
    WORK.mkdir(parents=True,exist_ok=True); OUT.parent.mkdir(parents=True,exist_ok=True); report={"schema":"mediastudio.phase1843.audio-cpu-breakdown.v1","status":"running","environment":{"logical_cpus":os.cpu_count(),"kernel":"Windows","method":"one fresh child per render; avformat raw stdout drained as fast as possible by parent; child CPU from GetProcessTimes all threads, RSS from K32GetProcessMemoryInfo. Parent reader CPU excluded. NUL/null runs are diagnostic attribution, not PCM outputs."},"runs":[]}
    longp=ROOT/".cache/phase181/projects/bench_300s.project.json"; projects={"full_video_audio":longp,"audio_only_mp4":WORK/"projects/audio_mp4.project.json","audio_only_wav_pcm":WORK/"projects/audio_wav.project.json"}
    if args.single:
        p=Path(args.single[0]).resolve(); r=measure(p,args.single[1],label=f"single-{args.single[1]}",timeout=300); print(json.dumps(r,ensure_ascii=False,indent=2)); return 0
    try:
        for key in ("full_video_audio","audio_only_mp4","audio_only_wav_pcm"):
            report["runs"].append({"variant":key,**measure(projects[key],"avformat_pipe",label=key+"-avformat_pipe",timeout=180)})
        for key in ("audio_only_mp4","audio_only_wav_pcm"):
            report["runs"].append({"variant":key+"_avformat_nul",**measure(projects[key],"avformat_nul",label=key+"-avformat_nul",timeout=180,hash_output=False)})
        for key in ("audio_only_mp4","audio_only_wav_pcm"):
            report["runs"].append({"variant":key+"_null_consumer",**measure(projects[key],"null_consumer",label=key+"-null_consumer",timeout=180,hash_output=False)})
        # Valid attribution variants: placeholder video keeps the full two-track graph and canonical PCM.
        valid_projects={"full_light_video":WORK/"projects/full_light_video.project.json","full_light_wav_audio":WORK/"projects/full_light_wav_audio.project.json","light_video_only":WORK/"projects/light_video_only.project.json"}
        for key,mode in [("full_light_video","avformat_pipe"),("full_light_video","avformat_nul"),("full_light_video","null_consumer"),("full_light_wav_audio","avformat_pipe"),("light_video_only","null_consumer")]:
            variant=key+"_"+mode; report["runs"].append({"variant":variant,**measure(valid_projects[key],mode,label=variant,timeout=180,hash_output=(mode=="avformat_pipe"))})
        runs=report["runs"]; by={r["variant"]:r for r in runs};
        report["comparisons"]={"full_vs_audio_only_mp4_cpu_ratio":round(by["full_video_audio"]["child_cpu_seconds"]/by["audio_only_mp4"]["child_cpu_seconds"],3),"full_vs_audio_only_mp4_wall_ratio":round(by["full_video_audio"]["wall_s"]/by["audio_only_mp4"]["wall_s"],3),"mp4_vs_wav_audio_only_cpu_delta_seconds":round(by["audio_only_mp4"]["child_cpu_seconds"]-by["audio_only_wav_pcm"]["child_cpu_seconds"],3),"avformat_pipe_vs_avformat_nul_mp4_cpu_delta_seconds":round(by["audio_only_mp4"]["child_cpu_seconds"]-by["audio_only_mp4_avformat_nul"]["child_cpu_seconds"],3),"avformat_nul_vs_null_consumer_mp4_cpu_delta_seconds":round(by["audio_only_mp4_avformat_nul"]["child_cpu_seconds"]-by["audio_only_mp4_null_consumer"]["child_cpu_seconds"],3),"audio_only_mp4_avformat_pipe_exact_canonical":by["audio_only_mp4"]["matches_canonical_sha"],"audio_only_wav_pcm_avformat_pipe_exact_canonical":by["audio_only_wav_pcm"]["matches_canonical_sha"]}
        report["comparisons"].update({"full_original_vs_full_light_video_cpu_delta_seconds":round(by["full_video_audio"]["child_cpu_seconds"]-by["full_light_video_avformat_pipe"]["child_cpu_seconds"],3),"full_original_vs_full_light_video_cpu_ratio":round(by["full_video_audio"]["child_cpu_seconds"]/by["full_light_video_avformat_pipe"]["child_cpu_seconds"],3),"full_light_pipe_vs_nul_cpu_delta_seconds":round(by["full_light_video_avformat_pipe"]["child_cpu_seconds"]-by["full_light_video_avformat_nul"]["child_cpu_seconds"],3),"full_light_nul_vs_null_consumer_cpu_delta_seconds":round(by["full_light_video_avformat_nul"]["child_cpu_seconds"]-by["full_light_video_null_consumer"]["child_cpu_seconds"],3),"full_light_video_pipe_exact_canonical":by["full_light_video_avformat_pipe"]["matches_canonical_sha"],"full_light_wav_audio_exact_canonical":by["full_light_wav_audio_avformat_pipe"]["matches_canonical_sha"],"audio_only_invalid_uninitialized_pcm_warning":"audio_only_mp4/audio_only_wav variants produced non-audio garbage (near full-scale values); their CPU is recorded only as invalid diagnostic, NOT used for valid attribution."})
        report["gates"]={"full_original_pipe_pcm_exact":bool(by["full_video_audio"]["matches_canonical_sha"]),"light_video_placeholder_pipe_pcm_exact":bool(by["full_light_video_avformat_pipe"]["matches_canonical_sha"]),"all_diagnostic_runs_rc0_clean":all(r["returncode"]==0 and any(m.get("stage")=="session_closed" for m in r["markers"]) for r in runs)}; report["status"]="complete"
    except Exception as exc:
        import traceback; report["status"]="failed"; report["error"]=f"{type(exc).__name__}: {exc}"; report["traceback"]=traceback.format_exc()[-3000:]
    OUT.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8"); summary=[{k:r.get(k) for k in ("variant","label","mode","returncode","wall_s","compile_ms","avformat_run_ms","stdout_bytes","child_cpu_seconds","child_cpu_percent_one_core_avg","child_working_set_peak_sampled_mb","child_peak_working_set_mb_os","matches_canonical_sha")} for r in report.get("runs",[])]; print(json.dumps({"status":report["status"],"comparisons":report.get("comparisons"),"gates":report.get("gates"),"runs":summary,"error":report.get("error")},ensure_ascii=False,indent=2)); return 0 if report["status"]=="complete" else 1


if __name__=="__main__":
    raise SystemExit(main())
