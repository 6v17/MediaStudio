"""Headless process that exports one saved project to MP4.

Run it from any working directory:

    python -m mediastudio.export_worker --snapshot project.json --base-dir DIR \
        --sequence-id ID --output out.mp4 --status status.json \
        [--export-settings settings.json]

``status.json`` is replaced atomically and goes through the stages
``compiling`` → ``rendering`` → ``done`` (or ``failed``), so a caller can poll
it without blocking and can cancel by terminating this process.  ``failed``
carries a ``code``: ``export_settings_invalid`` (the parameters are wrong),
``hw_encoder_unavailable`` (they name a hardware encoder that does not work on
this machine) or ``export_failed``.  A crash writes nothing: a caller has to
look at this process's exit code as well as at the status file.
``--export-settings`` names a JSON file with encoder, quality, size and audio
bitrate (``mediastudio.core.export_settings.ExportSettings``); without it the
defaults are used.

``timeline_worker`` renders a timeline instead of a saved project; it uses
:func:`load_export_settings` and :func:`export_session` from here, so both
processes report the same way.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys
import time

from .core.export_settings import ExportSettings, ExportSettingsError


class HardwareEncoderUnavailable(ExportSettingsError):
    """The parameters name a hardware encoder that does not work on this machine."""


# On Windows a reader that has the status file open at the instant of the rename makes it fail
# with PermissionError; the reader closes it right away, so it is tried again for about a second.
_STATUS_REPLACE_ATTEMPTS = 100
_STATUS_REPLACE_WAIT_SEC = 0.01


def write_status(path: Path, payload: dict) -> None:
    """Replace the status file in one step, so a polling reader never sees it half written."""
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    for attempt in range(_STATUS_REPLACE_ATTEMPTS):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            if attempt + 1 == _STATUS_REPLACE_ATTEMPTS:
                try:
                    temp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(_STATUS_REPLACE_WAIT_SEC)


def load_export_settings(path: str | None) -> ExportSettings | None:
    """Read an ``--export-settings`` file; ``None`` when there is none.

    Trying a hardware encoder costs a child process each, so they are looked
    for only when the file names one.
    """
    if path is None:
        return None
    from .engines.mlt.hw_encode import hardware_encoder_requested, probe_hardware_encoders

    asked = hardware_encoder_requested(path)
    working = tuple(probe_hardware_encoders()) if asked else ()
    if asked and asked not in working:
        raise HardwareEncoderUnavailable(
            f"{path}: video_codec {asked!r} did not work on this machine when it was tried; "
            "use libx264 or libx265"
        )
    return ExportSettings.load(path, hw_codecs=working)


def export_session(
    session, output: str, status: Path, settings: ExportSettings | None, *, started: float
) -> int:
    """Render a compiled session to ``output``, reporting progress to ``status``.

    The status ends at ``done``, or at ``failed`` with ``export_settings_invalid``
    when the settings do not fit this sequence (its shape cannot be rendered at
    the size asked for).  The caller closes the session.
    """
    has_audio = session.info.has_audio
    write_status(status, {"stage": "rendering", "total_frames": session.info.total_frames,
                          "has_audio": has_audio, "pid": os.getpid()})
    try:
        last_report = [0.0]

        def report(rendered: int, total: int) -> bool:
            # The status file is for polling callers; rewrite it at most 4x/s.
            now = time.perf_counter()
            if now - last_report[0] >= 0.25:
                last_report[0] = now
                write_status(status, {"stage": "rendering", "total_frames": total,
                                      "rendered_frames": rendered, "has_audio": has_audio, "pid": os.getpid()})
            return True

        code = session.export(output, settings, progress=report)
    except ExportSettingsError as exc:
        write_status(status, {"stage": "failed", "code": "export_settings_invalid", "message": str(exc),
                              "elapsed_seconds": time.perf_counter() - started})
        return 1
    file = Path(output)
    if not file.is_file() or file.stat().st_size <= 0:
        raise RuntimeError("export finished without a non-empty MP4")
    write_status(status, {"stage": "done", "total_frames": session.info.total_frames, "has_audio": has_audio,
                          "return_code": code, "size_bytes": file.stat().st_size,
                          "elapsed_seconds": time.perf_counter() - started})
    return 0


def reject_settings(status: Path, exc: ExportSettingsError, started: float, code: str = "export_settings_invalid") -> int:
    write_status(status, {"stage": "failed", "code": code, "message": str(exc),
                          "elapsed_seconds": time.perf_counter() - started})
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--base-dir", required=True)
    parser.add_argument("--sequence-id", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--status", required=True)
    parser.add_argument("--export-settings", help="JSON file with export parameters")
    args = parser.parse_args(argv)
    status = Path(args.status)
    started = time.perf_counter()
    session = None
    try:
        from .core.project import Project
        from .engines.mlt.compiler import MltProjectCompiler

        try:
            settings = load_export_settings(args.export_settings)
        except HardwareEncoderUnavailable as exc:
            return reject_settings(status, exc, started, code="hw_encoder_unavailable")
        except ExportSettingsError as exc:
            return reject_settings(status, exc, started)
        project = Project.load(Path(args.snapshot), check_files=False)
        sequence = project.get_sequence(args.sequence_id)
        write_status(status, {"stage": "compiling", "total_frames": sequence.duration_frames, "pid": os.getpid()})
        compiler = MltProjectCompiler(preview_width=320)
        session = compiler.compile(project, sequence_id=args.sequence_id, base_dir=Path(args.base_dir))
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
