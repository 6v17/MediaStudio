"""Pure G5.2.4.2 Windows path-permission semantics tests."""
from __future__ import annotations

import os
import importlib.util
import json
from pathlib import Path
import pytest

from mediastudio.engines.mlt.pcm_runtime_permissions import (
    AccessState, DeploymentPermissionModel, DirectoryComponent,
    FILE_MUTATION_RIGHTS, DIR_MUTATION_RIGHTS, PARENT_CREATE_RIGHTS,
    RightObservation, evaluate_runtime_deployment,
)
from mediastudio.engines.mlt.pcm_runtime_identity import (
    capture_runtime_closure, check_runtime_deployment_readonly_for_current_user,
)


ROOT = "C:\\"
ANCESTORS = [
    ROOT, "C:\\Users", "C:\\Users\\runner", "C:\\Users\\runner\\AppData",
    "C:\\Users\\runner\\AppData\\Local", "C:\\Users\\runner\\AppData\\Local\\Programs",
    "C:\\Users\\runner\\AppData\\Local\\Programs\\MediaStudio",
]
CONTAINER = ANCESTORS[-1] + "\\HostRuntime"
BIN = CONTAINER + "\\bin"
CLOSURE_PYTHON = CONTAINER + "\\python"
CLOSURE_FILES = (CLOSURE_PYTHON + "\\python.exe", BIN + "\\ffplay.exe")
ANCESTOR_CREATE = ("add_file", "add_subdirectory")
ANCESTOR_REQUIRED = ("write_dac", "write_owner", "delete_child", "delete")


def _denied() -> RightObservation:
    return RightObservation(AccessState.DENIED)


def _model() -> DeploymentPermissionModel:
    return DeploymentPermissionModel(
        closure_files=CLOSURE_FILES,
        closure_dirs=(CLOSURE_PYTHON,),
        execution_container_dirs=(CONTAINER, BIN),
        ancestor_directories=tuple(
            DirectoryComponent(path=path, parent=(None if i == 0 else ANCESTORS[i - 1]))
            for i, path in enumerate(ANCESTORS)),
    )


def _baseline() -> dict[str, dict[str, RightObservation]]:
    observations: dict[str, dict[str, RightObservation]] = {}
    for path in _model().closure_files:
        observations[path] = {right: _denied() for right in FILE_MUTATION_RIGHTS}
    for path in _model().closure_dirs + _model().execution_container_dirs:
        observations[path] = {right: _denied() for right in DIR_MUTATION_RIGHTS}
    for path in ANCESTORS:
        observations[path] = {
            right: _denied() for right in (*ANCESTOR_REQUIRED, *PARENT_CREATE_RIGHTS)}
    return observations


def _allow(observations, path, right):
    observations[path][right] = RightObservation(AccessState.ALLOWED)


def _unknown(observations, path, right, error=32):
    observations[path][right] = RightObservation(AccessState.UNKNOWN, error)


def _evaluate(observations):
    return evaluate_runtime_deployment(_model(), observations)


def test_read_only_baseline_passes():
    decision = _evaluate(_baseline())
    assert decision.ok is True
    assert decision.violations == ()
    assert decision.rename_replace_risks == ()


def test_far_ancestor_create_only_permissions_do_not_block():
    observations = _baseline()
    for path in ANCESTORS:
        for right in ANCESTOR_CREATE:
            _allow(observations, path, right)
    # write attributes on a far ancestor are likewise not path replacement.
    observations[ROOT]["write_attributes"] = RightObservation(AccessState.ALLOWED)
    decision = _evaluate(observations)
    assert decision.ok is True
    assert decision.rename_replace_risks == ()


def test_volume_root_self_delete_is_recorded_not_treated_as_grant_or_denial():
    observations = _baseline()
    _unknown(observations, ROOT, "delete", error=32)
    decision = _evaluate(observations)
    assert decision.ok is True
    assert any("volume_root_self_delete_not_an_authorization_input" in note and "error=32" in note
               for note in decision.notes)

    observations = _baseline()
    _allow(observations, ROOT, "delete")
    decision = _evaluate(observations)
    assert decision.ok is True
    assert any("volume_root_self_delete_not_an_authorization_input" in note and "allowed" in note
               for note in decision.notes)


@pytest.mark.parametrize("right", ["delete_child", "write_dac", "write_owner"])
def test_volume_root_other_dangerous_rights_are_strict(right):
    observations = _baseline()
    _allow(observations, ROOT, right)
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(v.path == ROOT and v.right == right for v in decision.violations)


def test_volume_root_unknown_dangerous_right_fails_closed():
    observations = _baseline()
    _unknown(observations, ROOT, "delete_child", error=32)
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(v.path == ROOT and v.right.startswith("cannot_confirm:delete_child")
               for v in decision.violations)


@pytest.mark.parametrize("right", ["file_write_data", "delete", "write_dac", "write_owner"])
def test_closure_file_mutations_rejected(right):
    observations = _baseline()
    _allow(observations, CLOSURE_FILES[0], right)
    assert _evaluate(observations).ok is False


