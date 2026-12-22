# Phase 1.8.4-7C-3 / Stage S.4 — RT-UNDERRUN-v2 独立验证层实现

> **历史阶段记录：独立审查后的原子性/授权边界修正见 [Stage S.4.1](phase1847c3-stage-s41.md)。S.4.1保留原27项并新增7项，当前证据/测试数/开销以S.4.1为准；本页旧计数27/旧hash不覆盖修正。**

## 0. 状态与边界

**S.4实现完成：T01–T20及补充边界/遥测测试共27项全部通过；等待独立审查，未启用为Stage S正式门禁。**

- 仅新增独立验证模块、确定性测试、短时内存producer开销脚本/证据/本报告；未改生产PCM/MLT/Builder/Compiler/Worker/Reader/Feeder/UI/线程优先级/cap/prebuffer/旧P0。
- 未启动MLT Worker、真实PCM Stream、新300秒实验或Stage C；未接入正式播放。
- 未修改Stage S/S.1/S.2/S.3原始证据和结论；Stage S仍未通过。
- 本轮完整回归：**327 passed in113.62s**；S.4定向：**27 passed in0.28s**。本次全量没有原生异常。
- 未提交启用开关/旧门禁代码。新模块默认`telemetry_enabled=False`，默认`authorization=None`时即使显式开启也Fail-closed为`CLOCK_UNVALIDATED`。

文件：

- [underrun_v2.py](../scripts/underrun_v2.py)：独立分类器、固定ring、coherent probe结构、受控内存reader
- [test_phase1847c3_s4_underrun_v2.py](../tests/test_phase1847c3_s4_underrun_v2.py)：27项确定性/契约测试
- [benchmark_stage_s4_overhead.py](../scripts/benchmark_stage_s4_overhead.py)：只计时内存observer开销
- [phase1847c3_s4_telemetry_overhead.json](evidence/phase1847c3_s4_telemetry_overhead.json)：SHA-256 `b5534edd9fcd657eb060dec07f651db3c51969bf79450655a9d97ed9b7f18972`
- [phase1847c3_s4_deterministic_acceptance.json](evidence/phase1847c3_s4_deterministic_acceptance.json)：实际测试node列表/结果摘要，SHA-256 `6999aa940580d353dc25292994161116c8dda4e349e9b8666c9d69de4bf8481a`

## 1. 实现语义

### 1.1 候选时钟与输入

- 独立验证层只接收/使用同一种整数纳秒候选钟的时间戳；`perf_counter_ns`是默认callable，但没有S.3显式授权匹配就会INVALID。
- S.4测试用可控候选钟`controlled_perf_counter_ns`和显式测试`ClockAuthorization`；不调用`monotonic_ns`计算elapsed，不混算两种clock。
- 每个事件的时间是调用方/受控adapter在同一候选钟读取的整数ns；验证器检查type、范围、先增后序、回退，不把旧粗mono当fallback。
- 未声称本模块已获得生产时间基准资格；S.3只是限制性验证层资格。

### 1.2 `PCMChunkReader.try_read_chunk()`只读审查

直接用真实生产`PCMChunkReader`+只有reader相关字段的fake handle做无Worker契约测试：

- `_claim`将第一调用线程记为唯一consumer owner；另一个独立线程调用会抛`PCMStreamConsumerOwnershipError`，buffer与consumed不变。
- 因此**不得让独立探测线程调用try/read**。独立probe若先调用甚至可能抢成owner，正式consumer随后失败。
- 该owner在**同一consumer线程**持有handle的`threading.Condition(RLock)`时可重入调用try，用作同一把锁内snapshot+try的原子adapter基础；本轮只验证契约，未启动真实流或接入生产。
- `try_read_chunk(max_bytes)`在STREAMING：buffer有bytes立即返回`min(max_bytes,B)`（可能partial），无data返回`None`，不改计数。
- 空buffer且SOURCE_EOF → `None`，不是EOF；COMPLETED → `b""`且不消费buffer；FAILED/CANCELLED → typed exceptions。
- 读取成功只在一个调用中拿/放该Condition锁并notify；任何将snapshot和try分开成两个临界区、或不同线程读取的做法必须标非原子/竞态，不能冒充同刻。

本轮没有实现/启用真实production adapter，也没有争用正式consumer；独立验证模块的受控内存adapter在单一consumer线程、同一验证RLock内完成snapshot+try。

