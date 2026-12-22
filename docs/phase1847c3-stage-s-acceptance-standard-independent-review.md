# Phase 1.8.4-7C-3 / Stage S Acceptance Standard v1 — 独立反向审查

## 0. 审查结论

**结论：CONDITIONAL — 不批准把RT-v1/RS-v1按当前文字当成完整可生效验收标准；原则可保留，需修订为v1.1再批准。不是BLOCKED：方向、分层和禁止混判都正确，无硬证据被推翻。**

- 审查对象：`e418b303b03df8259db291aa15829c54ebc64bdf` 中新增的验收标准v1草案；基线设计`c7a8185`。
- 只读评审：只新增本报告；未改草案/代码/raw/旧证据，未跑测试/MLT/300秒，未进入Stage C/正式播放。
- 不改变当前验收表：S6.4硬数据/供给/容量PASS、历史provenance关闭；RT/资源/Stage S整体仍未通过。

### 0.1 总体判断

|部分|反向审查判断|
|---|---|
|硬供给、工程调度、UX体验三分|**保留**，边界正确且必须继续 |
|RT-v1的100ms per-tick约束|作为**catch-up准入上限**有意义，但不能单独支撑“工程调度安全/实时验收PASS”的名称和强结论|
|RT-v1当前判定完整性|**不足**：缺最小样本/运行配置、聚合规则，阈值`T`表述可随run自引用，completion参照在非对齐计划下不等价“未跨下一tick”|
|UX-SLO独立|**保留**；v1未擅定数值或追授正确|
|RS-v1方向/指标框架|**部分可接受**，Handles先诊断正确|
|RS-v1作为“正式资源验收标准”|**尚未闭环**：没有批准envelope/leak protocol数值与最小观察能力；0.5s点采样/CPU均值不能证明其可能被写成PASS的绝对容量/无泄漏结论|
|生命周期/来源硬前置|**保留**，需未来实现，不能用聚合bool替代|

## 1. RT-v1：可保留的强项

1. 明确硬供给独立于实时调度；不把39ms迟到叫欠载。
2. 全部预定ticks纳入、不删除outlier/不retry-to-green，报告完整分布/最大outlier上下文，方向正确。
3. `<100ms`只作为工程catch-up条件，不当UX体验SLO；UX-SLO待真实播放路径与产品目标，正确。
4. 历史S6.4不追授PASS；固定计划/预注册/证据无效处理的方向正确。
5. 不使用旧S6动态WAKE统计，方向正确。

## 2. RT-v1判定漏洞/歧义（按严重度）

### R1 — 通过轨迹可几乎处处贴着边界，没有“安全余量”

构造合法轨迹（单位ms，T=100，原plan对齐）：

```text
for every tick k:
  original_due_k = 100*k
  call_start_k    = original_due_k + 99.0
  call_return_k   = original_due_k + 99.5
  returned        = requested = 19200, full
```

此轨迹每tick都满足当前RT-v1：

```text
dispatch_late = 99.0 < 100
completion_after_due = 99.5 < 100
```

于是按当前文字可`RT_ENGINEERING_PASS`，但每次只比下一周期早0.5ms，任何微小额外延迟就跨线；全部ticks都接近周期边界，不能说有稳健余量或实时调度质量好。**这不是说该轨迹供给失败**（hard supply另判）；它说明`<T`是准入边界，不是“工程安全”保证。

建议：

- 将当前判定名缩窄为`RT_CATCHUP_ADMISSION_PASS`／“未观测到跨下一预算周期”，不要称工程安全/实时全面PASS。
- 若声称工程安全需要余量，须预先定义guardband或更紧的工程尾部分布目标（不能根据S6.4调）；同时明确它仍不是UX-SLO。

### R2 — 分布仅报告、判定只看max，所有tick可同时接近阈值

当前通过条件只检查两个最大值<100。任何数量的迟到（甚至3000/3000都99ms）只要不越界即可PASS。p99.9、频次、持续phase shift不参与通过/失败。把它称“调度验收标准”容易误解为实时质量已达标。

- 保留完整分布报告是好的，但不能只写报告不看。
- 若policy只打算管catch-up上限，就按R1改名/说明通过只表示该弱性质；若要对频繁迟到或持续相位偏移负责，须加预批准尾部/频率/相位指标，不能等看结果再选。

### R3 — `T=该次原tick周期`存在自引用放水口

草案§2.1说“T为该次固定计划的原tick周期（批准的正常计划100ms）”，§2.4判定按该T。若不锁定批准profile，未来把计划tick改成例如500ms，T也随之变500ms，约束自动放宽，无需重新批policy；这违反“不能从run/config倒推阈值”。

建议：

- v1.1直接把`T=100ms`写死为已批准**正常媒体速率工程profile**的常量；或在批准注册表里定义`profile_id -> T`，run只能引用已批准profile ID。
- 改tick/profile必须新policy版本+独立审批，不能仅改run参数就变阈值。
- 固定计划仍用原`tick_ns=100ms`，不改buffer/scheduler。

