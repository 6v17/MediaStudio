# Phase 1.8.4-7C-3 / Stage S.6.3 + S.6.3.1 — 新300秒S2正常速率验收：只读设计审查

## 0. 审查结论

**本轮只读设计，不实现新脚本、不改代码、不运行MLT/测试/300秒。**

- 原S.6.3设计基准HEAD `89c1d87ebf57c29063f910f5885d8214ca59cc3a`；S.6.3.1仅在本报告补充固定计划overdue执行语义，基准HEAD `69cce6b84c896c596d0c6521eca1ee5b337a067f`，仍只改设计报告/README，不实现、不运行。
- G1/G1.1.1、G2、G2.1、G2.2的通过范围保持原样；旧Stage S/S6失败结论保留，**Stage S整体尚未验收**。
- 建议：按本设计经独立复审后，只运行**一次新的真实300秒S2正常媒体速率验收**；不自动从G2.2通过跨入运行。
- 新验收必须使用G1修正后的固定计划：**不可变100ms tick、每tick固定19200B、C_k=Σ计划B、deadline不随实际X/Y/R/buffer/wake移动**；不得复用旧S6动态deadline/request增长/S6 WAKE统计口径。
- 结论分三类：**硬失败（完整性/供给/lifecycle/证据）**、**实时诊断（无批准预算→不判PASS/FAIL）**、**资源观察（无阈值→只报告趋势，不称无泄漏）**。
- 不接正式播放链路，不改任何生产参数。

## 1. 为什么新300只验证长时窗口

已有证据表明短时真实链路正确，但不能外推300秒：

- G2.2正常30秒S1/S2：600/600 reads full、0 partial/timeout/wait、每epoch281次refill，t_play时Y=96k而expected5.76MB，约t_play+28.1s交付完毕；Worker RSS/线程/handles启动后平台，未见贯穿增长迹象。
- 但G2.2只有30秒/每kind一epoch；旧S6 300秒暴露过host RSS约+10.5MiB、worker CPU约22%、3000条旧WAKE等，原因/语义均未完全归因。
- 旧S6的deadline随wake后移、request被扩大，不能作为新固定计划的统计基线。其原raw/原NOT_PASS_CONSUMER保留，不重写。

因此新300只回答：**在固定正常媒体速率下，长时间内是否仍无实际供给硬事件/数据损坏，以及资源趋势如何**。不重复加压力mode、加统计功能或加阈值。

## 2. 新300秒S2预注册方案（待审，不执行）

### 2.1 媒体与配置

- 建议复用既有真实bench300 S2项目与独立canonical PCM参考，保持300s真实图难度并与旧Stage S/S6可比：
  - 9000帧/30fps/300s、expected **57,600,000B**
  - 独立PCM Oracle SHA-256 `32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10`
  - 旧证据只读引用；新运行产生新的独立raw，不覆盖Stage S/S6。
- 正常实际预缓冲target96000；等待真实`buffered_bytes>=target`并记录实际值/等待；不绕过/不伪造。
- `PCMStreamConfig(max_buffer_bytes=384000, read_chunk_bytes=32768)`、正常priority/scheduler不变。
- 真实`AudioExportSession.start_pcm_stream`、真实`PCMStreamHandle`/`PCMChunkReader`、`BlockingProductionReaderAdapter`实际返回bytes；`time.perf_counter_ns`同一候选事件clock。
- 仅S2，一只fresh Handle/一个Worker PID；新的输出路径/新schema，不覆盖旧S6。

### 2.2 固定正常速率计划

- G1 `build_fixed_plan(t_play,57_600_000,tick_ns=100ms,bps=192000)`：
  - **3000个逻辑分配**
  - 每个`B_k=19200`
  - `C_k=19200,38400,...,57600000`
  - `tick_due_ns = t_play + k*100ms`
  - `last_sample_due_ns = t_play + ceil(C_k*1e9/192000)`；此正常对齐计划下同为t_play+k*100ms
