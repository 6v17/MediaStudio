# M2 G5.3.1：Scope-limited威胁模型冻结与Windows实验计划

Status: **G5.3 implementation NOT started.** This is a design decision record
and executable experiment plan only. No Authorizer, Worker, ACL,
RuntimeClosure, pytest, runtime artifact or UI code was changed.
Baseline: `8eb5800c17a2d928e6cfce12c4a4f306c0ff7d1c`.

相关前置材料：

- `docs/m2-pcm-g5.3-preimplementation-threat-model-review.md`（G53-01..G53-12）
- `docs/evidence/m2_g52_4_2_readonly_semantics_regression.json`
- `docs/evidence/m2_g52_3_host_input_and_webengine.json`
- `docs/evidence/m2_g52_4_1_windows_acl_semantics.json`

## 1. 冻结的安全承诺（Scope-limited）

### 1.1 承诺内容（G5.3-S1）

在**支持的部署条件**下，面向普通受限运行账户`pcm-runner`及其普通的
受限token子进程，G5.3承诺：

> 在授权器验证runtime closure之后，到本次PCM执行链实际加载/执行所需的
> 进程、模块、DLL、插件和资源之前及期间，该受限身份不能修改、删除、
> 重命名、替换或通过ACL授权修改已安装的runtime closure，也不能修改/替换
> 其安装路径上受保护的目录组件；因此加载使用的字节来自只读安装根中
> 被capture的runtime，不被该受限身份在验证-加载窗口内篡改。

这是一个**权限与路径完整性承诺（permission/path-integrity guarantee）**，
不是通用的“验证过的字节与随后加载的字节永久绑定”承诺，也不是数字签名/
TPM/内核证明。

### 1.2 明确信任/排除项

**受信任（不在G5.3防护范围）**：

- 安装owner（本机为`liuwe`，以实际安装者为准）、
  Administrators、SYSTEM、具有备份/调试/取得所有权/内核权限的主体；
- 能控制Host进程代码/内存、注入模块、monkeypatch、调试器的攻击者；
- Windows OS组件（System32、WinSxS、系统loader及其他操作系统组件）；
- 用户显式安装/更新的受信软件、产品安装器维护操作。

上述主体可以替换runtime/ACL/加载器或控制进程；G5.3不承诺防它们。
**若它们参与目标威胁，本承诺失效，必须另立范围，不得用G5.3的结果宣传
防管理员/owner/SYSTEM。**

**在范围内但属于受限身份**：

- `pcm-runner`账户及它创建、继承其普通受限token的Worker、ffprobe、
  ffplay和其他普通子进程；
- 它可写的per-runner数据根、TEMP、lease、WebEngine profile/cache等
  区域内的内容，若这些内容成为可执行/可导入/可加载代码来源，仍属于
  G5.3必须验证或拒绝的风险（见G53-08）。

**不承诺/不在范围**：

- 防owner/admin/SYSTEM或已控制Host进程的攻击者（见上）；
- 物理声卡输出、音质、dummy audio测试之外的声学正确性；
- 编解码器对恶意媒体的内存安全/零日漏洞防护（媒体有独立hash/锁定
  机制，但不等于恶意输入沙箱）；
- 可用性/DoS、硬件故障、内核/驱动漏洞、固件、电源/侧信道；
- 未验证的UNC/DFS/网络共享、重解析点部署或非本地固定卷（见1.4）；
- QtWebEngine Host的完整性证明（见第2节边界）；
- 通用文件系统锁/强制字节绑定的实现（本轮明确不承诺）。

### 1.3 承诺成立所需的部署条件（必须冻结）

1. **支持部署根**：本地固定NTFS卷上的per-user安装根，路径为普通目录，
   安装根及祖先不能是junction/符号链接/重解析点；不能位于UNC/DFS。
   G5.2.4.2实际验证路径是本地C:卷的Medium标签per-user根。G5.3必须
   **证明或强制拒绝不符合该条件的部署**（不可只写在文档里）。
2. **ACL模型**：安装根由安装者维护，系统/管理员/安装者Full；runner只
   有RX（或等价只读执行权），不能写/删/改ACL/改owner；安装根所有祖先
   路径组件不能给runner `DELETE`/`DELETE_CHILD`/`WRITE_DAC`/`WRITE_OWNER`
   等路径替换能力；直接父/部署容器自身无写/创建权限。G5.2.4.2的
   `g52.4.2-windows-path-components-v1`规则是当前基线。
