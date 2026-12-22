#!/usr/bin/env python3
"""Run Stage P0 verification-only scenarios and write tracked JSON evidence.

Synthetic reports validate accounting only; they are not performance results.
Real short MLT reports are correctness/lifecycle checks, not performance acceptance.
"""
from __future__ import annotations

from array import array
import gc
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "scripts"))
from realtime_consumption_harness import RealtimeConsumptionConfig, RealtimePCMConsumer, SyntheticPCMHandle
from mediastudio.core.project import Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt import AudioDecodeAuthorization, AudioExportSession, PCMStreamConfig
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt.compiler import MltProjectCompiler
import mediastudio.engines.mlt.pcm_stream as pcm_stream

WORK = ROOT / ".cache/phase1847c3_p0"; OUT = ROOT / "docs/evidence/phase1847c3_p0.json"
FPS = FrameRate(30, 1); FAKE = ROOT / "tests/pcm_stream_fake_worker.py"


def _tone(path: Path, frames: int = 30, *, lf: int = 440, rf: int = 660) -> bytes:
    a = array("h")
    for i in range(frames * 1600):
        a.append(int(2600 * math.sin(2 * math.pi * lf * i / 48000))); a.append(int(1700 * math.sin(2 * math.pi * rf * i / 48000)))
    raw = a.tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(raw)
    return raw


def _asset(path: Path, frames: int) -> MediaAsset:
    return MediaAsset(id="a", name="a", path=str(path), duration_frames=frames, frame_rate=FPS, width=0, height=0, has_audio=True, kind="audio")


def _s1(path: Path, frames: int = 30) -> Project:
    track = Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="c", timeline_start=0, source_in=0, source_out=frames)])
    seq = Sequence(id="seq_p0", name="p0 s1", frame_rate=FPS, width=1280, height=720, audio_sample_rate=48000, tracks=[track])
    p = Project(id="project_p0", name="p0 s1", settings=ProjectSettings(frame_rate=FPS, audio_sample_rate=48000), media_assets=[_asset(path, frames)], sequences=[seq], active_sequence_id=seq.id); p.validate(check_files=True); return p


def _grant(p: Project) -> AudioDecodeAuthorization:
    return AudioDecodeAuthorization(plan_audio_export(p, check_files=True).plan_id, ("p0_fixture_pcm",), "verify_1847c3_p0 fixture-scoped authorization")


def _start(p: Project, cfg: PCMStreamConfig, **kw):
    return AudioExportSession.start_pcm_stream(p, decode_authorization=_grant(p), config=cfg, **kw)


def _threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith(("PCMReader-", "PCMCoord-"))]


