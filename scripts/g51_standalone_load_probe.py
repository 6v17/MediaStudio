#!/usr/bin/env python3
"""G5.1 prototype only: inspect real S1/S2 graph loading in a standalone runtime.

This script is copied inside the prototype deployment root and included in its
per-file manifest. It is a probe, not a production worker or an authorization
boundary.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback
import wave


def _write_wav(path: Path) -> None:
    frame = b"".join((1000).to_bytes(2, "little", signed=True) for _ in range(2))
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48_000)
        wav.writeframes(frame * 48_000)


def _base_project(tmp: Path, name: str):
    from mediastudio.core.project import (
        Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind,
    )
    fps = FrameRate(30, 1)
    wav = tmp / f"{name}.wav"
    _write_wav(wav)
    audio_asset = MediaAsset(
        id=f"audio_{name}", name=name, path=str(wav), duration_frames=30,
        frame_rate=fps, width=0, height=0, has_audio=True, kind="audio",
    )
    audio_track = Track(id=f"audio_track_{name}", name="A1", kind=TrackKind.AUDIO, clips=[
        Clip(id=f"audio_clip_{name}", asset_id=audio_asset.id, timeline_start=0,
             source_in=0, source_out=30),
    ])
    project = Project(
        id=f"project_{name}", name=name, settings=ProjectSettings(frame_rate=fps),
        media_assets=[audio_asset], sequences=[Sequence(
            id="seq_probe", name="g51 probe", frame_rate=fps, width=1280, height=720,
            audio_sample_rate=48_000, tracks=[audio_track],
        )], active_sequence_id="seq_probe",
    )
    return project, wav


def _s2_project(tmp: Path, fixture_video: Path):
    from mediastudio.core.project import (
        Clip, FrameRate, MediaAsset, Project, ProjectSettings, Sequence, Track, TrackKind,
    )
    fps = FrameRate(30, 1)
    wav = tmp / "s2_probe.wav"
    _write_wav(wav)
    audio_asset = MediaAsset(
        id="audio_s2", name="S2 probe audio", path=str(wav), duration_frames=30,
        frame_rate=fps, width=0, height=0, has_audio=True, kind="audio",
    )
    video_asset = MediaAsset(
        id="video_s2", name="S2 probe video", path=str(fixture_video.resolve()),
        duration_frames=240, frame_rate=fps, width=1280, height=720,
        has_audio=False, kind="video",
    )
    sequence = Sequence(
        id="seq_probe", name="g51 S2 probe", frame_rate=fps, width=1280, height=720,
        audio_sample_rate=48_000,
        tracks=[
            Track(id="video_track", name="V1", kind=TrackKind.VIDEO, clips=[
                Clip(id="video_clip", asset_id=video_asset.id, timeline_start=0,
                     source_in=0, source_out=30),
            ]),
            Track(id="audio_track", name="A1", kind=TrackKind.AUDIO, clips=[
                Clip(id="audio_clip", asset_id=audio_asset.id, timeline_start=0,
                     source_in=0, source_out=30),
            ]),
        ],
    )
    project = Project(
        id="project_s2", name="G5.1 S2 probe",
        settings=ProjectSettings(frame_rate=fps, audio_sample_rate=48_000),
        media_assets=[audio_asset, video_asset], sequences=[sequence],
        active_sequence_id="seq_probe",
    )
    return project


def _process_modules() -> list[str]:
    if os.name != "nt":
        return []
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    powershell = str(Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    command = (
        "$p=Get-Process -Id " + str(os.getpid()) + "; "
        "$p.Modules | ForEach-Object { $_.FileName }"
    )
    completed = subprocess.run(
        [powershell, "-NoProfile", "-Command", command], capture_output=True,
        text=True, timeout=30, check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"module enumeration failed rc={completed.returncode}: {completed.stderr[:300]}")
    return sorted({line.strip() for line in completed.stdout.splitlines() if line.strip()})


def _norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


def _module_snapshot(root: Path, windows_root: Path) -> dict:
    python_modules = []
    outside = []
    for name, module in sorted(sys.modules.items()):
        filename = getattr(module, "__file__", None)
        if not filename:
            continue
        absolute = os.path.abspath(filename)
        under_root = _norm(absolute).startswith(_norm(str(root)) + os.sep)
        under_windows = _norm(absolute).startswith(_norm(str(windows_root)) + os.sep)
        entry = {"name": name, "file": absolute, "under_root": under_root}
        python_modules.append(entry)
        if not under_root and not under_windows:
            outside.append(entry)
    native = _process_modules()
    outside_native = [
        p for p in native
        if not (_norm(p).startswith(_norm(str(root)) + os.sep)
                or _norm(p).startswith(_norm(str(windows_root)) + os.sep))
    ]
    return {"python_modules": python_modules, "outside_python_modules": outside,
            "native_modules": native, "outside_native_modules": outside_native}


def run(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    runtime_root = Path(args.runtime_root).resolve()
    windows_root = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
    if not runtime_root.is_dir():
        raise RuntimeError(f"runtime root missing: {runtime_root}")
    sys_path = list(sys.path)
    outside_sys_path = [
        p for p in sys_path
        if p and not _norm(p).startswith(_norm(str(root)) + os.sep)
    ]
    import site
    import mediastudio

    result = {
        "schema": "mediastudio.g5.1.standalone-load-probe.v1",
        "ok": False,
        "root": str(root),
        "executable": sys.executable,
        "version": sys.version,
        "prefix": sys.prefix,
        "base_prefix": sys.base_prefix,
        "flags": {
            "isolated": int(bool(getattr(sys.flags, "isolated", 0))),
            "ignore_environment": int(bool(getattr(sys.flags, "ignore_environment", 0))),
            "safe_path": int(bool(getattr(sys.flags, "safe_path", False))),
            "no_user_site": int(bool(getattr(sys.flags, "no_user_site", 0))),
            "dont_write_bytecode": int(bool(getattr(sys.flags, "dont_write_bytecode", 0))),
        },
        "enable_user_site": bool(getattr(site, "ENABLE_USER_SITE", None)),
        "sys_path": sys_path,
        "outside_sys_path": outside_sys_path,
        "mediastudio_file": str(Path(mediastudio.__file__).resolve()),
        "mediastudio_version": mediastudio.__version__,
        "s1": None, "s2": None,
        "python_modules": [], "outside_python_modules": [],
        "native_modules": [], "outside_native_modules": [],
    }
    from mediastudio.engines.mlt.runtime import RuntimeLayout, prepare_environment
    from mediastudio.engines.mlt.audio_export_s1 import build_s1_audio_graph
    from mediastudio.engines.mlt.audio_export_s2 import build_s2_audio_graph
    layout = RuntimeLayout(runtime_root)
    prepare_environment(layout)
    scratch = Path(args.scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    fixture = Path(args.fixture_video).resolve()
    project_s1, _ = _base_project(scratch, "s1_probe")
    graph_s1 = None
    graph_s2 = None
    try:
        graph_s1 = build_s1_audio_graph(
            project_s1, sequence_id="seq_probe", base_dir=scratch, layout=layout)
        s1_modules = _process_modules()
        result["s1"] = {
            "graph_kind": graph_s1.info.graph_kind, "mode": "s1_audio_only",
            "runtime_version": graph_s1.info.runtime_version,
            "binding_version": graph_s1.info.binding_version,
            "native_module_count": len(s1_modules),
        }
        graph_s2 = build_s2_audio_graph(
            _s2_project(scratch, fixture), sequence_id="seq_probe",
            placeholder_path=fixture, base_dir=scratch, layout=layout)
        s2_modules = _process_modules()
        result["s2"] = {
            "graph_kind": graph_s2.info.graph_kind, "mode": "s2_video_placeholder",
            "runtime_version": graph_s2.info.runtime_version,
            "binding_version": graph_s2.info.binding_version,
            "native_module_count": len(s2_modules),
        }
        result["s1_native_modules"] = s1_modules
        result["s2_native_modules"] = s2_modules
    finally:
        for graph in (graph_s2, graph_s1):
            if graph is not None:
                graph.close()
    snapshot = _module_snapshot(root, windows_root)
    result.update(snapshot)
    result["all_python_under_root"] = not result["outside_python_modules"]
    result["all_native_under_root_or_windows"] = not result["outside_native_modules"]
    result["all_sys_path_under_root"] = not outside_sys_path
    result["ok"] = bool(
        result["s1"] and result["s2"]
        and result["s1"]["runtime_version"] and result["s2"]["binding_version"]
        and result["all_python_under_root"]
        and result["all_native_under_root_or_windows"]
        and result["all_sys_path_under_root"]
    )
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if result["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--runtime-root", required=True)
    parser.add_argument("--fixture-video", required=True)
    parser.add_argument("--scratch", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    try:
        return run(args)
    except BaseException as exc:
        try:
            Path(args.out).write_text(json.dumps({
                "schema": "mediastudio.g5.1.standalone-load-probe.v1",
                "ok": False, "error_type": type(exc).__name__, "message": str(exc),
                "traceback": traceback.format_exc(),
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except BaseException:
            pass
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