- **每个逻辑分配最多一次读取，requested始终固定19200B；3000个分配始终保留原始顺序、原C_k和原deadline。多个过期时按原顺序逐个执行、允许连续调用，但不扩request、不合并、不跳过、不重算deadline。完整语义见§2.5。**
- 不用G2.1的压力mode、不人为超需求、不额外制造Condition.wait。
- 若发生partial/timeout等硬事件，不修改后续计划补救；继续原计划以保留完整窗口证据，同时标记硬失败。**Catch-up只是执行调度行为，不是新计划/recovery mode；catch-up成功不能抹掉之前的硬事件。**计划后**不把额外recovery tail计入正常验收读/C达成或任何缺失分配**；若为清理/诊断另列，不能洗掉先前硬事件。
- t_play时须记录：delivered Y<expected、worker alive、state streaming等，确认不是短文件提前全生成；若已Y==expected则该run不满足持续重叠前提→硬验收不通过/无效，不能事后改方案。

### 2.3 读取/证据字段

每tick保留：

- 计划：tick_index、nominal B_k、C_k、original_tick_due、last_sample_due（不可变）
- 实际：requested/returned R、X before/after、Y before/after、buffer before/after、state
- 时间/调度：call_start/call_return、dispatch_late、**overdue/catch_up_execution标志与执行序号**、read_wall、request_return_after_due；真实wait entered/returned、thread/reader/condition identity、role、state、buffer/cap/request/timeout、wall、归因category/reason/upstream_wait_ns
- 结果：try_kind/block_kind、supply_classification；timing partition有效性
- 计划identity before/after、core结果/cleanup、observer restored

读取证据不筛选成功样本；任何partial/timeout/wait/earlyEOF/provider failure全部保留。

### 2.4 Wait规则继承

- 运行期observer只记录真实consumer线程的Condition.wait入口，受控role快照；不用thread!=consumer/buffer满猜producer。
- 若streaming且buffer不足的真实wait发生：入口metadata可确认wait原因，是**供给硬事件**（例如`SUPPLY_BLOCKING_WAIT_FULL`/partial/timeout）；仍保留完整`condition_wait_wall_ns`诊断。
- 无内层core/reacquire边界：纯`upstream_wait_ns=null`、`WAIT_ATTRIBUTION_INDETERMINATE/WAIT_WALL_NOT_SEPARABLE`；不得用wall或残差猜纯时长，也不得因wall无法分离就把真实供给等待降为advisory。
- 这些真实等待只记供给硬事件与资源/实时诊断，不套旧S6 `WAKE_OR_SERVICE_LATE` 标签。

### 2.5 Overdue / catch-up 执行语义（S.6.3.1补充）

#### 2.5.1 不可变对象和唯一绑定

- 计划是3000个不可变逻辑分配A_1…A_3000，原始顺序即`tick_index=1..3000`；每个分配永久绑定原`B_k=19200`、原`C_k=19200*k`、原`tick_due_ns=D_k=t_play+k*100ms`、原`last_sample_due_ns=t_play+ceil(C_k*1e9/192000)`。
- **每个逻辑分配最多对应一次读取尝试**；该次`requested_bytes`始终是**19200B**、`scheduled_due_ns`始终是原`D_k`、归属/序列=`tick_index k`。不能用返回/实际X/Y/buffer/wake/service时间更新计划对象。
- 返回bytes只归给该次tick k，不能把一次读取或一个R值拆给多个tick、也不能把多个tick的B合并给一个读取。全窗口正常验收读行必须恰好3000条，一tick一行。

#### 2.5.2 到期与逐个overdue执行规则

维护`next_index=1`，只允许执行当前最早的未执行分配：

```text
while next_index <= 3000:
    alloc = plan[next_index-1]          # 原顺序；不能跳到后面的tick
    now = clock()
    if now < alloc.tick_due_ns:
        sleep until alloc.tick_due_ns   # 可正常等待下一个tick
    call_start = clock()               # 实际dispatch边界
    overdue = call_start > alloc.tick_due_ns
    dispatch_late = max(0, call_start - alloc.tick_due_ns)
    # 一次读取，且只读取本分配固定量；deadline仍原值
    result = adapter.read_chunk(seq=alloc.tick_index,
                                scheduled_due_ns=alloc.tick_due_ns,
                                requested_bytes=19200, timeout=...)
    call_return = clock()
    append_one_row_for_this_allocation(...)  # 原D_k/C_k/19200/实际返回/overdue等
    next_index += 1
    # 若now已过后续tick的due，下一轮立即处理下一最早未执行分配；
    # 允许不sleep的连续调用，但仍每个分配独立一次读取，不合并。
```

