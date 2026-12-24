# M2 G5.4：生产准入资格检查实现与验证

Status: **G5.4 implemented and verified locally.** The two narrow admission
gates (local fixed NTFS volume; original lexical path/reparse) are wired
before closure capture/hashing and into the formal Authorizer environment
gate. No UI wiring, PCM default change, hardlink policy change, E07 work,
process protocol change, or TOCTOU remediation is included.

Implementation commit: `c84115190d12c6f81c500c4849e7771e8d5ee467`
(`feat(pcm-auth): G5.4 enforce lexical path/volume admission eligibility gates`)

## 1. Implemented contract

New `src/mediastudio/engines/mlt/pcm_runtime_eligibility.py`:

- pure `lexical_windows_absolute()` never touches the filesystem and never
  calls `Path.resolve()`; it preserves the original drive-letter lexical
  components and rejects relative/drive-relative/`.`/`..`/device namespace
  paths; UNC is classified as an unsupported-volume namespace;
- `RuntimeClosure` now has an explicit `deployment_root` field preserving the
  original lexical root; `capture_standalone_runtime_closure()` sets it, and
  `RuntimeClosure.to_dict()` includes it;
- volume probe requires `GetDriveTypeW(root) == DRIVE_FIXED`, successful
  `GetVolumeInformationW` with `NTFS`, and `QueryDosDeviceW` yielding a
  `\Device\HarddiskVolume...` mapping (subst/alias/remote rejected);
- `probe_reparse_component()` opens each component with
  `FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT` and checks
  `FILE_ATTRIBUTE_TAG_INFO`; reparse tag is rejected even for same-content
  targets; device/unknown/non-directory observations fail closed;
- closure tree walk enumerates entries itself and calls the reparse probe for
  every entry (files and directories); it does not rely on
  `os.walk(followlinks=False)` to prove exclusion;
- new stable denial codes:

```text
PCMDenialCode.RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED
  = "runtime_deployment_volume_not_supported"
PCMDenialCode.RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED
  = "runtime_deployment_path_not_supported"
```

Integration:

- `capture_standalone_runtime_closure()` runs volume + original lexical
  path/reparse checks **before** the old `.resolve()`/layout hashing. It builds
  roots from the lexical path and runs the full closure-roots/entries gate
  before `_manifest()` hashing. A provisional closure carries
  `deployment_root`; the returned closure preserves the same lexical value.
- `_validate_environment()` runs `assess_runtime_closure_eligibility()` first:
  volume/path gate precedes ambient env/bound tools/`closure.verify()`/
  read-only ACL. New errors map to the two stable denial codes above.
- Missing/empty `deployment_root` fails closed for Authorizer admission.
  Generic synthetic test closures explicitly opt in via a deployment root;
  the 5 existing synthetic Authorizer fixtures were updated accordingly.

## 2. Real-environment ancestor-access refinement

G5.4 real-runner probing confirmed the E05 observation: on the real
user-profile install root, the restricted runner can open the installed root
but gets `ERROR_ACCESS_DENIED` on five ancestor directories
(`C:\Users\liuwe`, `...\AppData`, `...\Local`, `...\Programs`,
`...\MediaStudio`). Direct per-component attribute opens therefore cannot be
the only possible path for a legitimate real install.

The implemented fail-closed rule is:

1. volume check; then direct `FILE_FLAG_OPEN_REPARSE_POINT` probe of every
   lexical ancestor and the deployment root;
