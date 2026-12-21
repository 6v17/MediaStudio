"""Isolated process for Phase 1.7.6 desktop MP4 export.

The main GUI stays responsive and can terminate this process for cancel.
Status is written atomically so the Qt host can poll without blocking.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys
import time


def _write_status(path: Path, payload: dict) -> None:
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
    started = time.perf_counter()
    session = None
    try:
        from .core.project import Project
        from .engines.mlt.compiler import MltProjectCompiler
        project = Project.load(Path(args.snapshot), check_files=False)
        sequence = project.get_sequence(args.sequence_id)
        _write_status(status, {"stage": "compiling", "total_frames": sequence.duration_frames, "pid": os.getpid()})
        compiler = MltProjectCompiler(preview_width=320)
        session = compiler.compile(project, sequence_id=args.sequence_id, base_dir=Path(args.base_dir))
        _write_status(status, {"stage": "rendering", "total_frames": session.info.total_frames, "has_audio": session.info.has_audio, "pid": os.getpid()})
        code = session.export(args.output)
        output = Path(args.output)
        if not output.is_file() or output.stat().st_size <= 0:
            raise RuntimeError("export finished without a non-empty MP4")
        _write_status(status, {"stage": "done", "total_frames": session.info.total_frames, "has_audio": session.info.has_audio, "return_code": code, "size_bytes": output.stat().st_size, "elapsed_seconds": time.perf_counter() - started})
        return 0
    except Exception as exc:
        try:
            _write_status(status, {"stage": "failed", "code": "export_failed", "message": f"{type(exc).__name__}: {exc}", "elapsed_seconds": time.perf_counter() - started})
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
