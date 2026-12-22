# Phase 1.8.4-7C-3 / Stage S Acceptance Standard v1.1 — 第二轮独立反向审查

## 0. 结论

**结论：CONDITIONAL REVISE。不批准v1.1直接生效；先修以下执行级逻辑冲突并强化规范标签，再次审查后批准。**

- 审查对象：`e892bc55b713705fb66dc015fbb9ce32611249ae`新增的`docs/phase1847c3-stage-s-acceptance-standard-v1-1-proposal.md`。
- 只读审查：只新增本报告；未改v1/v1.1/审查报告/代码/raw/旧证据，未跑测试/MLT/300秒，未进入Stage C或正式播放。
- 不改变S6.4硬数据/供给/容量PASS、历史provenance已关闭；RT、UX、资源、Stage S整体仍未通过。
- **v1反向审查的数学问题基本已正确修复；本轮发现的主要是新引入的多运行来源门冲突、campaign/标签规范不足，以及Windows/MLT可执行性尚未闭合。不是推翻RT-CA弱准入方向。**

## 1. v1.1已正确回应的事项

|反向审查问题|v1.1核对|
|---|---|
|100ms不再冒充质量/安全/UX|改为`RT_CA_ADMISSION_PASS`弱准入；99ms轨迹仍可通过的弱性质已明说|
|T不能自引用|固定profile常量100ms；其它profile→NOT_EVALUATED；修改需新policy|
|边界引用歧义|统一D_k+100ms；只对齐profile并验证S_k==D_k；非对齐不评价|
|最低正式运行不足|≥2个fresh Handle runs、各≥300s/≥3000ticks、全部AND、无best-of、预检不合格|
|时钟/尾tick/prebuffer|同单调clock、严格ns、最后虚拟D+T、prebuffer排除；方向正确|
|RS点采样假PASS风险|降为测量/决策框架；容量/leak无批准数值→NOT_EVALUATED|
|内存/CPU口径|要求WorkingSet/RSS与Private/Commit分开；CPU平均不足以做capacity；方向正确|
|Handles不能先拍限额|先类型/owner/年龄/增长诊断，正确|
|UX独立/不追授S6.4|保留，正确|

这些修改回应了上一轮的主要理论问题；本轮不重复要求改回v1。

## 2. 新问题A（最重要）：两次正式运行与clean/相同HEAD provenance门可能互相卡死

### 2.1 事实冲突

v1.1同时要求：

- 正式RT-CA至少两次独立正式run，所有注册run全部有效并通过；
- 每次新raw必须内嵌actual HEAD、worktree dirty/dirty_paths、代码hash；
- “来源未知/dirty/版本不匹配→INVALID，不得正式PASS”（沿用provenance addendum）。

但现实执行顺序是：

1. run1开始前worktree clean；
2. run1结束生成新的正式raw，放在`docs/evidence/…json`，该文件在被git跟踪前是untracked/unstaged，**worktree立即dirty**；
3. 若按字面在run2启动前查dirty → run2 provenance失败；
4. 若为了clean先提交run1 raw → HEAD变新证据提交，不再是run1的approved HEAD；若policy要求两次actual HEAD一致则run2版本不匹配；
5. 若把两次raw都写到repo外/被忽略路径，v1.1没有说明允许；当前official脚本默认写`docs/evidence/...`且默认输出路径固定，可能覆盖旧raw，不能直接执行两次。

因此当前v1.1+v1 provenance字面组合可能使最低两次正式运行无法合法完成；这不是测量难度，是规则/证据流冲突。

### 2.2 最小修订建议

在v1.1/未来provenance要求里明确区分：

- **批准代码快照（source snapshot）**：S6.4脚本/helper/相关test/生产输入的可执行文件SHA和git blob；在一个campaign中必须固定一致。
- **actual run HEAD**：每次记录真实`git rev-parse HEAD`；允许它是批准代码提交本身或其**只增加证据/文档的后代**，只要source snapshot全部hash匹配，记录两者关系；不能继续要求所有run的HEAD必须同一commit，也不能拿实现基线常量代actual HEAD。
- **source dirty**：仅允许与测量无关的生成证据输出被显式allowlist排除；任何被测代码/生产输入/配置改动均fail-closed。更简单方案：正式raw先写repo外独立staging，campaign经审核后再作为证据提交，run运行期source tree保持clean。
- 新raw记`approved_source_snapshot_id/hash`、`actual_head`、`dirty_paths`、`excluded_generated_paths`、`source_consistent=True/False`；工具自身证据输出路径不得污染source判断。

