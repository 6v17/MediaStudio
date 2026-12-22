#!/usr/bin/env python3
"""Stage S independent-stream performance/resource verification (read-only production).

Modes: --mode fast|realtime|long. Each writes its own raw evidence JSON.
No production files/defaults or playback paths are modified. These are
standalone stream measurements, not video-preview concurrency acceptance.
"""
from __future__ import annotations

from array import array
from copy import deepcopy
from datetime import datetime, timezone
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import wave
import argparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
from realtime_consumption_harness import RealtimeConsumptionConfig, RealtimeOutcome, RealtimePCMConsumer
from stage_s_resource_sampler import ProcessResourceSampler
from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt import AudioDecodeAuthorization, AudioExportSession, PCMStreamConfig
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export

WORK = ROOT / ".cache/phase1847c3_s"; FIX = WORK / "fixtures"; EVID = ROOT / "docs/evidence"
FPS30 = FrameRate(30, 1)
PHASE12_SHA = "22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653"
PHASE12_BYTES = 1_536_000
BENCH300_SHA = "32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10"
BENCH300_BYTES = 57_600_000
PHASE12_PROJECT = ROOT / "samples/phase12/phase12_demo.project.json"
BENCH300_PROJECT = ROOT / ".cache/phase181/projects/bench_300s.project.json"
WAV_A = ROOT / ".cache/phase1845/assets/probe_signal.wav"
WAV_B = ROOT / ".cache/phase1845/assets/signal_b.wav"
WAV_C = ROOT / ".cache/phase1845/assets/signal_c.wav"


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b: break
            h.update(b)
    return h.hexdigest()


def _git_head() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(ROOT), capture_output=True, text=True, check=True).stdout.strip()
    except Exception:
        return None


def _meta(mode: str) -> dict:
    return {"schema": "mediastudio.phase1847c3.stage_s.v1", "mode": mode, "scope": "Stage S standalone independent-stream fast/realtime/resource verification only; no preview concurrency/Feeder/playback integration; no production code changes.", "started_utc": datetime.now(timezone.utc).isoformat(), "git_head_at_start": _git_head(), "python": sys.version.split()[0], "platform": sys.platform, "logic_cpus": os.cpu_count(), "production_version": __import__("mediastudio").__version__}


def _write(out: Path, obj: dict) -> None:
    out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _ensure_placeholder(frames: int) -> Path:
    FIX.mkdir(parents=True, exist_ok=True); path = FIX / f"h264_black32_30x1_{frames}f.mp4"
    if not path.is_file() or _probe_len(path) != frames:
        ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
        subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=32x32:r=30", "-frames:v", str(frames), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True, timeout=120)
    if _probe_len(path) != frames: raise RuntimeError(f"placeholder length mismatch {path}")
    return path


def _probe_len(path: Path) -> int | None:
    try:
        ffprobe = shutil.which("ffprobe"); assert ffprobe
        cp = subprocess.run([ffprobe, "-v", "error", "-count_frames", "-show_entries", "stream=codec_type,codec_name,nb_read_frames,r_frame_rate", "-of", "json", str(path)], capture_output=True, text=True, check=True, timeout=30)
        streams = json.loads(cp.stdout).get("streams", []); videos = [s for s in streams if s.get("codec_type") == "video"]; audios = [s for s in streams if s.get("codec_type") == "audio"]
        if len(videos) == 1 and not audios and videos[0].get("codec_name") == "h264" and videos[0].get("r_frame_rate") == "30/1":
            return int(videos[0].get("nb_read_frames"))
    except Exception:
        return None
    return None


def _absolute_phase12() -> Project:
    p = Project.load(PHASE12_PROJECT, check_files=False)
    assets = []
    for a in p.media_assets:
        d = dict(a.__dict__); d["path"] = str((PHASE12_PROJECT.parent / a.path).resolve()); assets.append(MediaAsset(**d))
    p = Project(**{**p.__dict__, "media_assets": assets}); p.validate(check_files=True); return p


def _phase12_s1() -> Project:
    p = deepcopy(_absolute_phase12()); seq = p.active_sequence
    p = Project(**{**p.__dict__, "sequences": [Sequence(**{**seq.__dict__, "tracks": [t for t in seq.tracks if t.kind is TrackKind.AUDIO]})]}); p.validate(check_files=True); return p


def _load_bench300() -> Project:
    if not BENCH300_PROJECT.is_file(): raise RuntimeError("existing real bench300 project is missing")
    p = Project.load(BENCH300_PROJECT, check_files=False); p.validate(check_files=True); return p