3. **身份与完整性**：runner为普通非管理员账户，Medium integrity；
   Worker/ffprobe/ffplay等执行子进程继承的token不能有升级/额外写权限。
   若子进程采用更低完整性（如Chromium sandbox renderer），应在边界中
   单独记录；不得存在未审查的高权限子进程。
4. **稳定性窗口**：在验证到加载/执行期间，ACL和受保护路径不被安装者
   修改；安装者/管理员的操作时点作为受信任维护窗口排除。
5. **运行时来源**：只加载安装根内closure文件，或明确列为受信OS/平台
   组件；不得从runner可写目录加载Python模块、DLL、MLT插件、配置脚本
   或脚本规则（需实验，尚待验证）。
6. **pycache**：已发布artifact由G5.2.2 build gate保证无
   `__pycache__`/`.pyc`/`.pyo`；runner不能在只读安装根创建它们；
   G5.3需验证真实运行不产生/不加载任何被遗漏的pycache。
7. **环境契约**：Worker/ffplay当前已有显式最小env/cwd；ffprobe当前
   继承Host环境（G53-04）是待实验项，未经验证不能自动视为满足。

### 1.4 “不承诺”与“待验证条件”不能混淆

Scope-limited不等于忽略实验。下列情况会使承诺不成立，而不是“已接受风险”：

- runner或它可创建的普通子进程实际能改安装根/祖先/closure文件；
- Worker/ffprobe/ffplay从runner可写的TEMP/lease/profile/data目录加载
  代码、DLL、插件或会执行脚本的配置；
- 支持部署路径含未验证的UNC/junction/reparse导致路径身份语义不一致；
- 子进程获得了比受信runner更高的权限或可写安装根。

如果实验证实这些情况，G5.3必须先修复或在承诺中明确收缩范围，不能
把它写成“Scope-limited所以无需处理”。

## 2. 保证边界：PCM执行链 vs QtWebEngine Host

### 2.1 G5.3范围内：PCM执行链

- `ProductionPCMAuthorizer`的验证、ticket/commit/permit/媒体锁逻辑；
- Authorizer在授权探测时启动的**ffprobe**（使用closure绑定的
  deployment-root ffprobe路径）；
- Worker进程：独立Python解释器、stdlib、site-packages mediastudio、
  MLT/FFmpeg DLL、MLT plugins、资源；
- Feeder到ffplay的链路、lease、PCM pipe、ffplay进程及它加载的
  runtime DLL、运行参数/环境/cwd；
- runtime closure文件的hash/权限/路径身份、安装根及祖先的ACL保护；
- 上述各加载器的实际加载来源验证（见实验矩阵）。

### 2.2 G5.3范围外：Host/桌面/QtWebEngine运行时

以下属于**Host runtime/UI边界**，不由G5.3的PCM授权承诺背书：

- Host进程在Authorizer运行前已import/加载的PySide6、Qt、QtWebEngine、
  Qt插件及其他GUI模块；
- QtWebEngine页面/Chromium renderer、GPU/utility进程、QtWebEngineProcess
  的映像、module/resource/locale；
- WebEngine profile/cache、GPU cache、DevTools/扩展资源；
- TimelineWindow/UI事件循环、桌面应用的任意代码、其他非PCM功能；
- 整个桌面Host在运行期间的完整性证明。

G5.2.3/G5.2.4.2的WebEngine smoke（本地页面/JS/toHtml、正常sandbox、
renderer路径、98个modules路径、resources/locales）继续作为
**部署/构建环境smoke证据**保留，但不得被引用为“G5.3已证明Host运行时
完整性”。若未来产品要对整个Host/QtWebEngine做完整性证明，应另立
范围、威胁模型、工作量和实验计划；G5.3不把桌面应用全部拖入PCM认证范围。

### 2.3 边界交叉点的处理

- closure捕获的`python`树虽然包含PySide6/QtWebEngine文件（因为完整Host
  打包树都入closure），G5.3的PCM加载核验只要求验证PCM执行链实际加载的
  Python/MLT/ffplay/ffprobe模块；不会承诺证明Host已加载的Qt模块。
- Authorizer运行所在的Host进程是**受信计算基座**；其内存/代码被注入
  属于排除项。G5.3验证的是该进程发起的PCM子进程加载路径与安装根权限。
