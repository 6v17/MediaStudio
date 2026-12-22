# Phase 1.8.4-7C-3 / Stage S.6 — 300 秒真实 S2 PCM 长期供给验收

## 0. 结论摘要

**S.6唯一一次正式300秒真实bench300 S2运行完成。六项数据成功条件均为True：57,600,000bytes实际消费、SHA与独立Oracle一致、Worker/Consumer正常、全部资源清理、无instrumentation error/ring drop/证据缺失、0条已验证SUPPLY_SHORTFALL。**

**但RT-UNDERRUN-v2最终为`NOT_PASS_CONSUMER`，不是PASS：3000条finding全部是`CONSUMER_LAG:WAKE_OR_SERVICE_LATE`，依据本轮计划如实保留，未改阈值、未过滤。此结果不等于MLT供给不足，也不自行宣布整个Stage S正式通过。**

- 基准HEAD `99de44d`。只新增独立S6脚本、原始证据/分析、报告并更新README/pytest摘要；未改生产PCM/Reader/Worker、MLT、验证器/阈值、buffer/read chunk/prebuffer/priority/scheduler。
- 在获得本轮明确授权后实际运行完整300秒，未缩短、未跳过；总call到close约**300.723s**，play到data约**300.00089s**。
- 全量最终：**423 passed in111.54s**，无原生异常。
- 未开始Stage C或正式集成、未启用门禁；等待独立审查。

证据：

- [S6原始JSON](evidence/phase1847c3_s6_300s.json)：**7,639,193 bytes**；SHA-256 `9653c564cf780f3008d0ab6ac74d4841e58bbb521c6e740f0dce91612c4c22a0`
- [S6分析/检查JSON](evidence/phase1847c3_s6_analysis.json)：SHA-256 `7229b1959bc1502c6425def13ed1344f2019fbb0b17d6337e5e5165eabd0f08a`
- 脚本：[`verify_phase1847c3_stage_s6.py`](../scripts/verify_phase1847c3_stage_s6.py)，SHA-256 `9374d8f672b6127a9b66c85cfb79fb4714f8785c706028930ac890b9392edc59`。

## 1. 实验配置和事件证据边界

- 真实bench300项目`.cache/phase181/projects/bench_300s.project.json`：S2 video-placeholder、9000帧/30fps/300s；独立Oracle PCM `57,600,000bytes`，SHA-256 `32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10`。
- 真实生产`AudioExportSession.start_pcm_stream`／`PCMStreamHandle`／`PCMChunkReader`；G2 `BlockingProductionReaderAdapter`把实际bytes原样交还消费端；RT-UNDERRUN-v2 `telemetry_enabled=True`。
- 正常实际预缓冲target`96,000bytes`，实际达到`96,000`；从handle返回到达target等待`610.128ms`，从call起`700.853ms`。未伪造buffered值。
- `PCMStreamConfig(max_buffer_bytes=384000, read_chunk_bytes=32768)`，正常播放固定**100ms计划tick**（无1/2/5ms高频轮询），每tick最多一次实际`read_chunk`；共3000 tick/3000 reads、每读计划约19200bytes。
- 事件/读/observe/verifier用同一S3-limited候选`time.perf_counter_ns`；`read_chunk(timeout=.1)`内部Python monotonic只作超时，不写入事件时间。
- 固定容量`ring_capacity=16384`；实际ring事件**3003**＝3个prebuffer/play事件＋3000 demand；`ring_dropped=0`。每读摘要另限`ticks+256=3256`行，实际3000行，超限会fail而不是无限增长。资源采样JSON也保留原始样本。
- Worker状态/CPU/RSS/线程/handle由既有`ProcessResourceSampler`每0.5s采样，576个样本，其中worker alive571个；采样器自身开销纳入host资源测量。
- 本轮按任务使用S3-limited候选perf计数器；历史S3资格证据**未改**，其当时的`failed_required_gate/NOT_AUTHORIZED`仍然存在，不把本轮当成生产时基授权或旧门禁修改。

## 2. 六项成功条件

|条件|结果|证据|
|---|---|---|
|1 PCM实际消费=expected|**True**|`data_bytes=57,600,000`；core delivered=consumed=expected=57,600,000；discarded0；observed_excess0|
|2 SHA-256=独立Oracle|**True**|实际SHA `32bc4fb2…bbc10`与旧独立canonical参考相同|
|3 Worker正常退出、Consumer.stop执行|**True**|state=completed/outcome=completed；worker rc0；consumer_run_rc0；consumer_stop_called；worker_exited；reader_exited；worker_cleanup_verified|
|4 Reader/Coordinator/pipe/lease清理|**True**|closed；reader_aliveFalse；coord_aliveFalse；pipe_closed；lease不存在；PCM线程[]；lease_cleanup_ok；core cleanup_errorNone|
|5 无instrumentation error、ring drop或证据不完整|**True**|errors[]；ring_dropped0；ring events3003=3+3000；ring capacity16384；无超时；终态completed|
|6 无经验证确认的SUPPLY_SHORTFALL|**True**|findings中SUPPLY_SHORTFALL=0；3000条全为WAKE_OR_SERVICE_LATE（见§3）|

