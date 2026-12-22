# Phase 1.8.4-7C-3 / Stage S — 独立流性能验收

## 0. 最终结论：**Stage S 未通过，停止，不进入更长/并发验收**

正确性与资源回收通过，但**真实bench300的一轮完整实时消费出现了1次播放后欠载**，违反“无starvation”退出条件。未重跑刷绿、未降低门槛、未修改生产PCM或播放链路。首轮有效长流失败后，没有继续做2–3轮soak或Stage C视频预览并发。

- 版本保持`0.33.0a0`；仅新增验证脚本、证据、报告，更新测试摘要/README。
- 没有修改生产PCM/Builder/Compiler/TimelineWindow/Feeder/React/旧WAV/预览/UI。
- 全量回归：**Python 298 passed in109.56s**。
- Stage S脚本：[verify_1847c3_stage_s.py](../scripts/verify_1847c3_stage_s.py)
- 资源采样器：[stage_s_resource_sampler.py](../scripts/stage_s_resource_sampler.py)
- 复用P0 harness：[realtime_consumption_harness.py](../scripts/realtime_consumption_harness.py)（仅增加可选`record_raw_events=False`，默认行为不变；P0仍58 passed）。

证据：

- [phase1847c3_s_fast.json](evidence/phase1847c3_s_fast.json) SHA-256 `f9fa71a75e72b84e3d953bbd71317c6f9c97a4cf3b20b0fbdd9270898e2611b4`
- [phase1847c3_s_realtime.json](evidence/phase1847c3_s_realtime.json) SHA-256 `75a840bdb71aaf8cee5c0ee49fedecebdd165a4ce682e1b8914697f82db5c6b2`
- [phase1847c3_s_long.json](evidence/phase1847c3_s_long.json) SHA-256 `9603c8ba9a71ac51e57b1d2c49c9f45bbaba0fc7f490cf8a2fca138de827ba81`

## 1. 素材/参考核对

- 复用真实phase12：[samples/phase12/phase12_demo.project.json](../samples/phase12/phase12_demo.project.json)，原有3视频/2AV音频轨。S2原工程；S1为同工程删除video轨、保留原audio轨的派生纯音频工程。
- 复用真实bench300：[.cache/phase181/projects/bench_300s.project.json](../.cache/phase181/projects/bench_300s.project.json)，9000帧/30fps/300s，38视频clip+38 AV音频clip，引用存在的samples视频素材；没有伪造替代benchmark。
- 验证脚本按caller路径生成并核验真实H.264无音频占位（仅验证fixture、不是生产Provider）：240帧供phase12；9000帧供bench300，SHA `fad67c0000e7bd77daccc04d68e73cd8cfcbc269555ef7209bb5f3735817edfd`。
- S1 fast-drain使用既有已知PCM WAV fixture（phase1845 assets）组成三音轨/trim/gap/overlap真实工程，独立整数求和Oracle：480,000bytes，SHA `cd2a19bc10da1741908f52d61b6ee3dd14a15865c9e0823e40a5e9ed89bc81c3`。
- S2 fast-drain和phase12 realtime canonical参考：1,536,000bytes，SHA `22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653`。
- phase12派生S1 realtime用同原工程相同audio轨的canonical完整payload作**canonical-equivalent**参考；S1的独立源Oracle已在fast-drain使用，未把纯音频坏canonical当标准。
- bench300 realtime参考：既有tracked canonical/7B3验证payload，57,600,000bytes，SHA `32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10`；本轮实际消费SHA与之exact。没有重新生成全图300s canonical（使用已验收参考值）。

## 2. Fast-drain生成能力（通过）

配置：`max_buffer_bytes=384000, read_chunk_bytes=32768`；每轮fresh worker/Graph/Session/Consumer/Buffer，参数授权仅verification fixture scope。每侧目标10轮；实际均10次尝试、0失败、0重试、10个唯一PID。所有轮终态COMPLETED、worker rc0、delivered==consumed==expected、SHA exact、worker/reader/pipe/lease清理通过、最终PCM线程[]、lease不存在。资源采样约20ms一次；全部采样中能看到reader/coordinator活动，收尾后消失。

