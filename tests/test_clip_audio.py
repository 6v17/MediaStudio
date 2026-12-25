"""Clip audio: volume, fades and mute on audio-track clips, in the model, the edit
commands and the sound that comes out."""
from __future__ import annotations

from dataclasses import replace
import math
from pathlib import Path
import shutil
import struct
import subprocess

import numpy as np
import pytest

from mediastudio.core.editing import EditCommandError, apply_clip_edit
from mediastudio.core.media_engine import FramePacket
from mediastudio.core.project import (
    Clip,
    ClipAudio,
    Project,
    ProjectFormatError,
    ProjectValidationError,
    Track,
    TrackKind,
)
from mediastudio.engines.mlt.compiler import MltProjectCompiler, MltProjectSession

SILENCE_DB = -90.0


def _audio_clip(number: int, start: int, source_in: int, source_out: int, audio: ClipAudio | None = None) -> Clip:
    return Clip(
        id=f"clip_a{number}", name="", asset_id="asset_a1", timeline_start=start,
        source_in=source_in, source_out=source_out, audio=audio or ClipAudio(),
    )


def _audio_project(demo: Project, clips: list[Clip]) -> Project:
    track = Track(id="track_a", name="A", kind=TrackKind.AUDIO, clips=clips)
    sequence = replace(demo.sequences[0], tracks=[track], transitions=[])
    return replace(demo, sequences=[sequence])


def _compile(project: Project) -> MltProjectSession:
    return MltProjectCompiler(preview_width=160).compile(project, sequence_id="seq_p12")


def _read(session: MltProjectSession, start: int, count: int) -> list[FramePacket]:
    session.seek(start)
    return [session.read_next(width=16, height=9, image=False) for _ in range(count)]


def _rms(samples: np.ndarray) -> float:
    values = samples.astype(np.float64)
    return math.sqrt(float(np.mean(values * values)) + 1e-12)


def _rms_db(packets: list[FramePacket]) -> float:
    return 20 * math.log10(_rms(np.frombuffer(b"".join(packet.pcm for packet in packets), dtype="<i2")) / 32768)


def _wav_pcm(path: Path) -> np.ndarray:
    """Interleaved 16-bit samples of a RIFF file, found by walking its chunks."""
    data = path.read_bytes()
    assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    position = 12
    while position + 8 <= len(data):
        kind, size = data[position:position + 4], struct.unpack_from("<I", data, position + 4)[0]
        if kind == b"data":
            return np.frombuffer(data[position + 8:position + 8 + size], dtype="<i2")
        position += 8 + size + size % 2
    raise AssertionError(f"{path.name} has no data chunk")


def _fades(clip: Clip) -> tuple[int, int]:
    return clip.audio.fade_in_frames, clip.audio.fade_out_frames


# -- model -------------------------------------------------------------------
def test_every_clip_carries_its_audio_settings_in_a_document(phase12_project: Project) -> None:
    assert ClipAudio().is_default()
    # A clip without audio settings still says so; no field is left out because it holds the default.
    plain = Clip(id="c", asset_id="a", timeline_start=0, source_in=0, source_out=10)
    assert plain.to_dict()["audio"] == {"volume": 1.0, "fade_in_frames": 0, "fade_out_frames": 0}
    document = phase12_project.to_dict()
    assert all(clip["audio"] == plain.to_dict()["audio"]
               for sequence in document["sequences"] for track in sequence["tracks"] for clip in track["clips"])
    assert Project.from_dict(document).to_dict() == document


def test_clip_audio_round_trips_and_a_command_may_name_only_what_changes() -> None:
    clip = Clip(id="c", asset_id="a", timeline_start=0, source_in=0, source_out=100,
                audio=ClipAudio(volume=0.5, fade_in_frames=10, fade_out_frames=5))
    assert clip.to_dict()["audio"] == {"volume": 0.5, "fade_in_frames": 10, "fade_out_frames": 5}
    assert Clip.from_dict(clip.to_dict()) == clip
    # A document carries every field.
    for field in ("volume", "fade_in_frames", "fade_out_frames"):
        with pytest.raises(ProjectFormatError, match="missing required"):
            ClipAudio.from_dict({key: value for key, value in clip.to_dict()["audio"].items() if key != field})
    with pytest.raises(ProjectFormatError, match="unknown field"):
        ClipAudio.from_dict({"volume": 1, "gain": 2, "fade_in_frames": 0, "fade_out_frames": 0})
    with pytest.raises(ProjectFormatError, match="expected an integer"):
        ClipAudio.from_dict({"volume": 1, "fade_in_frames": 1.5, "fade_out_frames": 0})
    # A command says only what changes; the rest stays as it was.
    assert clip.audio.with_changes({"volume": 0}) == ClipAudio(volume=0.0, fade_in_frames=10, fade_out_frames=5)
    with pytest.raises(ProjectFormatError, match="unknown field"):
        clip.audio.with_changes({"gain": 2})