- 若一个受信Host进程把WebEngine错误路径选进PCM拉起的ffplay/Worker
  环境，这仍属于G5.3范围（环境契约问题），即使QtWebEngine本身不在范围。

## 3. 统一实验基础设施与证据格式

### 3.1 共同实验设置

1. **基准artifact**：使用G5.2.4.2 clean构建（当前manifest
   `32d859639e6c322dfd2d328bcbb08d26ec253e1d3d7155c553fc9d3facffd85c`，
   5381文件/1,493,515,612 bytes）；任何新实验需记录实际manifest。
2. **真实环境**：per-user安装根、Medium pcm-runner、ProgramData per-SID
   可写数据根；先保存安装根及祖先ACL快照、token integrity、audit notes。
3. **隔离篡改环境**：仅在独立可写replica（ProgramData或明确授权的测试
   根）做破坏性替换；真实只读安装根只做access-rights/无害创建负向测试，
   不改实际受保护文件。
4. **时间线与加载**：真实时间戳（UTC+monotonic）、PID/PPID、进程
   command line、cwd、env keys（不含密码/密钥）、loaded module path、
   每个module的sha256（可通过安全副本hash或同一owner句柄hash；
   注意加载后文件可能已被映射，要记录采样时刻）、image path、
   resources/locales路径、file-open trace（ETW/ProcMon或实验harness的
   Win32 tracing）。
5. **窗口注入**：用测试harness在 verifier返回后/Popen前、Popen后/
   首次import前、ffplay verify/Popen之间等位置设置仅测试的延迟投递
   （不修改生产行为），并以可观察事件确认投递时刻；raw timing和sentinel
   文件hash必须保留。
6. **结论标签**：每项实验输出`pass | fail | gap_confirmed | not_applicable`。
   `gap_confirmed`（例如在有写者replica上验证后篡改成功被加载）是
   **实验事实**，不等于scope-limited承诺失败；只有第1.4节的in-scope
   条件失败才使G5.3 scope gate失败。每项必须写清是哪一类。

### 3.2 证据JSON格式（建议）

每个实验单独保存`docs/evidence/m2_g53_exp_<ID>_<date>.json`，建议字段：

```json
{
  "schema": "mediastudio.g53.experiment.v1",
  "experiment_id": "E05",
  "gap_ids": ["G53-05"],
  "code_commit": "8eb5800...",
  "artifact_manifest_sha256": "32d859...",
  "environment": {
    "install_root": "...", "data_root": "...",
    "runner_account": "LIUV17\\pcm-runner",
    "runner_integrity_sid": "S-1-16-8192",
    "deployment_volume_type": "local_fixed_ntfs",
    "reparse_ancestors": [],
    "acl_snapshot_before": "...", "acl_snapshot_after": "..."
  },
  "verification_events": [
    {"seq": 1, "utc": "...", "monotonic_ms": 0, "event": "verify_current_returned", "closure_sha256": "..."}
  ],
  "events": [
    {"seq": 2, "utc": "...", "monotonic_ms": 12.3, "actor": "worker",
     "pid": 0, "ppid": 0, "event": "image_load|module_load|file_open|popen|import",
     "path": "...", "sha256": "...", "result": "allowed|denied|not_found",
     "expected_class": "install_closure|os_trusted|runner_writable|other"}
  ],
  "loaded_modules": [
    {"pid": 0, "image_path": "...", "module_path": "...", "sha256": "...",
     "expected_class": "install_closure|os_trusted|runner_writable|other",
     "sampled_at": "..."}
  ],
  "tamper": {
    "target": "...", "before_sha256": "...", "after_sha256": "...",
    "injected_at": "verify_to_popen|popen_to_import|...", "observed_loaded": true,
    "detected": false
  },
  "verdict": "pass|fail|gap_confirmed|not_applicable",
  "scope_gate_effect": "pass|fail|informational|out_of_scope",
  "success_criteria_met": true,
  "limitations": ["..."],
  "raw_logs": [{"path": "...", "sha256": "..."}]
}
```

必须保存原始命令/日志及hash；不能只保存人工摘要。证据中不得含密码、
凭据或无关个人数据。

## 4. G53缺口→Windows实验矩阵

矩阵索引：

