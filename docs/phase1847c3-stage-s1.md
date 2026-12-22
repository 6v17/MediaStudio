# Phase 1.8.4-7C-3 / Stage S.1 — 欠载根因诊断

## 0. 结论摘要

- **Stage S原记录的失败仍保留：按当时验收定义未通过，不改成通过。**
- **最有力的发现是验证harness会计假阳性风险**：P0把“成功read返回后、计划时钟已经跨到下一tick”的positive deficit也记为starvation。真实`time.monotonic_ns`在此机器只以15/16ms跳变；一次read跨tick即可产生约2880–3072bytes的“欠载”，即使数据一直可读、没有producer停顿或read timeout。
- 原Stage S证据没保存read返回/type/水位raw事件，**不能证明原事件一定是假阳性，也不能证明MLT Worker真实停流**。原事件峰值/时长与一个tick的会计假象吻合，且与配置的100ms无数据timeout不相容；这是强线索，不是对原事件逐事件的直接重放。
- **未成功复现**：6次有界短测（2基线、2事件型、2轮询）全部0次P0 starvation；随后只做1次新的300秒诊断复核，仍0次。诊断模式明显增加CPU/破坏原调度节律，所以“未复现”不能写成问题已解决。
- 未修改生产PCM/Builder/Compiler/MLT Consumer/Thread优先级/预缓冲/Feeder/UI，未开始Stage C。
- 测试：新增S1语义/ring测试2 passed in0.16s；P0仍58 passed in8.35s；全量**300 passed in109.28s**。

证据：

- [phase1847c3_s1_short.json](evidence/phase1847c3_s1_short.json)：6次有界短测、完整有限的read/Condition/poll时间线。SHA-256 `4e21ee7df050feca0ff86a125d19fd773c28345a465704f698728b0c22251db3`
- [phase1847c3_s1_long.json](evidence/phase1847c3_s1_long.json)：唯一一次新的300s诊断复核。SHA-256 `5f221575388f6b1fa997abcdfb5ecee1ecb39bd95dcb19962cdb1a53af9e66c0`
- [phase1847c3_s1_clock_probe.json](evidence/phase1847c3_s1_clock_probe.json)：真实monotonic粒度。SHA-256 `b952152cf4d073054776df7a751f0154ecb4ba7cbd571536a02678ed4a832c72`
- 原失败证据保持：[phase1847c3_s_long.json](evidence/phase1847c3_s_long.json)，SHA-256 `9603c8ba9a71ac51e57b1d2c49c9f45bbaba0fc7f490cf8a2fca138de827ba81`

验证代码：

- [stream_diagnostic.py](../scripts/stream_diagnostic.py)：固定容量rolling/focus `deque`、monotonic_ns事件、可选Condition包装和poll；无生产import改动。
- [verify_1847c3_stage_s1.py](../scripts/verify_1847c3_stage_s1.py)：short/long模式。
- [realtime_consumption_harness.py](../scripts/realtime_consumption_harness.py)：只增加`diagnostic=None`可选分支；默认路径/P0语义未改。
- [test_phase1847c3_s1_diagnostic.py](../tests/test_phase1847c3_s1_diagnostic.py)：粗tick反例与固定ring测试。
- [probe_stage_s1_clock.py](../scripts/probe_stage_s1_clock.py)：只读时钟粒度测量。

## 1. 代码时序审查

### 1.1 P0 `RealtimePCMConsumer`

`realtime_consumption_harness.py`：

