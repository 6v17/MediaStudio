"""Safe detection of hardware video encoders.

The pinned runtime crashes the whole process when an encoder is missing, so
each candidate is tried in a child process (``python -m mediastudio.encode_probe``):
a clean exit with an MP4 means the encoder works here; any other exit, a
timeout or a crash means it does not.  The parent never risks its own neck.

Results are cached in the temp directory keyed by the runtime version, so an
export worker does not re-probe six encoders on every run.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

HW_ENCODERS = ("h264_nvenc", "hevc_nvenc", "h264_qsv", "hevc_qsv", "h264_amf", "hevc_amf")


def hardware_encoder_requested(settings_file: str | Path | None) -> str | None:
    """The hardware encoder an export settings file asks for, if any.

    Trying a hardware encoder costs a child process each, so a caller looks for
    them only when one is actually named.  Anything else wrong with the file is
    left to ``ExportSettings.load`` to report.
    """
    if settings_file is None:
        return None
    try:
        data = json.loads(Path(settings_file).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    codec = data.get("video_codec") if isinstance(data, dict) else None
    return codec if isinstance(codec, str) and codec in HW_ENCODERS else None


def _cache_path() -> Path:
    return Path(os.environ.get("TEMP", tempfile.gettempdir())) / "mediastudio-hw-encoders.json"


def _runtime_version(layout: Any = None) -> str:
    try:
        from .runtime import initialize_mlt

        mlt, _ = initialize_mlt(layout)
        return str(mlt.mlt_version_get_string())
    except Exception:
        return "unknown"


def probe_hardware_encoders(
    *,
    candidates: tuple[str, ...] = HW_ENCODERS,
    timeout: float = 90.0,
    python: str | None = None,
    cache: bool = True,
    layout: Any = None,
) -> frozenset[str]:
    """Return the subset of ``candidates`` that encoded a test clip here."""
    version = _runtime_version(layout)
    cache_file = _cache_path()
    if cache and cache_file.is_file():
        try:
            saved = json.loads(cache_file.read_text(encoding="utf-8"))
            if saved.get("mlt_version") == version:
                return frozenset(name for name in saved.get("working", []) if name in candidates)
        except Exception:
            pass
    exe = python or sys.executable
    working: list[str] = []
    for name in candidates:
        with tempfile.TemporaryDirectory(prefix="mediastudio-encode-probe-") as tmp:
            out = Path(tmp) / "probe.mp4"
            try:
                completed = subprocess.run(
                    [exe, "-m", "mediastudio.encode_probe", "--encoder", name, "--output", str(out)],
                    capture_output=True, timeout=timeout,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if completed.returncode == 0 and out.is_file() and out.stat().st_size > 0:
                working.append(name)
    if cache:
        try:
            cache_file.write_text(
                json.dumps({"mlt_version": version, "working": working}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass
    return frozenset(working)
