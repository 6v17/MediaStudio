"""Hardware encoder probing: child processes try each encoder so crashes stay contained."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from mediastudio.core.export_settings import ExportSettings, ExportSettingsError
from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.engines.mlt.hw_encode import HW_ENCODERS, hardware_encoder_requested, probe_hardware_encoders


def test_probe_returns_only_candidates_that_encoded(tmp_path: Path) -> None:
    candidates = ("h264_nvenc", "h264_qsv", "h264_amf", "not_a_codec_xyz")
    working = probe_hardware_encoders(candidates=candidates, cache=False)
    assert working <= set(candidates)
    assert "not_a_codec_xyz" not in working
    # A missing encoder either errors or takes the child down; the parent is untouched.
    bogus = probe_hardware_encoders(candidates=("not_a_codec_xyz",), cache=False)
    assert bogus == frozenset()


def test_encode_probe_child_process_directly(tmp_path: Path) -> None:
    out = tmp_path / "probe.mp4"
    ok = subprocess.run(
        [sys.executable, "-m", "mediastudio.encode_probe", "--encoder", "h264_nvenc", "--output", str(out)],
        capture_output=True, timeout=120,
    )
    if ok.returncode != 0:              # machine without NVENC
        pytest.skip(f"h264_nvenc is not available here: {ok.stderr.decode('utf-8', 'replace')[:200]}")
    assert out.is_file() and out.stat().st_size > 0


def test_probed_encoder_exports_and_unprobed_is_refused(phase12_project: Project, tmp_path: Path) -> None:
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required")
    working = probe_hardware_encoders(candidates=("h264_nvenc",), cache=False)
    if not working:
        pytest.skip("h264_nvenc is not available on this machine")
    settings = ExportSettings(video_codec="h264_nvenc", hw_codecs=tuple(working))
    session = MltProjectCompiler(preview_width=320).compile(phase12_project)
    out = tmp_path / "hw.mp4"
    try:
        assert session.export(out, settings) == 0
    finally:
        session.close()
    probe = subprocess.run(
        [shutil.which("ffprobe"), "-v", "error", "-show_entries", "stream=codec_name,codec_type", "-of", "json", str(out)],
        capture_output=True, check=True, text=True,
    )
    assert {s["codec_name"] for s in json.loads(probe.stdout)["streams"] if s["codec_type"] == "video"} == {"h264"}

    with pytest.raises(ExportSettingsError, match="video_codec"):
        ExportSettings(video_codec="h264_nvenc")            # not probed -> refused
    with pytest.raises(ExportSettingsError, match="defaults"):
        ExportSettings(video_codec="h264_nvenc", hw_codecs=("h264_nvenc",), crf=30)


def test_hw_codecs_thread_through_json_settings(tmp_path: Path) -> None:
    document = tmp_path / "settings.json"
    document.write_text('{"video_codec": "h264_nvenc", "height": 720}', encoding="utf-8")
    with pytest.raises(ExportSettingsError, match="video_codec"):
        ExportSettings.load(document)
    loaded = ExportSettings.load(document, hw_codecs=("h264_nvenc", "hevc_nvenc"))
    assert loaded.video_codec == "h264_nvenc"
    assert loaded.height == 720
    assert "hw_codecs" not in loaded.to_dict()     # probed names are session-scoped, never serialized


def test_hardware_encoder_requested_reads_the_name_and_nothing_else(tmp_path: Path) -> None:
    assert hardware_encoder_requested(None) is None
    plain = tmp_path / "plain.json"
    plain.write_text('{"video_codec": "libx265", "crf": 18}', encoding="utf-8")
    assert hardware_encoder_requested(plain) is None
    defaults = tmp_path / "defaults.json"
    defaults.write_text('{"height": 720}', encoding="utf-8")
    assert hardware_encoder_requested(defaults) is None
    gpu = tmp_path / "gpu.json"
    gpu.write_text('{"video_codec": "h264_nvenc"}', encoding="utf-8-sig")
    assert hardware_encoder_requested(gpu) == "h264_nvenc"
    broken = tmp_path / "broken.json"
    for text in ('{"video_codec": ', "[]", '{"video_codec": "h264_nvenc"} trailing'):
        broken.write_text(text, encoding="utf-8")
        assert hardware_encoder_requested(broken) is None       # ExportSettings.load reports it instead
    assert hardware_encoder_requested(tmp_path / "missing.json") is None


def test_the_worker_looks_for_hardware_encoders_only_when_one_is_asked_for(repo_root: Path, tmp_path: Path) -> None:
    samples = repo_root / "samples" / "phase12"
    cold = tmp_path / "temp"                # the probe cache lives in %TEMP%: start without one
    cold.mkdir()
    settings, output, status = tmp_path / "settings.json", tmp_path / "out.mp4", tmp_path / "status.json"

    def run(video_codec: str | None) -> dict:
        command = [
            sys.executable, "-m", "mediastudio.export_worker", "--snapshot", str(samples / "phase12_demo.project.json"),
            "--base-dir", str(samples), "--sequence-id", "seq_phase12_demo", "--output", str(output),
            "--status", str(status), "--export-settings", str(settings),
        ]
        # One second of the sequence, so that every run stays short.
        parameters = {"start_frame": 0, "end_frame": 30} if video_codec is None else {"start_frame": 0, "end_frame": 30, "video_codec": video_codec}
        if video_codec == "libx265":
            parameters["height"] = 360
        settings.write_text(json.dumps(parameters), encoding="utf-8")
        subprocess.run(command, cwd=tmp_path, capture_output=True, timeout=180,
                       env={**os.environ, "TEMP": str(cold), "TMP": str(cold)})
        return json.loads(status.read_text(encoding="utf-8"))

    cache = cold / "mediastudio-hw-encoders.json"
    assert run(None)["stage"] == "done"
    assert run("libx265")["stage"] == "done"
    assert not cache.exists()               # a software export tried no encoder at all

    first = HW_ENCODERS[0]
    report = run(first)
    assert cache.is_file()                  # asked for one: every candidate was tried, once
    working = set(json.loads(cache.read_text(encoding="utf-8"))["working"])
    if first in working:
        assert report["stage"] == "done" and output.stat().st_size > 0
    else:
        assert (report["stage"], report["code"]) == ("failed", "hw_encoder_unavailable")
        assert first in report["message"]
    missing = sorted(set(HW_ENCODERS) - working)
    if first in working and missing:
        report = run(missing[0])
        assert (report["stage"], report["code"]) == ("failed", "hw_encoder_unavailable")
        assert missing[0] in report["message"]
    if first not in working and working:
        assert run(sorted(working)[0])["stage"] == "done"
