# Phase 1.8.4-7C-3 / Stage S.5 / G2 — 真实阻塞 PCM 读取验证

## 0. 状态

**G2验证层完成：真实`PCMChunkReader.read_chunk()`阻塞continuation已接入验证adapter；真实S1/S2各3个fresh Handle全部实际进入Condition.wait，PCM完整/SHA一致/资源释放正常。等待独立审查，不进入G3。**

- 基准HEAD `d668280`。只改验证模块、独立验证脚本、测试/test helper、报告/证据/README。
- 未修改生产`pcm_stream.py`/worker、MLT Builder/Compiler、UI/Feeder、正式播放、buffer cap/read chunk/prebuffer/priority/P0 harness/benchmark。
- 未跑300秒、Stage C、G3，未接正式播放/门禁。
- 定向：**101 passed in1.23s**；全量：**401 passed in109.30s**，本次无原生异常。
- 真实S1/S2结果分别统计，不互相替代；正常96k prebuffer**没有评估**（见§4）。

证据：

- [G2真实阻塞证据](evidence/phase1847c3_s5_g2_real_blocking.json)：SHA-256 `95db6e51d56c59bef318c280f88f82873c7f216c2cd3e570c99abee1c7b1629f`
- [G2检查索引](evidence/phase1847c3_s5_g2_checks.json)：SHA-256 `71fbebaccf3744c0706b0fa566b4fdefcbcb25de1f0a98b03471e4ff5ce30a7d`
- G1/G1.1原证据和旧Stage S失败证据均未覆盖/改写。

## 1. 修改与diff概览

- `scripts/underrun_v2.py`
  - 新增`BlockingReadResult(data, probe, used_blocking_continuation, call_return_ns)`。
  - 新增`BlockingProductionReaderAdapter.read_chunk(...)`。
  - 新增`ConditionWaitObserver`：仅验证用的真实Condition实例`wait`委托包装/计数，可restore；不是生产hook或精确OS唤醒时钟。
- `scripts/verify_phase1847c3_stage_s5_g2.py`（新增独立G2脚本）
  - 真实S1 audio-only＋S2 video-placeholder各3个fresh Handle；每epoch用阻塞adapter读取，记录Probe/分类/清理。
- `tests/test_phase1847c3_s5_g2_blocking.py`（新增7项控制测试）
  - 真实生产Handle/Reader/线程/Condition，可控pipe交接覆盖实际wait后的bytes/timeout/EOF/failure/cancel、计数不一致、错线程、已就绪非阻塞路径。
- `tests/pcm_stream_g1_worker.py`（测试helper）
  - 增加`later`延迟发出、`hold_fail`（真实等待后失败）、`hold_eof`（发完PCM并真正关闭pipe写端但暂不exit，以便真实等待终态）；修复测试命令文件claim先原子`os.replace`再读取，消除suite组合下的test-only race。
- 新报告/新G2证据/检查索引；`pytest-summary.txt`与README更新。

## 2. 阻塞adapter语义

### 2.1 初始try→释放锁→真实read

`BlockingProductionReaderAdapter.read_chunk(seq, scheduled_due_ns, requested_bytes, timeout)`：

1. 用已实现的真实RLock非阻塞adapter做初始before→`try_read_chunk`→after。
2. 初始try返回bytes/EOF/typed failure/cancel → **非阻塞路径**，`used_blocking_continuation=False`，不调用阻塞read、不产生block字段。
3. 仅初始try为`None`（empty）：
   - 初始before/after已在同一真实`handle._cv`锁下取得，Probe的`lock_before..lock_release_boundary_before_exit_ns`保留初始try。
   - 退出真实锁；**不持锁等待**。
   - 同一consumer线程调用真实公共`reader.read_chunk(max_bytes=requested, timeout=timeout)`；其内部`Condition.wait`自行释放/重获RLock。
4. 公共`read_chunk`返回或抛出typed异常后（此时生产方法已退出其with锁）记录`blocking_end_ns`。
5. 重新获取**同一把真实cv**，快照`after_block`和consumer owner；退出后再确认不持锁。
6. 计算并检查：
   - `after_block.X == after.X + block_returned_bytes`
   - `after_block.Y >= after.Y`
   - `after_block.Y == after_block.X + after_block.B`
   - after_block同一锁owned、owner仍是本consumer线程、锁id未变。
   只有全部证明才`block_snapshot_race_possible=False`；否则为True，不伪造通过。
