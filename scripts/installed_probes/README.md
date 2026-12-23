# Archived installed-state probes — M2‑RT‑C1

This directory is a **byte-identical archive** of the external installed-state
probe scripts used for the M2‑RT‑C1 result. It is probe/diagnostic material,
not production code. No MediaStudio module or test imports from this directory.

The archived evidence lives in `docs/evidence/m2_rt_c1_*.json`. The script
hashes below match the hashes recorded in those JSON reports.

| Archived file | SHA‑256 |
|---|---|
| `c1_preview_helper.py` | `105b42d6b290e44847744ec8a7a2537432888607793c043f37e7881886f34a79` |
| `m2_rt_c1_wheel_probe.py` | `3008e2ee4a799b2f4c3d15a5d4ada0fc49d6edacd1358bac7412e79c4890e675` |
| `m2_rt_s1_wheel_probe.py` | `491425880cfe9b787b7529a3b84d068be1f71d150f0c72c0a133d85f9e6285b6` |
| `fixtures/c1/bench_12s.project.json` | `73325b3172e80b6f7d100c58ac2dc9889471232d16c560a24008c97475f7aafd` |

`m2_rt_s1_wheel_probe.py` is included because the C1 concurrent orchestrator
invokes it unchanged as the audio participant (the already validated M2‑RT‑S1
driver). `bench_12s.project.json` was copied from the gitignored
`.cache/phase181/projects/` source used by earlier preview benchmarks.

## Important: these scripts expect a deployment root, not this directory

`c1_preview_helper.py` and `m2_rt_c1_wheel_probe.py` derive their paths from
`Path(__file__).resolve().parent`. They therefore must be copied, preserving
their bytes, into the **root** of the external installed deployment directory,
not executed from `scripts/installed_probes`.

Required deployment layout:

```text
<deployment-root>/
  venv/                                  # fresh CPython 3.11 x64 venv, normal wheel installed
    Scripts/python.exe
    Lib/site-packages/mediastudio/       # installed from the built wheel; not editable
  runtime/                               # copy of repository .runtime (MSYS2/MLT 7.42.0)
  temp/                                  # existing writable directory used as explicit TEMP/TMP
  c1_preview_helper.py
  m2_rt_c1_wheel_probe.py
  m2_rt_s1_wheel_probe.py
  fixtures/c1/bench_12s.project.json
  fixtures/c1/assets/v1_base.mp4
  fixtures/c1/assets/a1_blue_440.mp4
```

`assets/v1_base.mp4` and `assets/a1_blue_440.mp4` are unchanged copies of the
tracked files:

- `samples/v1_base.mp4` — SHA‑256 `bcce5e96143c560e1bbff0a98841581f7f1c437cccdc8168635627b92d84b567`
- `samples/phase12/a1_blue_440.mp4` — SHA‑256 `e736162b694833c373e6b1c60531b88ee7a7b0e34665a259f45a3d41468f1d8e`

The wheel, venv, MLT runtime and video copies are deployment inputs and are
not committed here. The `.runtime` directory is gitignored; its existing M2
installed deployment has the pinned MLT runtime. No PySide6/Qt is needed for
these C1 probes: the preview participant is the installed wheel's MLT
`MltProjectSession.render` path, not the product UI.

For `--phase concurrent`, `ffplay.exe` must be on PATH. The measured runs used
Gyan FFmpeg 9.0.1 (`ffplay.exe` SHA‑256
`caf78df19f40fc8002d455d0b33006b8bab11f04470dda7e34b36b9ee64531c2`). The
`preview-only` phase does not invoke ffplay or an audio Worker.

## Environment and commands

The installed-state runs used a process-local, explicit external TEMP/TMP
because the default TEMP path was blocked in that environment. Do not set
`PYTHONPATH` or `PYTHONHOME` to repository source. The Worker is started by
the unchanged production launcher through the installed environment.

```powershell
$root = '<deployment-root>'
$env:MEDIASTUDIO_RUNTIME_DIR = Join-Path $root 'runtime'
$env:TEMP = Join-Path $root 'temp'
$env:TMP = Join-Path $root 'temp'
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
$env:PYTHONNOUSERSITE = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONUTF8 = '1'
$python = Join-Path $root 'venv\Scripts\python.exe'

# 1) Real MLT video preview only (no audio Worker, no ffplay)
& $python (Join-Path $root 'm2_rt_c1_wheel_probe.py') --phase preview-only

# 2) Same preview while the already-validated installed-state S1 audio plays
& $python (Join-Path $root 'm2_rt_c1_wheel_probe.py') --phase concurrent
```

`preview-only` runs `c1_preview_helper.py` and writes
`<root>/m2_rt_c1_preview_only.json`. The concurrent phase requires that
baseline; it runs `m2_rt_s1_wheel_probe.py` as the audio participant, waits
until a new `ffplay.exe` has stayed alive for 1 second (to ignore the
driver's short `ffplay -version` probe), starts the preview helper, and writes:

- `m2_rt_c1_preview_concurrent.json`
- `m2_rt_c1_audio_concurrent.json`
- `m2_rt_c1_result.json`

The summary's raw-path fields name the original external files; the
byte-identical copies are committed under `docs/evidence/` with the same
filenames. `m2_rt_c1_result.json` records raw-file SHA‑256 values and the
baseline/concurrent helper hashes.

## What the archived probe measures

- Preview-only and concurrent: installed wheel `MltProjectCompiler` with
  `preview_width=640`, then 360 targeted 30-fps calls to
  `MltProjectSession.render()`: `seek → get_frame → get_image(RGBA)` on the
  real H.264 `v1_base.mp4` video clip. Per-frame target/start/finish/render-wall
  timestamps and RGBA hashes are recorded.
- Concurrent only: unchanged M2‑RT‑S1 worker → PCM Reader → ffplay, with PCM
  byte ledger/SHA, worker/ffplay exit and cleanup.
- Device-output underrun, audible onset, acoustic latency, real audio
  device output and Qt/WebEngine/React displayed UI are **not measured** here.
  C1 is an engine-level preview concurrency probe, not a formal product
  performance acceptance test. There were no pre-approved FPS/CPU thresholds.

These archived files are exact copies; editing them changes their hashes and
breaks correspondence with the committed evidence reports. Use a new driver
revision if a behavior change is needed.

The local `.gitattributes` uses `* -text` so Git does not normalize these
archived bytes to CRLF on a Windows checkout; the recorded hashes therefore
remain the hashes of the files on disk.