**六项数据/清理条件`six_success_conditions_met=True`，但最终verifier状态是`NOT_PASS_CONSUMER`、passed=False。**

## 3. 事件级欠载分类和时间线

最终finding总数3000：

- `CONSUMER_LAG:WAKE_OR_SERVICE_LATE`：**3000**
- `SUPPLY_SHORTFALL:*`：**0**
- 其它class：0；instrumentation_errors=[]

这不是按最终完整SHA抹掉事件，而是保留全部：

- gap_bytes：min0、median18、max4778、sum61656；
- 2999条gap>0，1条gap=0（最后seq3000在计划300s边界已消费到expected）；
- gap>100bytes仅1条，>1000仅1条；
- consumer-late/service-late持续时间min60.9µs、median94.6165µs、max24.885266ms；
- 第一条WAKE：seq1，计划偏移约100.438ms→结束100.559ms，gap23bytes；
- 最后一条WAKE：seq3000，start=300000.000ms、end≈300000.619ms，gap0；
- **最大异常seq376**：start≈37609.896ms、end≈37634.781ms，服务/迟到gap4778bytes、持续24.885266ms；当时buffer_before=384000、buffer_after=362972、返回值=请求值21028bytes。即**buffer很充足但consumer服务耗时跨计划**，应归consumer/late，不是上游供给断流。

全3000次实际读取：

- `try_kind=full` 3000，`block_kind=None` 3000；`blocking_continuations=0`、`timeouts=0`。
- requested/returned完全一致；每条请求范围16296–22056bytes，总和57,600,000bytes。
- read_duration：min70.6µs、median95.2µs、max24.8999ms、mean111.43µs；
- call_late：min10.033µs、median28.2µs、max546.9µs、mean29.68µs；
- observe：min52.6µs、median61.8µs、max7.7598ms、mean73.16µs；总observe约**219.4775ms**/3000 reads。

100ms tick计划、每次约19.2KB；服务时间跨过tick的计划窗口会被现有verifier按WAKE_OR_SERVICE_LATE记录。实际所有请求full且buffer绝大多数时间充足，0 SUPPLY；不能把这些WAKE直接称为MLT供给不足。未调阈值、未尝试把C轮刷成PASS。

## 4. 缓冲水位、交付和消费进度

- 初始真实prebuffer96000；第一次读取前buffer=`211200`，读后191916。
- 第3个tick前buffer达到cap `384000`；之后长时间维持接近cap，下一次读前中位384000。
- **99.2667%（2978/3000）读取前buffer_before恰为384000**；buffer_before均值382700bytes、min19140（最后seq3000）。
- buffer_after：median364800、min0（最后读完）、max367704、mean363500bytes。
- core peak_buffer=384000；discarded=0；observed_excess=0。
- Worker delivered累计到expected发生在**seq2981、偏移298100.566ms**；最后19个tick消费的是此前已交付的buffer（约364.7KB），最终到0。MLT交付与消费均达expected。
- 3000个ring demand事件保存每读before/after X/Y/B/state、请求/返回、timeout/block fields、高分辨率时间戳；原始JSON里有完整曲线数据。`read_timing_rows`提供有界紧凑时间线。

## 5. 与旧Stage S 300秒失败结果差异

旧证据[phase1847c3_s_long.json](evidence/phase1847c3_s_long.json)保持未改，SHA-256 `9603c8ba9a71ac51e57b1d2c49c9f45bbaba0fc7f490cf8a2fca138de827ba81`。

|项目|旧Stage S P0 300s|S.6高分辨率RT-UNDERRUN-v2 300s|
|---|---|---|
|读取次数|19198（旧P0自适应/回收驱动）|3000（固定100ms计划tick，每tick一读）|
|PCM/Consumer/Cleanup|都通过/正常|都通过/正常|
|旧分类|P0 starvation事件1次：1343–1359ms、16ms、peak deficit2880B、累计67680B·ms|0 SUPPLY_SHORTFALL；3000 WAKE_OR_SERVICE_LATE；最终NOT_PASS_CONSUMER|
|Prebuffer|96000，等待约750ms|实际96000，从handle返回610ms/从call701ms|
|Host CPU|14.34375s（4.771% one core）|8.40625s（2.796%）|
|Worker CPU|3.34375s（1.121%）|**65.65625s（22.015%）**|
|Host RSS|25.504→25.695MiB，采样峰26.598|**26.168→36.672MiB，采样峰38.297**|
|Worker RSS peak|约209.5MiB|约214.9MiB|
|Host threads/handles max|7/173|7/179|
|Worker threads/handles max|128/29934|128/29934|

