from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from mediastudio.engines.mlt.runtime import (
    MltRuntimeUnavailable,
    RuntimeLayout,
    RUNTIME_VERSION,
    REQUIRED_SERVICES,
    initialize_mlt,
    prepare_environment,
    runtime_info,
    service_names,
)


def test_ffmpeg_warnings_from_mlt_stay_off_stderr(capfd) -> None:
    """MLT lowers FFmpeg's log level to warning on the first open in a process; its messages must not reach stderr."""
    import ctypes
    import os

    layout = RuntimeLayout.default()
    initialize_mlt(layout)
    libraries = (
        sorted(layout.bin_dir.glob("avutil-*.dll"))
        if os.name == "nt"
        else sorted(layout.bin_dir.glob("libavutil.so*"))
    )
    if not libraries:
        pytest.skip("no avutil library beside the runtime")
    library = ctypes.CDLL(str(libraries[0]))
    library.av_log_set_level.argtypes = [ctypes.c_int]
    library.av_log_set_level(32)                        # what FFmpeg starts at before a producer lowers it
    library.av_log.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
    library.av_log.restype = None
    capfd.readouterr()
    library.av_log(None, 24, b"UDTA parsing failed retrying raw")
    assert "UDTA" not in capfd.readouterr().err


def _avutil():
    import os

    layout = RuntimeLayout.default()
    libraries = (
        sorted(layout.bin_dir.glob("avutil-*.dll"))
        if os.name == "nt"
        else sorted(layout.bin_dir.glob("libavutil.so*"))
    )
    return layout, (str(libraries[0]) if libraries else "")


def test_the_log_hook_drops_a_message_without_entering_python_where_it_can() -> None:
    """Every message goes to the hook whatever its level; a Python one is what made opening MP4s slow."""
    import ctypes
    import os

    from mediastudio.engines.mlt import runtime

    initialize_mlt()
    _layout, library_path = _avutil()
    if not library_path:
        pytest.skip("no avutil library beside the runtime")
    library, callback = runtime._FFMPEG_LOG_TOKEN
    library.av_log_get_level.argtypes = []
    library.av_log_get_level.restype = ctypes.c_int
    level_before = library.av_log_get_level()
    if os.name == "nt" and ctypes.sizeof(ctypes.c_void_p) == 8:
        assert runtime.ffmpeg_log_hook() == "native"
    else:
        assert runtime.ffmpeg_log_hook() == "python"
    # Called the way FFmpeg calls it, four arguments: it returns, and nothing else happens.
    callback(None, 56, b"AVIndex mstream:0, sample: 34046", None)
    callback(None, 16, b"could not read anything", None)
    assert library.av_log_get_level() == level_before
    assert library.av_log_set_callback.argtypes[0] is type(callback)



def test_runtime_evidence_is_complete() -> None:
    info = runtime_info()
    assert info.ok, info.missing_requirements
    assert info.platform == "Windows"
    assert info.machine.lower() in {"amd64", "x86_64"}
    # 3.11 is the platform the runtime lock was taken on; the binding is also built for 3.12.
    assert info.python_version.startswith(("3.11", "3.12"))
    assert info.runtime_version == "7.42.0"
    assert info.binding_header_version == "7.42.0"
    assert info.declared_mlt_version == "7.42.0"
    assert info.versions_aligned is True
    assert info.runtime_package_version == "7.42.0-3"
    assert info.runtime_package_versions["mingw-w64-ucrt-x86_64-ffmpeg"] == "9.1-3"
    assert RUNTIME_VERSION == "7.42.0"
    assert len(info.verified_artifact_hashes) == 8
    assert all(len(value) == 64 for value in info.verified_artifact_hashes.values())
    assert any(key.endswith("bin/libmlt-7.dll") for key in info.verified_artifact_hashes)
    assert any(key.endswith("python/_mlt7.pyd") for key in info.verified_artifact_hashes)
    assert info.missing_requirements == []
    assert info.service_counts == {
        "producers": 19,
        "transitions": 5,
        "filters": 375,
        "consumers": 4,
    }
    for kind, wanted in REQUIRED_SERVICES.items():
        for service in wanted:
            assert info.required_services[f"{kind}:{service}"] is True
    assert info.binding_path.lower().endswith("_mlt7.pyd")
    assert Path(info.binding_path).is_file()


