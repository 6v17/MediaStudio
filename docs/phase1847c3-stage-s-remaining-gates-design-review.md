# Phase 1.8.4-7C-3 / Stage S 剩余验收门 — 只读设计审查

## 0. 结论与边界

**本轮只做设计审查，不实现、不补测、不重跑300秒、不改代码/阈值/生产/旧证据。**

- 基线HEAD `df98ea1e946b5fc5fd9f07161814c069df8ea817`。
- 已接受且不重开：S6.4唯一300秒S2硬数据完整性/供给/容量与清理总体PASS；历史运行provenance已由`df98ea1`外置附注关闭。
- **仍未通过：实时调度验收、资源容量/无泄漏验收、底层生命周期raw字段完备性、Stage S整体、正式播放体验、Stage C。**
- 当前既不应再跑一次300秒，也不应开始播放接入代码。先批准标准，再做最小验证层加固和定向短诊断；只有标准要求时才另批正式长测。

## 1. 已封存的输入与仍缺的东西

### 1.1 S6.4正式300秒S2提供的事实

- 3000/3000 reads full19200B，57,600,000B/SHA exact，hard supply events0、真实consumer waits0。
- t_play Y=96000<expected，Worker alive/streaming，正常96KB prebuffer。
- buffer主稳态cap384000B，tick2981≈t_play+298.100812s交付至expected，尾段平滑排空到0。
- realtime诊断：
  - dispatch late median0.3569ms、p95 0.6002ms、p99 0.8514ms、p99.9 20.4735ms、max39.1417ms；
  - >1/5/10/20ms分别25/17/14/3 ticks；
  - read API wall median0.1082ms、p99 0.2464ms、p99.9 1.2458ms、max2.1641ms；
  - >1ms3 ticks、>5ms0；
  - 3000次均因正dispatch lateness标overdue，但均full、无wait；最大outlier tick1461约39.14ms时buffer384000→364800B。
- 资源观察：575 samples/571 alive、overflow0；Worker CPU约25.272% one-core，RSS sampled peak213.852MiB、OS peak215.582MiB、lastalive184.91MiB；threads max128、handles max29,934。前30s升温后为高位平台/缓慢漂移，尾段回落。
- 生命周期：Worker rc0/final exit0、Consumer completed/rc0、Reader/Coord退出、最终无PCM线程、lease清理、handle closed/observer restored；但raw未直接序列化部分底层bool。
- 证据：raw SHA `07cb05a6…`、5,194,024B、capacity内；provenance外置附注已关闭；运行后full533 passed仅为回归。

### 1.2 不能从这些事实推出的结论

- 有tail outlier但full/无等待，不代表实时调度PASS，也不代表实时体验FAIL；只是没有批准的SLO。
- CPU/RSS/threads/handles有完整曲线，不代表资源容量足够，也不代表无泄漏；29,934 handles峰值尤其不能直接当正常。
- 聚合cleanup verdictTrue，不代表未来raw已独立存齐每个底层清理事实。
- 300秒硬供给证据、533项测试或provenance附注，都不等于Stage S整体/正式播放通过。

## 2. 实时调度验收标准（建议预注册，待批准）

### 2.1 先分清三种不同结论

|层|问题|判定|
|---|---|---|
|硬供给正确性|是否有shortage wait/partial/timeout、丢/错字节？|已有硬门，正常S6.4 PASS|
|调度质量/实时SLO|call_start和服务完成相对原deadline的迟到分布是否可接受？|需预批准实时policy；S6.4仅诊断|
|正式播放体验|实际播放是否有可感知卡顿/延迟、同步/音质/资源争用？|未测、未接入；不能由PCM硬门推出|

- 不得把millisecond `dispatch_late`直接归为供给欠载；只有实际buffer不足导致shortage wait/partial等才进硬供给。
- 不得用最终full/SHA为实时体验背书；有buffer吸收的39ms调度outlier可以不影响供给，却仍可能违反用户体验SLO。
- **S6.4的3000次overdue布尔不应直接做实时PASS/FAIL。** 正常调度都会有不可消除的正向启动延迟；应以连续延迟/分布和预先阈值判，而非阈值0。

### 2.2 建议的最低实测policy框架（v0草案，未批准/不可追溯给S6.4发PASS）

1. **测量前固定policy版本与阈值**，不由当前结果倒推。保留原`DIAGNOSTIC_ONLY`历史结论，不追授。
2. **总体完整**：仅合法normal固定计划运行，hard data/supply/provenance/evidence有效才进入实时评价。
3. **包含全部预定ticks**：全量报告，不剔除首tick/尾tick/outlier，不按buffer有无等待筛选。可另报warm-up/tail分层诊断，但验收用预定主population。
4. **至少报告**：
   - `dispatch_late = max(0, call_start-original_due)`的N/min/p50/p90/p95/p99/p99.9/max；
   - `completion_after_due = max(0, call_return-last_sample_due)`同分布；
   - `read_wall=call_return-call_start`同分布；
   - 超阈计数/比例；最大outlier的tick、buffer、returned、wait事实。
