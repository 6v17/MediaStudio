# Phase 1.8.4-7C-3 / Stage S.5 / G3 — 配对扰动测量

## 0. 状态与结论

**G3短时真实配对测量完成：S1/S2各6个fresh Handle/组，共36个Handle全部完整成功、PCM/SHA正确、资源清理通过，无G3失败/超时/异常样本。验证层成本可直接测得：adapter采集约+43–48µs/read，enabled observe约57–59µs/read（约+1.29–1.32ms/20-read epoch，C−B六对全正）；短测的进程CPU/RSS/线程/handle未出现稳定一致增量，但不能据此声称零影响。**

- 基准HEAD `200adcc`。只新增独立G3脚本、原始JSON证据、检查索引、报告并更新README/pytest摘要；未改验证器/生产代码/阈值。
- 未修改生产PCM/Reader/Worker、MLT Builder/Compiler、UI/Feeder、P0 harness、buffer cap/read chunk/prebuffer/priority/scheduling。
- 未跑300秒、未进Stage C/G4、未接正式播放/门禁；不宣称零扰动。
- G3测量：**36/36 epochs ok、720次真实read全成功、0 timeout**；每组graph 120 reads，每epoch固定20次full/bytes。
- 全量最终：**423 passed in110.05s**；中间全量两次外部/原生瞬时失败如实记录于§6。
- 建议：**值得继续进入独立审查/按需优化测量方法，但当前不足以自动进入300秒或正式集成。**

证据：

- [G3原始配对JSON](evidence/phase1847c3_s5_g3_paired_perturbation.json)：1,312,267 bytes；SHA-256 `61b36b1e7bdf7f1c65cc27eca74ca53ac5d1be27c992dec2d41be15b4fc78fa0`
- [G3检查索引](evidence/phase1847c3_s5_g3_checks.json)：SHA-256 `4c6b64e47fd09d598157bcf4de9b310a26fba8f857273736e8ca00084425c1c3`
- G2/G2.1/G2.2/G2.3原始证据未改；生产hash见§7。

## 1. 实验设计

脚本：[`verify_phase1847c3_stage_s5_g3.py`](../scripts/verify_phase1847c3_stage_s5_g3.py)。

|组|读取路径|
|---|---|
|A plain|真实`handle.reader.read_chunk(max_bytes, timeout)`，不构造Probe/verifier|
|B adapter_disabled|真实`BlockingProductionReaderAdapter` + 真实`RTUnderrunV2Verifier(telemetry_enabled=False)`；调用`observe`为no-op|
|C adapter_enabled|相同adapter/verifier，`telemetry_enabled=True`，真实`observe`与ring事件记录|

- 每graph（真实S1 audio-only、真实S2 video-placeholder）每组**6个fresh Handle epoch**，总36个；36个worker PID全部唯一。
- 同一WAV tone/video素材、项目/配置/消费计划；`PCMStreamConfig(max_buffer_bytes=384000, read_chunk_bytes=32768)`，`prebuffer_target=96000`，`sample_interval=50ms`。
- counterbalanced顺序为六行Latin permutations，各组在每个位置恰出现2次；S1/S2执行顺序每cycle交替反转以减小时段偏差。
- 所有事件/read/observe/verifier时间用S3-limited候选`perf_counter_ns`。资源采样器仅用monotonic做自身采样节拍/offset标签，不作为事件时间。
- 正常预缓冲：从真实`handle.reader.buffered_bytes`轮询到≥96000；实际值写入证据，绝不伪造。B/C禁用 verifier 时也仅用于旁路验证；C调用真实`begin_prebuffer(t_return)`和`prebuffer_sample(t_play,buffered_at_target)`并断言True。
- 消费：t_play后按固定50ms tick消费planned bytes，每tick最多一次读；相同计划三组。此G3测量driver不是完整P0自适应harness，不宣称调度完全等价。
- A/B/C每epoch均做相同周期性buffer采样；资源采样器对三组都运行。G3测量自身有观测扰动。

## 2. 完整性、预缓冲和清理

### 2.1 全部通过

- 36/36 `ok=True`、core COMPLETED、PCM `192000bytes`、SHA全部相同且等于expected。
- 720次真实read全部返回完整请求，**G3中0 timeout、0 exception、0 failed epoch**；每个epoch固定20次请求。
- B/C全部Probe为full；A全部直接返回bytes。正常预缓冲下未发生blocking continuation，因此G3不覆盖wait/blocking成本。
- 36/36 `cleanup_ok=True`、`core_ok=True`、reader/coordinator已退出、worker rc0、pipe关闭、lease不存在、无PCM线程残留。
- C enabled每epoch：ring事件23（3 prebuffer/play＋20 demand）、dropped0、无instrumentation errors。

