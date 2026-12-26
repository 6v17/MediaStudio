"""A timeline in seconds becomes a project on one frame grid: shots, sound, subtitles.

No media is opened here: the probes are fakes, so this is the arithmetic.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mediastudio.core.media_import import MediaProbe
from mediastudio.core.project import ClipTransform, FrameRate, ProjectFormatError, SubtitleOverlay, TrackKind
from mediastudio.core.timeline_request import (
    REQUEST_VERSION, TimelineRequest, TimelineRequestError, build_project, load_request,
)

A, B, TONE = "A.mp4", "B.mp4", "tone.wav"


def _files(tmp_path: Path) -> None:
    for name in (A, B, TONE):
        (tmp_path / name).write_bytes(b"")


def _video(path: str, *, fps=(30, 1), frames=300, size=(1920, 1080), audio=True, reason=None) -> MediaProbe:
    return MediaProbe(path=path, kind="video", supported=reason is None, reason=reason, duration_frames=frames,
                      frame_rate=FrameRate(*fps), width=size[0], height=size[1], has_video=True, has_audio=audio)


def _tone(path: str) -> MediaProbe:
    return MediaProbe(path=path, kind="audio", supported=True, duration_frames=60, has_audio=True)


def _request(tmp_path: Path, shots, *, sounds=(), cues=(), **given) -> dict:
    def named(path: str) -> str:
        return str(tmp_path / path)

    document = {
        "request_version": REQUEST_VERSION,
        "shots": [{"path": named(path), "source_in": source_in, "source_out": source_out, "at": at}
                  for path, source_in, source_out, at in shots],
        "own_sound": True,
        "sounds": [{"path": named(path), "at": at, "source_in": source_in, "source_out": source_out, "track": track,
                    "volume": volume, "fade_in": fade_in, "fade_out": fade_out}
                   for path, at, source_in, source_out, track, volume, fade_in, fade_out in sounds],
        "cues": [{"start": start, "end": end, "text": text} for start, end, text in cues],
        "font_family": "Microsoft YaHei", "font_size": 5.0, "frame_rate": None, "width": 0, "height": 0,
    }
    document.update(given)
    return document


def _world(probes: dict, lengths: dict):
    """Probes that answer for the files they are given, like real ones; nothing is opened."""
    def probe(file: Path) -> MediaProbe:
        return probes[file.name]

    def grid_length(file: Path, rate: FrameRate) -> int:
        return lengths[file.name]

    return probe, grid_length


def _build(tmp_path: Path, document: dict, *, probes: dict, lengths: dict):
    probe, grid_length = _world(probes, lengths)
    return build_project(TimelineRequest.from_dict(document), probe=probe, grid_length=grid_length, work_dir=tmp_path)


def _plain(probes: dict | None = None) -> dict:
    """The ordinary world: two videos and a minute-long tone, which any may replace."""
    files = {A: _video(A, frames=300), B: _video(B, fps=(25, 1), frames=125, size=(1280, 720)), TONE: _tone(TONE)}
    files.update(probes or {})
    return {"probes": files, "lengths": {name: probe.duration_frames for name, probe in files.items()}}


def _frames(clips) -> list[tuple[int, int, int]]:
    return [(clip.timeline_start, clip.source_in, clip.source_out) for clip in clips]


def test_shots_in_seconds_become_contiguous_clips_on_the_first_shots_grid(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 1.0, 2.5, 0.0), (B, 0.0, 2.0, 1.5)])
    project = _build(tmp_path, document, **_plain())
    sequence = project.sequences[0]
    assert (sequence.frame_rate, sequence.width, sequence.height) == (FrameRate(30, 1), 1920, 1080)
    video, own = sequence.tracks
    assert [track.kind for track in sequence.tracks] == [TrackKind.VIDEO, TrackKind.AUDIO]
    # 1.5 s of A from its second 1.0, then 2.0 s of B from its start: 45 + 60 frames, no gap.
    assert _frames(video.clips) == [(0, 30, 75), (45, 0, 60)]
    # A video clip never brings its own sound; the same ranges sit on an audio track.
    assert _frames(own.clips) == _frames(video.clips)
    assert [clip.asset_id for clip in own.clips] == [clip.asset_id for clip in video.clips]
    by_id = {asset.id: asset for asset in project.media_assets}
    # B is a 25 fps file; on the grid it is declared with its length there, at the sequence's frame rate.
    assert (by_id["m1"].frame_rate, by_id["m1"].duration_frames, by_id["m1"].width, by_id["m1"].height) == (
        FrameRate(30, 1), 125, 1280, 720,
    )
    assert sequence.duration_frames == 105


def test_a_gap_between_shots_stays_and_the_last_shot_keeps_its_own_length(tmp_path: Path) -> None:
    _files(tmp_path)
    project = _build(tmp_path, _request(tmp_path, [(A, 0.0, 1.0, 0.0), (A, 5.0, 6.0, 2.0)]), **_plain())
    assert _frames(project.sequences[0].video_tracks[0].clips) == [(0, 0, 30), (60, 150, 180)]
    assert project.sequences[0].duration_frames == 90


def test_rounding_never_opens_a_frame_between_shots_that_follow_each_other(tmp_path: Path) -> None:
    # At 29.97 fps half a second is 14.985 frames: rounding each end on its own could leave a black frame.
    _files(tmp_path)
    document = _request(
        tmp_path, [(A, 0.0, 0.5167, 0.0), (A, 10.0, 11.0, 0.5167), (A, 20.0, 20.7, 2.0)],
        frame_rate={"num": 30000, "den": 1001},
    )
    project = _build(tmp_path, document, **_plain({A: _video(A, fps=(30000, 1001), frames=3000)}))
    clips = project.sequences[0].video_tracks[0].clips
    assert [clip.timeline_start for clip in clips] == [0, 15, 60]
    assert clips[0].timeline_end == clips[1].timeline_start == 15
    assert clips[2].timeline_end - clips[2].timeline_start == 21        # 0.7 s is 20.979 frames
    assert project.sequences[0].frame_rate == FrameRate(30000, 1001)


def test_frame_rate_and_size_may_be_given(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 1.0, 0.0)], frame_rate={"num": 25, "den": 1}, width=1280, height=721)
    sequence = _build(tmp_path, document, **_plain()).sequences[0]
    assert (sequence.frame_rate, sequence.width, sequence.height) == (FrameRate(25, 1), 1280, 720)
    assert _frames(sequence.video_tracks[0].clips) == [(0, 0, 25)]


def test_sound_lays_over_the_shots_with_its_volume_and_fades_in_frames(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 3.0, 0.0)], sounds=[(TONE, 0.5, 0.25, 1.5, 0, 0.5, 0.3, 0.5)])
    _video, _own, music = _build(tmp_path, document, **_plain()).sequences[0].tracks
    [clip] = music.clips
    assert (music.kind, music.id) == (TrackKind.AUDIO, "a0")
    # 0.25 s rounds to 8 frames and 1.25 s to 38; a half second in is frame 15.
    assert _frames([clip]) == [(15, 8, 46)]
    assert (clip.audio.volume, clip.audio.fade_in_frames, clip.audio.fade_out_frames) == (0.5, 9, 15)


def test_a_sound_without_an_end_runs_to_the_end_of_its_file_and_without_own_sound_starts_at_track_zero(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 3.0, 0.0)], sounds=[(TONE, 0.5, 0.0, 0.0, 0, 1.0, 0.0, 0.0)], own_sound=False)
    video, music = _build(tmp_path, document, **_plain()).sequences[0].tracks
    assert [track.id for track in (video, music)] == ["v", "a0"]
    assert _frames(music.clips) == [(15, 0, 60)]


def test_fades_give_way_when_the_piece_is_shorter_than_they_are(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 3.0, 0.0)], sounds=[(TONE, 0.0, 0.0, 0.2, 0, 1.0, 0.3, 0.3)])
    [clip] = _build(tmp_path, document, **_plain()).sequences[0].audio_tracks[-1].clips
    assert (clip.source_out - clip.source_in, clip.audio.fade_in_frames, clip.audio.fade_out_frames) == (6, 6, 0)


def test_a_sound_may_reach_past_the_picture_and_keeps_its_whole_length(tmp_path: Path) -> None:
    # A quarter of a second in and 1.9 s long: ends at 2.15 s, frame 65, five past the 60-frame picture, and stays.
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 1.0, 0.0), (A, 5.0, 6.0, 1.0)],
                        sounds=[(TONE, 0.25, 0.0, 1.9, 0, 1.0, 0.0, 0.5)])
    sequence = _build(tmp_path, document, **_plain()).sequences[0]
    [clip] = sequence.audio_tracks[-1].clips
    assert _frames([clip]) == [(8, 0, 57)]
    assert (clip.audio.fade_out_frames, sequence.duration_frames) == (15, 65)
    # One meant to stop with the picture stops on its last frame: 0.25 s in and 1.75 s long ends at 2.0 s.
    stopped = _request(tmp_path, [(A, 0.0, 2.0, 0.0)], sounds=[(TONE, 0.25, 0.0, 1.75, 0, 1.0, 0.0, 0.5)])
    ends = _build(tmp_path, stopped, **_plain()).sequences[0]
    assert _frames(ends.audio_tracks[-1].clips) == [(8, 0, 52)] and ends.duration_frames == 60


def test_sound_on_different_tracks_may_overlap(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(
        tmp_path, [(A, 0.0, 3.0, 0.0)],
        sounds=[(TONE, 0.0, 0.0, 1.0, 0, 1.0, 0.0, 0.0), (TONE, 0.5, 0.0, 1.0, 1, 1.0, 0.0, 0.0)],
    )
    tracks = _build(tmp_path, document, **_plain()).sequences[0].tracks
    assert [(track.id, _frames(track.clips)) for track in tracks] == [
        ("v", [(0, 0, 90)]), ("own", [(0, 0, 90)]), ("a0", [(0, 0, 30)]), ("a1", [(15, 0, 30)]),
    ]


def _over(document: dict, tmp_path: Path, path: str, source_in: float, source_out: float, at: float,
          track: int, rect: dict | None = None) -> None:
    """Lay a shot over the picture, as the document says it."""
    shot = {"path": str(tmp_path / path), "source_in": source_in, "source_out": source_out, "at": at, "track": track}
    if rect is not None:
        shot["rect"] = rect
    document["shots"].append(shot)


def test_shots_above_the_picture_get_a_video_track_each_and_may_reach_past_it(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 2.0, 0.0), (A, 2.0, 4.0, 2.0)])
    _over(document, tmp_path, A, 1.0, 9.0, 1.0, 1)                                     # 8 s asked for: whole, past the 4 s picture
    _over(document, tmp_path, B, 0.0, 2.0, 0.5, 2, {"x": 0.5, "y": 0.0, "width": 0.5, "height": 0.5})
    _over(document, tmp_path, B, 3.0, 4.0, 3.6, 2, None)                                # after it, on the same track
    sequence = _build(tmp_path, document, **_plain()).sequences[0]
    picture, first, second, own, *_ = sequence.tracks
    assert [track.id for track in sequence.tracks] == ["v", "over1", "over2", "own"]
    assert _frames(first.clips) == [(30, 30, 270)]                                      # 1 s in of the file, 8 s long: ends at 9 s
    assert first.clips[0].transform == ClipTransform()                                  # the whole picture
    assert _frames(second.clips) == [(15, 0, 60), (108, 90, 120)]                     # the second runs its whole second
    assert [clip.transform for clip in second.clips] == [ClipTransform(0.5, 0.0, 0.5, 0.5), ClipTransform()]
    assert _frames(own.clips) == [(0, 0, 60), (60, 60, 120)]                            # only the picture brings sound
    assert _frames(picture.clips) == [(0, 0, 60), (60, 60, 120)]
    assert sequence.duration_frames == 270                                              # all lanes decide the end: 9 s


@pytest.mark.parametrize(
    ("over", "code", "words"),
    [
        ([(B, 0.0, 1.0, 0.5, 1, None), (B, 2.0, 3.0, 0.75, 1, None)], "shots_overlap", "on track 1"),
        ([(TONE, 0.0, 1.0, 0.5, 1, None)], "overlay_not_video", "has no picture"),
    ],
)
def test_what_a_shot_above_the_picture_cannot_do_says_which_rule_it_broke(
    tmp_path: Path, over: list, code: str, words: str
) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 2.0, 0.0)])
    for path, source_in, source_out, at, track, rect in over:
        _over(document, tmp_path, path, source_in, source_out, at, track, rect)
    with pytest.raises(TimelineRequestError) as raised:
        _build(tmp_path, document, **_plain())
    assert raised.value.code == code and words in str(raised.value)


def test_a_sound_past_the_picture_extends_the_timeline(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(
        tmp_path, [(A, 0.0, 3.0, 0.0)],
        sounds=[(TONE, 4.0, 0.0, 2.0, 0, 1.0, 0.0, 0.0), (TONE, 7.0, 0.0, 1.0, 1, 1.0, 0.0, 0.0)],
    )
    sequence = _build(tmp_path, document, **_plain()).sequences[0]
    assert [track.id for track in sequence.tracks] == ["v", "own", "a0", "a1"]
    a0, a1 = sequence.tracks[2], sequence.tracks[3]
    assert _frames(a0.clips) == [(120, 0, 60)]                                          # 4-6 s, past the 3 s picture
    assert _frames(a1.clips) == [(210, 0, 30)]                                          # 7-8 s
    assert sequence.duration_frames == 240                                              # 8 s: the sound decides the end


def test_a_shot_above_the_picture_may_bring_its_own_sound(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 2.0, 0.0)])
    _over(document, tmp_path, B, 0.0, 1.0, 0.5, 1)                       # asks for its sound
    document["shots"][-1]["sound"] = True
    _over(document, tmp_path, A, 0.0, 1.0, 0.5, 2)                       # does not: silent
    sequence = _build(tmp_path, document, **_plain()).sequences[0]
    assert [track.id for track in sequence.tracks] == ["v", "over1", "over2", "own", "over1own"]
    sound = sequence.tracks[-1]
    assert (sound.kind, _frames(sound.clips)) == (TrackKind.AUDIO, [(15, 0, 30)])
    assert (sound.clips[0].id, sound.clips[0].name) == ("ov1", B)
    # It is not mixed into the picture's own sound track.
    assert _frames(sequence.tracks[3].clips) == [(0, 0, 60)]


def test_a_shot_above_with_sound_over_a_file_without_sound_stays_silent(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 2.0, 0.0)])
    _over(document, tmp_path, B, 0.0, 1.0, 0.5, 1)
    document["shots"][-1]["sound"] = True
    probes = {B: _video(B, fps=(25, 1), frames=125, size=(1280, 720), audio=False)}
    sequence = _build(tmp_path, document, **_plain(probes)).sequences[0]
    assert [track.id for track in sequence.tracks] == ["v", "over1", "own"]


def test_sound_on_a_shot_above_is_read_only_from_request_version_three(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 1.0, 0.0), (B, 0.0, 1.0, 1.0)])
    shot = {**document["shots"][1], "track": 1, "sound": True}
    parsed = TimelineRequest.from_dict({**document, "shots": [document["shots"][0], shot]}).shots[1]
    assert parsed.sound is True
    older = {**document, "request_version": 2, "shots": [document["shots"][0], shot]}
    with pytest.raises(ProjectFormatError, match=r"shots\[1\]: unknown field.*sound"):
        TimelineRequest.from_dict(older)
    with pytest.raises(ProjectFormatError, match=r"shots\[1\]\.sound: expected true or false"):
        TimelineRequest.from_dict({**document, "shots": [document["shots"][0], {**shot, "sound": "yes"}]})


def test_without_a_shot_on_the_picture_track_there_is_no_timeline(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 2.0, 0.0)])
    document["shots"][0]["track"] = 1
    with pytest.raises(TimelineRequestError) as raised:
        _build(tmp_path, document, **_plain())
    assert raised.value.code == "no_shots"


def test_a_shot_says_its_track_and_its_place_and_an_old_document_still_reads(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 1.0, 0.0), (B, 0.0, 1.0, 1.0)])
    shot = TimelineRequest.from_dict(document).shots[1]
    assert (shot.track, shot.rect) == (0, None)                                         # absent: the picture, whole
    above = {**document["shots"][1], "track": 2, "rect": {"x": 0.5, "y": 0.5, "width": 0.25, "height": 0.25}}
    shot = TimelineRequest.from_dict({**document, "shots": [document["shots"][0], above]}).shots[1]
    assert (shot.track, shot.rect) == (2, ClipTransform(0.5, 0.5, 0.25, 0.25))

    old = {**document, "request_version": 1, "shots": document["shots"][:1]}
    assert TimelineRequest.from_dict(old).shots[0].track == 0
    with pytest.raises(ProjectFormatError, match=r"shots\[0\]: unknown field.*track"):
        TimelineRequest.from_dict({**old, "shots": [{**old["shots"][0], "track": 1}]})

    with pytest.raises(ProjectFormatError, match=r"shots\[1\]\.track: must be a non-negative integer, got -1"):
        TimelineRequest.from_dict({**document, "shots": [document["shots"][0], {**above, "track": -1}]})
    for rect, words in (
        ({"x": 0.6, "y": 0.0, "width": 0.5, "height": 0.5}, r"x \+ width must be <= 1"),
        ({"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.5}, "width: must be > 0"),
        ({"x": 0.0, "y": 0.0, "width": "half", "height": 0.5}, "width"),
    ):
        with pytest.raises(ProjectFormatError, match=rf"shots\[1\]\.rect.*{words}"):
            TimelineRequest.from_dict({**document, "shots": [document["shots"][0], {**above, "rect": rect}]})


def test_cues_become_one_srt_that_the_sequence_burns(tmp_path: Path) -> None:
    _files(tmp_path)
    cues = [(1.6, 4.3, "Second\nline"), (0.2, 1.4, "第一句"), (5.0, 6.0, "   ")]
    sequence = _build(tmp_path, _request(tmp_path, [(A, 0.0, 3.0, 0.0)], cues=cues), **_plain()).sequences[0]
    file = tmp_path / "subtitles.srt"
    assert file.read_text(encoding="utf-8") == (
        "1\n00:00:00,200 --> 00:00:01,400\n第一句\n\n2\n00:00:01,600 --> 00:00:04,300\nSecond\nline\n\n"
    )
    assert sequence.subtitles == [SubtitleOverlay(path=str(file), font_family="Microsoft YaHei", font_size=5.0)]
    bare = _build(tmp_path, _request(tmp_path, [(A, 0.0, 3.0, 0.0)]), **_plain()).sequences[0]
    assert bare.subtitles == []            # nothing is burned, and nothing is written for it


@pytest.mark.parametrize(
    ("shots", "sounds", "given", "code", "words"),
    [
        ([], [], {}, "no_shots", "no shots"),
        ([(A, 1.0, 1.0, 0.0)], [], {}, "bad_range", "source_out must be after source_in"),
        ([(A, 0.0, 1.0, 0.0), (A, 5.0, 6.0, 0.5)], [], {}, "shots_overlap", "before the shot before it ends"),
        ([(A, 10.0, 10.5, 0.0)], [], {}, "source_range_beyond_file", "past the end of the file"),
        ([(A, 0.0, 3.0, 0.0)], [(TONE, 0.0, 0.0, 1.0, 0, 1.0, 0.0, 0.0), (TONE, 0.5, 0.0, 1.0, 0, 1.0, 0.0, 0.0)],
         {}, "sounds_overlap", "audio track 0"),
        ([(A, 0.0, 3.0, 0.0)], [(TONE, 0.0, 9.9, 0.0, 0, 1.0, 0.0, 0.0)], {}, "source_range_beyond_file", "past the end"),
        ([(A, 0.0, 3.0, 0.0)], [(A, 0.0, 0.0, 1.0, 0, 1.0, 0.0, 0.0)], {"probes": {A: _video(A, audio=False)}},
         "no_sound", "has no audio"),
        ([(A, 0.0, 1.0, 0.0)], [], {"probes": {A: _video(A, reason="variable frame rate detected")}},
         "unsupported_media", "variable frame rate detected"),
    ],
)
def test_what_cannot_be_rendered_says_which_rule_it_broke(
    tmp_path: Path, shots, sounds, given: dict, code: str, words: str
) -> None:
    _files(tmp_path)
    with pytest.raises(TimelineRequestError) as raised:
        _build(tmp_path, _request(tmp_path, shots, sounds=sounds), **_plain(given.get("probes")))
    assert raised.value.code == code and words in str(raised.value)


def test_a_file_that_is_not_there_is_reported(tmp_path: Path) -> None:
    _files(tmp_path)
    (tmp_path / B).unlink()
    with pytest.raises(TimelineRequestError) as raised:
        _build(tmp_path, _request(tmp_path, [(A, 0.0, 1.0, 0.0), (B, 0.0, 1.0, 1.0)]), **_plain())
    assert raised.value.code == "media_missing" and str(tmp_path / B) in str(raised.value)


def test_the_request_has_one_form(tmp_path: Path) -> None:
    _files(tmp_path)
    document = _request(tmp_path, [(A, 0.0, 1.0, 0.0)])
    for key in document:
        without = {name: value for name, value in document.items() if name != key}
        with pytest.raises(ProjectFormatError, match=f"request: missing required field.*{key}"):
            TimelineRequest.from_dict(without)
    with pytest.raises(ProjectFormatError, match="request: unknown field.*music"):
        TimelineRequest.from_dict({**document, "music": "x"})
    with pytest.raises(ProjectFormatError, match="shots\\[0\\]: unknown field.*speed"):
        TimelineRequest.from_dict({**document, "shots": [{**document["shots"][0], "speed": 2}]})
    with pytest.raises(ProjectFormatError, match="shots\\[0\\]\\.path: must be an absolute path"):
        TimelineRequest.from_dict({**document, "shots": [{**document["shots"][0], "path": "A.mp4"}]})
    with pytest.raises(ProjectFormatError, match="request.request_version: unsupported version 4"):
        TimelineRequest.from_dict({**document, "request_version": 4})
    with pytest.raises(ProjectFormatError, match=r"cues\[0\]: end must be after start"):
        TimelineRequest.from_dict({**document, "cues": [{"start": 2.0, "end": 1.0, "text": "x"}]})


def test_a_request_is_read_from_a_file(tmp_path: Path) -> None:
    _files(tmp_path)
    file = tmp_path / "timeline.json"
    file.write_text(json.dumps(_request(tmp_path, [(A, 0.0, 1.0, 0.0)])), encoding="utf-8-sig")
    assert load_request(file).shots[0].path == str(tmp_path / A)
    file.write_text("{", encoding="utf-8")
    with pytest.raises(ProjectFormatError, match="cannot read the timeline request"):
        load_request(file)
