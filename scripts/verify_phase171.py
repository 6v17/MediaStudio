#!/usr/bin/env python3
"""Phase 1.7.1 evidence: real probe + multi-import report over video/audio/image/missing."""
from __future__ import annotations
import json, subprocess, sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"src"))
from mediastudio.core.media_import import import_media
from mediastudio.core.project import Project
from mediastudio.engines.mlt.media_probe import probe_media

def main() -> int:
    tmp=ROOT/".cache"/"phase171"; tmp.mkdir(parents=True,exist_ok=True)
    wav=tmp/"tone.wav"; png=tmp/"still.png"
    subprocess.run(["ffmpeg","-y","-v","error","-f","lavfi","-i","sine=frequency=330:duration=1.5",str(wav)],check=True)
    subprocess.run(["ffmpeg","-y","-v","error","-f","lavfi","-i","color=c=orange:s=160x90:d=1","-frames:v","1",str(png)],check=True)
    v1=ROOT/"samples/v1_base.mp4"; a1=ROOT/"samples/phase12/a1_blue_440.mp4"
    empty=Project(id="project_phase171_evidence",name="Phase 1.7.1 import evidence",media_assets=[])
    ids=iter(["asset_import_v1","asset_import_a1"])
    report=import_media(empty,[v1,a1,a1,tmp/"missing.mp4",wav,png],probe_media,id_factory=lambda:next(ids))
    assert len(report.imported)==2 and len(report.duplicates)==1 and [i.code for i in report.rejected]==["missing_file","unsupported_audio","unsupported_image"]
    report.project.validate(check_files=True)
    payload={"schema":"mediastudio.phase171.evidence.v1","scope":"media import and metadata probe only; no library UI, thumbnails or timeline drag",
      "inputs":[{"path":str(v1.relative_to(ROOT)).replace("\\","/"),"kind":"video"},{"path":str(a1.relative_to(ROOT)).replace("\\","/"),"kind":"video+audio"}],
      "items":[item.to_dict() for item in report.items],
      "assets":[asset.to_dict() for asset in report.project.media_assets],
      "checks":{"input_project_unchanged":len(empty.media_assets)==0,"no_clips_created":len(report.project.sequences)==0,"all_expected_statuses":True},
      "boundaries":["audio-only and image are probed but rejected unsupported in v1","VFR detected via avg_frame_rate != r_frame_rate and rejected","MediaAsset and Clip remain separate"]}
    def scrub(value):
        if isinstance(value, str): return value.replace(str(ROOT), "<workspace>")
        if isinstance(value, list): return [scrub(item) for item in value]
        if isinstance(value, dict): return {key: scrub(item) for key, item in value.items()}
        return value
    payload = scrub(payload)
    out=ROOT/"docs/evidence/phase171_import_report.json"; out.write_text(json.dumps(payload,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"Phase 1.7.1 evidence: {len(report.imported)} imported, {len(report.duplicates)} duplicate, {len(report.rejected)} rejected -> {out.relative_to(ROOT)}"); return 0
if __name__=="__main__": raise SystemExit(main())
