# Phase 1.8.4-7C-3 / Stage S — Acceptance Standard v1.2 Proposal

## 0. 状态、依据与效力

**v1.2是解决第二轮独立审查执行级问题的待审草案；尚未批准，不生效，不授予任何验收PASS，不授权实现或测量。**

- 基线HEAD：`d096f415bf1afd4555f29a4475266b9b0fa0ec9e`。
- v1原文、v1.1提案、两轮独立审查、provenance addenda、历史raw全部原样保留；本文件是唯一新增文档。
- 未改代码/测试/阈值/MLT/Worker/调度器/raw；未跑测试/MLT/300秒；未进入Stage C或正式播放。
- 当前事实不变：S6.4硬数据/供给/容量PASS、历史provenance已关闭；RT-CA仍未批准/未追授S6.4，UX未建立，资源容量/泄漏NOT_EVALUATED，Stage S整体未通过，正式播放仍WAV。
- 本提案保留v1.1已正确的实质门槛，只修来源/证据流程、campaign与独立运行定义、机器标签和Windows工具边界。与v1.1冲突处以本v1.2为准；批准前v1.1仍是草案历史，不自动被替代为生效标准。

## 1. 保留不变的验收边界

1. Hard supply、工程调度、UX、资源operational safety/capacity/leak相互独立，不混判。
2. RT通过仍是弱性质`rt_ca_admission`，不是质量、余量、安全或UX-SLO。
3. 固定已提议profile标识**`S6-normal-fixed-100ms-v1.1`**（刻意保留该profile ID，不因标准版本重命名）和常量：
   - `T=100_000_000ns`固定，不接受run参数自动放宽；
   - nominal19200B/tick、192000B/s、normal prebuffer96000B、caps384000B/readchunk32768B；
   - `time.perf_counter_ns`同一运行同单调时钟。
4. 对齐计划验证`S_k==D_k`；周期边界唯一为`D_k+T`。全部预定ticks必须严格：
   `call_start_ns < D_k+T`且`call_return_ns<D_k+T`。最后tick用虚拟下一周期；prebuffer时间不纳入。非对齐/其它profile→NOT_EVALUATED。
5. 全ticks population，不删首尾/outlier，不best-of；分布只强制报告、不参与弱准入判定；`overdue`不作通过条件。RT-QUALITY未定义，需另预批准。
6. 最低正式集合仍为**≥2个独立新Handle正式runs，各≥300秒且≥3000预定ticks**，全部AND；预检不算，失败/无效不补。
7. 没有批准UX数值SLO，保持`NOT_ESTABLISHED`；资源框架未批准数值envelope/leak时不能PASS；历史S6.4不追溯。
8. 既有的硬供给、前置条件、证据容量、生命周期/来源硬前提高于任何RT/资源标签：前置无效只能INVALID/NOT_EVALUATED，不能PASS。

## 2. Source Snapshot与Evidence严格分离

### 2.1 Source Snapshot（被测source）

Campaign运行前由独立审查固定一个不可变`source_snapshot`，建议文档记录：

```json
{
  "source_snapshot_id": "...",
  "source_snapshot_sha256": "<canonical manifest digest>",
  "approved_code_commit": "<git commit containing approved source>",
  "entries": [
    {"role": "verification_script|helper|test|production_pcm|config_profile|fixture|tool_runtime|...",
     "path": "...", "git_blob": "...", "sha256": "...", "size_bytes": 0}
  ],
  "profile_id": "S6-normal-fixed-100ms-v1.1",
  "source_required_clean": true
}
```

- `source_snapshot_sha256`按预先固定的canonical序列化/排序对完整entries与profile计算，不只是git commit名。Entry至少覆盖实际测量路径使用的验证脚本/helper、生产PCM/Worker相关文件、运行配置/环境变量、真实MLT/ffmpeg等工具版本身份和输入fixture/expected PCM hash。由批准manifest明确完整文件集；遗漏影响行为的文件→审查/来源无效。
- 一个campaign的全部正式runs必须具有**相同`source_snapshot_sha256`**，逐文件git blob/SHA一致；代码、验证脚本、配置、生产输入任一变化需新source snapshot、新campaign与独立批准，不能在同一最低集合内换版。
- source identity以实际文件字节/git对象hash与manifest核对，不只信`git status`。不能通过`assume-unchanged`、skip-worktree、忽略规则或改名把被测变更藏出snapshot。

### 2.2 actual HEAD与批准快照的关系

每个run前独立执行并记录真实`actual_head = git rev-parse HEAD`，不能复制常量：