@pytest.mark.parametrize("path,right", [
    (CLOSURE_PYTHON, "add_file"), (CLOSURE_PYTHON, "write_attributes"),
    (CONTAINER, "add_file"), (CONTAINER, "delete"), (BIN, "write_dac"),
    (BIN, "add_subdirectory"),
])
def test_closure_and_execution_container_mutations_rejected(path, right):
    observations = _baseline()
    _allow(observations, path, right)
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(v.path == path and v.right == right for v in decision.violations)


def test_component_delete_is_rejected():
    observations = _baseline()
    target = ANCESTORS[4]  # AppData
    _allow(observations, target, "delete")
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(v.path == target and v.right == "delete" for v in decision.violations)
    assert decision.rename_replace_risks == ()


def test_parent_delete_child_is_rejected():
    observations = _baseline()
    parent = ANCESTORS[5]  # Programs
    _allow(observations, parent, "delete_child")
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(v.path == parent and v.right == "delete_child" for v in decision.violations)


def test_rename_replace_risk_requires_delete_authority_and_parent_create():
    target = ANCESTORS[4]  # AppData; direct parent is ANCESTORS[3]
    parent = ANCESTORS[3]
    observations = _baseline()
    _allow(observations, target, "delete")
    _allow(observations, parent, "add_file")
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(r.path == target and r.right == "rename_or_replace"
               for r in decision.rename_replace_risks)
    # Create alone is not a replacement capability.
    observations = _baseline()
    _allow(observations, parent, "add_file")
    assert _evaluate(observations).ok is True
    # Delete alone is still rejected (deletion), but not classified as rename.
    observations = _baseline()
    _allow(observations, target, "delete")
    decision = _evaluate(observations)
    assert decision.ok is False and decision.rename_replace_risks == ()


def test_parent_delete_child_plus_parent_create_is_rename_replace_risk():
    target = ANCESTORS[4]
    parent = ANCESTORS[3]
    observations = _baseline()
    _allow(observations, parent, "delete_child")
    _allow(observations, parent, "add_subdirectory")
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(v.path == parent and v.right == "delete_child" for v in decision.violations)
    assert any(r.path == target and r.right == "rename_or_replace"
               for r in decision.rename_replace_risks)


@pytest.mark.parametrize("path,right", [
    (ANCESTORS[2], "write_dac"), (ANCESTORS[4], "write_owner"),
    (CLOSURE_PYTHON, "write_owner"), (BIN, "write_dac"),
])
def test_write_dac_and_write_owner_stay_strict_everywhere(path, right):
    observations = _baseline()
    _allow(observations, path, right)
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(v.path == path and v.right == right for v in decision.violations)


def test_unknown_relevant_rights_fail_closed_but_irrelevant_create_unknown_does_not():
    observations = _baseline()
    _unknown(observations, ANCESTORS[3], "delete_child", error=32)
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(v.right.startswith("cannot_confirm:delete_child") for v in decision.violations)

    observations = _baseline()
    for path in ANCESTORS:
        for right in ANCESTOR_CREATE:
            _unknown(observations, path, right, error=32)
    assert _evaluate(observations).ok is True

    observations = _baseline()
    del observations[ANCESTORS[4]]["delete"]
    decision = _evaluate(observations)
    assert decision.ok is False
    assert any(v.path == ANCESTORS[4] and v.right.startswith("cannot_confirm:delete")
               for v in decision.violations)


@pytest.mark.skipif(os.name != "nt", reason="Windows effective-rights collector")
def test_windows_collector_reports_path_policy_and_volume_root_note(tmp_path: Path):
    runtime = tmp_path / "runtime"; runtime.mkdir()
    (runtime / "sentinel.bin").write_bytes(b"x")
    python_home = tmp_path / "python_home"; python_home.mkdir()
    python_exe = python_home / "python.exe"; python_exe.write_bytes(b"x")
    site = tmp_path / "site-packages"; site.mkdir()
    source = tmp_path / "worker_source"; source.mkdir()
    probe = tmp_path / "ffprobe.exe"; probe.write_bytes(b"x")
    play = tmp_path / "ffplay.exe"; play.write_bytes(b"x")
    closure = capture_runtime_closure(
        runtime_root=runtime, python_executable=python_exe,
        python_home=python_home, site_packages=site, source_root=source,
        ffprobe_path=probe, ffplay_path=play,
    )
    result = check_runtime_deployment_readonly_for_current_user(closure)
    assert result.notes
    assert result.notes[0] == "permission policy: g52.4.2-windows-path-components-v1"
    assert any(note.startswith("execution_containers=") and "ancestor_components=" in note
               for note in result.notes)
    assert any(
        note.startswith("volume_root_self_delete_not_an_authorization_input:")
        or note.startswith("volume_root_self_delete_not_probed:")
        for note in result.notes)


def test_recorded_acl_semantics_probe_satisfies_semantic_assertions():
    root = Path(__file__).resolve().parents[1]
    evidence = json.loads(
        (root / "docs/evidence/m2_g52_4_1_windows_acl_semantics.json").read_text(encoding="utf-8"))
    script = root / "scripts/probe_g52_4_1_acl_semantics.py"
    spec = importlib.util.spec_from_file_location("acl_semantics_probe", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    expectations = module.semantic_expectations(evidence["raw_probe_result"])
    assert expectations and all(expectations.values()), expectations