5. **工程catch-up上界（建议纳入最低技术policy）**：
   - 每个tick的dispatch lateness须小于一个tick周期T=100ms；
   - 每个tick的完成相对自身due的迟到须小于T；允许原序连续overdue，但不允许单tick跨过下一调度周期。
   - S6.4算术上全部dispatch<100ms、completion max39.36ms<100ms，说明没有单tick跨周期；这是**诊断基线兼容性**，不是已批准的实时PASS。还要同时看下面体验阈值，不能只凭这条宽松上界说体验好。
6. **体验/尾部分布阈值必须由产品/部署预算明确**，例如`J_dispatch`、`J_tail`、`J_service`，在跑前固定；可含期望的分位数/最大上限与允许违约数。
   - 当前baseline含p99.9≈20.47ms、max39.14ms；若未来选更严格目标（例如max≤20ms或更低的p99.9），当前baseline不满足，需先调查/改进，不得改阈值让它过。
   - 若选较宽目标，必须明确是工程catch-up预算还是用户体验SLO；不能只是因为S6.4过了就选宽。
7. **样本/置信**：3000ticks一次运行对极端尾部估计有限（p99.9只有约3个观察量级）。未来若宣称尾概率/最大延迟保证，应预定多次独立运行或更长样本/置信方法；一次outlier不能外推总体，也不能删除。无需自动再跑300；短时重复调度挑战可先设计。
8. **结果语义**：
   - 满足已批准policy → `REALTIME_SLO_PASS`（仅该policy范围）；
   - 不满足 → `REALTIME_SLO_FAIL`或未达目标；如果同时有真实供给shortage才另记硬供给失败；
   - 无policy/样本不足/来源无效 → `DIAGNOSTIC_ONLY`/`INCONCLUSIVE`，不PASS。
9. **不使用旧S6动态WAKE统计/阈值**；新policy只用于修正后的固定计划。S6.4数据可作为基线/阈值可行性输入，不可事后重打分。

**实时门建议状态：设计草案已给出，验收标准未批准，仍为DIAGNOSTIC_ONLY。**

## 3. 资源验收指标与“无泄漏”标准

### 3.1 目前只能观察，不能判PASS

S6.4资源数据说明启动后约30s升温，随后高平台/缓慢漂移，RSS约209–214MiB、threads约117–125、handles高位并接近结束达到29,934，清理前才回落。没有预先声明的容量预算、稳态斜率界限或对照，不能贴正常/泄漏标签。

尤其**handles峰值29,934应优先查清**：

- 峰值在约t+293.8s，不是只在启动处；不能仅凭清理后下降认定正常。
- 可能是正常长生命周期的资源池/缓存/临时内核对象，也可能是增长或释放延迟；当前证据没有对象类型/owner，不能猜。
- 下一步值得做的是**短时、只读、分类型的handle诊断**（按句柄类型/进程内对象/阶段变化），不是马上再跑300或改生产限额。

### 3.2 建议预注册指标

|类别|指标|备注|
|---|---|---|
|内存容量|Worker sampled RSS max、OS PeakWorkingSet；稳态window的max/median/slope；清理后释放|点采样可能漏瞬时峰；OS peak补足但非全曲线|
|泄漏趋势|预热后窗口到窗口的RSS/私有字节斜率、增长拐点、repeat-run基线|必须排除warm-up并在运行前定义window；单次平台不证明无泄漏|
|线程容量|Worker OS threads max/稳态/尾部/清理后|可能漏<0.5s瞬态；峰值需看是否随运行持续上升|
|Handle容量|总handles max/稳态趋势 + 按类型/owner分类计数、未被释放对象年龄|先诊断增长来自何种类别；只看总数不够|
|CPU/工作量|Worker累计CPU/observed wall、one-core百分比、每MB输出CPU、Host CPU单列|Host含脚本/observer/evidence成本；不能混Worker资源|
|稳定性|异常退出/OOM/资源分配失败、采样缺失率、最终worker exit0/cleanup|异常退出已是hard lifecycle；资源数值本身尚无阈值|
|采样质量|实际间隔分布、缺失samples、overflow、最后一个alive样本、OS peak lastalive|0.5s是否足够须按目标决定；不插值造样本|

### 3.3 建议的判据层次（阈值需由部署预算批准）

1. **资源操作硬门**：Worker异常退出/OOM/资源分配失败/清理失败等仍属硬失败；不因平均RSS低而忽略。
2. **容量envelope**：运行前按目标部署（内存/线程/handle限额、并发、同机应用）给出预算，例如峰值Worker RSS上限、threads/handles上限、CPU可用比例。S6.4的213.852MiB/128/29,934和25.272%只是baseline，不能自动当阈值。无批准envelope→资源容量`INDETERMINATE/OBSERVED`，不是PASS。
3. **泄漏趋势**：预先声明warm-up排除规则，运行后稳态允许的增长最大斜率/总增量，并可要求重复run；在确认对象类型与生命周期后，才决定是否有泄漏。单次300s的末端下降不能反证峰值前无累积。
4. **归因**：若需判断验证层开销/生产Worker泄漏，使用单独baseline/control与独立Host CPU/RSS；当前Host包含脚本/observer/3000行证据，不作纯验证开销结论。
5. **报告**：无论结果，保留全部samples/峰值与采样限制，不删除高值；阈值不能按S6.4结果回调。

