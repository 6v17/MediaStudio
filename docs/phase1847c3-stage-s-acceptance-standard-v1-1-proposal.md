# Phase 1.8.4-7C-3 / Stage S — Acceptance Standard v1.1（待第二轮独立审查草案）

## 0. 状态、依据与修订范围

**v1.1是对v1反向审查后的修订草案，尚未批准，不生效，不追授S6.4任何新PASS。**

- v1原文：`docs/phase1847c3-stage-s-acceptance-standard-proposal.md`（提交`e418b30`），原样保留。
- 反向审查：`docs/phase1847c3-stage-s-acceptance-standard-independent-review.md`（提交`a88f246`），结论CONDITIONAL REVISE，原样保留。
- 基线HEAD：`a88f24678293e3139a2c3306940d2b2bd9d357f9`。
- 本文件是唯一新增文档；未改代码/测试/阈值/raw/历史证据，未跑测试/MLT/300秒，未进入Stage C或正式播放。
- 当前验收事实不变：S6.4硬数据/供给/容量PASS、历史provenance关闭；RT、资源、生命周期raw字段、Stage S整体/UX/正式播放仍未通过。
- 批准v1.1也只是批准规则；其要求的新raw provenance/生命周期字段尚未实现前，未来正式运行只能`NOT_EVALUATED`。

## 1. 修订目标与不混判边界

保留v1的正确边界：Hard supply、工程调度、UX播放体验、资源operational safety/capacity/leak相互独立。任何一层通过/失败不自动改变另一层结论。

v1.1重点修复：

1. 不再把弱catch-up上界叫“实时工程安全/实时调度PASS”；它只是准入上限性质。
2. 固定批准profile/tick周期和唯一时间基准，消除自引用/非对齐歧义。
3. 设最低正式运行集合、全部run聚合、预检排除、时钟/边界规则。
4. RT验收仍不包含任何UX-SLO；UX数值SLO未建立，不能由v1.1推定。
5. RS明确只是测量与决策框架；无批准容量envelope/泄漏协议/充分遥测，不出资源PASS。
6. 生命周期/provenance字段要求继续，缺失/未知/类型错只能INVALID或NOT_EVALUATED。

## 2. RT-CA v1.1 — Catch-up Admission Upper Bound

### 2.1 名称与结论含义

v1.1把原来的`RT-v1 PASS`改名为：

```text
RT_CA_ADMISSION_PASS
```

它只表示：

> 对一个已注册的批准profile运行集合，在全部预定ticks上，观测到每次call_start和call_return均严格早于该tick原due后一个批准周期的边界；没有发现单tick跨过该工程准入周期。

它**不表示**：

- 调度质量/余量好或用户实时体验达标；
- 实时安全/CPU可调度性保证，或未来/未测环境也会通过；
- 供给硬门替代品；或Stage S/正式播放通过。

RT-CA是弱准入条件。即使全部tick距边界仅0.5ms也可按本性质PASS；这不能用来宣传“安全余量”。若要声称调度质量/余量，须另立预批准`RT-QUALITY`标准/guardband/尾部指标，不能事后从现有结果选阈值。

UX-SLO继续独立；v1.1不设定、不推定、不追授任何UX体验PASS。

### 2.2 固定批准profile（防自引用）

本版唯一已提议正常速率profile：

```text
profile_id = S6-normal-fixed-100ms-v1.1
tick_ns = 100_000_000                    # 固定100ms；不是从run参数读取后自动放宽
nominal_bytes_per_tick = 19_200
media_rate_bytes_per_second = 192_000
normal_prebuffer_target_bytes = 96_000
max_buffer_bytes = 384_000               # 仅批准上下文，不改参数
read_chunk_bytes = 32_768
clock = time.perf_counter_ns             # 同一运行同一单调时钟
```

规则：

- RT-CA的周期`T=100_000_000ns`是本标准锁定常量，必须与run/profile一致。**不能**把“该次计划的原始tick周期”直接当阈值；若run不是此批准profile，则RT-CA`NOT_EVALUATED`，不能自动套更大T。
- 修改tick周期/profile、buffer等必须新标准版本和独立审批，不能只改run参数让阈值/条件变宽。v1.1不授权修改任何生产参数。
- 只评价正常媒体速率固定计划；不评价G2.1压力mode，不用旧S6动态WAKE。

### 2.3 唯一时间基准与边界

对每个原逻辑分配k，不可变`original_tick_due_ns = D_k`、`last_sample_due_ns = S_k`沿用原G1计划。周期跨越唯一边界是：

```text
cycle_boundary_k = D_k + T
```

RT-CA对全部预定ticks要求：

```text
call_start_ns < D_k + T
call_return_ns < D_k + T
```

