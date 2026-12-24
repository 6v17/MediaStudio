# M2 G5.3.4：显式ffprobe契约的真实安装版E04/E08复测

Status: **G5.3.4 real installed-runtime regression passed locally.** With the
G5.3.3 contract, ffprobe ran as Medium pcm-runner with explicit minimal env
and cwd, loaded only install-closure/OS-trusted modules, and the full PCM
chain still completed. No replica tamper was performed and no production
code was changed during the test.

Code baseline: `860cc0d3c45adf3be0b40418c28fe73bd87d2036`

Evidence:

- `docs/evidence/m2_g53_4_explicit_ffprobe_real_regression.json`
- `docs/evidence/m2_g53_4_worker_import_verbose.log`
- `docs/evidence/m2_g53_4_experiment_context.json`

Harness: `scripts/probe_g53_2_real_runtime_scope.py`（G5.3.2 harness加入
G5.3.4 explicit ffprobe contract断言；仅harness变化，无生产修改）

## 1. 构建与安装

当前clean source tree（HEAD `860cc0d`，lock source tree匹配）构建：

```text
files=5382 bytes=1,493,520,070
manifest_sha256=20a83e3432f4fa37703d4483a497fe245a60ec099b43c0482333d9ecdf3decf5
closure digest (stage)=9f21ed738f6a15daf7925635d00e31473cf32a4eceace26d0368fa66f8d19e0f
MediaStudio wheel sha=c28854944df7d30d9196c762fb3e25e259dd2bd82625d430899540c575080aa6
builder checks=all true
```

正式per-user安装器：6/6 checks true；首次运行：4/4 checks true。
真实安装路径closure（含路径）：

```text
manifest=4e22dec737e722ae5a65e5365699d6cb1d10a1a03ddb5210f9a09b01c0bdb76e
5382 files / 1,493,520,070 bytes
before == after (changed=false)
```

## 2. 真实E04：新显式ffprobe契约

真实Medium pcm-runner（`S-1-16-8192`）运行真实
`ProductionPCMAuthorizer.authorize`：

```text
ffprobe PID 9220
integrity SID S-1-16-8192 (Medium)
ffprobe invocations = 1
inherits_env = false
inherits_cwd = false
cwd = C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime\bin
env keys = PATH, SYSTEMDRIVE, SYSTEMROOT, WINDIR
PATH = C:\Windows\System32
TEMP/TMP/TMPDIR = absent
PYTHONPATH/PYTHONHOME = absent
USERPROFILE/LOCALAPPDATA/APPDATA = absent
QT_QPA_PLATFORM = absent

observed modules = 41
  install_closure = 1
  os_trusted = 40
  runner_writable = 0
  other = 0
```

G5.3.2中ffprobe继承Host env/cwd、PATH含PySide和runner_writable的
hygiene问题已由显式契约消除；G5.3.4复测通过 **ffprobe_explicit_minimal_contract**
断言。

## 3. 同次真实运行的E08/链路回归

同一真实安装版运行仍通过完整PCM链与模块来源检查：

```text
worker PID30084: 181 modules = install_closure 136 + os_trusted 45
ffplay PID25908:  52 modules = install_closure 1 + os_trusted 51
ffprobe PID9220:  41 modules = install_closure 1 + os_trusted 40
total observed native modules = 274
runner_writable/other modules = [] / []

Worker Python verbose imports observed = 104 paths (harness adds -v only)
  all install_closure; runner_writable/unexpected = []
  log bytes=38922, sha256=9aaa1e58372f6a6069cdac83df7933f53ccbb5b3d65caeef42ca1397803cfcfb

authorize.allowed = true
worker_returncode = 0, ffplay_returncode = 0
terminal=completed, cleanup_confirmed=true, permit_released=true,
active_epochs=0, handle_closed=true, lease_removed=true
PCM bytes = 192000/192000/192000
```

同一运行的权限负向证据仍通过：

```text
production readonly audit before/after: ok, violations=[]
manual tree audit before/after: all_write_denied=true
permission monitor: 765 samples, create_attempts=765, create_success=0,
                    allowed=[], errors=[]
```

harness checks共17项全部true（含 `ffprobe_explicit_minimal_contract`）。

## 4. 局限

- 本轮完成G5.3.4真实E04/E08复测；没有做replica篡改、E02/E03/E05等
  TOCTOU实验。
- 模块采样仍是周期Toolhelp枚举；样本数见原始evidence；短命
  load/unload可能未捕获；Worker `-v`提供Python import路径证据。
- 使用dummy audio，只证明PCM数据链/生命周期。
- 没有CI或全量pytest声明。
- G5.3.3新增的ffprobe契约与S2占位路径接线已在真实安装chain中通过
  WAV授权与完整播放；本轮没有真实S2安装版播放回归（S2单测/现有
  phase12授权回归已通过，后续可再补真实安装S2 regression）。