### 1.3 Coherent snapshot / DemandProbe

`DemandProbe`记录：

- `seq`、`scheduled_due_ns`
- 锁前`lock_before_ns`、获得锁后`lock_acquired_ns`、try后`try_completed_ns`、释放后`lock_released_ns`
- `before/after`同锁`Counters(X,Y,B,state)`；恒等式`B=Y-X`
- `requested_bytes D`、`try_kind`、`returned_bytes q`
- `atomic_same_lock`、`race_possible`、`consumer_owner_ok`
- 可选blocking起止、block kind/bytes、`after_block`及block snapshot race
- 可选的pipe可用bytes Q与worker alive，仅归因

检验：

- 时间非递减、seq连续、同锁、owner正确、计数器一致、前后转移`X_after=X_before+q`、`Y`在try中不变；
- `D<=P(lock_before)-X_before`，否则INSTRUMENTATION_INVALID，不据坏数据分类；
- 任何丢seq、逆时针/回退、非原子/竞态、计数不一致、ring溢出都INSTRUMENTATION_INVALID，**不可PASS**；原始probe/时间bracket仍保存在ring里，不能假装同刻。
- 若结构/语义需要时钟bracket而出现`P_lo<=Y<P_hi`，输出INDETERMINATE(`G_CLOCK_PHASE_AMBIGUOUS`)，不能算normal或用粗钟fallback。

### 1.4 分类规则（实现）

`EventClass`：`SUPPLY_SHORTFALL`, `CONSUMER_LAG`, `PHASE_ONLY`, `INDETERMINATE`, `CORE_FAILURE`, `PREBUFFER_TIMEOUT`, `INSTRUMENTATION_INVALID`。

- **SUPPLY_SHORTFALL**：同锁try时requested due `D>0`，实际返回`q<D`。`q=0`为empty、`0<q<D`为partial。缺口`D-q`，事件start为此empty/partial的锁获取后观测，end为：
  - partial立即返回：try完成时刻，时长/等待可为0但事件不丢；
  - empty后blocking成功：即使只返回少量或足够，end为实际block返回时刻；起止差是真实等待，成功返回不洗白；
  - empty后timeout：end为timeout返回，`timeout=true`；timeout不是事件起点；
  - 事件保留`initial_gap/peak_gap/gap_at_end/returned/requested/duration`。
- **CONSUMER_LAG**：
  - wake晚/服务晚，但`G_lo=G_hi=0`（父端已交付够），例如T05；affects_verdict，final NOT_PASS_CONSUMER，不叫生产starvation；
  - consumer缺席造成buffer满及反压、之后G>0且该chunk仍从buffer full：BACKPRESSURE_INDUCED，final NOT_PASS_CONSUMER，不归MLT；
  - read成功但操作跨过时间使`after.X<P_hi`且`G_hi=0`：INFLIGHT_CATCHUP，只作transient观察；后续满读达到X>=P_hi则resolved，可PASS。**若finish时未观察到resolved，增加UNRESOLVED_INFLIGHT_CONSUMER_LAG且NOT_PASS**（T19b补充边界）。
- **PHASE_ONLY**：仅当legacy只记录post-return coarse-tick正deficit、v2同锁全ready且Gdefinite=0时附注为非决定finding；旧legacy dict原样保存，不重算/覆盖。
- **INDETERMINATE**：G bracket歧义；或只有legacy正deficit但raw缺失（LEGACY_AMBIGUOUS_RAW_MISSING）；均不PASS。
- **CORE_FAILURE**：try/block failure/cancel、EARLY_EOF、core非completed、completed却underconsumed。
- **PREBUFFER_TIMEOUT**：play-start前未达effective target且到显式timeout；不计post-play starvation。
- **INSTRUMENTATION_INVALID**：未授权/错名clock、异常/回退/类型、seq丢失乱序、ring overflow、非原子/race/false owner、snapshot/counter/transition/block bracket不一致。

归因只是边界，不越权：

- pipe观察`Q>=gap` → `DELIVERY_SHORTFALL_READER`（可能有字节在pipe但Reader未搬入）
- `Q==0`且worker alive → `UPSTREAM_SUPPLY_SHORTFALL_AT_PARENT_BOUNDARY`（可能是MLT produce/worker写/OS层，未声称MLT内部）
- 其他/缺失 → `INDETERMINATE_ATTRIBUTION...`；consumer-facing SUPPLY finding本身仍保留、final仍FAIL_SUPPLY。

