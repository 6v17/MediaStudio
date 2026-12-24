# M2 G5.4 实现前设计审查：生产准入资格检查（E05/E10）

Status: **G5.4 pre-implementation design review only.** No production or
test code is changed by this document. This defines a narrow implementation
scope to close the two code-level admission gaps accepted in the G5.3 final
review; it does not authorize a runtime-integrity rewrite, UI wiring, PCM
default, hardlink rejection, or E07 work.

Inputs: G5.3 final review `docs/m2-pcm-g5.3-final-threat-model-review-and-admission-conditions.md`;
E05 evidence (`m2_g53_exp_E05_2026-12-24.json`); E10 evidence
(`m2_g53_exp_E10_2026-12-24.json`).

## 1. Scope and non-goals

### In scope

1. **Volume/namespace admission**: accept only a local fixed NTFS volume.
   Reject UNC/DFS, network/mapped remote, removable, unknown/non-fixed and
   non-NTFS volumes.
2. **Lexical path/reparse admission**: reject reparse points on the original
   absolute deployment path components: deployment root, every ancestor,
   closure tree roots, and closure entries.
3. Integrate these checks into the **capture acceptance path** before hashing/
   capturing a closure, and into the **formal Authorizer environment gate**,
   with stable denial codes and fail-closed behavior.
4. Pure-logic tests and real Windows positive/negative tests.

### Explicit non-goals

- No hardlink/nlink rejection and no Volume ID/File ID persistent binding;
  content-hash integrity remains the current guarantee.
- No handle pinning, process-start protocol change, TOCTOU monitor, or fix for
  E02/E03/E09 trusted-owner/admin windows.
- No E11 `rename_replace_risks` policy change.
- No E07 pycache experiment/build-gate change.
- No change to existing ACL path-component semantics, closure completeness,
  Worker/ffprobe/ffplay binding, explicit env/cwd, ffprobe contract, UI,
  legacy WAV default, or PCM enablement.

### Implementation constraints locked before coding

1. `RuntimeClosure` carries an explicit `deployment_root` field. The value is
   the original lexical absolute path supplied to
   `capture_standalone_runtime_closure`; it is not re-derived from
   `Path.resolve()`. `runtime_root` and every closure root must be lexically
   contained in it. `_validate_environment` fails closed when the field is
   missing/empty or an unsupported path is presented. Generic synthetic test
   closures must explicitly opt in with a test volume root rather than
   silently bypassing the gate.
2. The non-following walk checks every directory entry itself with the
   reparse-open handle; it must not rely on `os.walk(followlinks=False)` to
   prove a junction was excluded. Direct attribute open denied/unknown on a
   closure root/entry is a denial.
