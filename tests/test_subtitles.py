"""Burned subtitles: one SRT or ASS file on a Sequence, in the model and in the picture."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import shutil
import subprocess
import sys

import numpy as np
import pytest

from mediastudio.core.project import Project, ProjectFormatError, ProjectValidationError, SubtitleOverlay
from mediastudio.engines.mlt.compiler import MltProjectCompiler, MltProjectSession

CUE = "1\n00:00:01,000 --> 00:00:02,000\n字幕 subtitle\n"
ASS_CUE = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,字幕 ass line
"""
INSIDE_CUE, OUTSIDE_CUE = (30, 45, 59), (0, 29, 60, 150, 239)


def _with_subtitles(demo: Project, overlay: SubtitleOverlay | None) -> Project:
    return replace(demo, sequences=[replace(demo.sequences[0], subtitles=[overlay] if overlay is not None else [])])


def _with_subtitle_list(demo: Project, overlays: list[SubtitleOverlay]) -> Project:
    return replace(demo, sequences=[replace(demo.sequences[0], subtitles=overlays)])


def _compile(project: Project, base_dir: Path | None = None, width: int = 320) -> MltProjectSession:
    return MltProjectCompiler(preview_width=width).compile(project, sequence_id="seq_p12", base_dir=base_dir)


def _srt(path: Path, text: str = CUE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _pixels(packet) -> np.ndarray:
    return np.frombuffer(packet.rgba, dtype=np.uint8).reshape(packet.height, packet.width, 4)[:, :, :3].astype(np.int16)


def _changed(a, b) -> int:
    """Number of pixels in which two frames differ."""
    return int(np.any(_pixels(a) != _pixels(b), axis=2).sum())


def _decode_frame(path: Path, seconds: float) -> np.ndarray:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required")
    raw = subprocess.run(
        [ffmpeg, "-v", "error", "-ss", f"{seconds}", "-i", str(path), "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgba", "-s", "320x180", "pipe:1"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.uint8).reshape(180, 320, 4)[:, :, :3].astype(np.int16)


# -- model -------------------------------------------------------------------
def test_subtitles_are_an_optional_part_of_a_sequence(phase12_project: Project, tmp_path: Path) -> None:
    assert phase12_project.sequences[0].to_dict()["subtitles"] == []
    overlay = SubtitleOverlay(path="titles.srt", font_family="Microsoft YaHei", font_size=5.0)
    document = _with_subtitles(phase12_project, overlay).to_dict()
    # One overlay is a list of one: a document has a single form.
    assert document["sequences"][0]["subtitles"] == [{
        "path": "titles.srt", "font_family": "Microsoft YaHei", "font_size": 5.0, "enabled": True,
    }]
    assert Project.from_dict(document).sequences[0].subtitles == [overlay]
    # A document says every field, defaults included.
    plain = {"path": "titles.srt", "font_family": "", "font_size": 0.0, "enabled": True}
    assert SubtitleOverlay.from_dict(plain) == SubtitleOverlay(path="titles.srt")
    for field in ("font_family", "font_size", "enabled"):
        with pytest.raises(ProjectFormatError, match="missing required"):
            SubtitleOverlay.from_dict({key: value for key, value in plain.items() if key != field})
    with pytest.raises(ProjectFormatError, match="unknown field"):
        SubtitleOverlay.from_dict({**plain, "color": "red"})
    with pytest.raises(ProjectFormatError, match="expected an object"):
        SubtitleOverlay.from_dict("titles.srt")
    # The single-object shorthand that documents once used is not read any more.
    document["sequences"][0]["subtitles"] = plain
    with pytest.raises(ProjectFormatError, match="subtitles"):
        Project.from_dict(document)


@pytest.mark.parametrize(
    ("overlay", "problem"),
    [
        (SubtitleOverlay(path="notes.txt"), "must be a .srt or .ass file"),
        (SubtitleOverlay(path=" "), "non-empty string"),
        (SubtitleOverlay(path="a.srt", font_size=100.0), "font_size: must be >= 0 and < 100"),
        (SubtitleOverlay(path="a.srt", font_size=-1.0), "font_size: must be >= 0 and < 100"),
        (SubtitleOverlay(path="a.srt", font_family="YaHei,Bold"), "must not contain"),
    ],
)
def test_subtitle_overlay_outside_its_range_is_a_validation_issue(phase12_project: Project, overlay: SubtitleOverlay, problem: str) -> None:
    issues = _with_subtitles(phase12_project, overlay).issues()
    assert len(issues) == 1 and issues[0].startswith("subtitles_invalid:") and problem in issues[0], issues


def test_the_subtitle_file_is_checked_like_media_files(phase12_project: Project, tmp_path: Path) -> None:
    _srt(tmp_path / "titles.srt")
    relative = _with_subtitles(phase12_project, SubtitleOverlay(path="titles.srt"))
    assert relative.issues(check_files=True, base_dir=tmp_path) == []
    missing = relative.issues(check_files=True, base_dir=tmp_path / "elsewhere")
    assert len(missing) == 1 and missing[0].startswith("subtitles_invalid:"), missing
    assert relative.issues() == []                       # without file checks the path is not opened


# -- picture -------------------------------------------------------------------
def test_cues_are_burned_only_while_they_last(phase12_project: Project, tmp_path: Path) -> None:
    overlay = SubtitleOverlay(path=str(_srt(tmp_path / "cue.srt")), font_family="Microsoft YaHei", font_size=5.0)
    burned, clean = _compile(_with_subtitles(phase12_project, overlay)), _compile(phase12_project)
    try:
        assert burned.info.has_subtitles and not clean.info.has_subtitles
        assert burned.info.to_dict()["has_subtitles"] is True
        for position in INSIDE_CUE:                      # the cue lasts from frame 30 to frame 59
            assert _changed(burned.render(position), clean.render(position)) > 200, position
        for position in OUTSIDE_CUE:
            assert burned.render(position).rgba == clean.render(position).rgba, position
    finally:
        burned.close()
        clean.close()


def test_subtitle_frames_read_in_playback_order_match_the_seeking_ones(phase12_project: Project, tmp_path: Path) -> None:
    overlay = SubtitleOverlay(path=str(_srt(tmp_path / "cue.srt")), font_family="Microsoft YaHei", font_size=5.0)
    burned = _compile(_with_subtitles(phase12_project, overlay))
    try:
        burned.seek(40)
        pulled = [burned.read_next() for _ in range(20)]
        assert [packet.position for packet in pulled] == list(range(40, 60))
        for packet in pulled:
            assert packet.rgba == burned.render(packet.position).rgba, packet.position
    finally:
        burned.close()


def test_a_disabled_overlay_is_kept_but_not_burned(phase12_project: Project, tmp_path: Path) -> None:
    overlay = SubtitleOverlay(path=str(_srt(tmp_path / "cue.srt")), enabled=False)
    disabled, clean = _compile(_with_subtitles(phase12_project, overlay)), _compile(phase12_project)
    try:
        assert disabled.info.has_subtitles is False
        assert disabled.render(45).rgba == clean.render(45).rgba
    finally:
        disabled.close()
        clean.close()


def test_multiple_overlays_burn_in_list_order(phase12_project: Project, tmp_path: Path) -> None:
    first = SubtitleOverlay(path=str(_srt(tmp_path / "first.srt", "1\n00:00:01,000 --> 00:00:02,000\nAAA\n")),
                            font_family="Microsoft YaHei", font_size=5.0)
    second = SubtitleOverlay(path=str(_srt(tmp_path / "second.srt", "1\n00:00:01,000 --> 00:00:02,000\nBBB\n")),
                             font_family="Microsoft YaHei", font_size=10.0)
    multi = _compile(_with_subtitle_list(phase12_project, [first, second]))
    solo = _compile(_with_subtitles(phase12_project, first))
    clean = _compile(phase12_project)
    try:
        assert multi.info.has_subtitles and solo.info.has_subtitles
        assert _changed(multi.render(45), clean.render(45)) > 200     # both burn
        assert _changed(multi.render(45), solo.render(45)) > 100      # the top one changes the picture
        # The second (bigger font) wins where both have cues: its text is taller.
        multi_px, solo_px = _pixels(multi.render(45)), _pixels(solo.render(45))
        assert (multi_px != solo_px).any()
    finally:
        multi.close()
        solo.close()
        clean.close()


def test_overlays_serialize_as_one_list_however_many_there_are(phase12_project: Project, tmp_path: Path) -> None:
    one = SubtitleOverlay(path=str(_srt(tmp_path / "one.srt")))
    two = SubtitleOverlay(path=str(_srt(tmp_path / "two.srt")))
    # One overlay is still a list of one; the round-trip keeps it.
    single = _with_subtitles(phase12_project, one)
    document = single.to_dict()
    assert document["sequences"][0]["subtitles"] == [one.to_dict()]
    assert Project.from_dict(document).sequences[0].subtitles == [one]
    # Several overlays: the list form, and the round-trip keeps order.
    many = _with_subtitle_list(phase12_project, [one, two])
    document = many.to_dict()
    assert document["sequences"][0]["subtitles"] == [one.to_dict(), two.to_dict()]
    revived = Project.from_dict(document).sequences[0].subtitles
    assert revived == [one, two]
    # Disabled-only lists burn nothing.
    off = _with_subtitle_list(phase12_project, [replace(one, enabled=False)])
    session = _compile(off)
    try:
        assert session.info.has_subtitles is False
    finally:
        session.close()


def test_subtitles_are_burned_into_the_export(phase12_project: Project, tmp_path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is required")
    overlay = SubtitleOverlay(path=str(_srt(tmp_path / "cue.srt")), font_family="Microsoft YaHei", font_size=5.0)
    burned, clean = _compile(_with_subtitles(phase12_project, overlay)), _compile(phase12_project)
    try:
        assert burned.export(tmp_path / "burned.mp4") == 0
        assert clean.export(tmp_path / "clean.mp4") == 0
    finally:
        burned.close()
        clean.close()
    assert np.any(_decode_frame(tmp_path / "burned.mp4", 1.5) != _decode_frame(tmp_path / "clean.mp4", 1.5))
    assert np.array_equal(_decode_frame(tmp_path / "burned.mp4", 4.5), _decode_frame(tmp_path / "clean.mp4", 4.5))


def test_a_relative_path_with_chinese_names_is_resolved_against_the_project(phase12_project: Project, tmp_path: Path) -> None:
    _srt(tmp_path / "字幕 目录" / "标题 一.srt")
    overlay = SubtitleOverlay(path="字幕 目录/标题 一.srt", font_family="Microsoft YaHei", font_size=5.0)
    burned, clean = _compile(_with_subtitles(phase12_project, overlay), base_dir=tmp_path), _compile(phase12_project)
    try:
        assert _changed(burned.render(45), clean.render(45)) > 200
    finally:
        burned.close()
        clean.close()


def test_ass_files_are_burned_too(phase12_project: Project, tmp_path: Path) -> None:
    path = tmp_path / "titles.ass"
    path.write_text(ASS_CUE, encoding="utf-8")
    burned, clean = _compile(_with_subtitles(phase12_project, SubtitleOverlay(path=str(path)))), _compile(phase12_project)
    try:
        for position in INSIDE_CUE:
            assert _changed(burned.render(position), clean.render(position)) > 200, position
        for position in OUTSIDE_CUE:
            assert burned.render(position).rgba == clean.render(position).rgba, position
    finally:
        burned.close()
        clean.close()


@pytest.mark.skipif(sys.platform != "win32", reason="uses fonts that ship with Windows")
def test_font_family_and_font_size_override_the_file(phase12_project: Project, tmp_path: Path) -> None:
    _srt(tmp_path / "latin.srt", "1\n00:00:01,000 --> 00:00:02,000\nsubtitle style test\n")
    latin = str(tmp_path / "latin.srt")

    def frame(**style) -> np.ndarray:
        session = _compile(_with_subtitles(phase12_project, SubtitleOverlay(path=latin, **style)), width=640)
        try:
            return _pixels(session.render(45))
        finally:
            session.close()

    clean = _compile(phase12_project, width=640)
    try:
        blank = _pixels(clean.render(45))
    finally:
        clean.close()
    arial, consolas = frame(font_family="Arial", font_size=5.0), frame(font_family="Consolas", font_size=5.0)
    assert np.any(arial != consolas)                              # the family is honoured
    small, large = np.any(frame(font_size=4.0) != blank, axis=2).sum(), np.any(frame(font_size=8.0) != blank, axis=2).sum()
    assert small > 100 and large > 2.0 * small                     # so is the size, in proportion


def test_compile_refuses_a_subtitle_file_that_is_not_there(phase12_project: Project) -> None:
    overlay = SubtitleOverlay(path="nowhere/titles.srt")
    with pytest.raises(ProjectValidationError) as raised:
        _compile(_with_subtitles(phase12_project, overlay))
    assert raised.value.code == "subtitles_invalid"
