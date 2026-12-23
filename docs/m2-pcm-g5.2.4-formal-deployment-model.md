# M2 G5.2.4：正式部署模型原型（安装、首次运行、installed WebEngine）

Status: **installation + first-run + installed-runtime WebEngine normal-sandbox
smoke passed locally; full installed Host PCM playback is BLOCKED by the
production read-only authorizer at the machine's `C:\` ancestor ACL. G5.2.4 is
not fully passed and no G5.3/UI work was started.**
Base: `1733c8d06582fb7d914bd9cc3f92dd1f9ae26f1a`.

## 1. 选定的部署模型与本轮可执行范围

### 1.1 Host安装根：非提权per-user安装

本轮DSH进程是Medium、Administrators组为deny-only，不能写Program Files；
尝试用ScheduledTask `RunLevel Highest`注册安装器被拒绝(Access denied)。
因此本轮实现了可真实执行的**非提权per-user安装器**原型：

```text
install root = <installer LOCALAPPDATA>\Programs\MediaStudio\HostRuntime
实际测试路径:
  C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime
```

权限：

```text
NT AUTHORITY\SYSTEM       Full (OI)(CI)
BUILTIN\Administrators    Full (OI)(CI)
installer liuye           Full (OI)(CI)   # install/update maintainer
runner pcm-runner         RX only (OI)(CI)
Mandatory Label           Medium (NW)
```

安装器只复制validated artifact；安装根没有继承Low Mandatory Label。
正式per-machine `Program Files`安装器仍需UAC/管理员安装流程；本轮没有
提升权限、没有修改系统ACL，也没有把Public Documents当安装根。

### 1.2 每runner数据根：ProgramData下按SID隔离

```text
data root = C:\ProgramData\MediaStudio\Users\<runner SID>
测试SID = S-1-5-21-2768993284-2615026990-3935475725-1004
```

安装器只创建**空的数据根**（不创建首次运行内容），并设置：

```text
SYSTEM / Administrators / installer liuye: Full
runner pcm-runner: Modify only
Mandatory Label: Low (OI)(CI)(NW)
```

`C:\ProgramData\MediaStudio`和`Users`父目录也被保护为安装者维护、
runner仅RX，避免runner创建其他账户数据根。数据根在安装根之外。

低完整性标签是显式设置：测试中发现经`CreateProcessWithLogonW`从
Low-labeled `.cache` executable启动的runner会得到Low token；安装根的
Medium python启动时才是正常Medium runner。数据根显式Low标签使两种
runner可写该数据区，同时安装根始终只读。

## 2. 新增脚本与执行结果

### 2.1 安装器

新增`scripts/install_g52_4_host_runtime.py`：

- 重新计算source artifact manifest并要求等于expected
  `54116a...`；
- 复制到新install root，重设owner/installer/runner ACL；
- 对整棵安装树显式设置Medium标签并用`icacls /T`检查没有Low标签；
- 重新计算installed manifest，要求等于source；
- 创建空的ProgramData per-SID数据根并设runner Modify + Low标签。

真实运行（正常liuye ScheduledTask，Medium安装者）结果：

```text
installer_account = liuv17\liuwe
installer_sid = ...-1002
runner_sid = ...-1004
source/installed manifest SHA-256 =
  54116ace1da7b93617b0e8e6972d16e3ecf988b5df50220dcc3f170309179fcd
install checks all true (6/6)
install root no Low label; Medium label
data root empty, Low label, runner Modify
```

### 2.2 runner首次运行

新增`scripts/first_run_g52_4_host_runtime.py`。以真实pcm-runner运行
已安装的Host python：

```text
first-run result: all checks true (4/4), SID ...-1004
created/read-back/deleted in every directory:
  data, cache, temp, webengine_profile, webengine_cache,
  LocalAppData, RoamingAppData, logs, state, out
install_root_write_denied = true
TEMP/TMP/TMPDIR = <data root>\temp
```

首次运行还写了`launch-env.json`，包含：

- `MEDIASTUDIO_DATA_ROOT`、`MEDIASTUDIO_CACHE_DIR`、
  `MEDIASTUDIO_TEMP_DIR`、`MEDIASTUDIO_STATE_DIR`、`MEDIASTUDIO_OUT_DIR`；
- `LOCALAPPDATA`/`APPDATA`指向runner数据根内目录；
- `QTWEBENGINE_CHROMIUM_FLAGS`的user-data-dir/disk-cache-dir
  指向runner数据根内WebEngine profile/cache。

owner检查：10个目录及`launch-env.json`都继承runner Modify + Low标签；
install root未被修改。首次运行后installed manifest仍为`54116a...`，
无`__pycache__`/`.pyc`。

### 2.3 installed-runtime QtWebEngine normal-sandbox smoke

从正式安装根python运行更新后的smoke（模块枚举已改为**fail-closed**：
PowerShell `Get-Process.Modules`异常不再被吞，要求每个进程枚举成功且
module count>0）：

