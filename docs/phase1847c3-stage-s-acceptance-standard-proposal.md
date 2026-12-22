# Phase 1.8.4-7C-3 / Stage S — Realtime & Resource Acceptance Standard v1（待批准草案）

## 0. 文档状态

**这是待批准的正式标准草案；不是已生效policy，不追授S6.4实时/资源PASS，不授权实现/补测/Stage C。**

- 基线HEAD `c7a8185fbc160cf3eae6230c32b3e6d4b6e17b71`（剩余验收门只读设计审查提交）。
- 仅新增本草案文档；不改代码/测试/阈值/raw/旧证据，不重跑300秒或测试。
- S6.4硬数据/供给/容量PASS与provenance关闭保持有效；仍不把实验结果提前算成产品能力。
- 数值与适用范围须由独立审查明确批准后，后续正式运行才可引用为预注册标准。

## 1. 术语与不混判原则

|术语|回答的问题|与其它门的关系|
|---|---|---|
|Hard supply|有没有真实shortage wait/partial/timeout/丢错字节？|独立硬门；S6.4已PASS|
|RT-ENG 工程调度约束|固定计划下，单个tick是否跨越下一调度周期？|工程catch-up安全线；**不是UX体验SLO**|
|UX-SLO 播放体验|实际播放链路下是否可感知延迟/卡顿/音质问题？|尚未测；必须单独定义，不能由前两者推导|
|Resource operational safety|有没有异常退出/OOM/清理失败？|归硬lifecycle；不以总量均值掩盖|
|Resource capacity envelope|在部署资源预算内是否可持续？|需部署预算预先批准数值；不能用S6.4峰值倒推|
|Resource leak|稳态后资源是否有无界增长？|需对象诊断、预热/斜率/重复与判据；一次平台不代表无泄漏|

任何一层失败不自动改名成另一层：millisecond调度迟到不自动是供给不足；内存高不自动是泄漏；清理后下降不自动证明正常；hard supply PASS不自动是实时/体验PASS。

## 2. Realtime Acceptance Standard — RT-v1

### 2.1 标准范围与版本

- RT-v1只定义**验证消费者固定计划的工程调度验收**。
- RT-v1的工程catch-up约束：单tick `dispatch_late < T` 且 `completion_after_due < T`，其中`T`为该次固定计划的原tick周期（批准的正常计划为100ms）。
- **T=100ms只是工程约束，不声明用户可感知延迟/体验目标。** UX-SLO另立`UX-v0`，在正式播放路径可测前不设数字、不给PASS；不得把RT-v1写成UX SLO。
- 未来修改T或任何阈值须新版本policy与预注册，不追溯修改历史结果。

### 2.2 前置

RT评价只有以下都有效才允许产生RT结论：

1. hard data/supply/preconditions/lifecycle/evidence容量均通过；
2. 新raw内嵌有效运行时provenance（actual HEAD/dirty/代码hash）且来源门通过；
3. 固定计划、正常媒体速率、目标场景/窗口/平台、采样计划在运行前锁定；
4. 所有预定tick均执行，无删样本/重试求绿/合并/扩大；数据缺失或计划变更→证据无效，不算RT PASS。

### 2.3 强制报告指标与population

- **population包含全部预定读取ticks**。不得剔除第一个/最后一个tick或调度outlier；可另报warm-up/tail分层，但验收用完整预定population。
- 对所有ticks报告：
  - `dispatch_late_ns=max(0, call_start_ns-original_tick_due_ns)`的N、min、p50、p90、p95、p99、p99.9、max；
  - `completion_after_due_ns=max(0, call_return_ns-last_sample_due_ns)`同分布；
  - `read_wall_ns=call_return_ns-call_start_ns`同分布；
  - 超过工程约束/任何另批UX阈值的计数和比例；
  - 最大outlier(s)：tick、实际迟到、该时buffer before/after、returned bytes、wait/hard supply事实；
  - 窗口时长、tick数、时钟、样本是否完整、任何outlier注释。
- `overdue`布尔在正常调度中因任何正dispatch延迟即为True，**不能直接用作PASS/FAIL**；以连续lateness与预批准阈值判。
- 分位数算法/四舍五入/单位在报告中一致使用；同时保留原ns整数raw，不从图表反推。

### 2.4 RT-v1判定

对全部预定ticks：

