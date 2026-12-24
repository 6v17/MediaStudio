# M2 G5.3 统一威胁模型复核与生产准入条件收敛

Status: **G5.3.1–G5.3.9 experimental phase closed; unified review completed.**
This review changes no production code. PCM is **not** made default and is
not wired to UI. The real-installed normal S1/S2 evidence is accepted; the
remaining code-enforced admission gaps are explicitly listed rather than
converted into a large runtime-integrity rewrite.

Baseline commits through the experimental phase:

```text
G5.3.1 38c4aa5 / G5.3.2 0ff6d35 / G5.3.3 860cc0d / G5.3.4 641efd4
G5.3.5 9c24216 / G5.3.6 618954a / G5.3.7 a9cea8a / G5.3.8 585cb97
G5.3.9 01af369
```

## 1. Decision in one page

G5.3-S1 remains the same **scope-limited permission/path-integrity** statement:
in a supported deployment, ordinary restricted `pcm-runner` (and ordinary
children inheriting its token) cannot mutate the read-only installed runtime
during authorization→load; executed/loaded runtime content is validated
against the installed closure. It is **not** permanent byte attestation,
kernel-level guarantee, or identity binding of every file object.

The experiment matrix supports this statement **only if the following
eligibility conditions are enforced in code before production admission**:

1. **Volume/namespace eligibility**: local fixed NTFS; explicitly reject
   UNC/DFS and non-local-fixed/unknown volumes (E10). Current capture accepts
   a reachable UNC path, so this is an **open code admission gap**.
2. **Reparse/path eligibility**: reject reparse points at the deployment root,
   every ancestor, closure tree roots and closure entries (E05). Current
   capture silently accepts root/tree-root/ancestor junctions, so this is an
   **open code admission gap**. Eligibility must inspect the original absolute
   path components with reparse-open/lstat before resolving; do not use a
   pre-resolved path as the sole audit.
3. **Existing read-only ACL/path-component checks and runtime/tool binding**:
   keep G5.2.4.2 permission-path policy, runtime closure verification and
   bound tools, plus G5.3.3/G5.3.5 explicit immutable ffprobe contract.

We do **not** add mandatory rejection of every hardlink, do not rewrite the
Worker/ffplay launch protocol for the owner/admin TOCTOU windows, and do not
expand E11's informational risk record into authorization logic now.

## 2. Merged evidence matrix E01–E11

`pass` means the experiment reached its stated result; `gap_confirmed` is a
replica experimental fact, not automatically a real-installed scope-gate
failure. `not_run` is not reported as pass.

| ID | G53 | Evidence result (G5.3.2–G5.3.9) | Decision impact |
|---|---|---|---|
| E01 | 01 | **real pass**: Medium runner cannot write/delete/DAC/rename installed root; permission audit before/after ok; verify→Popen measured; Worker suspension/Worker import gap later E02/E03 | real negative accepted; verify→Popen generic gap remains owner-excluded limitation (E02/E03 mechanisms) |
| E02 | 02 | **gap_confirmed** (G5.3.7): Worker created suspended; `pcm_stream_worker.py` replaced after Popen before first import; sentinel executed, Worker rc77 | worker-side TOCTOU mechanism confirmed; requires owner-granted replica write, deployment-precondition boundary |
| E03 | 03 | **gap_confirmed** (G5.3.7): ffplay.exe replaced after last verify before Popen with artifact ffprobe.exe sentinel; process loaded replacement (41 vs control 52 modules, rc1) | path unchanged but content changed; owner/admin precondition; covered by deployment-condition boundary, not real runner failure |
| E04 | 04 | **pass after G5.3.3/4**: ffprobe explicit minimal env/cwd; `inherits_env/cwd=false`; real S1 and S2 Worker-spawned ffprobe observed at installed bin | previous hygiene gap closed; keep contract |
| E05 | 05 | **real path pass** (owner-supplemented ancestors); **gap_confirmed** replica: root/tree-root/ancestor junction accepted; same-content swap/hardlink verify passes while different-content verify rejects | **code admission gap**: reparse eligibility + original-path inspection; hardlink is content-vs-object-identity semantic limitation |
| E06 | 06 | **out_of_scope / boundary accepted**: Host-preloaded Qt/QtWebEngine/Chromium not PCM scope; G5.2.3/G5.2.4.2 WebEngine smoke is deployment smoke only; no G5.3 PCM attestation | no PCM gate effect |
| E07 | 07 | **not_run as a dedicated G5.3 mutation experiment**: build/install gates found no pycache, Worker uses `-B`, installed tree had no `__pycache__` in real runs; replica pyc-load/tamper not independently executed | residual validation item; do not claim dedicated E07 pass |
| E08 | 08 | **pass**: real installed Worker/ffprobe/ffplay observed modules/imports only install closure or OS-trusted; sentinel files in writable data/TEMP/lease not loaded; S2 worker-spawned ffprobe also clean | keep normal path; Toolhelp sampling limitation recorded |
| E09 | 09 | real negative **pass**; early authorize→ticket ACL change **detected (pass)** `runtime_deployment_not_readonly`; late last-verify→Popen **gap_confirmed** by G5.3.7 (owner grant, then load) | late gap is trusted-owner/admin excluded; deployment precondition requires stable path/ACL |
| E10 | 10 | **gap_confirmed**: Medium runner captured a reachable `\\localhost\C$\...\HostRuntime`; volume_info is_unc/non-local-fixed; capture accepted manifest `6e1025ab...` | **open code admission gap**: explicit fail-closed UNC/DFS/non-local/unknown rejection required |
| E11 | 11 | **pass / precision finding**: add_file parent: file create yes, directory create no, directory rename **denied**, directory delete yes; add_subdirectory: inverse create plus rename yes; pure model records rename_or_replace for both | risk record overbroad for directory add_file-only; does not affect `ok` (delete_child already violation); defer refinement |

