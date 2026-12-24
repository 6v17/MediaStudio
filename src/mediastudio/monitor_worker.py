"""Headless process that renders a whole sequence's audio mix to one WAV file.

    python -m mediastudio.monitor_worker --snapshot project.json --base-dir DIR \
        --sequence-id ID --output monitor.wav --status status.json

``status.json`` stages: ``preparing`` → ``rendering`` → ``done`` (or ``silent``
when nothing is audible, or ``failed``).  The whole sequence is rendered before
the file appears, so the wait grows with the timeline length.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import time
import wave


def _status(path: Path, payload: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--base-dir", required=True)
    parser.add_argument("--sequence-id", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--status", required=True)
    args = parser.parse_args(argv)
    status = Path(args.status)
    session = None
    try:
        from .core.project import Project
        from .engines.mlt.compiler import MltProjectCompiler
        project = Project.load(Path(args.snapshot), check_files=False)
        _status(status, {"stage": "preparing"})
        session = MltProjectCompiler(preview_width=240).compile(project, sequence_id=args.sequence_id, base_dir=Path(args.base_dir))
        if not session.info.has_audio:
            _status(status, {"stage": "silent", "reason": "no enabled audio clips"})
            return 0
        _status(status, {"stage": "rendering"})
        start = time.perf_counter()
        session.export_audio_wav(args.output)
        with wave.open(args.output, "rb") as wav:
            params = {"channels": wav.getnchannels(), "sample_width": wav.getsampwidth(), "sample_rate": wav.getframerate(), "samples": wav.getnframes()}
            duration = params["samples"] / params["sample_rate"]
        _status(status, {"stage": "done", "duration_seconds": duration, "elapsed_seconds": time.perf_counter() - start, **params})
        return 0
    except Exception as exc:
        try:
            _status(status, {"stage": "failed", "message": f"{type(exc).__name__}: {exc}"})
        except Exception:
            pass
        return 1
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