7. 用模块私有issuer签发**一个完整Probe**：`try_kind="empty"`，block_kind/bytes/after_block填入。caller在adapter退出锁后才`verifier.observe()`。

被测阻塞区间从不标为atomic。`atomic_same_lock`只属于初始empty try；block continuation用`block_*`独立表达。

Block kind：

- `bytes`：返回非空真实bytes，`block_returned_bytes=len(data)`，同一data原样返回caller。
- `eof`：返回`b""`，bytes数0。
- `timeout`：真实`PCMStreamTimeout`，dataNone/0。
- `failure`/`cancelled`：真实typed异常，dataNone/0；其他未知异常不吞、原样传播。

### 2.2 时间语义

- 所有Probe/verifier/诊断记录使用S3-limited候选`time.perf_counter_ns`；G2脚本/验证层不把monotonic_ns作为事件时间。
- `read_chunk(timeout=...)`内部用于deadline的Python monotonic仅用于生产超时行为，不写入verifier事件时间，也不与perf相减。
- `scheduled_due_ns`由原`t_play + ceil((consumed+requested)/RATE)`独立算出并保持，不被call_start/clock覆盖。
- `blocking_start_ns`是初始锁已退出、准备调用公共`read_chunk`之前的API调用边界采样。
- `blocking_end_ns`是公共`read_chunk`返回/抛出typed异常之后、重新拿锁取after_block之前的API返回边界采样。
- `call_return_ns`是adapter完成after_block/Probe后返回caller前的采样；脚本另记外部`call_start_ns/call_return_ns/read_duration_ns/call_late_ns`。
- **blocking_start/end不是Condition.wait内部精确release/wakeup时间，也不是OS唤醒时刻。**
- 验证用`ConditionWaitObserver`只用于独立统计“Python层实际进入wait次数”。它包装真实Condition实例的wait、委托原wait并restore，会增加验证扰动；其entered/returned/t持续仅作诊断，不喂给verifier事件时间、不冒充OS精确唤醒。

### 2.3 真实首请求样本（perf_counter_ns）

|字段|S1 epoch0首请求|S2 epoch0首请求|
|---|---:|---:|
|scheduled_due_ns|65,196,391,375,634|65,199,446,036,134|
|call_start_ns|65,196,391,461,300|65,199,446,114,900|
|lock_acquired_ns|65,196,391,467,800|65,199,446,119,800|
|try_completed_ns|65,196,391,485,900|65,199,446,133,400|
|lock_release_boundary_before_exit_ns|65,196,391,486,100|65,199,446,133,700|
|blocking_start_ns|65,196,391,502,400|65,199,446,148,600|
|blocking_end_ns|65,196,636,431,100|65,199,757,572,700|
|call_return_ns（adapter外）|65,196,636,487,100|65,199,757,629,400|
|call_late_ns|85,666|78,766|
|read_duration_ns|245,025,800|311,514,500|
|block_returned_bytes|4|4|
|before→after|0/0/0→0/0/0|0/0/0→0/0/0|
|after_block|4/6400/6396，streaming|4/6400/6396，streaming|

独立wait observer（诊断，不是Probe时间）：

- S1首请求wrapper进入/返回dur=`244,888,200ns`。
- S2首请求wrapper进入/返回dur=`311,386,900ns`。
- 两者均看到初始empty、真实阻塞后bytes4、after_block relation成立、race=False。

## 3. 真实MLT S1/S2 epoch结果

配置与G1相同S1/S2真实MLT Builder：`PCMStreamConfig(max_buffer_bytes=384000, read_chunk_bytes=32768)`，30帧/48kHz/192000 PCM bytes。S2使用真实生成的30帧black 32×32 H.264视频素材作视频轨道/placeholder。

### 3.1 每epoch统计

