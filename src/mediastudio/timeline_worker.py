"""Headless process that renders a timeline request to MP4.

Run it from any working directory:

    python -m mediastudio.timeline_worker --request timeline.json --output out.mp4 \
        --status status.json [--export-settings settings.json]

The request describes a timeline in seconds (``mediastudio.core.timeline_request``):
shots cut from video files, sound laid over them, lines of subtitle.  This
process probes the files, builds the project, compiles it and exports it, so
everything that touches MLT happens in one process of its own.  The request
and the output can live anywhere; ``subtitles.srt`` is written next to the
request.

``status.json`` is replaced atomically and goes through the stages
``probing`` → ``compiling`` → ``rendering`` → ``done`` (or ``failed``).
``failed`` carries a ``code``: ``timeline_request_invalid`` (the request cannot
be read), ``timeline_failed`` (a file is missing or unsupported, a range runs
past the end of a file, clips overlap on a track), ``export_settings_invalid``,
``hw_encoder_unavailable`` or ``export_failed``.  A crash writes nothing: a
caller has to look at this process's exit code as well as at the status file.
"""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import time

from .core.export_settings import ExportSettingsError
from .core.media_import import MediaProbeError
from .core.project import ProjectFormatError
from .core.timeline_request import TimelineRequestError, build_project, load_request
from .export_worker import (
    HardwareEncoderUnavailable,
    export_session,
    load_export_settings,
    reject_settings,
    write_status,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--status", required=True)
    parser.add_argument("--export-settings", help="JSON file with export parameters")
    args = parser.parse_args(argv)
    status = Path(args.status)
    started = time.perf_counter()
    session = None
    try:
        from .engines.mlt.compiler import MltProjectCompiler
        from .engines.mlt.media_probe import length_on_grid, probe_media

        try:
            settings = load_export_settings(args.export_settings)
        except HardwareEncoderUnavailable as exc:
            return reject_settings(status, exc, started, code="hw_encoder_unavailable")
        except ExportSettingsError as exc:
            return reject_settings(status, exc, started)
        write_status(status, {"stage": "probing", "pid": os.getpid()})
        try:
            request = load_request(args.request)
            project = build_project(
                request, probe=probe_media, grid_length=length_on_grid, work_dir=Path(args.request).parent
            )
        except ProjectFormatError as exc:
            return reject_settings(status, exc, started, code="timeline_request_invalid")
        except (TimelineRequestError, MediaProbeError) as exc:
            return reject_settings(status, exc, started, code="timeline_failed")
        sequence = project.active_sequence
        write_status(status, {"stage": "compiling", "total_frames": sequence.duration_frames, "pid": os.getpid()})
        compiler = MltProjectCompiler(preview_width=320)
        session = compiler.compile(project)
        return export_session(session, args.output, status, settings, started=started)
    except Exception as exc:
        try:
            write_status(status, {"stage": "failed", "code": "export_failed",
                                  "message": f"{type(exc).__name__}: {exc}", "elapsed_seconds": time.perf_counter() - started})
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