3. Real installed roots live under a user-profile path where the restricted
   runner has traverse/execute but not `FILE_READ_ATTRIBUTES` on all five
   profile ancestors (G5.4 real runner probe; also E05 observation). For such
   an **ancestor-only ACL-denied** observation the gate may not simply
   ignore it: it must open the accessible deployment root normally and
   require `GetFinalPathNameByHandleW` (normalized, stripping `\\?\`) to equal
   the original lexical deployment path exactly. If the root cannot be
   opened, the query fails, or final path differs (including any junction in
   an unreadable ancestor), the path code is returned. This is a narrower
   fail-closed confirmation, not a replacement of the deployment root with
   its resolved path.

## 2. Proposed module and public contract

Add one pure/Windows-probe module, e.g.
`src/mediastudio/engines/mlt/pcm_runtime_eligibility.py`, with two layers:

### 2.1 Pure lexical identity (no filesystem resolution)

`lexical_windows_absolute(raw_path) -> LexicalDeploymentPath`

Returns the **original-path-derived, non-resolved** absolute path and its
component list. It must not call `Path.resolve()`, `os.path.realpath()`,
`GetFinalPathNameByHandle` as a path rewrite, or any API that follows a
reparse point before the gate.

Rules:

- Input must be an absolute drive-letter path (`C:\...`). Reject relative
  paths, root-relative `\...`, drive-relative `C:...`, UNC `\\server\share`,
  device namespaces (`\\?\...`, `\\.\...`), and unknown namespace forms.
- Accept only normalized backslash components; reject `.`/`..` traversal
  components rather than collapsing them (collapsing before checking could
  hide a reparse component that the loader traversed). Require the installer/
  caller to supply the canonical absolute path.
- Preserve the drive letter and case as supplied for reporting; derive the
  volume root (`C:\`) and every lexical ancestor separately.
- Include the volume root and target in the component tuple used for checks:
  for `C:\a\b`, check `C:\`, `C:\a`, `C:\a\b`.

`evaluate_deployment_eligibility(lexical, volume_probe, component_probes) ->
RuntimeEligibilityDecision`

- Pure function over already-collected observations; no Win32 calls inside.
- `ok=True` only if volume observation is supported **and** every required
  component observation is `CLEAN`. Any `REPARSE`, `MISSING`, `DENIED`,
  `UNKNOWN`, query-error or missing probe is a denial (fail closed).
- A result carries a stable code, the offending path/component, and a
  human-readable reason. The volume observation is never downgraded to a
  warning.

### 2.2 Windows probes (thin, fail-closed)

Proposed Win32 calls, with no path-following before link inspection:

- **Volume**:
  - reject lexical UNC/device namespace before any Win32 call;
  - require drive anchor `C:\`;
  - `GetDriveTypeW("C:\\") == DRIVE_FIXED (3)`; remote (4), removable (2),
    unknown/other errors rejected;
  - `GetVolumeInformationW(root, ..., fs_name)` must succeed and filesystem
    name equal `NTFS` (case-insensitive); query failure rejected;
  - validate the DOS drive mapping is a local fixed-volume device rather
    than an alias/subst/network mapping (e.g. `QueryDosDeviceW` result must
    be a local harddisk-volume device; unknown/alias rejected). Volume-GUID
    device paths are not accepted by this narrow gate.
- **Reparse component**:
  - open each lexical component directly with
    `CreateFileW(FILE_READ_ATTRIBUTES, share read/write/delete,
    OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)`;
  - inspect `FILE_ATTRIBUTE_TAG_INFO` and `BY_HANDLE_FILE_INFORMATION` on the
    link object; `FILE_ATTRIBUTE_REPARSE_POINT`/reparse tag → reject;
  - verify the component is the expected directory kind (except final file
    entries where applicable); missing/access-denied/query-error → reject;
  - after the lexical components, traverse each closure tree using a
    non-following directory walk and apply the same reparse check to every
    entry; never rely on `Path.resolve()` to decide eligibility.
  - Do not use pre-resolved `Path` objects to generate the check list.

The probe returns observation objects; the pure evaluator decides. Do not
embed policy in scattered boolean checks.

## 3. Stable codes and error mapping

Propose two new `PCMDenialCode` values (exact strings stable for tests/API):

```text
RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED = "runtime_deployment_volume_not_supported"
RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED   = "runtime_deployment_path_not_supported"
```

- **Volume not supported** (`RUNTIME_DEPLOYMENT_VOLUME_NOT_SUPPORTED`):
  UNC/DFS, remote/mapped network, removable, unknown/non-fixed, non-NTFS,
  alias/subst or any inconclusive volume query. Message names the failed
  query and path.
- **Path not supported** (`RUNTIME_DEPLOYMENT_PATH_NOT_SUPPORTED`): relative,
  device namespace, `.`/`..`, any root/ancestor/tree-root/entry reparse,
  missing/denied/unknown component, or closure root escaping the lexical
  deployment root.
- Both are fail-closed authorization denials. Do not reuse
  `RUNTIME_DEPLOYMENT_NOT_READONLY` or `RUNTIME_IDENTITY_INVALID` for these
  two new admission classes.
- Reuse the same two exact code strings in the low-level
  `RuntimeEligibilityError` (`code`, `path`, `component`, `reason`) and map
  them in `_validate_environment` to the new `PCMDenialCode`s. At capture,
  wrap/raise with the same stable codes (e.g. `PCMWorkerLaunchError(exc.code,
  str(exc))` so existing launch callers see the same strings).
- Return the first offending lexical component in `path`; do not leak
  sensitive content; message is diagnostic only, code is the contract.

## 4. Required check order and integration points

### 4.1 `capture_standalone_runtime_closure(deployment_root)`

**Before** `Path(deployment_root).resolve()`, before any `_manifest`/hash and
before returning/accepted `RuntimeClosure`:

1. `lexical_windows_absolute(deployment_root)` and volume gate — **volume
   first**, because an unsupported volume must be rejected before capture is
   considered valid even if its files are readable;
2. check lexical root and every ancestor for reparse;
3. validate standalone layout (`python`, `runtime`, `bin/ffprobe.exe`,
   `bin/ffplay.exe`) on the lexical root, then check tree roots and every
   closure entry for reparse with the non-following probe;
4. only after 1–3 pass: build closure roots from the lexical root and run
   existing `_manifest` hashing / `PCMWorkerLaunch.from_runtime_closure`.
   Do not use a resolved target path in place of the eligible lexical root.

After the gate passes, `capture_standalone_runtime_closure` may use the
existing closure/manifest machinery; hashing remains the existing
path/size/SHA256 logic. No hardlink/file-ID checks are added here.

### 4.2 `ProductionPCMAuthorizer._validate_environment(closure)`

Formal authorization entry must re-run the same eligibility on the closure
before any existing expensive checks:

1. **new** volume + lexical/reparse eligibility of the closure's standalone
   deployment root (derive the root lexically from the closure's
   `runtime_root`/root strings; verify every closure root lies under it);
2. existing ambient-PYTHONPATH/HOME and bound tool checks;
3. existing `closure.verify()` hashing;
4. existing ffplay binding and read-only ACL/path-component audit.

Mapping: new eligibility errors → the two new denial codes; existing
behavior after step 1 is unchanged. Because `_validate_environment` is also
used by `verify_epoch_verification`, each ticket revalidation gets the new
volume/reparse gate without changing ticket lifecycle.

If a closure object is manually constructed or its path changes to a
junction after capture, the Authorizer gate must reject it rather than trust
the earlier capture. This is explicitly **not** a claim of fixing trusted
owner/admin changes between the last `verify_current` and Popen; E09's
deployment precondition remains.

### 4.3 Unchanged call paths

- `PCMWorkerLaunch.from_runtime_closure`/`verify_current`, Worker/ffplay/
  ffprobe launch contracts, explicit env/cwd and ACL checks remain intact.
- Generic non-standalone `capture_runtime_closure` and non-PCM media
  probing are not expanded by G5.4 unless they feed the same PCM authorizer;
  G5.4 scope is the standalone PCM admission path.

## 5. Test plan

### Pure logic (no OS dependency, `tests/test_pcm_runtime_eligibility.py`)

- Lexical parser accepts canonical drive paths and yields root/ancestor
  components without resolving; rejects relative/UNC/device/`.`/`..`/drive-
  relative paths.
- Pure evaluator rejects every volume observation other than local-fixed +
  NTFS, including remote/mapped/removable/unknown, query errors and subst/
  alias; a single failed/uninspected component is fail-closed.
- Pure evaluator rejects reparse at each position (root, ancestor, tree root,
  entry) and rejects same-content junction; only all-CLEAN local-NTFS result
  is `ok=True`.
- Assert pure evaluator never calls filesystem resolution; component input
  is exactly the lexical list.

### Real Windows tests (`tests/test_pcm_runtime_eligibility_windows.py` or
existing PCM Windows fixture module)

- Positive: real installed Host root (local fixed NTFS, no reparse) passes
  eligibility and existing `capture_runtime_closure`/authorize flow.
- E10 negative: accessible UNC path (`\\localhost\C$\...`) is rejected
  **before** hashing/capture with `runtime_deployment_volume_not_supported`;
  test should spy/assert no capture/hash call occurs. Pure tests cover
  non-fixed remote/unknown volume classifications.
- E05 negatives on a disposable tree/replica:
  - root junction to same content;
  - ancestor junction;
  - closure tree-root junction (`runtime`/`python`);
  - closure entry junction/symlink;
  - all must raise `runtime_deployment_path_not_supported` before
    `_manifest` hashing/capture acceptance; verify `FILE_FLAG_OPEN_REPARSE_POINT`
    metadata was checked (not just `Path.resolve`).
- Authorizer-entry negative: take a valid captured closure, then redirect the
  original lexical root/ancestor to a junction (same content is enough) or
  present an invalid UNC/unknown closure; `authorize` returns the exact new
  code before hashing/Worker launch. A later ticket revalidation should
  likewise reject a path that became a reparse before ticket verify.
- Regression: existing positive authorization/S1/S2 tests, permission-audit
  and explicit ffprobe contract tests remain unchanged and pass.
- Assert stable enum/code strings in both direct `RuntimeEligibilityError`
  and `PCMAuthorizationDenial.code`.

### Evidence/acceptance for G5.4 implementation

1. No code path hashes/accepts a closure whose root/ancestor/tree/entry is a
   reparse or whose volume is not local fixed NTFS.
2. UNC/DFS/non-local/unknown and reparse denials use the documented stable
   codes; unknown probe outcomes fail closed.
3. Hardlink semantics, E02/E03/E09 trusted-owner boundaries, E11 precision,
   E07 pending validation, existing ACL/closure/tools remain untouched.
4. Local tested evidence and report; no claim of CI/full pytest unless run.

## 6. Implementation sequence (after this design is accepted)

1. Add pure lexical + pure decision tests/types and the two Windows probes.
2. Wire `capture_standalone_runtime_closure` with volume/path gate **before**
   resolve/hashing; ensure closure roots use lexical path.
3. Add the two denial codes and wire `_validate_environment` before existing
   checks; map errors exactly.
4. Add real Windows positive/negative tests (UNC, root/ancestor/tree/entry
   junctions, authorizer entry).
5. Run targeted tests plus existing PCM authorization/S2/ffprobe regression;
   produce implementation/verification report. Do not start UI/default.

This is intentionally a small two-gate implementation. If a proposed change
requires handle pinning, file-ID binding, new TOCTOU monitors or broad
runtime-integrity machinery, stop and re-review scope rather than adding it.