1. 到计划时点，`planned=min(expected, elapsed*192000)`，`due=min(request_chunk_bytes,planned-consumed)`，只请求当时已经due的字节。
2. 调用`read_chunk(timeout=100ms)`后，才用`actual_done=clock()`重新算planned并`sample(actual_done)`。
3. `sample()`只要发现`planned(actual_done)-actual>0`就打开starvation区间。`read_return`和`read_timeout`都进入同一`sample`；正式Stage S为了不过度记录使用了`record_raw_events=False`，报告中只有汇总区间，没有原事件是`read_timeout`还是data return的字段。
4. 因此，read开始时只请求旧tick的due；若返回时跨过Windows 15/16ms时钟tick，新planned增加了约2880–3072bytes，但本次只能返回旧due，**成功返回的bytes也足以触发标记**。下一轮若buffer有data即可追上并归零。这是“计划相位超前一tick”的会计结果，不是“整段read完全拿不到data”。

### 1.2 生产`PCMChunkReader`/父端bounded buffer（只读、未改）

- `PCMChunkReader.read_chunk`是单consumer线程所有权；在handle Condition下取已有buffer，`notify_all`后返回；buffer无data才`wait(remaining)`并在deadline后抛`PCMStreamTimeout`。
- `_reader_loop`先在Condition内决定可读容量，再在锁外`os.read(fd,n)`；读到后拿Condition append、更新delivered/peak并`notify_all`。**buffer>=cap时reader主动在Condition等待空位**，不是读线程停摆。
- `PCMCoordinator`通常只在Condition等待source EOF/fault/cancel；正常数据路径不让它逐chunk转发。终态/cleanup有单独协议，此次最终COMPLETED/rc0/无残留。
- Worker使用MLT avformat Consumer `target=pipe:1`、`real_time=-1`；stdout写满OS pipe后会反向阻塞生产者，形成正常背压。Worker `consumer.run()`正常返回后才`consumer.stop()`、清graph；异常/取消路径另有stop/close。

这些代码只能说明存在合法backpressure和测量相位陷阱，不能单独证明原16ms事件属于哪一层。

## 2. 原Stage S失败事件可重建的时间线

原证据为0.5s资源采样、100ms计划tick、无raw read事件；以下仅列已记录/可推导值，不伪造未知点。相对`t_call_start`：

|相对时间|已记录状态/事件|
|---:|---|
|0ms|调用start；launcher/handle返回由`prebuffer_wait - fill_after_return ≈93ms`可推导，但原report未直接保留handle_return字段|
|约93ms|handle已返回；此后到预缓冲达到中间无逐次水位记录|
|750ms|`t_prebuffer_reached=t_play_start`；当时buffered=**96000bytes**；等待750ms不计deficit|
|**2093ms**（play后**1343ms**）|第一次sample到deficit>0：报告区间开始，peak最终2880bytes；**这是首次正样本时刻，不一定等于真实PCM短缺开始时刻**|
|**2109ms**（play后**1359ms**）|下一个记录到deficit=0的样本，关闭区间；报告duration16ms|
|300750ms|调用到close结束；最终PCM exact/COMPLETED，final deficit0|

汇总：1个事件、duration16ms、peak2880bytes、累计67680byte·ms、starvation_event_count1。原资源采样tick在1125ms与1640ms，**1343–1359ms窗口内没有资源采样tick**；没有证据表明0.5s sampler在该窗口内直接采样。原P0没有保留成功read/返回/等待/request字节/pipe/水位raw，无法判断2093ms的样本来自timeout还是data return，也无法给“前一刻buffer=多少”。

### 2.1 数值已经排除“100ms完全无数据timeout”作为唯一解释

- 配置`sample_interval_ms=100`，P0 timeout也使用100ms。
- 实测`monotonic_ns`非零步长只有15ms和16ms（见§4）。一个tick需求约2880/3072bytes。
- 若在deficit=0时一次read真的等满100ms且没消费任何bytes，planned会跨至少多个tick，增加远大于2880bytes。观察到的**全事件peak只有2880**，duration只有一个tick；不可能是一个从零开始的100ms无数据timeout。
- 所以原正样本更可能是在一次**返回了bytes的成功read**后产生的；bytes可能足够但返回跨了tick，也可能当时buffer只剩部分。原raw不足，不能二选一实证。

## 3. 有界诊断模式