- **多个tick已过期时**：按`tick_index`从小到大逐个执行最早未执行者；不得跳过该分配去读后面的tick，不得把多个过期分配合成一次读取，不得把request提升到19200*k或剩余全部/任意更大值。
- **连续调用允许**：处理完一个overdue分配后，若下一个分配也已过期，可立即/连续调用下一次读取，期间无需人为sleep等到一个假的“新deadline”；但每次调用的request仍只是该分配的19200B，原due仍各自原值。连续执行只影响实际调度时刻，不改变计划。
- 一个分配正常到期按时执行时`dispatch_late=0/overdue=False`；执行晚了`dispatch_late>0/overdue=True`。若call_start恰等于D_k则未过期（`overdue=False`）。
- `overdue/catch_up_execution`是**该次执行调度标志**：指该分配在自己的原deadline之后才开始读取；读取开始时不晚但完成晚是服务完成迟到，不是overdue执行。标志由`call_start`与原`D_k`确定，不由实际消费X、返回R、buffer或是否补足先前tick决定。
- `catch_up_execution`不产生新逻辑分配/新due/新C；不能把catch-up写成一种新请求计划或额外recovery mode。

#### 2.5.3 每次分配独立记录

每个A_k的一行必须至少包含：

|字段|语义|
|---|---|
|`tick_index` / `execution_index`|原逻辑序号k/实际执行顺序；要求两者均为1..3000且与主读数组顺序一致|
|`original_tick_due_ns`|原不可变D_k|
|`call_start_ns`|本次实际dispatch时刻，紧邻调用adapter前采样|
|`dispatch_late_ns`|`max(0,call_start_ns - original_tick_due_ns)`|
|`overdue` / `catch_up_execution`|严格`call_start_ns > original_tick_due_ns`；是调度事实，不是供给分类|
|`nominal_bytes=B_k`、`C_k`、`last_sample_due_ns`|原计划不可变值|
|`requested_bytes`|**恒19200**（不得由dispatch_late/planned差额扩大）|
|`returned_bytes=R_k`|该次实际返回；`0..requested`/timeout等原样保留，不把缺口加进下一次request|
|`call_return_ns`、`read_wall_ns`|该次实际完成边界/时长|
|`wait_events`及归因字段|如该次内部有真实Condition.wait，仍按§2.4记录并保留其硬供给事件/wall/null规则；不能因overdue/catch-up改叫recovery或清除|

可另记录`overdue_at_wake_count`等诊断，但不能替代逐分配原due/实际dispatch/late/returned/overdue标志；不得只输出合计数而丢逐分配行。

#### 2.5.4 具体示例：多个过期、逐次19200、硬事件不被洗掉

假设`t_play=0`，消费者/线程在720ms才恢复，A_5/A_6/A_7原due分别500/600/700ms，A_8 due800ms：

```text
call_start≈720ms:
  A5 requested19200, scheduled_due原500ms, dispatch_late≈220ms, overdue=True, returned=R5
  A6 requested19200, scheduled_due原600ms, dispatch_late≈120ms, overdue=True, returned=R6
  A7 requested19200, scheduled_due原700ms, dispatch_late≈20ms,  overdue=True, returned=R7
  (A5/A6/A7同一唤醒后连续逐个执行；不合并成request57600，不跳过A5/A6)
```

- 三行各保留原C_5=96000/C_6=115200/C_7=134400、原due、实际call_start、dispatch_late、实际returned、overdue=True；不是一行“batch catch-up 57600B”。
- 若A5返回partial9600B：这是A5的供给硬事件并latch；A6下一次仍只request19200B（不是28800B），也不得重试A5把第二次读取冒充A5或A6。即使A6/A7后full、最终SHA正确，A5硬事件仍使供给硬门失败。
- 若A5 full但内部真实consumer shortage wait：A5仍是供给硬事件；A6/A7后续成功不能清除它，wall仍诊断、纯时长仍null。
- 若A5只是overdue执行但立即full、无真实wait/partial等：overdue/dispatch_late>0只属实时诊断，不自动是供给失败；记录原样，不加容差把它清零。
- 若执行A6前忘记A5→A5缺失/A6提前out-of-order；或A5一次返回38400记给多tick→请求/归属违规；均证据无效/硬失败。

