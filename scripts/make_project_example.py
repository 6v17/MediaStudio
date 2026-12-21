#!/usr/bin/env python3
"""Regenerate the checked-in Phase 1.1 canonical project example (JSON)."""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mediastudio.core.project import (  # noqa: E402
    Clip,
    FrameRate,
    MediaAsset,
    Project,
    ProjectSettings,
    Sequence,
    Track,
    TrackKind,
    Transition,
)


def build_example() -> Project:
    fps = FrameRate(30, 1)
    v1 = MediaAsset(
        id="asset_v1",
        name="V1 Base",
        path="../samples/v1_base.mp4",
        duration_frames=240,
        frame_rate=fps,
        width=1280,
        height=720,
        has_audio=False,
    )
    v2 = MediaAsset(
        id="asset_v2",
        name="V2 Overlay",
        path="../samples/v2_pip.mp4",
        duration_frames=240,
        frame_rate=fps,
        width=640,
        height=360,
        has_audio=False,
    )
    tone = MediaAsset(
        id="asset_tone440",
        name="440 Hz Tone",
        path="../samples/phase12/a1_blue_440.mp4",
        duration_frames=240,
        frame_rate=fps,
        width=320,
        height=180,
        has_audio=True,
    )
    sequence = Sequence(
        id="sequence_main",
        name="Main Cut",
        frame_rate=fps,
        width=1280,
        height=720,
        audio_sample_rate=48_000,
        tracks=[
            Track(
                id="track_v1",
                name="V1",
                kind=TrackKind.VIDEO,
                clips=[
                    Clip(id="clip_intro", name="Intro", asset_id="asset_v1", timeline_start=0, source_in=0, source_out=120),
                    Clip(id="clip_outro", name="Outro", asset_id="asset_v2", timeline_start=120, source_in=10, source_out=130),
                ],
            ),
            Track(
                id="track_v2",
                name="V2",
                kind=TrackKind.VIDEO,
                clips=[
                    Clip(id="clip_overlay", name="Overlay", asset_id="asset_v2", timeline_start=30, source_in=0, source_out=90),
                ],
            ),
            Track(
                id="track_a1",
                name="A1",
                kind=TrackKind.AUDIO,
                clips=[
                    Clip(id="clip_dialogue", name="Dialogue", asset_id="asset_tone440", timeline_start=0, source_in=0, source_out=100),
                ],
            ),
        ],
        transitions=[
            Transition(
                id="transition_intro_outro",
                from_clip_id="clip_intro",
                to_clip_id="clip_outro",
                kind="dissolve",
                duration_frames=12,
            )
        ],
    )
    return Project(
        id="project_phase11_example",
        name="Phase 1.1 Example — Main Cut",
        settings=ProjectSettings(width=1280, height=720, frame_rate=fps, audio_sample_rate=48_000),
        media_assets=[v1, v2, tone],
        sequences=[sequence],
        active_sequence_id="sequence_main",
    )


def main() -> int:
    project = build_example()
    out = ROOT / "docs" / "project-model.example.json"
    project.save(out)
    project.validate(check_files=True, base_dir=out.parent)
    sequence = project.active_sequence
    assert sequence is not None
    print(f"wrote {out} ({out.stat().st_size:,} bytes); derived duration_frames={sequence.duration_frames}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