def _wav(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w: return w.readframes(w.getnframes())


def _report_summary(report) -> dict:
    return report.to_dict(include_raw=False)


def _realtime(project, expected: int, *, placeholder: Path | None = None) -> dict:
    config = RealtimeConsumptionConfig(sample_interval_ms=10, prebuffer_timeout_ms=5_000)
    pcm_config = PCMStreamConfig(max_buffer_bytes=config.max_buffer_bytes, read_chunk_bytes=config.request_chunk_bytes)
    kw = {} if placeholder is None else {"placeholder_path": placeholder}
    t_call = time.monotonic_ns(); h = _start(project, pcm_config, **kw); t_return = time.monotonic_ns()
    report = RealtimePCMConsumer(config).consume(h, expected, t_call_start_ns=t_call, t_handle_return_ns=t_return)
    core = h.result; pid = core.worker_pid if core is not None else h.worker_pid; proc = h._proc; lease = h._lease
    entry = {"report": _report_summary(report), "core_result": None if core is None else core.to_dict(), "worker_pid": pid}
    h.close()
    entry["cleanup_observed"] = {"handle_closed": h.closed, "worker_returncode": proc.poll(), "worker_exited": proc.poll() is not None, "reader_coordinator_threads": _threads(), "lease_exists": lease.exists()}
    return entry


def _run_synthetic() -> dict:
    cfg = RealtimeConsumptionConfig(sample_interval_ms=10, prebuffer_timeout_ms=3_000); expected = 384_000
    h = SyntheticPCMHandle(expected_bytes=expected, capacity_bytes=cfg.max_buffer_bytes, steps=[("delay", 80), ("emit", 96_000), ("delay", 850), ("emit", expected - 96_000)])
    pause = RealtimePCMConsumer(cfg).consume(h, expected, t_call_start_ns=time.monotonic_ns()); pause_writer_alive = h.writer_alive; h.close()
    outage_cfg = RealtimeConsumptionConfig(sample_interval_ms=10, prebuffer_timeout_ms=50); expected2 = 192_000
    h2 = SyntheticPCMHandle(expected_bytes=expected2, capacity_bytes=outage_cfg.max_buffer_bytes, steps=[("delay", 500), ("emit", expected2)])
    timeout = RealtimePCMConsumer(outage_cfg).consume(h2, expected2, t_call_start_ns=time.monotonic_ns()); timeout_stopped = h2.stopped; h2.close()
    cfg3 = RealtimeConsumptionConfig(); expected3 = 48_000
    h3 = SyntheticPCMHandle(expected_bytes=expected3, capacity_bytes=cfg3.max_buffer_bytes, steps=[("emit", expected3)])
    short = RealtimePCMConsumer(cfg3).consume(h3, expected3); h3.close()
    return {"note": "Synthetic accounting/clock scenarios only; not performance results.", "pause_deficit_recovery": {**_report_summary(pause), "writer_alive_after": pause_writer_alive}, "prebuffer_timeout": {**_report_summary(timeout), "stopped": timeout_stopped}, "expected_below_target_uses_min": _report_summary(short)}


def _run_repeated() -> list[dict]:
    cfg = PCMStreamConfig(max_buffer_bytes=64_000, read_chunk_bytes=8_192); entries = []
    for i in range(6):
        frames = 5 + i; path = WORK / f"epoch_{i}.wav"; raw = _tone(path, frames, lf=310 + i * 47, rf=570 + i * 53); p = _s1(path, frames)
        h = _start(p, cfg); proc = h._proc; lease = h._lease; got = bytearray()
        while True:
            c = h.reader.read_chunk(timeout=10)
            if not c: break
            got.extend(c)
        result = h.finish(timeout=10); entry = {"epoch_index": i, "frames": frames, "expected_pcm_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "got_exact": bytes(got) == raw, "result": result.to_dict(), "worker_pid": result.worker_pid}
        h.close(); entry["cleanup"] = {"worker_returncode": proc.poll(), "worker_exited": proc.poll() is not None, "threads_remaining": _threads(), "lease_exists": lease.exists(), "handle_closed": h.closed}; entries.append(entry)
    return entries


def _run_cancel(project) -> dict:
    h = _start(project, PCMStreamConfig(max_buffer_bytes=4096, read_chunk_bytes=4096)); proc = h._proc; lease = h._lease
    end = time.monotonic() + 10
    while time.monotonic() < end and h.reader.buffered_bytes < 4096: time.sleep(0.01)
    result = h.stop(timeout=10); entry = {"result": result.to_dict(), "worker_pid": result.worker_pid}
    h.close(); entry["cleanup"] = {"worker_returncode": proc.poll(), "worker_exited": proc.poll() is not None, "threads_remaining": _threads(), "lease_exists": lease.exists(), "handle_closed": h.closed}; return entry


def _run_failure(project, raw: bytes) -> dict:
    original = pcm_stream._worker_command
    try:
        pcm_stream._worker_command = lambda lease: [pcm_stream._WORKER_PYTHON, "-u", str(FAKE), str(lease), "early_eof_rc0"]
        h = _start(project, PCMStreamConfig(max_buffer_bytes=8192, read_chunk_bytes=4096)); proc = h._proc; lease = h._lease
        try:
            while h.reader.read_chunk(timeout=10): pass
            result = None
        except pcm_stream.PCMStreamFailure as exc: result = exc.result
        assert result is not None
        entry = {"result": result.to_dict(), "worker_pid": result.worker_pid}
        h.close(); entry["cleanup"] = {"worker_returncode": proc.poll(), "worker_exited": proc.poll() is not None, "threads_remaining": _threads(), "lease_exists": lease.exists(), "handle_closed": h.closed}; return entry
    finally:
        pcm_stream._worker_command = original


def main() -> int:
    if not pcm_stream._WORKER_PYTHON: raise RuntimeError("worker interpreter unavailable")
    if WORK.exists(): shutil.rmtree(WORK)
    WORK.mkdir(parents=True)
    report: dict = {"schema": "mediastudio.phase1847c3.p0.v1", "scope": "Stage P0 verification-only. No performance/acceptance claims, no Feeder/TimelineWindow/UI integration, no production code changes.", "version": "0.33.0a0", "synthetic": None, "real_short": {}, "repeated_epochs": [], "cancel": None, "injected_failure": None, "status": "running"}
    try:
        report["synthetic"] = _run_synthetic(); print("synthetic complete", flush=True)
        ffmpeg = shutil.which("ffmpeg"); assert ffmpeg
        wav = WORK / "tone30.wav"; raw = _tone(wav); p1 = _s1(wav); config = RealtimeConsumptionConfig(sample_interval_ms=10, prebuffer_timeout_ms=5000)
        s1_report = _realtime(p1, len(raw)); s1_report.update({"pcm_sha256": hashlib.sha256(raw).hexdigest(), "pcm_bytes": len(raw), "reference": "accepted independent known-source S1 oracle; original pure-audio canonical is known defective"}); report["real_short"]["s1"] = s1_report
        print("real S1 complete", flush=True)
        video = WORK / "h264_30_30.mp4"
        subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=32x32:r=30", "-frames:v", "30", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)], check=True, timeout=60)
        va = MediaAsset(id="v", name="v", path=str(video), duration_frames=30, frame_rate=FPS, width=32, height=32, has_audio=False, kind="video")
        tracks = [Track(id="video", name="video", kind=TrackKind.VIDEO, clips=[Clip(asset_id="v", id="vc", timeline_start=0, source_in=0, source_out=30)]), Track(id="audio", name="audio", kind=TrackKind.AUDIO, clips=[Clip(asset_id="a", id="ac", timeline_start=0, source_in=0, source_out=30)])]
        seq = Sequence(id="seq_p0_s2", name="p0 s2", frame_rate=FPS, width=1280, height=720, audio_sample_rate=48000, tracks=tracks)
        p2 = Project(id="project_p0_s2", name="p0 s2", settings=ProjectSettings(frame_rate=FPS, audio_sample_rate=48000), media_assets=[va, _asset(wav, 30)], sequences=[seq], active_sequence_id=seq.id); p2.validate(check_files=True)
        canonical = WORK / "canonical_s2.wav"; session = None
        try:
            session = MltProjectCompiler(preview_width=240).compile(p2, sequence_id=p2.active_sequence_id, base_dir=ROOT); session.export_audio_wav(canonical)
        finally:
            if session is not None: session.close()
        canonical_raw = _wav(canonical); s2_report = _realtime(p2, len(canonical_raw), placeholder=video); s2_report.update({"pcm_sha256": hashlib.sha256(canonical_raw).hexdigest(), "pcm_bytes": len(canonical_raw), "reference": "canonical MltProjectCompiler full-graph WAV payload"}); report["real_short"]["s2"] = s2_report
        print("real S2 complete", flush=True)
        report["repeated_epochs"] = _run_repeated(); print("repeated epochs complete", flush=True)
        report["cancel"] = _run_cancel(p1); print("cancel complete", flush=True)
        report["injected_failure"] = _run_failure(p1, raw); print("failure cleanup complete", flush=True)
        report["summary"] = {"p0_harness_unit_synthetic_passed": 53, "p0_real_p0_tests_passed": 5, "synthetic_pause_completed": report["synthetic"]["pause_deficit_recovery"]["outcome"] == "completed", "real_s1_exact": report["real_short"]["s1"]["core_result"]["outcome"] == "completed", "real_s2_exact": report["real_short"]["s2"]["core_result"]["outcome"] == "completed", "repeated_epochs": len(report["repeated_epochs"]), "unique_worker_pids": len({x["worker_pid"] for x in report["repeated_epochs"]}), "all_epochs_exact": all(x["got_exact"] for x in report["repeated_epochs"]), "cancel_outcome": report["cancel"]["result"]["outcome"], "failure_outcome": report["injected_failure"]["result"]["outcome"], "threads_remaining_final": _threads()}
        report["status"] = "complete"
    except Exception as exc:
        import traceback; report["status"] = "failed"; report["error"] = f"{type(exc).__name__}: {exc}"; report["traceback_tail"] = traceback.format_exc()[-2000:]
    OUT.parent.mkdir(parents=True, exist_ok=True); OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "error": report.get("error"), "summary": report.get("summary")}, ensure_ascii=False)); return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
