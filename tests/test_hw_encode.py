"""Hardware encoder probing: child processes try each encoder so crashes stay contained."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from mediastudio.core.export_settings import ExportSettings, ExportSettingsError
from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import MltProjectCompiler
from mediastudio.engines.mlt.hw_encode import probe_hardware_encoders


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
