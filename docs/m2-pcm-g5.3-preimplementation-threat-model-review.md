# M2 G5.3实施前：只读威胁模型与TOCTOU缺口审查

Status: **G5.3 pre-implementation read-only review only.** No production
code, tests, ACL, runtime artifact or UI was changed by this review.
Baseline: `7bdf2da2e2d14482a075f4c7ea0b74d93fcd521c`.

本审查回答一个问题：**授权器验证过的运行时，在真正被Worker、MLT、
ffplay、QtWebEngine加载和执行之前，是否还能被替换或改变？**

结论先行：**G5.2.4.2已证明普通Medium runner在当前ACL下不能改安装根，
但没有建立“验证过的字节就是随后被加载的字节”的端到端保证。代码仍是
path-based、point-in-time验证；存在理论TOCTOU和路径身份/子进程覆盖缺口。**
当前没有证据表明普通受限runner能利用这些缺口，因为安装根ACL已拒绝其
改动；若写入者拥有安装根写权限（owner/admin/SYSTEM，或未来ACL/部署
回归），这些缺口就是真实的验证-加载不一致问题。G5.3应先把威胁模型、
可承诺保证和受控实验定清楚，再写生产代码。

## 1. 审查方法与当前可信基线

只读静态审查了以下生产路径与现有证据：

- `src/mediastudio/engines/mlt/pcm_runtime_identity.py`
  （closure capture/verify、manifest、reparse检查、permission collector）
- `src/mediastudio/engines/mlt/pcm_runtime_permissions.py`
- `src/mediastudio/engines/mlt/pcm_authorization.py`
  （authorize/ticket/permit/media lock/ffprobe）
- `src/mediastudio/engines/mlt/pcm_stream.py`
  （Worker启动、lease、Popen）
- `src/mediastudio/engines/mlt/pcm_worker_launch.py`
  （closure-issued launch、env/cwd/command）
- `src/mediastudio/engines/mlt/pcm_stream_worker.py`
  （Worker实际import/MLT初始化/run）
- `src/mediastudio/engines/mlt/runtime.py`
  （DLL目录、MLT路径、runtime_info hash gate）
- `src/mediastudio/playback/pcm_production.py`、`pcm_feeder.py`
  （Authorizer→Worker→Feeder→ffplay时序）
- 既有本机证据：
  - `docs/evidence/m2_g52_4_2_readonly_semantics_regression.json`
  - `docs/evidence/m2_g52_3_host_input_and_webengine.json`
  - `docs/evidence/m2_g52_4_1_windows_acl_semantics.json`

当前已证明的真实环境事实（G5.2.4.2）：

- 正式per-user安装根为`C:\Users\liuwe\AppData\Local\Programs\MediaStudio\
  HostRuntime`，Medium标签；runner `pcm-runner`只有RX，不能写入/删除/
  改DAC/改owner，连直接父链上的危险权限也为拒绝；
- 真实Medium runner运行G5.2.4.2新readonly audit和完整Host PCM链通过：
  5381文件、416目录、violations=[]，Authorizer allowed，Worker/Feeder/
  ffplay自然完成，cleanup与permit释放验证通过；手工closure树审计仍全部
  write/delete/writeDAC denied；
- 但当前证据是**授权时刻**的权限和hash检查；未记录从验证结束到每个
  loader实际打开文件之间的完整事件序列。

## 2. 保护资产、攻击者与边界

### 2.1 必须保护的资产

1. closure文件字节和目录结构：Python解释器/stdlib、mediastudio、
   PySide6/Qt、MLT/libs/plugins、ffprobe/ffplay、QtWebEngineProcess/
   resources/locales；
2. closure根和所有祖先路径的组件身份（不能rename/delete/replace）；
3. `RuntimeClosure.manifest_sha256`与已发行grant/permit/ticket在内存中的
   绑定；
4. 后续执行对象的身份：每个Worker/ffprobe/ffplay/QtWebEngine子进程实际
   映射的exe、DLL、Python模块/资源；
5. 媒体输入和lease/data之外，不能被误当作代码的可变数据区。

### 2.2 本轮威胁模型边界（建议G5.3显式冻结）

**在范围内**：普通受限`pcm-runner`及它可创建的同一完整性/账户token
进程；它们可以写自己的data/temp/webengine_profile/cache，不能写安装根
（G5.2.4.2已实测）。它们可能尝试路径替换、junction/reparse、硬链接、
race、子进程环境/加载路径混淆。