门禁fail-closed优先级：INSTRUMENTATION_INVALID > PREBUFFER_TIMEOUT > CORE_FAILURE > SUPPLY_SHORTFALL > nontransient CONSUMER_LAG > unresolved INDETERMINATE；只有没有任何决定性问题才PASS。SUPPLY_SHORTFALL无最短duration/最小bytes豁免。

## 2. T01–T20确定性结果

所有为内存计数producer、controlled candidate clock、单consumer同锁reader；不是实际MLT结果。每条断言分类、起止/时长、bytes缺口、最终X/Y/status，非仅“无异常”。

|ID|已执行断言/结果|
|---|---|
|T01|play前预缓冲wait不产生deficit；正常满读到expected96k；PASS、findings=[],X=Y=96k,B0|
|T02|data一直ready、legacy只post-return正deficit；v2 PASS，唯一PHASE_ONLY(`affects=False`)，legacy原dict保留，无SUPPLY/INDETERMINATE|
|T03|信用耗尽后empty at19,200due；500µs恢复且成功返回19,200；**FAIL_SUPPLY**，start=empty锁点,end=+500µs,dur500µs,peak19200,returned19200,gap_at_end0；final X=Y=192k|
|T04|producer抖动被已有buffer吸收；advisory `BUFFERED_PRODUCER_JITTER_ABSORBED`；PASS、无supply/consumer finding、X=Y=192k|
|T05|consumer晚20ms但父端buffer已足；NOT_PASS_CONSUMER WAKE_OR_SERVICE_LATE，start=due,end=due+20ms,dur20ms,gap0,returned=requested23,040；无SUPPLY|
|T06|consumer缺席使cap384k满、plan480k>Y384k；NOT_PASS_CONSUMER BACKPRESSURE_INDUCED，G_lo=96k、buffer_before384k、gap0、requested=returned32768；不归MLT|
|T07|empty后300µs仅成功返回4,800/请求19,200；FAIL_SUPPLY，start empty,end+300µs,dur300µs,peak19200,gap_end14400,returned4800,X=Y=100800|
|T08|partial立即返回8,000/请求16,000，B前后8k→0；FAIL_SUPPLY，start=end=try时刻,dur0,peak=gap=8000，无duration豁免|
|T09|ready full19,200不被当shortfall；补完整到96k后PASS、findings[]|
|T10|empty后真实timeout100ms无data；FAIL_SUPPLY，start=empty, end=timeout+100ms,timeout=true,peak=gap_end19200,returned0；timeout不是起点|
|T11|expected cap96k后正常尾；PASS、无supply、X=Y96k、final deficit无事件|
|T12|96k/192k early EOF；FAIL_CORE/EARLY_EOF，start=end=t,dur0；无SUPPLY标签|
|T13|预缓冲50ms/100ms不足；PREBUFFER_TIMEOUT，start t0,end+100ms,dur100ms,buffered48k；无SUPPLY/CONSUMER|
|T14|空buffer前Y96k，try跨16ms bracket使P96k→99,072；INDETERMINATE/G_CLOCK_PHASE_AMBIGUOUS,dur16ms,G_lo0,G_hi3072；不假报SUPPLY/PASS|
|T15a|无clock授权；INSTRUMENTATION_INVALID/CLOCK_UNVALIDATED；findings空、not passed|
|T15b|授权假钟第二事件回退；INSTRUMENTATION_INVALID/CLOCK_BACKWARD，无supply、无粗钟fallback|
|T16|empty但Q=32768足够D19200、worker alive；FAIL_SUPPLY/DELIVERY_SHORTFALL_READER，dur400µs,peak19200,gap_end0|
|T17|empty、Q=0、worker alive；FAIL_SUPPLY/UPSTREAM_SUPPLY_SHORTFALL_AT_PARENT_BOUNDARY，dur400µs,peak19200；不声称MLT内部确因|
|T18a|固定ring容量1，第2个遥测事件溢出；dropped>=1,ring仍只1条，INSTRUMENTATION_INVALID/RING_OVERFLOW，not passed|
|T18b|seq1后直接seq3丢事件；INSTRUMENTATION_INVALID/EVENT_SEQUENCE_GAP_OR_OUT_OF_ORDER，无SUPPLY结论|
|T18c|atomic_same_lock=false/race_possible=true；保留锁前/后bracket和race标志，INSTRUMENTATION_INVALID；不假装同刻|
|T18d|同锁after计数破坏；INSTRUMENTATION_INVALID/SNAPSHOT_TRANSITION_INCONSISTENT，无SUPPLY|
|T19|buffer早已192k足量，read在途跨20ms，after.X19200<P_hi23040且G=0；CONSUMER_LAG/INFLIGHT_CATCHUP,affectsFalse,start→end20ms,gap3840；后续满读追平后PASS|
|T19b|同一transient若finish前没看到追平；保留首个transient并加UNRESOLVED_INFLIGHT_CONSUMER_LAG(affectsTrue)，NOT_PASS_CONSUMER，不PASS|
|T20|legacy正deficit2880但无raw；INDETERMINATE/LEGACY_AMBIGUOUS_RAW_MISSING，legacy dict逐值保留，无supply；不重算旧结果、不通过|
|补充|默认关闭：DISABLED、ring空、不观察；FixedRing容量精确/溢出/保留最末项已验证；真实PCMChunkReader owner/empty/partial/EOF/failure/cancel契约见§1.2|

