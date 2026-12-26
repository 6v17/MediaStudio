"""Audio peak envelopes for waveform displays."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest

from mediastudio.engines.mlt.media_peaks import MediaPeaksError, audio_peaks

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")


def _render(expression: str, out: Path) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"aevalsrc={expression}", str(out)],
        check=True, timeout=60,
    )
    return out


def test_peaks_track_the_envelope_and_bucket_count(tmp_path: Path) -> None:
    # 2 s: 90% amplitude first half, 20% second half.
    source = _render("0.9*sin(2*PI*440*t)*lt(t\\,1)+0.2*sin(2*PI*440*t)*gte(t\\,1):d=2", tmp_path / "env.wav")
    peaks = audio_peaks(source, buckets=20)
    assert len(peaks) == 20
    assert all(0.0 < level <= 1.0 for level in peaks)
    loud, quiet = peaks[:10], peaks[10:]
    assert all(level > 0.8 for level in loud), loud
    assert all(0.15 < level < 0.25 for level in quiet), quiet
    assert max(loud) > 3 * max(quiet)


def test_peaks_work_on_video_files_and_silent_spans(tmp_path: Path) -> None:
    # 1.5 s: tone for 0.6 s, then silence.
    source = _render("0.5*sin(2*PI*330*t)*lt(t\\,0.6):d=1.5", tmp_path / "part.wav")
    peaks = audio_peaks(source, buckets=15)
    assert all(level > 0.4 for level in peaks[:6]), peaks
    assert all(level == 0.0 for level in peaks[9:]), peaks[9:]

    root = Path(__file__).resolve().parents[1]
    video_peaks = audio_peaks(root / "samples" / "phase12" / "a1_blue_440.mp4", buckets=8)
    # These fixtures are encoded quietly (peaks around 0.03); shape matters, not level.
    assert len(video_peaks) == 8 and all(level > 0.02 for level in video_peaks), video_peaks


def test_peaks_can_be_asked_for_a_range_of_the_file(tmp_path: Path) -> None:
    # 3 s: 90% in the first second, 20% in the second, 5% in the third.
    source = _render(
        "0.9*sin(2*PI*440*t)*lt(t\\,1)+0.2*sin(2*PI*440*t)*gte(t\\,1)*lt(t\\,2)"
        "+0.05*sin(2*PI*440*t)*gte(t\\,2):d=3",
        tmp_path / "three.wav",
    )
    middle = audio_peaks(source, buckets=10, start=1.0, end=2.0)
    assert len(middle) == 10 and all(0.15 < level < 0.25 for level in middle), middle
    later = audio_peaks(source, buckets=10, start=2.0, end=3.0)
    assert all(0.03 < level < 0.07 for level in later), later
    with pytest.raises(ValueError, match="after start"):
        audio_peaks(source, start=2.0, end=1.0)
    with pytest.raises(ValueError, match="start must be 0 or more"):
        audio_peaks(source, start=-1.0)


def test_peaks_reject_what_has_no_audio(tmp_path: Path) -> None:
    with pytest.raises(MediaPeaksError, match="does not exist"):
        audio_peaks(tmp_path / "missing.wav")
    silent_video = tmp_path / "silent.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1", "-an", str(silent_video)],
        check=True,
    )
    with pytest.raises(MediaPeaksError, match="no audio"):
        audio_peaks(silent_video)
    with pytest.raises(ValueError, match="buckets"):
        audio_peaks(silent_video, buckets=0)