Detailed reports/evidence:

- E01/E04/E08: `docs/m2-pcm-g5.3.2-real-scope-experiments-e01-e04-e08.md`,
  `docs/evidence/m2_g53_2_real_scope_experiments.json`
- E04 contract/S2: `docs/m2-pcm-g5.3.3-ffprobe-launch-contract.md`,
  `docs/m2-pcm-g5.3.4-explicit-ffprobe-installed-regression.md`,
  `docs/m2-pcm-g5.3.5-immutable-ffprobe-env.md`,
  `docs/m2-pcm-g5.3.6-real-installed-s2-regression.md`
- E02/E03: `docs/m2-pcm-g5.3.7-replica-e02-e03-toctou-experiments.md`,
  `docs/evidence/m2_g53_exp_E02_*`, `...E03_*`
- E05: `docs/m2-pcm-g5.3.8-e05-path-identity-experiments.md`,
  `docs/evidence/m2_g53_exp_E05_2026-12-24.json`,
  `docs/evidence/m2_g53_exp_E05_owner_ancestor_metadata.json`
- E09/E10/E11: `docs/m2-pcm-g5.3.9-boundary-experiments-e09-e10-e11.md`,
  `docs/evidence/m2_g53_exp_E09_2026-12-24.json`,
  `docs/evidence/m2_g53_exp_E10_2026-12-24.json`,
  `docs/evidence/m2_g53_exp_E11_2026-12-24.json`

## 3. Three-way disposition

### A. Must be enforced by code (production admission requirements)

These are requirements for the next, narrowly scoped production eligibility
implementation. They are **not implemented by this review**.

1. **Supported volume/namespace check, fail closed**
   - accept only local fixed NTFS (or the explicitly approved local fixed
     filesystem policy);
   - reject UNC/DFS, network/mapped remote, non-local-fixed and unknown
     drive/volume types;
   - reject when volume type cannot be confirmed;
   - no reuse of local NTFS/share-root permission conclusions for SMB/DFS.
2. **Path/reparse eligibility on original components**
   - check the deployment root and every ancestor component, plus closure
     tree roots and entries, before resolving through them;
   - open/inspect the link object itself (`FILE_FLAG_OPEN_REPARSE_POINT` /
     lstat); reject junctions, symlinks and other reparse points;
   - preserve the original absolute path for the eligibility decision;
     `Path.resolve()` alone is not acceptable as the check (it follows and
     hides the link).
3. **Existing read-only ACL/path-component permission audit**
   - keep G5.2.4.2 path-component policy: closure/execution-container
     mutation denied; ancestor DELETE/DELETE_CHILD/WRITE_DAC/WRITE_OWNER
     strict; unknown/error fails closed (except the documented volume-root
     self-DELETE non-applicable observation).
4. **Runtime closure/tool binding and launch contracts**
   - closure completeness + hash verification; explicit bound Worker/ffplay/
     ffprobe;
   - keep G5.3.3 minimal immutable ffprobe env/cwd (S1/S2/Worker paths);
   - maintain Worker/ffplay explicit env/cwd and no code/plugin loads from
     runner-writable data/TEMP/lease/profile.
5. **No unsupported path type may be silently accepted**; all eligibility
   failures must be explicit authorization denials.