@pytest.mark.parametrize(
    ("audio", "code"),
    [
        (ClipAudio(volume=2.5), "audio_invalid"),
        (ClipAudio(volume=-0.1), "audio_invalid"),
        (ClipAudio(volume=math.nan), "audio_invalid"),
        (ClipAudio(volume=True), "audio_invalid"),
        (ClipAudio(fade_in_frames=-1), "audio_invalid"),
        (ClipAudio(fade_out_frames=1.5), "audio_invalid"),
        (ClipAudio(fade_in_frames=70, fade_out_frames=40), "audio_fade_too_long"),
    ],
)
def test_clip_audio_outside_its_range_is_a_validation_issue(phase12_project: Project, audio: ClipAudio, code: str) -> None:
    issues = _audio_project(phase12_project, [_audio_clip(1, 0, 0, 100, audio)]).issues()
    assert issues and issues[0].startswith(f"{code}:"), issues
    # Fades that exactly fill the clip are fine, and so is every field at its limit.
    exact = _audio_project(phase12_project, [_audio_clip(1, 0, 0, 100, ClipAudio(0.0, 50, 50))])
    assert exact.issues() == []


def test_only_audio_track_clips_can_carry_sound_settings(phase12_project: Project) -> None:
    video_clip = replace(phase12_project.sequences[0].tracks[0].clips[0], audio=ClipAudio(volume=0.5))
    sequence = replace(phase12_project.sequences[0], tracks=[replace(phase12_project.sequences[0].tracks[0], clips=[video_clip])])
    issues = replace(phase12_project, sequences=[sequence]).issues()
    assert issues[0].startswith("audio_video_only:"), issues


# -- edit commands ------------------------------------------------------------
def test_set_clip_audio_replaces_the_settings_and_reports_no_change(phase12_project: Project) -> None:
    command = {"type": "setClipAudio", "clipId": "clip_a1", "audio": {"volume": 0.5}}
    changed, did_change = apply_clip_edit(phase12_project, "seq_p12", command)
    assert did_change and changed.sequences[0].tracks[3].clips[0].audio == ClipAudio(volume=0.5)
    assert phase12_project.sequences[0].tracks[3].clips[0].audio == ClipAudio()       # input untouched
    again, did_change = apply_clip_edit(changed, "seq_p12", command)
    assert again is changed and did_change is False


@pytest.mark.parametrize(
    ("audio", "code"),
    [
        ({"volume": "loud"}, "audio_invalid"),
        ({"volume": 0.5, "fade_in_frames": 300}, "audio_fade_too_long"),
    ],
)
def test_set_clip_audio_rejects_what_the_model_rejects(phase12_project: Project, audio: dict, code: str) -> None:
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(phase12_project, "seq_p12", {"type": "setClipAudio", "clipId": "clip_a1", "audio": audio})
    assert raised.value.code == code


def test_set_clip_audio_on_a_video_clip_is_refused(phase12_project: Project) -> None:
    with pytest.raises(EditCommandError) as raised:
        apply_clip_edit(phase12_project, "seq_p12", {"type": "setClipAudio", "clipId": "clip_v1", "audio": {"volume": 0.5}})
    assert raised.value.code == "audio_video_only"


def test_trims_shorten_the_fade_at_the_end_that_was_cut(phase12_project: Project) -> None:
    def edited(project: Project, command: dict) -> Clip:
        result, _ = apply_clip_edit(project, "seq_p12", command)
        assert result.issues() == []
        return result.sequences[0].tracks[0].clips[0]

    project = _audio_project(phase12_project, [_audio_clip(1, 0, 0, 100, ClipAudio(1.0, 30, 30))])
    assert _fades(edited(project, {"type": "trimClipStart", "clipId": "clip_a1", "timelineStart": 10})) == (20, 30)
    assert _fades(edited(project, {"type": "trimClipEnd", "clipId": "clip_a1", "timelineEnd": 70})) == (30, 0)
    # When the trimmed end gives up its whole fade and the other still does not fit,
    # the other one gives up what is left over.
    long_in = _audio_project(phase12_project, [_audio_clip(1, 0, 0, 100, ClipAudio(1.0, 80, 10))])
    assert _fades(edited(long_in, {"type": "trimClipEnd", "clipId": "clip_a1", "timelineEnd": 40})) == (40, 0)
    long_out = _audio_project(phase12_project, [_audio_clip(1, 0, 0, 100, ClipAudio(1.0, 10, 80))])
    assert _fades(edited(long_out, {"type": "trimClipStart", "clipId": "clip_a1", "timelineStart": 30})) == (0, 70)


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (10, ((10, 0), (10, 30))),      # cut inside the fade-in
        (50, ((20, 0), (0, 30))),       # cut between the fades
        (75, ((20, 5), (0, 25))),       # cut just inside the fade-out
        (90, ((20, 20), (0, 10))),      # cut late in the fade-out: the right piece fades over all it has
    ],
)
def test_split_leaves_each_piece_fading_at_its_own_ends(phase12_project: Project, at: int, expected: tuple) -> None:
    # A 100-frame clip that fades in over its first 20 frames and out over its last 30.
    clip = _audio_clip(1, 0, 0, 100, ClipAudio(1.0, 20, 30))
    project, did_change = apply_clip_edit(_audio_project(phase12_project, [clip]), "seq_p12",
                                          {"type": "splitClip", "clipId": clip.id, "atFrame": at, "newClipId": "clip_right"})
    assert did_change
    left, right = project.sequences[0].tracks[0].clips
    assert (_fades(left), _fades(right)) == expected
    assert project.issues() == []