**明确不在范围内**：安装owner（`liuwe`）、Administrators、SYSTEM、
拥有调试/备份/取得所有权/内核权限的主体，以及能直接写Host进程内存或
注入代码的同进程攻击者。它们可改安装根/ACL/注入进程，当前closure和
审计器都不承诺防它们。**G5.3不能把这个边界模糊成“防住了所有本地攻击
者”**；也不能把owner/admin改文件当作普通runner的攻击成功。

**外部信任**：Windows OS组件（System32、WinSxS等）在closure外，当前
只作为受信平台依赖；系统DLL升级/第三方系统组件不属于安装根完整性。
若以后要证明这些组件，需单独设计签名/哈希/目录白名单，而不是把整个
`C:\Windows`当可信白名单。

**部署路径边界**：G5.2.4.1/G5.2.4.2只验证了本地Windows卷根/普通NTFS
目录。`pcm_runtime_permissions.DirectoryComponent`当前把UNC/share root
也表示为`parent=None`，从而会套用“卷根自身DELETE不算授权输入”的规则；
但网络共享、DFS、重解析点、SMB服务器ACL未验证。G5.3要么明确拒绝UNC/
非本地固定卷部署，要么单独验证其share-root语义；不能直接沿用本地卷根
结论。

## 3. 当前验证→加载时间线（代码证据）

### 3.1 Authorize阶段（尚未启动Worker）

`ProductionPCMAuthorizer._try_authorize()`：

1. `_validate_environment(self._runtime)`：
   `closure.verify()`（重hash所有closure文件）+
   `check_runtime_deployment_readonly_for_current_user`权限审计 +
   bound ffprobe/ffplay检查；
2. 随后对每个音频/占位资产执行`_probe_audio(self._runtime.ffprobe_path)`，
   即`_ffprobe_json`里的`subprocess.run([ffprobe,...])`；
3. 再计算媒体hash/媒体锁；
4. mint grant。

缺口：第1步验证之后，第2步才真正执行ffprobe；每个`_ffprobe_json`
调用前没有再一次closure verify。且`_ffprobe_json`的`subprocess.run`没有
传显式`env`/`cwd`，会继承Host环境；`PCMWorkerLaunch`对Worker/ffplay有
显式最小环境，但Authorizer的ffprobe路径没有同等环境契约。ffprobe
是否有动态DLL从环境PATH加载，需G5.3用真实模块记录验证。

### 3.2 Epoch验证与Permit

`verify_epoch_verification()`在无锁重活中调用`_validate_environment`，
结束后只再次检查grant generation/lifecycle/media locks，然后把ticket
标记`VERIFIED`；`commit_epoch_verification()`不重hash runtime，也不再
做readonly审计，只检查manifest字段和媒体锁身份。随后
`authorization_for_stream_start()`检查project/base_dir/placeholder并标记
`_launched_permits`，**本身不做closure.verify/权限审计**。

这提供多个权限/身份检查点，但它们仍是离散的“检查时刻”；verify期间
和ticket/commit之间是点时间窗口。普通runner在当前ACL下无法利用写权限；
若威胁模型包含owner/admin/ACL回归，需要G5.3处理。

### 3.3 Worker启动：最后一次父进程verify→Popen

`ProductionPCMPlayback._open_epoch()`：

1. `authorization_for_stream_start()`（标记permit已可能启动）；
2. `PCMWorkerLaunch.from_runtime_closure(authorizer.runtime_closure)`：
   校验布局并`closure.verify()`；
3. `start_pcm_stream(..., launch=launch)`：
   - 第929行 `launch.verify_current()`——最后一次父进程closure.verify；
   - 读取runtime manifest version字段；
   - 创建递归临时lease目录、写snapshot.json、Project.load、
     plan_audio_export、写launch.json、打开worker.stderr.log；
   - 第965行 `subprocess.Popen(command,...)`启动
     `python.exe -I -B -u -m mediastudio.engines.mlt.pcm_stream_worker`。

`verify_current()`返回后到`Popen`之间有租约/项目/计划/JSON/日志文件等
工作；G5.2.4.2实测一次完整closure verify约5.58秒，说明完整hash检查本身
昂贵；但**这段post-verify窗口没有单独计时/测量**。任何原子replace可以在
窗口内发生；没有持久的文件句柄、目录句柄、文件ID或USB/卷快照来阻止。

### 3.4 Worker子进程内部

`pcm_stream_worker.main()`一开始就：