新增验证层可选模式（默认关闭，不改生产代码）：

- `RealtimeDiagnosticRecorder`：rolling与focus均固定容量（短测/长测capacity8192），不累计无限事件；`deque(maxlen)`，触发后只保留前3s/后2s窗口；有trigger时snapshot只给focus，无trigger只给rolling，并报emitted/evicted/in_ring。
- 每个事件含`monotonic_ns`、相对t0ms、线程、事件种类。
- read路径：`read_attempt`（请求bytes、timeout、planned/actual/deficit、buffered）、`read_return`（返回bytes、实际wait、deficit、buffer）或`read_timeout`（0 bytes、wait、planned/deficit/buffer）。
- Condition可选hook：wait进入/退出、等待ms、是否notified、notify时delivered/consumed/buffer/state；可包含Reader/Coordinator/Consumer。
- 可选poll：读取handle交付/消费/水位/peak/state；读Windows `PeekNamedPipe`的非消费型`pipe_available_bytes`；只读Reader/Coordinator Python帧位置；worker PID/存活/lease；每event有实际poll CPU/时长统计。
- 独立0.1s（短）/0.5s（长）`ProcessResourceSampler`继续采样worker/host CPU、RSS、OS线程/Handle、lease。
- **诊断有侵入性**：Condition包装与poll抢Condition锁/GIL，poll使用`cv`读取水位，会改变调度；无trigger的poll deficit不是已确认starvation。所有证据都按“诊断观测”标注，不是新的验收通过。

## 4. 时钟实测与确定性反例

### 4.1 `time.monotonic_ns`粒度

600.183ms（用perf_counter量墙钟）内1080次monotonic_ns读数，只有39个不同值；1041个相邻差为0；所有非零差只有：

- 15,000,000ns：14次
- 16,000,000ns：24次

即在本次运行环境中该时钟以约15/16ms粗tick更新。`15ms * 192000bytes/s = 2880bytes`正好等于原事件peak；一个16ms tick约3072bytes。

### 4.2 数据始终可读时也会触发P0 starvation

新增确定性测试使用验证层假时钟：它只在首次read“跨tick”推进16ms；假reader的内存中**一开始就有全部65,536bytes**，每次read立即从已有data返回请求的bytes，没有生产pause、没有超时、没有有限buffer空。

P0实际输出：

- outcome COMPLETED、consumed65,536bytes
- **starvation_event_count=1**
- first_starvation_offset≈16.020834ms、peak_deficit=3072bytes、duration=0ms、累计24608.001byte·ms、final deficit0

这是检测器语义反例，不是原16ms事件的逐值重放；它直接证明**P0的starvation标签不等于producer停流、stdout阻塞、buffer空或read timeout**。当读数跨越粗tick时，即使buffer有data也能被计为positive deficit。

## 5. 补充实验结果

### 5.1 六次短时有界诊断（真实bench300/S2，相同配置）

每次从call起约6秒后主动`request_stop`，是**故意取消的诊断观察**，不是PCM全量完成/验收；最终cancelled_by_caller、资源清洁，fatal error0。

| profile | 次数 | P0 starvation | prebuffer_wait_ms（全部值） | 诊断量 |
|---|---:|---:|---|---|
| baseline无hook/poll | 2 | 0,0 | 594,687 | 无 |
| events（Condition hooks+read事件，无poll） | 2 | 0,0 | 578,610 | emitted3564/3587；0 timeout |
| poll（同hooks+请求2ms poll） | 2 | 0,0 | 609,610 | emitted3928/3919；poll360/361；timeout0 |

短测全部未复现。两个poll轮次的ring都完整（capacity8192、evicted0），保留从约15/16ms到约6032/6047ms，有完整有限时间线，主要在[short JSON](evidence/phase1847c3_s1_short.json)。

**健康短测的代表性状态（poll session0，所有值带诊断开销）：**

