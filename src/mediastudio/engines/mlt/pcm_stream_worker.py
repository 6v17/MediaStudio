"""Module-level child-process entry for one continuous raw PCM stdout epoch.

Only primitive CLI arguments are accepted. This process builds its own fresh
Graph and Consumer, bootstraps MLT from an explicit RuntimeLayout, and writes
only raw PCM to stdout. It never imports Qt or touches playback/host code.
"""
from __future__ import annotations

import argparse
import gc
import json
import os
from pathlib import Path
import sys
import time
import traceback
from typing import Any


def _status(path: Path, payload: dict[str, Any]) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lease", required=True)
    args = parser.parse_args(argv)
    lease = Path(args.lease).resolve()
    launch = json.loads((lease / "launch.json").read_text(encoding="utf-8"))
    status_path = lease / "status.json"
    graph = None
    consumer = None
    consumer_stop_called = False
    consumer_stop_rc: Any = None
    consumer_run_rc: Any = None
    graph_closed = False
    plan_graph_kind = ""
    graph_runtime_version = ""
    graph_binding_version = ""
    stage = "loading"
    try:
        _status(status_path, {"stage": "loading", "pid": os.getpid()})
        from mediastudio.core.project import Project
        from mediastudio.engines.mlt.audio_export_plan import AudioExportPolicy, plan_audio_export
        from mediastudio.engines.mlt.audio_export_s1 import build_s1_audio_graph
        from mediastudio.engines.mlt.audio_export_s2 import build_s2_audio_graph
        from mediastudio.engines.mlt.pcm_ffprobe_contract import FFProbeLaunch
        from mediastudio.engines.mlt.runtime import RuntimeLayout

        layout = RuntimeLayout(Path(launch["runtime_root"]))
        # prepare_environment/initialize_mlt are invoked inside the builders;
        # this call explicitly establishes DLL/data/plugin paths in this process.
        from mediastudio.engines.mlt.runtime import prepare_environment
        prepare_environment(layout)
        project = Project.load(lease / "snapshot.json", check_files=False)
        policy_data = launch["policy"]
        policy = AudioExportPolicy(allowed_sample_rates=frozenset(policy_data["allowed_sample_rates"]), max_audio_tracks=policy_data["max_audio_tracks"], max_video_tracks=policy_data["max_video_tracks"])
        stage = "planning"
        plan = plan_audio_export(project, sequence_id=launch["sequence_id"], base_dir=Path(launch["base_dir"]), check_files=True, policy=policy)
        if plan.plan_id != launch["plan_id"] or plan.mode.value != launch["mode"] or not plan.audio_graph_eligible:
            raise RuntimeError(f"worker plan mismatch: mode={plan.mode.value}, reason={plan.reason.value}, plan_id={plan.plan_id}")
        auth_plan_id = launch.get("authorization_plan_id")
        auth_profiles = launch.get("authorized_profiles")
        auth_basis = launch.get("authorization_basis")
        if auth_plan_id != plan.plan_id or launch.get("plan_id") != auth_plan_id:
            raise PermissionError("worker recomputed plan_id does not match authorization plan binding")
        if not isinstance(auth_profiles, list) or not auth_profiles or any(not isinstance(p, str) or not p for p in auth_profiles) or not isinstance(auth_basis, str) or not auth_basis:
            raise PermissionError("worker authorization profiles/basis missing or invalid")
        _status(status_path, {"stage": "planning", "pid": os.getpid(), "plan_id": plan.plan_id, "mode": plan.mode.value, "totalframes": plan.total_frames})
        stage = "building"
        if plan.mode.value == "s1_audio_only":
            graph = build_s1_audio_graph(project, sequence_id=launch["sequence_id"], base_dir=Path(launch["base_dir"]), policy=policy, layout=layout)
        elif plan.mode.value == "s2_video_placeholder":
            placeholder = launch.get("placeholder_path")
            if not placeholder:
                raise RuntimeError("S2 worker requires caller-provided placeholder_path")
            ffprobe_launch = FFProbeLaunch.from_executable(
                Path(layout.root).parent / "bin" / "ffprobe.exe")
            graph = build_s2_audio_graph(
                project, sequence_id=launch["sequence_id"], placeholder_path=placeholder,
                base_dir=Path(launch["base_dir"]), policy=policy, layout=layout,
                ffprobe_launch=ffprobe_launch,
            )
        else:
            raise RuntimeError(f"unsupported mode {plan.mode.value}")
        _status(status_path, {"stage": "graph_built", "pid": os.getpid(), "plan_id": plan.plan_id, "mode": plan.mode.value, "graph_kind": graph.info.graph_kind})
        plan_graph_kind = str(graph.info.graph_kind)
        graph_runtime_version = str(graph.info.runtime_version)
        graph_binding_version = str(graph.info.binding_version)
        if str(layout.root.resolve()) != str(Path(launch["runtime_root"]).resolve()) or str(launch.get("expected_runtime_version")) != graph_runtime_version or str(launch.get("expected_binding_version")) != graph_binding_version:
            raise RuntimeError("worker initialized runtime/version does not match launch expectation")
        stage = "consumer_setup"
        consumer = graph._mlt.Consumer(graph._profile, "avformat")
        if not consumer.is_valid():
            raise RuntimeError("avformat Consumer is invalid")
        properties = {"target": "pipe:1", "f": "s16le", "format": "s16le", "acodec": "pcm_s16le", "ar": str(graph.info.audio_sample_rate), "ac": "2", "vn": "1", "real_time": "-1"}
        for key, value in properties.items():
            rc = consumer.set(key, value)
            if rc != 0:
                raise RuntimeError(f"Consumer rejected {key}={value!r}: rc={rc}")
        graph._tractor.set_speed(1.0)
        graph._tractor.seek(int(launch["start_frame"]))
        if consumer.connect(graph._tractor) != 0:
            raise RuntimeError("Consumer could not connect to graph tractor")
        _status(status_path, {"stage": "running", "pid": os.getpid(), "plan_id": plan.plan_id, "mode": plan.mode.value, "graph_kind": graph.info.graph_kind, "properties": properties, "start_frame": int(launch["start_frame"])})
        stage = "run"
        consumer_run_rc = int(consumer.run())
        _status(status_path, {"stage": "run_returned", "pid": os.getpid(), "plan_id": plan.plan_id, "mode": plan.mode.value, "graph_kind": graph.info.graph_kind, "consumer_run_rc": consumer_run_rc, "properties": properties})
        stage = "stop"
        # This order is mandatory in this MLT build, regardless of run return code.
        consumer_stop_rc = consumer.stop()
        consumer_stop_called = True
        _status(status_path, {"stage": "consumer_stopped", "pid": os.getpid(), "plan_id": plan.plan_id, "mode": plan.mode.value, "graph_kind": graph.info.graph_kind, "consumer_run_rc": consumer_run_rc, "consumer_stop_called": True, "consumer_stop_rc": str(consumer_stop_rc)})
        consumer = None
        stage = "closing"
        graph.close()
        graph_closed = True
        graph = None
        gc.collect()
        ok = consumer_run_rc == 0
        _status(status_path, {"stage": "done" if ok else "failed", "pid": os.getpid(), "plan_id": plan.plan_id, "mode": plan.mode.value, "graph_kind": str(plan_graph_kind), "consumer_run_rc": consumer_run_rc, "consumer_stop_called": True, "consumer_stop_rc": str(consumer_stop_rc), "graph_closed": True, "session_closed": True, "cleanup_verified": True, "runtime_root": str(layout.root), "runtime_version": str(graph_runtime_version), "binding_version": str(graph_binding_version), "authorization_plan_id": auth_plan_id, "authorized_profiles": auth_profiles, "authorization_basis": auth_basis, "message": None if ok else "Consumer.run returned nonzero"})
        return 0 if ok else 1
    except BaseException as exc:
        # Cleanup is still mandatory after failures. stop before releasing Consumer.
        if consumer is not None:
            try:
                consumer_stop_rc = consumer.stop()
                consumer_stop_called = True
            except BaseException:
                pass
            consumer = None
        if graph is not None:
            try:
                graph_closed = True
                graph.close()
            except BaseException:
                graph_closed = False
            graph = None
        gc.collect()
        try:
            _status(status_path, {"stage": "failed", "pid": os.getpid(), "stage_failed": stage, "error_type": type(exc).__name__, "message": str(exc)[:2000], "traceback_tail": traceback.format_exc()[-2000:], "consumer_run_rc": consumer_run_rc, "consumer_stop_called": consumer_stop_called, "consumer_stop_rc": str(consumer_stop_rc), "graph_closed": graph_closed})
        except BaseException:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
