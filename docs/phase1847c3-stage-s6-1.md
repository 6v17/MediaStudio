# Phase 1.8.4-7C-3 / Stage S.6.1 — 计划截止时间与 WAKE 分类语义审计

## 0. 结论

**本轮只读审计，无代码修改、无300秒重跑、无Stage C/集成。历史S6原始JSON、3000条finding及`NOT_PASS_CONSUMER`状态未改。**

1. S6的`_scheduled_due_ns(t_play, consumed, request)`算的是**本次实际可变请求最后一个byte的媒体计划时刻**，不是固定100ms tick原计划时刻。它随实际唤醒后的额外请求字节后移，确实低估tick调度迟到。
2. 用原始S6数据离线重算：动态deadline中位比固定tick晚**333.334µs**；当前`call_late_ns`中位**28.2µs**，固定tick基线中位**355.6µs**；中位低估**327.4µs**，当前值约为固定值的**1/12.6**。3000条中两种基线都全部`late_at_start`。
3. 当前`WAKE_OR_SERVICE_LATE`把正常微秒级读取服务、调度/唤醒/锁获取迟到和计划边界credit混在同一finding；`gap_bytes`/`C_after_bracket_hi_bytes`是**计划credit差**，不是请求未返回或MLT供给不足。中位18bytes≈**93.75µs**媒体时间，和正常读取服务量级一致。
4. **当前WAKE可保留为已观察到的consumer/service timing-latency信号，但不能单独当作已确认的播放under-run或MLT供给不足，不能直接作为Stage S硬验收失败标准；同样不能凭离线重算把历史S6改判PASS。**需独立复审修订后的语义和容差，再决定验收定义。
5. worker CPU约22%与host RSS增长约10.5MiB是已测得的总量事实；现有S6数据**不能确认原因**。不能归因为telemetry、ring、驱动节拍、MLT或环境；也不能宣称它们无害/零成本。

证据：[只读审计JSON](evidence/phase1847c3_s6_1_deadline_audit.json)，SHA-256 `84ef8d5504605358229287f8595d3b9691d6dcd18cc47b0575e3626c2589e167`。

原始S6 JSON未改：[phase1847c3_s6_300s.json](evidence/phase1847c3_s6_300s.json)，SHA-256 `9653c564cf780f3008d0ab6ac74d4841e58bbb521c6e740f0dce91612c4c22a0`。
HEAD `49f17bad013656002706aa3c97c8e93813f00ee1`。本轮只新增报告/审计JSON并更新README；未改脚本、测试、验证器或生产。

## 1. 三个时间概念不能混用

|概念|含义|S6现状|
|---|---|---|
|固定tick计划时刻|固定100ms计划的第k个派发时刻`t_play+k*100ms`，应是`call_late`的基线|驱动有`next_tick`，但未把它写入Probe的`scheduled_due_ns`|
|已消费量对应媒体时间|进度量：已消费bytes/192000B/s；planned(t)是t时计划累计消费bytes|不是某个请求的截止时刻；可用于进度而不是调度迟到|
|请求最后sample/byte的媒体截止时刻|若请求覆盖已消费量之后R bytes：`t_play+ceil((consumed+R)*1e9/BPS)`|这恰是当前`_scheduled_due_ns`返回值|

S6当前链路：

```text
now >= next_tick 后才计算：
  planned = floor((now-t_play)*192000/1e9)
  due = min(32768, planned-consumed)
  request = floor(due/4)*4
  scheduled_due = t_play+ceil((consumed+request)*1e9/192000)
```

`now`已经包含本次唤醒迟到，`planned`把迟到时间换成额外计划字节，`request`把这些额外字节一起请求，`scheduled_due`又以这个更大的请求计算“最后byte期限”。因此deadline随实际唤醒时刻后移。原函数docstring称“Original plan deadline”，但在S6这种由迟到后`now`生成可变请求的调用方式下，实际语义是**最后请求byte期限**，不是原始tick期限。

### 建议的语义