| 实验 | G53缺口 | 主要问题 | scope-limited gate |
|---|---|---|---|
| E01 | G53-01 | verify后→Worker Popen替换 | 真实根negative + 可写replica gap事实 |
| E02 | G53-02 | Worker进程内不重验/模块加载 | 真实根加载来源分类 + replica gap |
| E03 | G53-03 | ffplay verify→Popen/加载 | 真实根加载来源分类 + replica gap |
| E04 | G53-04 | ffprobe环境/加载/重验 | 真实根加载来源；runner可写来源=gate fail |
| E05 | G53-05 | junction/ancestor/hardlink/file ID | 路径eligibility/拒绝UNC-reparse + replica |
| E06 | G53-06 | QtWebEngine Host边界 | out-of-scope；边界确认 |
| E07 | G53-07 | pycache | 真实根无pycache/无加载；写者replica gap |
| E08 | G53-08 | lease/TEMP/profile代码加载 | 真实根无可写来源加载（否则gate fail） |
| E09 | G53-09 | ACL变化/审计时点 | runner不能改ACL + 可写replica gap |
| E10 | G53-10 | UNC/share-root支持范围 | 明确拒绝/单独验证；不直接沿用本地根 |
| E11 | G53-11 | 目录rename create权限精度 | 仅风险记录精度；不改变当前ok |

### E01 — verify后 → Worker Popen窗口（G53-01）

**问题/假设**：最后一次`launch.verify_current()`返回后，Popen前是否
仍能被替换且加载？当前代码无handle pinning/post-verify attestation。

**实验**：

1. 真实只读安装根：Medium runner在不修改实际文件的前提下做
   effective-rights probe、唯一新文件创建尝试（应denied）、父/祖先
   `DELETE_CHILD`/`DELETE`/`DAC`/`OWNER` probe；记录audit notes与
   manifest前后。
2. 独立可写replica：在`verify_current`返回后、Popen前用测试harness
   延迟，将Worker随后会加载的一个未提前缓存的closure文件原子替换为
   不同hash的sentinel；记录Popen真实发生、Worker子进程映像/modules、
   是否加载sentinel。

**成功标准**：

- Scope-limited gate：真实只读根的in-scope runner所有写/替换/ACL
  attempt均denied，manifest前后相同，无scope gate fail；
- 可写replica：可靠区分`gap_confirmed`（加载了替换sentinel）或
  `pass`（被检测/拒绝）；结果写入事件时间线，不把gap当作已修复。

**证据**：verify/Popen monotonic时间戳与PID、sentinel hash、loaded
modules、manifest前后、ACL audit、negative-control输出。

### E02 — Popen后 → Worker首次import前（G53-02）

**问题**：Worker启动后是否自验closure/权限？替换一个首次import时尚未
加载的模块/MLT DLL/plugin，是否能让Worker加载并执行？

**实验**：

- 真实根：核对Worker实际loaded modules路径/hash，全部应在closure或
  OS trusted分类；运行`-I -B`、显式env/cwd，worker不调用closure.verify
  的代码点纳入报告。
- 可写replica：Popen后但目标模块尚未导入前替换文件/插件；记录worker
  PID、首次import/initialize_mlt时刻、loaded module hash、plan/status。

**成功标准**：

- 真实根：Worker/MLT/FFmpeg/DLL/plugin所有加载路径均分类为
  `install_closure`或`os_trusted`，无runner_writable/other；
- 可写replica：若加载替换sentinel→`gap_confirmed`；若worker自身检测
  并拒绝→`pass`。Scope-limited gate只由真实根in-scope可写性决定。

### E03 — ffplay verify后 → Popen/加载窗口（G53-03）

**问题**：Feeder在Worker prebuffer之后才verify ffplay；verify与Popen
间的替换是否被ffplay加载？ffplay是否从非closure路径加载DLL/插件？

**实验**：

- 真实根：捕获ffplay PID/PPID、exe path、loaded modules/hash、cwd/env
  关键项、resources/plugins；对照closure及OS trusted分类；
- 可写replica：在ffplay `from_runtime_closure`返回后/Popen前替换
  ffplay.exe或一个仅ffplay稍后加载的DLL（不能选Worker已加载映射的）；
  记录加载结果/终端状态。

**成功标准**：同E02真实根分类；可写replica给出`gap_confirmed`或`pass`，
包含ffplay临时清理/退出结果；不将dummy audio当声卡验证。

### E04 — ffprobe授权探针的真实加载/环境（G53-04）

**问题**：Authorizer验证后多次执行ffprobe；它是否加载Host环境污染的
DLL/模块/插件？当前`_ffprobe_json`无显式env/cwd。

**实验**：

