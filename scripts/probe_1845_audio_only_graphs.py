"""Phase 1.8.4-5 standalone manual MLT graph structure probe (diagnostic only).

Usage: python scripts/probe_1845_audio_only_graphs.py <variant>
Raw s16le PCM is written to stdout; line-JSON lifecycle markers go to stderr.
The parent investigation script creates the two assets below and analyzes PCM.
"""
from __future__ import annotations
import sys, json, time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/'src'))
from mediastudio.engines.mlt.runtime import initialize_mlt
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.core.project import Project

variant=sys.argv[1]; project_path=ROOT/'samples/phase12/phase12_demo.project.json'
project=Project.load(project_path,check_files=True); seq=project.sequences[0]; total=seq.duration_frames
wav=ROOT/'.cache/phase1845/assets/probe_signal.wav'; video=ROOT/'samples/v1_base.mp4'; tiny=ROOT/'.cache/phase1845/assets/tiny_black.mp4'
mlt,_=initialize_mlt(); profile=MltProjectCompiler._make_profile(mlt,seq); owned=[]; tractor=mlt.Tractor(profile); owned.append(tractor)
def mark(stage,*args,**kw): sys.stderr.write(json.dumps({'stage':stage,'args':args,**kw})+'\n'); sys.stderr.flush()
def audio(path=wav):
    p=mlt.Producer(profile,str(path)); owned.append(p); pl=mlt.Playlist(profile); owned.append(pl); pl.append(p,0,total-1); pl.set('hide',1); return pl
def color(color_name='black',hide=2):
    p=mlt.Producer(profile,'color',color_name); owned.append(p); pl=mlt.Playlist(profile); owned.append(pl); pl.append(p,0,total-1); pl.set('hide',hide); return pl
def real_video(path=tiny):
    p=mlt.Producer(profile,str(path)); owned.append(p); pl=mlt.Playlist(profile); owned.append(pl); pl.append(p,0,total-1); pl.set('hide',2); return pl
def add(track,index=None):
    idx=len([x for x in tracks if x is not None]) if index is None else index; tracks.append(track); return idx
tracks=[]
if variant=='audio_only_no_bg': add(audio())
elif variant=='default_audio_bg': add(audio()); add(color('black'))
elif variant=='bg_first_audio_second': add(color('black')); add(audio())
elif variant=='audio_bg_extra_color': add(audio()); add(color('black')); add(color('blue'))
elif variant=='audio_extra_color_no_bg': add(audio()); add(color('blue'))
elif variant=='audio_bg_realvideo': add(audio()); add(color('black')); add(real_video())
elif variant=='audio_realvideo_no_bg': add(audio()); add(real_video())
elif variant=='audio_bg_realvideo_v1': add(audio()); add(color('black')); add(real_video(video))
elif variant=='audio_bg_color_audioindex_off':
    add(audio()); p=mlt.Producer(profile,'color','black'); owned.append(p); mark('color_set_audio_index',rc=p.set('audio_index','-1')); pl=mlt.Playlist(profile); owned.append(pl); pl.append(p,0,total-1); pl.set('hide',2); add(pl)
elif variant=='audio_bg_hide_zero':
    add(audio()); p=mlt.Producer(profile,'color','black'); owned.append(p); pl=mlt.Playlist(profile); owned.append(pl); pl.append(p,0,total-1); pl.set('hide',0); add(pl)
elif variant=='audio_bg_hide_one':
    add(audio()); p=mlt.Producer(profile,'color','black'); owned.append(p); pl=mlt.Playlist(profile); owned.append(pl); pl.append(p,0,total-1); pl.set('hide',1); add(pl)
elif variant=='audio2_mix_no_bg':
    add(audio()); add(audio()); mix=mlt.Transition(profile,'mix','1.0'); owned.append(mix)
    for k,v in {'always_active':1,'sum':1,'accepts_blanks':1}.items(): mix.set(k,v)
    tractor.plant_transition(mix,0,1)
elif variant=='audio2_mix_bg':
    add(audio()); add(audio()); mix=mlt.Transition(profile,'mix','1.0'); owned.append(mix)
    for k,v in {'always_active':1,'sum':1,'accepts_blanks':1}.items(): mix.set(k,v)
    tractor.plant_transition(mix,0,1); add(color('black'))
elif variant=='audio2_mix_realvideo':
    add(audio()); add(audio()); mix=mlt.Transition(profile,'mix','1.0'); owned.append(mix)
    for k,v in {'always_active':1,'sum':1,'accepts_blanks':1}.items(): mix.set(k,v)
    tractor.plant_transition(mix,0,1); add(real_video())
elif variant=='audio_bg_extra_blank': add(audio()); add(color('black')); blank=mlt.Playlist(profile); owned.append(blank)
elif variant=='audio_color_direct': add(audio()); p=mlt.Producer(profile,'color','blue'); owned.append(p); tracks.append(p)
elif variant=='two_audio_bg':
    a=audio(); b=audio(ROOT/'.cache/phase1833_nonexistent') if False else audio(); add(a); add(b); add(color('black'))
else: raise SystemExit('unknown')
for i,t in enumerate(tracks):
    rc=tractor.set_track(t,i)
    mark('set_track',i,type(t).__name__,rc=rc)
tractor.refresh(); mark('built',variant=variant,playtime=str(tractor.get_playtime()),tracks=len(tracks))
c=None
try:
    c=mlt.Consumer(profile,'avformat'); props={'target':'pipe:1','f':'s16le','format':'s16le','acodec':'pcm_s16le','ar':'48000','ac':'2','vn':'1','real_time':'-1'}
    for k,v in props.items():
        rc=c.set(k,v)
        if rc!=0: raise RuntimeError(f'set {k} rc{rc}')
    tractor.set_speed(1.0); tractor.seek(0); rc=c.connect(tractor); mark('connected',rc=rc); t=time.perf_counter(); rc_run=int(c.run()); mark('run_returned',rc=rc_run,run_ms=round((time.perf_counter()-t)*1000,3)); rc_stop=c.stop(); mark('stopped',rc=str(rc_stop)); c=None; mark('closed')
finally:
    if c is not None:
        try:c.stop()
        except Exception:pass