#### 2.5.5 不变量违反和catch-up边界

|情况|判定|
|---|---|
|3000个分配有任一未执行、行缺失、重复tick、重复执行/重试同一k、乱序执行记录、额外tick冒充正常读|`INVALID_EVIDENCE`/正常验收硬失败，不输出C达成PASS|
|requested!=19200、一个请求含多tick量、返回被分割归属多个tick、跳过最早overdue去读后面|证据无效/硬失败；不是“catch-up成功”|
|`scheduled_due/original_tick_due/C_k`被实际wake/X/R改写、重算或清零late|计划身份改变→INVALID_EVIDENCE/硬失败；不得重解释为固定计划|
|catch-up连续成功/后续full/最终SHA正确|不能清除此前或期间任一供给硬事件；硬事件按分配/时刻latch|
|正常计划3000完成后另做额外recovery tail|只能独立诊断/清理，不是这3000个正常验收分配，不计入正常读行/C达成/供给清零；不得把recovery字节填进缺失/partial/k的验收行|
|overdue执行本身|仅调度事实/实时诊断；只有实际partial/timeout/shortage wait等供给证据才触发供给硬门|

**结论：3000分配原序、原C/deadline、每分配至多一次固定19200B读取；多个overdue允许按原序连续逐个执行但不合并/不扩量/不跳过/不重算；逐分配记录原due、call_start、dispatch_late、returned、overdue。catch-up不影响计划身份、不计额外recovery为正常验收、不洗硬事件。**

## 3. 三分结论：硬失败 vs 实时诊断 vs 资源观察

### 3.1 硬失败（任何一项不能被后续补齐/完整SHA洗掉）

|类别|硬失败条件|
|---|---|
|证据/时钟/调度|instrumentation/Probe结构或lock身份错误、timestamps缺失/逆序、plan identity被改、请求非固定nominal、3000分配缺失/重复/乱序/跳过/重复执行、一次请求合并多tick、overdue标志或原due被改写、额外recovery计入正常验收、observer未恢复、证据容量上限溢出|
|数据完整性|consumed/expected不等、R超出nominal、0<returned<nominal、consumed与SHA/normal completion不一致、discarded非0、early EOF/then恢复|
|供给|正常速率下真实consumer shortage wait（入口streaming、buffer<request甚至0）、partial、timeout-short、empty、earlyEOF、provider failure/provider abnormal|
|生命周期|Worker异常退出/rc!=0、consumer未stop/rc!=0、Reader/Coordinator线程残留、pipe未闭、lease存在、cleanup error、worker/lease cleanup未验证|

硬门槛**全部通过**才可说新300的数据/供给/清理段通过；不代表Stage S整体或实时/资源通过。

### 3.2 实时诊断（本轮不硬判PASS/FAIL）

- 仅报告：dispatch_late分布、read API wall、request_return_after_due、任何real wait wall（独立诊断）、各阶段时序/零等待情况。
- 无独立批准的播放预算/容差：输出 `REALTIME_DIAGNOSTIC_ONLY / POLICY_NOT_APPROVED`，不是PASS，也不把毫秒级调度outlier（如G2.2 S2的12.8ms dispatch outlier）自动叫供给不足。
- 正常microsecond服务、调度迟到、S6旧WAKE统计不得混为SUPPLY_SHORTFALL；若这些时间导致实际buffer不足wait，则按供给硬事件另记。
- 不为了新300通过而调阈值/添加容差；实时SLA应另行设计，不混入本轮唯一300运行。

### 3.3 资源观察（没有已批准硬阈值）