同时报告`dispatch_late_ns=max(0, call_start_ns-D_k)`和`completion_late_vs_due_ns=max(0, call_return_ns-D_k)`；在call_start≤call_return≤D_k+T时两者均<T。

- **不再用`last_sample_due_ns+T`作为“未跨下一tick”的通用界限**；若它晚于D_k，非对齐计划可能通过旧计算却已越过D_k+T。v1.1只对正常对齐profile（应验证每tick S_k==D_k）适用；非对齐run→`RT_CA_NOT_EVALUATED`，不得借旧定义声称未跨周期。
- `S_k`延迟仍可作诊断`sample_due_lag=max(0,call_return-S_k)`报告，但不做周期边界判定。
- 原始ns整数判严格`<`；`==`或`>`即越界。报告显示用ms/舍入不得反向替代ns判定。
- 最后tick没有真实下一tick，仍在`D_last+T`的**虚拟下一周期边界**上接受同一检查，不能排除尾tick。
- `t_play`之前实际prebuffer等待不在RT-CA内；它不评价启动/预缓冲/播放准备延迟。需评价时另立指标。
- 时间戳必须来自同一单调clock且`call_return>=call_start>=0`、原due/plan identity未变、每tick独立完整；缺失/逆序/负readwall/时钟来源不明→INVALID，不参与PASS。
- call_start/call_return保持adapter外部测量边界：调用前/返回后采样，不把采样点向后移入较晚位置隐藏延迟。

### 2.4 全量population与强制报告

RT-CA population是注册run集合中**全部预定ticks**。不得剔除第一个/最后/outlier，不能best-of，不按buffer是否充足或是否full筛选（hard前置已要求full有效）。可另报分层，不改变主population。

必须报告：

- N、时长、profile/run_id、硬件/OS/电源/时钟、worker/handle identity；
- `dispatch_late_ns`与`completion_late_vs_due_ns`（及read_wall）的min、p50、p90、p95、p99、p99.9、max、超边界计数；
- 最晚ticks的tick、原始due、call_start/return、buffer before/after、returned、wait/hard事实；
- 分布仅报告不参与RT-CA通过判断这一点必须写明；若需要尾部分布/频率/phase-shift质量，另立RT-QUALITY标准并预批准。
- `overdue=True`不是失败/通过条件；正dispatch lateness仍如实报告。

### 2.5 最低正式运行集合与聚合

要授`RT_CA_ADMISSION_PASS`，至少同时满足：

1. 仅正式注册运行可用，`preflight`/短probe/调试运行永不合格；
2. 注册集合至少包含**2个独立fresh Handle运行**（不同Worker PID/新Handle），每个运行**窗口≥300秒且≥3000个预定ticks**；S1/S2或其它覆盖若声称，须在注册计划明确纳入；没有跑的覆盖不能外推；
3. 每个run在启动前锁定profile、硬件/OS/电源、背景负载、优先级、窗口、重复数；短时辅助诊断不替代正式run；
4. **所有注册runs的每个预定tick都满足§2.3，聚合为AND**。一个run失败/无效则不能以其它run补足或best-of；失败证据保留，不自动重跑求绿；要重新验收须独立授权新预注册；
5. 未达最低集合/缺run/仅有300秒单次历史数据→`RT_CA_NOT_EVALUATED`；不得把S6.4单次数据追授。

- 最低集合不是“两次就证明任意环境/概率”。RT-CA只是已注册窗口的观测性质；若声称尾概率/长期保证，需另预批准统计设计/更多样本。

### 2.6 RT-CA判定

```text
RT_CA_ADMISSION_PASS:
  注册最低集合满足且全部runs/ticks：
    call_start_ns < original_tick_due_ns + 100_000_000
    and call_return_ns < original_tick_due_ns + 100_000_000
  且 hard/preconditions/provenance/evidence全部有效、profile正确、S_k==D_k

RT_CA_ADMISSION_FAIL:
  任一注册run任一tick call_start或call_return >= D_k+T

RT_CA_NOT_EVALUATED:
  preflight/短窗口/少于最低集合/tick不足/非对齐/无批准profile/前置无效
```

- 违约是工程准入不达标，不自动hard supply失败；真实shortage wait/partial等才进hard supply。
- PASS也不改变UX状态：仍是`UX_NOT_ESTABLISHED`，除非另经批准的真实正式播放路径标准。

### 2.7 S6.4只读映射

S6.4正式300秒S2是单次历史run、测量时未批准RT-CA、当时raw也没有v1.1要求的内嵌provenance/完整生命周期字段。因此：