### S1：独立Oracle，480,000 bytes，SHA `cd2a19bc10da…`

|指标 ms|min|median|p95|max|
|---|---:|---:|---:|---:|
|launcher latency|0|15|93|93|
|first chunk from call|421|437.5|531|531|
|first chunk from return|421|429.5|453|453|
|first 1s PCM ready from call|531|562.5|672|672|
|full drain to terminal|765|797|937|937|

10轮peak buffer均6400bytes（快读消费；cap384000没有接近）；Worker采样平均单核CPU中位177.456%（约170–187%），OS峰值工作集/RSS采样中位约53.7–54.9MiB（最大约56MiB）；host RSS采样峰约27.3MiB。host CPU包含验证采样器开销，不作独立纯硬件数字。

### S2：phase12 canonical，1,536,000 bytes，SHA `22ec5d2c3e2a…`

|指标 ms|min|median|p95|max|
|---|---:|---:|---:|---:|
|launcher latency|0|15|16|16|
|first chunk from call|312|328|359|359|
|first chunk from return|297|313|359|359|
|first 1s PCM ready from call|453|453.5|500|500|
|full drain to terminal|1484|1539|1578|1578|

10轮peak buffer均6400bytes；Worker平均单核CPU中位201.525%（约177–217%），OS峰值工作集/RSS采样中位约85.5MiB（最大约86MiB）；host RSS采样峰约27.4MiB。没有用fast-drain数字冒充实时播放性能。

## 3. phase12实时消费（通过）

配置显式：`prebuffer_target_bytes=96000, bytes_per_second=192000, max_buffer_bytes=384000, request_chunk_bytes=32768, sample_interval_ms=100, prebuffer_timeout_ms=20000`，monotonic时钟/P0同一计时器；资源采样50ms。无欠载、完整SHA exact、Worker最终COMPLETED、无残留。

|指标|S1 phase12派生|S2 phase12|
|---|---:|---:|
|PCM bytes / SHA|1536000 / `22ec5d2c…`|1536000 / `22ec5d2c…`|
|实际预缓冲门槛|96000|96000|
|达到时buffered bytes|96000|96000|
|prebuffer_wait_ms|344|390|
|首次starvation|无|无|
|欠载事件/peak deficit/累计|0 / 0 / 0|0 / 0 / 0|
|final deficit / expected后starvation|0 / 0|0 / 0|
|core peak buffer|384000（=cap）|384000（=cap）|
|worker PID / rc / Consumer rc|26656 / 0 / 0|26888 / 0 / 0|
|Worker CPU采样（单核平均）|21.888%，1.375 CPU-s/6.282s alive采样窗|27.161%，1.71875 CPU-s/6.328s|
|Worker RSS sampled peak / OS peak|113.816 /114.07MiB|137.832 /138.762MiB|
|Worker OS线程max / Handle max|42 /17812|112 /27163|
|最后alive采样偏移|6344ms|6343ms|
|Host CPU采样均值|15.282%，1.265625 CPU-s/8.282s|17.351%，1.453125 CPU-s/8.375s|
|Host RSS start→end / peak|25.223→25.5 /26.492MiB|25.555→25.625 /26.562MiB|
|Host OS线程范围 / Handle范围|4–7 /165–173|4–7 /171–179|
|清理|COMPLETED flags全真；worker_exited/reader_exited/pipe/lease cleanup；rc0；线程[]；lease=false|同左|

实时消费耗时约8.34–8.39s（含预缓冲等待）；没有把预缓冲等待计入starvation。Worker在约6.34s后已退出，host剩余期间继续按实时时钟排空，协调器最后完成验证。

## 4. bench300完整实时消费（失败项）

真实bench300，S2，PCM 57,600,000bytes，完整消费耗时调用到close **300750ms**；1×192000B/s，prebuffer96000，cap384000，chunk32768，sample_interval100ms，prebuffer_timeout30000ms，资源采样0.5s。