|相对t_play|producer已交付delivered|父端buffer|consumed=planned|deficit|OS pipe可用|Reader位置|
|---:|---:|---:|---:|---:|---:|---|
|约-78ms|12800|12800|0|0|0|`pcm_stream.py:_reader_loop:326`（os.read等待）|
|约0ms|108800|108800|0|0|0|os.read|
|约+94ms|217600|199552|18048|0|0|os.read；producer明显快于实时|
|约+500ms|480000|384000=cap|96000|0|6400|Condition.wait（buffer满后的主动背压）|
|约+594ms|498048|384000|114048|0|7552|Condition.wait|
|约+1344ms|642048|384000|258048|0|4352|Condition.wait；对应原失败play后偏移仍健康|

第二次poll短测在约play+2000ms出现一个poll瞬时deficit3072，但当时buffer=384000、无read timeout、P0 starvation仍为0；随后deficit回0。它是**采样相位超前一tick**，不是已确认供应不足，说明“poll deficit>0”与验收starvation必须分开。

### 5.2 唯一一次新的300秒诊断复核（未复现）

保持原bench300工程、真实H264 9000帧placeholder fixture、96000/192000/384000/32768和100ms tick；启用Condition hooks+请求5ms poll、cap8192。该轮是intrusive诊断复核，不是验收轮，也没有因未复现改成通过。

- P0 report：COMPLETED、consumed57,600,000、SHA `32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10` exact
- prebuffer等待704ms、达到96000；first_starvation=null、事件0、max/cum deficit0、final0、peak buffer384000=cap
- worker PID26840、rc0、COMPLETED/cleanup标志全真；最终threads[]/lease不存在。
- 总emitted223,558，capacity8192，in_ring8192，evicted215,366；无trigger，所以snapshot仅保留rolling最后**288907–300704ms**。不能从中重建开头1.3s；无trigger就是这轮P0没有positive sample。read事件总计19198 attempts/19198 returns、read_timeout事件0。
- retained rolling中1327个poll，24个瞬时poll deficit>0、max3072；这些poll当时buffer范围81,024–384,000（中位384,000），P0仍0事件。retained755个returned chunks全部返回所请求的3072或2880bytes，wait_ms中位0、无timeout、return后deficit全0。Reader在1101/1327个有效poll位置Condition.wait（多数buffer满），约3个os.read位置；pipe可用1344–10496bytes。
- 这些与“worker通常被有限buffer/OS pipe背压，而不是持续生产不足”一致，但不能证明原失败前也是该状态；诊断轮本身未复现。

## 6. 根因可能性与证据强度

|可能性|判断|证据强弱/缺口|
|---|---|---|
|5 Harness消费线程调度/会计抖动，跨粗tick记成starvation|**当前最能解释这条失败标签的机制**|强：P0代码路径、原peak2880=15ms需求、duration16ms、monotonic15/16ms实测、数据始终可读的确定性反例、poll出现buffer满时瞬时deficit而P0无timeout。**不能直接证明原事件发生时buffer一定非空**，原raw缺失。|
|4 父端bounded buffer短暂供应不足|可能的上游近因，但未证实|原失败无水位raw；2880peak不像100ms无数据timeout，可能是短相位/部分返回。健康诊断中buffer多数时间cap，不能外推原轮。|
|1 MLT worker短时生产停顿|未排除、证据弱|最终exact/COMPLETED仅说明最终完成；诊断健康时前500ms很快填满cap。没有worker写stdout内部时间，原事件也无worker状态快照。|
|2 stdio/OS pipe读取停顿|未排除、证据弱|健康poll pipe有1.3–10.5KB积压且buffer满时Reader主动等待，没有“pipe有data而Reader持续不读”的证据；原事件期间无pipe数据。|
|3 Reader/Coordinator线程调度延迟|未排除、证据弱|健康轮Reader多数buffer满等待、retained reads返回wait≈0且无timeout；原轮无线程位置/唤醒时间。|
|6 监测干扰|原StageS轮无直接窗口内采样；新诊断轮明显有干扰|原0.5s资源tick1125/1640ms不在1343–1359内，不能据tick位置归因；独立线程调度仍不能完全排除。新诊断本身CPU更高，可能改变是否出现事件，未复现不代表安全。|

