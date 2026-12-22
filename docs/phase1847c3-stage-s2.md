# Phase 1.8.4-7C-3 / Stage S.2 — 实时欠载验收语义修订（只读审查与设计）

## 0. 范围、结论与状态

**本轮只交付审查、实测和提案；没有改生产、P0默认、旧门禁或任何历史证据，没有跑新的300秒流，没有开始Stage C，没有把Stage S改判通过。**

- Stage S原失败记录和结论原样保留：旧门禁下zero-starvation未通过。
- S.1已证明旧P0会把成功read返回后的planned相位差计成deficit；但原轮raw缺失，不能倒推一定是假阳性。
- S.2结论：**旧P0的`starvation`应降级为legacy诊断标签，不能直接作为“生产供数不足”的充分证据。** 新提案必须分别测“消费者进展”“父端ready供应”“时钟/采样相位”，并让无法归因的轮次不能通过。
- 高分辨率候选时钟只进入“独立验证队列”，**本轮不更换正式计时基准**。
- 未修改`docs/evidence/phase1847c3_s_long.json`、S.1证据、P0 harness或生产PCM/MLT/Builder/Compiler/Feeder/UI；未调线程优先级、cap、预缓冲或采样门槛。
- 只读设计/探针后全量回归：**300 passed in114.64s**；没有新增门禁实现或新的实时流实验。

交付：

- 本设计：[phase1847c3-stage-s2.md](phase1847c3-stage-s2.md)
- 时钟只读微基准：[phase1847c3_s2_clock_review.json](evidence/phase1847c3_s2_clock_review.json)，SHA-256 `180615432e3d09fcdef033363d3862cc0688e5239bc22076b14e31c0fdad9a1b`
- 探针：[probe_stage_s2_clocks.py](../scripts/probe_stage_s2_clocks.py)

## 1. 旧P0指标的问题

旧公式（有意的单调时钟推进本身没有错）：

```text
planned(t) = min(E, B0 + R*(t-t_play_start))
actual(t)  = 已成功read返回的累计bytes
deficit(t) = max(planned(t)-actual(t), 0)
```

问题在于**何时取值、把什么当成归因**：

1. 调用read时只请求当时`due=min(request,planned-consumed)`的bytes；返回后用更晚的`actual_done`时刻重新算planned并采样。成功返回当前旧tick的bytes，时钟可能已经跨过下一tick，于是planned自然大于本次returned+旧actual。
2. 正deficit与“真正timeout、buffer空、producer没写”共用一个`starvation_events`标签。它既可能包含真实的极短供数不足，也可能只是读取在途/消费线程调度/粗时钟相位。
3. `cumulative_deficit=∫deficit dt`是对这种混合状态的积分，不能单独证明供应短缺；trapezoid还可能把第一次正样本之前的上升段计入面积。
4. `actual(t)`是harness把bytes读回Python后的累计，不是“已有bytes已经能供应播放”的库存。已经把足够bytes放进父端buffer、但consumer线程尚未取出时，`actual<planned`不等于producer不足。

因此旧指标保留为**consumer post-sample progress deficit (legacy)**；不能把它改名后继续作为新门禁唯一依据，也不能直接删掉旧失败。

## 2. 时钟只读对比

### 2.1 实测方法

`probe_stage_s2_clocks.py`在当前Windows/Python环境、单进程、约1秒resolution观察/9×500,000次调用批次下，用`perf_counter_ns`作为两种时钟共同的外层计时器。测量为只读，不启动MLT worker或实时流。它不替代下文要求的独立长期时钟验证。

### 2.2 结果