- 真实安装根Medium runner发起authorize，外部记录ffprobe每次PID、
  command line、cwd、继承环境关键项、loaded modules/hash、file opens；
- 在测试harness中给Host PATH/TEMP加入runner可写sentinel目录（仅测试
  环境），放置无行为/不可执行的sentinel文件或不具名测试DLL探测文件名
  打开；确认是否尝试加载；
- 用可写replica在closure verify后替换ffprobe路径验证TOCTOU，但真实根
  仅做negative control。

**成功标准**：

- 真实根：ffprobe的image/modules均属于install_closure或os_trusted，
  无runner_writable目录（PATH/TEMP/cwd/profile/data）来源；
- 若发现ffprobe继承Host env导致可从runner可写路径加载，**scope gate
  fail → G5.3必须修复**（例如显式最小env/cwd、重校验/绑定），不能
  以owner/runner env是“用户配置”而忽略。

### E05 — 路径身份：junction/ancestor rename/硬链接/file ID（G53-05）

**问题/假设**：当前manifest只按路径hash，无持久文件ID/root reparse
验证；路径身份与加载对象可能不一致。

**实验**：

1. 真实安装根：ACL negative control；检查deployment path/ancestors是否
   含reparse/UNC；记录`GetFinalPathNameByHandle`/file ID/volume serial
   与`Path.resolve()`结果。
2. 可写replica：
   - 在closure tree root处放junction到同内容副本/不同内容副本，
     调用capture/verify/from_runtime_closure/loader，记录是否检测；
   - rename/替换祖先目录（仅replica）、替换文件为硬链接到另一文件、
     验证后swap；
   - 记录file ID/nlink/真实路径及实际加载sentinel。

**成功标准**：

- 支持部署路径条件：实际部署根/祖先无reparse/UNC；否则eligibility
  检查拒绝（scope gate fail若接受）；
- 可写replica结果给出各机制的`gap_confirmed`/`pass`，明确根reparse
  是否漏检；只对本地NTFS得出scope-limited结论，不推及UNC/其他FS。

### E06 — QtWebEngine Host边界确认（G53-06）

**问题**：PCM授权是否误称覆盖Host已加载PySide6/Qt/WebEngine与Chromium
子进程？

**实验/审查**（非PCM scope gate）：

- 文档/测试断言检查：G5.3 PCM验收不得把已加载Host模块、WebEngine
  renderer/GPU进程、profile/cache列入“已验证加载”；
- 保留G5.2.3/G5.2.4.2 WebEngine normal-sandbox smoke作为部署smoke；
- 用现有qwebengine smoke记录进程树/modules/resources作为**边界描述性
  证据**，不纳入PCM runtime integrity gate。

**成功标准**：边界冻结被评审接受；PCM文档/测试不宣称WebEngine完整性；
若产品要求Host attestation，另立范围（不计入G5.3失败，但明确未做）。

### E07 — pycache（G53-07）

**问题**：artifact无pycache是否持续；python `-B`不阻止读取既有pyc；
运行时是否加载被closure跳过的pycache？

**实验**：

- 真实安装根：检查无`__pycache__`/`.pyc`/`.pyo`；运行Worker/ffplay
  后再次检查；记录Python `sys.modules`/`__cached__`（若可观察）；
- 可写replica：人为放一个合法/不合法`.pyc`与对应源码，观察Python是否
  从closure之外加载；在只读根以runner创建pycache尝试应denied。

**成功标准**：真实安装根前后均无pycache且无pyc加载证据；可写replica
若有被加载的pyc→gap finding/需 remediate；build gate仍需保留。

### E08 — 可写lease/TEMP/profile/cache是否是代码加载来源（G53-08）

**问题**：runner可写数据区能否被Python/MLT/ffplay当module/pyd/DLL/
plugin/config脚本加载？

**实验**：

- 真实Host/Worker/ffprobe/ffplay运行期间采集file-open/image-load/module
  paths；在lease/TEMP/ProgramData数据根预置benign sentinel文件
  （`.py`、`.pyd`、`.dll`、`.mlt`插件、配置）并标记；记录任何打开/加载
  尝试及结果；检查`sys.path`、env、cwd、MLT路径、ffplay参数。
- 不对真实根做写篡改；仅sentinel在可写区。

**成功标准**：无任何来自`runner_writable`的可执行/可导入/可加载
模块/DLL/plugin/脚本被加载；若发生→scope gate fail/必须隔离/修复。

