# Phase 1.8.4-7C-3 / Stage S.5 / G1 — 真实 PCM Handle 非阻塞探针验证

## 0. 状态与范围

**G1验证层实现及证据交付完成，等待独立审查；不自行宣布G1/G2通过，不继续G2。**

- 基准HEAD `590fde3`。仅修改验证模块`underrun_v2.py`、新增G1测试/测试helper/独立验证脚本、报告与证据；README标记最新。
- 未修改生产`pcm_stream.py`/worker、MLT Builder/Compiler、PCM播放链、UI/Feeder、buffer容量、read chunk、线程优先级、调度策略、P0 harness或benchmark脚本。
- 未运行300秒、Stage C、真实播放接入或生产门禁；未宣称零扰动。
- 定向：**91 passed in0.60s**（原S4 89项保持＋2项G1真实Handle测试函数）。
- 全量：**391 passed in112.07s**，本次无原生异常。
- 真实MLT证据：短时S1 audio-only，3轮×3模式=9个fresh真实Handle；全部正常完成/PCM一致/cleanup正常。**真实enabled分类为NOT_PASS_CONSUMER，而非PASS；这不是阻塞读取或实时验收。**

证据：

- [G1真实Handle结果 JSON](evidence/phase1847c3_s5_g1_real_handle.json)：SHA-256 `9b418fcd2f2283536a54241b0b9230ff0ea6770077aa66fb9d80b6c4cb74dd16`
- [G1检查索引 JSON](evidence/phase1847c3_s5_g1_checks.json)：SHA-256 `1c647008f6cc795686374cfaf25722059058958614406676a066a6cd336c5264`
- `underrun_v2.py`最终SHA-256 `0406c086f144650757909657ec782e081234ca0552f6875b0e11e2465ab598d6`；生产`pcm_stream.py`保持`342cf987…`、worker保持`7205b4a7…`。

## 1. 验证层实现：返回真实bytes的非阻塞adapter

在`underrun_v2.py`新增：

- `NonBlockingReadResult(data: bytes|None, probe: DemandProbe)`
- `NonBlockingProductionReaderAdapter(handle, clock).try_read(seq, *, scheduled_due_ns, requested_bytes)`

它不是继承旧adapter，避免暴露会把读取bytes丢掉的旧`probe()`入口。旧S4测试adapter/API保持不动。

一次`try_read`：

1. 记录`lock_before`，`with handle._cv`取得真实handle现有Condition RLock。
2. 锁内确认`_is_owned`，记录实际`_consumer_owner`、`lock_acquired`和before Counters：
   `X=_consumed,Y=_delivered,B=len(_buffer),state=state.value`。
3. 锁内重入调用真实公共`reader.try_read_chunk(max_bytes=request)`。
4. 将实际返回bytes保存在结果中；不复制/改造PCM内容，不二次读取。
5. 锁内after Counters、owner、owned、try_completed/lock_released。
6. 退出Condition，确认锁不再由本线程持有；only trusted module私有issuer mint DemandProbe。
7. 返回`data＋probe`；调用者/脚本在**锁已释放后**才调用`verifier.observe(probe)`。

返回值形状：

- 非空bytes且len==request → `try_kind="full"`，data即这些bytes。
- 非空bytes且len<request → `partial`。
- 无缓冲且非阻塞try返回None → `empty`，data=None。
- 真实completed EOF返回`b""` → `eof`，data就是`b""`，不是None。
- 真实`PCMStreamFailure`/`PCMStreamCancelled` →分别`failure`/`cancelled`，data=None；其他未知异常不吞。

`atomic_same_lock`仅来自真实before/after锁owned检查；`consumer_owner_ok`还要求同一consumer线程、owner从None/本线程变为本线程。`lock_identity=id(真实handle._cv)`。不是fixture常量。

## 2. 实际生产Handle＋可控pipe交接测试

测试用真实生产`PCMStreamHandle`、`PCMChunkReader`、真实reader/coordinator线程和真实`Condition(threading.RLock())`。仅通过测试专用`_worker_command`重定向至[`pcm_stream_g1_worker.py`](../tests/pcm_stream_g1_worker.py)，让pipe字节按命令到达；生产代码未改。该测试是**可控worker交接**，真实MLT脚本见§3。