|项目|`time.monotonic_ns`|`time.perf_counter_ns`|
|---|---|---|
|Python `get_clock_info`实现|`GetTickCount64()`|`QueryPerformanceCounter()`|
|声明分辨率|0.015625s|1e-7s|
|monotonic / adjustable|true / false|true / false|
|1秒采样次数|4,624,384|3,888,128|
|相邻差为0|4,624,320|0|
|非零相邻差次数|64|3,888,128|
|观察到的非零差|15,000,000ns×24；16,000,000ns×40|最小200ns；主要为200ns×1,839,942、300ns×1,980,064；其余较长，最大96,600ns|
|负差次数 / 回退|0|0|
|调用含Python循环的median ns/call|40.616（39.074–42.381）|57.992（55.915–59.458）|
|同批空Python循环median ns/iteration|10.497|同左|

解释与边界：

- 粗时钟实际只以约15/16ms更新，与S.1实测和旧peak2880=15ms×192000一致。
- `perf_counter_ns`明显无此粗量化；循环里连续读取的最小非零间隔200ns已包含Python调用/循环cadence，不能把200ns称作裸QPC分辨率。Python报告为100ns；QPC典型相邻调用约200–300ns。
- 较长96.6µs的间隔是线程被调度/其他系统活动造成的**调用间隔**，不是时钟回退或固定分辨率；负差为0。
- `perf_counter_ns`调用开销比`monotonic_ns`略高（本微基准含循环每调用约+17ns），并非免费，也绝不是可未经独立验证就采用的正式时间基准。
- 该微基准仅单进程、短时、无长期频率变化/睡眠恢复/多线程/多进程测试，不能作为新验收时钟的最终授权证据。

### 2.3 时钟决策

1. **不更改正式计时基准。** 不改生产播放/MLT/harness默认，也不把旧证据用新钟重算。
2. 把`perf_counter_ns`仅列为**验证层候选事件时钟**。新门禁要等独立时钟验证通过后才能启用；验证未通过或不可用时是`CLOCK_UNVALIDATED/INDETERMINATE`，不得静默回退到粗钟后判通过。
3. 新遥测可在每个事件同时保留`monotonic_ns`用于旧报告对照/粗tick审计，但新的极短相位和definite/ambiguous区间只由验证通过的候选高分辨率时钟确定，绝不混用两个时钟相减。
4. 独立时钟验证至少覆盖：多线程/多进程单调性、较长时钟only运行无回退、睡眠/恢复、CPU频率/电源变化、与OS QPC频率/独立参考的漂移、调用p95/p99和与consumer读负载并发时开销。时钟only验证不是新的300秒性能验收。

## 3. Read事件的最小语义

每个真实demand（计划due bytes>0且未到expected cap）至少要能还原：

- 调用前：候选钟`t_before`、planned、actual `X`、父端已交付`Y`、buffer `B=Y-X`、请求字节`D`。
- 调用方式：非阻塞`try_read_chunk`探测，或进入阻塞`read_chunk`及timeout；请求bytes、实际返回bytes、等待时长。
- 调用后/返回：`q`返回bytes、立即返回/发生实际等待/真实timeout、buffer水位前后、`Y`是否增长、实际消费后`X`、新的planned、候选高分辨率经过时间。
- 旧粗钟的起止读数和是否跨15/16ms tick，仅作相位审计；不能只用“跨/未跨tick”决定供应是否正常。
- source state（streaming/EOF/fail/cancel）与worker alive/exit；窗口外正常EOF不标starvation。

**成功返回不能自动算供应正常。** 例：buffer已空、blocking read等了0.5ms才拿到少量bytes并成功返回——消费者确实经历了供数等待，必须保留为短时供数不足。
**成功返回后的正planned deficit也不能自动算生产欠载。** 例：bytes早已在父端buffer、读取线程只是跨了粗tick或调度晚——这是consumer进度/相位，不是已确认producer不足。

## 4. 新指标定义（提案，尚未启用）

记：

