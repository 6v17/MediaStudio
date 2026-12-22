# Phase 1.8.4-7C-3 / Stage S.6.2 / G1 — 固定时间与读取归因确定性验证

## 0. 状态

**G1完成：只新增独立验证层确定性辅助模块与测试，41个用例通过，重复5次稳定；合并定向164 passed，全量464 passed。**

- 基准HEAD `a8f37aec3d194cae30bb040763877223f4ab569e`。
- 只新增`scripts/s6_2_g1_timing.py`（验证层确定性辅助）、`tests/test_phase1847c3_s6_2_g1_timing.py`、G1证据及本报告；同步README/pytest摘要。
- 未改现有`underrun_v2.py`/旧阈值/生产PCMChunkReader/Worker/MLT Builder/Compiler/Feeder/TimelineWindow/音频播放链路/buffer/chunk/prebuffer/priority。
- G1本身未运行MLT或真实长测；未运行300秒、未进入Stage C、未集成。
- 旧S6/P0/G2/G3原始证据未改；全量测试含既有回归套件，不把测试通过等同Stage S验收通过或新policy生效。

交付：

- 辅助模块：[`s6_2_g1_timing.py`](../scripts/s6_2_g1_timing.py)，SHA-256 `fec1c6b6a39a9669efee0cd2271f6fc7d600927fc8964ab64fc5d9bda81231a7`
- 测试：[`test_phase1847c3_s6_2_g1_timing.py`](../tests/test_phase1847c3_s6_2_g1_timing.py)，SHA-256 `9b92d44f2caa2b912ef89e422969645161cdb8418c2b977c5a616664cc745263`
- 证据：[phase1847c3_s6_2_g1_deterministic_tests.json](evidence/phase1847c3_s6_2_g1_deterministic_tests.json)，SHA-256 `c4b035c51f608f0025c73ff6ea6837e4b134a5777d6ba488730f2821c5422bb4`

## 1. 辅助模块实现范围

`s6_2_g1_timing.py`仅导入stdlib `dataclasses/threading/time/typing`，不导入生产PCM/Worker/MLT代码，也不改旧验证器。它是测试用确定性模型，不是生产scheduler或已生效的新Probe/policy。

### 1.1 不可变计划

- `PlannedAllocation(tick_index, nominal_bytes=B_k, cumulative_target=C_k, tick_due_ns, last_sample_due_ns)`冻结。
- `build_fixed_plan(t_play, expected, tick_ns=100ms,bps=192000)`只根据计划B/时间构造：
  - `C_k=sum(j<=k)B_j`
  - `tick_due=t_play+k*tick_ns`
  - `last_sample_due=t_play+ceil(C_k*1e9/bps)`
- API不接受实际消费X/Y/buffer/wake/service；`ActualProgress(X_consumed,Y_delivered,B_buffer,R_returned)`是独立观测类型。
- `plan_identity(plan)`只能接受计划，不能接受ActualProgress；用来断言实际变化不改计划。
- `overdue_allocations(plan,start,now)`返回全部到期未派发的原始逻辑分配，逐个保留原C/deadline；不合并、不重算。

### 1.2 同锁Condition.wait wrapper与归因

`AuditedCondition`是真实`threading.Condition`的验证-only wrapper：

- 在`wait()`入口检查调用线程已拥有同一真实RLock；否则抛错。
- 在持有同一把锁的入口采样：
  - consumer thread ID；
  - reader ID与Condition identity；
  - stream state；
  - 当前buffer bytes与capacity；
  - 当前请求bytes；
  - timeout；
  - entered/returned ns（同perf时钟）。
- 实际等待/`notify_all`委托真实Condition；返回后记录returned ns和notified/woke结果；不改生产代码。

`attribute_wait`规则：

|条件|归因|
|---|---|
|consumer thread、同reader/同Condition、入口持同锁、state=streaming且buffer<requested|`UPSTREAM_WAIT`，duration=returned-entered|
|非consumer线程、streaming且buffer达到capacity|`PRODUCER_BUFFER_FULL_WAIT`，非上游|
|consumer entry但state非streaming（failed/cancelling/source_eof/completed等）|`TERMINAL_CLEANUP_WAIT`，非上游|
|streaming且buffer>=requested|`BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT`，非上游|
|缺字段/逆序/非法timeout/跨线程/跨reader/跨Condition/未同锁/request不匹配|`WAIT_ATTRIBUTION_INDETERMINATE`，`upstream_wait_ns=None`与具体reason|

`summarize_waits`只累加已确认upstream区间；任何不确定返回null；有效实际upstream区间若重叠也返回`WAIT_INTERVALS_OVERLAP`与null，不重复相加。已完整观测并确认0次等待返回0。

### 1.3 精确非重叠分段

- `TimedSegment(name,kind,start,end)`、`partition_timeline`把wait/observer/lock等特殊区间与service gap分区；`validate_transaction`要求：
  - 首段从total_start开始、末段到total_end结束；
  - 邻段无缝、无重叠、无逆序；
  - 所有段时长之和==total_end-total_start；
  - wait与service重叠显式报告。
- 非法缺失/逆序/重叠返回not ok，测试不会把它们当有效等待相加。

## 2. 确定性测试矩阵

新增测试文件19个函数、参数化后**41 collected cases**；用真实RLock/Condition线程fixture做并发行为，用确定性记录覆盖无效边界，不启动MLT。

