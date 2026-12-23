"""Regression guard for the ffplay module trust classification probe."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _probe():
    spec = importlib.util.spec_from_file_location(
        "probe_m2_ffplay_trust_boundary", ROOT / "scripts" / "probe_m2_ffplay_trust_boundary.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("signer", [
    "CN=Contoso Audio Runtime, O=Contoso Ltd, C=US",
])
def test_valid_third_party_signature_is_classified_but_not_trusted(signer):
    probe = _probe()
    category = probe.classify_module(
        path=r"C:\third-party\contoso-audio.dll", ffplay_path=r"C:\runtime\ffplay.exe",
        signature_status="Valid", signer=signer,
    )
    assert category == "third_party_validly_signed"
    assert category not in probe.ALLOWED_TRUST_CATEGORIES
    unexpected = probe.unexpected_trust_boundary_modules([
        {"path": r"C:\Windows\System32\kernel32.dll", "category": "microsoft_windows_os_component"},
        {"path": r"C:\third-party\contoso-audio.dll", "category": category},
    ])
    assert [item["path"] for item in unexpected] == [r"C:\third-party\contoso-audio.dll"]


@pytest.mark.parametrize("signer,category", [
    ("CN=Microsoft Corporation, O=Microsoft Corporation, C=US", "microsoft_signed_not_windows_os"),
    ("CN=Contoso Audio Runtime, O=Contoso Ltd, C=US", "third_party_validly_signed"),
    ("", "unsigned_or_signature_not_valid"),
])
def test_non_allowlisted_categories_cannot_pass(signer, category):
    probe = _probe()
    actual = probe.classify_module(
        path=r"C:\third-party\contoso-audio.dll", ffplay_path=r"C:\runtime\ffplay.exe",
        signature_status="Valid" if signer else "NotSigned", signer=signer,
    )
    assert actual == category
    assert actual not in probe.ALLOWED_TRUST_CATEGORIES
    assert probe.unexpected_trust_boundary_modules([{"path": r"C:\third-party\contoso-audio.dll", "category": actual}])


def test_allowed_categories_are_exactly_windows_os_whcp_and_pinned_ffplay():
    probe = _probe()
    assert probe.ALLOWED_TRUST_CATEGORIES == frozenset({
        "microsoft_windows_os_component",
        "whcp_signed_platform_driver_runtime",
        "pinned_ffplay_executable",
    })
    assert probe.unexpected_trust_boundary_modules([
        {"path": "a", "category": "microsoft_windows_os_component"},
        {"path": "b", "category": "whcp_signed_platform_driver_runtime"},
        {"path": "c", "category": "pinned_ffplay_executable"},
    ]) == []