```text
RT_ENGINEERING_PASS:
  max(dispatch_late_ns) < T
  and max(completion_after_due_ns) < T
  and prerequisite hard/evidence/provenance有效

RT_ENGINEERING_FAIL:
  任一tick dispatch_late_ns >= T 或 completion_after_due_ns >= T

INVALID_EVIDENCE / INCONCLUSIVE:
  缺tick/证据无效/窗口或版本未预注册
```

- `RT_ENGINEERING_PASS`不是`UX_SLO_PASS`，也不改变旧S6动态WAKE结论；不得沿用旧S6阈值。
- 工程约束违约不是自动hard supply失败；若同时有真实shortage wait/partial，则另记hard supply失败。
- 无任何预批准UX阈值时，产品体验/实时播放质量状态为`UX_NOT_ESTABLISHED`，不得写“实时体验PASS”。

### 2.5 RT-v1对S6.4的只读映射

- S6.4测量前无已批准RT-v1，所以历史结论仍`DIAGNOSTIC_ONLY`，不追授PASS。
- 作为下一步阈值可行性输入：S6.4全部dispatch max39.1417ms<100ms、completion after due max约39.3611ms<100ms；算术上没有单tick跨越100ms周期。这仅是诊断事实，不是UX SLO或已批准RT-v1 PASS。
- p99.9 dispatch约20.47ms、max39.14ms等尾部仍须如实报告；若未来UX目标更严格，S6.4不满足，需调查/改善，不得放宽目标求绿。

### 2.6 UX-SLO的重启条件

要声称用户可感知体验达标，必须另有无歧义的产品目标、真实正式播放路径测量、场景/设备/负载/连续性/音频质量指标；由产品/部署负责人预先批准。纯验证consumer的调度分布不能替代真实播放体验。本文不设定UX数字目标，也不建议用S6.4数据反推它。

## 3. Resource Acceptance Standard — RS-v1

### 3.1 范围

资源分三种结论，不合并：

1. **Resource operational safety**：异常退出/OOM/分配失败/清理失败→生命周期硬失败。
2. **Resource capacity envelope**：Peak RSS/WorkingSet、threads、handles、CPU是否在预先批准的部署预算内。
3. **Resource leak/stability**：预热后的RSS/handles等是否稳定、有无有界增长。

当前S6.4只有`RESOURCE_OBSERVED`，既不是capacity PASS，也不是leak PASS。

### 3.2 强制指标

- Worker：
  - sampled RSS max、first/lastalive、OS PeakWorkingSet；
  - 预热后稳态窗口的RSS min/median/max/斜率、窗口间总增量；
  - OS threads max、稳态范围、清理后；
  - OS handles max、稳态范围、按类型/owner/age的handle分布；
  - CPU累计/observed wall、one-core平均、每MB输出CPU；
  - OOM/异常exit/worker cleanup/exit code。
- Host测量进程CPU/RSS单列，不能用它直接否定Worker；也必须说明其中包含脚本/observer/evidence内存与CPU。
- 采样元数据：间隔、实际样本数、缺失、overflow、最后alive、OS峰值是否最后alive可读；原始samples不删/不插值。
- 0.5s保持现有观察频率；它可能漏瞬时线程/handle/RSS，OS peak只是部分补偿。定向诊断可另提高频率，但需记录扰动且不改变生产调度。

### 3.3 Handle峰值先诊断，后批容量限额

**在handle类型、owner/growth原因查清前，不填写handles容量限额，不把S6.4峰值29,934当正常。**

定向诊断输出至少：

- 按OS handle类型/进程内对象owner分类计数；
- warm-up、中段、末段、清理阶段的时间曲线与年龄/存活时长；
- 新出现的是否持续被持有、是否随产出/线程/池增长，是否有界释放；
- 与同机baseline/空载或不同窗口的对照；对测量工具自身保持只读，不改Worker清理/资源参数。

诊断是决定容量/泄漏标准的输入，不等于资源验收PASS；在诊断前不应为让S6.4“过线”而拍限额。

### 3.4 Capacity envelope批准要求

未来资源acceptance需预先登记以下数值及理由，由部署/产品负责人批准：

- Worker内存上限（至少PeakWorkingSet/RSS口径）及部署总内存预算；
- threads上限、handles总量及各重要类型上限（在§3.3之后定）；
- worker可接受CPU占用量/共享机器约束；
- 允许的采样误差/短命资源瞬态口径。