- 固定100ms tick派发计划的`dispatch/tick due`应保持不变：`t_play+tick_index*tick_ns`；这是调度迟到基线。
- 如固定tick计划请求固定名义量（约19200B/tick），应在tick边界请求该固定量，不应把本次唤醒迟到直接并入本次请求来掩盖；missed tick/catchup如需支持，应单独建模。
- 如仍需“最后请求sample截止”，单独命名如`last_sample_due_ns`，同时保留`tick_due_ns`、`tick_index`、`planned_nominal_bytes`。不要让一个会移动的量同时承担两个用途。
- 已消费媒体时间/planned(t)是进度，不是deadline。

以上为设计建议，未实现。

## 2. 离线对比：固定tick deadline vs 当前动态deadline

只读原始S6 `read_timing_rows`、`findings`、ring demand probes。固定due按`t_play+seq*100_000_000`；S6一tick一读，3000 seq对应3000 tick。验证：原finding的start全部等于原动态` scheduled_due`（3000/3000），end全部等于`try_completed`（3000/3000）；不修改这些原始finding。

### 2.1 call_start迟到

单位µs；分位数nearest-rank。

|量|min|p50|p90|p95|p99|max|mean|
|---|---:|---:|---:|---:|---:|---:|---:|
|动态deadline相对固定tick后移|0.000|333.334|541.667|562.500|708.334|15395.834|337.917|
|call_start−动态due（历史call_late）|10.033|**28.200**|41.433|48.066|62.466|546.900|29.683|
|call_start−固定tick due|54.700|**355.600**|561.200|595.500|731.500|15439.000|367.600|
|lock_acquired−动态due|16.133|41.300|58.600|65.100|84.200|559.700|43.457|
|lock_acquired−固定tick due|65.900|370.900|575.200|610.000|743.800|15462.900|381.374|

固定tick call_start迟到分布：

- ≤50µs：0
- 50–100µs：78
- 100–200µs：515
- 200–500µs：1780
- >500µs：627

动态call_start迟到分布：

- 10–20µs：480
- 20–50µs：2405
- 50–100µs：112
- 100–200µs：1
- >200µs：2

**动态deadline使call_start迟到中位28.2µs对比固定355.6µs；低估327.4µs，约12.61倍；mean低估约337.9µs。**固定tick基线下3000/3000都late；动态基线也3000/3000都late。原数据的`call_late_ns`确实由移动后的动态due计算，不是固定tick迟到。

### 2.2 具体例子

seq1：

- 固定tick due=100000.0µs；动态due=100437.5µs（后移437.5µs）；request变成19284B而非名义19200B。
- call_start offset=100477.6µs；历史call_late=40.1µs；固定tick迟到=477.6µs。
- try_duration≈64.5µs；到try_completed相对固定tick为559.2µs；原finding duration只报121.7µs。

seq376（最大gap事件）：

- 固定tick due=37600000.0µs；动态due=37609895.834µs，后移9895.834µs；request=21028B。
- call_start offset=37609940.2µs；历史call_late仅44.4µs；固定tick迟到=9940.2µs。
- try_duration≈24635.7µs；history gap=4778B；to try_completed相对固定tick约34781.1µs；原finding duration=24885.266µs。
- buffer_before=384000、after=362972、returned=requested=21028B。迟到和长服务是真实时间现象，但不是buffer空。

### 2.3 只换deadline标签的影响

- 原finding的`gap_bytes`全部等于`C_after_bracket_hi_bytes`（3000/3000），由`p_hi-after.X`决定，不依赖`scheduled_due`数值。原gap分布不变：min0、p50 18、p90 24、p95 27、p99 38、max4778、mean20.552bytes。
- 若只把finding的start/duration标签改从固定tick算：duration中位从94.6µs变427.3µs，max从24.885ms变34.781ms；`late_at_start`仍3000/3000；仍不存在SUPPLY_SHORTFALL，**WAKE类别仍是3000**，历史最终NOT_PASS_CONSUMER不变。
- 若进一步把请求也改成固定名义19200B而不含迟到额外bytes，则`after.X`会较小而p_hi不变，`p_hi-after.X`（gap）会增加迟到对应bytes；这是未运行的counterfactual设计，不是历史证据，不能写成原finding被修改。
- 原始证据只读，审计JSON保留原findings全文供核对；**不得将重算解释为可改判PASS**。