- 历史结论仍仅诊断，不追授`RT_CA_ADMISSION_PASS`；
- 数值上其最大dispatch late39.14ms、completion相对due max约39.36ms均<100ms，可作为旧基线输入；但必须连同99ms可PASS的弱性质理解，不能当UX或安全余量证明；
- 不要求为追授/改标签重跑旧测试；未来是否投入两次正式RT-CA运行由标准批准后单独决定，本轮不跑。

## 3. RS-F v1.1 — Resource Measurement & Decision Framework

### 3.1 定位：不是已完成的资源验收标准

**RS-F v1.1只是测量与决策框架，不是可直接出资源PASS的数值标准。**

- v1.1不批准任何容量envelope、Handles/RSS/threads/CPU限额或泄漏协议。
- 未有经批准profile数值与遥测充分性说明前，只能：`RESOURCE_CAPACITY_NOT_EVALUATED`、`RESOURCE_LEAK_NOT_EVALUATED`。
- 不把S6.4观察值（例如handles29,934）当正常，也不从中反推限额。
- 后续如有容量/泄漏数值协议，须独立版本/批准（可命名`RS-CAP-*`/`RS-LEAK-*`）并明确估计口径；不得把框架通过说成资源PASS。

### 3.2 三类结论

1. `RESOURCE_OPERATIONAL_SAFETY`: Worker异常退出/OOM/资源分配失败/清理失败等硬事实。必须明确检测方法；未知原因不能默认正常。
2. `RESOURCE_CAPACITY`: 需要预批准数值envelope和足够采样口径；否则NOT_EVALUATED。
3. `RESOURCE_LEAK_STABILITY`: 需要预批准warm-up、稳态window、斜率/增量、重复/对照协议；否则NOT_EVALUATED。

### 3.3 指标与采样限制（必须写进任何未来报告）

- **RSS/WorkingSet不是全部提交内存。** 至少分开报告WorkingSet/RSS与PrivateBytes/Process Commit（可得时）；部署预算需说明采用哪一口径及理由。不能因RSS未超预算就说总内存安全。
- `sampled RSS max`、0.5s点采样threads/handles只是已采到样本的最大观测，是真实峰值下界；短于间隔尖峰可能漏。不得用点数max证明绝对“从未超上限”。
- `OS PeakWorkingSet`只对内存高水位有用，且必须来自有效alive样本；Worker退出前若无法读取，则为UNKNOWN/null，不能填0或忽略。它不是threads/handle峰值。
- CPU累计平均可能掩盖burst/抢占/超卖。未来capacity若用CPU，需预批准区间峰值或分位口径（至少每采样interval CPU delta/归一化输出工作量）；one-core平均仅观察，Host资源/负载竞争单列。Host包含脚本/observer/evidence已说明。
- 0.5s是观察基准频率；定向诊断可加只读更高频/分类型观测，但记录采样开销、实际间隔、漏样、overflow。不得改生产priority/scheduler。不插值造峰值。
- 原始samples全部保留，含异常高值；不删尾段下降以洗早先增长。

### 3.4 Handles峰值定向诊断的准入与退出条件

**Handles/RSS/threads预算必须在Handles增长来源查明后再批；v1.1不先填数值。**

诊断必须是只读、验证层/OS遥测，不修改Worker资源回收/生产参数。至少说明：

1. 按实际handle类型及进程内owner/资源类别分类；记录各类在启动、warm-up、中段、末段、清理后的计数/峰值/年龄；
2. 峰值29,934由哪些类别贡献，是稳态容量、缓存/池、新增长还是释放延迟；是否随产出量/时间增长，是否有上限/释放路径；
3. 针对最大贡献类别的短时只读对照/阶段观测；测量工具自身的handle成本单列，不能冒充Worker；
4. 形成可复核的原始分类证据和结论边界：即使解释了来源，也不能自动叫“正常”；容量预算需另按部署目标批准。

在诊断完成、类别预算批准前，handles容量与leak结论均为NOT_EVALUATED；不以“清理前下降”或“看起来平台”填PASS。

### 3.5 未来容量envelope最低审批字段

独立批准后方可填写并执行：

- profile/environment（硬件/OS/电源/并发/共享负载）；
- 内存口径及阈值（WorkingSet/RSS、Private/Commit）、threads上限、handles总量/关键类型上限、Worker CPU预算/峰值口径；
- 采样频率/遥测是否足以支撑所宣称峰值；对点采样不足的指标，结论必须限定为“sampled lower bound within alarm”而非绝对PASS；无法充分采样的绝对容量声明应UNKNOWN。
- S6.4的213.852MiB sampled RSS/215.582MiB OS peak、threads128、handles29934、CPU25.272%只是旧观察，不能作为预算来源。

### 3.6 未来泄漏/稳定性协议

