"""G5.4 narrow admission eligibility tests (E05/E10)."""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import subprocess

import pytest

from mediastudio.engines.mlt import pcm_authorization
from mediastudio.engines.mlt.pcm_authorization import PCMDenialCode
from mediastudio.engines.mlt.pcm_runtime_eligibility import (
    RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED,
    RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED,
    ReparseObservation,
    VolumeObservation,
    assess_deployment_eligibility,
    assess_runtime_closure_eligibility,
    evaluate_eligibility_observations,
    lexical_windows_absolute,
)
from mediastudio.engines.mlt.pcm_runtime_identity import RuntimeClosure, RuntimeRootSpec
from mediastudio.engines.mlt.pcm_worker_launch import (
    PCMWorkerLaunchError,
    capture_standalone_runtime_closure,
)


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows eligibility probes")


def test_lexical_absolute_path_preserves_original_components_without_resolving():
    parsed = lexical_windows_absolute(r"C:\Deploy\Runtime")
    assert parsed.absolute == r"C:\Deploy\Runtime"
    assert parsed.components == ("C:\\", r"C:\Deploy", r"C:\Deploy\Runtime")
    root = lexical_windows_absolute("C:\\")
    assert root.absolute == "C:\\"
    assert root.components == ("C:\\",)


@pytest.mark.parametrize("raw,code", [
    (r"relative\deploy", RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED),
    ("C:relative", RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED),
    (r"C:\deploy\.\hidden", RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED),
    (r"C:\deploy\..\hidden", RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED),
    (r"\\?\C:\deploy", RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED),
    (r"\\localhost\C$\deploy", RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED),
])
def test_lexical_rejects_unsupported_namespace_and_traversal(raw, code):
    with pytest.raises(Exception) as raised:
        lexical_windows_absolute(raw)
    assert getattr(raised.value, "code", None) == code


def test_pure_evaluator_only_accepts_local_fixed_ntfs_and_clean_observations():
    good_volume = VolumeObservation(True, "local fixed NTFS", 3, "NTFS", r"\Device\HarddiskVolume3")
    good = ReparseObservation(r"C:\a", True, "clean")
    bad_path = ReparseObservation(r"C:\a\b", False, "reparse", "junction")
    assert evaluate_eligibility_observations(good_volume, [good]).ok is True
    decision = evaluate_eligibility_observations(good_volume, [good, bad_path])
    assert decision.ok is False and decision.code == RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
    assert decision.path == r"C:\a\b"
    unsupported = VolumeObservation(False, "drive_type=4", 4)
    decision = evaluate_eligibility_observations(unsupported, [good])
    assert decision.ok is False and decision.code == RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED
    # A clean volume or path is never sufficient if a later observation is unknown.
    unknown = ReparseObservation(r"C:\a\unknown", False, "error", "access denied")
    assert evaluate_eligibility_observations(good_volume, [good, unknown]).ok is False


def _mini_closure(root: Path, *, create: bool = True) -> RuntimeClosure:
    if create:
        (root / "python").mkdir(parents=True)
        (root / "runtime").mkdir()
        (root / "bin").mkdir()
        (root / "python" / "python.exe").write_bytes(b"fake python")
        (root / "python" / "Lib" / "site-packages" / "mediastudio").mkdir(parents=True)
        (root / "runtime" / "plugin.txt").write_text("runtime", encoding="utf-8")
        (root / "bin" / "ffprobe.exe").write_bytes(b"fake ffprobe")
        (root / "bin" / "ffplay.exe").write_bytes(b"fake ffplay")
    roots = (
        RuntimeRootSpec("python_runtime", str(root / "python"), "tree"),
        RuntimeRootSpec("mlt_runtime", str(root / "runtime"), "tree"),
        RuntimeRootSpec("ffprobe", str(root / "bin" / "ffprobe.exe"), "file"),
        RuntimeRootSpec("ffplay", str(root / "bin" / "ffplay.exe"), "file"),
    )
    return RuntimeClosure(
        manifest_sha256="", file_count=0, total_bytes=0, roots=roots,
        runtime_root=str(root / "runtime"), python_executable=str(root / "python" / "python.exe"),
        ffprobe_path=str(root / "bin" / "ffprobe.exe"), ffplay_path=str(root / "bin" / "ffplay.exe"),
        deployment_root=str(root),
    )


def _junction(link: Path, target: Path) -> None:
    completed = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(target)],
                               capture_output=True, text=True)
    if completed.returncode != 0:
        pytest.skip(f"junction creation unavailable: {completed.stderr}")


def _remove_junction(link: Path) -> None:
    subprocess.run(["cmd.exe", "/c", "rmdir", str(link)], capture_output=True, text=True)


def test_real_windows_positive_eligibility_and_capture(tmp_path: Path):
    root = tmp_path / "deployment"
    closure = _mini_closure(root)
    assert assess_deployment_eligibility(root).ok is True
    decision = assess_runtime_closure_eligibility(closure)
    assert decision.ok is True, decision.message
    # The real capture factory also accepts the clean local fixed NTFS tree.
    captured = capture_standalone_runtime_closure(root)
    assert captured.deployment_root == str(root)


