#!/usr/bin/env python3
"""G5.2.3 QtWebEngine runtime smoke (not a UI/Timeline integration test).

Starts a real QWebEnginePage with the normal sandbox configuration (no
QTWEBENGINE_DISABLE_SANDBOX / --no-sandbox in this harness), loads a local
HTML file, executes JavaScript, and records the real Chromium child processes
and their loaded native modules from the standalone Host runtime.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def query_engine_processes() -> list[dict]:
    power_shell = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    script = (
        "$ErrorActionPreference='Stop'; $out=@(); "
        "$ps=@(Get-CimInstance Win32_Process -Filter \"Name='QtWebEngineProcess.exe'\"); "
        "foreach($p in $ps){ $m=@(); $menum=$true; $merr=$null; try { $m=@((Get-Process -Id $p.ProcessId -ErrorAction Stop).Modules | ForEach-Object { $_.FileName }) } catch { $menum=$false; $merr=$_.Exception.Message }; "
        "$out += [pscustomobject]@{ProcessId=[int]$p.ProcessId; ParentProcessId=[int]$p.ParentProcessId; ExecutablePath=$p.ExecutablePath; CommandLine=$p.CommandLine; Modules=$m; ModulesEnumerated=$menum; ModulesError=$merr} }; "
        "@($out) | ConvertTo-Json -Depth 5"
    )
    done = subprocess.run(
        [power_shell, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=40, check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(f"QtWebEngineProcess enumeration failed rc={done.returncode}: {done.stderr[-500:]}")
    text = done.stdout.strip()
    if not text:
        return []
    value = json.loads(text)
    return value if isinstance(value, list) else [value]


def pump(app, milliseconds: int) -> None:
    from PySide6.QtCore import QEventLoop, QTimer
    loop = QEventLoop()
    QTimer.singleShot(milliseconds, loop.quit)
    loop.exec()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", required=True)
    parser.add_argument("--user-data-root", required=True)
    args = parser.parse_args()
    install = Path(sys.executable).resolve().parents[1]
    data = Path(args.user_data_root).resolve()
    data.mkdir(parents=True, exist_ok=True)
    profile_dir = data / "webengine_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (data / "LocalAppData").mkdir(parents=True, exist_ok=True)
    (data / "RoamingAppData").mkdir(parents=True, exist_ok=True)
    # Set these BEFORE importing PySide6/QtWebEngine. This is a normal
    # --user-data-dir (not --no-sandbox); QtWebEngine otherwise defaults to a
    # profile under the runner's LOCALAPPDATA.
    existing_flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "").strip()
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (
        f"--user-data-dir={profile_dir}" + (f" {existing_flags}" if existing_flags else ""))
    os.environ["LOCALAPPDATA"] = str(data / "LocalAppData")
    os.environ["APPDATA"] = str(data / "RoamingAppData")
    result: dict = {
        "schema": "mediastudio.g52.3.webengine-runtime-smoke.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "install_root": str(install),
        "sandbox_env": {
            "QTWEBENGINE_DISABLE_SANDBOX": os.environ.get("QTWEBENGINE_DISABLE_SANDBOX"),
            "QTWEBENGINE_CHROMIUM_FLAGS": os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS"),
            "QTWEBENGINE_SANDBOX": os.environ.get("QTWEBENGINE_SANDBOX"),
        },
        "checks": {}, "failure": None, "all_checks_ok": False,
    }
    page = None
    app = None
    try:
        from PySide6.QtCore import QEventLoop, QTimer, QUrl
        from PySide6.QtWidgets import QApplication
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile

        app = QApplication.instance() or QApplication(["g52.3-webengine-smoke"])
        result["qapplication_class"] = type(app).__name__
        result["qt_qpa_platform"] = os.environ.get("QT_QPA_PLATFORM")
        result["qtwebengineprocess_path"] = str(install / "python" / "Lib" / "site-packages" / "PySide6" / "QtWebEngineProcess.exe")

        result["user_data_root"] = str(data)
        result["profile_dir"] = str(profile_dir)
        html = data / "g52_3_smoke.html"
        html.write_text(
            "<!doctype html><html><head><meta charset='utf-8'><title>G52.3 WebEngine</title></head>"
            "<body><div id='out'>before-js</div>"
            "<script>document.getElementById('out').textContent='js-answered-42'; window.g52Value=6*7;</script>"
            "</body></html>",
            encoding="utf-8",
        )
        result["html_file"] = str(html)
        result["html_sha256"] = sha256(html)

        page = QWebEnginePage(QWebEngineProfile.defaultProfile(), app)
        load_state = {"finished": False, "ok": None, "events": []}

        def on_load_finished(ok: bool) -> None:
            load_state["finished"] = True
            load_state["ok"] = bool(ok)
            load_state["events"].append("loadFinished")

        page.loadFinished.connect(on_load_finished)
        page.load(QUrl.fromLocalFile(str(html)))
        wait = QEventLoop()
        page.loadFinished.connect(wait.quit)
        QTimer.singleShot(30000, wait.quit)
        wait.exec()
        result["load_finished"] = load_state["finished"]
        result["load_ok"] = load_state["ok"]
        if not load_state["finished"] or not load_state["ok"]:
            raise RuntimeError(f"local HTML did not load: {load_state}")

        js_result: dict = {"called": False, "value": None}
        js_loop = QEventLoop()

        def on_js(value) -> None:
            js_result["called"] = True
            js_result["value"] = value
            js_loop.quit()

        page.runJavaScript(
            "JSON.stringify({text:document.getElementById('out').textContent,answer:window.g52Value,title:document.title})",
            on_js,
        )
        QTimer.singleShot(15000, js_loop.quit)
        js_loop.exec()
        result["javascript"] = js_result
        if not js_result["called"] or not js_result["value"]:
            raise RuntimeError(f"JavaScript execution did not return: {js_result}")
        js_value = json.loads(js_result["value"])
        result["javascript_value"] = js_value

        html_result: dict = {"called": False, "html": ""}
        html_loop = QEventLoop()

        def on_html(value: str) -> None:
            html_result["called"] = True
            html_result["html"] = value or ""
            html_loop.quit()

        page.toHtml(on_html)
        QTimer.singleShot(15000, html_loop.quit)
        html_loop.exec()
        result["tohtml_called"] = html_result["called"]
        result["tohtml_has_js_text"] = "js-answered-42" in html_result["html"]
        result["tohtml_length"] = len(html_result["html"])

        pump(app, 800)
        processes = query_engine_processes()
        result["qtwebengine_processes"] = processes
        module_paths = sorted({m for p in processes for m in (p.get("Modules") or []) if m})
        result["native_module_count"] = len(module_paths)
        result["native_modules"] = module_paths
        result["module_enumeration_failures"] = [
            {"pid": p.get("ProcessId"), "error": p.get("ModulesError") or "empty module list"}
            for p in processes
            if p.get("ModulesEnumerated") is not True or not (p.get("Modules") or [])
        ]
        result["module_enumeration_succeeded_for_all_processes"] = bool(processes) and not result["module_enumeration_failures"]
        windows_root = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
        result["module_path_classes"] = {
            "install_root": sorted(m for m in module_paths if Path(m).resolve().is_relative_to(install)),
            "windows_directory": sorted(m for m in module_paths if Path(m).resolve().is_relative_to(windows_root)),
            "other": sorted(m for m in module_paths if not Path(m).resolve().is_relative_to(install) and not Path(m).resolve().is_relative_to(windows_root)),
        }
        result["outside_root_or_windows_modules"] = [
            m for m in module_paths
            if not (Path(m).resolve().is_relative_to(install) or Path(m).resolve().is_relative_to(windows_root))
        ]
        result["process_paths_under_install"] = bool(processes) and all(
            p.get("ExecutablePath") and Path(p["ExecutablePath"]).resolve().is_relative_to(install) for p in processes)
        command_lines = [str(p.get("CommandLine") or "") for p in processes]
        result["command_lines"] = command_lines
        result["any_no_sandbox_flag"] = any("--no-sandbox" in c.lower() for c in command_lines)
        result["any_disable_web_security_flag"] = any("--disable-web-security" in c.lower() for c in command_lines)

        resource_names = (
            "PySide6/QtWebEngineProcess.exe",
            "PySide6/resources/icudtl.dat",
            "PySide6/resources/qtwebengine_resources.pak",
            "PySide6/resources/v8_context_snapshot.bin",
            "PySide6/translations/qtwebengine_locales/en-US.pak",
        )
        result["resources"] = []
        for relative in resource_names:
            path = install / "python" / "Lib" / "site-packages" / relative
            result["resources"].append({
                "relative": relative, "exists": path.is_file(),
                "size": path.stat().st_size if path.is_file() else None,
                "sha256": sha256(path) if path.is_file() else None,
            })
        result["all_resources_present_under_install"] = all(r["exists"] for r in result["resources"])

        checks = result["checks"]
        checks["ran_real_qtwebengine_page"] = bool(processes)
        checks["load_finished_ok"] = load_state["finished"] is True and load_state["ok"] is True
        checks["javascript_executed_expected_values"] = js_value == {
            "text": "js-answered-42", "answer": 42, "title": "G52.3 WebEngine",
        }
        checks["tohtml_contains_javascript_result"] = result["tohtml_called"] is True and result["tohtml_has_js_text"] is True
        checks["qtwebengineprocess_under_install"] = result["process_paths_under_install"]
        checks["module_enumeration_succeeded_for_all_processes"] = result["module_enumeration_succeeded_for_all_processes"]
        checks["loaded_modules_only_install_or_windows"] = (
            result["module_enumeration_succeeded_for_all_processes"]
            and result["native_module_count"] > 0
            and not result["outside_root_or_windows_modules"]
        )
        checks["no_no_sandbox_flag_observed"] = result["any_no_sandbox_flag"] is False
        checks["no_disable_web_security_flag_observed"] = result["any_disable_web_security_flag"] is False
        checks["no_sandbox_disable_env"] = not any(
            result["sandbox_env"].get(key) for key in ("QTWEBENGINE_DISABLE_SANDBOX", "QTWEBENGINE_SANDBOX"))
        checks["all_resources_present_under_install"] = result["all_resources_present_under_install"]
        result["all_checks_ok"] = all(value is True for value in checks.values())
    except BaseException as exc:
        result["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-8000:]}
    finally:
        try:
            if page is not None:
                page.deleteLater()
            if app is not None:
                pump(app, 100)
        except BaseException:
            pass
    result["ended_utc"] = datetime.now(timezone.utc).isoformat()
    Path(args.result).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if result.get("all_checks_ok") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        traceback.print_exc()
        raise SystemExit(2)