- `R=192000bytes/s`，expected累计`E`；是实时容量，不改。
- `P(t)=min(E, B0+R*max(0,t-t_play_start))`：从play-start起应已到期的累计消费量；预缓冲等待`t<t_play_start`不定义starvation。
- `X(t)`：成功交回consumer/被verification消费的累计PCM bytes。
- `Y(t)`：父端规范buffer已交付累计=`X(t)+B(t)`（streaming正常路径无丢弃；在同一把现有handle锁下的一致性只读snapshot取得）。它不是“worker已写stdout累计”；后两项不可混为一谈。
- `B(t)=Y-X>=0`；`Q(t)`是`PeekNamedPipe`的非消费型OS pipe当前可用bytes，仅归因诊断，不能与Y机械相加作为严格累计公式（读数非原子、reader并发搬移）。

### 4.1 Consumer progress deficit（只描述进展）

```text
C(t) = max(P(t) - X(t), 0)
```

报告样本、区间、peak、积分和范围。它回答“consumer已交回bytes相对计划落后多少”，**不回答为什么落后**。

### 4.2 Parent ready-supply deficit（父端已交付供应缺口）

```text
G(t) = max(P(t) - Y(t), 0)
G(t) <= C(t)
```

- `G=0, C>0`：应有bytes已交付到父端buffer，只是consumer累计尚未取走；不是已确认producer不足。
- `G>0`：即使consumer能立即取走全部Y，也不足以满足P；是供应不足的必要条件。
- `G>0`本身仍可能是consumer线程长期未消费导致buffer满→反压worker→Y停止增长；需要与主动demand及因果先后结合，不能单独定罪producer。

### 4.3 Coherent snapshot与时钟bracket

同一状态必须在现有的handle Condition下一次只读取得`X,Y,B,state`；时间取**锁前**`t1`与**锁后**`t2`，不把`t1`的旧X和`t2`的新P直接相减当作同刻事实。

```text
P_lo = P(t1), P_hi = P(t2)
definite C>0  iff P_lo > X_snapshot
definite C=0  iff P_hi <= X_snapshot
否则 C_phase_ambiguous（不得计0，也不得计已确认starvation）

G_definite>0 iff P_lo > Y_snapshot
G_definite=0 iff P_hi <= Y_snapshot
否则 G_phase_ambiguous（不得判通过）
```

候选高分辨率时钟、短snapshot和同一锁提高真definite比例；**不能靠调短采样周期把ambiguous藏掉**。任何会改变结论的未决ambiguous使该轮`INDETERMINATE/NOT PASS`，直到独立方法复核；不能把它计作0来通过。

### 4.4 Demand observation：确认“消费者-facing供数不足”

旧P0只有阻塞读和100ms timeout，会把事件发生时刻推迟到timeout，并混合跨tick相位。新提案的**验证consumer协议**使用现有public API：

1. 到计划due时取正确planned/actual，设本次due请求
   `D = min(request_chunk_bytes, P-X)`（按4-byte帧对齐；`D>=4`才请求）。
2. 先在候选高分辨率和coherent snapshot下调用现有`try_read_chunk(max_bytes=D)`：
   - 返回`q=D>0`：本次请求的due bytes已可从父端buffer立即取出（`ready_full`）；先正常消费，再处理新到期的下一段。
   - 返回`0<q<D`：**partial demand observation**；本次应到期量不能由buffer一次满足。
   - 返回`None`（无data）：**empty demand observation**。
   这三种都记录请求、返回、调用前后B/Y/X、state、worker alive。
3. 只有empty后，才用现有阻塞`read_chunk`等待下一批data；记录进入阻塞到成功/真实timeout/终止的候选钟经过时间。**即使最后成功返回bytes，从empty时刻到有可用bytes的时间仍是真实consumer-facing供数等待，不能抹掉。**
4. 若try阶段partial/empty时`D>0`、流仍active且P尚未封顶，则：

```text
supply_shortfall_bytes_at_observation = D - q > 0
shortfall_start = t_observe
shortfall_end = first later time at which消费者请求量能得到满足（ready_full）
                或恢复/结束证据；若一直无data则继续，不设最短时长
```

   这是一种**consumer-facing confirmed supply shortfall**。没有最短持续时间/最小bytes豁免：<1ms、不足4-byte的边界按帧策略仍不能通过；只要due请求不能由当时buffer满足就保留。