`tests/test_phase1847c3_s5_g1_real_handle.py`验证全部状态（用同一真实Handle、同一RLock、同一consumer线程）：

|步骤|真实bytes/返回|before X/Y/B/state|after X/Y/B/state|
|---|---|---|---|
|partial request4096|data=`PATTERN[:2304]`，2304bytes|0/2304/2304/streaming|2304/2304/0/streaming|
|空缓冲 request4096|data=None，empty|2304/2304/0/streaming|同before|
|full request4096|data=`PATTERN[2304:6400]`|2304/6400/4096/streaming|6400/6400/0/streaming|
|full request4096|data=`PATTERN[6400:10496]`|6400/12800/6400/streaming|10496/12800/2304/streaming|
|full request2304|data=`PATTERN[10496:12800]`|10496/12800/2304/streaming|12800/12800/0/streaming|
|completed terminal request4|data=`b""`，eof|12800/12800/0/completed|同before|

- 把所有非空data按读取顺序拼接，**逐字节等于**测试生成的12800-byte PATTERN；长度12800、SHA-256匹配。没有把adapter取走的bytes丢弃，也没有重复/漏读。
- 活动态每个before/after均验证`Y == X+B`；实际移除bytes数等于after.X-before.X。
- 每个真实probe都`attested=True`、`atomic_same_lock=True`、`consumer_owner_ok=True`、lock identity=`id(h._cv)`、同一真实锁owned before/after、无race flag。
- 每次`try_read`返回后、调用`observe`前断言`not h._cv._is_owned()`且当前线程==handle consumer owner；`observe`后再次确认仍未持锁。
- 此受控状态序列的verifier结果为FAIL_SUPPLY、不INSTRUMENTATION_INVALID：partial/empty被明确分类为supply findings，不隐藏。
- `dataclasses.replace`后的Probe仍`attested=False`，只有可信adapter minted对象有效。

### 终态与边界

- 正常COMPLETED：真实try返回`b""`，counters一致，adapter Probe `eof`、attested、同锁；**它是core终态证据，不再作为仍到期的DemandProbe送入observe**（那会错误地成为REQUESTED_BYTES_EXCEED_DUE）。驱动以真实core `finish(completed)`封口。
- 空内容型终态失败（`PCMStreamFailure`）→Probe `failure`，dataNone，before/after为0/0/0/failed，无未知异常。
- 无数据取消（`PCMStreamCancelled`）→Probe `cancelled`，dataNone，before/after为0/0/0/cancelled，无未知异常。
- **未验证**：失败/取消时已有buffer被discard后的场景（`Y!=X+B`，前阶段设计已知不能用普通Counters归因）；不在此G1伪造通过。

## 3. 真实MLT S1短时非阻塞Handle证据

独立脚本[`verify_phase1847c3_stage_s5_g1.py`](../scripts/verify_phase1847c3_stage_s5_g1.py)真实调用`AudioExportSession.start_pcm_stream`，使用生产S1 audio-only MLT worker和真实`PCMStreamHandle`，短时30帧/48kHz/1s PCM（192000bytes）。没有修改生产worker/graph/handle。

- 验证配置：`PCMStreamConfig(max_buffer_bytes=384000, read_chunk_bytes=32768)`，prebuffer96000。
- 使用S3-limited候选`perf_counter_ns`作为验证驱动/Probe时钟，不是生产时基；未改P0 monotonic harness。
- 驱动故意只调用非阻塞adapter，按计划时间做pacing；它不等价于`read_chunk`阻塞等待/调度，不宣称时序等价。
- 每模式3个fresh epoch：`plain_try`（直接非阻塞try，无探针）、`adapter_disabled`（adapter取证据但不调用verifier）、`adapter_enabled`（adapter＋observe）。

结果：

