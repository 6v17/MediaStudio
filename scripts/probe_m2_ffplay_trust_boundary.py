#!/usr/bin/env python3
"""Sample ffplay loaded-module trust boundary while actually decoding PCM."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import wave


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "evidence" / "m2_ffplay_trust_boundary.json"
ALLOWED_TRUST_CATEGORIES = frozenset({
    "microsoft_windows_os_component",
    "whcp_signed_platform_driver_runtime",
    "pinned_ffplay_executable",
})


def classify_module(*, path: str, ffplay_path: str, signature_status: str | None,
                    signer: str | None) -> str:
    """Classify by identity/signature, never by directory path alone."""
    if os.path.normcase(path) == os.path.normcase(ffplay_path):
        return "pinned_ffplay_executable"
    signer = signer or ""
    if signature_status == "Valid" and signer.startswith("CN=Microsoft Windows, O=Microsoft Corporation"):
        return "microsoft_windows_os_component"
    if signature_status == "Valid" and "Microsoft Windows Hardware Compatibility Publisher" in signer:
        return "whcp_signed_platform_driver_runtime"
    if signature_status == "Valid" and "Microsoft Corporation" in signer:
        return "microsoft_signed_not_windows_os"
    if signature_status == "Valid":
        return "third_party_validly_signed"
    return "unsigned_or_signature_not_valid"


def unexpected_trust_boundary_modules(module_records: list[dict]) -> list[dict]:
    """Anything outside the three explicit trusted categories fails by default."""
    return [module for module in module_records
            if module.get("category") not in ALLOWED_TRUST_CATEGORIES]


def _modules(pid: int) -> list[str]:
    ps = f"(Get-Process -Id {pid} -ErrorAction Stop).Modules | ForEach-Object {{ $_.FileName }}"
    done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if done.returncode != 0:
        raise RuntimeError(f"module query failed: {done.stderr[:300]}")
    return [line.strip() for line in done.stdout.splitlines() if line.strip()]


def _wav_bytes(seconds: float = 3.0) -> bytes:
    n = int(48_000 * seconds)
    # Low-level stereo 48 kHz s16 tone (safe, quick to generate).
    import math
    import array
    data = array.array("h")
    for i in range(n):
        value = int(1200 * math.sin(2 * math.pi * 440 * i / 48_000))
        data.append(value); data.append(value)
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48_000)
        w.writeframes(data.tobytes())
    return bio.getvalue()


def _signature_records(paths: list[str]) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="m2-sig-", dir=str(ROOT / ".cache")) as td:
        input_path = Path(td) / "paths.json"
        input_path.write_text(json.dumps(paths), encoding="utf-8")
        ps = (
            "$paths=Get-Content -LiteralPath $env:M2_SIG_PATHS -Raw -Encoding UTF8 | ConvertFrom-Json; "
            "$out=@(); foreach($p in $paths){ "
            "$s=Get-AuthenticodeSignature -LiteralPath $p; $v=(Get-Item -LiteralPath $p).VersionInfo; "
            "$out += [pscustomobject]@{path=$p; status=$s.Status.ToString(); "
            "signer=$(if($s.SignerCertificate){$s.SignerCertificate.Subject}else{$null}); "
            "company=$v.CompanyName; product=$v.ProductName; file_version=$v.FileVersion} }; "
            "$out | ConvertTo-Json -Depth 4 -Compress"
        )
        env = os.environ.copy(); env["M2_SIG_PATHS"] = str(input_path)
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=env, timeout=120)
        if done.returncode != 0:
            raise RuntimeError(f"Authenticode query failed: {done.stderr[:500]}")
        return json.loads(done.stdout)


def main() -> int:
    report: dict = {
        "schema": "mediastudio.m2.ffplay-trust-boundary.v1",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "real ffplay: module list while waiting on stdin and during actual PCM playback; Authenticode + SHA256 per module",
        "checks": {}, "failure": None, "all_checks_ok": False,
    }
    try:
        ffplay = Path(shutil.which("ffplay")).resolve()
        report["ffplay_path"] = str(ffplay)
        report["ffplay_sha256"] = hashlib.sha256(ffplay.read_bytes()).hexdigest()
        env = os.environ.copy()
        env.pop("SDL_AUDIODRIVER", None)  # use the actual default audio output for this sampling
        cmd = [str(ffplay), "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit",
               "-i", "pipe:0", "-volume", "1"]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env)
        writer_error = []
        writer_done = threading.Event()
        wav = _wav_bytes(3.0)
        report["pcm_playback"] = {"wav_bytes": len(wav), "seconds": 3.0, "command": cmd,
                                  "SDL_AUDIODRIVER": "unset (default output)"}
        try:
            time.sleep(1.0)
            if proc.poll() is not None:
                raise RuntimeError(f"ffplay exited before PCM input: rc={proc.returncode} {proc.stderr.read().decode('utf-8','replace')[:500]}")
            waiting_modules = _modules(proc.pid)
            report["modules_waiting_for_stdin"] = waiting_modules
            def feed():
                try:
                    proc.stdin.write(wav); proc.stdin.close()
                except BaseException as exc:
                    writer_error.append(f"{type(exc).__name__}: {exc}")
                finally:
                    writer_done.set()
            writer = threading.Thread(target=feed, name="m2-probe-ffplay-writer", daemon=True); writer.start()
            time.sleep(0.8)
            if proc.poll() is not None:
                raise RuntimeError(f"ffplay exited before playback sampling: rc={proc.returncode} {proc.stderr.read().decode('utf-8','replace')[:500]}")
            during_modules = _modules(proc.pid)
            report["modules_during_pcm_playback"] = during_modules
            report["worker_alive_during_sampling"] = proc.poll() is None
            report["writer_progress_bytes_at_sampling"] = reporter_safe(writer_done)
            proc.wait(timeout=20)
            writer.join(timeout=2)
            report["ffplay_returncode"] = proc.returncode
            if proc.returncode != 0:
                raise RuntimeError(f"ffplay playback returned {proc.returncode}: {proc.stderr.read().decode('utf-8','replace')[:500]}")
            report["writer_errors"] = writer_error
            modules = sorted(set(waiting_modules) | set(during_modules), key=lambda s: s.lower())
            report["added_during_playback"] = sorted(set(during_modules) - set(waiting_modules), key=str.lower)
            files = []
            for module in modules:
                p = Path(module)
                files.append({"path": str(p), "sha256": hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None})
            sigs = _signature_records([f["path"] for f in files])
            sig_by_path = {item["path"].lower(): item for item in sigs}
            result = []
            for file in files:
                sig = sig_by_path.get(file["path"].lower(), {})
                signer = sig.get("signer") or ""
                status = sig.get("status")
                category = classify_module(
                    path=file["path"], ffplay_path=str(ffplay),
                    signature_status=status, signer=signer,
                )
                result.append({**file, **{k: sig.get(k) for k in ("status", "signer", "company", "product", "file_version")},
                               "category": category})
            report["modules"] = result
            report["module_count"] = len(result)
            report["category_counts"] = {c: sum(1 for m in result if m["category"] == c)
                                         for c in sorted({m["category"] for m in result})}
            report["allowed_trust_categories"] = sorted(ALLOWED_TRUST_CATEGORIES)
            report["unexpected_trust_boundary_modules"] = unexpected_trust_boundary_modules(result)
            report["non_os_platform_dependencies"] = [
                {k: m.get(k) for k in ("path", "category", "signer", "product", "file_version", "sha256")}
                for m in result if m["category"] != "microsoft_windows_os_component"
            ]
            report["checks"] = {
                "ffplay_actually_received_and_played_pcm": proc.returncode == 0 and len(during_modules) > 5,
                "sample_during_playback_while_alive": bool(report.get("worker_alive_during_sampling")),
                "all_loaded_modules_have_sha256": all(m["sha256"] for m in result),
                "all_non_ffplay_modules_have_valid_authenticode": all(
                    m["status"] == "Valid" for m in result if m["category"] != "pinned_ffplay_executable"),
                "ffplay_pinned_unsigned_hash_identity_recorded": next(
                    m for m in result if m["category"] == "pinned_ffplay_executable")["status"] == "NotSigned",
                "only_allowed_trust_boundary_categories": not report["unexpected_trust_boundary_modules"],
            }
        finally:
            if proc.poll() is None:
                proc.kill(); proc.wait(timeout=5)
            try: proc.stdin.close()
            except Exception: pass
            try: proc.stderr.close()
            except Exception: pass
        report["all_checks_ok"] = all(report["checks"].values())
    except BaseException as exc:
        report["failure"] = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()[-5000:]}
    report["ended_utc"] = datetime.now(timezone.utc).isoformat()
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report.get(k) for k in ("ffplay_path", "ffplay_sha256", "checks", "failure",
                                                 "all_checks_ok", "category_counts", "module_count",
                                                 "added_during_playback", "non_os_platform_dependencies")},
                     ensure_ascii=False, indent=2))
    return 0 if report.get("all_checks_ok") else 1


def reporter_safe(event: threading.Event) -> bool:
    return event.is_set()


if __name__ == "__main__":
    raise SystemExit(main())
