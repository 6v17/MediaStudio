#!/usr/bin/env python3
"""Run the Phase 0 evidence pass and write reproducible acceptance artifacts.

This complements the pytest suite: it prints a machine-readable report, saves
preview/export frames and UI grabs, and exports the demo MP4 through the real
PySide6 window engine path.  By default Qt uses the offscreen platform.  Pass
``--native`` on a desktop session to use the normal Windows Qt platform.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def qt_wait(app, predicate, timeout: float = 20.0) -> bool:
    end = time.perf_counter() + timeout
    while time.perf_counter() < end:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.004)
    app.processEvents()
    return bool(predicate())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true", help="use the normal Windows Qt platform instead of offscreen")
    parser.add_argument("--evidence-dir", default=str(ROOT / "docs" / "evidence"))
    parser.add_argument("--export", default=str(ROOT / "exports" / "mediastudio_phase0_demo.mp4"))
    args = parser.parse_args(argv)

    if args.native:
        os.environ["QT_QPA_PLATFORM"] = "windows"
    else:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        if Path(r"C:\Windows\Fonts").is_dir():
            os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

    import numpy as np
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication

    import check_mlt
    from mediastudio.core.media_engine import PlaybackState
    from mediastudio.core.phase0_scenario import OverlaySettings, ProjectModel
    from mediastudio.engines.mlt.adapter import MltCompositionSession
    from mediastudio.ui.main_window import MainWindow

    evidence_dir = Path(args.evidence_dir).resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    export_path = Path(args.export).resolve()
    export_path.parent.mkdir(parents=True, exist_ok=True)
    if export_path.exists():
        export_path.unlink()

    def arr(packet):
        return np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4)

    def mad(a, b, mask=None) -> float:
        delta = np.abs(a[..., :3].astype(np.int16) - b[..., :3].astype(np.int16)).mean(axis=2)
        return float(delta[mask].mean() if mask is not None else delta.mean())

    def save_packet(packet, path: Path) -> None:
        image = QImage(packet.rgba, packet.width, packet.height, packet.width * 4, QImage.Format.Format_RGBA8888).copy()
        if not image.save(str(path), "PNG"):
            raise RuntimeError(f"could not save {path}")

    app = QApplication.instance() or QApplication(["mediastudio-verify"])
    project = ProjectModel(
        primary=str((ROOT / "samples" / "v1_base.mp4").resolve()),
        overlay=str((ROOT / "samples" / "v2_pip.mp4").resolve()),
    )
    environment = check_mlt.collect()
    shutil.copy2(environment["manifest_path"], evidence_dir / "runtime-manifest-7.42.0.json")
    report: dict = {
        "schema": "mediastudio.phase0.evidence.v2",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "qt_platform": app.platformName(),
        "environment": environment,
    }
    version_lock = {
        "binding_header_version": environment.get("binding_header_version"),
        "runtime_version": environment.get("runtime_version"),
        "manifest_version": environment.get("declared_mlt_version"),
        "melt_cli_version": environment.get("melt_cli_version_output"),
        "runtime_package_version": environment.get("runtime_package_version"),
        "runtime_packages": environment.get("runtime_package_versions", {}),
        "versions_aligned": environment.get("versions_aligned"),
        "hashed_artifacts_verified": environment.get("hashed_artifacts_verified"),
        "passed": bool(
            environment.get("ok")
            and environment.get("versions_aligned") is True
            and environment.get("binding_header_version") == "7.42.0"
            and environment.get("runtime_version") == "7.42.0"
            and environment.get("declared_mlt_version") == "7.42.0"
            and environment.get("melt_cli_version_output") == "melt.exe 7.42.0"
            and environment.get("hashed_artifacts_verified", 0) >= 8
        ),
    }
    report["phase01_version_lock"] = version_lock
    measurements: dict = {}
    report["measurements"] = measurements

    # ---- synchronous, pixel-level composition checks ----------------------
    full = MltCompositionSession(project)
    base = MltCompositionSession(ProjectModel(primary=project.primary))
    try:
        measurements["composition_info"] = full.info.to_dict()
        f0, f30, f60 = arr(full.render(0)), arr(full.render(30)), arr(full.render(60))
        b60 = arr(base.render(60))
        save_packet(full.render(60), evidence_dir / "preview_composited_960x540.png")
        save_packet(base.render(60), evidence_dir / "preview_v1_only_960x540.png")
        h, w = f60.shape[:2]
        x0, y0, x1, y1 = round(0.63 * w), round(0.10 * h), round(0.95 * w), round(0.42 * h)
        inside = np.zeros((h, w), dtype=bool)
        inside[y0 + 8 : y1 - 8, x0 + 8 : x1 - 8] = True
        outside = np.ones((h, w), dtype=bool)
        outside[max(0, y0 - 4) : y1 + 4, max(0, x0 - 4) : x1 + 4] = False
        outside[445:, :] = False
        measurements["pixel_metrics_960x540_frame60"] = {
            "v2_inside_mean_abs_diff_vs_v1_only": round(mad(f60, b60, inside), 3),
            "outside_mean_abs_diff_vs_v1_only": round(mad(f60, b60, outside), 4),
            "v1_motion_outside_frames30_to60_mad": round(mad(f60, f30, outside), 3),
            "v2_motion_inside_frames30_to60_mad": round(mad(f60, f30, inside), 3),
            "rgba_alpha_unique_values": [int(v) for v in np.unique(f60[..., 3])],
        }
        # Single-video path is the same MLT producer/tractor renderer, one track.
        b0 = arr(base.render(0))
        measurements["single_video"] = {
            "overlay_is_none": base.info.overlay is None,
            "shape": list(b0.shape),
            "motion_frame0_to_frame60_mad": round(mad(b60, b0), 3),
            "alpha_unique_values": [int(v) for v in np.unique(b0[..., 3])],
        }
        opacity_sweep = {}
        for opacity in (1.0, 0.86, 0.4, 0.0):
            full.update_overlay(OverlaySettings(opacity=opacity))
            opacity_sweep[str(opacity)] = round(mad(arr(full.render(60)), b60, inside), 3)
        measurements["opacity_sweep_inside_mad_vs_v1_only"] = opacity_sweep
        moved = OverlaySettings(x=0.12, y=0.56, width=0.26, height=0.26, opacity=0.8)
        full.update_overlay(moved)
        moved_frame = arr(full.render(60))
        new_inside = np.zeros((h, w), dtype=bool)
        new_inside[round(0.56 * h) + 8 : round(0.82 * h) - 8, round(0.12 * w) + 8 : round(0.38 * w) - 8] = True
        old_abs = np.abs(moved_frame[..., :3].astype(np.int16) - b60[..., :3].astype(np.int16))
        measurements["geometry"] = {
            "new_inside_mad_vs_v1_only": round(mad(moved_frame, b60, new_inside), 3),
            "old_pip_zone_mean_abs_diff_vs_v1_only": round(float(old_abs[inside].mean()), 4),
            "old_pip_zone_max_abs_diff_vs_v1_only": int(old_abs[inside].max()),
            "old_zone_restored_to_v1": bool(float(old_abs[inside].mean()) < 0.2 and int(old_abs[inside].max()) <= 4),
        }

        # Reset to the default look and stress the seek path.
        full.update_overlay(OverlaySettings())
        rng = random.Random(20261221)
        targets = [0, 239, 120, 7, 200, 45, 45, 0, 180, 239, 89, 30]
        targets += [rng.randrange(240) for _ in range(150)]
        first77 = arr(full.render(77))[..., :3].copy()
        seek_start = time.perf_counter()
        valid = 0
        for target in targets:
            packet = full.render(target)
            pixels = arr(packet)
            if packet.position == target and len(packet.rgba) == 960 * 540 * 4 and int(pixels[32, 32, 3]) == 255:
                valid += 1
        seek_elapsed = time.perf_counter() - seek_start
        deterministic = bool(np.array_equal(arr(full.render(77))[..., :3], first77))
        measurements["repeat_seek"] = {
            "requests": len(targets),
            "valid_frames": valid,
            "elapsed_seconds": round(seek_elapsed, 3),
            "mean_ms_per_seek_render": round(seek_elapsed * 1000 / len(targets), 2),
            "frame77_repeat_is_byte_deterministic": deterministic,
            "clamp_above_end": full.render(99999).position,
            "clamp_below_zero": full.render(-5).position,
        }
    finally:
        full.close()
        base.close()

    # ---- real GUI path: ready -> play -> live PIP edits -> export ---------
    window = MainWindow(project)
    gui_engine = window.engine
    window.show()
    if not qt_wait(app, lambda: window.loaded and window.last_packet is not None and window.state == PlaybackState.PAUSED, 25.0):
        raise RuntimeError(f"GUI did not become ready: {window.last_error}")
    try:
        window.grab().save(str(evidence_dir / "ui_ready.png"), "PNG")
        initial_bytes = window.last_packet.rgba
        window.btn_play.click()
        start_pos = window.last_packet.position
        t0 = time.perf_counter()
        observed: list[int] = []
        deadline = t0 + 6.0
        while time.perf_counter() < deadline:
            app.processEvents()
            if window.last_packet is not None:
                pos = window.last_packet.position
                if not observed or observed[-1] != pos:
                    observed.append(pos)
                if pos >= start_pos + 18 and window.state == PlaybackState.PLAYING:
                    break
            time.sleep(0.003)
        play_elapsed = time.perf_counter() - t0
        playing_snapshot = window.last_packet
        playing_state = window.state.value
        window.grab().save(str(evidence_dir / "ui_playing.png"), "PNG")
        window.btn_pause.click()
        paused_ok = qt_wait(app, lambda: window.state == PlaybackState.PAUSED, 3.0)
        paused_at = window.last_packet.position
        measurements["gui_playback"] = {
            "state_while_playing": playing_state,
            "observed_unique_positions": len(observed),
            "start_position": start_pos,
            "end_position": playing_snapshot.position,
            "wall_seconds_to_capture": round(play_elapsed, 3),
            "observed_preview_fps_approx": round((playing_snapshot.position - start_pos) / play_elapsed, 2),
            "frame_changed_from_initial": bool(playing_snapshot.rgba != initial_bytes),
            "time_text_while_playing": window.time_label.text(),
            "pause_acknowledged": paused_ok,
            "paused_at": paused_at,
        }

        # Adjust all five PIP controls through actual QSliders.
        slider_evidence = {}
        for key, value in (("x", 12), ("y", 56), ("width", 26), ("height", 26), ("opacity", 55)):
            before = window.last_packet.rgba
            window._overlay_sliders[key].setValue(value)
            changed = qt_wait(app, lambda b=before: window.last_packet.rgba != b, 4.0)
            slider_evidence[key] = {"value_percent": value, "frame_updated": changed}
        window.grab().save(str(evidence_dir / "ui_overlay_adjusted.png"), "PNG")
        settings_after = window._overlay_settings
        measurements["gui_pip_edit"] = {
            "sliders": slider_evidence,
            "settings": settings_after.to_dict(),
            "frame_position_unchanged": window.last_packet.position == paused_at,
            "frame_rgba_changed": bool(window.last_packet.rgba != playing_snapshot.rgba),
        }

        # Restore the default composition via the sliders for the demo export.
        for key, value in (("width", 32), ("height", 32), ("x", 63), ("y", 10), ("opacity", 86)):
            before = window.last_packet.rgba
            window._overlay_sliders[key].setValue(value)
            qt_wait(app, lambda b=before: window.last_packet.rgba != b, 4.0)
        window.btn_stop.click()
        qt_wait(app, lambda: window.state == PlaybackState.STOPPED and window.last_packet.position == 0, 4.0)
        measurements["gui_pip_edit"]["restored_to_default"] = window._overlay_settings.to_dict()

        ticks: list[float] = []
        timer = QTimer()
        timer.setInterval(50)
        timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
        timer.start()
        export_start = time.perf_counter()
        started = window.start_export(export_path)
        slices: list[float] = []
        while window.exporting and time.perf_counter() - export_start < 45.0:
            a = time.perf_counter()
            app.processEvents()
            slices.append(time.perf_counter() - a)
            time.sleep(0.008)
        timer.stop()
        export_elapsed = time.perf_counter() - export_start
        export_ok = bool(started and not window.exporting and export_path.is_file() and "导出完成" in window.message_label.text())
        measurements["gui_export"] = {
            "started": started,
            "ok_message": export_ok,
            "path": str(export_path),
            "size_bytes": export_path.stat().st_size if export_path.exists() else 0,
            "wall_seconds": round(export_elapsed, 3),
            "event_loop_slices_observed": len(slices),
            "max_process_events_slice_ms": round(max(slices, default=0) * 1000, 2),
            "qt_timer_ticks": len(ticks),
            "max_timer_gap_ms": round(max((b - a for a, b in zip(ticks, ticks[1:])), default=0) * 1000, 2),
            "status_message": window.message_label.text(),
        }
        if export_ok:
            window.grab().save(str(evidence_dir / "ui_export_complete.png"), "PNG")
    finally:
        window.close()
        app.processEvents()
    measurements["gui_engine_worker_released"] = not gui_engine.worker_alive

    # ---- independent container/frame verification of the exported MP4 ----
    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    export_probe: dict = {}
    if ffprobe and export_path.is_file():
        raw = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-count_frames",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,width,height,r_frame_rate,nb_read_frames,pix_fmt:format=duration,size,format_name",
                "-of",
                "json",
                str(export_path),
            ],
            capture_output=True,
            check=True,
        ).stdout
        export_probe = json.loads(raw.decode("utf-8"))
        stream = export_probe["streams"][0]
        export_probe["checks"] = {
            "codec_h264": stream.get("codec_name") == "h264",
            "resolution_1280x720": (int(stream.get("width", 0)), int(stream.get("height", 0))) == (1280, 720),
            "fps_30": stream.get("r_frame_rate") == "30/1",
            "frame_count_240": int(stream.get("nb_read_frames", 0)) == 240,
            "pixel_format_yuv420p": stream.get("pix_fmt") == "yuv420p",
            "duration_8s": abs(float(export_probe["format"]["duration"]) - 8.0) <= 0.02,
        }
        if ffmpeg:
            subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-ss", "2.0", "-i", str(export_path), "-frames:v", "1", str(evidence_dir / "export_frame_at_2s.png")],
                check=True,
            )
    measurements["export_probe"] = export_probe

    m = measurements
    gates = [
        {
            "id": 1,
            "key": "windows_mlt_load",
            "title": "Windows 成功加载 MLT",
            "passed": bool(version_lock["passed"]),
            "evidence": {"runtime_version": environment.get("runtime_version"), "melt_cli": environment.get("melt_cli_version_output"), "required_services": environment.get("required_services"), "runtime_package_version": environment.get("runtime_package_version")},
        },
        {
            "id": 2,
            "key": "python_mlt7",
            "title": "Python 成功调用 mlt7",
            "passed": bool(environment.get("ok") and Path(m["composition_info"]["primary"]["path"]).is_file() and m["composition_info"]["runtime_version"] == "7.42.0" and m["composition_info"]["binding_version"] == "7.42.0"),
            "evidence": {"binding_path": environment.get("binding_path"), "binding_header_version": environment.get("binding_header_version"), "runtime_version": environment.get("runtime_version"), "media_info": m["composition_info"]["primary"], "declared_mlt_version": environment.get("declared_mlt_version")},
        },
        {
            "id": 3,
            "key": "single_video_preview",
            "title": "单视频预览正常",
            "passed": bool(m["single_video"]["overlay_is_none"] and m["single_video"]["shape"] == [540, 960, 4] and m["single_video"]["motion_frame0_to_frame60_mad"] > 2.0 and m["single_video"]["alpha_unique_values"] == [255]),
            "evidence": m["single_video"],
        },
        {
            "id": 4,
            "key": "dual_video_sync",
            "title": "双视频同步播放",
            "passed": bool(m["pixel_metrics_960x540_frame60"]["v1_motion_outside_frames30_to60_mad"] > 2.0 and m["pixel_metrics_960x540_frame60"]["v2_motion_inside_frames30_to60_mad"] > 20.0 and m["gui_playback"]["state_while_playing"] == "playing" and m["gui_playback"]["observed_unique_positions"] >= 12 and m["gui_playback"]["pause_acknowledged"]),
            "evidence": {"pixel_motion": m["pixel_metrics_960x540_frame60"], "gui_playback": m["gui_playback"]},
        },
        {
            "id": 5,
            "key": "pip_live_composite",
            "title": "画中画实时合成",
            "passed": bool(m["pixel_metrics_960x540_frame60"]["v2_inside_mean_abs_diff_vs_v1_only"] > 55.0 and m["pixel_metrics_960x540_frame60"]["outside_mean_abs_diff_vs_v1_only"] < 0.2 and m["opacity_sweep_inside_mad_vs_v1_only"]["1.0"] > m["opacity_sweep_inside_mad_vs_v1_only"]["0.86"] > m["opacity_sweep_inside_mad_vs_v1_only"]["0.4"] > m["opacity_sweep_inside_mad_vs_v1_only"]["0.0"] and m["geometry"]["old_zone_restored_to_v1"] and all(item["frame_updated"] for item in m["gui_pip_edit"]["sliders"].values())),
            "evidence": {"pixel": m["pixel_metrics_960x540_frame60"], "opacity_sweep": m["opacity_sweep_inside_mad_vs_v1_only"], "geometry": m["geometry"], "gui_pip_edit": m["gui_pip_edit"]},
        },
        {
            "id": 6,
            "key": "repeat_seek_stable",
            "title": "反复 Seek 稳定",
            "passed": bool(m["repeat_seek"]["valid_frames"] == m["repeat_seek"]["requests"] and m["repeat_seek"]["frame77_repeat_is_byte_deterministic"] and m["repeat_seek"]["clamp_above_end"] == 239 and m["repeat_seek"]["clamp_below_zero"] == 0),
            "evidence": m["repeat_seek"],
        },
        {
            "id": 7,
            "key": "composite_export",
            "title": "合成视频导出成功",
            "passed": bool(m["gui_export"]["ok_message"] and export_probe.get("checks") and all(export_probe["checks"].values()) and m["gui_export"]["event_loop_slices_observed"] > 20 and m["gui_export"]["qt_timer_ticks"] >= 3),
            "evidence": {"gui_export": m["gui_export"], "export_probe": export_probe},
        },
    ]
    report["acceptance"] = gates
    report["passed_gates"] = sum(1 for gate in gates if gate["passed"])
    report["total_gates"] = len(gates)
    report["overall_pass"] = all(gate["passed"] for gate in gates)

    def portable(value):
        """Avoid baking this machine's user profile path into public evidence."""

        if isinstance(value, str):
            return value.replace(str(ROOT), "<repo>").replace(str(ROOT).replace("\\", "/"), "<repo>")
        if isinstance(value, list):
            return [portable(item) for item in value]
        if isinstance(value, dict):
            return {key: portable(item) for key, item in value.items()}
        return value

    public_report = portable(report)
    public_environment = portable(environment)
    report_path = evidence_dir / "phase0_report.json"
    report_path.write_text(json.dumps(public_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    environment_path = evidence_dir / "phase0_environment.json"
    environment_path.write_text(json.dumps(public_environment, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"Phase 0.1 version lock: binding {version_lock['binding_header_version']} / "
        f"runtime {version_lock['runtime_version']} / manifest {version_lock['manifest_version']} / "
        f"{version_lock['melt_cli_version']} / package {version_lock['runtime_package_version']} / "
        f"{version_lock['hashed_artifacts_verified']} hashes => "
        f"{'PASS' if version_lock['passed'] else 'FAIL'}"
    )
    print(f"Phase 0 evidence: {report['passed_gates']}/{report['total_gates']} gates passed")
    for gate in gates:
        print(f"  [{'PASS' if gate['passed'] else 'FAIL'}] {gate['id']}. {gate['title']}")
    print(f"Report : {report_path}")
    print(f"Export : {export_path} ({export_path.stat().st_size if export_path.exists() else 0} bytes)")
    print(f"Qt     : {report['qt_platform']}")
    return 0 if report["overall_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