|graph kind|cycle|worker PID|PCM bytes/SHA|blocking continuations|实际wait probe数|wait calls|final status|instrumentation errors|ring events/drop|
|---|---:|---:|---|---:|---:|---:|---|---:|---|
|S1 audio-only|0|33848|192000/一致|3|3|3|FAIL_SUPPLY|[]|11/0|
|S1 audio-only|1|29620|192000/一致|4|4|4|FAIL_SUPPLY|[]|12/0|
|S1 audio-only|2|34072|192000/一致|3|3|3|FAIL_SUPPLY|[]|11/0|
|S2 video-placeholder|0|14104|192000/一致|5|5|5|FAIL_SUPPLY|[]|13/0|
|S2 video-placeholder|1|23080|192000/一致|6|6|6|FAIL_SUPPLY|[]|13/0|
|S2 video-placeholder|2|27032|192000/一致|5|5|5|FAIL_SUPPLY|[]|13/0|

- **6/6首个请求均实际进入真实Condition.wait**；`first_request_blocked_by_epoch`全true。
- S1 actual blocking continuations=**10**（3+4+3）；S2=**16**（5+6+5）；合计**26**。
- 这26次blocking continuations每次都观测到1次Python-level Condition.wait，wait calls合计26；不是仅“原始empty就自称阻塞”。
- 全部返回实际bytes；blocking返回大小只观察到4或6400bytes（4是首个完整小请求；6400是request32768后的partial返回）；无blocking timeout/failure/cancel发生于这些健康真实轮，由§4受控测试覆盖。
- 非阻塞路径：S1有18个full＋3个partial；S2有15个full＋5个partial；连同blocking共67个Probe。初始已就绪的数据走非阻塞，不伪算blocking。
- 每epoch中after_block约束逐Probe检查通过；所有blocking Probe `block_snapshot_race_possible=False`、attested、atomic初始try、owner正确。
- 首轮等待范围：S1 `237.036–275.009ms`，S2 `311.387–330.103ms`；其它等待约1.3–4.2ms。全部wait durations的median=`3.414ms`、min=`1.268ms`、max=`330.103ms`（Python wrapper诊断样本）。

### 3.2 PCM/worker/资源完整性

- S1/S2 **6/6** `data_bytes=192000`，SHA-256：
  `0ce9e98472cf2a08615e645e0fc44ffb2f527791e34ce0e05b560275173e0af7`与独立tone oracle一致。
- 每epoch core `state=completed,outcome=completed,delivered=consumed=expected=192000,discarded=0,observed_excess=0`。
- 每epoch `consumer_run_rc=0,worker_returncode=0,consumer_stop_called=True,worker_cleanup_verified=True,lease_cleanup_ok=True,worker_exited=True,reader_exited=True,pipe_closed=True`。
- handle.closed；reader/coordinator thread不存活；lease不存在；无残留PCM线程/worker/进程/lease。

PCM读取outcome完整/正确不等于分类PASS。以下§5解释真实FAIL_SUPPLY。

## 4. 受控真实Handle负向测试（7项）

测试使用真实生产`PCMStreamHandle/PCMChunkReader/Condition`，通过测试helper控制pipe/终止时序。测试里的verifier采用**合成all-due playing setup**，只用于验证Probe分类，不用于真实时基/预缓冲证据。

1. **empty→blocking bytes**：初始快照/after为0/0/0，真实`cv.wait`计数≥1；request4096阻塞返回2304真实PATTERN字节；after_block 2304/2304/0；约束全部成立、race=False；observe释锁后；classified SUPPLY_SHORTFALL/FAIL_CORE（驱动随后取消），不INVALID。
2. **empty→timeout**：真实read_chunk timeout抛出→Probe block_kind timeout/0 bytes，after_block一致，race=False；verifier CLASS SUPPLY_SHORTFALL timeout True/FAIL_CORE；随后stop确认CANCELLED及资源/线程/lease全部释放。
3. **empty→failure**：真实阻塞在Condition.wait后，helper令worker失败→read_chunk抛PCMStreamFailure，Probe block_kind failure/0 bytes/after_block failed；verifier有`BLOCK_FAILURE`，no instrumentation error；cleanup正常。
4. **empty→cancelled**：同一真实consumer在wait中，另一线程调用真实`stop`→read_chunk抛PCMStreamCancelled，Probe block_kind cancelled/after_block cancelled；verifier有`BLOCK_CANCELLED`，no instrumentation error；资源释放正常。
5. **empty→EOF**：helper发完全部12800 bytes并关闭pipe写端但延迟exit；消费全部后真实状态SOURCE_EOF/空buffer，真实read_chunk进入wait直至coordinator normal finalize；Probe block_kind eof/data=`b""`/after_block completed12800/12800/0；实际wait≥1；normal completed core/cleanup正确。正常终态EOF本身是core证据，不作为仍到期DemandProbe喂正常verifier。另用同一真实Probe、将预期故意设为多4bytes以验证early-EOF分类：verifier不INVALID，而是`EARLY_EOF_DURING_BLOCK`的CORE_FAILURE（final FAIL_CORE）；该预期不匹配仅用于负向分类，不是正常core结论。
6. **blocking返回后after_block不一致**：验证fault injection让after_block.X/Y各多4但保持Y=X+B；adapter将`block_snapshot_race_possible=True`，attested/atomic初始try仍保留；verifier返回INSTRUMENTATION_INVALID/`BLOCK_SNAPSHOT_INCONSISTENT`，不PASS。
7. **错误consumer线程**：主线程已claim后另一线程调用adapter，真实`_claim`抛`PCMStreamConsumerOwnershipError`，不被adapter吞；owner仍主线程、无持有锁、无数据改动；随后正常清理。