def test_real_unc_is_rejected_as_volume_not_supported_before_capture(tmp_path: Path):
    decision = assess_deployment_eligibility(r"\\localhost\C$\Windows\System32")
    assert decision.ok is False
    assert decision.code == RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED
    with pytest.raises(PCMWorkerLaunchError) as raised:
        capture_standalone_runtime_closure(r"\\localhost\C$\Windows\System32")
    assert raised.value.code == RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED


def test_root_junction_rejected_before_capture_and_by_closure_gate(tmp_path: Path):
    target = tmp_path / "clean"
    _mini_closure(target)
    link = tmp_path / "root_link"
    _junction(link, target)
    try:
        with pytest.raises(PCMWorkerLaunchError) as raised:
            capture_standalone_runtime_closure(link)
        assert raised.value.code == RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
        linked_closure = _mini_closure(link, create=False)
        decision = assess_runtime_closure_eligibility(linked_closure)
        assert decision.ok is False and decision.code == RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
    finally:
        _remove_junction(link)


def test_ancestor_junction_rejected_using_lexical_path_not_resolved_target(tmp_path: Path):
    base = tmp_path / "base"
    root = base / "deployment"
    _mini_closure(root)
    links = tmp_path / "links"
    links.mkdir()
    ancestor = links / "ancestor_link"
    _junction(ancestor, base)
    try:
        via_junction = ancestor / "deployment"
        decision = assess_deployment_eligibility(via_junction)
        assert decision.ok is False and decision.code == RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
        closure = _mini_closure(via_junction, create=False)
        decision = assess_runtime_closure_eligibility(closure)
        assert decision.ok is False and decision.code == RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
    finally:
        _remove_junction(ancestor)


def test_tree_root_and_entry_junction_rejected(tmp_path: Path):
    root = tmp_path / "deployment"
    closure = _mini_closure(root)
    target = tmp_path / "runtime_real"
    target.mkdir()
    (target / "plugin.txt").write_text("runtime", encoding="utf-8")
    (root / "runtime" / "plugin.txt").unlink()
    (root / "runtime").rmdir()
    _junction(root / "runtime", target)
    try:
        decision = assess_runtime_closure_eligibility(closure)
        assert decision.ok is False and decision.code == RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
    finally:
        _remove_junction(root / "runtime")
        (root / "runtime").mkdir()
    entry_target = tmp_path / "entry_target"
    entry_target.mkdir()
    _junction(root / "python" / "linked_entry", entry_target)
    try:
        decision = assess_runtime_closure_eligibility(closure)
        assert decision.ok is False and decision.code == RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
    finally:
        _remove_junction(root / "python" / "linked_entry")


def test_authorizer_environment_gate_runs_before_hash_and_maps_stable_codes(tmp_path: Path, monkeypatch):
    root = tmp_path / "deployment"
    closure = _mini_closure(root)
    def fail_if_hashed(self):
        raise AssertionError("closure.verify must not run before the eligibility gate")
    monkeypatch.setattr(type(closure), "verify", fail_if_hashed)
    unc = replace(closure, deployment_root=r"\\localhost\C$\Windows")
    with pytest.raises(pcm_authorization._Deny) as raised:
        pcm_authorization._validate_environment(unc)
    assert raised.value.code is PCMDenialCode.RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED
    link = tmp_path / "root_link"
    _junction(link, root)
    try:
        reparse = replace(closure, deployment_root=str(link))
        with pytest.raises(pcm_authorization._Deny) as raised:
            pcm_authorization._validate_environment(reparse)
        assert raised.value.code is PCMDenialCode.RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
    finally:
        _remove_junction(link)


def test_acl_denied_ancestor_junction_fallback_rejects_final_path_mismatch(tmp_path: Path, monkeypatch):
    """The ACL-denied ancestor fallback must not become a reparse bypass."""
    from mediastudio.engines.mlt import pcm_runtime_eligibility as eligibility
    base = tmp_path / "base"
    root = base / "deployment"
    _mini_closure(root)
    links = tmp_path / "links"
    links.mkdir()
    ancestor = links / "ancestor_link"
    _junction(ancestor, base)
    original_probe = eligibility.probe_reparse_component
    def denied_for_ancestor(path: str, *, expect_directory: bool | None):
        if os.path.normcase(os.path.normpath(path)) == os.path.normcase(str(ancestor)):
            return ReparseObservation(str(ancestor), False, "access_denied",
                                      "simulated ACL-denied ancestor attribute read")
        return original_probe(path, expect_directory=expect_directory)
    monkeypatch.setattr(eligibility, "probe_reparse_component", denied_for_ancestor)
    try:
        via_junction = ancestor / "deployment"
        decision = eligibility.assess_deployment_eligibility(via_junction)
        assert decision.ok is False
        assert decision.code == RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
        assert decision.ancestor_final_path_fallback == (str(ancestor),)
        assert "final path differs from lexical path" in decision.message or "not eligible" in decision.message
    finally:
        _remove_junction(ancestor)