- **9/9 epochs** core `COMPLETED`、worker rc0、consumer_run_rc0、worker_cleanup_verified、lease cleanup、reader/coordinator已退出、无残留PCM线程。
- **9/9** raw PCM `192000bytes`、SHA-256 `0ce9e98472cf2a08615e645e0fc44ffb2f527791e34ce0e05b560275173e0af7`等于独立合成tone oracle；DELIVERED=CONSUMED=EXPECTED=192000、discarded0、observed_excess0。
- enabled3轮×6=18个真实DemandProbe全部`full`、`attested=True`、`atomic_same_lock=True`、`consumer_owner_ok=True`、同一epoch真实RLock id；每个Probe before/after满足`Y=X+B`，实际返回32768×5＋28160bytes。
- 每轮真实`handle._cv._lock`类型为`RLock`；调用线程是唯一consumer owner；每Probe `observe`前/后`_cv._is_owned()`均为False，证据JSON累计`observed_only_after_unlock=18`。
- enabled ring每轮9事件（prebuffer_begin、prebuffer_sample、play_start、6 demand），`ring_dropped=0`、无instrumentation errors。
- **分类结果：18/18 enabled真实非阻塞轮均为NOT_PASS_CONSUMER，findings每轮6条`WAKE_OR_SERVICE_LATE`，无INSTRUMENTATION_INVALID、无SUPPLY_SHORTFALL。** 这符合本轮的非阻塞到期点try/服务耗时跨计划情形，是验证器实际分类；没有为了得到PASS去调整时钟/门槛。因此不能把本G1称作实时PASS或Stage S通过。
- completed后终态`adapter.try_read(4)`返回`b""`、eof、attested、atomic、before/after[192000,192000,0,completed]；明确标记`observed_as_demand=False`，只作core终态证据。
- 真实MLT本轮只观察到full reads（buffer已有全部/大量数据）；partial/empty/eof/failure/cancel由§2真实Handle可控worker测试验证，不能声称真实MLT运行覆盖这些时序。

## 4. 真实路径基础耗时对照

3个fresh真实Handle epochs/模式，每epoch6 probes，共18 probes/mode。`try_call`=plain直接try或adapter try_read；`observe`单列。属于短时有界基础对照，不是生产性能验收。

|模式|n|try_call中位（min–max）|observe中位（min–max）|
|---|---:|---:|---:|
|plain_try直读无探针|18|**58.60µs（46.80–102.40）**|—|
|adapter_disabled取Probe、不调用observe|18|**94.35µs（77.10–122.70）**|—|
|adapter_enabled取Probe＋observe|18|**97.90µs（78.20–171.00）**|**71.20µs（54.40–104.80）**|

- 对照是短时真实Handle，不是S4内存基准。adapter采集使try_call中位比plain直读多约35.75µs；enabled还额外承担71.2µs observe（两项分开量，不能简单称总增量为精确和）。
- S4 fake-clock约30.38µs/probe不能代表真实路径；这里真实observe中位71.2µs受进程/锁/GC与短样本影响，仅作数量级基础证据。
- 各模式prebuffer wait约0.26–0.29s，prebuffer到data约1.0004–1.0008s；9轮输出/SHA一致。时序相近不能证明扰动为零，未做严格统计/大样本。
- 没改调度、buffer cap、read chunk、线程优先级；adapter确实增加锁内快照/时钟与消费者CPU工作，扰动需独立审查/G2配对测量。

## 5. 回归、范围核对与未验证边界

- 原S4 89项全部保持；定向G1：**91 passed in0.60s**；全量：**391 passed in112.07s**。
- 新测试使用真实生产Handle（可控pipe worker交接）；独立脚本使用真实MLT S1 audio-only worker，二者都无生产代码修改，生产文件hash未变。
- 未修改正式播放链路、MLT/Worker/Reader、PCM Worker、Feeder、UI、P0 harness、benchmark脚本、priority/cap/prebuffer。
- **未验证：**
  - 阻塞`read_chunk`的`cv.wait`释放/重获锁、真实阻塞续接、超时/唤醒映射（G2才讨论）。
  - 真实MLT S2 video-placeholder graph；本轮只跑S1。
  - 真实MLT中partial/empty/供应缺口；仅可控实际Handle测试覆盖。
  - 失败/取消且已有buffer被discard后的Probe归因；不把终态discard硬当Y=X+B。
  - 真实播放调度/Formal playback、300秒、Stage C、生产门禁、零/低扰动结论。
- G1交付完成即暂停，不开始G2，不运行300秒。是否通过由独立审查决定。
