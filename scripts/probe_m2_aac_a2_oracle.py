#!/usr/bin/env python3
"""One-off isolated a2 AAC oracle check: real MLT S1 PCM vs FFmpeg CLI raw PCM.

This does not start a PCM Worker, Session, ffplay or analyze playback lifecycle.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import wave


ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "samples" / "phase12"
PROJECT = BASE / "phase12_demo.project.json"
ASSET = BASE / "a2_green_660.mp4"
OUT = ROOT / "docs" / "evidence" / "m2_aac_a2_oracle.json"
DOCUMENTED_A2_SHA = "6d7b312b8653f9385a92a7eb24254971ee8c7c7a3c2859cf56e5ab0d5e09d229"


def main() -> int:
    sys.path.insert(0, str(ROOT / "src"))
    from mediastudio.core.project import Project
    from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
    from mediastudio.engines.mlt.audio_export_s1 import build_s1_audio_graph

    report: dict = {
        "schema": "mediastudio.m2.aac_a2_oracle.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "isolated a2-only MLT S1 raw PCM vs independent FFmpeg CLI raw PCM; no PCM Worker",
        "asset": str(ASSET),
        "asset_sha256": hashlib.sha256(ASSET.read_bytes()).hexdigest(),
        "documented_cli_oracle_sha256": DOCUMENTED_A2_SHA,
        "environment": {
            "python": sys.executable,
            "MEDIASTUDIO_RUNTIME_DIR": os.environ.get("MEDIASTUDIO_RUNTIME_DIR"),
            "TEMP": os.environ.get("TEMP"), "TMP": os.environ.get("TMP"),
        },
        "checks": {}, "failure": None, "all_checks_ok": False,
    }
    try:
        if report["asset_sha256"] != "4b5afa5ddb881457a197b4c632791622748bf0506f1c3f67609fc57906d65d8e":
            raise RuntimeError("a2 fixture SHA changed; allowlist record is stale")
        runtime_manifest = None
        runtime_dir = os.environ.get("MEDIASTUDIO_RUNTIME_DIR")
        if runtime_dir:
            manifest_path = Path(runtime_dir) / "runtime-manifest.json"
            if manifest_path.is_file():
                m = json.loads(manifest_path.read_text(encoding="utf-8"))
                runtime_manifest = {"path": str(manifest_path), "mlt_version": m.get("mlt_version"),
                                    "schema": m.get("schema"), "artifact_count": len(m.get("artifacts", {}))}
        report["runtime_manifest"] = runtime_manifest
        original = Project.load(PROJECT, check_files=True)
        original_json = original.to_json()
        sequence = original.active_sequence
        asset_a2 = next(a for a in original.media_assets if a.id == "asset_a2")
        track_a2 = next(t for t in sequence.tracks if t.id == "track_a2")
        # Isolate a2 and remove phase12's original trim/gap: full source 0..240 at timeline 0.
        project = deepcopy(original)
        project.media_assets = [deepcopy(asset_a2)]
        isolated_seq = deepcopy(sequence)
        isolated_seq.tracks = [deepcopy(track_a2)]
        project.sequences = [isolated_seq]
        project.active_sequence_id = isolated_seq.id
        clip = isolated_seq.tracks[0].clips[0]
        clip.timeline_start = 0; clip.source_in = 0; clip.source_out = 240
        plan = plan_audio_export(project, sequence_id=isolated_seq.id, base_dir=BASE, check_files=True)
        report["isolated_project"] = {
            "mode": plan.mode.value, "reason": plan.reason.value, "plan_id": plan.plan_id,
            "total_frames": plan.total_frames, "audio_tracks": list(plan.enabled_audio_track_ids),
            "clip": {"id": clip.id, "timeline_start": clip.timeline_start,
                     "source_in": clip.source_in, "source_out": clip.source_out},
            "video_tracks": list(plan.enabled_video_track_ids),
        }
        with tempfile.TemporaryDirectory(prefix="a2-s1-oracle-", dir=str(ROOT / ".cache")) as td:
            wav_path = Path(td) / "a2-only-mlt.wav"
            t0 = time.perf_counter()
            with build_s1_audio_graph(project, sequence_id=isolated_seq.id, base_dir=BASE) as graph:
                report["graph"] = {"kind": graph.info.graph_kind, "audio_track_ids": list(graph.info.audio_track_ids),
                                   "clip_count": graph.info.clip_count, "mix_count": graph.info.audio_mix_transition_count,
                                   "has_video_graph": graph.info.has_video_graph, "total_frames": graph.info.total_frames,
                                   "sample_rate": graph.info.audio_sample_rate}
                consumer = graph._mlt.Consumer(graph._profile, "avformat")
                try:
                    if not consumer.is_valid():
                        raise RuntimeError("MLT avformat Consumer is not valid")
                    settings = {"target": str(wav_path), "format": "wav", "acodec": "pcm_s16le",
                                "ar": str(graph.info.audio_sample_rate), "ac": "2", "vn": "1", "real_time": "-1"}
                    for key, value in settings.items():
                        rc = consumer.set(key, value)
                        if rc != 0:
                            raise RuntimeError(f"consumer.set({key}) rc={rc}")
                    graph._tractor.set_speed(1.0); graph._tractor.seek(0)
                    rc_connect = consumer.connect(graph._tractor)
                    rc_run = int(consumer.run()); rc_stop = consumer.stop()
                    if rc_run != 0:
                        raise RuntimeError(f"MLT consumer.run returned {rc_run}")
                    report["mlt_consumer"] = {"connect_rc": rc_connect, "run_rc": rc_run, "stop": str(rc_stop)}
                finally:
                    try: consumer.stop()
                    except Exception: pass
            report["mlt_elapsed_s"] = round(time.perf_counter() - t0, 3)
            with wave.open(str(wav_path), "rb") as w:
                params = w.getparams(); mlt_raw = w.readframes(w.getnframes())
                report["mlt_wav"] = {"channels": params.nchannels, "sample_width": params.sampwidth,
                                     "framerate": params.framerate, "frames": params.nframes}
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("ffmpeg CLI unavailable")
            version = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True, check=True).stdout.splitlines()[0]
            cmd = [ffmpeg, "-v", "error", "-i", str(ASSET), "-map", "0:a:0", "-vn",
                   "-f", "s16le", "-ac", "2", "-ar", "48000", "-"]
            cli = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
            cli_raw = cli.stdout
            mlt_sha = hashlib.sha256(mlt_raw).hexdigest()
            cli_sha = hashlib.sha256(cli_raw).hexdigest()
            first_diff = next((i for i, (a, b) in enumerate(zip(mlt_raw, cli_raw)) if a != b), None)
            if first_diff is None and len(mlt_raw) != len(cli_raw):
                first_diff = min(len(mlt_raw), len(cli_raw))
            report["comparison"] = {
                "mlt_bytes": len(mlt_raw), "cli_bytes": len(cli_raw),
                "mlt_sha256": mlt_sha, "cli_sha256": cli_sha,
                "byte_equal": mlt_raw == cli_raw, "first_different_byte": first_diff,
                "mlt_matches_documented_cli_oracle": mlt_sha == DOCUMENTED_A2_SHA,
                "cli_matches_documented_cli_oracle": cli_sha == DOCUMENTED_A2_SHA,
            }
            report["cli"] = {"command": cmd[1:], "reported_version": version,
                             "returncode": cli.returncode, "stderr": cli.stderr.decode("utf-8", "replace")[:500]}
        report["original_project_unchanged"] = original.to_json() == original_json
        c = report["comparison"]
        report["checks"] = {
            "isolated_s1_audio_only_no_video_graph": report["graph"]["kind"] == "s1_audio_only" and report["graph"]["has_video_graph"] is False,
            "one_audio_track_one_clip_no_mix": report["graph"]["audio_track_ids"] == ["track_a2"] and report["graph"]["clip_count"] == 1 and report["graph"]["mix_count"] == 0,
            "full_240_frames_48000_stereo": report["graph"]["total_frames"] == 240 and report["mlt_wav"] == {"channels": 2, "sample_width": 2, "framerate": 48000, "frames": 384000},
            "mlt_bytes_equal_cli_bytes": c["byte_equal"] and c["mlt_bytes"] == c["cli_bytes"] == 1_536_000,
            "both_equal_documented_oracle": c["mlt_matches_documented_cli_oracle"] and c["cli_matches_documented_cli_oracle"],
            "original_project_unchanged": report["original_project_unchanged"],
        }
        report["all_checks_ok"] = all(report["checks"].values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-5000:]}
        report["all_checks_ok"] = False
    finally:
        report["ended_utc"] = datetime.now(timezone.utc).isoformat()
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["all_checks_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
