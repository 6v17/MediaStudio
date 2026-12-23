# M2 Production PCM Authorization v0.1 — Frozen Specification

Status: **v0.1 frozen for review; not implemented and not enabled by default.**
Scope: authorizer boundary only. This document does not change playback,
Worker lifecycle, tests, defaults or the existing legacy WAV path.

v0.1 is a bounded revision of v0 (bd5a7d6). It changes only: (1) complete
runtime identity closure, (2) verified-asset AAC admission instead of a
codec/profile-wide allowance, and (3) grant/epoch-permit/lock lifetime rules.
The Windows read-only file-lock strategy was validated separately against a
real S2 Worker and remains in force.

This is an **in-process trusted authorization procedure and fail-closed
capability gate**, not a cryptographic certificate or a security boundary
against malicious local code. Python private constructors, frozen dataclasses
and random tokens are not treated as security mechanisms.

## 1. Authorization scope: allowed and denied media/timeline combinations

A production grant may be issued only for a canonical project sequence whose
structural audio plan is eligible (`S1_AUDIO_ONLY` or
`S2_VIDEO_PLACEHOLDER`) and whose actual media/runtime match all of the
following. The existing `plan_audio_export()` classification alone is not
authorization.

### Allowed in v0.1 (exact, probed tuples only)

- Sequence: 48,000 Hz audio sample rate; integer frame rate from the already
  tested exact-sample set: 30/1, 25/1, 24/1, 60/1, 30000/1001, 24000/1001,
  27000/1001; default policy limits (at most 3 enabled audio tracks and 3
  enabled video tracks). Every planned frame-to-PCM boundary must pass the
  existing exact sample-frame calculation.
- Input audio stream, confirmed by the trusted probe of the actual file:
  - nonzero PCM **s16le WAV**, 48,000 Hz, stereo (2 channels); or
  - **AAC-LC only when the exact asset is already in the verified AAC asset
    allowlist** (content SHA-256 + exact descriptor; see below).
- The AAC allowlist is a set of individually verified assets, not a codec/
  profile-wide permission. An entry records at least: file SHA-256, canonical
  container form, `codec_name=aac`, `profile=LC`, `codec_tag=mp4a` in the
  tested form, `sample_fmt=fltp`, 48,000 Hz, stereo layout, start time,
  initial/trailing padding, duration_ts, codec extradata facts and the
  probe/oracle revision. The two phase12 fixtures are the current evidence
  instance (LC, 48k, stereo, initial_padding=1024); they do not prove a
  generic AAC-LC rule. Any other AAC-LC asset, even with identical profile
  fields, is denied until it passes the canonical WAV/PCM equivalence oracle
  under the pinned runtime and is added to the verified asset set. The
  concrete v0.1 records are normative in Appendix A.
- Output is the existing fixed S2/S1 raw format: signed 16-bit little-endian,
  48,000 Hz, stereo.
- S2 video: only the existing validated silent H.264 placeholder contract
  (CFR, matching frame rate/dimensions requirements, no audio, enough frames).
- Timeline semantics: clip `source_in/source_out` trimming, timeline gaps,
  enabled audio-track count within policy, and the canonical native additive
  `mix` of audio tracks. These are the only audio semantics represented by the
  authorized graph.
- A sequence with no enabled audio tracks is **SILENT**, not a PCM grant;
  it follows the existing silent-video path.

### Explicitly denied in v0.1

- Any unprobed, ambiguous or unrecognized codec/container/profile/channel
  layout/sample rate, including AAC profiles other than LC (HE-AAC, HE-AACv2,
  LD, ELD), AAC-LC files not in the verified asset allowlist, MP3, FLAC, Opus,
  Vorbis, ALAC, AC-3/E-AC-3, 44.1 kHz sources, mono/5.1 sources and untested
  container variants. Equal `codec_name`/`profile` is never sufficient by
  itself.
- More than the policy's enabled-track limits, unsupported sequence sample
  rate, non-integral sample-frame boundaries, or an invalid/unverified S2
  placeholder. Unknown/new model fields fail closed until explicitly covered
  by the probe/schema allowlist.
- Any sequence with a non-zero `Transition` descriptor. All reserved transition
  descriptors are outside v0.1 effect support; even if the canonical compiler
  ignores them, PCM v0.1 must not claim semantic equivalence for a configured
  effect. Zero-duration reserved descriptors provide no effect and may only be
  allowed if the plan explicitly records them as ignored.
- Gain/volume, fade in/out, pan, loudness, automation, filters, resampling,
  audio effects, or any other processing not proven equivalent to the
  authorized canonical audio graph. “MLT can decode it” is not evidence that
  the PCM path and the legacy WAV path are semantically equivalent.

Denial is a normal explicit result. It must not be converted into a grant.
The absence of a production grant does not enable PCM; existing legacy WAV
remains the formal default path. No automatic fallback is introduced here.