不先修这一点，两次正式运行要么dirty失败，要么靠擅自改HEAD/忽略dirty过关，违反来源门。

## 3. 新问题B：campaign注册/计数/独立性仍有可操作歧义

### 3.1 “至少两次”需要冻结的campaign manifest

当前“至少2个注册run”没有定义注册介质和锁定时间。执行者可以在pass后决定再补到2、把失败run不算“注册”、只挑两个通过或不断追加，破坏AND/无best-of。

建议规定：

- 在第一个正式run开始前生成并锁定不可变`campaign_id`、manifest SHA、批准profile、run_id列表（至少2）、每个run顺序、范围S1/S2/平台/环境/窗口；首个raw引用manifest SHA。
- 所有正式启动run都属于campaign，失败、无效、被中断的run保留并计入“全部必须通过”；不能删run或事后“注册”替补。
- 任何重试/新campaign需独立授权并记录原因；不能自动retry-to-green。
- 证书范围只是manifest覆盖的profile/S1S2/平台；没跑的覆盖不能外推。

### 3.2 “独立fresh Handle”与Windows PID复用

- v1.1写“不同Worker PID/新Handle”，但在Windows上PID可在进程退出后复用；PID数值不同/相同都不是可靠身份独立性证明。
- 同一测量进程内串行创建两个Handle虽然有新Worker PID，仍共享Host进程、GC/内存/时钟/环境历史；不一定是独立正式run。

建议：

- 每个正式run用新的验证进程调用/run_id，独立raw路径、独立Worker进程/Handle；记录process creation time/identity token/run UUID，不以PID不等为唯一证据。
- 明说这是“程序性独立、两个窗口”，不是统计独立样本或长期稳定性概率证明；功率/热/缓存/时间相关仍存在。“至少两次”不推导长期无异常。
- 保留≥2×300s/3000ticks与全AND方向；若后续希望长期性，需单独统计/重复设计，不靠“两次”名义。

## 4. 新问题C：规范标签目前只有自然语言，没有强制raw schema

用户/审查都强调`RT_CA_ADMISSION_PASS`不得后续简写成“实时通过”。v1.1有禁止句，但未来证据没有强制结构保证：

- 当前S6.4 raw使用泛化`verdict_pre_serialization.realtime="DIAGNOSTIC_ONLY / POLICY_NOT_APPROVED"`及`realtime_diagnostics`；没有独立的`rt_ca_admission`机器字段。
- 未来实现者可能把它写进`realtime=PASS`，渲染层随后简写；仅靠文档措辞不能防止语义漂移。

建议v1.1明确新raw必修字段与enum：

```json
{
  "rt_ca_admission": {"status": "PASS|FAIL|NOT_EVALUATED", "profile_id": "...", "campaign_id": "...", "weak_admission_only": true},
  "rt_quality": {"status": "NOT_DEFINED_IN_V1_1"},
  "ux_slo": {"status": "NOT_ESTABLISHED"},
  "realtime_generic_pass_allowed": false
}
```

- 禁止存在可被读成总体实时PASS的别名/汇总字段；如果保留人读摘要，必须完整带“RT-CA ADMISSION（弱准入）”限定。
- 生命周期/provenance字段同样必须有严格类型/缺失行为；后续确定性测试要验证标签不可简写/不可混填。
- S6.4历史raw保持原状，不追溯加这些字段。

## 5. 真实Windows/MLT可执行性审查

### 5.1 RT-CA：概念可执行，两次正式campaign尚不可由现有工具直接执行