### 旧1343–1359ms窗口的新证据

- S6全部3000条finding都是WAKE，没有任何SUPPLY_SHORTFALL；没有finding时间区间与旧1343–1359ms窗口重叠。
- S6该窗口附近只有正常100ms tick读取：
  - seq13约1300.255ms调用，返回19164bytes；before buffer384000，after364836，delivered614476；
  - seq14约1400.187ms调用，返回19192bytes；before384000，after364808。
- 因而本轮**没有把旧P0那次16ms/2880B deficit验证成MLT真实供给不足**；旧事件仍然作为当时P0历史失败保留，不改写。
- **限制：S6是100ms计划tick采样，旧窗口落在相邻tick之间，事件证据不能证明任意子100ms内绝对没有任何瞬时变化。**可说的是它没有经验证确认为SUPPLY_SHORTFALL，并且本轮大量高分辨率WAKE来自consumer服务/唤醒迟到而非buffer无数据。

### 重要差异归因限制

- 新驱动是固定100ms scheduled tick，3000 reads；旧P0用自适应循环导致19198 reads。**消费节拍不同，S6不是受控telemetry-only A/B**；G3才有A/B/C配对。
- S6 worker CPU比旧高约19.6倍、host CPU反而更低，host RSS明显增长；这些差异包含驱动节拍/背压行为、观察器记录/序列化、资源采样环境等，不可全部归因于telemetry，也不能宣称低扰动。特别是worker CPU与RSS变化需要独立复审/进一步控制实验。
- S6 host CPU中含本脚本/资源采样器及3000条有界读摘要；host RSS增长约10.5MiB（固定ring上限不是零内存成本）可能来自verifier事件/finding/读摘要累积；未做分配器级归因。ring固定16384且drop0满足有界结构要求，但不等于内存零增长。
- 本轮只一次正式300s；不是2–3轮soak统计，不含Stage C/UI并发、正式Feeder、长期p99或生产时基授权。

## 6. 测试、清理和范围

- 唯一正式S6：一个300s fresh Handle，worker PID `32204`；结束worker rc0/exited，consumer_run_rc0/stop_called，reader_exited、pipe_closed、worker_cleanup_verified、lease_cleanup_ok，forced_terminatedFalse、cleanup_errorNone。
- handle.closed；reader/coordinator aliveFalse；lease不存在；无PCM线程残留；资源末样本worker_aliveFalse/observed_exit_code0、lease_existsFalse。
- 之前3秒pilot只在`.cache`用于脚本自检/ring/drop/cleanup，不是验收也不写入本原始300s证据。
- 最终全量：**423 passed in111.54s**，日志`.cache/pytest-phase1847c3-s6-full.log`，本次无原生异常。
- 生产hash未变：
  - `pcm_stream.py` `342cf98757dcb23becbbd1024939d6d370a9fff228c08b50fb99aeca1905aca5`
  - `pcm_stream_worker.py` `7205b4a7052f3fa159f970853a5d11bed4e9400f2f3434a8e74c83a703dd263e`
  - `realtime_consumption_harness.py` `ba805418a7da88d99c6e8dd46a7ac0baa5fe4f1124db14974376e8042ce07e01`
  - `underrun_v2.py` `9c225f006289ee1cbb214c3876466fd769c54af8ca50f1fe6d263cc823796770`
- 只新增`verify_phase1847c3_stage_s6.py`、S6原始JSON/分析JSON/报告，更新README与pytest摘要；未改任何生产、验证器、阈值、调度或旧证据。

## 7. 独立审查要点

1. 六项数据/清理/无SUPPLY条件为真，最终verifier仍NOT_PASS_CONSUMER；请独立决定这与Stage S验收定义的关系，不自行宣布整体通过。
2. 3000条WAKE而0 SUPPLY提示旧P0 deficit更像consumer/service lateness类，而未被高分辨率证据确认为MLT供给不足；但100ms tick不能排除子tick瞬时事件，不能过度推断。
3. S6 host RSS增长约10.5MiB、worker CPU显著高于旧P0、驱动读次数不同，是正式长跑暴露的真实成本/差异，需审查后再决定后续优化/是否值得更长验收。
4. 未进入Stage C或正式集成、未启门禁。**S.6运行与证据交付完成，等待独立审查；不自动继续300秒重跑、Stage C或生产接入。**