### R4 — `completion_after_due`用`last_sample_due`，对非对齐计划不一定“未过下一tick”

当前代码在正常对齐计划下`last_sample_due==tick_due`，因此“completion<due+T”意味着在该tick下一due前完成。但草案通用定义用`last_sample_due_ns`；对非对齐计划，last_sample_due可能晚于原tick deadline。

反例：设原tick due=0、T=100、last_sample_due=50（仅示意对齐不同），call_start=99、readwall=41、call_return=140：

```text
dispatch_late = 99 < 100                         # dispatch约束通过
completion_after_last_sample_due = 140-50 = 90 <100  # 当前文字可过
但 call_return=140 > 下一tick原due100             # 已跨下一调度周期
```

因此“completion< last_sample_due+T ⇒没有跨下一tick”的一般声称不成立。

建议：

- 对“下一周期”工程约束明确以`original_tick_due+T`为界限，或明文限定RT-v1只用于正常对齐的批准profile（last_sample_due==tick_due）并在证据中验证对齐；非对齐plan→NOT_EVALUATED，不能沿用该结论。
- 保留last_sample_due延迟作为另一诊断指标，但不混同tick周期安全。

### R5 — 只有“全部<阈值”没有最小运行配置/样本要求

当前文字未规定至少多少ticks、多久、几次独立运行、哪些硬件/负载/电源状态才可授PASS。若只跑很短一段/一次容易窗口，只要都<100ms就可按文字PASS；前置“场景在运行前锁定”不等于有最低准入内容。

- 建议批准一个注册run profile：正常媒体速率、S1/S2范围、时长/ticks、平台/时钟、环境/负载、重复次数/是否全部必须通过。
- 预检/短preflight明确永不`RT_ENGINEERING_PASS`；只有正式注册run可。
- 多次预注册runs聚合应规定：全部run须满足、不能best-of；失败run保留。不能一次绿覆盖先前失败。
- 对尾概率/泛化的声称另需统计设计；单次max observed不是对任意环境的最大保证。

### R6 — 时钟/边界/最后tick/启动延迟需明确

- `RT-v1`应明确使用同一次运行同一单调时钟（如`perf_counter_ns`），timestamp不可逆/缺失/负lateness→INVALID；不能混墙上时钟调整。
- `call_start`是adapter调用前的采样边界；证据应保持当前保守定义，不能换成调用内部较晚时刻。必须维持`call_return>=call_start`、原始due/last_sample_due不可变。
- 最后一个tick没有真实下一tick；若应用“next cycle”需明确把它对`original_due+T`的虚拟下一周期同样检查，或明确将它排除并解释；不能默默漏掉最后一个最晚可能迟到的样本。
- `t_play`之前正常prebuffer等待不计入dispatch lateness。RT-v1只覆盖t_play后的固定tick调度；若要管启动/prebuffer延迟/播放准备时间，另立指标，不能借3个“PASS”暗示启动体验已验。
- 精确边界`=T`当前归FAIL是正确的；保留，不因舍入/单位转换变通过。报告派生ms不要反过来代替ns原始判定。

### R7 — 两个max约束的独立性有限

对齐计划且clock/served边界正常时，如果`call_return < due+T`，且`call_start<=call_return`，则dispatch lateness必<T；dispatch单独门槛不增加独立安全证明，真正的额外信息是readwall/采样边界。这不使policy错，但v1.1应说明各约束分别限制什么，别让读者以为“双门双重保障”。

### R8 — 用词必须缩小

当前`RT_ENGINEERING_PASS`仍可能被下游报告简化成“实时通过”。建议批准文本明确：

```text
RT-v1通过 = 对已注册窗口的全部采样tick，观测到的开始/完成迟到均<批准profile的catch-up上界。
它不证明：未来tick、未观测环境、CPU可调度性上界、UX无卡顿、正式播放通过。
```

UX-SLO边界和S6.4不追授是正确强项，v1.1必须保留。

## 3. RS-v1：可保留项与判定漏洞

### 3.1 可保留

- 区分operational safety、capacity envelope、leak；不将RSS/threads/handles当无泄漏证明。
- Handles峰值先分类型/owner/年龄/增长阶段诊断再批限额，RSS/CPU/host/worker分开、原始samples不删，方向正确。
- 不按S6.4数据反推阈值/预算，正确。

### 3.2 当前RS-v1不是已完整可判定的资源验收标准

文档诚实说无数值是优点，但既然标题是“验收标准”，必须明确当前只是**测量/决策框架**，未完成以下数值/协议前，任何capacity/leak结论只能`NOT_EVALUATED`，不得批准为正式PASS标准：

1. capacity envelope具体数值及对应部署预算/硬件/负载；
2. leak协议warm-up/稳态window/斜率/增量/重复次数；
3. 采样能力是否足以支撑其PASS声明。

