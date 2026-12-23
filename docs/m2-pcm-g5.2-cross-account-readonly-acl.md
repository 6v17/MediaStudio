# M2 G5.2：Standalone部署根跨账户只读ACL验证

Status: **G5.2 real-Windows-ACL cross-account probe passed locally; no
G5.1 final production acceptance or CI claim**. Base:
`267b07b88b625b97bcc6a9ae92c6f49209904d5f` (includes the G5.1.3.1
`worker_cwd` issuer guard).

本轮没有使用mock权限检查器。测试使用真实Windows本地账户、真实DACL、
独立standalone部署根里的真实Python/MediaStudio Authorizer/MLT Worker，
以及部署根绑定的真实ffplay。

## 1. 账户、artifact与ACL

- 安装/owner账户：`LIUV17\liuwe`（独立资产属于普通用户，不是SYSTEM安装）。
- 受限运行账户：`LIUV17\pcm-runner`；实测不是本地Administrators成员。
- 测试主体：从当前源码构建的真实standalone artifact复制到
  `.cache/g5_2_standalone_acl_run/install`（ignored、一次性）；
  1400个closure文件、811,888,854字节；
  测试结束已删除该部署副本/work目录。
- standalone runtime是前面G5.1验证的**Worker-only**部署根：
  `python/`（含安装MediaStudio）、`runtime/`、`bin/ffprobe.exe`、
  `bin/ffplay.exe`；**没有PySide6**。

实际DACL（使用SID设置，work根禁用旧继承后显式授予）：

```text
work根/install/probe:
  SYSTEM               Full
  BUILTIN\Administrators Full
  LIUV17\liuwe         Full
  LIUV17\pcm-runner    ReadAndExecute (RX)，继承到部署树

runner_out/runner_tmp（位于部署closure之外）：
  LIUV17\pcm-runner    Modify
```

部署树没有给runner写/删/改权限/改ACL权限；owner测试后仍能清理自己的cache
副本。报告保留的ACL样本见证据JSON `owner.acl_samples`。

## 2. runner执行方式

当前DSH shell token调用CreateProcessWithLogonW/CreateProcessWithTokenW被
系统拒绝（error5）；用Windows任务计划在普通用户登录会话中运行一次性
launcher，再以`LIUV17\pcm-runner`+本机测试账户凭据调用
`CreateProcessWithLogonW`成功。凭据从未写入证据/报告；一次性任务与launcher
已删除。

runner子进程实际启动为：

```text
<install>\python\python.exe -I -B <probe>\g52_child.py
  --config <probe>\config.json --result <runner_out>\g52_child_result.json
```

真实`whoami /user /fo csv`确认是
`liuv17\pcm-runner S-1-5-21-2768993284-2615026990-3935475725-1004`；
`sys.executable`/`mediastudio.__file__`均在只读部署根内；
Python flags显示`isolated=true, safe_path=true, dont_write_bytecode=true`。
子进程env由launcher显式构造：无PYTHONPATH/PYTHONHOME，
TEMP/TMP/TMPDIR=`runner_tmp`，`MEDIASTUDIO_RUNTIME_DIR=<install>\runtime`。

## 3. 真实权限审计结果

### 3.1 Authorizer使用的真实只读检查

没有monkeypatch；调用生产
`check_runtime_deployment_readonly_for_current_user(closure)`：

```text
permission_audit_before_authorize:
  ok=true
  checked_files=1400
  checked_dirs=138
  violations=[]
```

在攻击尝试后、真实Worker/ffplay完成后再次调用，仍`ok=true`。

### 3.2 独立ACL审计（不是生产函数）

child另用Win32 `CreateFileW`带特定mutating rights（不执行写）遍历整个部署树：

```text
files=1403, dirs=132
file_write=0, file_delete=0, file_write_dac=0
dir_write=0, dir_delete_child=0, dir_write_dac=0
samples_allowed=[]
all_write_denied=true
```

攻击前、攻击后、Worker完成后均全部denied。部署树比runtime closure多出的
3个文件（原型tools/fixtures）也处于只读树内并被审计。

### 3.3 可写数据目录仍可写

runner在部署根之外的`runner_out`和`runner_tmp`实际创建/写入/读回/删除
临时文件成功；`tempfile.gettempdir()==runner_tmp`。真实Worker lease位于
`runner_tmp\mediastudio-pcm-*`并在完成后被删除。

## 4. 普通运行账户真实写/删/替换攻击均被拒绝

在Authorizer已acquire permit后、Worker启动前，由pcm-runner对部署根发起：

| 尝试 | 结果 |
|---|---|
| 打开runtime-manifest.json写句柄 | blocked PermissionError errno13 |
| 用替换文件`os.replace`覆盖runtime manifest | blocked PermissionError winerror5 |
| 删除runtime manifest | blocked PermissionError winerror5 |
| 把runtime manifest重命名为runner_tmp文件 | blocked PermissionError winerror5 |
| 重命名整个runtime目录 | blocked PermissionError winerror5 |
| 在install根创建新文件 | blocked PermissionError errno13 |
| 用`icacls install /grant pcm-runner:F`改ACL | blocked rc5 拒绝访问 |