5. 对每个episode记录开始/结束候选钟、最早/最晚bracket、请求累计、实际返回累计、缺口peak/积分、期间真实timeout（若有）、是否曾成功返回/partial、buffer/pipe快照。timeout变成episode中的证据之一，不再是发现starvation的唯一方式。

这样能识别真实的短时供数不足，包括：

- buffer耗尽后producer停0.5ms，随后成功read返回——confirmed short supply episode；
- partial return多次，最终timeout——仍从第一次无法满足due起计，不丢前面的短缺口；
- 无timeout但buffer只勉强返回0bytes多次——confirmed；
- 数据早已在buffer、只是粗tick/consumer读取晚——try会ready_full，不进入supply episode。

### 4.5 归因：供应在哪个边界不足

确认consumer-facing shortfall后，仅在这段有界窗口做最小归因，不全程高频poll：

|额外证据|标签|含义|
|---|---|---|
|empty/partial时`sender父端buffer`应满足`G_definite>0`，OS pipe `Q`可读到的bytes已足够覆盖due request，而parent reader未搬入|`DELIVERY_SHORTFALL`／Reader-transport|上游可能已写入stdout，短在OS pipe→父端buffer搬运或Reader调度；不能叫MLT停流|
|episode期间Q=0、worker仍alive且非terminal、父端buffer空/不足|`UPSTREAM_SUPPLY_SHORTFALL`|不足发生在parent-ready供应边界；可能是MLT produce、worker写stdout或OS pipe写入；没有worker内部时钟不能进一步定责到MLT|
|Q快照未知、采样矛盾或无法确定|`SUPPLY_SHORTFALL_ATTRIBUTION_INDETERMINATE`|仍不能通过；不能默认为空/正常|
|证据显示consumer自己在buffer有足够data时不取，或消费线程长时间未运行，随后才反压至G>0|`CONSUMER_LAG_CONFIRMED`或`CONSUMER_ORIGIN_UNATTRIBUTED`|不是已确认producer不足；但也不能算clean realtime通过，须单独判无效/失败原因|

`Q`只在trigger后的短窗口取，避免S.1式全时poll侵入。Q读数本身非原子，只能作为归因证据，不能改变“try时buffer无法满足D”的供应事实。

### 4.6 Consumer lag、相位误差、无法判断

**`CONSUMER_DEFICIT_OBSERVED`**：`C_definite>0`或读取调用结束晚，但`P_hi<=Y_snapshot`，且try能ready_full（bytes已在父端buffer）。它表明consumer累计/线程没跟上，不是父端交付不足。记录`C_peak`、catch-up时长、调用延迟；不能自动当producer starvation，也不能当“正常供应”忽略。

**`CONSUMER_LAG_INDUCED_SHORTFALL`**：可追溯到此轮先前consumer backlog/未运行，父端buffer达到cap反压后才出现partial/empty；与真正的upstream shortfall分开，但整体仍不能无损通过。

**`PHASE_ONLY`**：只有在同一coherent bracket下`G_definite=0`、`P_lo<=...`、try ready_full，且旧算法若用更晚P才显示正deficit时成立。旧P0反例属此；不能凭旧deficit倒推。

**`CLOCK_PHASE_AMBIGUOUS`**：`P_lo<=Y<P_hi`或`P_lo<=X<P_hi`，无法在候选钟精度下确定；既不算confirmed也不算normal → `INDETERMINATE/NOT PASS`。

**`CLOCK_UNVALIDATED` / `INSTRUMENTATION_INVALID`**：候选钟未独立通过、时钟回退、snapshot非同一锁、事件丢失/乱序、telemetry缺失或诊断本身改变调度使归因不清；同样不能通过。

## 5. 新验收门禁提案（版本化、尚未生效）

建议命名`RT-UNDERRUN-v2`，只用于**未来、预先注册的验收round**；不能重审/覆盖Stage S v1。