def _wav_info(path: Path) -> tuple[int, bytes]:
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (2, 2, 48000): raise RuntimeError(f"unexpected WAV format {path}")
        raw = w.readframes(w.getnframes()); return w.getnframes(), raw


def _s1_oracle() -> tuple[Project, bytes, dict]:
    for p in (WAV_A, WAV_B, WAV_C):
        if not p.is_file(): raise RuntimeError(f"existing accepted S1 WAV fixture missing: {p.name}")
    _na, a = _wav_info(WAV_A); _nb, b = _wav_info(WAV_B); _nc, c = _wav_info(WAV_C)
    assets = [MediaAsset(id="audio_a", name="a", path=str(WAV_A.resolve()), duration_frames=240, frame_rate=FPS30, width=0, height=0, has_audio=True, kind="audio"),
              MediaAsset(id="audio_b", name="b", path=str(WAV_B.resolve()), duration_frames=90, frame_rate=FPS30, width=0, height=0, has_audio=True, kind="audio"),
              MediaAsset(id="audio_c", name="c", path=str(WAV_C.resolve()), duration_frames=60, frame_rate=FPS30, width=0, height=0, has_audio=True, kind="audio")]
    ta = Track(id="ta", name="ta", kind=TrackKind.AUDIO, clips=[Clip(asset_id="audio_a", id="a1", timeline_start=0, source_in=10, source_out=50), Clip(asset_id="audio_a", id="a2", timeline_start=45, source_in=60, source_out=80)])
    tb = Track(id="tb", name="tb", kind=TrackKind.AUDIO, clips=[Clip(asset_id="audio_b", id="b1", timeline_start=15, source_in=0, source_out=60)])
    tc = Track(id="tc", name="tc", kind=TrackKind.AUDIO, clips=[Clip(asset_id="audio_c", id="c1", timeline_start=30, source_in=5, source_out=50)])
    seq = Sequence(id="seq_s1oracle", name="S1 independent oracle", frame_rate=FPS30, width=1280, height=720, audio_sample_rate=48000, tracks=[ta, tb, tc])
    p = Project(id="project_s1oracle", name="S1 independent oracle", settings=ProjectSettings(frame_rate=FPS30, audio_sample_rate=48000), media_assets=assets, sequences=[seq], active_sequence_id=seq.id); p.validate(check_files=True)
    total_frames = 75; acc = [0] * (total_frames * 1600 * 2)
    for raw, start, si, so in [(a, 0, 10, 50), (a, 45, 60, 80), (b, 15, 0, 60), (c, 30, 5, 50)]:
        part = array("h"); part.frombytes(raw[si * 6400:so * 6400]); base = start * 3200
        for i, v in enumerate(part): acc[base + i] += v
    oracle = array("h", (max(-32768, min(32767, v)) for v in acc)).tobytes()
    meta = {"kind": "independent integer-sum Oracle from existing known PCM WAV fixtures", "total_frames":75, "assets_sha256": {"probe_signal.wav": hashlib.sha256(a).hexdigest(), "signal_b.wav": hashlib.sha256(b).hexdigest(), "signal_c.wav": hashlib.sha256(c).hexdigest()}, "clips": "A trim source10..50@0; A trim60..80@45; B source0..60@15; C source5..50@30; trims/gap/overlap", "sha256": hashlib.sha256(oracle).hexdigest(), "bytes": len(oracle)}
    return p, oracle, meta


def _grant(p: Project) -> AudioDecodeAuthorization:
    plan = plan_audio_export(p, check_files=True)
    if not plan.audio_graph_eligible: raise RuntimeError(f"not eligible {plan.mode}/{plan.reason}")
    return AudioDecodeAuthorization(plan.plan_id, ("stage_s_verified_fixture_scope",), "verification-only Stage S fixture-scoped authorization; not production profile registry")


def _read_fast(handle) -> tuple[int, str, int | None, int | None, int]:
    h = hashlib.sha256(); total = 0; first = None; first1 = None; t1 = None
    while True:
        data = handle.reader.read_chunk(timeout=30)
        now = time.monotonic_ns()
        if not data: break
        if len(data) % 4: raise RuntimeError("misaligned chunk")
        if first is None: first = now
        total += len(data); h.update(data)
        if first1 is None and total >= 192_000: first1 = total; t1 = now
    return total, h.hexdigest(), first, t1, total