- 应先定义warm-up排除、稳态window及每类指标允许的斜率/窗口增量、重复次数/对照/平台；不按图事后切窗。
- 有限测试只能支持“在已测窗口/负载范围内，未观察到超过批准界限的增长”；不能证明永久、任意负载“无泄漏”。
- S6.4单次300s平台与尾段下降不能证明无泄漏；Handles尤其先诊断。无批准协议→`RESOURCE_LEAK_NOT_EVALUATED`。
- Host测量进程增长与Worker分开；若需验证层开销归因，独立baseline/control，不用Host峰值替Worker预算。

## 4. 共用证据前置（RT-CA/RS-F均适用）

新正式raw必须在测量前自包含：

- `runtime_provenance`：actual HEAD、worktree dirty/dirty_paths、profile/run id、脚本/helper/test SHA。来源未知/dirty/版本不匹配→INVALID/不得正式PASS；不能继续用硬编码baseline字段代actual HEAD。
- 直接原样序列化底层生命周期：`pipe_closed`（明确哪些pipe/ends）、`worker_exited`及rc、`reader_exited`、`coordinator_exited/alive_after_close`、`cleanup_error`（固定null/结构化错误类型）、consumer outcome/rc/stop、lease cleanup/最终存在、PCM threads残留、closed、observer restored。
- 缺失/null（应为bool处）/类型错/聚合true而底层缺→INVALID或UNRESOLVED，不默认为PASS。
- 所有判定用raw原始整数/布尔/字符串严格类型；派生ms/比例仅供展示，审计须回原始ns/ticks。
- 历史raw/失败证据不改写；未来字段小修和确定性类型测试是批准后另一批次，本轮不实现。

## 5. 标签与禁止替代

```text
Hard supply: PASS|FAIL
RT_CA_ADMISSION: PASS|FAIL|NOT_EVALUATED   # 仅弱catch-up准入；不是UX/质量安全
RT_QUALITY: not defined in v1.1
UX_SLO: NOT_ESTABLISHED (separate approved real-playback standard only)
Resource operational safety: PASS|FAIL|UNKNOWN
Resource capacity: NOT_EVALUATED until approved numeric envelope+telemetry sufficiency
Resource leak/stability: NOT_EVALUATED until approved protocol
Stage S overall: not inferred from any single label or test count
```

禁止：

- 把`RT_CA_ADMISSION_PASS`写成实时体验/质量/安全达标；
- 因全tick通过就删除尾部分布或省略“弱准入”的限定；
- 从当前耗时/资源观测值倒推阈值、调宽profile求绿；
- 把`RESOURCE_OBSERVED`或未来框架报告写成`RESOURCE_PASS`；
- 将任何单个标签、533项测试、S6.4硬门通过或provenance附注提升为Stage S整体/正式播放通过。

## 6. 对反向审查问题的逐项关闭

|反向审查问题|v1.1回应|是否等待第二轮批准|
|---|---|---|
|R1 near-boundary无余量仍PASS|改名RT_CA弱准入；明确99ms轨迹仍可通过、≠质量/安全余量；RT-QUALITY另立|待审|
|R2 只看max忽略分布|保留完整分布强制报告但明确不参与弱准入；若需质量另预批准|待审|
|R3 T自引用|固定profile/100ms常量；其他profile→NOT_EVALUATED，修改需新policy|待审|
|R4 last_sample_due非对齐漏洞|统一D_k+T边界；只对齐profile、验证S_k==D_k，非对齐不评价|待审|
|R5 无最低运行/聚合|正式注册≥2个fresh Handle runs，各≥300s/3000ticks，全部AND、preflight无效、不能best-of|待审|
|R6 时钟/尾tick/prebuffer歧义|同单调clock、严格ns、最后tick虚拟D+T、prebuffer排除|待审|
|R7 两约束有限独立|明确Catch-up弱性质；不夸大独立安全证明|待审|
|RS点采样/内存/CPU|明确下界/OS peak限制、WorkingSet+Private/Commit、CPU区间峰值口径，不足→UNKNOWN|待审|
|RS作为完整标准|降级为测量决策框架；数值envelope/leak未批准→NOT_EVALUATED|待审|

## 7. 批准与下一步

1. 等待第二轮独立审查；本v1.1目前是DRAFT，不自动生效或追授。
2. 若批准，仍先只做验证层provenance/生命周期字段小修及确定性测试，然后才考虑按需短时只读handle诊断。
3. 不因文档修订自动跑正式RT-CA两次300秒；那需要单独范围/预算/授权。更不进入Stage C/正式播放。
4. 当前S6.4结论、历史证据、旧S6失败均不变。

**v1.1修订完成但未批准；它缩小并明确了RT声称，诚实把RS留在框架阶段，保留UX独立性，不接受把不完整标准包装成PASS。**