## 3. observe()各字段到底测量什么

`p_lo/p_hi/p_try`来自`_planned(t)`：`min(expected,b0+floor(max(0,t-t_play)*192000/1e9))`，即绝对媒体计划到该时刻应累计消费的bytes。p.lock_before/acquired/try_completed/lock_release_boundary都来自同一高分辨率perf候选。

### `late_at_start`

`p.scheduled_due_ns < p.lock_acquired_ns`，一个bool，不是迟到量。当前due会移动；审计显示动态due下中位lock acquisition比due晚41.3µs，固定tick下晚370.9µs。bool在两种基线都为True，无法反映低估。

### `p_hi`

`planned(lock_release_boundary_before_exit_ns)`，是释锁边界处的计划累计消费bytes上界，包含：

- 从固定tick到实际唤醒的调度迟到；
- 锁获取/初始try；
- try内的Python/时钟/缓冲服务时间；
- 边界取整和上下界不确定性。

它是计划credit量的时间边界，不是实际buffer bytes，也不是MLT交付量。

### `C_after_bracket_hi_bytes` / finding.gap_bytes

`max(0,p_hi-after.X)`，表示at release-high计划累计量减实际读完后的累计消费。它只在实际请求full时衡量“计划credit deficit”。

- 3000条WAKE的gap全部等于该值；requested=returned均成立（总57.6MB）。
- median18B对应18/192000s=93.75µs媒体计划量，约等于中位try_duration≈52.3µs加调度/边界，是正常服务时间被换成bytes，并不表示少交付18B。
- max4778B是24.6357ms try_duration等长服务被换成credit，当时buffer充足，不是上游欠供。

### `WAKE_OR_SERVICE_LATE`

在full读取分支，无明确锁前gap、after.X<p_hi或late_at_start且不满足短catchup条件时归入`CONSUMER_LAG:WAKE_OR_SERVICE_LATE`。因此它把**唤醒/调度延迟、锁获取、微秒级正常读取服务、边界取整**一起放入一个consumer-lag类；finding名为WAKE或SERVICE，未分解二者，也未判断buffer是否过低或是否存在 audible/playback underrun。

该分类作为“本tick未按计划credit完成”的timing信号是真实的；作为**确认的MLT供给不足/播放under-run/Stage S硬失败**则证据不充分。它原来affects_verdict并导致S6 NOT_PASS_CONSUMER，但这是当前验证策略产物，不应偷偷调阈值改名求PASS；应由独立复审决定新策略。

### 当前WAKE能否用于Stage S验收

- **可以**：保留为consumer/service timing诊断；提醒固定tick边界很紧、微秒服务也会触发。
- **不可以单独**：当作已确认的播放欠载/经验证的MLT SUPPLY不足或Stage S正式失败唯一依据。
- **不可以反向**：把历史3000 WAKE删掉/改判PASS；S6历史最终NOT_PASS_CONSUMER与0 SUPPLY均保留。
- **现状**：Stage S验收仍待独立复审；不能自行宣称通过，也不因本审计直接豁免。

## 4. Worker CPU/RSS证据边界

只读S6原始resources，不运行额外profile。

### 确认的观测事实

- Worker CPU delta **65.65625s / observed wall298.234s =22.015% one core**；571个alive样本，最早0，约30s时8.25s，约120s27.25s，约240s52.94s，末alive65.656s，随运行持续消耗CPU。
- Host CPU delta8.40625s/300.625s=2.796%；旧Stage S P0 workerCPU3.34375s/hostCPU14.34375s。
- Host RSS最早26.168MiB→末alive采样约37.3MiB、末样本36.672MiB；采样峰38.297MiB，end−start约**+10.504MiB**。增长在运行期间逐步出现：约30s28.559、60s29.367、120s31.531、180s34.145、240s35.652、290s37.328MiB。
- 该RSS增长发生在资源采样器运行期间；采样器在最终verifier finish/raw JSON序列化之前结束，所以**不能用“最后写JSON文件”解释这段已采样增长**，最终序列化的额外峰值也未包含在此数字。
- Ring固定上限16384，实际3003事件、drop0；读摘要3000行；这是结构上的有界设计，不是内存零成本或具体分配量证明。
- S6固定100ms tick实际3000 reads；旧Stage S P0为19198 reads，旧无验证器原始事件，新有完整telemetry与读摘要。