# -- rendered sound ------------------------------------------------------------
@pytest.mark.parametrize("volume", [0.5, 1.5])
def test_volume_changes_the_clip_level_by_its_decibels(phase12_project: Project, volume: float) -> None:
    plain = _compile(_audio_project(phase12_project, [_audio_clip(1, 0, 0, 240)]))
    changed = _compile(_audio_project(phase12_project, [_audio_clip(1, 0, 0, 240, ClipAudio(volume=volume))]))
    try:
        assert _rms_db(_read(changed, 90, 60)) == pytest.approx(_rms_db(_read(plain, 90, 60)) + 20 * math.log10(volume), abs=0.4)
    finally:
        plain.close()
        changed.close()


def test_fades_ramp_from_the_clip_ends_and_a_seek_lands_on_the_ramp(phase12_project: Project) -> None:
    # Timeline frames [30,150) from source frames [60,180): fade in over 30, steady, fade out over 30.
    clip = _audio_clip(1, 30, 60, 180, ClipAudio(1.0, 30, 30))
    session = _compile(_audio_project(phase12_project, [clip]))
    try:
        packets = _read(session, 0, 180)
        steady = _rms_db(packets[75:105])
        # A linear fade over 30 frames averages a gain of 0.29 over its first half and 0.76 over its second.
        assert _rms_db(packets[30:45]) == pytest.approx(steady - 10.8, abs=2.5)
        assert _rms_db(packets[45:60]) == pytest.approx(steady - 2.3, abs=2.0)
        assert _rms_db(packets[120:135]) == pytest.approx(steady - 2.3, abs=2.0)
        assert _rms_db(packets[135:150]) == pytest.approx(steady - 10.8, abs=2.5)
        assert _rms_db(packets[0:30]) < SILENCE_DB
        assert _rms_db(packets[149:150]) < steady - 25.0          # the last frame is nearly gone
        # Straight into the ramp: the same level as reading up to it.
        jumped = _read(session, 37, 15)
        assert [packet.position for packet in jumped] == list(range(37, 52))
        assert _rms_db(jumped) == pytest.approx(_rms_db(packets[37:52]), abs=0.5)
        assert _rms_db(_read(session, 140, 8)) == pytest.approx(_rms_db(packets[140:148]), abs=0.5)
    finally:
        session.close()


def test_a_muted_clip_is_silent_and_opens_its_own_decoder(phase12_project: Project) -> None:
    clips = [_audio_clip(1, 0, 0, 60, ClipAudio(volume=0.0)), _audio_clip(2, 60, 60, 120)]
    session = _compile(_audio_project(phase12_project, clips))
    try:
        # One decoder for the muted clip (its own), one for the plain clips of the track.
        assert session.info.decoders_opened == 2
        packets = _read(session, 0, 120)
        assert not any(b"".join(packet.pcm for packet in packets[0:60]))
        assert _rms_db(packets[60:120]) > -45.0
    finally:
        session.close()


def test_clip_volume_reaches_the_wav_and_the_mp4(phase12_project: Project, tmp_path) -> None:
    clips = [_audio_clip(1, 0, 0, 120, ClipAudio(volume=0.5)), _audio_clip(2, 120, 120, 240)]
    session = _compile(_audio_project(phase12_project, clips))
    try:
        session.export_audio_wav(tmp_path / "mix.wav")
        session.export(tmp_path / "mix.mp4")
    finally:
        session.close()
    # The first 4 s are the quiet clip, the next 4 the plain one.
    wav = _wav_pcm(tmp_path / "mix.wav")
    assert _rms(wav[: 4 * 48000 * 2]) == pytest.approx(0.5 * _rms(wav[4 * 48000 * 2 : 8 * 48000 * 2]), rel=0.03)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required")
    raw = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(tmp_path / "mix.mp4"), "-map", "0:a:0", "-ac", "2", "-ar", "48000",
         "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"],
        capture_output=True, check=True,
    ).stdout
    samples = np.frombuffer(raw, dtype="<i2")
    quiet, loud = samples[int(0.5 * 48000) * 2 : int(3.5 * 48000) * 2], samples[int(4.5 * 48000) * 2 : int(7.5 * 48000) * 2]
    assert _rms(quiet) == pytest.approx(0.5 * _rms(loud), rel=0.08)


def test_compiler_refuses_sound_settings_on_a_video_clip(phase12_project: Project) -> None:
    video_clip = replace(phase12_project.sequences[0].tracks[0].clips[0], audio=ClipAudio(volume=0.5))
    sequence = replace(phase12_project.sequences[0], tracks=[replace(phase12_project.sequences[0].tracks[0], clips=[video_clip])])
    with pytest.raises(ProjectValidationError) as raised:
        _compile(replace(phase12_project, sequences=[sequence]))
    assert raised.value.code == "audio_video_only"