## 3. 遥测开销短时对照（不是性能验收）

`benchmark_stage_s4_overhead.py`：只用内存计数、受控fake clock；N=50,000 probes/trial×7，D=4bytes，expected200,000；外层用真实高精度时钟计时整个批次；没有MLT/PCM Worker/OS pipe/实时等待/资源采样。变体轮换顺序减少顺序偏差。

|变体|wall ns/probe median（min–max）|thread CPU ns/probe median|
|---|---:|---:|
|memory_only裸内存循环|217.582（211.59–462.77）|312.5（time精度粒度）|
|observer_disabled no-op observe|460.124（367.678–686.664）|625|
|enabled完整DemandProbe+coherent校验+ring+分类|**27,057.922（26,387.804–31,557.576）**|26,875|

- enabled比裸内存多26,840.34ns/probe，wall约**124.36×**；比disabled no-op多26,597.8ns/probe，约**58.81×**；thread CPU enabled比disabled约43×、比memory_only约86×。
- enabled7/7 trials均consumed200k、ring_events50001（start_play+50k probes）、dropped0、PASS；ring capacity65536有界。
- **绝不是零开销，也不是“低开销已达标”。**该prototype每probe约27µs，明显应独立审查/优化后才考虑用于真实门禁；S.4只证明语义与检测能力，不授权性能。
- fake ControlledClock调用本身不是实际`perf_counter_ns`成本；S.3实测真实perf调用约58ns/次（含loop），若4次snapshot读还另加约0.23µs，故真实集成开销可能更高。内存无worker/调度，上表不能外推300秒或生产预算。
- disabled路径若集成层仍提前构造probe/timestamps会有额外成本；默认关闭时集成必须直接跳过构造，不能假称disabled免费但build了数据。

## 4. 未解决边界与下一步独立审查

- 本轮只验证独立层/内存语义；**未接入真实PCM handle、SHA/MLT COMPLETED或300秒**，不能把确定性PASS写成Stage S通过或新门禁已验收。
- 真实production adapter必须由正式consumer线程调用；可用同handle RLock重入做snapshot+try，但本轮未实现/启用它，也未测试真实并发producer更新下bracket频率。非原子替代必须保留race并INVALID。
- 严格G bracket可能产生INDETERMINATE；真实高分辨率下比例未知。必须保留，不用缩短采样/放宽容忍消除。
- 每次probe对ring/dataclass/dict校验开销高；需要优化且不能改变fail-closed语义，优化后重跑矩阵和开销对照。
- consumer transient仅在后续coherent满读追平才解决；未观察到解决则NOT_PASS。G归因Q只表示边界，不冒充MLT内部；无pipe/worker信息时保留INDETERMINATE归因但供应finding仍fail。
- 旧P0 legacy字典仅原样附带，旧证据/结论未重算；T02/T20不能用于改判历史Stage S。

**S.4交付完成，确定性验收27 passed；等待独立审查。未启用新门禁、未进入300秒验收、未接入生产。**