## 2. Issuer, grant and consumption

- **Only `ProductionPCMAuthorizer` may mint a production v0.1 grant.** It is
  independent application-owned code. `TimelineHost`, WebChannel/React, the
  project JSON, a worker and a test fixture MUST NOT invent a grant by filling
  `profiles`, `basis`, a Boolean or a serialized blob.
- The existing `AudioDecodeAuthorization(plan_id, profiles, basis)` remains a
  low-level/test attestation. It is **not** accepted as a production grant.
  Production consumption MUST distinguish the two types and verify a grant
  issued by the trusted authorizer's in-process registry.
- Requesting authorization: a caller may provide only the immutable project
  snapshot/plan and a request reason. The authorizer itself probes media and
  runtime, applies this policy and returns either a denial (with stable reason
  code) or an opaque, session-scoped grant bound to the exact verified inputs.
  The caller cannot choose accepted profiles or bypass a failed probe.
- Consumption: a grant is a capability to request per-epoch permits. Before
  starting each PCM epoch, the playback layer asks the authorizer for an
  independent `EpochPermit`; the authorizer validates the current immutable
  snapshot, plan, policy version and locked media handles. The grant is not a
  UI flag, setting or persisted project field; it cannot authorize another
  project, plan/revision/policy, media file, placeholder or runtime.
- The authorizer does not select the default backend. A denied/absent grant
  leaves PCM disabled; no silent switch to PCM and no mid-play backend change.
  A caller that needs legacy continues through the old path explicitly.

## 3. Bindings carried by a grant

A grant binds at least all of the following. Changing any bound value makes
the grant unusable and requires reauthorization:

- policy/version: production policy `pcm-authorization-v0.1` and allowlist
  revision;
- project: canonical project snapshot digest, `plan_id`, sequence id, revision,
  selected audio/video track ids, mode (`S1_AUDIO_ONLY` / `S2_VIDEO_PLACEHOLDER`)
  and exact frame/sample calculation inputs;
- decoder identity per audio asset: canonical resolved path, file identity and
  content fingerprint, actual probed codec/profile/channels/sample
  rate/container, clip-derived probe facts, and for AAC the matching verified
  asset allowlist entry plus oracle revision/digest; `MediaAsset.has_audio` or
  file extension alone is insufficient;
- S2 placeholder: resolved path, file identity/content fingerprint and probed
  H.264/CFR/dimensions/duration/no-audio facts;
- runtime identity: a complete closure digest for the pinned MLT/FFmpeg
  runtime, actual Python interpreter/stdlib, Worker source/package and
  site-packages dependency closure, as specified below.

The existing plan_id alone is insufficient: its `source_digest` hashes only
canonical project JSON, not the bytes at asset paths. A production grant
therefore carries an independent media/runtime binding. It does not make
plan_id itself a content proof.

### Runtime identity closure (normative)

The existing `.runtime/runtime-manifest.json` v2 is a health manifest, not a
production identity proof: it seals only 8 artifacts while the installed tree
has hundreds of files, including unsealed `avcodec`, `avformat`, `avutil` and
`avfilter` DLLs. A production grant MUST NOT reuse that version number or its
8-entry artifact hash as the complete runtime identity.

The v0.1 authorizer MUST record and bind a fixed complete manifest digest of
the sealed worker execution environment, containing all files that the Worker
can load or execute. At minimum this closure includes:

- the actual Python interpreter executable used to launch the Worker. The
  current launcher uses `_WORKER_PYTHON = getattr(sys, "_base_executable",
  sys.executable)`, so this may be the real base interpreter outside a venv
  directory, not the venv redirector path; bind its resolved path, file
  identity and SHA-256 and any interpreter DLL it loads;
- that interpreter's complete Python standard library (including dynamic
  extension modules, encodings and import machinery);
- the complete Worker source/package root and the site-packages roots actually
  placed on the Worker's `PYTHONPATH`/import path (including `source_root` and
  `sys.prefix/Lib/site-packages` as currently constructed), all Python
  packages/dependencies actually imported, their `.pyd`/native extension
  modules and vendored libraries; an ambient pre-existing `PYTHONPATH` suffix
  is not trusted and is rejected unless explicitly included in the sealed
  closure;
- the MLT/FFmpeg runtime: every DLL in `bin`, all MLT modules, all FFmpeg/
  decoder libraries and their transitive dependencies, data/filter resources
  that affect output, and the Python MLT binding;
- the Worker/package metadata and any other binary or data actually loaded on
  that execution path.

The manifest is closed: the identity is over the whole enumerated execution
closure (not an 8-file sample), every listed file is SHA-256 checked, and any
missing/extra/symlink/escape file makes authorization fail closed. The pinned
runtime and Python execution roots must be made read-only/installer-owned for
their lifetime.

