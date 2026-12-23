# M2 G5.2.1：正式Host部署根形态决策与只读权限预检

Status: **Host runtime prototype built and real cross-account read-only
preflight passed locally; no UI wiring, G5.3 monitor or production/CI
acceptance claimed**. Base: `374bc9f663eefaecda9217bb1829fd4369ffb431`.

这轮只回答：正式Host部署根应该包含什么、owner/runner/临时/用户数据权限
边界怎么定，以及这份完整Host runtime能否在真实只读ACL下导入并跑完整
PCM播放链。G5.2 Worker-only探针保持冻结，没有重复扩展ACL攻击矩阵。

## 1. 选定的正式Host部署形态

采用**单一Host安装根**，包含完整Host依赖和Worker所需runtime：

```text
<HostInstallRoot>/
  python/
    python.exe + stdlib + DLLs
    Lib/site-packages/
      mediastudio-0.33.0a0.dist-info + mediastudio/  (非editable)
      PySide6/ + shiboken6/ + 对应dist-info            (完整Host GUI依赖)
  runtime/                                             (MLT 7.42.0)
  bin/ffprobe.exe
  bin/ffplay.exe
```

与G5.2的Worker-only原型相比，Host root是同一个布局的**超集**：
Worker仍使用同一`python/python.exe -I -B`和同一个`start_pcm_stream`契约，
不需要另建第二套Worker runtime；Host的PySide6只是增加`python`树内容。
`capture_standalone_runtime_closure(root)`覆盖整棵`python`，因此PySide6/
QtWebEngine文件自然进入同一个closure；没有新增独立依赖清单/验证分支。

本轮实际安装的Host依赖来自`pyproject.toml`及本机wheel cache：

```text
PySide6-Essentials 6.12.1
PySide6-Addons     6.12.1
PySide6-WebEngine  6.12.1.140
shiboken6          6.12.1
```

- 4个wheel均以`--no-deps --no-compile --target <root>/python/Lib/site-packages`
  安装；没有editable安装，没有复制开发venv；
- `numpy`只在optional dev依赖里，`src/mediastudio`没有numpy import；
  Host runtime未打包numpy（owner验证evidence `numpy_not_bundled_dev_only=true`）；
- 原型artifact不包含pytest等dev工具。

Host runtime构建方式（本轮原型，不是最终installer）：

1. 取当前源码的G5.1 Worker-only standalone artifact副本；
2. 把上述4个wheel装进root内site-packages；
3. 生成closure、验证依赖、设ACL并做跨账户预检；
4. 预检结束删除ignored `.cache`副本，只保留evidence/脚本/本报告。

## 2. 权限边界

### 2.1 安装根（owner/安装器控制）

```text
SYSTEM                Full
BUILTIN\Administrators Full
install owner          Full
runner account         RX only，继承整棵Host安装根
```

- 安装/部署由owner（最终installer通常为管理员/安装账户）完成；
- runner可读/执行全部Host文件，但**没有写、删除、重命名、改ACL、加文件、
  创建子目录权限**；
- 安装根里不放可写用户数据、临时文件或lease；
- admin/owner可改ACL/替换文件属于当前威胁模型边界，不在“普通受限运行账户
  不能篡改”的保证内。

### 2.2 per-runner数据与临时目录（runner控制，位于安装根之外）

```text
<runner_user_data>/     pcm-runner Modify only (first-run/installer provisions)
<runner_temp>/          pcm-runner Modify only (TEMP/TMP/TMPDIR for runner)
```

- Host/PCM的临时目录、lease和工作数据不放到只读安装根；
- Host启动组合根需要显式选择`MEDIASTUDIO_RUNTIME_DIR=<HostInstallRoot>/runtime`；
- `ProductionPCMAuthorizer`的active-runtime pin仍使用现有RuntimeLayout，
  不绕过；
- `ffplay`的实际路径/cwd/env来自`PCMWorkerLaunch`，不是用户PATH；
- 真实Worker的lease从runner temp创建并回收。

**本轮发现的部署前提**：测试账户的`C:\Users\pcm-runner\AppData\Local\MediaStudio`
创建报`PermissionError WinError5`；因此不能假定`%LOCALAPPDATA%`路径自动存在
且可写。预检改用部署根外、显式provision且仅给runner Modify的
`runner_userdata`，并验证写/读回/删除。正式installer或首次运行必须显式
创建/修复等效的per-runner用户数据目录（例如`%LOCALAPPDATA%\MediaStudio`），
并在写权限审计中验证；本轮没有验证/profile ACL修复。

## 3. 真实跨账户Host预检结果

被测Host runtime是完整Host依赖原型（5358 closure files，
1,491,012,464字节），closure SHA-256：

```text
f28f117bc0c9acb657d76fc7ee7af38ce9d1bbef87ced8c722c209fba8db16bc
```

由当前用户正常登录会话的一次性计划任务→`CreateProcessWithLogonW`→
真实`LIUV17\pcm-runner`执行部署根Python：

```text
<HostInstallRoot>\python\python.exe -I -B
  <HostInstallRoot sibling probe>\g52_1_host_child.py
```

（凭据不写入报告/证据；一次性任务/launcher已删除。）
runner不是Administrators成员；whoami CSV确认pcm-runner SID；
sys.executable/sys.prefix/flags为部署根、isolated、safe_path、
dont_write_bytecode。launcher child exit0。

### 3.1 完整Host依赖导入与QApplication

在只读Host runtime、runner账户、`-I -B`下实测导入：