- Worker：累计CPU/平均one-core、RSS early/mid/late/peak/lastalive、OS threads/handles、最后alive时间、OS PeakWorkingSet。
- Host测量进程：CPU/RSS独立列示；包含本脚本、observer、证据/samples和sampler，不能叫纯验证层开销，也不能用来否定Worker观察。
- 仅描述趋势/平台/波动/晚期变化；输出 `RESOURCE_OBSERVED`（完整采样）或 `RESOURCE_SAMPLING_INCOMPLETE`（缺失）供审查；不输出“资源PASS/无泄漏”结论。
- Worker异常退出已属于生命周期硬失败；资源数值高/增长本身在未预注册阈值时不自动通过也不自动归因。
- 全量回归可在正式测量完成后另跑；不可与300运行并发扰动。

## 4. 资源采样频率审查

**建议继续0.5秒间隔，不提高频率，不加功能。**

|项|评估|
|---|---|
|30s实测|G2.2用`ProcessResourceSampler`0.5s，每epoch59 samples；S1/S2均得到CPU/RSS/threads/handles曲线与平台判断|
|300s预期|约600 samples±少量起止边界；与30s/S6同口径，便于比较，采集量小|
|CPU|Worker CPU是累计进程CPU，0.5s采样可计算delta/趋势；OS tick约15.625ms，单样本不用于微秒判断|
|RSS峰值|OS PeakWorkingSet在最后alive样本包含运行期高水位；0.5s点采样峰值可能漏掉更短瞬时峰，报告须注明|
|线程/handle|0.5s快照可能漏短时峰值；只报告采样max/平台，不宣称绝对上界|
|扰动|更频繁OpenProcess/GetProcessTimes/Toolhelp快照增加measurement进程开销；0.5s已在G2.2验证足够描述平台，不增加生产priority/affinity|

采样起止建议与G2.2一致：handle返回后开始、覆盖prebuffer/播放/到尾退出；sample t0_ns=t_call标签只用于诊断。原始samples全保留，不插值补齐缺失。若采样数/最后alive明显不足导致无法描述趋势→资源观察INDETERMINATE，优先不改PCM硬结论。

## 5. 证据容量预算（依据G2.2实测）

G2.2正式两epoch原始JSON1,272,111 bytes：

- 每epoch300 read rows约286,086 bytes序列化
- allocations300条约43,035 bytes
- resources59 samples约28,4xx bytes
- 其余为元数据/分析字段；这是两epoch文件，单epoch序列化估算约0.5–0.6MB。

新300s按10×读/采样线性外推，一个S2 epoch紧凑JSON约**4–7MB**量级；格式/异常wait可能增加。**这是预算估计，不是测量结果。**

### 5.1 建议预注册硬容量

|类别|上限/规则|
|---|---:|
|正常逻辑分配/读行|**3000**，一分配至多一次读取，必须恰好每个tick一行；overdue逐个执行仍各一行；合并/跳过/重复/缺失/额外recovery混入→INVALID_EVIDENCE|
|原始计划allocations|3000，只存不可变字段|
|真实wait观测记录|固定上限**8192**；正常预期0；若达到容量且还有wait，不丢/不覆盖，标记`WAIT_EVIDENCE_CAPACITY_EXCEEDED`并硬失败/证据无效|
|资源samples|固定上限**800**（0.5s×300s约600，留边界）；sampler不得无界扩展|
|最终原始JSON序列化大小|目标预算**≤16MiB**；构建后检查，超限标记证据容量失败，不截断/过滤成功样本伪装完整|
|复制的完整read列表|只保留一份主数组；不再另存重复all_reads/重复segments深拷贝；wait行若存在与主read共享引用/受cap|

所有append前检查容量；超限不无限增长。超限可继续有限清理，但结果`INVALID_EVIDENCE/NO ACCEPTANCE`，不改PCM/阈值求通过。原始尝试保留，不删除超限证据。

### 5.2 内存/文件边界

- 运行中只保留固定计划的3000 rows、≤800 resource samples和≤8192 wait rows；预计运行中evidence内存约数MiB至十几MiB，这是测量进程RSS的一部分。
- raw JSON在sampler结束后最终序列化；序列化峰值不属于运行期Worker资源，也不应与运行中Host RSS混为验证层开销。
- Host RSS观察包含evidence内存；Worker RSS是独立进程。由此不能从G2.2/S6的Host RSS直接推断验证层长期泄漏/无害。
- 旧S6原始7,639,193 bytes/3000 findings/3003 ring events不是新脚本容量模板；新schema不复制旧findings3000，不重解释旧raw。