def test_minimal_module_set_has_affine_but_not_a_second_qt_plugin() -> None:
    mlt, repository = initialize_mlt()
    transitions = service_names(mlt, repository, "transitions")
    assert "affine" in transitions
    assert "composite" in transitions
    assert "qtblend" not in transitions

    layout_modules = Path(runtime_info().modules_dir)
    assert sorted(path.name.lower() for path in layout_modules.glob("*.dll")) == [
        "libmltavformat.dll",
        "libmltcore.dll",
        "libmltplus.dll",
    ]


class _FakeLayout:
    """Enough RuntimeLayout surface to exercise fail-closed manifest checks."""

    def __init__(self, root: Path, manifest: dict) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.manifest_path = root / "runtime-manifest.json"
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.mlt_dir = root / "mlt-7.42.0"
        self.bin_dir = self.mlt_dir / "bin"
        self.modules_dir = self.mlt_dir / "modules"
        self.data_dir = self.mlt_dir / "share" / "mlt"
        self.python_dir = root / "python"


def test_gate_fails_closed_on_version_mismatch_or_hash_mismatch(tmp_path: Path) -> None:
    mlt, repository = initialize_mlt()
    actual_info = runtime_info()
    good_manifest = json.loads(Path(actual_info.manifest_path).read_text(encoding="utf-8"))

    # Version mismatch: binding and loaded runtime are 7.42.0, manifest claims 7.43.0.
    mismatched = dict(good_manifest)
    mismatched["mlt_version"] = "7.43.0"
    info = runtime_info(_FakeLayout(tmp_path / "version", mismatched), mlt=mlt, repository=repository)
    assert not info.ok
    assert info.versions_aligned is False
    assert any(issue.startswith("version:") for issue in info.missing_requirements)

    # Hash mismatch: manifest lists an artifact whose bytes do not match its sealed hash.
    root = tmp_path / "hash"
    root.mkdir()
    (root / "tampered.dll").write_bytes(b"not the sealed bytes")
    tampered = dict(good_manifest)
    tampered["artifacts"] = {"tampered.dll": "0" * 64}
    info = runtime_info(_FakeLayout(root, tampered), mlt=mlt, repository=repository)
    assert info.versions_aligned is True
    assert not info.ok
    assert "hash:tampered.dll" in info.missing_requirements
    assert info.verified_artifact_hashes == {
        "tampered.dll": hashlib.sha256(b"not the sealed bytes").hexdigest()
    }


def test_default_deployment_has_required_filter_affine_data_file() -> None:
    layout = RuntimeLayout.default()
    filter_path = layout.data_dir / "plus" / "filter_affine.yml"
    assert filter_path.is_file()
    assert str(filter_path) not in layout.missing_paths()
    assert layout.missing_paths() == []


def test_missing_filter_affine_is_reported_and_blocks_prepare_environment(tmp_path: Path) -> None:
    layout = RuntimeLayout(tmp_path)
    for required in [
        layout.bin_dir / "libmlt-7.dll",
        layout.bin_dir / "melt.exe",
        layout.data_dir / "plus" / "transition_affine.yml",
        layout.modules_dir / "libmltcore.dll",
        layout.modules_dir / "libmltavformat.dll",
        layout.modules_dir / "libmltplus.dll",
        layout.python_dir / "mlt7.py",
        layout.python_dir / "_mlt7.pyd",
        layout.manifest_path,
    ]:
        required.parent.mkdir(parents=True, exist_ok=True)
        required.write_bytes(b"placeholder")
    filter_path = layout.data_dir / "plus" / "filter_affine.yml"
    assert layout.missing_paths() == [str(filter_path)]
    with pytest.raises(MltRuntimeUnavailable) as raised:
        prepare_environment(layout)
    assert str(filter_path) in str(raised.value)
    filter_path.write_text("placeholder filter descriptor\n", encoding="utf-8")
    assert layout.missing_paths() == []