### 3.3 容量PASS可能被点采样假阴性误导

- 0.5s threads/handles是点采样，短于间隔的尖峰可完全漏掉；观测max只是**已采到样本的下界**，不是真实峰值。不能用“sampled max≤cap”证明从未超cap。
- OS PeakWorkingSet可部分包含间隔内RSS高水位，但不是threads/handle峰值遥测；且Worker若在sampler最后读取前退出，peak字段可能未知，不能当0/正常。
- 因此capacity verdict须注明“仅基于可用采样遥测”或要求更高精度/内核历史计数等；没有足够采样保证时，容量应`PARTIAL/UNKNOWN`，不应绝对PASS。

### 3.4 CPU/RSS/内存指标口径不够支撑预算

- CPU cumulative平均one-core可能掩盖短时100%峰值/超卖；若用作容量预算，需预批准区间CPU峰值/分位数或user+kernel CPU、Host争用/优先级背景，不能只平均。
- RSS/WorkingSet不是全部提交内存；Windows部署限制可能看private bytes/commit。容量预算应指定并同时报告至少WorkingSet/RSS与private/commit（或明确为何不需要），避免“RSS未超”掩盖commit压力。
- Host RSS包含脚本/observer/证据已说明，正确；不可用其峰值做Worker预算，也不能完全忽略总机资源。

### 3.5 Leak/PASS措辞需限时限条件

即使预批准斜率+重复，有限测试也只能支持“在已观测负载/窗口内无超阈值增长”，不能数学证明永远无泄漏/任意负载。

- Handles诊断的退出条件应写出：每类对象是什么、谁持有、存活年龄、随工作量/时间是否持续增长、是否受上限管理、何时释放；仅仅分类表或清理后下降不自动正常。
- 对operational safety的OOM识别应定义可观察判据（异常退出/OOM事件/分配错误等）；不能把未知退出原因默认为资源正常。

## 4. 生命周期/Provenance前置的反向检查

- 方向正确：未来新raw嵌入actual HEAD/dirty/script-helper hash、缺字段/类型错→INVALID；直接序列化`pipe_closed`,`worker_exited`,`reader_exited`,`cleanup_error`，不以聚合true替代。
- 需补充语义：`pipe_closed`应指哪几个pipe/ends已闭；`cleanup_error`为null还是错误对象/消息必须固定类型；missing/null/字段存在但类型错都区分并fail-closed；`worker_exited`与returncode一致性检查。
- 这些要求未实现前，新正式运行不能按v1宣称complete evidence；S6.4历史硬门和provenance附注不被推翻，也不能改旧raw补字段。

## 5. 建议的v1.1最小修订清单

### RT

1. 将当前判定重命名为catch-up准入上限，不称工程安全/实时质量全面PASS。
2. 固定`T=100ms`或批准profile-ID映射，禁止按run参数自动改阈值。
3. 明确completion对“下一tick”的参照：只允许对齐plan或改用`original_tick_due+T`；非对齐不评价。
4. 增加最低正式run配置/样本数/重复规则、全部必须满足、preflight不授PASS。
5. 明确唯一单调时钟、call_start/call_return边界、最后tick虚拟下一due、prebuffer不计入。
6. 若希望标准还能表达“频繁迟到/无余量”不可接受，预批准更紧的工程尾部分布/guardband；否则就诚实只做弱catch-up上限。UX-SLO仍单独，不从这些阈值代换。

### RS

1. 把v1定位为测量/决策框架；数值envelope/泄漏协议未批准前不可作为完整资源验收标准。
2. capacity verdict明确受采样能力限制，不把点采样max当绝对峰值；缺失peak/未知不得PASS。
3. 补充commit/private内存与CPU峰值口径；Handles诊断完成并形成可审计报告后再定限额。
4. Leak结论限定窗口/负载，重复协议未满足就NOT_EVALUATED，不是无泄漏。

### 后续顺序

先完成本反向审查后的v1.1修订与独立批准；仍不写代码/不跑新测/不写播放接入。批准后再做验证层provenance/生命周期字段小修与只读handle定向诊断。**本轮不建议启动RT/RS验收或重跑300秒。**

## 6. 最终判定摘要

|项目|结论|
|---|---|
|RT-v1分层/UX边界/S6.4不追授|可保留|
|RT-v1当前100ms per-tick作为弱准入上限|概念成立但有边界条件；名称/判定范围需缩窄|
|RT-v1当前文字可直接作为正式实时验收标准|**不批准，需v1.1修订**|
|RS-v1指标/Handles先诊断方向|可保留|
|RS-v1作为已完成资源验收标准|**尚不完整，只能先作为框架**|
|历史S6.4硬门/provenance|不变|
|Stage S整体/Stage C/正式播放|仍未通过/未启动|

**独立反向审查结论：CONDITIONAL REVISE — 先修RT-v1判定与措辞、RS-v1补数值/采样边界，再独立批准；不因方向正确就放行成正式验收标准。**
