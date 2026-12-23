#!/usr/bin/env python3
"""G5.1.2 prototype: run the real PCM Worker inside the standalone deployment root.

No production file is edited. The production start_pcm_stream/PCMStreamHandle/
PCMPlaybackFeeder classes are reused, while this prototype process temporarily
replaces only the Worker command/environment/cwd before calling
start_pcm_stream. The replacement is restored immediately after launch.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
import wave


# The host-side canonical-WAV oracle also imports mlt7.py from the deployment
# root. Never let this prototype process write bytecode into that artifact.
sys.dont_write_bytecode = True

import g51_standalone_prototype as builder
import g51_standalone_load_probe as load_probe
from mediastudio.core.project import Project
from mediastudio.engines.mlt.audio_export_plan import plan_audio_export
from mediastudio.engines.mlt.audio_export_session import AudioDecodeAuthorization, AudioExportSession
from mediastudio.engines.mlt.audio_export_s1 import build_s1_audio_graph
from mediastudio.engines.mlt.audio_export_s2 import build_s2_audio_graph
from mediastudio.engines.mlt.pcm_stream import (
    PCMStreamConfig, PCMStreamOutcome, PCMStreamState,
)
from mediastudio.engines.mlt.runtime import RuntimeLayout
from mediastudio.playback.pcm_feeder import PCMOpenedStream, PCMPlaybackFeeder


REPO = builder.REPO
CACHE = builder.CACHE
ROOT = builder.DEFAULT_ROOT
EVIDENCE = REPO / "docs" / "evidence" / "m2_g5_1_full_worker_prototype.json"
MANIFEST_EVIDENCE = builder.DEFAULT_MANIFEST
RUN_ROOT = CACHE / "g5_1_full_worker_run"
RUN_DIR = RUN_ROOT / "run"
MEDIA_DIR = RUN_DIR / "media"
CANONICAL_DIR = RUN_DIR / "canonical"
LEASE_ROOT = RUN_DIR / "leases"
TMP_DIR = RUN_DIR / "tmp"
FIXTURE = ROOT / "probe_fixtures" / "v1_base.mp4"
FFPLAY = ROOT / "bin" / "ffplay.exe"
FFPROBE = ROOT / "bin" / "ffprobe.exe"
WINDOWS_ROOT = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
GRANT_BASIS = "G5.1.2 standalone full-worker prototype; fixture-scoped test-only authorization, not a production grant"
_REAL_POPEN = subprocess.Popen


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_under(path: str | Path, root: str | Path) -> bool:
    return _norm(path).startswith(_norm(root) + os.sep)


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _process_modules(pid: int) -> list[str]:
    powershell = str(WINDOWS_ROOT / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    command = (
        "$ErrorActionPreference='Stop'; $p=Get-Process -Id " + str(int(pid)) + "; "
        "$p.Modules | ForEach-Object { $_.FileName }"
    )
    completed = subprocess.run(
        [powershell, "-NoProfile", "-Command", command], capture_output=True,
        text=True, timeout=30, check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"module enumeration pid={pid} failed rc={completed.returncode}: "
                           f"{completed.stderr[-500:]}")
    return sorted({line.strip() for line in completed.stdout.splitlines() if line.strip()})


def _module_report(paths: list[str], *, what: str) -> dict:
    allowed = sum(
        1 for p in paths if _is_under(p, ROOT) or _is_under(p, WINDOWS_ROOT)
    )
    outside = [p for p in paths if not (_is_under(p, ROOT) or _is_under(p, WINDOWS_ROOT))]
    return {
        "what": what, "count": len(paths), "allowed_root_or_windows_count": allowed,
        "outside_count": len(outside), "outside": outside, "modules": paths,
    }


def _worker_import_origins(stderr_path: Path) -> dict:
    text = stderr_path.read_text(encoding="utf-8", errors="replace")
    origins = set()
    modules = []
    pattern = re.compile(r"^import\s+(\S+)\s+#\s+(?:code object from\s+)?(.+)$")
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("# code object from "):
            origin = line[len("# code object from "):].strip()
            if re.match(r"^[A-Za-z]:[\\/]", origin) or origin.startswith("\\\\"):
                origins.add(origin)
            continue
        match = pattern.match(line)
        if not match:
            continue
        origin = match.group(2).strip()
        if re.match(r"^[A-Za-z]:[\\/]", origin) or origin.startswith("\\\\"):
            origins.add(origin)
            modules.append({"name": match.group(1), "origin": origin})
    origins_sorted = sorted(origins)
    outside = [
        origin for origin in origins_sorted
        if not (_is_under(origin, ROOT) or _is_under(origin, WINDOWS_ROOT))
    ]
    return {
        "stderr_bytes": len(text.encode("utf-8", errors="replace")),
        "import_origin_count": len(origins_sorted),
        "origins": origins_sorted,
        "outside_origins": outside,
        "import_entries": modules,
    }


def _wait_worker_running(handle, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        # Do not poll status.json while the Worker may be doing its atomic
        # status.tmp -> status.json replace (Windows can transiently deny that
        # replace while another handle is open). The production handle only
        # reads status after the worker exits; this probe waits for real PCM
        # bytes instead and then reads the already-written running snapshot once.
        if handle.reader.buffered_bytes > 0:
            time.sleep(0.01)
            try:
                last = _json(handle._status_path)
            except (OSError, ValueError):
                last = {}
            if last.get("stage") == "running":
                return last
            if last.get("stage") in {"failed", "done"}:
                raise RuntimeError(f"worker reached terminal before running: {last}")
        if handle.result is not None:
            raise RuntimeError(f"worker ended before producing PCM: {handle.result.to_dict()}")
        if handle._proc.poll() is not None:
            raise RuntimeError(f"worker exited before running: rc={handle._proc.returncode}, status={last}")
        time.sleep(0.01)
    raise TimeoutError(f"worker did not produce PCM/status running: {last}")


def _worker_env(run_dir: Path) -> dict[str, str]:
    return builder.clean_env(ROOT, run_dir)


def _isolated_command(lease: Path) -> list[str]:
    return [
        str(ROOT / "python" / "python.exe"), "-I", "-B", "-v", "-u", "-m",
        "mediastudio.engines.mlt.pcm_stream_worker", "--lease", str(lease),
    ]


def _start_worker(project: Project, grant: AudioDecodeAuthorization, mode: str,
                  config: PCMStreamConfig) -> tuple[object, dict]:
    """Call production start_pcm_stream with only this process's launch helpers patched."""
    import mediastudio.engines.mlt.pcm_stream as ps

    env = _worker_env(RUN_DIR)
    trace: dict = {}
    original_command = ps._worker_command
    original_environment = ps._worker_environment
    original_subprocess = ps.subprocess
    original_tempdir = tempfile.tempdir

    def isolated_popen(command, **kwargs):
        supplied_cwd = kwargs.get("cwd")
        kwargs["cwd"] = str(ROOT)
        kwargs["env"] = dict(env)
        trace.update({
            "command": [str(part) for part in command],
            "supplied_lease_cwd": str(supplied_cwd),
            "effective_cwd": str(ROOT),
            "environment": dict(env),
            "instrumentation": ["-v"],
        })
        proc = _REAL_POPEN(command, **kwargs)
        trace["pid"] = proc.pid
        return proc

    proxy = types.SimpleNamespace(
        Popen=isolated_popen, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
        CREATE_NO_WINDOW=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        ps._worker_command = _isolated_command
        ps._worker_environment = lambda runtime_root: dict(env)
        ps.subprocess = proxy
        tempfile.tempdir = str(LEASE_ROOT)
        handle = ps.start_pcm_stream(
            project, decode_authorization=grant, config=config, sequence_id="seq_probe",
            base_dir=str(MEDIA_DIR),
            placeholder_path=str(FIXTURE) if mode == "s2" else None,
            runtime_root=str(ROOT / "runtime"),
        )
    finally:
        ps._worker_command = original_command
        ps._worker_environment = original_environment
        ps.subprocess = original_subprocess
        tempfile.tempdir = original_tempdir
    trace["lease"] = str(handle._lease)
    trace["lease_relative_to_run"] = os.path.relpath(handle._lease, RUN_ROOT)
    trace["environment_keys"] = sorted(env)
    trace["runtime_root"] = str(ROOT / "runtime")
    return handle, trace


def _capture_running_worker(handle) -> dict:
    status = _wait_worker_running(handle)
    native_paths = _process_modules(handle.worker_pid)
    imports = _worker_import_origins(handle._stderr_path)
    return {
        "status_when_sampled": status,
        "native": _module_report(native_paths, what="worker"),
        "python_imports": imports,
        "worker_pid": int(handle.worker_pid),
    }


def _residual_pcm_threads() -> list[str]:
    return sorted(
        thread.name for thread in threading.enumerate()
        if thread.name.startswith(("PCMReader-", "PCMCoord-")) and thread.is_alive()
    )


def _clean_handle_checks(handle, result, *, lease_existed_before: bool) -> dict:
    return {
        "lease_existed_before": bool(lease_existed_before),
        "lease_exists_after": bool(handle._lease.exists()),
        "handle_closed": bool(handle.closed),
        "reader_thread_alive": bool(handle._reader_thread.is_alive()),
        "coord_thread_alive": bool(handle._coord_thread.is_alive()),
        "worker_process_poll": handle._proc.poll(),
        "pipe_closed": bool(handle._pipe.closed),
        "stderr_stream_closed": bool(handle._stderr_stream.closed),
        "residual_pcm_threads": _residual_pcm_threads(),
        "result": result.to_dict(),
    }


def _canonical_oracle(project: Project, grant: AudioDecodeAuthorization, mode: str) -> dict:
    layout = RuntimeLayout(ROOT / "runtime")
    if mode == "s1":
        graph = build_s1_audio_graph(project, sequence_id="seq_probe", base_dir=MEDIA_DIR, layout=layout)
    else:
        graph = build_s2_audio_graph(
            project, sequence_id="seq_probe", base_dir=MEDIA_DIR,
            placeholder_path=FIXTURE, layout=layout,
        )
    try:
        if graph.plan.plan_id != grant.plan_id:
            raise RuntimeError("canonical graph plan_id differs from Worker plan_id")
        session = AudioExportSession(graph)
        out = CANONICAL_DIR / f"{mode}_canonical.wav"
        try:
            rendered = session.render_wav(out, decode_authorization=AudioDecodeAuthorization(
                grant.plan_id, grant.profiles,
                "G5.1.2 prototype canonical-WAV oracle only; fixture-scoped, not production",
            ))
        finally:
            session.close()
        with wave.open(str(out), "rb") as wav:
            frames = wav.getnframes()
            expected = wav.readframes(frames)
            params = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
        source_matches = None
        if mode == "s1":
            with wave.open(str(project.media_assets[0].path), "rb") as source:
                source_raw = source.readframes(source.getnframes())
            source_matches = expected == source_raw
        return {
            "graph_kind": graph.info.graph_kind,
            "graph_mode": graph.plan.mode.value,
            "graph_plan_id": graph.plan.plan_id,
            "wav_sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
            "data_bytes": len(expected),
            "data_sha256": hashlib.sha256(expected).hexdigest(),
            "sample_frames": frames,
            "channels": params[0], "sample_width_bytes": params[1], "sample_rate": params[2],
            "source_raw_matches_canonical": source_matches,
            "rendered_result": rendered.to_dict(),
            "expected_bytes": expected,
        }
    finally:
        # AudioExportSession.close() owns and closes the graph on its normal path.
        if not graph.closed:
            graph.close()


def _byte_worker_case(mode: str, project: Project, grant: AudioDecodeAuthorization,
                      oracle: dict) -> tuple[dict, bytes]:
    config = PCMStreamConfig(max_buffer_bytes=65_536, read_chunk_bytes=16_384)
    handle, launch = _start_worker(project, grant, mode, config)
    lease_existed_before = handle._lease.is_dir()
    try:
        sampled = _capture_running_worker(handle)
        received = bytearray()
        while True:
            chunk = handle.reader.read_chunk(timeout=20.0)
            if chunk == b"":
                break
            received.extend(chunk)
        result = handle.finish(timeout=20.0)
        handle.close(timeout=20.0)
        clean = _clean_handle_checks(handle, result, lease_existed_before=lease_existed_before)
        raw = bytes(received)
        expected = oracle["expected_bytes"]
        outcome = result.outcome
        return {
            "mode": mode, "kind": "byte_fidelity_natural",
            "launch": launch, "worker_sampling": sampled,
            "received_bytes": len(raw), "received_sha256": hashlib.sha256(raw).hexdigest(),
            "canonical_expected_bytes": len(expected),
            "canonical_data_sha256": oracle["data_sha256"],
            "byte_equal": raw == expected,
            "length_equal": len(raw) == len(expected),
            "cleanup": clean,
            "checks": {
                "runner_running_status": sampled["status_when_sampled"].get("stage") == "running",
                "natural_completed": outcome is PCMStreamOutcome.COMPLETED and result.state is PCMStreamState.COMPLETED,
                "worker_returncode_zero": result.worker_returncode == 0,
                "consumer_run_rc_zero": result.consumer_run_rc == 0,
                "worker_cleanup_verified": bool(result.worker_cleanup_verified),
                "worker_exited": bool(result.worker_exited),
                "reader_exited": bool(result.reader_exited),
                "pipe_closed": bool(result.pipe_closed),
                "lease_cleanup_ok": bool(result.lease_cleanup_ok),
                "cleanup_error_none": result.cleanup_error is None,
                "handle_closed": bool(handle.closed),
                "lease_removed": not handle._lease.exists(),
                "no_pcm_threads": not _residual_pcm_threads(),
                "all_received_consumed": result.delivered_pcm_bytes == len(raw)
                    and result.consumed_pcm_bytes == len(raw) and result.discarded_buffer_bytes == 0,
                "byte_equal": raw == expected,
                "expected_bytes_match": len(raw) == result.expected_pcm_bytes,
            },
        }, raw
    finally:
        if not handle.closed:
            try:
                handle.close(timeout=10.0)
            except BaseException:
                pass


def _ffplay_factory(holder: dict, clean_env: dict[str, str]):
    def factory():
        command = [
            str(FFPLAY), "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit",
            "-i", "pipe:0",
        ]
        proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, bufsize=0, cwd=str(ROOT), env=dict(clean_env),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        holder.update({
            "command": command, "cwd": str(ROOT), "environment": dict(clean_env),
            "pid": proc.pid, "proc": proc,
        })
        return proc
    return factory


def _play_worker_case(mode: str, project: Project, grant: AudioDecodeAuthorization,
                      oracle: dict) -> dict:
    config = PCMStreamConfig(max_buffer_bytes=65_536, read_chunk_bytes=16_384)
    handle, launch = _start_worker(project, grant, mode, config)
    lease_existed_before = handle._lease.is_dir()
    events: list[dict] = []
    ffplay_holder: dict = {}
    expected_bytes = len(oracle["expected_bytes"])
    opened_count = {"n": 0}
    clean_env = _worker_env(RUN_DIR)
    feeder = None
    try:
        worker_sampled = _capture_running_worker(handle)
        def opener():
            opened_count["n"] += 1
            return PCMOpenedStream(handle=handle, expected_pcm_bytes=expected_bytes)
        feeder = PCMPlaybackFeeder(
            912, 0, opener=opener, ffplay_factory=_ffplay_factory(ffplay_holder, clean_env),
            event_sink=events.append, prebuffer_bytes=32_000,
        )
        feeder.start()
        deadline = time.monotonic() + 60.0
        ready_event = None
        terminal_event = None
        ffplay_sampling = None
        while time.monotonic() < deadline:
            snapshot = list(events)
            if ready_event is None:
                ready_event = next((e for e in snapshot if e.get("kind") == "ready"), None)
                if ready_event is not None:
                    proc = ffplay_holder.get("proc")
                    if proc is not None and proc.poll() is None:
                        ffplay_sampling = _module_report(
                            _process_modules(proc.pid), what="ffplay")
                    ffplay_holder["ready_event"] = dict(ready_event)
            terminal_event = next((e for e in snapshot if e.get("kind") in
                                   {"completed", "failed", "cancelled", "cleanup_failed"}), None)
            if terminal_event is not None and ready_event is not None and ffplay_sampling is not None:
                break
            if terminal_event is not None and not feeder.thread.is_alive():
                break
            time.sleep(0.005)
        feeder.thread.join(timeout=10.0)
        if terminal_event is None:
            raise TimeoutError(f"PCMPlaybackFeeder produced no terminal event; events={events}")
        ffplay_proc = ffplay_holder.get("proc")
        ffplay_info = {
            "command": ffplay_holder.get("command"),
            "cwd": ffplay_holder.get("cwd"),
            "environment_keys": sorted(clean_env),
            "path": str(FFPLAY),
            "pid": ffplay_holder.get("pid"),
            "ready_event": ready_event,
            "loaded_modules": ffplay_sampling,
            "poll_after_terminal": None if ffplay_proc is None else ffplay_proc.poll(),
            "returncode_after_terminal": None if ffplay_proc is None else ffplay_proc.returncode,
        }
        result = handle.result
        clean = _clean_handle_checks(handle, result, lease_existed_before=lease_existed_before)
        terminal_kind = terminal_event.get("kind")
        checks = {
            "runner_running_status": worker_sampled["status_when_sampled"].get("stage") == "running",
            "terminal_completed": terminal_kind == "completed",
            "terminal_cleanup_confirmed": terminal_event.get("cleanup_confirmed") is True,
            "opener_called_once": opened_count["n"] == 1,
            "bound_ffplay_executable": ffplay_holder.get("command", [""])[0] == str(FFPLAY),
            "ffplay_cwd_is_root": ffplay_holder.get("cwd") == str(ROOT),
            "ffplay_ready_observed": ready_event is not None,
            "ffplay_loaded_modules_sampled": ffplay_sampling is not None and ffplay_sampling["count"] > 0,
            "ffplay_exited": ffplay_proc is not None and ffplay_proc.poll() is not None,
            "ffplay_returncode_zero": ffplay_proc is not None and ffplay_proc.returncode == 0,
            "worker_result_completed": result is not None and result.outcome is PCMStreamOutcome.COMPLETED
                and result.state is PCMStreamState.COMPLETED,
            "worker_returncode_zero": result is not None and result.worker_returncode == 0,
            "consumer_run_rc_zero": result is not None and result.consumer_run_rc == 0,
            "worker_cleanup_verified": result is not None and bool(result.worker_cleanup_verified),
            "worker_exited": result is not None and bool(result.worker_exited),
            "reader_exited": result is not None and bool(result.reader_exited),
            "pipe_closed": result is not None and bool(result.pipe_closed),
            "lease_cleanup_ok": result is not None and bool(result.lease_cleanup_ok),
            "cleanup_error_none": result is not None and result.cleanup_error is None,
            "handle_closed": bool(handle.closed),
            "lease_removed": not handle._lease.exists(),
            "no_pcm_threads": not _residual_pcm_threads(),
            "expected_bytes_consumed": result is not None
                and result.expected_pcm_bytes == result.delivered_pcm_bytes == result.consumed_pcm_bytes == expected_bytes,
        }
        return {
            "mode": mode, "kind": "bound_ffplay_natural",
            "launch": launch, "worker_sampling": worker_sampled,
            "feeder_terminal_event": terminal_event,
            "feeder_events": [e.get("kind") for e in events],
            "ffplay": ffplay_info, "cleanup": clean, "checks": checks,
        }
    finally:
        if feeder is not None and feeder.thread.is_alive():
            feeder.cancel("prototype-harness-cleanup")
            feeder.thread.join(timeout=10.0)
        if not handle.closed:
            try:
                handle.close(timeout=10.0)
            except BaseException:
                pass


def _cancel_worker_case(mode: str, project: Project, grant: AudioDecodeAuthorization) -> dict:
    config = PCMStreamConfig(max_buffer_bytes=16_384, read_chunk_bytes=4096)
    handle, launch = _start_worker(project, grant, mode, config)
    lease_existed_before = handle._lease.is_dir()
    try:
        sampled = _capture_running_worker(handle)
        t0 = time.monotonic()
        accepted = handle.request_stop()
        result = handle.join(timeout=20.0)
        if result is None:
            raise TimeoutError("handle.join returned None after request_stop")
        elapsed = round(time.monotonic() - t0, 3)
        handle.close(timeout=20.0)
        clean = _clean_handle_checks(handle, result, lease_existed_before=lease_existed_before)
        return {
            "mode": mode, "kind": "cancel_while_worker_blocked",
            "launch": launch, "worker_sampling": sampled,
            "request_stop_accepted": bool(accepted), "cancel_elapsed_s": elapsed,
            "cleanup": clean,
            "checks": {
                "runner_running_status": sampled["status_when_sampled"].get("stage") == "running",
                "outcome_cancelled_by_caller": result.outcome is PCMStreamOutcome.CANCELLED_BY_CALLER,
                "state_cancelled": result.state is PCMStreamState.CANCELLED,
                "forced_terminated": bool(result.forced_terminated),
                "worker_returncode_nonzero": result.worker_returncode not in (0, None),
                "worker_cleanup_not_claimed_graceful": bool(result.worker_cleanup_verified) is False,
                "worker_exited": bool(result.worker_exited),
                "reader_exited": bool(result.reader_exited),
                "pipe_closed": bool(result.pipe_closed),
                "lease_cleanup_ok": bool(result.lease_cleanup_ok),
                "cleanup_error_none": result.cleanup_error is None,
                "handle_closed": bool(handle.closed),
                "lease_removed": not handle._lease.exists(),
                "no_pcm_threads": not _residual_pcm_threads(),
            },
        }
    finally:
        if not handle.closed:
            try:
                handle.close(timeout=10.0)
            except BaseException:
                pass


def _safe_clean_runroot() -> None:
    builder.safe_clean(RUN_ROOT, expected_parent=CACHE)
    for path in (RUN_DIR, MEDIA_DIR, CANONICAL_DIR, LEASE_ROOT, TMP_DIR):
        path.mkdir(parents=True, exist_ok=True)


def main() -> int:
    started = time.perf_counter()
    if not (ROOT / "deployment-manifest.json").is_file():
        raise RuntimeError(f"standalone deployment root missing: {ROOT}")
    before_manifest = builder.build_manifest(ROOT)
    committed_manifest = _json(MANIFEST_EVIDENCE)
    _safe_clean_runroot()

    project_s1, source_wav = load_probe._base_project(MEDIA_DIR, "s1")
    project_s2 = load_probe._s2_project(MEDIA_DIR, FIXTURE)
    projects = {"s1": project_s1, "s2": project_s2}
    grants = {}
    oracles = {}
    for mode, project in projects.items():
        plan = plan_audio_export(project, sequence_id="seq_probe", base_dir=MEDIA_DIR, check_files=True)
        grants[mode] = AudioDecodeAuthorization(plan.plan_id, ("pcm_s16le_fixture",), GRANT_BASIS)
        oracle = _canonical_oracle(project, grants[mode], mode)
        oracles[mode] = oracle
    for oracle in oracles.values():
        del oracle["expected_bytes"]
    # Recreate the expected bytes only inside this process for comparisons.
    expected_by_mode = {}
    for mode in ("s1", "s2"):
        with wave.open(str(CANONICAL_DIR / f"{mode}_canonical.wav"), "rb") as wav:
            expected_by_mode[mode] = wav.readframes(wav.getnframes())
        oracles[mode]["expected_bytes"] = expected_by_mode[mode]

    cases = {}
    for mode in ("s1", "s2"):
        byte_case, _ = _byte_worker_case(mode, projects[mode], grants[mode], oracles[mode])
        cases[f"{mode}_byte_fidelity"] = byte_case
        cases[f"{mode}_bound_ffplay"] = _play_worker_case(
            mode, projects[mode], grants[mode], oracles[mode])
        cases[f"{mode}_cancel"] = _cancel_worker_case(mode, projects[mode], grants[mode])
    for oracle in oracles.values():
        oracle.pop("expected_bytes", None)

    remaining_leases = sorted(str(p.relative_to(RUN_ROOT)) for p in LEASE_ROOT.iterdir())
    after_manifest = builder.build_manifest(ROOT)
    checks = {
        "artifact_manifest_before_matches_committed": (
            before_manifest["manifest_sha256"] == committed_manifest["manifest_sha256"]),
        "artifact_manifest_unchanged_after_worker_probes": (
            before_manifest["manifest_sha256"] == after_manifest["manifest_sha256"]),
        "artifact_file_count_unchanged": before_manifest["file_count"] == after_manifest["file_count"],
        "no_pycache_in_artifact_manifest": all(
            "__pycache__" not in item["path"] and not item["path"].endswith((".pyc", ".pyo"))
            for item in after_manifest["files"]),
        "all_expected_leases_removed": remaining_leases == [],
        "all_cases_have_only_allowed_worker_native_modules": all(
            c["worker_sampling"]["native"]["outside_count"] == 0 for c in cases.values()),
        "all_cases_have_only_allowed_worker_python_import_origins": all(
            not c["worker_sampling"]["python_imports"]["outside_origins"] for c in cases.values()),
        "all_cases_sampled_worker_native_modules": all(
            c["worker_sampling"]["native"]["count"] > 0 for c in cases.values()),
        "all_cases_sampled_worker_python_origins": all(
            c["worker_sampling"]["python_imports"]["import_origin_count"] > 0 for c in cases.values()),
        "all_cases_effective_cwd_is_deployment_root": all(
            c["launch"]["effective_cwd"] == str(ROOT)
            and c["launch"]["supplied_lease_cwd"] != c["launch"]["effective_cwd"]
            for c in cases.values()),
        "all_cases_worker_command_uses_root_python_I_B": all(
            c["launch"]["command"][0] == str(ROOT / "python" / "python.exe")
            and "-I" in c["launch"]["command"] and "-B" in c["launch"]["command"]
            for c in cases.values()),
        "all_cases_lease_removed": all(
            c["checks"]["lease_removed"] for c in cases.values()),
        "all_ffplay_cases_have_only_allowed_modules": all(
            c["ffplay"]["loaded_modules"] is not None
            and c["ffplay"]["loaded_modules"]["outside_count"] == 0
            for c in cases.values() if c["kind"] == "bound_ffplay_natural"),
    }
    for key, case in cases.items():
        for check_name, value in case["checks"].items():
            checks[f"{key}.{check_name}"] = bool(value)

    evidence = {
        "schema": "mediastudio.g5.1.2.full-worker-prototype.v1",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "G5.1.2 standalone runtime full Worker prototype; no production code modified",
        "authorization_scope": (
            "AudioDecodeAuthorization fixture-scoped test-only attestation for plan_id; "
            "not a ProductionPCMGrant/ProductionPCMAuthorizer decision and not real decode-profile authorization"),
        "artifact": {
            "root": str(ROOT), "before": {k: before_manifest[k] for k in
                                         ("file_count", "total_bytes", "manifest_sha256")},
            "after": {k: after_manifest[k] for k in
                      ("file_count", "total_bytes", "manifest_sha256")},
            "committed_manifest_sha256": committed_manifest["manifest_sha256"],
            "unchanged": before_manifest["manifest_sha256"] == after_manifest["manifest_sha256"],
        },
        "launch_contract": {
            "executable": str(ROOT / "python" / "python.exe"),
            "flags": ["-I", "-B", "-u", "-v", "-m"],
            "instrumentation_note": "-v only adds CPython import-origin log to stderr; stdout stays raw PCM",
            "cwd": str(ROOT), "lease_argument_absolute": True,
            "bound_ffplay": str(FFPLAY), "bound_ffprobe": str(FFPROBE),
            "runtime_root": str(ROOT / "runtime"),
            "environment_policy": "explicit minimal env; no ambient PYTHON* or user PATH",
            "environment_keys": sorted(_worker_env(RUN_DIR)),
            "launcher_patch_scope": "in-process prototype only: temporarily replaced pcm_stream._worker_command/_worker_environment/subprocess then restored after start",
        },
        "oracles": oracles,
        "cases": cases,
        "remaining_lease_entries": remaining_leases,
        "source": {
            "builder_script_sha256": builder.sha256(Path(__file__).resolve()),
            "load_probe_script_sha256": builder.sha256(REPO / "scripts" / "g51_standalone_load_probe.py"),
        },
        "checks": checks,
        "all_checks_ok": all(value is True for value in checks.values()),
        "elapsed_s": round(time.perf_counter() - started, 3),
    }
    _write_json(EVIDENCE, evidence)
    print(json.dumps({
        "evidence": str(EVIDENCE),
        "all_checks_ok": evidence["all_checks_ok"],
        "elapsed_s": evidence["elapsed_s"],
        "manifest_sha256": after_manifest["manifest_sha256"],
        "checks_false": [k for k, v in checks.items() if v is not True],
        "cases": {
            key: {
                "kind": case["kind"], "checks_false": [k for k, v in case["checks"].items() if v is not True],
                "received_bytes": case.get("received_bytes"),
                "received_sha256": case.get("received_sha256"),
                "canonical_sha256": case.get("canonical_data_sha256"),
                "worker_native_count": case["worker_sampling"]["native"]["count"],
                "worker_native_outside": case["worker_sampling"]["native"]["outside"],
                "worker_import_origin_count": case["worker_sampling"]["python_imports"]["import_origin_count"],
                "worker_import_outside": case["worker_sampling"]["python_imports"]["outside_origins"],
                "ffplay_native_count": (case.get("ffplay") or {}).get("loaded_modules", {}).get("count")
                    if case.get("ffplay") and case["ffplay"].get("loaded_modules") else None,
                "ffplay_outside": (case.get("ffplay") or {}).get("loaded_modules", {}).get("outside")
                    if case.get("ffplay") and case["ffplay"].get("loaded_modules") else None,
                "ffplay_rc": (case.get("ffplay") or {}).get("returncode_after_terminal"),
                "terminal": case.get("feeder_terminal_event", {}).get("kind"),
                "lease_removed": case["checks"].get("lease_removed"),
            } for key, case in cases.items()
        },
    }, ensure_ascii=False, indent=2))
    return 0 if evidence["all_checks_ok"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        traceback.print_exc()
        raise