原始JSON保留每epoch失败字段为空、cleanup/资源逐项及每读事件，未删除任何异常样本（G3没有异常/失败样本）。

### 2.2 实际正常预缓冲

|graph|组|实际buffered@target范围|prebuffer等待中位（6轮）|
|---|---|---|---:|
|S1|A|96000–102400 bytes|275.461ms|
|S1|B|96000–102400|274.980ms|
|S1|C|96000–102400|274.136ms|
|S2|A|96000|375.279ms|
|S2|B|96000|365.100ms|
|S2|C|96000|369.445ms|

- 实际buffered≥96000，非伪造；有些S1轮poll首次观察已102400。
- S1 peak buffer三组均192000；S2 peak buffer随生产时序在约182280–192000之间变化。paired C−B peak buffer中位S1=0、S2=−22bytes，波动不表示固定降低/增加。
- prebuffer等待包含worker启动/填充抖动；C−B配对中位S1+5.12ms、S2+4.20ms，但每对混合正负，不能归因为telemetry固定延迟。

## 3. 读取与observe直接成本

每组graph n=120 reads（6 epochs×20）。read_duration是排除observe的调用计时；C observe另计时。

### 3.1 单次read

|graph|组|read中位µs|min–maxµs|
|---|---|---:|---:|
|S1|A|50.20|34.40–157.20|
|S1|B|94.05|70.50–275.60|
|S1|C|97.10|66.30–232.80|
|S2|A|47.15|32.20–113.00|
|S2|B|92.50|67.00–201.80|
|S2|C|87.85|65.80–242.80|

每cycle成对epoch的read_duration中位差：

- S1 **B−A**：中位**+47.575µs**（6/6为正，范围30.25–49.40）。
- S2 **B−A**：中位**+42.625µs**（6/6为正，范围38.65–52.80）。
- S1 C−A：中位+46.95µs，6/6为正。
- S2 C−A：中位+41.15µs，6/6为正。
- C−B read差混合（S1中位+5.05µs，S2−3.80µs；范围含负）；两组read路径都使用同一adapter，差主要反映运行噪声，不能说enabled让read更快/更慢。

**适配器采集成本：约+43–48µs/read，S1/S2六对方向一致。**

### 3.2 verifier observe（telemetry成本）

|graph|C每次observe中位µs|min–maxµs|C每epoch observe总中位|C−B每epoch总差（6对）|
|---|---:|---:|---:|---:|
|S1|58.75|51.50–187.40|1.35235ms|中位**+1.32305ms**，范围1.2219–1.5008，6/6正|
|S2|57.25|51.10–159.00|1.31450ms|中位**+1.28515ms**，范围1.2249–1.3527，6/6正|

- B disabled的observe是no-op：每次约1.1µs中位，每epoch总22.3–29.3µs；C enabled每epoch总约1.31–1.35ms。
- C每次observe含字段验证、不可变记录序列化、ring append/冻结、分类等；G2.1/2.2/2.3边界门槛均启用。
- **Enabled telemetry的增量observe成本约57–59µs/read、约1.29–1.32ms/20-read epoch**，C−B六对全正。

### 3.3 合计与“是否值得继续”

- Adapter+enabled telemetry的直接consumer-thread计时成本约：
  - read额外约43–48µs，加observe约57–59µs；
  - 合计约**100–107µs/read**相对A的直接读取；
  - 以20 reads/epoch计，约**2.0–2.3ms/1s PCM epoch**的直接计时工作（读路径+observe；不是整机CPU核定值）。
- 在短测固定节拍driver中，这些工作部分被tick间等待吸收；总epoch wall/进程CPU未稳定增加对应毫秒数，不能把直接计时成本与OS CPU简单等同。
- **是否继续：值得进入独立审查，并值得优先研究减少observe/ring分配成本；当前数据没有显示PCM损坏或资源泄漏。但不建议仅凭这份短G3自动开启300秒/正式集成。**

## 4. 进程资源、缓冲与分类

### 4.1 资源采样结果

采样interval50ms、tick粒度约15.625ms；每epoch约1.3–1.4s，n=6/组/graph。详见原JSON `summary_by_kind_group`和每epoch `resources.samples`。