### 现有数据不能确认的原因

- **Worker CPU为何升至约22%：未确认。**数据只能确认worker进程CPU总量/增长曲线以及本轮驱动与旧run不同；不能从现有数据判定是MLT内部工作、consumer cadence/背压、调度/系统状态、GC或观察成本引起。没有同驱动CPU对照或profile。
- **Host RSS为何增长约10.5MiB：未确认。**现存结构可能占用内存，但无按分配点/tracemalloc分项、无同驱动关闭某一部分的长run。不能断言10.5MiB全由ring/findings造成，也不能归因给read_timing_rows或Python allocator为已证实原因。
- 也不得反推“CPU/RSS无影响”：总量确实增加；无因可归不等于无成本。
- 若获独立授权后再做归因，应控制同项目/同驱动/同环境、分时单因素变化，并用allocation/GC/CPU剖析或分项开关；这些只是后续方案，本轮未运行、未实现。

## 5. 若需修改：最小修正设计（未实现）

### 驱动/Probe最小变更

1. 每个原计划tick记录不可变`tick_due_ns=t_play+tick_index*tick_ns`、`tick_index`和名义计划bytes；迟到不重写due。
2. 固定tick请求固定名义量（此S6计划约19200B/tick）；不要用迟到后的planned来增大本次请求。若做catchup，应单独事件/明确策略，另测。
3. 如需最后byte期限，新增`last_sample_due_ns=t_play+ceil((consumed_before+request)*1e9/BPS)`，与dispatch deadline分开；可保留`requested_bytes`、`after.X`原规则。
4. 分别记录`call_start_late_ns=call_start-tick_due_ns`、锁等待/获取、`try_duration_ns`、observe duration，不混用。

### Verifier最小语义边界

1. 不把“full读取+buffer充足+p_hi-after.X>0”直接视为硬WAKE失败。保留为advisory timing deficit或拆成dispatch wake latency/service duration/timing credit deficit三项。
2. 真正供给/播放欠证仍来自empty/partial/short return/timeout/blocking shortage，或被预声明并独立验证的材料性播放欠账；不能用调大阈值改善历史S6。
3. 旧`WAKE_OR_SERVICE_LATE`若更改 verdict影响必须新政策/新schema/独立审批；历史JSON与旧finding不改写。新策略先离线回放、再经授权新run验证，是否新300秒由审查决定。

### 测试方案（只设计，不实现）

- 固定tick due在call late/wake outlier下保持`t_play+k*tick`，request名义量不随wake变化；last sample due独立且只随请求bytes变化。
- buffer充足、正常微秒服务/正常调度抖动只产生advisory timing，不硬判失败；predeclared材料性late outlier可单独flag但阈值需独立验证。
- 实际empty/partial/short return/timeout/blocking shortage仍为SUPPLY_SHORTFALL/硬失败，不能因新policy漏掉。
- deadline/progress算术错误、时钟回退、ring overflow/instrumentation仍INVALID。
- 旧S6离线回放只做标签对比：原raw hash、3000 finding、NOT_PASS_CONSUMER不变，明确不能PASS。
- 回归S4、G1/G1.1、G2/G2.1/G2.2/G2.3与新policy矩阵；本轮未写测试/未改代码。

## 6. 范围

- 仅新增[审计报告](phase1847c3-stage-s6-1.md)、[只读审计JSON](evidence/phase1847c3_s6_1_deadline_audit.json)、README状态更新。
- 原始S6 JSON哈希未变；验证器/生产/脚本/测试/阈值/buffer/chunk/priority/README以外文档未改。
- 未重跑300秒、pilot、G3或任何MLT；未开始Stage C、未自动集成。

**S.6.1只读审计完成：动态deadline确实后移并低估调度迟到；当前WAKE混合正常服务与调度延迟，不能单独作为确认的供给不足/Stage S硬失败；也不能改判历史S6为PASS。最小修正仅给出设计与测试方案，未实现。暂停等待独立复审。**
