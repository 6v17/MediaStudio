"""The timeline worker as another process sees it: a request in, an MP4 out."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _request(samples: Path) -> dict:
    return {
        "request_version": 1,
        "shots": [
            {"path": str(samples / "v1_base.mp4"), "source_in": 0.0, "source_out": 2.0, "at": 0.0},
            {"path": str(samples / "v2_pip.mp4"), "source_in": 0.0, "source_out": 2.0, "at": 2.0},
        ],
        "own_sound": True,
        "sounds": [{"path": str(samples / "phase12" / "a1_blue_440.mp4"), "at": 0.5, "source_in": 0.0, "source_out": 1.5,
                    "track": 0, "volume": 0.5, "fade_in": 0.2, "fade_out": 0.2}],
        "cues": [{"start": 0.2, "end": 1.4, "text": "字幕 subtitle"}],
        "font_family": "Microsoft YaHei", "font_size": 5.0, "frame_rate": None, "width": 0, "height": 0,
    }


def test_a_status_update_is_tried_again_while_a_reader_has_it_open(tmp_path: Path, monkeypatch) -> None:
    from mediastudio import export_worker

    status = tmp_path / "status.json"
    export_worker.write_status(status, {"stage": "probing"})
    real_replace = os.replace
    tries: list[str] = []

    def replace(source, target):
        tries.append(str(source))
        if len(tries) <= 2:  # a polling reader has the file open on Windows
            raise PermissionError(5, "busy")
        return real_replace(source, target)

    monkeypatch.setattr(export_worker.os, "replace", replace)
    export_worker.write_status(status, {"stage": "done"})
    assert json.loads(status.read_text(encoding="utf-8")) == {"stage": "done"}
    assert len(tries) == 3
    assert not list(tmp_path.glob("*.tmp"))


def _run(tmp_path: Path, document, name: str = "timeline") -> tuple[int, dict, Path]:
    request, output, status = tmp_path / f"{name}.json", tmp_path / f"{name}.mp4", tmp_path / f"{name}.status.json"
    request.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    # Started from an unrelated directory: the worker must not depend on where it is.
    done = subprocess.run(
        [sys.executable, "-m", "mediastudio.timeline_worker", "--request", str(request),
         "--output", str(output), "--status", str(status)],
        cwd=tmp_path, capture_output=True, timeout=180,
    )
    return done.returncode, json.loads(status.read_text(encoding="utf-8")), output


def test_a_timeline_request_becomes_one_mp4(repo_root: Path, tmp_path: Path) -> None:
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required")
    code, report, output = _run(tmp_path, _request(repo_root / "samples"))
    assert code == 0, report
    assert report["stage"] == "done" and report["total_frames"] == 120 and report["has_audio"] is True
    assert (tmp_path / "subtitles.srt").read_text(encoding="utf-8").startswith(
        "1\n00:00:00,200 --> 00:00:01,400\n字幕 subtitle"
    )
    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
         "stream=codec_type,width,height,r_frame_rate,nb_read_frames", "-of", "json", str(output)],
        capture_output=True, check=True, text=True).stdout)["streams"]
    [video] = [stream for stream in streams if stream["codec_type"] == "video"]
    # Four seconds on the first shot's grid: 1280x720 at 30 fps, exactly 120 frames.
    assert (int(video["width"]), int(video["height"]), video["r_frame_rate"], int(video["nb_read_frames"])) == (
        1280, 720, "30/1", 120,
    )
    assert any(stream["codec_type"] == "audio" for stream in streams)


def test_export_settings_reach_the_encoder(repo_root: Path, tmp_path: Path) -> None:
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required")
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"video_codec": "libx265", "height": 360}), encoding="utf-8")
    request, output, status = tmp_path / "r.json", tmp_path / "o.mp4", tmp_path / "s.json"
    request.write_text(json.dumps(_request(repo_root / "samples")), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "mediastudio.timeline_worker", "--request", str(request), "--output", str(output),
         "--status", str(status), "--export-settings", str(settings)],
        cwd=tmp_path, capture_output=True, timeout=180,
    )
    assert done.returncode == 0, status.read_text(encoding="utf-8")
    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=codec_name,height", "-of", "json", str(output)], capture_output=True, check=True, text=True).stdout)["streams"]
    assert streams == [{"codec_name": "hevc", "height": 360}]


@pytest.mark.parametrize(
    ("change", "code", "words"),
    [
        (lambda document: document.pop("cues"), "timeline_request_invalid", "missing required field.*cues"),
        (lambda document: document.update(request_version=4), "timeline_request_invalid", "unsupported version 4"),
        (lambda document: document["shots"][0].update(path="v1_base.mp4"), "timeline_request_invalid", "absolute path"),
        (lambda document: document.update(shots=[]), "timeline_failed", "no shots"),
        (lambda document: document["shots"][1].update(at=1.0), "timeline_failed", "before the shot before it ends"),
        (lambda document: document["cues"].append({"start": 3.0, "end": 2.0, "text": "x"}), "timeline_request_invalid", "end must be after start"),
    ],
)
def test_what_cannot_be_rendered_is_said_in_the_status(
    repo_root: Path, tmp_path: Path, change, code: str, words: str
) -> None:
    document = _request(repo_root / "samples")
    change(document)
    name = f"case_{code}_{len(list(tmp_path.iterdir()))}"
    exit_code, report, _output = _run(tmp_path, document, name=name)
    assert exit_code == 1
    assert report["stage"] == "failed" and report["code"] == code, report
    assert re.search(words, report["message"]), report["message"]


def test_a_file_that_is_not_there_fails_the_timeline(repo_root: Path, tmp_path: Path) -> None:
    document = _request(repo_root / "samples")
    document["shots"][1]["path"] = str(tmp_path / "nowhere.mp4")
    exit_code, report, _output = _run(tmp_path, document, name="missing")
    assert exit_code == 1 and report["stage"] == "failed"
    assert report["code"] == "timeline_failed" and "nowhere.mp4 does not exist" in report["message"]


def _rgb_frame(path: Path, number: int, size: tuple[int, int]) -> np.ndarray:
    """One frame of a video as RGB, scaled to ``size``."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vf", rf"select=eq(n\,{number}),scale={size[0]}:{size[1]}",
         "-vframes", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.uint8).reshape(size[1], size[0], 3).astype(int)