2. if and only if an **ancestor** probe is ACL-denied, open the accessible
   deployment root normally and require `GetFinalPathNameByHandleW`
   (normalized after stripping `\\?\`) to equal the original lexical path
   exactly;
3. if the root cannot be opened, the final-path query fails, or the final path
   differs (any junction/reparse in the inaccessible ancestor would make it
   differ), return `runtime_deployment_path_not_supported`;
4. denied/unknown closure tree root/entry probes are always denied and do not
   use this ancestor fallback.

This does not replace `deployment_root` with a resolved path; the field and
all comparisons remain lexical. It is a narrower confirmation only where the
real Windows ACL makes direct ancestor attribute reads impossible, and it
fails closed otherwise. The design review document was amended to record
this implementation constraint before the code commit.

## 3. Local test results

- `tests/test_pcm_runtime_eligibility.py`: **14 passed** — lexical parser,
  pure volume/evaluator decisions, UNC rejection, real Windows positive,
  root/ancestor/tree-root/entry junction rejection, Authorizer gate before
  hashing with exact codes.
- `tests/test_pcm_g51_3_worker_launch.py` + `tests/test_pcm_ffprobe_contract.py`:
  **16 passed**
- `tests/test_pcm_authorization.py`: **42 passed**
- affected batch
  `test_pcm_authorization_coordinator.py`, `test_pcm_pending_bridge_integration.py`,
  `test_pcm_production_e2_controller.py`, `test_pcm_production_handoff.py`,
  `test_pcm_runtime_permissions.py`, `test_pcm_runtime_eligibility.py`:
  **79 passed**
- real stream regression:
  `tests/test_pcm_stream.py -k "s1_real_stream or s2_real_phase12_stream"`:
  **2 passed**

No full-suite or CI claim. All tests above were run locally after the G5.4
changes; the existing ffprobe contract/immutability tests, ACL path-component
tests and S1/S2 real stream tests remained green.

## 4. Real installed Medium runner verification

Fresh artifact built from G5.4 code:

```text
manifest_sha256=4a35dad70ed733713b6c422bab21c61d9dfb551494ff84ed8ff58eb0ea7768e2
files=5383 bytes=1,493,544,471
git_head=c84115190d12c6f81c500c4849e7771e8d5ee467
source_inputs_dirty=false
```

Formal installer 6/6 checks passed. Real Medium pcm-runner probe
(`scripts/probe_g54_admission_eligibility.py`) all 5 checks true:

```text
real_root_volume_path_eligible = true
real_root_capture_accepts_original_lexical_root = true
real_root_authorizer_allowed = true
unc_rejected_with_stable_volume_code = true
root_junction_rejected_with_stable_path_code = true
```

Real root eligibility:

```text
volume: drive_type=3, filesystem=NTFS,
        dos_device=\Device\HarddiskVolume3
checked_components=8
ancestor_final_path_fallback:
  C:\Users\liuwe
  C:\Users\liuwe\AppData
  C:\Users\liuwe\AppData\Local
  C:\Users\liuwe\AppData\Local\Programs
  C:\Users\liuwe\AppData\Local\Programs\MediaStudio
```

Capture:

```text
accepted=true
closure manifest=06a1b28f49c6c98c14ee3b543a4f56e391ac4e09dc36614bb9166d43a4ec5a6b
deployment_root=C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime
deployment_root_matches_input=true
elapsed_s=19.866
```

Authorizer `ProductionPCMAuthorizer.authorize` with the captured real closure:
`allowed=true`.

Negative:

```text
UNC input: \\localhost\C$\Users\...\HostRuntime
  assess: ok=false code=runtime_deployment_volume_not_supported
  capture: rejected same code

runner-created root junction -> real HostRuntime
  assess: ok=false code=runtime_deployment_path_not_supported
  message: reparse point tag=0xa0000003
  capture: rejected same code
```

The runner-created junction was removed after the probe. Full raw result:
`docs/evidence/m2_g54_admission_eligibility_real_windows.json`.

## 4.1 Targeted negative: ACL-denied ancestor junction fallback

Added regression `test_acl_denied_ancestor_junction_fallback_rejects_final_path_mismatch`
in `tests/test_pcm_runtime_eligibility.py` (suite now **15 passed**):
real ancestor junction is created on disk, the direct probe for that
ancestor is forced to `access_denied` in the test (simulating runner ACL
denial), and the fallback must still return
`runtime_deployment_path_not_supported` because the kernel final path differs
from the original lexical path.

Real Windows ACL-runner confirmation (not only a mock):

```text
runner whoami = liuv17\pcm-runner
lexical path  = ...\G54Fallback\links\ancestor_link\deployment
  ...\G54Fallback\links                  direct probe: access_denied
  ...\G54Fallback\links\ancestor_link    direct probe: access_denied
  ...\...\ancestor_link\deployment       direct probe: clean (runner RX)

assess_deployment_eligibility:
  ok=false
  code=runtime_deployment_path_not_supported
  message=final path differs from lexical path:
          ...\G54Fallback\real_parent\deployment
  ancestor_final_path_fallback includes links and ancestor_link
```

The owner-created junction pointed to `...\G54Fallback\real_parent`; the
runner had no attribute-read ACE on `links`/the junction link object but had
explicit RX on the descendant deployment directory. Thus this exercised the
fallback branch with a real ACL denial and proved it cannot be used as a
reparse bypass. Evidence:
`docs/evidence/m2_g54_fallback_acl_ancestor_junction.json`.

## 5. Scope boundary

- Hardlink/File ID/nlink policy intentionally unchanged; content hash is still
  the closure identity guarantee.
- E02/E03/E09 trusted-owner/admin TOCTOU boundary unchanged; no handle pinning
  or process protocol rewrite.
- E11 risk precision and E07 pycache validation not mixed into G5.4.
- No UI, legacy WAV default or PCM default change.
- Temporary build/staging/ACL test artifacts and tasks were cleaned after
  verification; evidence/report controlled files remain.