|要求|测试覆盖|
|---|---|
|固定C/deadlines不受实际X/Y/R/B/wake改写|计划仅由B累计；多组ActualProgress变化后plan identity不变；前tick实际partial9600B时A2仍200ms、A3仍300ms；错误150ms仅作反例|
|missed ticks逐个保留|wake=260ms时A1/A2分别原due100/200ms、原C19200/38400；不合并；实际lag不改due|
|catch-up子分配原deadline|wake360ms三个overdue保持各自C19200/38400/57600、deadline100/200/300ms；三段独立service且精确partition；不能用后一child deadline替代最前|
|`try_completed`仅初始try，非whole read|G2真实Probe initial try18,100ns vs实际wait244,888,200ns；初段不包含wait/afterblock/finalization/observer|
|0/1/多次wait|空预期0；真实wrapper buffer足够full无wait；真实1次producer补满；两条/多条等待逐条sum；空区间合法|
|spurious wake与timeout retry|真实wrapper：producer先notify但buffer仍空→第二个真实wait；第一次真实timeout False且无数据→第二次wait由producer补满；两条均为实际upstream等待，保留两个区间|
|buffer不足producer补入|真实wrapper入口buffer0<request，streaming、同thread/reader/condition、同锁；producer补满notify；返回full仍确认upstream硬等待|
|buffer足够不误记|真实wrapper buffer=request等待timeout，分类`BUFFER_SUFFICIENT_NO_UPSTREAM_WAIT`，summary upstream0|
|producer buffer-full wait|真实producer线程buffer=capacity在streaming等待，入口buffer/cap/timeout记录正确；分类生产满buffer等待，非consumer upstream；summary0|
|terminal cleanup wait|真实wrapper failed/cancelling/source_eof/completed四状态等待，均`TERMINAL_CLEANUP_WAIT`，非上游|
|锁竞争与after_block重取锁|真实holder线程持锁使consumer初始acquire阻塞，再模拟after_block重取锁阻塞；只归lock service，wrapper无wait记录，summary0；区间partition精确|
|observer耗时|真实upstream wait后增加实测busy observer≥300µs；observer独立segment，summary仍仅wait duration；observer增到800ns的确定性算例不改变upstream1000ns|
|时间戳缺失/逆序/重叠/跨线程/跨reader/跨Condition/未持锁/request不匹配|参数表逐一得到INDETERMINATE与具体reason、summary null；重叠段`validate_transaction`拒绝并报告wait_overlaps_service；缺口/逆序拒绝|
|固定C与实际字段隔离|ActualProgress X/Y/B/R多种组合；wrong actual-consumed公式明确拒绝，计划API不能接收actual对象|
|G2历史真实blocking回归|旧raw hash前后exact；按真实9个边界+实际wait分段，全部相加245,025,800ns==历史read_duration_ns；wait仅244,888,200；API外壳多40,500，read total多137,600；无改写|

**每个有效分段测试都走`validate_transaction`检查无重叠且总和精确；无效/缺失/逆序/重叠测试明确断言校验器not ok。**

## 3. G2真实历史回归细节

只读[G2原始真实blocking证据](evidence/phase1847c3_s5_g2_real_blocking.json)，未改hash `95db6e51…`（完整值见证据JSON）。真实Probe `modes[0].probes[0]`、实际`condition_wait_calls[0]`：

```text
5600 + 900 + 18100 + 200 + 16300 + (4500+244888200+36000) + 48600 + 7400
= 245,025,800ns == reported read_duration_ns
```

- 初始nonblocking try段18,100ns，不是whole read。
- 真实Condition.wait wrapper interval244,888,200ns，是该逻辑读取唯一可归因upstream等待。
- blocking public API interval244,928,700ns中wait外40,500ns不计upstream。
- after_block重取锁/snapshot/Probe finalize合并48,600ns，caller返回额外7,400ns；legacy无更细边界不猜。
- 旧G2无per-Probe observer timing，未把它当0或反推；测试只作已存在分段回归。

## 4. 测试运行结果

|运行|结果|
|---|---|
|新G1测试首轮|**41 passed in0.29s**|
|新G1重复稳定性5次|41 passed分别0.20/0.19/0.20/0.19/0.20s，全部通过|
|合并定向（S4＋G1/G1.1真实Handle/timing＋G2/G2.1/G2.2/G2.3＋新G1）|**164 passed in1.59s**|
|全量最终|**464 passed in115.93s**，exit0，无原生异常|

日志：`.cache/pytest-phase1847c3-s6-2-g1-unit.log`、`.cache/pytest-phase1847c3-s6-2-g1-targeted.log`、`.cache/pytest-phase1847c3-s6-2-g1-full.log`。

## 5. 变更范围与未实现项

- 只新增验证层辅助/新测试、证据和报告；没有改任何既有生产/验证器/旧阈值/旧脚本。
- `AuditedCondition`只是测试fixture wrapper，不是实际`BlockingProductionReaderAdapter`/`ConditionWaitObserver`的新字段实现，也不输出新schema Probe。
- 没有实现新fixed-tick driver、新policy状态机、新实时性预算或取消旧WAKE分类；这些仍需独立复审。
- 没运行新的真实MLT/300秒/Stage C/性能实验；旧证据不改写。
- 测试通过仅证明本确定性模型与边界分类/分段一致，**不宣布Stage S验收通过，不据此追认历史S6 PASS，也不构成生产门禁**。

**S.6.2/G1确定性验证交付完成，暂停等待独立审查。**