另覆盖**初始try已就绪**：实际emit2304后adapter走partial非阻塞路径，`used_blocking_continuation=False`, blocking_start/end None, wait observer count=0，不误计阻塞成功。

## 5. 真实分类结果和解释（未调阈值）

**6/6真实epoch为`FAIL_SUPPLY`、passed=False、instrumentation_errors=[]、ring_dropped=0，不是PASS。**

- 每epoch findings数：S1 `10,11,10`；S2 `12,12,12`。
- 首请求（seq1）初始try empty后实际阻塞并最终完整返回4bytes；仍保留一条SUPPLY_SHORTFALL——初始empty demand的短期缺口不能因block随后补齐而抹掉。其后多个request32768在真实wait后只返回6400bytes，供应缺口真实保留。
- 启动阶段无正常96k prebuffer，读取按最小4byte需求立即启动；若干非阻塞partial或WAKE_OR_SERVICE_LATE也如实记录。后续恢复full/later_full，不删除早先findings。
- 这些是真实MLT在该**故意绕过prebuffer的阻塞adapter smoke条件**下的测量分类，不是生产正常预缓冲体验，不是Stage S实时验收。没有改verifier阈值/预缓冲/读取策略以换PASS。
- 本G2证明“真实空buffer→真实阻塞→真实bytes→一致证据→确定分类”的机制，不证明无扰动或低开销。

## 6. 时钟、预缓冲与未验证边界

- 所有事件/诊断/wait-wrapper clock取同一S3候选`perf_counter_ns`；生产read_chunk timeout内部monotonic秒仅用于超时功能，未混入事件时间。
- **正常96k prebuffer未评估**：为了立即首读，verifier用`prebuffer_target=4`、`start_play(t_play=t_handle_return,buffered_bytes=4)`进入playing状态；`prebuffer_evaluated=False`在每epoch证据标出。仅用于blocking adapter smoke，不是prebuffer/实时验收。
- `ConditionWaitObserver`是验证期实例wrapper，会加少量Python开销，短时真实轮结果可能受此影响；只用于实际wait计数/诊断，不能冒充精确OS release/wake。
- 真实健康S1/S2轮未出现blocking timeout/failure/cancel；这些由受控真实Handle测试覆盖，不能称真实MLT时序已覆盖。
- 失败/取消且已有buffer被discard后的计数不一致未验证；block continuation中生产内部更精细的wait spin/唤醒语义未测；无生产hook。
- 无正常prebuffer实时harness、无300秒、无Stage C/G3/正式播放/门禁、无零扰动结论。G2完成即暂停待审。

## 7. 测试/生产hash

- 定向：`101 passed in1.23s`（原94＋G2 7）。
- 全量：`401 passed in109.30s`。
- 生产hash：
  - `pcm_stream.py` `342cf98757dcb23becbbd1024939d6d370a9fff228c08b50fb99aeca1905aca5`
  - `pcm_stream_worker.py` `7205b4a7052f3fa159f970853a5d11bed4e9400f2f3434a8e74c83a703dd263e`
  - `realtime_consumption_harness.py` `ba805418a7da88d99c6e8dd46a7ac0baa5fe4f1124db14974376e8042ce07e01`
- 生产文件与进入G2前相同；未修改任何禁止范围。

**G2交付完成，暂停等待独立审查；不自动进入G3。**