**资源门建议状态：指标框架已明确，容量预算/泄漏标准未批准，仍RESOURCE_OBSERVED。**

## 4. 生命周期raw证据要求

### 4.1 现状

S6.4 raw有强旁证和聚合`hard_lifecycle_ok=True`，但`pipe_closed`、`worker_exited`、`reader_exited`、`cleanup_error`未直接序列化在core摘要中。没有失败迹象不等于未来审查人能仅从raw重算全部子门。

### 4.2 未来新raw直接保存的最低字段

**每项直接存原始bool/值/错误摘要，不只存聚合true。**

|对象|新raw直接字段（至少）|
|---|---|
|Worker|`worker_exited`、`worker_returncode`、`worker_cleanup_verified`、清理error；必要时exit时间/最终采样exit_code|
|Reader|`reader_exited`、`reader_alive_after_close`、thread identity/name|
|Coordinator|`coord_exited`/`coord_alive_after_close`、thread identity/name|
|Pipe|`pipe_closed`、close error（None/可序列化错误类型）|
|Consumer|state/outcome completed、`consumer_run_rc`、`consumer_stop_called`、bytes/discarded|
|Lease|`lease_cleanup_ok`、`lease_exists_final`、验证/清理method的结果|
|Handle/Observer|`closed`、`observer_restored`、observer wait overflow|
|线程/最后采样|关闭后的PCM线程残留列表、最终alive/exit_code/lease状态|
|清理整体|所有子门均已知且true后才有`cleanup_ok`；`cleanup_error=null`或结构化错误，不以缺字段当True|

### 4.3 判定规则

- 类型严格：bool必须`type is bool`、字符串/错误/rc按协议严格校验；字段缺失/未知/null（若应为bool）→`INVALID_EVIDENCE`或hard lifecycle unresolved，不得默认为通过。
- 清理步骤继续在成功/失败路径都尝试；失败时也要保存已完成/未完成的原始事实与错误，不因异常跳过raw。
- 保留聚合verdict便于索引，但原始字段是审查依据；timeouts/异常文本避免巨大traceback重复，可限定tail但保留error type/message。
- 这是未来**验证脚本/证据schema小修**，不要求改生产PCM行为；也不能追溯补写S6.4 raw。

## 5. 哪些值得补测、哪些先实现、哪些不做

|工作|类型|建议时机|是否需要重跑300|
|---|---|---|---|
|新raw嵌入actual HEAD/dirty/script-helper hash、来源异常fail-closed|验证层实现|下一最小实现批次，先设计/测试|否，不为旧元数据重跑|
|新raw直接保存§4生命周期字段|验证层证据schema实现+确定性类型测试|与provenance同批小修|否；旧证据保留|
|查清handles峰值29,934|只读instrumentation/短诊断|资源标准批准前优先；先看类型/owner/阶段趋势|不需要立刻重跑300|
|实时SLO/阈值、尾概率统计/重复run设计|标准/设计审批|先于任何新实时测量|当前不自动重跑300|
|资源容量envelope与泄漏判据、稳态窗口/对照|标准/部署预算审批|先定标准，再决定短/长/重复测|不先跑300|
|证实无泄漏/尾延迟保证可能需要重复/更长/受控负载实验|未来验证|仅在指标/阈值批准且定向诊断表明有必要|单独批准，不自动|
|播放接入/Stage C/正式播放体验|不在本轮|尚未到；旧WAV保持正式路径|不|

**顺序建议：先批准实时/资源policy → 验证层provenance/生命周期字段小修和确定性测试 → 只读handle类型/增长定向诊断及必要短时调度观测 → 用新证据重审剩余门；不得直接以“再跑300”代替标准。**

## 6. 下一阶段准入门汇总

|门|状态|关闭条件|
|---|---|---|
|S6.4硬数据/供给/容量|PASS，provenance已关闭|保持，不重开|
|实时调度|DIAGNOSTIC_ONLY|批准SLO与阈值，按预注册population/统计验收；当前数据仅基线|
|资源容量/泄漏|RESOURCE_OBSERVED|批准envelope/趋势标准，查清handles增长，按需重复/对照；不称无泄漏|
|底层生命周期raw字段|待完善|未来raw逐字段严格类型与fail-closed|
|Stage S整体|未通过|上述剩余门及必要场景/平台/重复覆盖 + 独立审查|
|Stage C/正式播放|未启动|单独设计、接入/回滚/体验验收；不能自动进入|

**本报告只确定需要哪些标准和证据，不批准阈值、不实现新仪器、不改变历史结论，也不启动Stage C。**
