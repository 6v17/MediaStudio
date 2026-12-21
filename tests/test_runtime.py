from __future__ import annotations

from pathlib import Path

from mediastudio.engines.mlt.runtime import (
    REQUIRED_SERVICES,
    initialize_mlt,
    runtime_info,
    service_names,
)


def test_runtime_evidence_is_complete() -> None:
    info = runtime_info()
    assert info.ok, info.missing_requirements
    assert info.platform == "Windows"
    assert info.machine.lower() in {"amd64", "x86_64"}
    assert info.python_version.startswith("3.11")
    assert info.runtime_version == "7.43.0"
    assert info.binding_header_version == "7.42.0"
    assert info.missing_requirements == []
    assert info.service_counts == {
        "producers": 19,
        "transitions": 5,
        "filters": 347,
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