## 6. 新300执行/复审闸门

1. **本设计独立复审**：批准固定计划、正常S2配置、三类结论、0.5s采样与容量上限。未过不实现/不运行。
2. **最小实现审查**（只在批准后）：新verification-only脚本复用G2.2正常路径/G1 helper/G2 observer；仅增加容量检查、新300输出路径、资源汇总与§2.5逐分配overdue记录；不改旧脚本行为/生产/旧阈值。
3. **预运行检查**：编译/定向确定性回归；确定性覆盖§2.5：多个overdue原序逐个连续读取、每次requested19200、原D/C不变、逐行late/overdue/returned字段、缺失/重复/乱序/合并/重算被拒、catch-up/额外recovery不能洗硬事件。可做明确标注的短时自检但不能修改参数/用其替换正式30s或300；任何脚本bug在正式前修正留痕；不增加压力mode/功能。
4. **仅一次正式300秒S2**：批准后后台受管运行；期间不并发全量测试/其他MLT。若脚本bug/外部中断/原生异常导致正式无效，保留原始失败样本，不自动重跑刷绿；重试须独立授权。
5. **运行后**：先保存原始JSON+SHA，再做只读分析（buffer/Y/X、wait/partial/timeout、资源early/mid/late、硬门）；full回归最后单独跑并保留原生日志。
6. **结论**：报告分别写硬完整性/供给/清理结果、实时仅诊断、资源仅观察；由独立复审决定是否满足Stage S整体或后续动作，不自动300s复跑/Stage C/正式播放。

## 7. 建议的新300预注册结论格式

```text
Hard data integrity: PASS|FAIL
Hard supply capability: PASS|FAIL
Hard lifecycle/cleanup: PASS|FAIL
Evidence/clock/capacity: VALID|INVALID
Realtime: DIAGNOSTIC_ONLY (no approved budget; not PASS/FAIL)
Resource: OBSERVED / SAMPLING_INCOMPLETE (no threshold; review required)
Overall Stage S: not auto-accepted; independent review required
```

不能将“600/600 full”外推成新300结果；不能将旧S6改判；不能将资源平台写成长期无泄漏证明。

## 8. 本轮交付范围

- S.6.3原只读设计仅新增报告/README；S.6.3.1只在本设计报告补充§2.5 overdue执行语义并更新README索引。未修改脚本/测试/生产/旧证据；未运行测试/MLT/300秒。
- **建议评审通过后按§6仅运行一次新300秒S2；在此之前暂停，不实现或运行。**

## 9. S.6.3.1修改记录与一致性检查

- 基线HEAD `69cce6b84c896c596d0c6521eca1ee5b337a067f`；唯一代码类改动文件无；只修改`docs/phase1847c3-stage-s6-3-design.md`与README索引。
- 新增§2.5明确：3000分配原序、原C_k、原deadline不可变；每个分配最多一次读取且requested恒19200B；next_index只处理最早未执行者；多个overdue按原序可连续逐个执行，不合并/不扩量/不跳过/不重算。
- 逐分配新增original_tick_due、call_start、dispatch_late、actual returned、overdue/catch_up_execution（严格call_start>原due）；读取开始不晚但完成晚不算overdue执行。给出A5/A6/A7同时过期的具体逐次示例，以及A5 partial/真实wait硬事件不被A6/A7成功清除的示例。
- catch-up明确仅为执行调度事实，不是新计划/recovery mode；额外recovery tail不计正常3000读/C达成、不得填补缺失或partial；3000分配缺失/重复/乱序/跳过/request改变/合并/plan identity变化→INVALID_EVIDENCE或硬失败。
- 同步更新§2.2执行边界、§2.3逐行字段、§3.1证据/调度硬失败、§5证据容量读行规则、§6最小实现/确定性预检。未改实时/资源或硬供给分类语义；未改历史证据。
- 全文检查：所有overdue/catch-up/正常3000读取/recovery/硬失败语境均不互相冲突；旧S6/T0没有重解释。**S.6.3.1仅设计文档补充完成，暂停等待独立复审；不实现不运行。**