### 通过的正确性/资源部分

- 实际consumed=57,600,000，SHA `32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10` exact。
- core：COMPLETED；delivered==consumed==expected；worker PID29280；worker rc0；Consumer rc0/stop；worker_exited/reader_exited/pipe_closed/lease_cleanup_ok/worker_cleanup_verified全true；forced=false；cleanup_error=null。
- core peak buffer=384000=cap；最终planned=actual=57600000，final deficit0；expected后starvation0。
- 579个采样、574个worker-alive样本，间隔0.5s；最后alive偏移298422ms，随后观测exit_code0，资源采样未把已退出进程的0 RSS错误标alive。
- Worker：CPU采样delta3.34375 CPU-s /298.329s（单核平均1.121%）；OS峰值工作集最后alive采样210.184MiB，采样工作集峰209.504MiB，最后alive203.141MiB；OS线程峰128，Handle峰29934。
- Host：CPU delta14.34375 CPU-s /300.657s（单核平均4.771%）；RSS start25.504→end25.695MiB，采样峰26.598MiB；OS线程3–7，Handle165–173。最终PCM线程[]、lease不存在。未出现先前验证器原始事件积累导致的host RSS假增长。

### 失败事实：播放后一次欠载

- 实际生效预缓冲96000，等待750ms，达到时buffer96000；预缓冲等待没有计starvation。
- P0 harness记录：`first_starvation_offset_ms=1343`，区间1343–1359ms，持续16ms，`peak_deficit_bytes=2880`，`cumulative_deficit_byte_ms=67680`，1个事件，最终deficit0。
- 即播放时钟开始约1.343s后，真实读取在应消费时没有足够PCM；deficit累计后又回落。PCM最终全量完整不能抹去该实时欠载。
- 退出标准明确要求bench300“无starvation”；因此**Stage S判未通过**。未降低门槛、未忽略该事件、未补生产缓存/预缓冲策略、未重跑挑选通过结果。没有进入2–3轮连续soak或Stage C预览并发。

## 5. 验证器问题与修正（非生产问题）

开发中首次bench300运行及采样暴露了验证器自身两处问题：

1. 已退出但Popen尚未完全回收时OpenProcess仍可查询，采样器曾把0 RSS/0线程的worker标为alive；已加入`GetExitCodeProcess != STILL_ACTIVE`判定，最终证据574/579 alive、之后明确exit_code0。没有生产缺陷或修改。
2. P0 harness在300s保存全部约2万条samples/chunk事件，造成host RSS测量包含验证器自增长；为Stage S增加`record_raw_events=False`（P0默认仍true，P0 58 passed），最终host RSS约25.5→25.7MiB，不再有12MB验证器增长。生产模块未改。

这两项意味着早期探索性长跑不能作为通过证据；最终失败证据是修正测量后的有效运行。未用验证器问题掩盖实际欠载。

## 6. 未覆盖/停止点

- Stage S整体未通过；bench300首轮有效完整实时验收因欠载失败，未做第2–3轮连续长流，不能声称RSS长期无增长。
- 未做bench300 S1长流、Seek风暴、旧WAV cold/warm对照、真实视频预览FPS/GUI心跳并发（Stage C/F）。
- 无实际出声/Feeder/TimelineWindow/UI/正式播放接入，不宣称用户体验改善。
- 资源CPU为采样增量的观测值：worker可能在两采样间退出，尾部小于采样间隔部分可能未被计入；host CPU包含验证采样器开销；RSS为采样值/最后alive OS峰。没有把这些数字包装成硬实时保证。
- 失败发生在真实bench300独立流实时消费；不是视频预览并发结果。修复/优化需另行设计审查和验证，本轮没有自行修补生产。

**Stage S结论：fast-drain与phase12 realtime通过；bench300长流正确性/清理通过但实时欠载→整体未通过。停止在Stage S，等待针对该失败证据的决策。**