- **关系A**：`actual_head == approved_code_commit`。
- **关系B（证据-only后代）**：`approved_code_commit`是`actual_head`的祖先，且从批准提交到actual HEAD的git diff只包含**允许的evidence/documentation路径**；同时本次重新计算的source snapshot逐项hash仍等于批准快照。
  - 允许路径必须由manifest显式列出/限定，例如`docs/evidence/**`、`docs/**`审计报告、`README.md`、`pytest-summary.txt`等非被测文档；默认不能包含`src/**`、`scripts/**`、`tests/**`、构建/依赖/配置或被测量import的任何文件。
  - 允许路径列表不能包含通配到source的目录；路径规范化防symlink/大小写绕过。证据输出目录不能同时承载被import的验证代码。
- 其它关系（无关分支、protected路径改动、source hash不符、dirty source）→`SOURCE_INVALID`，该run证据无效且campaign不得PASS。记录`ancestry`、`changed_paths_since_approved`、`source_snapshot_match`。
- 关系B只为让两次run间可以提交/保留证据而不被迫改动HEAD的代码版本；**不能**把actual HEAD的变化当作放宽或升级被测代码许可。

### 2.3 运行期dirty与anti-bypass规则

每个正式run启动读取前（在写任何新raw之前）捕获：

```json
{
  "captured_utc": "...", "actual_head": "...", "approved_code_commit": "...",
  "git_status_porcelain": "...", "dirty_paths": [],
  "source_dirty": false, "allowed_generated_outputs": [],
  "source_snapshot_sha256_before": "...", "source_snapshot_sha256_after": "..."
}
```

- 被测/source相关路径任何tracked改动、staged改动、未跟踪新文件、mode变化、symlink/rename绕过→SOURCE_INVALID，**不能通过allowlist忽略被测代码变更**。
- 仅“生成证据输出”可被排除，且必须同时满足：manifest预先声明唯一`staging_root`、路径不在protected/source集合、工具打开方式不覆盖既有文件、不是被import/执行/读取为测试输入的脚本；任何未知/模糊路径按保护处理并fail-closed。
- 优先采用repo外工作树staging（例如manifest批准的绝对目录/独立artifact store）；每次raw结束时计算SHA并冻结。若只允许工作树内输出，也必须只允许预声明证据目录，不把`git status`整体忽略。
- 运行前后都重新计算source snapshot；运行中任何被测文件hash变化、删除、替换或actual HEAD/source不一致→INVALID_EVIDENCE。不能靠最终SHA正确忽略来源变化。

### 2.4 Raw evidence的staging、提交与不覆盖

- 每个`run_id`、`campaign_id`、`source_snapshot_sha256`绑定唯一候选raw路径（建议repo外staging）；路径在启动前确认不存在，使用独占创建（如O_EXCL/等价no-clobber），不得覆盖旧raw/失败raw/历史证据。
- 正式run的候选raw一旦写出即冻结为事实；失败/中断/INVALID候选也必须保留，不能删除重写。运行期固定profile参数与source snapshot不接受事后补改。
- 测量结束后可按正常文档流程把完整raw/哈希/汇总提交为证据。提交只会形成**关系B的evidence-only后代**；两次run可以分别引用运行前真实的actual HEAD（可不同，只要均与批准source snapshot一致），不允许强迫两次HEAD同一个commit。
- raw内嵌source_snapshot/actual_head/ancestry/dirty/source checks、campaign manifest SHA、run UUID/进程实例；提交证据后不重写raw里的actual_head去“变得一致”。不调整历史S6.4 raw。
- 批准source、staging路径和证据allowlist应在一个独立审批记录中明确；实施时需审计工具/测试证明不能忽略protected修改或覆盖。

## 3. Campaign Manifest：预先冻结、所有启动run计入

### 3.1 Manifest内容

在首次正式run启动前生成、独立审查并以不可变SHA承诺的`campaign_manifest.json`至少包含：

```json
{
  "campaign_id": "<uuid>", "manifest_version": "1.2", "created_utc": "...",
  "standard_version": "S1.2-proposal",
  "source_snapshot_id": "...", "source_snapshot_sha256": "...", "approved_code_commit": "...",
  "profile_id": "S6-normal-fixed-100ms-v1.1",
  "run_plan": [
    {"order": 1, "run_id": "<uuid>", "scope": "S1_AUDIO|S2_VIDEO_PLACEHOLDER|...", "min_window_s": 300, "min_ticks": 3000, "staging_path": "..."},
    {"order": 2, "run_id": "<uuid>", "...": "..."}
  ],
  "required_run_count": 2,
  "coverage_scope": ["..."],
  "environment_profile": {"host_windows_build": "...", "hardware": "...", "power_policy": "...", "background_load": "...", "clock": "perf_counter_ns"},
  "aggregation": "ALL_REGISTERED_RUNS_MUST_BE_VALID_AND_PASS",
  "approval_ref": "..."
}
```