### 5.1 PASS必须同时满足

1. 原完整性/终态门禁不变：expected==delivered==consumed、完整SHA exact、COMPLETED、Worker/Reader/Coordinator/pipe/lease清理、无资源异常增长。
2. 候选高分辨率时钟独立验证通过；本轮clock/bracket/telemetry有效性通过；没有乱序/丢失/未决ambiguous。
3. **零确认consumer-facing supply-shortfall episode**：无论是否最终成功返回、duration多短、bytes多小、是否真实timeout。不能通过缩短采样间隔来宣称没看到。
4. 不允许有`G_definite>0`却没有充分归因的窗口。若归因尚未完成→`INDETERMINATE`，不是PASS。
5. Consumer lag单独报告且不能污染结果：若它干扰到供应判定或导致backlog-induced shortfall，本轮不通过；若只是已交付足够data下的短暂in-flight相位，记录原始C/catch-up，不用旧post-return积分作为supply gate。
6. 预缓冲等待、正常EOF尾部仍排除；prebuffer timeout是独立startup失败。

### 5.2 非PASS类别（不可混写）

|结果|产品供数结论|该轮状态|
|---|---|---|
|`SUPPLY_SHORTFALL_CONFIRMED_DELIVERY`或`..._UPSTREAM`|确认consumer-facing供数不足；不细化为MLT内部原因除非独立worker证据|**FAIL under v2**|
|`CONSUMER_LAG_CONFIRMED` / `CONSUMER_LAG_INDUCED_SHORTFALL`|不是已确认producer不足，但consumer服务/测量有效性有问题|**NOT PASS/INVALID for clean realtime**，原因另列|
|`PHASE_ONLY`且coherent证据充分|不构成供应不足|该事件不扣supply；整体还可按其他gate判|
|`CLOCK_PHASE_AMBIGUOUS` / `ATTRIBUTION_INDETERMINATE` / `INSTRUMENTATION_INVALID`|不知道|**INDETERMINATE, 不得通过**|
|`CORE_FAILURE/EARLY_EOF/CLEANUP_ERROR`|不是starvation分类|**FAIL完整性门禁**|
|`PREBUFFER_TIMEOUT`|启动门槛未达，不是播放后starvation|**独立startup FAIL**|

门禁不设“允许几次/16ms以内忽略/峰值低于多少可忽略/采样稀疏一点即可”的豁免。成功read晚返回须看它是否从empty/partial开始；最终SHA exact不能抵消中途确认的短供数不足。

## 6. 确定性测试矩阵（后续实现与独立审查用；本轮未实现新门禁代码）

用可控高分辨率假钟、内存data producer、可控reader延迟逐项做纯验证测试；真实MLT必须另分测试并披露开销，不能把假钟测试冒充benchmark。期望分类如下：