- Windows `perf_counter_ns`的单调QPC适合ns报告；S6.4本机单次300秒S2已有实际可执行证据；每run3000ticks、fresh Worker真实MLT路径已验证。
- 但两次独立正式run至少约600s测量+预缓冲/准备时间，需新的campaign/manifest/run_id/不覆盖证据路径、独立进程来源捕获；现S6.4脚本仅单次official固定输出，不支持这些标准要求。属于批准后的验证层实现，不应现在偷偷加。
- 两次窗口并非长期稳定性证明。即使两次通过，Windows调度、GC、Defender/Update、CPU降频、睡眠/唤醒、后台负载都可能产生>100ms单次暂停；一次就FAIL，不能删除/重试。需要预注册环境控制并记录（power plan、电源/USB选择性挂起、后台工作负载、禁并发测试），但不能通过修改生产调度/priority来求绿。
- 如果Windows实际调度抖动使两次都不能通过，这是结果，不是调阈值理由；新的guardband/质量策略需另设计。

### 5.2 RS-F：现有采样器不足以完成Handles定向诊断

- 当前`ProcessResourceSampler`提供RSS/PeakWorkingSet/线程总数/handle总数/累计CPU；**没有handle type/owner/age**，也没有PrivateBytes/Commit的完整口径报告。v1.1要求的Handles诊断和内存细分需要新的只读Windows专用instrumentation，并未存在。
- Windows按类型枚举Handle通常需Native API/ETW或等价工具；某些查询可能挂起/有扰动，且测量进程自己会占handle。v1.1只说“只读”不足以证明可行/安全；需先设计并审查工具，最好独立监控进程、超时/限流、baseline扣除并明确无法读取的类别。
- CPU每区间峰值可从累计CPU相邻samples差分近似，user/kernel/host竞争需额外计数；现有记录只是总CPU累计。0.5s采样不能证明瞬时峰值这点v1.1已诚实承认。
- 因而RS-F当前只能在规则层批准；在诊断工具实现/验证前Handles容量/leak不能推进PASS。不能把“先查handles”写成已经可执行而不承认工具缺口。

### 5.3 来源/生命周期字段

- v1.1仍需未来实现embedded runtime provenance、直接生命周期字段；在实现前正式RT-CA无证据资格，正确。
- `pipe_closed`的pipe/ends、cleanup_error固定类型、worker_exited/returncode一致仍需schema细节；保持为授权后实现测试项，不追溯旧raw。

## 6. 建议v1.1修订后版本（v1.2或批准附件）最小清单

1. **来源快照与证据输出分离**：campaign内代码hash固定；actual HEAD允许批准代码或其证据-only后代；dirty校验排除明确生成证据输出/用repo外staging。解除两次run的死锁。
2. **campaign manifest冻结与run计数**：预注册run列表/IDs/scope；失败无效都保留计入，不事后选两次，不自动重试；证书范围明确。
3. **独立run定义**：每正式run独立验证进程/run UUID/新Worker身份，不靠PID不等；只声称程序性两窗口，不是统计长期保证。
4. **规范机器标签**：独立`rt_ca_admission`, `rt_quality`, `ux_slo`枚举，禁泛化realtime PASS/简写；后续测试强制。
5. **Windows可执行性前提**：记录/控制环境，两次campaign需要工具实现；Handle type/owner/age与Private/Commit遥测是新工具，未实现前RS only框架。
6. 保留v1.1已正确的RT-CA弱准入名称、固定T/profile、D_k+T对齐限定、全AND≥2 runs方向、UX独立、RS NOT_EVALUATED及所有前置禁止。

## 7. 判定摘要

|项目|第二轮结论|
|---|---|
|v1理论问题修正|基本PASS/可保留|
|RT-CA弱准入定义|逻辑自洽；不暗示质量/UX|
|多运行来源/clean HEAD流程|**存在执行冲突，需修订**|
|最低运行聚合/campaign归属|方向正确，需冻结manifest/run计数和独立性定义|
|规范标签强制|不足，需机器enum/禁止泛化|
|真实Windows现有RT证据|单次可执行已验证；两次campaign需新工具/环境控制，未运行|
|RS-F定位/采样限制|保留；Handles诊断工具尚不存在，框架层可保留，容量/泄漏不可批|
|S6.4硬门/历史provenance|不变|
|Stage S整体/Stage C/正式播放|仍未通过/未启动|

**第二轮独立反向审查结论：CONDITIONAL REVISE。v1.1已修掉上一轮主要判定漏洞，但多运行provenance死锁与规范标签/真实Windows工具可执行性还需小修；在此之前不批准标准、不写代码、不跑正式验收、不进入Stage C。**