- `manifest_sha256`由canonical内容计算并在首run前独立记录/批准；首raw引用它。仅改时间戳再次序列化需固定canonical规则，不能运行后编辑manifest。
- `run_id`列表至少2个，顺序固定，分配profile/S1/S2覆盖/环境/窗口。证书范围只覆盖manifest实际列出的场景；未列场景不能外推。
- **所有已启动的正式run必须计入结果**，包括通过、失败、中断、超时、INVALID_EVIDENCE；不能删记录、改run_id、移出manifest或用另一个run替换。
- 预检/短探测必须独立mode/路径和run_id，不叫正式run；任何正式模式启动即计数，失败后不能自动重试补数。
- 禁止自动重试到PASS、事后追加/补注册、挑选最好两个、隐藏早期失败、用SHA最终正确覆盖硬事件。
- 要重试或改变profile/scope/source/environment，必须新`campaign_id`+新manifest+独立授权，并保留旧campaign全部失败结果。

### 3.2 聚合与最低要求

- PASS仅当manifest要求的全部run（至少2个）全部启动、完整、有效且每个tick满足RT-CA弱准入。
- 任一run FAIL、INVALID、INTERRUPTED或未执行→campaign不能PASS（相应报告FAIL或NOT_EVALUATED，不产生“部分PASS”证书）。
- 单run观察只能叫`run_tick_bound_observation`，不能先对run1发RT_CA PASS；最终campaign verdict才可设`rt_ca_admission.status`。
- ≥2次只意味着程序性独立的两个观测窗口，不是统计独立样本、长期稳定性或所有环境保证；不预注册更多统计claim。

## 4. 独立运行身份定义（Windows可识别）

每个正式run必须：

1. 由**独立新的验证进程调用**执行（不是同一Python进程内连续创建两Handle后共用Host状态），分配全新随机`run_id`UUID，独立raw路径。
2. 创建新的`PCMStreamHandle`与新的真实Worker进程；验证前run handle已closed、worker已退出、lease/线程清理完成。
3. 记录足够的进程/对象实例身份，不能仅以PID不同判独立：
   - 验证进程PID + OS process creation time/FILETIME或token、session、启动UTC；
   - Worker PID + **process creation time**或等价实例标识、退出时间；
   - Handle创建UTC/逻辑instance UUID与生命周期closed证明、run UUID/campaign UUID；
   - PID可被Windows复用，因此相等/不等都不单独决定身份；以creation time+run/handle关联为主。
4. 两个run最好在独立进程、独立Worker/Handle中依次运行；同一硬件/电源/OS状态可共享但必须登记，禁止并发运行两正式run或同时full测试/其它MLT。
5. **独立性边界**：只声明“程序性独立的两个观测窗口”，不声明统计独立、随机样本、长期稳定性或跨平台代表性。相同机器相邻窗口可能受热/功率/缓存/后台任务相关影响。

## 5. 强制机器状态标签（规范schema）

未来campaign最终机器可读verdict必须含且严格按枚举：

```json
{
  "verdict_schema": "stage_s_acceptance_v1_2",
  "rt_ca_admission": {
    "status": "PASS | FAIL | NOT_EVALUATED",
    "weak_admission_only": true,
    "profile_id": "S6-normal-fixed-100ms-v1.1",
    "campaign_id": "...",
    "manifest_sha256": "...",
    "scope": ["..."]
  },
  "rt_quality": {"status": "NOT_DEFINED_IN_V1_2"},
  "ux_slo": {"status": "NOT_ESTABLISHED"}
}
```

- `weak_admission_only`必须JSON严格bool `true`，不接受`1`/`"true"`；`status`必须是三个精确大写enum之一，类型严格。
- `rt_quality.status`精确`NOT_DEFINED_IN_V1_2`；`ux_slo.status`精确`NOT_ESTABLISHED`。本版无PASS值。
- **禁止任何泛化`realtime=PASS`、`realtime_status=PASS`、`realtime_pass=true`、`overall_realtime=PASS`等会暗示整体实时质量通过字段/别名。** 旧诊断字段如`realtime_diagnostics`只能保留诊断名/值，不可写PASS。
- 单run raw只记录观察`run_tick_bound_observation`（bound_within true/false等）与来源；只有完整campaign最终证书才可设置`rt_ca_admission.status`。历史S6.4 raw不追改。
- 人类可读报告必须完整保留“**RT-CA ADMISSION — 弱准入（非UX-SLO/非质量或长期稳定性保证）**”限定与campaign范围；禁止简写成“实时通过”“实时达标”“实时安全PASS”。如显示ASCII可用`RT-CA ADMISSION ONLY (weak catch-up bound; NOT UX-SLO)`。
- 后续实现必须用确定性schema测试验证enum、严格bool、禁止泛化字段/别名、历史raw不重建；文档规则本身不替代机器强制。