```text
all 11 smoke checks true
QWebEnginePage loadFinished ok, JS answer=42, toHtml正确
QtWebEngineProcess renderer count=1
native modules=98; outside install/Windows=[]
module enumeration failures=0
no --no-sandbox / --disable-web-security / disable-sandbox env
resources & locales paths under installed Host root
profile at ProgramData per-SID data root
```

模块路径按`install_root` / `windows_directory` / `other`分类；这只证明
路径归属，不把整个Windows目录宣告为可信组件白名单。

## 3. 阻断：installed Host PCM被production Authorizer拒绝

用安装出来的Medium python、真实pcm-runner（QApp前后`whoami /groups`
均确认为**Medium Mandatory Level**）运行完整Host预检：

```text
closure files=5380 bytes=1,493,506,288
closure digest (this installed path)=
  6275751e49711ad0912c0ebf382e478c9c9eacc8ab1817408bde785ea8f5a560
imports/QApplication/closure verify通过（同前）

production readonly audit: ok=false
  checked_files=5380 checked_dirs=416
  violations 全部为 c:\:
    add_file, add_subdirectory,
    write_extended_attributes, write_attributes,
    cannot_confirm delete (0x10000,error=32)
  other violations=[]
manual tree audit: files=5380 dirs=409
  all file/dir write/delete/writeDAC denied; all_write_denied=true

ProductionPCMAuthorizer.authorize ->
  PCMDenialCode.RUNTIME_DEPLOYMENT_NOT_READONLY
  first violation: {'path': 'c:\\', 'right': 'add_file'}
```

因此**播放未开始**：没有 Worker/ffplay、permit或cleanup结果；不能把本轮
写成完整Host PCM播放链通过。为确认诊断范围，探针有默认关闭的
`--allow-drive-root-ancestor-diagnostic`，仅允许“唯一违规是drive-root
祖先且手动树审计拒绝”时继续；生产Authorizer本身仍独立拒绝，所以即使
诊断flag也无法绕过授权，未执行任何生产代码削弱或权限改动。

### 3.1 原因与对之前证据的影响

生产readonly auditor从closure root向上遍历所有ancestors到drive root。
此机：

```text
C:\ owner = NT AUTHORITY\SYSTEM
NT AUTHORITY\Authenticated Users has explicit "Modify, Synchronize" on C:\
```

实际安装根的所有文件/目录和中间祖先均未报违规，只有`C:\`。
当前token Medium且`C:\` ACL给Authenticated Users Modify，所以audit失败。
这是机器ACL与生产策略的组合阻断，不是安装内容被写坏。

G5.2.1/2的Host preflight从`.cache`里的Low-labeled artifact启动，得到的是
**Low-integrity runner token**（本轮profile probe确认）。Low token无法
写Medium `C:\`，因此当时的ancestor审计通过，未暴露此C:\ ACL问题；
它们仍是真实验证，但不代表正常Medium runner的权限结果。安装根来自
Medium python时产生正常Medium runner，问题才显现。正式验收不能把
Low token结果当作Medium runner通过。

### 3.2 可用处理方向（本轮未擅自实施）

1. 管理员收紧此机`C:\` ACL，移除Authenticated Users在drive root的写入
   （owner SYSTEM；需要管理员，且属于全局系统ACL变更；未执行）；
2. 或由项目决定调整生产`check_runtime_deployment_readonly_for_current_user`
   的ancestor语义，使其区分drive-root（需安全论证、代码修改和回归测试）；
   本轮**未改生产代码或授权策略**。

机器仅有C:卷可用，无其他卷可绕过drive-root祖先。

## 4. 证据与当前结论

- evidence：`docs/evidence/m2_g52_4_formal_deployment_preflight.json`
- installer：`scripts/install_g52_4_host_runtime.py`
- first-run：`scripts/first_run_g52_4_host_runtime.py`
- 更新的Host child：`scripts/probe_g52_1_host_runtime_child.py`
  （whoami groups记录 + 默认关闭的诊断gate）
- 更新的WebEngine smoke：`scripts/probe_g52_3_webengine_smoke.py`
  （fail-closed模块枚举/非空module要求）

evidence结论：

```text
install + first-run + installed WebEngine = true
installed Host PCM playback = false / blocked
overall_local_deployment_preflight_ok = false
```

已通过：per-user非提权安装、安装根Medium验证、owner/runner ACL分离、
ProgramData每SID数据根、首次运行10目录写读回删除、安装根写入被拒、
installed runtime正常sandbox WebEngine真实页面/JS/Chromium/资源/98模块。

未通过/未做：installed Host PCM真实播放（生产授权前拒绝）；
per-machine Program Files安装器（UAC不可用）；正式installer卸载/升级/
签名；UI/Timeline/G5.3；CI。

本轮测试安装根、数据根、任务、ignored helpers将在证据保存后清理。