|ID|场景|新分类|v2结果|
|---|---|---|---|
|T01|正常预缓冲后始终ready，1×消费|normal，C仅可解释in-flight|PASS|
|T02|旧P0反例：data一开始全可读，只read跨粗tick|`PHASE_ONLY`；G_definite=0|不产生supply事件；整体看其他gate|
|T03|信用耗尽后真实生产停0.5ms，empty try；随后成功读到|`SUPPLY_SHORTFALL`，不因成功返回或短而消失|FAIL|
|T04|生产短停顿但Y始终>=P，父端buffer完全吸收，无消费缺口|`BUFFERED_PRODUCER_JITTER`，不是consumer underrun|PASS；jitter可另作advisory，不能伪称零生产抖动|
|T05|data已在buffer足够；consumer线程被挂起20ms后才try，try立即full|`CONSUMER_SERVICE_LAG`，不是supply；记录catch-up|NOT PASS for clean realtime/原因consumer，不叫producer starvation|
|T06|consumer长期不取，buffer到cap反压，之后才出现G>0|`CONSUMER_LAG_INDUCED`/`UNATTRIBUTED`|NOT PASS/INDETERMINATE，绝不归给MLT|
|T07|try empty→进入blocking→0.3ms后成功返回少量|confirmed short supply episode从empty起；成功返回不洗白|FAIL|
|T08|try partial `0<q<D`，流active|confirmed supply observation，记录D−q|FAIL|
|T09|try full `q=D>0`，没有等待|ready_full，不确认supply不足|按其他gate|
|T10|真实timeout无data，empty已先记录|timeout是episode证据，不是开始时刻|FAIL（supply）|
|T11|正常读到expected cap，EOF尾部静息|EOF tail excluded|PASS|
|T12|early EOF，expected未到|core `EARLY_EOF`，不是已确认supply episode标签|FAIL完整性|
|T13|预缓冲直到startup timeout仍不足|`PREBUFFER_TIMEOUT`|独立startup FAIL，不计后play|
|T14|候选钟bracket `P_lo<=Y<P_hi`或`P_lo<=X<P_hi`|`CLOCK_PHASE_AMBIGUOUS`|INDETERMINATE/NOT PASS|
|T15|假钟回退/分辨率不足/`perf_counter_ns`未通过独立验证|`CLOCK_UNVALIDATED`|NOT PASS，不回退粗钟判过|
|T16|try empty时Q已足够但Y未搬入|`DELIVERY_SHORTFALL/READER`，consumer-facing不足确认但不是MLT停流|FAIL supply，原因Reader/transport|
|T17|try empty、Q=0、worker alive active|`UPSTREAM_SUPPLY_SHORTFALL` at parent boundary|FAIL supply；MLT vs worker写各层需更多证据|
|T18|事件时间戳/seq乱序、snapshot非同一锁、遥测缺失|`INSTRUMENTATION_INVALID`|NOT PASS|
|T19|try full但调用wall latency长，返回时P又超过X，随后立即从buffer catch-up|in-flight consumer catch-up，不确认supply；G_definite=0|记录C/latency；若最终无未归因lag可按其他gate|
|T20|无任何above边界证据，仅旧P0积分>0而raw缺失|`LEGACY_AMBIGUOUS`|不能用于v2 PASS；旧Stage S保持FAIL|

T03/T07/T08/T10/T16/T17必须能抓真实极短不足；T02/T05/T06必须不把它误归给producer。若实现不能满足其中一个反例，新gate不得启用。

## 7. 最小化、低侵入遥测方案

**不采用S.1的5ms全时poll作为门禁测量。** 它3.27%单核CPU、周期性拿Condition锁/GIL且采样不均匀，既可能遮住短事件又制造poll deficit。S.1仅保留为诊断先例。

新gate最小 instrumentation（本轮只设计，未实现）：

1. **事件驱动，非全程poll**
   - 每个planned demand只取一次coherent只读snapshot和try_read结果；遇empty/partial后进入episode，阻塞read返回/timeout时再取。
   - 不记录无限事件：每事件固定小结构，rolling ring与triggered episode窗口固定容量；无event时只留聚合计数。
   - 只在confirmed/partial/empty触发后的短窗口可选用`PeekNamedPipe`取Q和只读进程alive（不reap Popen）；无trigger不做高频资源poll。
   - 不再用1/2/5ms定时采样来“更密地看deficit”；采样密度不是供应是否存在的判定标准。
2. **时间戳**
   - 候选QPC `perf_counter_ns`提供事件时间；每事件保留monotonic_ns供比较，不跨越clock相减。
   - 每次状态snapshot用t1锁前/t2锁后做definite/ambiguous bracket；记录tick-cross仅审计。
   - 未通过独立验证前不得启用调用次数/基准的正式门禁。
3. **事件字段**：
   `seq, thread_role, event_type(demand_try/block_enter/block_return/timeout/terminal), t1_ns,t2_ns,mono_before/after, P,R,E,B0, D_requested, q_returned, B_before/after, X_before/after,Y_before/after, state, wait_ns, stream_timeout_bool, C/G definite/ambiguous, episode_id, worker_alive/exitcode, Q_probe_only, lease_exists`。
   所有bytes都是整数、4-byte帧；time用整数ns。`Y=X+B`需同一锁snapshot；不拿分别读取后拼的旧值。