## 6. Windows / MLT工具可执行性边界

### 6.1 目前未实现、不可假装可执行

- 当前S6.4脚本仅单次正式measurement；没有campaign manifest冻结/run集合计数、独立验证进程orchestration/run UUID/process creation身份、repo外staging/no-clobber、source snapshot捕获/哈希、ancestry/dirty校验或机器标签schema。
- 当前raw/provenance是历史外置附注，不含v1.2嵌入式字段；不能拿当前脚本直接跑两次并宣称符合v1.2。
- 双正式campaign需要新的只验证层orchestration/provenance/evidence工具；实现前，正式RT-CA状态只能`NOT_EVALUATED`。本轮不实现。

### 6.2 RS-F/Handles遥测缺口

- 现有`ProcessResourceSampler`提供总handle/thread数、RSS/PeakWorkingSet、累计CPU等，**不具备Handle type/owner/age，也不具备完整Private Bytes/Commit口径**。
- Windows分类型/owner/age诊断需新的只读instrumentation（Native API/ETW/等价），必须另行设计审查：查询超时/阻塞风险、权限、测量进程自身handle成本、无法查询类别、采样扰动与性能。
- 在设计/审查/实现/验证这些工具前，RS-F仍是测量与决策框架，`ResourceCapacity`与`ResourceLeakStability`必须`NOT_EVALUATED`；不可因S6.4观察值或清理下降给PASS。

### 6.3 环境与失败语义

- 保留Windows100ms工程上限；不得为通过而调整生产调度priority/affinity、buffer、tick或放宽阈值、删除超时/outlier样本。
- Windows电源计划/降频/Defender/Update/睡眠等可导致偶发暂停；一tick违约就是RT_CA FAIL（工程准入），不是自动hard supply失败，也不能自动重试。环境 profile预注册并记录，不修改生产调度求绿。
- 任一来源/dirty/版本关系错误→SOURCE_INVALID/INVALID_EVIDENCE；缺run/无效→NOT_EVALUATED或FAIL，不能PASS。

## 7. 对第二轮审查问题逐项关闭

|第二轮问题|v1.2处置|
|---|---|
|两次run与clean/同HEAD provenance死锁|Source snapshot vs evidence分离；actual HEAD允许批准提交或证据-only后代；repo外staging/allowlist；运行前后snapshot；不再要求两次HEAD同commit；禁止忽略protected变更|
|“至少2次”可事后挑选|预冻结campaign manifest SHA/run列表/顺序/scope；所有已启动计数；失败/中断/INVALID保留；禁止补注册/best-of/自动重试；新campaign单独授权|
|PID不等不等于独立、同一进程可能共享状态|每run独立验证进程、run UUID、新Worker/Handle；记录OS creation time/token/handle instance；只声称程序性两个窗口|
|只有文字标签易缩写|强制最终schema三个对象/精确enum、strict bool、禁泛化realtime pass字段，人类报告保留完整限定；后续确定性测试|
|双run工具未实现|§6明确orchestration/manifest/no-overwrite/provenance/schema工具均待设计实现；当前只能NOT_EVALUATED|
|现有sampler不足Handle诊断|明确无type/owner/age/PrivateCommit能力；新只读Windows工具审批实现前资源capacity/leak NOT_EVALUATED|

## 8. 仍未解决的风险与下一步

1. 本轮只提案，未批准/未实现/未测试。Source snapshot/campaign manifest/staging/独立进程/标签schema需后续验证层实现和确定性测试；不修改生产PCM行为。
2. Windows双300秒正式campaign的时间/环境抖动风险真实存在；≥2窗口不证明长期无异常，失败不能重试求绿。
3. Handles29,934与资源容量/泄漏仍未调查/批准；现有工具不够，新遥测尚未设计。
4. UX-SLO仍未建立，正式播放/WAV旧路径未改，Stage C不得因标准修订启动。
5. S6.4硬数据/供给/容量PASS与provenance附注保持；不追授RT/资源/Stage S整体/正式播放。

**v1.2草案完成，等待独立审查；未获批前不启动实现或任何正式验收。**
