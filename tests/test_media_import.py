from __future__ import annotations
import json
from pathlib import Path
import subprocess
import pytest
from mediastudio.core.media_import import MediaProbeError, import_media
from mediastudio.core.project import Clip, Project, ProjectSettings, Sequence, Track, TrackKind
from mediastudio.engines.mlt.media_probe import probe_media
from mediastudio.engines.mlt.compiler import MltProjectCompiler


def test_real_probe_video_and_embedded_audio() -> None:
    root = Path(__file__).resolve().parents[1]
    v1 = probe_media(root / "samples/v1_base.mp4")
    assert (v1.kind, v1.supported, v1.duration_frames, v1.width, v1.height) == ("video", True, 240, 1280, 720)
    assert str(v1.frame_rate) == "30/1" and v1.has_video and not v1.has_audio
    a1 = probe_media(root / "samples/phase12/a1_blue_440.mp4")
    assert a1.has_audio and a1.audio_codec == "aac" and a1.audio_sample_rate == 48000 and a1.audio_channels == 2
    assert a1.video_codec == "h264" and a1.duration_frames == 240 and str(a1.frame_rate) == "30/1"
    assert a1.duration_seconds is not None and float(a1.duration_seconds) == pytest.approx(8.0)
    with pytest.raises(MediaProbeError, match="does not exist"):
        probe_media(root / "samples/does-not-exist.mp4")