```text
从lease/launch.json读取plan/runtime_root
import mediastudio.core.project / audio_export_plan / audio_export_s1/s2 / runtime
prepare_environment(layout)
Project.load / plan_audio_export
build_s1_audio_graph / build_s2_audio_graph
initialize_mlt -> import mlt7 / Factory.init
Consumer.run
```

Worker不调用`closure.verify()`，不调用`check_runtime_deployment_readonly_
for_current_user`，也不调用`runtime.runtime_info`的artifact hash gate；
它只检查recomputed plan_id、authorization profiles、runtime版本/binding
字段与graph info一致。Python解释器、stdlib、site-packages、Qt/PySide、
MLT/FFmpeg DLL的加载发生在父进程verify之后；没有子进程加载后attestation。

`runtime.runtime_info()`虽然有manifest artifacts hash检查，但：

- worker的S1/S2 builders只调用`initialize_mlt(layout)`，不调用
  `runtime_info()`；
- 即使调用，它也是先`initialize_mlt`再hash，属于加载后检测，不是加载前
  的加载来源证明。

### 3.5 Feeder→ffplay

Feeder线程先`opener()`启动Worker，等待PCM prebuffer，然后才调用
`_ffplay_factory()`：

- `ProductionPCMPlayback`里的factory再次
  `PCMWorkerLaunch.from_runtime_closure(authorizer.runtime_closure)`，会
  `closure.verify()`一次；
- 接着`default_ffplay_factory(str(launch.ffplay_path), cwd=..., env=...)`
  直接`subprocess.Popen`；没有在Popen前再调用`verify_current()`；
- Popen后没有ffplay加载模块/DLL/资源的加载后身份核实。

因此Worker和ffplay的verify不是同一个时间点：Worker先启动并运行，ffplay
在prebuffer之后才被验证/启动；两次检查之间runtime可能变化。进程内
ffplay收到环境/路径来自closure-issued launch，但没有Windows image-load
attestation。

### 3.6 QtWebEngine/Chromium

现有G5.2.3/G5.2.4.2 smoke证明：从installed Host root启动
`QWebEnginePage`、JS、toHtml成功，QtWebEngineProcess renderer路径在
安装根，98个native modules路径均在安装根/Windows，resources/locales
路径来自安装根，正常sandbox成功。

但这不是生产授权路径的加载前后保证：

- QtWebEngine/PySide6文件**文件字节**在Host build的`python` tree closure
  内（因为整棵python树被hash）；但生产代码没有像Worker/ffplay一样在
  QWebEngine页面/Chromium子进程启动前对特定资源/子进程做closure-bound
  launch或加载后attestation；
- Host应用进程（依启动import路径，包括PySide6/Qt/WebEngine等模块）在
  Authorizer运行前已导入/加载；在内存中已加载的DLL/Python模块不能由
  后续文件hash证明是安全的；
- `QtWebEngineProcess.exe`、renderer/GPU/utility子进程由Qt/Chromium
  自行创建；没有父进程对其映像路径/模块/hash/命令行资源路径进行
  post-spawn核验；
- QtWebEngine profile/cache/user-data位于可写data root；这类可变数据
  不在install closure中，需明确其不可作为代码加载来源或加沙箱/校验
  边界。

### 3.7 路径身份与reparse/硬链接

`capture_runtime_closure`/`capture_standalone_runtime_closure`在capture时
对root做`.resolve()`，但：

- `_manifest()`对树内dir/file entries及file root做`lstat`并拒绝reparse，
  但**没有对closure tree root本身或祖先做reparse/junction的最终对象
  检查**（walk开始于`path.is_dir()`/`os.walk(path, followlinks=False)`）；
- `_sha256_file()`按路径`open()`，没有持有long-lived文件句柄；manifest
  只有path/size/sha256，没有volume serial/file ID/nlink/最终解析路径；
- `PCMWorkerLaunch.from_runtime_closure`的`_validate_layout`用
  `Path.resolve()`比较路径字符串；这不是对文件身份或挂载点的锁定；
- 媒体有`_LockedMedia.acquire`（Windows `CreateFileW`共享模式0x1，持续
  持有到permit释放，并验证file_id）作为对照；runtime没有任何对应的
  持久句柄/身份锁。

因此TOCTOU不限于文件内容字节：目录/junction/祖先rename、硬链接替换、
重新解析路径都可让“验证对象”和“实际加载对象”不一致。普通Medium
runner当前ACL下不能写安装根或祖先；但这些路径身份缺口在没有ACL保护
或权限回归时未被代码本身关闭。

### 3.8 可写数据/临时目录