def test_a_shot_above_the_picture_is_laid_over_it_in_the_mp4(repo_root: Path, tmp_path: Path) -> None:
    if not (shutil.which("ffprobe") and shutil.which("ffmpeg")):
        pytest.skip("ffmpeg and ffprobe are required")
    samples = repo_root / "samples"
    document = _request(samples)
    document["request_version"] = 2
    document["shots"] = [
        {"path": str(samples / "v1_base.mp4"), "source_in": 0.0, "source_out": 2.0, "at": 0.0},
        {"path": str(samples / "v2_pip.mp4"), "source_in": 0.0, "source_out": 2.0, "at": 0.5, "track": 1,
         "rect": {"x": 0.5, "y": 0.0, "width": 0.5, "height": 0.5}},
    ]
    code, report, output = _run(tmp_path, document)
    assert code == 0, report
    assert report["stage"] == "done" and report["total_frames"] == 75    # the shot above runs to 2.5 s, past the 2 s picture
    frame = _rgb_frame(output, 45, (1280, 720))                 # 1.5 s: both on screen
    small = _rgb_frame(samples / "v2_pip.mp4", 30, (640, 360))  # the overlay at 1.0 s of itself
    below = _rgb_frame(samples / "v1_base.mp4", 45, (1280, 720))
    # Clear of the small picture's edges: it fills the top right quarter, the bottom track shows elsewhere.
    assert np.abs(frame[40:320, 720:1240] - small[40:320, 80:600]).mean() < 24
    assert np.abs(frame[400:680, 40:560] - below[400:680, 40:560]).mean() < 24
    tail = _rgb_frame(output, 68, (1280, 720))                   # 2.27 s: the picture track has ended
    assert tail[400:680, 40:560].mean() < 16                     # black under the small picture, not a test card