4. **低干扰验证**
   - 先验证wrapper/只读快照本身不改变delivery、不会持有锁跨blocking wait；try_read只在consumer线程。
   - 同一harness baseline/telemetry对照测CPU、调用p50/p95/p99、Condition等待/GIL、是否诱发consumer lag；开销不能达到会改变scheduling validity的程度。S.1 3.27%是反例，新方案须独立量测后预设接受界限，不能先看pass结果再调。
   - 不能保证零开销；若telemetry造成lag/ambiguous，该轮INDETERMINATE。
5. **可观察性边界**
   - 不改生产埋点意味着无法直接看到MLT内部produce时刻或OS写入bytes累计；新gate只能有coverage地确认consumer-facing不足并把归因到“父端ready/Reader/上游边界”。若需MLT内部定因，另立独立授权，不在本轮。

## 8. 新旧门禁差异与兼容策略

|方面|旧P0 / Stage S v1|新提案RT-UNDERRUN-v2（未生效）|
|---|---|---|
|时间|粗monotonic_ns；post-return重算planned|候选高分辨率事件钟+coherent bracket；粗mono仅供对照|
|发现时机|100ms timeout或成功返回后都可能标记|try due请求无法满足即确认起点；成功晚返回不洗白|
|核心量|`max(P-X,0)`单一starvation|C(X), G(Y), demand q vs D, pipe归因分层|
|短时不足|可能漏发现或延迟到timeout；也可能假阳性|无最短duration豁免；partial/empty即记|
|data已在父端但consumer晚|与producer不足混在legacy标签|consumer lag，不叫producer starvation；不得当clean PASS|
|相位误差|无独立类别，混入同一个事件|PHASE_ONLY需coherent证据；未决ambiguous→INDETERMINATE|
|通过条件|zero legacy starvation等|零confirmed supply shortfall且无未归因G/bracket/telemetry问题|
|历史结果|Stage S1 fail及证据不可变|不回审、不改判；旧失败仍保持|

兼容/迁移：

- **旧指标保留读得到**：legacy算法、旧JSON哈希和Stage S原结论都不改；报告同时列`legacy_deficit`和`v2 classification`，不能只换列名或默默重算旧事件。
- 旧Stage S事件在新语义下只能标`LEGACY_AMBIGUOUS/INDETERMINATE`，不能改写成“确认假阳性”；其历史门禁结果仍FAIL。
- 新gate需新版本号、预先注册语义/矩阵/遥测通过标准，并对所有候选round同样执行，不得因某轮legacy失败而选择性切v2，也不得用v2未复现抹掉v1记录。
- 如果v2时钟验证或deterministic matrix失败：保持未启用，不自动降级到旧P0判过，也不更改生产默认参数。

## 9. 是否需要独立验证新的时钟基准

**需要，且不能由本次1秒微基准代替。** 结论建议：

- `perf_counter_ns`作为验证层候选通过初步筛选：单调、无负差、无粗15ms量化、开销可接受；但它还不是正式验收基准。
- 在启用RT-UNDERRUN-v2之前单独跑时钟验证（clock-only、不是新的实时性能通过）：多线程/进程、长时时钟only、睡眠/恢复、电源/频率变化、跨参考漂移、调用p95/p99、并发读时抖动与所有结果的时间戳有效性。
- 验证标准/容忍须在clock-only测试前固定；本设计不设事后可调容忍。若不能验证，v2不能启用/产生PASS。
- 不更换生产播放/MLT/Thread/Feeder的计时基准；只讨论验证层测量候选。

**最终状态：S.2给出可审查的新语义与严格门禁提案；未实现、未启用、未运行新性能实验。Stage S仍未通过，Stage C未开始，原失败记录保持。**