lease/snapshot/launch.json/status/日志、WebEngine profile/cache、
ProgramData per-SID数据根是**有意可写**的。当前Worker启动使用`-I -B`、
显式最小env、cwd=deployment_root、TEMP/TMP/TMPDIR=lease；理论上这些可变
目录不应被当作可执行/可导入代码来源。但需要G5.3用真实加载记录确认：
MLT/PySide/ffplay/QtWebEngine不会从TEMP/profile/lease加载DLL、插件、
Python模块或配置脚本（或证明这些加载内容经过各自签名/沙箱边界）。
这是“可写数据不得影响代码加载”的覆盖问题，不是已知漏洞。

### 3.9 其他身份残余

- **pycache**：`_manifest()`与permission collector跳过
  `__pycache__`/`.pyc`/`.pyo`；G5.2.2 builder硬门禁拒绝artifact中的
  pycache，Worker用`-B`阻止写入，但`-B`不阻止读取已存在pyc。G5.3需明确
  runtime是否保证无任何可被Python考虑的pycache，或将pycache纳入身份/
  拒绝加载；否则这是closure盲区。
- **同进程信任**：`RuntimeClosure`是普通Python dataclass；Authorizer/
  Playback/Host import在验证前已经运行。拥有Host进程代码注入、调试、
  monkeypatch、管理员权限的主体不属于防护范围；G5.3不应宣称能防已取得
  进程控制权的攻击者。
- **权限审计是时间点检查**：`from_runtime_closure`与`verify_current()`只
  重hash，不重新调用readonly permission audit；authorize/verify ticket
  时的ACL检查不会在Popen前再次检查。普通runner无法self-grant，但ACL
  变化（owner/admin）不会被后续verify发现。

## 4. 缺口清单

级别是“若写入前置条件成立时的完整性风险”，普通runner当前ACL下不能
直接写安装根；不把owner/admin/SYSTEM算普通runner。

| ID | 缺口 | 级别（条件性） | 当前证据/状态 |
|---|---|---|---|
| G53-01 | 父进程最后一次hash验证到Worker `Popen`/loader之间无handle-pinned字节保证；无加载后attestation | 高（有写入者时） | `pcm_stream.py` line929 verify → line965 Popen；无后续verify |
| G53-02 | Worker子进程不重验closure/权限，只检查plan/auth/runtime版本；已加载Python/stdlib/MLT模块未对closure核对 | 高 | `pcm_stream_worker.py`；`runtime_info` hash gate不在worker调用链 |
| G53-03 | ffplay在Worker prebuffer之后才verify并Popen；verify→Popen无再次verify/加载后核验 | 中高 | `pcm_feeder.py` line317-339；`pcm_production.py` line107-112 |
| G53-04 | ffprobe在authorize初始verify之后被多次执行；无即时reverify，且继承Host env/cwd | 中高 | `pcm_authorization.py` line589/621/449 |
| G53-05 | root/祖先的junction/reparse、硬链接、文件ID/卷序列、最终路径未做持久身份pin；`_manifest`只检查树内entries | 高（有写入者时） | `pcm_runtime_identity.py` `_manifest`/`_sha256_file`；对比`_LockedMedia` |
| G53-06 | QtWebEngine/PySide6已加载代码及QtWebEngineProcess/Chromium子进程/resource/locales无production launch前后attestation；profile/cache可变 | 中（看G5.3是否覆盖Host UI） | G5.2.3 smoke只记录路径/98 modules；非production授权路径 |
| G53-07 | `__pycache__`/pyc不在closure；build gate存在但运行时不验证无pycache | 中 | `_manifest`/permission skip；`-B`仅阻止写 |
| G53-08 | 可写lease/temp/profile/cache是否可能被MLT/Qt/ffplay当插件/模块/配置加载，未做真实加载记录验证 | 中（待实验） | 当前env/minimal/cwd是隔离基础，未证明所有loader行为 |
| G53-09 | readonly权限审计只在authorize/ticket检查，Popen前仅hash reverify；ACL变化不监测 | 低中（需ACL写入者） | `_validate_environment` vs `from_runtime_closure`/`verify_current` |
| G53-10 | UNC/share-root语义未验证，纯逻辑却把share root当local volume root的`parent=None` | 低（需UNC部署） | G5.2.4.1/G5.2.4.2仅本地卷 |
| G53-11 | `PARENT_CREATE_RIGHTS`同时含add_file/add_subdirectory；对目录组件rename风险记录过粗 | 低（仅风险记录，不决定ok） | G5.2.4.2 pure model; 若未来风险用于决策需精化 |
| G53-12 | 同进程/管理员/owner/SYSTEM可改manifest、DLL、内存、ACL | 边界，不在范围内 | 必须显式写入威胁模型；不是可修复TOCTOU bug |