**根因判定：原报告不是已证实的MLT生产停流；它很可能是P0的粗monotonic tick下“成功read跨tick后对最新planned产生瞬时deficit”的会计假阳性。由于原raw缺失，仍不能排除当时确有短时buffer不足/调度延迟；不宣称根因已唯一确认，更不宣称修复。**

## 7. 诊断遥测开销（不能当零成本）

### 短测（每次约6.03s）

- baseline两次prebuffer等待中位640.5ms（594–687）；events中位594ms（578–610）；poll中位609.5ms（609–610）。n=2且不同epoch，并无“无影响”结论。
- events每次约3.5–3.6千事件；Condition wrap计数大量wait/notify。
- poll每次约3.9千事件、360/361次；请求2ms，实际约60Hz（Windows等待粒度），poll自身线程CPU0.140625/0.1875s，即约**2.3–3.1%单核**；另有包装器/emit开销未单独隔离。

### 长诊断（300.704s）

- emitted223,558：有cv_notify_all38,321、cv_wait_enter/exit各56,582、read_attempt/return各19,198、poll33,669等；能力固定的ring始终8192，evicted215,366，内存有界但产生CPU/对象开销。
- poll请求5ms，总体33669次/约300s=平均约112次/s（名义周期约8.9ms）；retained rolling gap出现0/15/16/31ms（有突发和约15ms粗等待），poll_late_count11871、errors0。不是均匀5ms采样，不能当精确实时探针。
- recorder线程自身CPU（thread_time）累计**9.84375s**，约**3.27%单核平均**；该数值还未把每个Condition hook在Reader/Consumer线程上的时间单独拆出。
- Host CPU采样增量从StageS基线的14.34375s增到此轮22.578125s，增加8.234375s（约+57%）；其中recorder线程9.84s已是同一数量级。跨轮环境有差异，不能全部归为此线程，但明确提示侵入性。
- Host RSS从StageS结束25.695MiB到此轮29.996MiB（start25.02、采样峰31.086）；诊断对象/ring可能参与，ring有界但wall/对象分配并非零成本。Worker OS峰值213.414MiB（基线210.184）也有少量变化。

因此新300s未复现不能说明真实问题消失；侵入式观测本身可能遮住了原短事件。

## 8. 复现结论与下一步待独立验证假设

- **原有效Stage S轮：1次P0标记事件。**
- **S1短测6轮：0次；随后S1诊断长测仅1轮：0次。**
- 没有修改速率、预缓冲、正式默认或门槛；没有重复长跑挑结果；S1诊断轮不判通过。
- 下一步应先独立审查/修订**验证层门禁语义**，本轮不改既有Stage S结论：
  1. 将“confirmed read timeout/实际可供应不足”和“成功return后的planned相位落后”、poll瞬时deficit分开，预先定义新门禁及可接受/不可接受证据；不能在看到结果后放宽。
  2. 先做低侵入、事件驱动、固定ring的验证改进：每次read起止、返回bytes、timeout类型、前后buffer/pipe水位与tick边界；尽量用trigger后有限快照而不是5ms全时轮询。任何新测量方式先做对照开销测试。
  3. 若新方法仍确认有实际短时供应不足，再独立提出并验证生产优化假设（例如启动阶段priming/worker调度策略）。加预缓冲只能掩盖启动窗口、不能证明根因且违反当前门禁，不在本轮/未授权改动。
  4. 若需区分MLT内部producer停顿与OS pipe，另需独立审查的worker侧时间线方案；本轮不修改生产埋点。

**S.1交付的是根因证据与未复现事实，不是生产优化，也不是解除Stage S未通过状态。**
