"""Real standalone-runtime artifact and contract fixtures for PCM launch tests.

The artifact is built from the current source wheel using the existing G5.1
prototype builder. It lives in ignored .cache and is rebuilt when source
inputs change. This is test support, not production installation code.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


REPO = Path(__file__).resolve().parents[1]
CACHE = REPO / ".cache"
ARTIFACT_ROOT = CACHE / "g5_1_standalone_test_runtime"
_EVIDENCE = CACHE / "g5_1_standalone_test_evidence.json"
_MANIFEST_EVIDENCE = CACHE / "g5_1_standalone_test_manifest.json"
_STAMP = CACHE / "g5_1_standalone_test_runtime.stamp.json"
_BUILDER = REPO / "scripts" / "g51_standalone_prototype.py"
_LOAD_PROBE = REPO / "scripts" / "g51_standalone_load_probe.py"


def _source_fingerprint() -> str:
    digest = hashlib.sha256()
    files = [REPO / "pyproject.toml", _BUILDER, _LOAD_PROBE]
    files.extend(sorted((REPO / "src" / "mediastudio").rglob("*.py")))
    for path in files:
        digest.update(path.relative_to(REPO).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _artifact_is_current(fingerprint: str) -> bool:
    try:
        stamp = json.loads(_STAMP.read_text(encoding="utf-8"))
        return (
            stamp.get("source_fingerprint") == fingerprint
            and (ARTIFACT_ROOT / "deployment-manifest.json").is_file()
            and (ARTIFACT_ROOT / "python" / "python.exe").is_file()
        )
    except (OSError, ValueError):
        return False


def _select_deployment_runtime() -> None:
    # The Authorizer's existing active-runtime pin compares against
    # RuntimeLayout.default(). Selecting the standalone runtime here is the
    # deployment-side runtime selection, not a bypass of the identity check.
    os.environ["MEDIASTUDIO_RUNTIME_DIR"] = str(ARTIFACT_ROOT / "runtime")


@lru_cache(maxsize=1)
def ensure_standalone_runtime() -> Path:
    """Build once per pytest process when source inputs changed."""
    fingerprint = _source_fingerprint()
    if not _artifact_is_current(fingerprint):
        CACHE.mkdir(parents=True, exist_ok=True)
        completed = subprocess.run(
            [sys.executable, "-B", str(_BUILDER),
             "--root", str(ARTIFACT_ROOT),
             "--evidence", str(_EVIDENCE),
             "--manifest-evidence", str(_MANIFEST_EVIDENCE)],
            cwd=str(REPO), capture_output=True, text=True, timeout=300, check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                "test standalone runtime build failed rc="
                f"{completed.returncode}: {completed.stderr[-2000:]} {completed.stdout[-2000:]}"
            )
        _STAMP.write_text(json.dumps({
            "schema": "mediastudio.g51.test-runtime-stamp.v1",
            "source_fingerprint": fingerprint,
            "artifact_root": str(ARTIFACT_ROOT),
        }), encoding="utf-8")
    _select_deployment_runtime()
    return ARTIFACT_ROOT


@lru_cache(maxsize=1)
def get_standalone_launch():
    from mediastudio.engines.mlt.pcm_worker_launch import PCMWorkerLaunch
    root = ensure_standalone_runtime()
    return PCMWorkerLaunch(
        deployment_root=root,
        python_executable=root / "python" / "python.exe",
        runtime_root=root / "runtime",
        ffplay_path=root / "bin" / "ffplay.exe",
        ffprobe_path=root / "bin" / "ffprobe.exe",
    )


@lru_cache(maxsize=1)
def get_standalone_closure():
    from mediastudio.engines.mlt.pcm_worker_launch import capture_standalone_runtime_closure
    return capture_standalone_runtime_closure(ensure_standalone_runtime())


@lru_cache(maxsize=1)
def get_standalone_playback_closure():
    """Closure for real Authorizer/Playback tests (captured after build)."""
    closure = get_standalone_closure()
    _select_deployment_runtime()
    return closure


__all__ = [
    "ARTIFACT_ROOT", "ensure_standalone_runtime", "get_standalone_closure",
    "get_standalone_launch", "get_standalone_playback_closure",
]