注：G53-01与G53-05只在有写入者能修改安装根或其路径时成立；当前
`pcm-runner` Medium不可写（G5.2.4.2实测），因此不能说“普通runner可
直接利用”。但代码的保证要诚实地描述为“验证时刻一致”，不能声称
“验证过的字节一定被加载”。若G5.3把owner/admin/SYSTEM定义为可信、
且证明所有子进程继承受限token并不获写权限，则可以是明确的scope-limited
保证；这是需要冻结的设计选择，不能靠假设。

## 5. G5.3建议审查结论与验收门槛

建议G5.3先固定以下承诺之一，再决定实现量：

1. **Scope-limited只读部署承诺**：信任owner/admin/SYSTEM，证明当前
   `pcm-runner`及所有子进程在加载期都没有对安装根/祖先的写、替换或
   ACL修改能力，且权限/ACL不会在该窗口变化；明确不宣传防特权攻击者。
   此路径仍需处理G53-05/06/07的路径身份/覆盖解释，并补真实加载记录。
2. **强化的验证-加载绑定承诺**：若要求即使中途有写者也保证加载字节
   等于验证字节，需要设计handle/目录身份pin、reparse/硬链接拒绝和
   loader前/后attestation；父进程持有句柄、限制共享模式、验证子进程
   loaded modules/hash等。此方向的实现成本与loader兼容性（Python/
   ffplay/Chromium）需先做实验，不能直接上生产。

验收/实验门槛（建议）：

- **真实Windows进程时序记录**：记录grant authorize、ticket verify、
  `from_runtime_closure`、`verify_current`、Popen、Worker首个import、
  MLT/ffmpeg加载、ffplay Popen、QtWebEngineProcess/Chromium子进程模块；
  至少包含时间戳、PID、映像路径、loaded module paths/sha256、资源/locales。
- **受控篡改实验**：只在可写临时replica/测试token下，分别插入
  ①verify→Popen之间替换未加载DLL/模块；②Popen→首次import之间替换；
  ③ffplay verify→Popen之间；④ffprobe verify→执行之间；⑤junction/
  ancestor rename/hardlink swap。记录是否被检测/实际加载了替换字节。
  真实只读安装根只做negative control（runner写/rename必须denied）。
- **路径身份测试**：root和祖先的junction/rename、文件ID/卷序列/nlink、
  final path expansion、缺少FILE_FLAG_OPEN_REPARSE_POINT/pinned handle
  的行为；对UNC/share root决定拒绝或单独验证。
- **子进程覆盖**：Worker/ffprobe/ffplay/QtWebEngineProcess/Chromium子进程
  的实际exe/module/resource与closure/manifest对照；OS组件与安装根外
  依赖分类，不把整个Windows目录当可信白名单。
- **数据/临时路径**：确认lease/TEMP/profile/cache中的任何文件不会成为
  Python import、MLT plugin、Qt/WebEngine config/plugin/DLL加载来源，
  或用沙箱/签名限制。
- **可写数据/可变环境**：只读安装根、path组件权限、pycache、环境变量、
  cwd、Loader search path均需纳入真实环境测试；dummy audio证据只证明
  PCM数据链/生命周期，不证明声卡输出。
- **回归**：保留G5.2.1/2/4及G5.2.4.2 permissions/authorization测试；
  G5.3新增的pinning/attestation不得破坏真实installed Medium PCM与
  WebEngine normal-sandbox。

## 6. 明确未做

- 没有改生产代码、测试、README或runtime artifact；
- 没有运行新的篡改实验、ETW/ProcMon加载追踪或真实进程module hash对比；
- 没有声称发现可直接利用的普通runner漏洞；当前ACL证据是反证；
- 没有进入G5.3实现、UI接线、PCM默认启用或运行时TOCTOU修复；
- 没有CI通过声明、没有全量pytest；
- G5.2.4.1 review提出的UNC/share-root和`add_file+add_subdirectory`
  精度问题已纳入缺口清单，未在本轮修改。

**下一步**：以本报告为G5.3设计评审输入，先决定威胁模型与“只读部署
承诺”范围，再交付真实Windows加载/篡改实验方案；不要在没有这些决定
前直接写生产TOCTOU监控代码。