These requirements close E10 and E05 eligibility gaps. They are narrower than
a general runtime-integrity framework and do not include a new TOCTOU monitor.

### B. Deployment preconditions (not code-fixed by G5.3-S1)

- owner/admin and trusted maintenance are **not attackers**; they may change
  ACLs or replace files, including in the last verify→Popen window;
- the install path, ancestors, volume identity and ACLs remain stable during
  authorization→load (no trusted admin ACL grant after a successful audit);
- the protected runtime is not modified outside trusted maintenance;
- Host process injection/modification, debugger/kernel/backup/take-ownership,
  Windows OS components, physical audio/codecs/DoS are excluded;
- Host-preloaded Qt/PySide/WebEngine/Chromium resources and profile/cache are
  Host-runtime, not PCM scope (E06).

The E02/E03 content-swap windows and E09 late ACL window are real mechanisms,
but they require these excluded trusted-writer capabilities in this
deployment model. Keep them as boundary evidence; do not escalate them to a
new production P0 or an open-ended TOCTOU rewrite.

### C. Known limitations / do not block current admission

- **Content integrity vs file-object identity (E05 hardlink).**
  `RuntimeClosure` binds root/path/size/SHA256; it does **not** persist or
  verify Volume ID, 128-bit File ID or nlink. Same-content hardlink replacement
  passed verify with changed File ID/nlink; changing content via the alias
  afterward was detected by the next verify (`runtime_identity_changed`).
  Therefore the current guarantee is **content hash integrity at
  verification**, not cross-time file-object identity. Do **not** reject all
  `nlink>1` before product semantics are decided. If “same file object” is
  required, separately specify capture/verify of volume serial + File ID
  (+/− nlink policy), with its own tests; otherwise document the content-only
  boundary and residual alias risk.
- **Same-content directory swap / junction after capture** (E05): verify
  follows a same-content target and accepts. This is part of the reparse/
  path-identity limitation; explicit eligibility rejects reparse paths,
  while content-hash verify is not an object-identity proof.
- **E11 risk precision**: `rename_replace_risks` currently records
  `rename_or_replace` when a directory ancestor's parent allows either
  `add_file` or `add_subdirectory` plus delete authority. Actual add_file-only
  directory rename was denied; `delete_child` itself already makes `ok=false`.
  Keep as informational precision issue; refine only if/when risk records
  drive authorization.
- **E09 late ACL change by trusted owner/admin** and **E02/E03 late content
  replacement**: documented mechanisms; deployment precondition requires
  trusted owner/admin stable path/ACL and no outside modification.
- **E07 dedicated pycache mutation evidence is not run**. Existing build/
  install gates and real runs observed no pycache and Worker uses `-B`; this is
  a remaining validation item, not a claim of a new pycache vulnerability.
- Toolhelp module observations are periodic samples, not exhaustive ETW
  loader events; this limits absolute claims about transient loads.
- UNC/DFS/SMB server behavior, network disconnect, other filesystems are not
  validated; only explicit rejection is the current decision.
- No physical audio output claim; no CI/full pytest claim.

## 4. Pre-production checklist (before any PCM default/UI)

1. Implement fail-closed volume/namespace eligibility (E10) and original-path
   reparse eligibility (E05) with unit + real Windows negative tests.
2. Keep/re-run the existing ACL/path-component and closure/tool-binding tests;
   demonstrate unsupported paths are denied before closure capture succeeds.
3. Decide hardlink/file-object semantics explicitly; if object identity is not
   required, record content-only limitation in user/deployment docs; do not
   silently expand rejection of nlink.
4. Add the dedicated E07 no-pycache/pyc-load validation to close the remaining
   matrix gap before claiming full G5.3.1 coverage.
5. Document stable-path/ACL, trusted-owner/admin, no-tamper-maintenance and
   Host QtWebEngine exclusion preconditions in deployment documentation.
6. Do not start UI wiring, change the legacy WAV default, or claim TOCTOU
   remediation from the replica experiments. No large runtime-integrity
   framework is justified by the current evidence.

## 5. Closing statement

G5.3 experimentation is closed with sufficient real Windows evidence:
normal installed S1/S2 paths and cleanup pass; ffprobe has a minimal explicit
contract; Worker/ffplay replacement windows are confirmed under the frozen
owner-authorized replica precondition; E05/E10 identify concrete admission
checks that must be enforced in code before production; hardlink object
identity is a semantics limitation rather than an automatic vulnerability;
E11 remains an informational precision note.

The next step is a narrow production-eligibility implementation for the
code-enforced conditions in section 3A (followed by targeted revalidation),
not more speculative probes or a broad runtime rewrite.