```text
PySide6 / QtCore / QtGui / QtWidgets
QtWebEngineCore / QtWebEngineWidgets / QtWebChannel
mediastudio.app / mediastudio.timeline_app
mediastudio.playback.pcm_production / pcm_host_adapter
mediastudio.ui.timeline_window
```

所有模块`__file__`都在Host安装根内；版本元数据与`PySide6.__version__`
一致。创建了`QApplication`（`QT_QPA_PLATFORM=offscreen`，
QTWEBENGINE_DISABLE_SANDBOX/--no-sandbox只用于预检），没有创建窗口、
没有实例化TimelineHost、没有接UI开关。

### 3.2 只读权限

生产`check_runtime_deployment_readonly_for_current_user(closure)`：

```text
before authorize:
  ok=true checked_files=5358 checked_dirs=417 violations=[]
after real Host playback:
  ok=true checked_files=5358 checked_dirs=417 violations=[]
```

独立Win32手动ACL审计（前/后）：

```text
files=5361 dirs=411
file_write=0 file_delete=0 file_write_dac=0
dir_write=0 dir_delete_child=0 dir_write_dac=0
all_write_denied=true
```

runner在部署根外的`runner_out`、`runner_tmp`、`runner_userdata`均实际
写/读回/删除成功；`tempfile.gettempdir()==runner_tmp`。

### 3.3 真实Host Playback完整链条

在真实ACL下使用完全导入的PySide6 Host runtime、真实Authorizer和
`ProductionPCMPlayback`（不是G5.2的底层手工链）：

```text
ProductionPCMPlayback
  -> ProductionPCMAuthorizer.authorize
  -> ProductionPCMPlayback.request_play
  -> PCMAuthorizationCoordinator/PendingBridge/controller
  -> ProductionPCMPlayback._open_epoch
  -> PCMWorkerLaunch.from_runtime_closure(closure)
  -> start_pcm_stream(..., launch=launch)
  -> real pcm_stream_worker
  -> PCMPlaybackFeeder
  -> deployed bound ffplay.exe
  -> natural cleanup/permit release
```

预检结果：

```text
authorize.allowed=true
production permission audit true
worker_pid=28072
ffplay_pid=7408
ffplay_exe=<HostInstallRoot>\bin\ffplay.exe
ffplay_returncode=0
terminal kind=completed, cleanup_confirmed=true
permit_released=true, active_epochs=0, activity=IDLE
handle state/outcome=completed/completed
worker_returncode=0, worker_cleanup_verified=true
expected/delivered/consumed_pcm_bytes=192000/192000/192000
handle closed/lease removed=true
revoke lifecycle=CLOSED active_epochs=0 lock_count=0
```

说明：受限runner无物理音频会话，预检只在进程内把
`PCMWorkerLaunch.ffplay_environment`的返回env追加`SDL_AUDIODRIVER=dummy`
（仅此headless覆盖；路径/cwd/权限/身份检查未mock）。生产代码未改；
这证明真实ffplay进程可以从只读Host runtime接收完整PCM并退出0，
不证明物理声卡输出。

### 3.4 Host runtime身份与时序

```text
closure_capture_s=10.699
verify_before_authorize_s=5.622
verify_after_host_playback_s=5.595
owner recapture after child == child captured digest == expected
no __pycache__ / *.pyc in Host runtime after run
```

owner在预检后重新capture Host closure：5358 files/1,491,012,464 bytes
与digest不变。真实Host Playback完成并revoke CLOSED。Host闭包包含PySide6/
QtWebEngine的全部文件，不依赖开发venv或机器Python site-packages。

## 4. 证据

- 子进程预检脚本：`scripts/probe_g52_1_host_runtime_child.py`
- 合并证据：`docs/evidence/m2_g521_host_runtime_preflight.json`
- child checks：23项全部true
- owner checks：6项全部true（含owner closure未变、runner非管理员、
  launcher exit0、无pycache、numpy dev-only）
- 合并`all_checks_ok=true`

所有Host预检测试任务、launcher、ignored `.cache` Host部署副本（约1.5GB）、
runner用临时/用户数据/输出目录均已删除；证据JSON不含测试账号密码。

## 5. 正式装机前仍需完成/边界

- 本轮是Host runtime**原型构建+只读权限预检**，不是正式installer：
  尚无签名安装包、安装/升级/卸载、
  系统级安装目录选择、离线依赖完整清单固化；
- Host runtime依赖wheel由本机cache安装，正式构建必须把wheel来源/hash/
  安装步骤变成可复现build；
- 尚未接UI：没有创建TimelineWindow、没有启用新Host-adapter UI开关，
  PCM仍非默认，Legacy WAV仍默认；
- 预检没有运行G5.3运行中身份监控/TOCTOU；仅在启动/完成后做closure验证；
- pycache约束仍是既有边界：本轮Host artifact构建后与运行后都无
  `__pycache__`/`.pyc`，使用`-I -B`；但closure/permission审计依然排除
  pycache/pyc，正式打包必须把“artifact不含pyc”作为硬门槛或改纳入身份，
  不能只靠`-B`；
- 没有全量pytest/CI；没有声卡听音；没有跨所有设备/媒体验证；
- G5.2 Worker-only ACL探针保持冻结，不在此轮重复。

结论：正式Host部署形态已有可执行原型：完整PySide6+应用+MLT+FFmpeg放在
一个只读安装根，runner只读执行，临时/用户数据在根外由runner可写。
下一阶段应做正式installer/build artifact与首次运行数据目录provision，
稳定后再进入G5.3。