def _fast_one(p: Project, *, expected_bytes: int, expected_sha: str, placeholder: Path | None, sampler_interval_s: float = 0.02) -> dict:
    grant = _grant(p)
    pcmcfg = PCMStreamConfig(max_buffer_bytes=384_000, read_chunk_bytes=32_768)
    kw = {} if placeholder is None else {"placeholder_path": placeholder}
    t_call = time.monotonic_ns(); handle = None; sampler = None
    try:
        handle = AudioExportSession.start_pcm_stream(p, decode_authorization=grant, config=pcmcfg, **kw); t_return = time.monotonic_ns()
        pid = handle.worker_pid; lease = handle._lease
        sampler = ProcessResourceSampler(pid, interval_s=sampler_interval_s, lease_path=lease, t0_ns=t_call, label="fast"); sampler.start()
        total, sha, first, t1, _ = _read_fast(handle); t_eof = time.monotonic_ns()
        result = handle.finish(timeout=30); t_terminal = time.monotonic_ns()
        resources = sampler.finish(); sampler = None
        proc = handle._proc; core = result.to_dict()
        handle.close(); t_closed = time.monotonic_ns()
        cleanup = {"worker_returncode": proc.poll(), "worker_exited": result.worker_exited, "reader_exited": result.reader_exited, "pipe_closed": result.pipe_closed, "lease_cleanup_ok": result.lease_cleanup_ok, "worker_cleanup_verified": result.worker_cleanup_verified, "cleanup_error": result.cleanup_error, "lease_exists_after_close": lease.exists(), "handle_closed": handle.closed, "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]}
        success = bool(total == expected_bytes and sha == expected_sha and result.outcome.value == "completed" and result.state.value == "completed" and result.delivered_pcm_bytes == result.expected_pcm_bytes and result.consumed_pcm_bytes == result.expected_pcm_bytes and cleanup["worker_returncode"] == 0 and cleanup["lease_exists_after_close"] is False and cleanup["handle_closed"] and not cleanup["pcm_threads_remaining"])
        return {"worker_pid": pid, "success": success, "timestamps_monotonic_ns": {"call_start": t_call, "handle_return": t_return, "first_chunk": first, "first_1s_ready": t1, "eof_observed": t_eof, "terminal_finish": t_terminal, "closed": t_closed},
                "timings_ms": {"launcher_latency": round((t_return - t_call) / 1e6, 3), "first_chunk_from_call": None if first is None else round((first - t_call) / 1e6, 3), "first_chunk_from_return": None if first is None else round((first - t_return) / 1e6, 3), "first_1s_ready_from_call": None if t1 is None else round((t1 - t_call) / 1e6, 3), "first_1s_ready_from_return": None if t1 is None else round((t1 - t_return) / 1e6, 3), "full_drain_to_terminal": round((t_terminal - t_call) / 1e6, 3), "after_first_chunk_to_terminal": None if first is None else round((t_terminal - first) / 1e6, 3)},
                "expected_bytes": expected_bytes, "expected_sha256": expected_sha, "actual_bytes": total, "actual_sha256": sha, "core_result": core, "peak_buffer_bytes": result.peak_buffer_bytes, "buffer_capacity_bytes": pcmcfg.max_buffer_bytes, "cleanup": cleanup, "resources": resources}
    finally:
        if sampler is not None:
            try: sampler.finish()
            except Exception: pass
        if handle is not None and not handle.closed:
            try: handle.close(timeout=5)
            except Exception: pass


def run_fast(kind: str, p: Project, expected: bytes | None, oracle_meta: dict, placeholder: Path | None) -> dict:
    result = {"mode": "fast-drain", "graph_kind": kind, "reference": oracle_meta, "requested_fresh_epochs": 10, "success_count": 0, "attempts": [], "failures": [], "retries": []}
    expected_bytes = len(expected) if expected is not None else int(oracle_meta["bytes"])
    expected_sha = hashlib.sha256(expected).hexdigest() if expected is not None else str(oracle_meta["sha256"])
    seen_pids = set(); success = 0; attempt_no = 0
    while success < 10 and attempt_no < 12:
        attempt_no += 1; logical = success
        try:
            rec = _fast_one(p, expected_bytes=expected_bytes, expected_sha=expected_sha, placeholder=placeholder)
            rec.update({"logical_epoch": logical, "attempt": attempt_no, "fresh_after_runner_boot": logical == 0, "retry": attempt_no > logical + 1})
            rec["unique_new_worker_pid"] = rec["worker_pid"] not in seen_pids
            if rec["success"] and rec["unique_new_worker_pid"]:
                seen_pids.add(rec["worker_pid"]); rec["retained"] = True; success += 1; result["attempts"].append(rec); result["success_count"] = success
            else:
                rec["retained"] = False; result["failures"].append(rec); result["retries"].append({"logical_epoch": logical, "attempt": attempt_no, "reason": "record failed validation or PID not unique"})
        except Exception as exc:
            import traceback
            result["failures"].append({"logical_epoch": logical, "attempt": attempt_no, "error": f"{type(exc).__name__}: {exc}", "traceback_tail": traceback.format_exc()[-1500:]}); gc.collect()
    result["passed"] = success == 10 and not result["failures"]
    result["unique_worker_pids"] = len(seen_pids)
    return result


def _rt_summary(report) -> dict:
    return report.to_dict(include_raw=False)


def run_realtime_section(kind: str, p: Project, expected_bytes: int, expected_sha: str, oracle_meta: dict, placeholder: Path | None, *, interval_s: float, prebuffer_timeout_ms: int) -> dict:
    config = RealtimeConsumptionConfig(sample_interval_ms=100, prebuffer_timeout_ms=prebuffer_timeout_ms)
    pcmcfg = PCMStreamConfig(max_buffer_bytes=config.max_buffer_bytes, read_chunk_bytes=config.request_chunk_bytes)
    grant = _grant(p); kw = {} if placeholder is None else {"placeholder_path": placeholder}
    t_call = time.monotonic_ns(); handle = None; sampler = None
    try:
        handle = AudioExportSession.start_pcm_stream(p, decode_authorization=grant, config=pcmcfg, **kw); t_return = time.monotonic_ns(); pid = handle.worker_pid; lease = handle._lease
        sampler = ProcessResourceSampler(pid, interval_s=interval_s, lease_path=lease, t0_ns=t_call, label=f"realtime-{kind}"); sampler.start()
        report = RealtimePCMConsumer(config).consume(handle, expected_bytes, t_call_start_ns=t_call, t_handle_return_ns=t_return, record_raw_events=False)
        core = handle.result; resources = sampler.finish(); sampler = None
        proc = handle._proc
        entry = {"graph_kind": kind, "reference": oracle_meta, "config": report.config.__dict__, "report": _rt_summary(report), "core_result": None if core is None else core.to_dict(), "worker_pid": pid, "sampler_t0_ns": t_call}
        handle.close(); t_closed = time.monotonic_ns()
        entry["cleanup"] = {"seconds_from_call_to_closed": round((t_closed - t_call) / 1e6, 3), "worker_returncode": proc.poll(), "handle_closed": handle.closed, "lease_exists_after_close": lease.exists(), "pcm_threads_remaining": [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))], "core_flags": {} if core is None else {k: getattr(core, k) for k in ("worker_exited", "reader_exited", "pipe_closed", "lease_cleanup_ok", "worker_cleanup_verified", "forced_terminated", "cleanup_error")}}
        entry["resources"] = resources
        rr = report
        # Buffer watermark comes from core.result peak (hard upper bound) and P0 samples do not include an independent max; use core peak.
        entry["passed"] = bool(rr.outcome is RealtimeOutcome.COMPLETED and rr.consumed_bytes == expected_bytes and rr.sha256 == expected_sha and core is not None and core.outcome.value == "completed" and core.delivered_pcm_bytes == core.consumed_pcm_bytes == core.expected_pcm_bytes == expected_bytes and rr.starvation_event_count == 0 and rr.max_deficit_bytes == 0 and rr.final_deficit_bytes == 0 and rr.starvation_events_after_expected == 0 and core.peak_buffer_bytes <= config.max_buffer_bytes and entry["cleanup"]["worker_returncode"] == 0 and not entry["cleanup"]["lease_exists_after_close"] and not entry["cleanup"]["pcm_threads_remaining"])
        return entry
    finally:
        if sampler is not None:
            try: sampler.finish()
            except Exception: pass
        if handle is not None and not handle.closed:
            try: handle.close(timeout=5)
            except Exception: pass


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--mode", choices=["fast", "realtime", "long"], required=True); args = parser.parse_args()
    mode = args.mode; out = EVID / f"phase1847c3_s_{mode}.json"; report = _meta(mode); report["status"] = "running"
    try:
        WORK.mkdir(parents=True, exist_ok=True)
        if mode == "fast":
            p1, oracle, oracle_meta = _s1_oracle(); ph = _ensure_placeholder(240); p2 = _absolute_phase12()
            report["projects"] = {"s1_oracle": oracle_meta, "s2_phase12": {"project": str(PHASE12_PROJECT.relative_to(ROOT)), "placeholder": str(ph.relative_to(ROOT)), "placeholder_sha256": _sha(ph), "canonical_sha256": PHASE12_SHA, "canonical_bytes": PHASE12_BYTES}}
            report["s1"] = run_fast("s1", p1, oracle, oracle_meta, None); print("fast S1", report["s1"]["success_count"], report["s1"]["passed"], flush=True)
            report["s2"] = run_fast("s2", p2, None, {"kind": "canonical full-graph PCM payload", "sha256": PHASE12_SHA, "bytes": PHASE12_BYTES, "evidence": "docs/evidence/phase1844_light_audio_graph.json / phase1847b3 matrix"}, ph)
            report["s2"]["reference"] = {"kind": "validated canonical PCM", "sha256": PHASE12_SHA, "bytes": PHASE12_BYTES}; print("fast S2", report["s2"]["success_count"], report["s2"]["passed"], flush=True)
            report["passed"] = report["s1"]["passed"] and report["s2"]["passed"]
        elif mode == "realtime":
            ph = _ensure_placeholder(240); p2 = _absolute_phase12(); p1 = _phase12_s1()
            ref1 = {"kind": "canonical full-graph PCM of original phase12 with same audio tracks; accepted7B3 canonical-equivalent for S1 phase12-derived; independent known-source S1 Oracle is used in fast-drain", "sha256": PHASE12_SHA, "bytes": PHASE12_BYTES}
            ref2 = {"kind": "validated canonical PCM phase12", "sha256": PHASE12_SHA, "bytes": PHASE12_BYTES}
            report["s1"] = run_realtime_section("s1", p1, PHASE12_BYTES, PHASE12_SHA, ref1, None, interval_s=0.05, prebuffer_timeout_ms=20000); print("realtime S1", report["s1"]["passed"], flush=True)
            report["s2"] = run_realtime_section("s2", p2, PHASE12_BYTES, PHASE12_SHA, ref2, ph, interval_s=0.05, prebuffer_timeout_ms=20000); print("realtime S2", report["s2"]["passed"], flush=True)
            report["passed"] = report["s1"]["passed"] and report["s2"]["passed"]
        else:
            if not BENCH300_PROJECT.is_file(): raise RuntimeError("missing existing real bench300 project")
            p = _load_bench300(); seq = p.active_sequence
            if seq.duration_frames != 9000 or seq.frame_rate != FPS30: raise RuntimeError(f"bench300 fixture mismatch frames={seq.duration_frames} fps={seq.frame_rate}")
            ph = _ensure_placeholder(9000); report["project"] = {"project": str(BENCH300_PROJECT.relative_to(ROOT)), "sequence_frames": seq.duration_frames, "fps": "30/1", "duration_s": 300, "tracks": [(t.id, t.kind.value, len(t.clips)) for t in seq.tracks], "placeholder": str(ph.relative_to(ROOT)), "placeholder_sha256": _sha(ph), "reference": {"kind": "prior canonical/7B3 validated benchmark PCM", "sha256": BENCH300_SHA, "bytes": BENCH300_BYTES}}
            report["bench300"] = run_realtime_section("s2", p, BENCH300_BYTES, BENCH300_SHA, report["project"]["reference"], ph, interval_s=0.5, prebuffer_timeout_ms=30000)
            # Persist raw evidence before asserting gates so a failure is never lost.
            report["passed"] = bool(report["bench300"]["passed"]); print("bench300 consumed", report["bench300"]["report"]["consumed_bytes"], report["bench300"]["report"]["sha256"], "passed", report["passed"], flush=True)
        report["summary"] = {"passed": report["passed"]}
    except BaseException as exc:
        import traceback
        report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-3000:]; report["passed"] = False
    report["ended_utc"] = datetime.now(timezone.utc).isoformat(); report["status"] = "complete" if report.get("passed") else "failed"
    _write(out, report); print(json.dumps({"out": str(out.relative_to(ROOT)), "status": report["status"], "passed": report.get("passed"), "error": report.get("error"), "summary": report.get("summary")}, ensure_ascii=False)); return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