尝试前后`runtime-manifest.json`与`avcodec-63.dll` SHA-256不变，
closure.verify()仍成功；若出现意外成功，child会记录restore_error并失败。

## 5. 真实Authorizer在真实ACL下完整通过

child使用安装到部署根的MediaStudio 0.33.0a0与真实standalone closure：

```text
closure_manifest_sha256:
  3faa509e51657f9f79f96551cf601c18450f7cc54fc16e108f8e8acae2039a64
file_count=1400 total_bytes=811,888,854
owner capture digest == runner capture digest
closure capture 4.069s, verify before authorize 1.975s
```

`ProductionPCMAuthorizer(runtime_closure=closure)`在runner下：

- `authorize(project, base_dir=runner_tmp)` → `allowed=true, denial=null`；
- `acquire_epoch(grant)`成功，active_epochs=1；
- 在真实ACL攻击尝试后再跑一次authorization/acquire仍成功；
- 临时验证permit用`CleanupEvidence(worker_started=False...)`释放成功；
- 真实Worker完成后用真实`CleanupEvidence(worker_started=True...)`释放，
  active_epochs回到0；
- `revoke`后lifecycle=`CLOSED`, active_epochs=0, lock_count=0。

## 6. 只读部署根下真实Worker与ffplay

**PySide-only host边界**：Worker-only standalone artifact没有PySide6；
`mediastudio.playback`包初始化会导入PySide，因此此runner child没有调用
`ProductionPCMPlayback`或`PCMPlaybackFeeder`。本轮改走同一生产授权/
启动底层契约：

```text
ProductionPCMAuthorizer
  .acquire_epoch(grant)
  .authorization_for_stream_start(permit, ...)
PCMWorkerLaunch.from_runtime_closure(closure)
start_pcm_stream(..., launch=launch)
```

随后child读取真实Worker stdout PCM，结束后真实释放permit；ffplay由child用
`launch.ffplay_path`/`launch.worker_cwd`/`launch.ffplay_environment()`显式
启动并喂真实WAV（本runner无交互音频会话，测试harness只额外设
`SDL_AUDIODRIVER=dummy`，路径/cwd/env其余来自launch）。

实际结果：

```text
Worker:
  worker_pid=18316
  executable=<install>\python\python.exe
  args: -I -B -u -m mediastudio.engines.mlt.pcm_stream_worker --lease <runner_tmp\...>
  lease parent = runner_tmp
  received_pcm_bytes=192000, expected=192000
  pcm_bytes_equal_source=true
  state/outcome=completed/completed
  worker_returncode=0
  worker_cleanup_verified=true
  worker_exited/reader_exited/pipe_closed/lease_cleanup_ok=true
  handle_closed=true, lease_removed_after_completion=true
  active_epochs before release=1, after release=0, activity=IDLE
ffplay:
  pid=28916
  bound path=<install>\bin\ffplay.exe
  cwd=<install>
  returncode=0, exited=true
  audio_driver=dummy (仅headless ACL探针；不声称物理声卡输出)
```

Worker完成/ffplay退出后closure.verify()、production readonly audit、manual
ACL audit、文件hash再次全部通过。owner在child完成后再次capture并验证相同
closure digest，确认runner没有改动任何文件/ACL。

## 7. 证据与checks

- child脚本：`scripts/probe_g52_standalone_acl_child.py`
- 合并证据：`docs/evidence/m2_g52_standalone_acl_probe.json`
- child内部31项checks全部true
- owner侧5项checks全部true：
  - owner closure未变；
  - closure files/bytes未变；
  - runner不是Administrators成员；
  - launcher child exit0；
  - owner与child closure digest一致；
- 合并`all_checks_ok=true`。

失败尝试/凭据清理：所有一次性scheduled task、launcher、Public测试目录、
runner profile里的临时whoami文件、`.cache/g5_2_standalone_acl_run`部署
副本及ignored helper已删除；证据JSON不含测试账户密码。

## 8. 边界与后续

- 这是**本地真实跨账户Windows ACL验证**，不是GitHub Actions/CI；没有全量
  pytest。
- 被测artifact仍由原型builder构建并复制到ignored `.cache`的一次性目录；
  **正式安装器/应用启动组合根**尚未实现；正式发布验收未完成。
- worker-only artifact没有PySide6，因此runner没有运行
  ProductionPCMPlayback/PCMFeeder/UI host；已经验证的是
  ProductionPCMAuthorizer + 生产start_pcm_stream launch + 真实Worker +
  绑定ffplay的底层链路。PySide/完整Host runtime打包与UI开关不在本轮。
- ffplay使用dummy音频驱动仅为headless ACL probe；没有声卡听音/设备输出质量
  证明。
- ACL模型是不给runner任何写/删/改ACL权限的RX允许式（不是针对当前用户的
  explicit deny）。真实Windows审计与攻击尝试证明普通运行账户不可写；
  管理员/owner仍可改ACL，符合威胁模型边界。
- G5.1.3.1已冻结（含worker_cwd issuer guard）；未接UI，PCM仍非默认、
  Legacy WAV仍默认。

下一步应区分：正式installer/组合根打包（含Host所需依赖）与G5.3运行期间
身份稳定性；不能把本轮局部ACL证据扩大成完整发布验收。
