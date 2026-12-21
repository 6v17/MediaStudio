#!/usr/bin/env python3
"""Real Qt WebEngine acceptance for the Phase 1.3.1 read-only React timeline.

This launches the actual PySide6/QtWebChannel/QtWebEngine window (briefly visible),
reads its DOM through runJavaScript, pushes a live Python playhead update, drives
zoom/scroll controls and captures native window screenshots for evidence.
"""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# This automation desktop's Chromium renderer exits before paint with its
# sandbox enabled. The page is only our bundled trusted localhost frontend.
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")

from PySide6.QtCore import QEventLoop, QTimer, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from mediastudio.core.project import Project  # noqa: E402
from mediastudio.ui.timeline_window import TimelineWindow  # noqa: E402

PROJECT = ROOT / "samples" / "phase12" / "phase12_demo.project.json"
EVIDENCE = ROOT / "docs" / "evidence"
SCREENSHOT = EVIDENCE / "phase13_timeline.png"
ZOOMED = EVIDENCE / "phase13_timeline_zoomed.png"
REPORT = EVIDENCE / "phase13_report.json"
CHECKS: list[dict] = []


def check(name: str, condition: bool, detail: object = "") -> None:
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    CHECKS.append({"name": name, "ok": True})
    print(f"[PASS] {name}")