- host CPU delta中位（S1）：A0.3047s、B0.2344s、C0.2656s；S2：A0.3203、B0.2500、C0.3203。B常低于A、C−B配对符号混合，无一致新增顺序。
- worker CPU delta中位（S1）：A0.4453、B0.3984、C0.4453；S2：A0.6719、B0.6094、C0.6328，受MLT启动/负载/采样跨度影响，无稳定C>B。
- host RSS peak sampled中位约27.8–28.2MiB，组间差约0.1–0.2MiB；worker RSS peak sampled S1约48.8–48.9MiB、S2约61.9–62.4MiB，无稳定方向。
- host OS threads max均7；host handles max均178（无泄漏迹象）。worker threads/handles随S2 MLT图变化，组间无稳定方向。
- CPU/RSS分辨率与n不足，不能排除每次~1.3ms observe的CPU成本；也不能把随机RSS抖动当泄漏或零内存成本。只有直接计时结果方向一致可作定量结论。

### 4.2 C真实分类

- S1 C：6/6 `NOT_PASS_CONSUMER`，每epoch20条`WAKE_OR_SERVICE_LATE`（共120），无instrumentation errors、无SUPPLY_SHORTFALL，ring drop0。
- S2 C：6/6 `NOT_PASS_CONSUMER`，每epoch20条`WAKE_OR_SERVICE_LATE`（共120），无instrumentation errors、无SUPPLY_SHORTFALL，ring drop0。
- B：6/6 DISABLED；A：无verifier。
- 正常预缓冲和完整PCM并不能抹掉按固定50ms tick到期/服务迟到分类；G3未调阈值、未追求PASS。C全部读full且无supply finding，这些是消费者迟到类，不是MLT供应不足或PCM损坏。
- G3是测量轮，不把任何C分类当作Stage S验收。

## 5. 测量局限

- 30帧/192000bytes/约1s PCM、每组graph n=6、单机Windows、单一顺序脚本、未pin核、未盲法；counterbalanced降低顺序/漂移偏差但不消除。
- G3使用固定50ms tick、每tick planned bytes的测量driver，不是完整P0自适应harness；三组计划相同，不等价生产正式调度。
- host CPU包含本脚本/资源采样器/内存分配；worker CPU/MLT与其他系统负载混合，50ms采样+15.625ms计时刻度不足以解析预计~1–3ms增量。
- RSS是采样/OS值，非精确分配跟踪；线程/handle最大值只证明本短测无增长/泄漏迹象。
- G3全为正常预缓冲后的full读取，未覆盖blocking wait、timeout、异常/取消的资源成本；那些边界证据在G2/G2.1/G2.2/G2.3。
- 直接用时是单线程consumer路径的短测配对分布，不是整体吞吐/长期p99保证；不宣称零/低扰动。

## 6. 测试和失败样本保留

G3实验本身36/36成功，失败列表为空、无timeout/exception样本；这是原始JSON中的完整样本，不是过滤后只剩成功。

全量测试在大量MLT短测后运行：

1. 第一次：**422 passed,1 failed**。失败为无关真实UI音频监控fixture `test_host_monitor_real_pcm_play_pause_seek_end_and_invalidate`：ffplay audio mixdown worker exited1。单独重跑该测试**1 passed in2.30s**。日志保留`.cache/pytest-phase1847c3-s5-g3-full.log`与retry。
2. 第二次：原生MLT `compiler.close` `int divide by zero`，退出`0xc0000094`，中止不可计通过；留下未跟踪临时lease经核对清理；日志`.cache/pytest-phase1847c3-s5-g3-full-retry.log`。
3. 第三次、最终：**423 passed in110.05s**，日志`.cache/pytest-phase1847c3-s5-g3-full-retry2.log`。

未修改生产/Compiler/阈值掩盖这些失败。

## 7. 范围与hash

- 只新增G3独立脚本、原始证据、检查索引、报告，更新README/pytest摘要；无生产或验证器代码变更，G2/G2.1/G2.2/G2.3原证据不改。
- 生产hash：
  - `pcm_stream.py` `342cf98757dcb23becbbd1024939d6d370a9fff228c08b50fb99aeca1905aca5`
  - `pcm_stream_worker.py` `7205b4a7052f3fa159f970853a5d11bed4e9400f2f3434a8e74c83a703dd263e`
  - `realtime_consumption_harness.py` `ba805418a7da88d99c6e8dd46a7ac0baa5fe4f1124db14974376e8042ce07e01`
  - `underrun_v2.py`仍`9c225f006289ee1cbb214c3876466fd769c54af8ca50f1fe6d263cc823796770`
- `verify_phase1847c3_stage_s5_g3.py` SHA-256 `b73dcee00e76f9c9505d8d58e5d70991c8b1342e8088bbb5fc63857b7666c13a`。

**G3短测完成。建议仅进入独立审查/聚焦降低observe成本；不自动进入300秒验收或正式集成。**