### E09 — 权限审计时点/ACL变化（G53-09）

**问题**：authorize/ticket时audit通过，但Popen前只hash reverify，未重查
ACL；owner/管理员在窗口内改ACL是否使worker可从写→读（scope-limited
本身排除受信owner/admin，但需理解检测边界）。

**实验**：

- 真实根negative control：runner试图self-grant/write_dac/rename全部
  denied；运行前后permission audit notes；
- 可写replica：授权后Popen前由受控测试进程把closure文件改为可写/或
  给路径组件加删除权，观察后续verify/authorize是否再次检测权限；
  记录`gap_confirmed`/`pass`及实际加载。

**成功标准**：真实根in-scope runner不能改变ACL/权限（scope gate pass）；
可写replica若显示权限改变在Popen前不被再次检查→记录gap（由威胁模型
排除受信ACL写入者，不能误称已修复）。

### E10 — UNC/share-root边界（G53-10）

**问题/决策**：是否允许部署根位于UNC/DFS/share root？当前纯模型把
share root当本地卷根`parent=None`。

**实验/设计审查**：

- 冻结“G5.3仅支持本地固定NTFS、无reparse/UNC部署”；提交UNC/DFS
  路径进入deployment eligibility的负向测试建议（实际代码改动在后续
  实现阶段，本轮不改）。
- 若产品未来要支持UNC，必须另开实验验证SMB ACL、DFS引用、服务器端
  重解析、共享根DELETE/DC语义及网络断开行为；不能复用本地卷根结论。

**成功标准**：G5.3 scope文档/未来eligibility明确拒绝UNC（scope gate
不因UNC不通过；若实现接受UNC而无验证→fail）。

### E11 — 目录rename的create权限精度（G53-11）

**问题**：`PARENT_CREATE_RIGHTS`包含`add_file`与`add_subdirectory`；
目录组件rename风险记录是不是过粗？当前风险列表不参与`ok`判断。

**实验**：

- 在可写replica分别构造parent仅add_file vs仅add_subdirectory（加
  DELETE/DELETE_CHILD），实际rename/delete目录child，记录结果；
- 单元测试/Pure model记录风险是否应当区分文件/目录；若未来将
  `rename_replace_risks`用于授权决策，需精化；若仅记录，保留现状并
  写清边界。

**成功标准**：实验结果决定风险记录精度；不影响当前scope-limited授权
`ok`（因为delete authority自身已拒绝），但不得把该风险记录当安全
承诺。

## 5. 执行顺序与Go/No-Go

建议按以下顺序运行；每阶段失败先处理，不盲目继续：

1. **E01/E04/E08 real-installed negative + load inventory**：先回答
   正常Medium runner/真实Worker/ffprobe/ffplay是否只加载closure/OS，
   runner是否写denied，writable数据是否被加载为代码。这是scope-limited
   承诺的主要go/no-go。
2. **E05/E09/E10路径/权限边界实验**：确认支持部署条件、路径身份拒绝
   UNC/reparse，记录权限改变检测边界。
3. **E01/E02/E03可控可写replica篡改**：在确认写者前置条件后记录
   TOCTOU gap事实/是否检测；不要把gap_confirmed误报为scope gate通过。
4. **E07/E11低风险/精度实验**：pycache、create-right风险分类；E06仅
   边界确认。

G5.3.1退出条件（本轮）：

- 本文档被评审并接受为设计基线；
- Scope-limited承诺/排除项/支持部署条件冻结；
- PCM执行链与QtWebEngine Host边界冻结；
- G53-01..G53-11都有编号、实验、成功标准和证据格式；
- **没有修改生产代码/测试/ACL/artifact/UI，也没有声称任何实验已运行。**

G5.3实施前门槛（后续）：

- 在真实只读安装根上的scope-limited实验全部达到相应gate；
- 任何in-scope可写/可加载路径失败均有修复，不能以受信owner解释；
- gap_confirmed项在scope-limited边界下明确记录为“受信写者的理论风险”；
- 没有新的产品安全承诺超出本文件1.1–1.3。

## 6. 明确未做

- 本轮只写设计文档；没有改Authorizer、Worker、ACL、RuntimeClosure、
  tests、runtime artifact、UI或实验harness；
- 没有执行E01–E11实验，没有新篡改/加载记录结果；
- 没有CI或全量pytest通过声明；
- 没有开始G5.3实现、TOCTOU修复或PCM UI/默认启用。