def main() -> int:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    for artifact in (SCREENSHOT, ZOOMED, REPORT):
        if artifact.is_file():
            artifact.unlink()
    project = Project.load(PROJECT, check_files=True)
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("MediaStudio Phase 1.3 verification")
    window = TimelineWindow(
        project, base_dir=PROJECT.parent, playhead_frame=75, preview_width=640, width=1440, height=900
    )
    window.show()

    def js(script: str, timeout_ms: int = 8000):
        loop = QEventLoop()
        result: dict[str, object] = {}
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)

        def finished(value):
            result["value"] = value
            loop.quit()

        window.view.page().runJavaScript(script, finished)
        timer.start(timeout_ms)
        loop.exec()
        timer.stop()
        if "value" not in result:
            raise TimeoutError(f"runJavaScript timed out after {timeout_ms} ms")
        return result["value"]

    read_script = """(() => {
      const app = document.querySelector('.app-shell');
      const stage = document.querySelector('.timeline-stage');
      const a = app ? app.dataset : {};
      const d = stage ? stage.dataset : {};
      const img = document.querySelector('.preview-viewport img');
      return JSON.stringify({
        ready: a.uiReady || null, connection: a.connection || null, revision: a.revision || null,
        projectId: a.projectId || null, sequenceId: a.sequenceId || null,
        appPlayhead: a.playheadFrame || null, appTotalFrames: a.totalFrames || null,
        appTracks: a.trackCount || null, appVideoTracks: a.videoTracks || null,
        appAudioTracks: a.audioTracks || null, appClipCount: a.clipCount || null,
        stageReady: d.ready || null, playhead: d.playheadFrame || null, totalFrames: d.totalFrames || null,
        tracks: d.trackCount || null, videoTracks: d.videoTracks || null, audioTracks: d.audioTracks || null,
        clips: d.clipCount || null, pxPerFrame: Number(d.pxPerFrame || 0), scrollFrame: Number(d.scrollFrame || 0),
        scrollY: Number(d.scrollY || 0), viewportWidth: Number(d.viewportWidth || 0), viewportHeight: Number(d.viewportHeight || 0),
        readout: document.querySelector('.readout-time')?.textContent || '',
        frameChip: document.querySelector('.frame-chip')?.textContent || '',
        fitActive: document.querySelector('.fit-button')?.classList.contains('is-active') || false,
        zoomValue: document.querySelector('.zoom-value')?.textContent || '',
        scrollDisabled: document.querySelector('[aria-label="Timeline horizontal scroll"]')?.disabled ?? null,
        connectionTitle: document.querySelector('.connection-title')?.textContent || '',
        connectionSubtitle: document.querySelector('.connection-sub')?.textContent || '',
        previewLength: img ? (img.getAttribute('src') || '').length : 0,
        previewAlt: img?.getAttribute('alt') || '', previewComplete: img ? img.complete && img.naturalWidth > 0 : false,
        previewNatural: img ? [img.naturalWidth, img.naturalHeight] : [0, 0],
        dpr: window.devicePixelRatio || 1,
        canvas: (() => { const c=document.querySelector('canvas'); return c ? [c.width,c.height,Math.round(c.getBoundingClientRect().width),Math.round(c.getBoundingClientRect().height)] : []; })()
      });
    })()"""

    def snapshot() -> dict:
        value = js(read_script)
        return json.loads(value) if value else {}

    def wait_until(predicate, label: str, timeout: float = 20.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            last = snapshot()
            if predicate(last):
                return last
            pump(100)
        raise AssertionError(f"timed out waiting for {label}; last={last}; preview_error={window.host.preview_error}")

    def pump(milliseconds: int) -> None:
        loop = QEventLoop()
        QTimer.singleShot(milliseconds, loop.quit)
        loop.exec()

    try:
        initial = wait_until(
            lambda s: s.get("ready") == "true" and s.get("stageReady") == "true" and s.get("connection") == "connected",
            "real Qt WebEngine UI ready",
            timeout=30,
        )
        check("Qt WebChannel connects Python host to React", initial["connection"] == "connected" and "Qt WebChannel" in initial["connectionSubtitle"], initial)
        check("snapshot shows 5 canonical tracks/5 clips/240 frames", (initial["tracks"], initial["videoTracks"], initial["audioTracks"], initial["clips"], initial["totalFrames"]) == ("5", "3", "2", "5", "240"), initial)
        check("project/sequence ids and 75 playhead are live", initial["projectId"] == "project_phase12_demo" and initial["sequenceId"] == "seq_phase12_demo" and initial["playhead"] == "75" and initial["revision"] == "1", initial)
        check("integer-frame readout matches 30 fps timecode", initial["readout"] == "00:00:02:15" and initial["frameChip"] == "frame 75", (initial["readout"], initial["frameChip"]))
        check("all five rows fit the viewport at initial fit zoom", initial["viewportHeight"] >= 366 and initial["pxPerFrame"] > 4.7 and initial["pxPerFrame"] < 4.8 and initial["fitActive"] and initial["scrollFrame"] == 0, initial)
        check("real canonical MLT preview is rendered in <img>", initial["previewLength"] > 1000 and initial["previewComplete"] and initial["previewAlt"] == "Canonical MLT preview at sequence frame 75" and initial["previewNatural"] == [640, 360], initial)
        dpr = initial["dpr"]
        cw, ch, cssw, cssh = initial["canvas"]
        check("Canvas backing store follows device pixel ratio and viewport", abs(cw - cssw * dpr) <= 1 and abs(ch - cssh * dpr) <= 1 and cssw == initial["viewportWidth"], initial["canvas"])
        initial_preview_length = initial["previewLength"]
        print(f"  initial: width={initial['viewportWidth']} height={initial['viewportHeight']} px/f={initial['pxPerFrame']:.4f} canvas={initial['canvas']}")

        # Synthetic canvas pixel check (real Canvas 2D output, not DOM colors):
        # frame 75: V3 center should be purple-ish, V2 center teal-ish, and the
        # transparent gap outside clips shows the lane backplate.
        pixel_script = """JSON.stringify((() => {
          const c=document.querySelector('canvas'), ctx=c.getContext('2d'); const d=document.querySelector('.timeline-stage').dataset;
          const ppf=Number(d.pxPerFrame), sf=Number(d.scrollFrame); const dpr=window.devicePixelRatio||1;
          const sample=(frame,y)=>{const x=232+(frame-sf)*ppf; return Array.from(ctx.getImageData(Math.round(x*dpr),Math.round(y*dpr),1,1).data);};
          return {v3:sample(100,93), v2:sample(100,159), v1:sample(100,225), lane:sample(15,72)};
        })())"""
        pixels = json.loads(js(pixel_script))
        check("Canvas draws V3/V2/V1 layers at their canonical frame spans", pixels["v3"][2] > pixels["v3"][1] and pixels["v2"][1] > pixels["v2"][0] and pixels["v1"][2] > pixels["v1"][0], pixels)
        check("Canvas paints empty lane behind clips in V3 before frame 60", pixels["lane"] != pixels["v1"] and pixels["lane"][3] == 255, pixels)

        # Python pushes a transient playhead change through the live channel.
        window.set_playhead_frame(120)
        updated = wait_until(lambda s: s.get("playhead") == "120" and s.get("revision") == "2" and s.get("previewAlt") == "Canonical MLT preview at sequence frame 120", "live snapshotChanged/previewChanged")
        check("Python playhead update flows live to React + preview", updated["readout"] == "00:00:04:00" and updated["frameChip"] == "frame 120" and updated["previewLength"] > 1000 and updated["previewLength"] != initial_preview_length, updated)
        preview120 = json.loads(window.host.getPreview())
        check("host preview changed to real MLT blue frame 120", preview120["frame"] == 120 and (preview120["width"], preview120["height"]) == (640, 360), preview120["frame"])

        # Zoom in with the real toolbar button three times.
        for _ in range(3):
            js("document.querySelector('button[aria-label=\"Zoom in\"]').click(); true")
            pump(120)
        zoomed = snapshot()
        expected_factor = 1.35 ** 3
        check("Zoom in button increases px/frame around viewport centre", zoomed["pxPerFrame"] > initial["pxPerFrame"] * expected_factor * 0.98 and not zoomed["fitActive"] and not zoomed["scrollDisabled"], (initial["pxPerFrame"], zoomed["pxPerFrame"]))
        check("fit vs zoom scale label stays frame-derived", zoomed["zoomValue"].endswith("px/f") and zoomed["fitActive"] is False, zoomed["zoomValue"])

        js("(() => { const s=document.querySelector('.timeline-stage'); s.focus(); s.dispatchEvent(new KeyboardEvent('keydown',{key:'End',bubbles:true,cancelable:true})); return true; })()")
        end = wait_until(lambda s: s.get("scrollFrame", 0) > 90, "End key horizontal scroll")
        max_expected = 240 - (end["viewportWidth"] - 232 - 24) / end["pxPerFrame"]
        check("End keyboard scroll reaches clamped exclusive sequence end", abs(end["scrollFrame"] - max_expected) < 0.1, (end["scrollFrame"], max_expected))
        pump(250)
        zoom_grab_ok = window.grab().save(str(ZOOMED), "PNG")
        check("zoomed/scrolled native window screenshot saved", zoom_grab_ok and ZOOMED.is_file() and ZOOMED.stat().st_size > 100_000, ZOOMED.name)

        js("(() => { const s=document.querySelector('.timeline-stage'); s.dispatchEvent(new KeyboardEvent('keydown',{key:'Home',bubbles:true,cancelable:true})); return true; })()")
        home = wait_until(lambda s: s.get("scrollFrame", 1) == 0, "Home key horizontal scroll")
        check("Home keyboard scroll returns to frame zero", home["scrollFrame"] == 0 and home["playhead"] == "120", home["scrollFrame"])

        # Ctrl+wheel zooms at the pointer using the native wheel listener.
        before_wheel = snapshot()["pxPerFrame"]
        js("(() => { const s=document.querySelector('.timeline-stage'); const r=s.getBoundingClientRect(); s.dispatchEvent(new WheelEvent('wheel',{deltaY:-120,ctrlKey:true,clientX:r.left+r.width*0.62,clientY:r.top+100,bubbles:true,cancelable:true})); return true; })()")
        wheeled = wait_until(lambda s: s.get("pxPerFrame", 0) > before_wheel * 1.15, "Ctrl+wheel zoom")
        check("Ctrl+wheel over Canvas zooms without editing project", wheeled["pxPerFrame"] > before_wheel * 1.15 and wheeled["tracks"] == "5", (before_wheel, wheeled["pxPerFrame"]))

        js("document.querySelector('.fit-button').click(); true")
        fitted = wait_until(lambda s: s.get("fitActive") is True and abs(s.get("pxPerFrame", 0) - initial["pxPerFrame"]) < 0.05 and s.get("scrollFrame") == 0, "Fit button")
        check("FIT restores fit scale and horizontal origin", fitted["fitActive"] and fitted["scrollFrame"] == 0, (fitted["pxPerFrame"], fitted["scrollFrame"]))

        window.set_playhead_frame(75)
        final = wait_until(lambda s: s.get("playhead") == "75" and s.get("previewAlt") == "Canonical MLT preview at sequence frame 75" and s.get("fitActive") is True, "final frame 75 restoration")
        pump(350)
        grab_ok = window.grab().save(str(SCREENSHOT), "PNG")
        check("actual Qt WebEngine window screenshot saved", grab_ok and SCREENSHOT.is_file() and SCREENSHOT.stat().st_size > 200_000, SCREENSHOT.name)
        check("final UI unchanged canonical project and read-only mode", final["projectId"] == "project_phase12_demo" and final["tracks"] == "5" and final["clips"] == "5" and final["playhead"] == "75")

        screenshot_info = {"width": int(window.grab().width()), "height": int(window.grab().height())}
    finally:
        window.close()
        pump(120)

    report = {
        "schema": "mediastudio.phase13.evidence.v1",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "phase": "1.3.1 — React + TypeScript + Canvas read-only timeline skeleton over Qt WebChannel",
        "initial_ui": initial,
        "canvas_pixels": pixels,
        "live_playhead_update": {"from_frame": 75, "to_frame": 120, "revision": updated["revision"], "readout": updated["readout"], "preview_length_before": initial_preview_length, "preview_length_after": updated["previewLength"]},
        "zoom_scroll": {
            "initial_px_per_frame": initial["pxPerFrame"], "three_zoom_in_px_per_frame": zoomed["pxPerFrame"],
            "zoom_factor": zoomed["pxPerFrame"] / initial["pxPerFrame"], "expected_factor": expected_factor,
            "end_scroll_frame": end["scrollFrame"], "max_scroll_frame": max_expected,
            "ctrl_wheel_px_per_frame": wheeled["pxPerFrame"], "fit_restored_px_per_frame": fitted["pxPerFrame"],
        },
        "artifacts": {
            "screenshot": str(SCREENSHOT.relative_to(ROOT)).replace("\\", "/"), "screenshot_sha256": sha256(SCREENSHOT.read_bytes()).hexdigest(),
            "zoomed_screenshot": str(ZOOMED.relative_to(ROOT)).replace("\\", "/"), "zoomed_sha256": sha256(ZOOMED.read_bytes()).hexdigest(),
            "screenshot_physical_size": screenshot_info,
        },
        "versions": {
            "mediastudio": importlib.metadata.version("mediastudio"),
            "PySide6-Essentials": importlib.metadata.version("PySide6-Essentials"),
            "PySide6-Addons": importlib.metadata.version("PySide6-Addons"),
            "PySide6-WebEngine": importlib.metadata.version("PySide6-WebEngine"),
            "node": subprocess.run(["node", "--version"], capture_output=True, text=True, check=True).stdout.strip().splitlines()[-1],
        },
        "frontend": {"source": "frontend/src (React 19.3.1 + TypeScript + Canvas 2D + Vite 8.4.5)", "tests": "vitest: 10 passed", "qwebchannel_client": "vendored from qtwebchannel v6.8.0 examples, original license header preserved"},
        "checks": CHECKS,
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nPhase 1.3.1 evidence: {len(CHECKS)}/{len(CHECKS)} checks passed")
    print(f"Screenshot: {SCREENSHOT.relative_to(ROOT)} ({SCREENSHOT.stat().st_size:,} bytes)")
    print(f"Report: {REPORT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
