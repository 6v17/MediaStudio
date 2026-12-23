# M2 Production PCM Authorization v0 — Frozen Specification

Status: **v0 frozen for review; not implemented and not enabled by default.**
Scope: authorizer boundary only. This document does not change playback,
Worker lifecycle, tests, defaults or the existing legacy WAV path.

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

### Allowed in v0 (exact, probed tuples only)

- Sequence: 48,000 Hz audio sample rate; integer frame rate from the already
  tested exact-sample set: 30/1, 25/1, 24/1, 60/1, 30000/1001, 24000/1001,
  27000/1001; default policy limits (at most 3 enabled audio tracks and 3
  enabled video tracks). Every planned frame-to-PCM boundary must pass the
  existing exact sample-frame calculation.
- Input audio stream, confirmed by the trusted probe of the actual file:
  - nonzero PCM **s16le WAV**, 48,000 Hz, stereo (2 channels); or
  - **AAC-LC** in the already tested ISO-BMFF/MP4-family source form,
    48,000 Hz, stereo (2 channels).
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

### Explicitly denied in v0

- Any unprobed, ambiguous or unrecognized codec/container/profile/channel
  layout/sample rate, including AAC profiles other than LC (HE-AAC, HE-AACv2,
  LD, ELD), MP3, FLAC, Opus, Vorbis, ALAC, AC-3/E-AC-3, 44.1 kHz sources,
  mono/5.1 sources and untested container variants.
- More than the policy's enabled-track limits, unsupported sequence sample
  rate, non-integral sample-frame boundaries, or an invalid/unverified S2
  placeholder. Unknown/new model fields fail closed until explicitly covered
  by the probe/schema allowlist.
- Any sequence with a non-zero `Transition` descriptor. All reserved transition
  descriptors are outside v0 effect support; even if the canonical compiler
  ignores them, PCM v0 must not claim semantic equivalence for a configured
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

- **Only `ProductionPCMAuthorizer` may mint a production v0 grant.** It is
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
  code) or an opaque, short-lived grant bound to the exact verified inputs.
  The caller cannot choose accepted profiles or bypass a failed probe.
- Consumption: before starting a PCM epoch, the playback layer asks the
  authorizer to validate the grant against the current immutable snapshot,
  plan, policy version and locked media handles. The grant is not a UI flag,
  setting or persisted project field; it cannot authorize another project,
  plan/revision/policy, media file, placeholder or runtime.
- The authorizer does not select the default backend. A denied/absent grant
  leaves PCM disabled; no silent switch to PCM and no mid-play backend change.
  A caller that needs legacy continues through the old path explicitly.

## 3. Bindings carried by a grant

A grant binds at least all of the following. Changing any bound value makes
the grant unusable and requires reauthorization:

- policy/version: production policy `pcm-authorization-v0` and allowlist
  revision;
- project: canonical project snapshot digest, `plan_id`, sequence id, revision,
  selected audio/video track ids, mode (`S1_AUDIO_ONLY` / `S2_VIDEO_PLACEHOLDER`)
  and exact frame/sample calculation inputs;
- decoder identity per audio asset: canonical resolved path, file identity and
  content fingerprint, actual probed codec/profile/channels/sample
  rate/container, clip-derived probe facts; `MediaAsset.has_audio` or file
  extension alone is insufficient;
- S2 placeholder: resolved path, file identity/content fingerprint and probed
  H.264/CFR/dimensions/duration/no-audio facts;
- runtime identity: pinned runtime manifest/version and the exact loaded
  decoder/binding identity (including the known AAC priming behavior class),
  Python worker/package identity and policy policy version.

The existing plan_id alone is insufficient: its `source_digest` hashes only
canonical project JSON, not the bytes at asset paths. A production grant
therefore carries an independent media/runtime binding. It does not make
plan_id itself a content proof.

## 4. TOCTOU: what keeps the verified bytes in use

Hashing once at authorization and once before Worker start is not enough:
assets can be replaced between that check and MLT's actual open.

**v0 strategy: verified file locks held for the entire decoding epoch.**

- The authorizer opens each referenced audio source and the S2 placeholder
  through a trusted handle with read access and **denies write/delete sharing**
  (Windows `CreateFile` share mode permitting read only) from before the
  content hash/probe until every Worker/epoch using the grant has exited.
  If such a lock cannot be acquired (for example a writable handle already
  exists), authorization is denied. The lock covers actual file identity,
  content SHA-256 and probe facts; these are tested while the lock is held.
- The grant carries the locked file identities plus fingerprints. At each PCM
  epoch start the authorizer revalidates plan/snapshot identity, grant
  binding, and that the still-open locks correspond to the same files. The
  Worker/MLT opens source paths for read while the authorizer (not the Worker)
  retains those locks until Worker/Reader/ffplay cleanup is confirmed. The
  parent never releases the lock after a pre-start check and before MLT opens.
- A file lock is on the opened file object; replacing a path simply by
  rename/recreate or modifying the file content through a normal write is
  denied while the lock is held. Local NTFS/Windows is the v0 assumed
  environment. If locking or file identity is unavailable, deny; an immutable
  snapshot copy is a possible later alternative, not part of v0.
- Runtime/package files are identified by the pinned runtime manifest and
  installed environment identity. They are not replaced by this mechanism and
  are assumed installer-owned trusted files for the in-process threat model.

This is intentionally a narrow fail-closed contract: no grant, no PCM; no
claimed “security certificate”. Implementing the authorizer, its probe and
negative tests is a separate step after this specification is reviewed.