这些数值不得从S6.4的213.852MiB sampled peak/215.582MiB OS peak、threads128、handles29934或CPU25.272%直接反推为预算。无已批准envelope→`RESOURCE_CAPACITY_NOT_EVALUATED`，不能PASS/FAIL为容量结论；若超批准预算才按该policy判失败。

### 3.5 Leak/stability批准要求

- 明确定义warm-up区间及稳态window；不能看完图再随意切窗。
- 预批准允许的稳态斜率/窗口总增量/重复次数/平台；句柄等按对象类别判断是否有界。
- 单次300秒高平台、尾段下降或一次无异常都不能证明无泄漏；稳定结论需满足预定重复/对照/更长观察协议（仅当标准决定需要才另批实验）。
- Host测量进程增长与Worker分开，证据/observer内存不能冒充Worker泄漏；若需要验证层开销，单独baseline/control。
- 无预批准斜率/重复要求→`RESOURCE_LEAK_NOT_EVALUATED`，不是PASS。

## 4. 证据/生命周期/Provenance硬前置（两标准共用）

RT-v1/RS-v1的结论都必须带以下证据，缺失→INVALID/UNRESOLVED，不得默认为True：

1. 新raw内嵌运行时`actual_head`、git dirty状态/paths、脚本/helper/test SHA；来源未知/dirty/版本不匹配→fail-closed（见provenance addendum）。
2. 新raw直接存底层：`pipe_closed`、`worker_exited`、`reader_exited`、`cleanup_error`，并保留consumer rc/stop、worker rc/cleanup、reader/coord alive、lease最终状态、残留PCM线程、closed/observer restored。严格类型，不靠聚合硬布尔代替。
3. 容量/overflow：预批准上限与真实计数，超限保留失败证据并INVALID，不删行覆盖。
4. 旧raw/旧失败证据不改写；未来fix是验证脚本/schema小修，不改生产PCM逻辑或用阈值让旧数据变绿。

## 5. 结论标签（正式报告只可从中选）

```text
Hard data integrity: PASS|FAIL
Hard supply: PASS|FAIL
Hard lifecycle/cleanup: PASS|FAIL
Evidence/provenance/capacity: VALID|INVALID
RT engineering (RT-v1): PASS|FAIL|NOT_EVALUATED
UX playback SLO: NOT_ESTABLISHED|separate approved verdict only
Resource operational safety: PASS|FAIL
Resource capacity: PASS|FAIL|NOT_EVALUATED_NO_ENVELOPE
Resource leak/stability: PASS|FAIL|NOT_EVALUATED_NO_PROTOCOL
Overall Stage S: not inferred from any single row; independent acceptance required
```

不允许把`RT_ENGINEERING_PASS`改写成`UX PASS`，不允许将`RESOURCE_OBSERVED`写成`RESOURCE_PASS`。

## 6. 当前S6.4按v1草案的只读映射

|项目|状态|
|---|---|
|Hard data/supply/capacity|PASS，已接受|
|历史运行provenance|已由外置附注关闭|
|RT-v1工程约束|S6.4有完整诊断基线、算术在100ms工程上界内；但policy当时未批，不追授PASS；未来正式run需预注册|
|UX播放体验|未建立/未测|
|Resource operational safety|本次清理/退出正常；资源总量不参与此项|
|Resource capacity|未评估（没有预先批准且不推断数值envelope）|
|Resource leak/stability|未评估（单次平台非证明；handles峰值需诊断）|
|stage S整体/Stage C/正式播放|未通过/未启动|

## 7. 待批准项与后续顺序

请独立审查对以下明确签核：

1. RT-v1：将`T=一个tick周期`的dispatch/completion上界正式作为**工程**约束，不冒充UX SLO；全部ticks/不删outlier/预注册后适用。
2. UX-SLO：明确为尚未建立，需在真实播放链路前由产品另行定；本轮不擅填用户毫秒目标。
3. RS-v1：先进行只读、分类型handle诊断；在此之前无handles/RSS/threads容量数值；envelope与leak protocol须另批准。
4. 任何新实验仅在验证层provenance/生命周期字段小修、确定性测试及上述标准批准之后，按需做短时定向诊断；**不自动重跑300秒**，不开始Stage C/正式播放。

**本草案只建立验收语言与闸门，不改变现有结论：S6.4硬门PASS、provenance关闭；实时UX/资源/Stage S整体仍未通过。**
