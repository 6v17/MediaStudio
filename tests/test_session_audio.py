"""Frame audio: ``seek`` + ``read_next`` hand out the picture and the sound of one frame."""
from __future__ import annotations

import math
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from mediastudio.core.media_engine import ExportResult, FramePacket, PlaybackState
from mediastudio.core.project import Project
from mediastudio.engines.mlt.compiler import MltProjectCompiler, MltProjectSession
from mediastudio.engines.mlt.project_engine import MltProjectEngine

# The demo mixes a 440 Hz tone for all 8 s with a 660 Hz tone from 1 s to 5 s.
A1, A2 = 440.0, 660.0
PRESENT_DB, ABSENT_DB = -45.0, -75.0


def _tone_db(pcm: bytes, sample_rate: int, freq: float) -> float:
    """Level of ``freq`` in interleaved 16-bit stereo, relative to full scale."""
    mono = np.frombuffer(pcm, dtype="<i2").reshape(-1, 2).mean(axis=1)
    window = np.hanning(len(mono))
    spectrum = np.abs(np.fft.rfft(mono * window))
    freqs = np.fft.rfftfreq(len(mono), 1 / sample_rate)
    peak = spectrum[int(np.argmin(np.abs(freqs - freq)))]
    return 20 * math.log10(2 * peak / window.sum() / 32768 + 1e-12)


def _tones(packets: list[FramePacket]) -> dict[str, float]:
    """Levels over a run of packets: half a second is enough to tell 440 from 660."""
    joined = b"".join(packet.pcm for packet in packets)
    rate = packets[0].sample_rate
    return {"a1": _tone_db(joined, rate, A1), "a2": _tone_db(joined, rate, A2)}


def _compile(project: Project) -> MltProjectSession:
    return MltProjectCompiler(preview_width=160).compile(project, sequence_id="seq_p12")


def _read(session: MltProjectSession, count: int, **kwargs) -> list[FramePacket]:
    return [session.read_next(width=160, height=90, **kwargs) for _ in range(count)]


def test_samples_for_frame_tracks_a_rational_frame_rate() -> None:
    session = MltProjectSession(
        mlt=None, profile=None, tractor=None, audio_sample_rate=48_000, owned=[],
        info=SimpleNamespace(fps_num=30000, fps_den=1001, total_frames=30000),
    )
    counts = [session.samples_for_frame(position) for position in range(30_000)]
    assert set(counts) <= {1601, 1602}       # 48000 * 1001 / 30000 samples per frame, on average
    # 30000 frames at 30000/1001 fps are exactly 1001 seconds, hence exactly 1001 seconds of audio.
    assert sum(counts) == 1001 * 48_000
    # The same holds for any later stretch, not only from the start.
    assert sum(session.samples_for_frame(p) for p in range(30_000, 60_000)) == 1001 * 48_000


def test_read_next_takes_the_sample_count_mlt_gives_on_a_fractional_frame(phase12_project: Project) -> None:
    """29.97 fps: a frame holds 1601.6 samples. MLT rounds a clip's first frame up; samples_for_frame rounds down."""
    from mediastudio.core.project import FrameRate

    rate = FrameRate(30000, 1001)
    sound_track = phase12_project.sequences[0].tracks[3]      # the first sound track: its clip starts at frame 0
    sequence = replace(
        phase12_project.sequences[0],
        frame_rate=rate,
        tracks=[replace(sound_track, clips=sound_track.clips[:1])],
    )
    project = replace(
        phase12_project,
        settings=replace(phase12_project.settings, frame_rate=rate),
        media_assets=[replace(asset, frame_rate=rate) for asset in phase12_project.media_assets],
        sequences=[sequence],
    )
    session = _compile(project)
    try:
        assert session.samples_for_frame(0) == 1601
        session.seek(0)
        packets = _read(session, 12, image=False)
        counts = [packet.samples for packet in packets]
        assert counts[0] == 1602                                  # the count MLT itself gives that frame
        assert set(counts) <= {1601, 1602}
        assert all(len(packet.pcm) == packet.samples * 4 for packet in packets)
    finally:
        session.close()