def test_probe_audio_and_image_supported_and_vfr_flagged_not_refused(tmp_path: Path, monkeypatch) -> None:
    wav, png = tmp_path / "tone.wav", tmp_path / "still.png"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=1.5", str(wav)], check=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=orange:s=160x90:d=1", "-frames:v", "1", str(png)], check=True)
    audio = probe_media(wav)
    assert audio.kind == "audio" and audio.supported and audio.has_audio and not audio.has_video
    assert audio.duration_seconds is not None and float(audio.duration_seconds) == pytest.approx(1.5)
    assert audio.audio_codec == "pcm_s16le" and audio.audio_sample_rate == 44100 and audio.audio_channels == 1
    image = probe_media(png)
    assert image.kind == "image" and image.supported and (image.width, image.height) == (160, 90)
    assert image.has_audio is False and image.duration_frames is None and image.frame_rate is None
    # Deterministic VFR classification without requiring an encoded VFR fixture: a constant
    # rate with a few frames missing looks variable too, so it is flagged, and what MLT counts
    # for it is still asked of MLT.
    fake = tmp_path / "vfr.mp4"; fake.write_bytes(b"fake")
    payload = {"streams": [{"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360, "r_frame_rate": "30/1", "avg_frame_rate": "30000/1001"}], "format": {"duration": "8.0", "format_name": "mp4"}}
    class Done:
        stdout = json.dumps(payload)
    class Producer:
        def is_valid(self) -> bool:
            return True
        def probe(self) -> None:
            pass
        def get_length(self) -> int:
            return 239  # one frame short of 8 s at 30 fps, as a file with a frame missing is
    class Profile:
        def set_width(self, value) -> None: pass
        def set_height(self, value) -> None: pass
        def set_frame_rate(self, num, den) -> None: pass
        def set_progressive(self, value) -> None: pass
        def set_sample_aspect(self, num, den) -> None: pass
        def set_display_aspect(self, num, den) -> None: pass
    class Mlt:
        Profile = staticmethod(lambda: Profile())
        Producer = staticmethod(lambda profile, file: Producer())
    monkeypatch.setattr("mediastudio.engines.mlt.media_probe.subprocess.run", lambda *a, **k: Done())
    monkeypatch.setattr("mediastudio.engines.mlt.media_probe.initialize_mlt", lambda layout=None: (Mlt(), None))
    vfr = probe_media(fake)
    assert vfr.kind == "video" and vfr.supported and vfr.variable_frame_rate and not vfr.reason
    assert str(vfr.frame_rate) == "30/1" and vfr.duration_frames == 239


def test_multi_import_reports_accepts_duplicates_and_rejects_without_touching_input(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    a1 = root / "samples/phase12/a1_blue_440.mp4"
    v1 = root / "samples/v1_base.mp4"
    wav, png = tmp_path / "tone.wav", tmp_path / "still.png"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.5", str(wav)], check=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=64x64:d=1", "-frames:v", "1", str(png)], check=True)
    empty = Project(id="project_import", name="Import test", settings=ProjectSettings(), media_assets=[], sequences=[])
    before = empty.to_json()
    ids = iter(["asset_imp_1", "asset_imp_2", "asset_imp_3", "asset_imp_4"])
    report = import_media(empty, [a1, v1, a1, tmp_path / "missing.mp4", wav, png], probe_media, id_factory=lambda: next(ids))
    assert empty.to_json() == before and len(empty.media_assets) == 0
    assert [item.status for item in report.items] == ["imported", "imported", "duplicate", "rejected", "imported", "imported"]
    assert [item.code for item in report.rejected] == ["missing_file"]
    assert [asset.id for asset in report.project.media_assets] == ["asset_imp_1", "asset_imp_2", "asset_imp_3", "asset_imp_4"]
    assert [asset.name for asset in report.project.media_assets] == ["a1_blue_440", "v1_base", "tone", "still"]
    asset_a1 = report.project.media_assets[0]
    assert (asset_a1.duration_frames, asset_a1.width, asset_a1.height, asset_a1.has_audio) == (240, 320, 180, True)
    assert report.items[2].asset_id == "asset_imp_1"
    imported_audio = report.project.media_assets[2]
    assert (imported_audio.kind, imported_audio.width, imported_audio.height, imported_audio.has_audio, imported_audio.duration_frames) == ("audio", 0, 0, True, 15)
    assert imported_audio.frame_rate == report.project.settings.frame_rate
    imported_image = report.project.media_assets[3]
    assert (imported_image.kind, imported_image.width, imported_image.height, imported_image.has_audio) == ("image", 64, 64, False)
    assert imported_image.duration_frames == 150 and imported_image.frame_rate == report.project.settings.frame_rate
    assert report.project.sequences == []  # import never creates Clip/Track/timeline state
    report.project.validate(check_files=True)


def test_import_probes_run_side_by_side_and_keep_input_order(tmp_path: Path) -> None:
    import threading
    import time

    files = []
    for number in range(6):
        wav = tmp_path / f"tone_{number}.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.3", str(wav)], check=True)
        files.append(wav)
    threads: set[int] = set()
    lock = threading.Lock()

    def slow_probe(path):
        with lock:
            threads.add(threading.get_ident())
        time.sleep(0.3)                      # much larger than a real probe; serial would take ~2 s
        return probe_media(path)

    empty = Project(id="project_parallel", name="Parallel import", settings=ProjectSettings(), media_assets=[], sequences=[])
    started = time.perf_counter()
    report = import_media(empty, files, slow_probe)
    elapsed = time.perf_counter() - started
    assert all(item.status == "imported" for item in report.items)
    assert [Path(item.source_path).name for item in report.items] == [path.name for path in files]
    assert [asset.name for asset in report.project.media_assets] == [path.stem for path in files]
    assert len(threads) > 1, "probes ran sequentially"
    assert elapsed < 1.3, f"probing took {elapsed:.2f}s; that looks serial"


def test_imported_assets_save_reload_and_compile_with_real_mlt(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    source = root / "samples/phase12/a1_blue_440.mp4"
    imported = import_media(Project(id="p_imp", name="Imp", media_assets=[]), [source], probe_media, id_factory=lambda: "asset_blue")
    asset = imported.imported[0].asset_id
    assert asset == "asset_blue"
    project = imported.project
    track = Track(id="track_v1", name="V1", kind=TrackKind.VIDEO, clips=[Clip(id="clip_imp", asset_id=asset, timeline_start=0, source_in=0, source_out=30)])
    project.sequences.append(Sequence(id="seq_imp", name="Imported", frame_rate=project.media_assets[0].frame_rate, width=1280, height=720, tracks=[track]))
    project.active_sequence_id = "seq_imp"
    path = tmp_path / "imported.project.json"
    project.save(path)
    loaded = Project.load(path, check_files=True)
    assert loaded == project and loaded.media_assets[0].id == "asset_blue"
    session = MltProjectCompiler(preview_width=320).compile(loaded)
    try:
        assert session.info.total_frames == 30
        packet = session.render(15)
        assert (packet.width, packet.height) == (320, 180)
        red, green, blue = packet.rgba[0], packet.rgba[1], packet.rgba[2]
        assert blue > red and blue > green
    finally:
        session.close()
