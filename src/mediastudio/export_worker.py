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
    parser.add_argument("--export-settings", help="JSON file with export parameters")
    args = parser.parse_args(argv)
    status = Path(args.status)
    started = time.perf_counter()
    session = None
    try:
        from .core.export_settings import ExportSettings, ExportSettingsError
        from .core.project import Project
        from .engines.mlt.compiler import MltProjectCompiler
        from .engines.mlt.hw_encode import hardware_encoder_requested, probe_hardware_encoders

        class HardwareEncoderUnavailable(ExportSettingsError):
            """The parameters name a hardware encoder that does not work on this machine."""

        def reject_settings(exc: ExportSettingsError, code: str = "export_settings_invalid") -> int:
            _write_status(status, {"stage": "failed", "code": code, "message": str(exc),
                                   "elapsed_seconds": time.perf_counter() - started})
            return 1

        try:
            # Trying a hardware encoder costs a child process each: look for them
            # only when the settings actually name one.
            asked = hardware_encoder_requested(args.export_settings)
            hw_codecs = tuple(probe_hardware_encoders()) if asked else ()
            if asked and asked not in hw_codecs:
                raise HardwareEncoderUnavailable(
                    f"{args.export_settings}: video_codec {asked!r} did not work on this machine when it was tried; "
                    "use libx264 or libx265"
                )
            settings = (
                ExportSettings.load(args.export_settings, hw_codecs=hw_codecs)
                if args.export_settings else None
            )
        except HardwareEncoderUnavailable as exc:
            return reject_settings(exc, code="hw_encoder_unavailable")
        except ExportSettingsError as exc:
            return reject_settings(exc)
        project = Project.load(Path(args.snapshot), check_files=False)
        sequence = project.get_sequence(args.sequence_id)
        _write_status(status, {"stage": "compiling", "total_frames": sequence.duration_frames, "pid": os.getpid()})
        compiler = MltProjectCompiler(preview_width=320)
        session = compiler.compile(project, sequence_id=args.sequence_id, base_dir=Path(args.base_dir))
        _write_status(status, {"stage": "rendering", "total_frames": session.info.total_frames, "has_audio": session.info.has_audio, "pid": os.getpid()})
        try:
            last_report = [0.0]

            def report(rendered: int, total: int) -> bool:
                # The status file is for polling callers; rewrite it at most 4x/s.
                now = time.perf_counter()
                if now - last_report[0] >= 0.25:
                    last_report[0] = now
                    _write_status(status, {
                        "stage": "rendering", "total_frames": total,
                        "rendered_frames": rendered, "has_audio": session.info.has_audio,
                        "pid": os.getpid(),
                    })
                return True

            code = session.export(args.output, settings, progress=report)
        except ExportSettingsError as exc:
            return reject_settings(exc)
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