def test_read_next_hands_out_consecutive_frames_with_sound(phase12_project: Project) -> None:
    session = _compile(phase12_project)
    try:
        assert session.samples_for_frame(0) == 1600
        session.seek(0)
        packets = _read(session, 240)
        assert [packet.position for packet in packets] == list(range(240))
        assert all(len(packet.rgba) == 160 * 90 * 4 for packet in packets)
        assert all(packet.pcm is not None and len(packet.pcm) == 1600 * 4 for packet in packets)
        assert {(packet.sample_rate, packet.channels) for packet in packets} == {(48_000, 2)}
        assert all(packet.samples == 1600 for packet in packets)
        opening = _tones(packets[0:15])        # 0.0-0.5 s: the first tone only
        middle = _tones(packets[60:75])        # 2.0-2.5 s: both tones
        ending = _tones(packets[180:195])      # 6.0-6.5 s: the first tone only
        assert opening["a1"] > PRESENT_DB and opening["a2"] < ABSENT_DB, opening
        assert middle["a1"] > PRESENT_DB and middle["a2"] > PRESENT_DB, middle
        assert ending["a1"] > PRESENT_DB and ending["a2"] < ABSENT_DB, ending
    finally:
        session.close()


def test_read_next_stands_still_at_the_end_until_seek_rewinds(phase12_project: Project) -> None:
    session = _compile(phase12_project)
    try:
        session.seek(238)
        assert [packet.position for packet in _read(session, 4, image=False)] == [238, 239, 239, 239]
        session.seek(75)
        packets = _read(session, 15, image=False)
        assert packets[0].position == 75
        levels = _tones(packets)               # 2.5 s: both tones are back
        assert levels["a1"] > PRESENT_DB and levels["a2"] > PRESENT_DB, levels
    finally:
        session.close()


def test_picture_and_sound_can_be_asked_for_separately(phase12_project: Project) -> None:
    session = _compile(phase12_project)
    try:
        session.seek(75)
        sound_only = session.read_next(audio=True, image=False)
        picture_only = session.read_next(audio=False, image=True)
        assert sound_only.rgba is None and sound_only.samples == 1600
        assert picture_only.pcm is None and picture_only.sample_rate == 0 and picture_only.samples == 0
        assert (picture_only.position, len(picture_only.rgba)) == (76, 160 * 90 * 4)
        assert session.seek(239) is None       # clamps inside the sequence
        assert session.read_next(image=False).position == 239
    finally:
        session.close()


def test_video_only_sequence_reads_silence(phase12_project: Project) -> None:
    video_tracks = [track for track in phase12_project.sequences[0].tracks if track.kind.value == "video"]
    video_only = replace(phase12_project.sequences[0], tracks=video_tracks)
    project = replace(phase12_project, sequences=[video_only])
    session = _compile(project)
    try:
        assert session.info.has_audio is False
        packets = _read(session, 15, image=False)
        assert all(packet.pcm is not None and packet.samples == 1600 for packet in packets)
        assert not any(b"".join(packet.pcm for packet in packets))     # silence, not an error
    finally:
        session.close()


def test_frame_packet_without_audio_keeps_its_old_shape() -> None:
    packet = FramePacket(rgba=b"\0" * 4, width=1, height=1, position=0, total_frames=1, fps_num=30, fps_den=1)
    assert (packet.pcm, packet.sample_rate, packet.channels, packet.samples) == (None, 0, 0, 0)


class _Recorder:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.frames: list[FramePacket] = []
        self.errors: list[str] = []

    def on_frame(self, packet: FramePacket) -> None:
        with self.cond:
            self.frames.append(packet)
            self.cond.notify_all()

    def on_state_changed(self, _state: PlaybackState, _position: int) -> None: ...
    def on_composition_loaded(self, _info) -> None: ...
    def on_export_finished(self, _result: ExportResult) -> None: ...
    def on_engine_error(self, message: str) -> None:
        with self.cond:
            self.errors.append(message)
            self.cond.notify_all()

    def wait_for(self, count: int, timeout: float = 15.0) -> list[FramePacket]:
        deadline = time.monotonic() + timeout
        with self.cond:
            while len(self.frames) < count and not self.errors:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"frames={len(self.frames)} errors={self.errors}")
                self.cond.wait(min(remaining, 0.1))
            assert not self.errors, self.errors
            return list(self.frames)


def test_engine_packets_carry_the_sound_of_the_same_frame(phase12_project: Project) -> None:
    recorder = _Recorder()
    engine = MltProjectEngine(preview_width=160, sequence_id="seq_p12", with_audio=True)
    engine.set_listener(recorder)
    engine.start(phase12_project)
    try:
        engine.play()
        frames = recorder.wait_for(40)
    finally:
        engine.close()
    played = [packet for packet in frames if packet.pcm is not None]
    assert len(played) == len(frames)
    positions = [packet.position for packet in played]
    assert positions == sorted(positions) and positions[-1] > positions[0] + 10
    assert all(packet.samples == 1600 and packet.sample_rate == 48_000 for packet in played)
    levels = _tones(played[10:25])             # well inside the first second: first tone only
    assert levels["a1"] > PRESENT_DB and levels["a2"] < ABSENT_DB, levels