Production authorization MUST pin the canonical runtime root and installed
environment identity. Ambient `MEDIASTUDIO_RUNTIME_DIR`, `PYTHONPATH`,
`PYTHONHOME`, PATH or similar caller overrides MUST NOT redirect the worker to
an unverified runtime/package; any override is either ignored or causes
denial. The complete runtime/package closure digest, binding/runtime version
and worker package identity are revalidated before each epoch. OS kernel and
system libraries are outside this in-process trust boundary.

## 4. Grant, epoch permits and lock reference lifetime

- **Acquire before trusting.** The authorizer acquires every needed media
  lock first (all audio sources that the graph will decode and the S2
  placeholder), then hashes/probes the locked files. If any lock, probe or
  runtime check fails, it releases **all** already-acquired locks and denies;
  no partial lock set and no grant survive.
- A valid grant holds the locked media set and owns a monotonic per-grant
  `active_epochs` permit reference count, plus the permit ids/epoch contexts
  bound to it. Grant lifetime is **session-scoped, not single-epoch**; there
  is no automatic grant expiry merely because `active_epochs == 0`. A live
  grant may serve repeated Play/Pause/Seek/Replay for the same immutable
  project snapshot/plan/runtime, but **every PCM epoch must acquire its own
  `EpochPermit`** from the authorizer before Worker start.
- The authorizer issues a permit only after revalidating grant state, plan/
  snapshot/runtime identity, and all locked-handle identities. The permit is
  bound to that grant, epoch/token and the referenced locked files. Starting a
  Worker without a permit or with a mismatched permit is forbidden.
- **Only confirmed cleanup returns a permit.** The trusted playback lifecycle
  coordinator (not the UI, not the command handler, not a timeout timer) may
  release a specific permit only after that epoch's terminal confirms all of:
  Worker exited with an exit code; Reader and Coordinator threads exited;
  pipe closed; handle closed; lease cleanup verified; and the ffplay process
  for that epoch exited. A start failure with no Worker/resources also needs
  explicit confirmation by that coordinator before its permit is returned.
- `Pause`, `Seek`, natural EOF/drain start and a `Close` command are only
  cancellation/interruption requests. They MUST NOT directly release a permit
  or its lock. `cleanup_failed`, timeout or any unconfirmed residual state
  keeps the permit active and **all** grant locks held; no new epoch for that
  grant is permitted until the coordinator obtains confirmed cleanup.
  Releasing a permit is idempotent and authorizer-serialized.
- Grant state is two orthogonal facts, not one list of states:
  - **lifecycle_state**: `OPEN` -> optionally `REVOKING` -> `CLOSED`.
    Only these three values are lifecycle states.
  - **activity** (derived): `ACTIVE` when `active_epochs > 0`, otherwise
    `IDLE`. `IDLE` is not a lifecycle state; `CLOSED` always has zero active
    epochs.
  On a normal permit return with `active_epochs` reaching zero, the grant is
  an `OPEN`/`IDLE` grant: it still holds all file locks and remains reusable.
  Natural EOF, Pause, Seek and Replay do not revoke or close it.
- The trusted grant owner (the playback authorization session coordinator,
  never a UI widget or command-string handler) explicitly calls idempotent
  `revoke/close` when that authorization session ends (for example when
  leaving the immutable project revision or explicitly disabling PCM). It
  also transitions to `REVOKING` if grant identity revalidation fails.
- `revoke/close` blocks new permits only. With zero active permits the
  authorizer immediately marks the grant `CLOSED` and releases every lock/
  resource. With active permits it enters `REVOKING`: already-started epochs
  keep their permits and locks until their own confirmed cleanup returns
  them; only after the last permit is returned does the grant become `CLOSED`
  and all locks get released. Expiry, if configured by the owner, has the
  same semantics as revocation. A closed grant is never reusable; later Play
  needs fresh authorization.
- Thus locks are released only when **both** `active_epochs == 0` and the
  grant is `REVOKING`/expired (or being closed with no permits). Zero active
  permits alone, Pause, Replay, or natural completion never unlocks. If the
  process exits while the lifecycle is still `OPEN` or `REVOKING`, the OS
  closes the handles; that is cleanup fallback, not a successful release.

## 5. TOCTOU: what keeps the verified bytes in use

Hashing once at authorization and once before Worker start is not enough:
assets can be replaced between that check and MLT's actual open.

**v0.1 strategy: verified file locks held for the entire decoding epoch.**

- The authorizer opens each referenced audio source and the S2 placeholder
  through a trusted handle with read access and **denies write/delete sharing**
  (Windows `CreateFile` share mode permitting read only) from before the
  content hash/probe until every permit referencing that file has been
  returned by the trusted lifecycle coordinator **and** the owning grant has
  been revoked/closed.
  If such a lock cannot be acquired (for example a writable handle already
  exists), authorization is denied. The lock covers actual file identity,
  content SHA-256 and probe facts; these are tested while the lock is held.
- The grant carries the locked file identities plus fingerprints. At each PCM
  epoch start the authorizer revalidates plan/snapshot identity, grant
  binding, and that the still-open locks correspond to the same files. The
  Worker/MLT opens source paths for read while the authorizer (not the Worker)
  retains those locks for the whole `OPEN` or `REVOKING` lifecycle (including
  an `OPEN`/`IDLE` grant) under the `EpochPermit` reference count. The parent
  never releases the lock after a pre-start check and before MLT opens.
- A file lock is on the opened file object; replacing a path simply by
  rename/recreate or modifying the file content through a normal write is
  denied while the lock is held. Local NTFS/Windows is the v0.1 assumed
  environment. If locking or file identity is unavailable, deny; an immutable
  snapshot copy is a possible later alternative, not part of v0.1.
- Runtime/package files are bound by the complete closure digest in section 3,
  not by the 8-artifact manifest alone. They are read-only/installer-owned for
  the runtime lifetime and are not file-locked per epoch; their identity is
  revalidated before each epoch. This trust boundary does not cover a
  malicious process modifying installer-owned files.

This is intentionally a narrow fail-closed contract: no grant, no PCM; no
claimed “security certificate”. Implementing the authorizer, its probe and
negative tests is a separate step after this specification is reviewed.

## Appendix A — v0.1 verified AAC asset records (normative)

These are the only AAC assets in the v0.1 allowlist. An allowlist lookup is an
exact match on the file SHA-256 **and** the recorded descriptor; it is not a
match on codec/profile alone. Any change to bytes, fields, or oracle revision
requires a new record and new review.

### A.1 Common exact probed descriptor (D-AAC-LC-48-S)

Both records below were probed as:

```text
format_name = mov,mp4,m4a,3gp,3g2,mj2
format start_time = 0.000000; format duration = 8.000000
codec_name = aac; profile = LC
codec_tag = 0x6134706d; codec_tag_string = mp4a
sample_fmt = fltp; sample_rate = 48000
channels = 2; channel_layout = stereo
time_base = 1/48000; stream start_time = 0.000000
duration_ts = 384000; duration = 8.000000; nb_frames = 376
initial_padding = 1024; trailing_padding = null (not reported)
extradata_size = 5
```

Probe facts in this appendix were observed with ffprobe reporting
`9.0.1-full_build-www.gyan.dev`. The runtime/package closure identity is still
part of the grant and is separate from these media facts.

### A.2 Concrete assets and oracle records

```text
record: aac-allow-v01-phase12-a1
asset: samples/phase12/a1_blue_440.mp4
sha256: e736162b694833c373e6b1c60531b88ee7a7b0e34665a259f45a3d41468f1d8e
descriptor: D-AAC-LC-48-S
oracle: single_asset_full_source
  bytes = 1536000; sample_frames = 384000; format = raw s16le/48000/stereo
  sha256 = 9be0623d1df79ae9d678f841e9a9922175a028c5d924bb63364b533ba74c8529
  evidence: docs/evidence/phase1846_boundaries.json -> S1_AV_audio_source
    (S1 == S2 == independent FFmpeg CLI decode, same full 8 s source)

record: aac-allow-v01-phase12-a2
asset: samples/phase12/a2_green_660.mp4
sha256: 4b5afa5ddb881457a197b4c632791622748bf0506f1c3f67609fc57906d65d8e
descriptor: D-AAC-LC-48-S
oracle: single_asset_full_source
  bytes = 1536000; sample_frames = 384000; format = raw s16le/48000/stereo
  sha256 = 6d7b312b8653f9385a92a7eb24254971ee8c7c7a3c2859cf56e5ab0d5e09d229
  evidence: independent FFmpeg CLI raw decode of this exact source (reported
    8.1-essentials_build-www.gyan.dev) and an isolated real MLT S1 decode of
    the full 240-frame source (source_in=0, source_out=240, timeline_start=0;
    one audio track/clip, no video graph, zero mix). Both outputs are
    byte-for-byte equal (1,536,000 bytes, 384,000 sample frames).
    docs/evidence/m2_aac_a2_oracle.json (script:
    scripts/probe_m2_aac_a2_oracle.py).
    ffmpeg -v error -i <asset> -map 0:a:0 -vn -f s16le -ac 2 -ar 48000 -
```

The existing real S2 phase12 test covers the two assets together in their
canonical `phase12_demo` composition: 240 frames, 1,536,000 PCM bytes,
SHA-256 `22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653`,
equal to the canonical WAV oracle. This combined evidence does not generalize
to any other AAC asset.
