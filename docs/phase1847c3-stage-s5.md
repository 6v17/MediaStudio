# Phase 1.8.4-7C-3 / Stage S.5 — 真实 PCM 读取链路接入设计审查（只读）

## 0. 范围与结论

**S.5本轮只做接入设计审查：没有改生产/验证源码或测试，没有启动真实 MLT/PCM worker，没有运行300秒或Stage C，也没有确认探针“零扰动”。**

审查对象：HEAD `4bf52c6`的`PCMChunkReader`、`PCMStreamHandle`、真实 worker、现有验证adapter及真实消费harness。

核心结论：

1. 真实`PCMChunkReader`、`_reader_loop`、coordinator共用handle的**一个Condition(RLock)**。真实已签发Probe应从这里获取before/try/after证据。
2. `read_chunk()`空缓冲时会`Condition.wait()`并**释放RLock**。把整个blocking read说成“一个同锁原子try”是错误的；应立即try与blocking continuation分开表达。
3. 现有`ReadOnlyProductionReaderContractAdapter`只能做非阻塞ready-buffer探针，而且**消费了真实bytes却不把bytes返回给调用方**，不能直接替代播放读取。
4. 可行的下一步是**验证专用instrumented read wrapper**：返回真实bytes＋Probe，复用真实handle的现有RLock和公共read API；先短时证明真实计数器/锁/分类，再做配对扰动测量。它仍是侵入式测量，不是生产埋点。
5. 真实harness用`time.monotonic_ns`，验证器用S3受限候选`perf_counter_ns`；不能跨时基混用due/t_play。S.5验证消费/探针必须统一候选钟，原P0 monotonic测量保持不动。
6. 设计上仍需明确处理wait释放锁、timestamp代理、终态discard破坏`Y=X+B`、现有adapter丢弃PCM bytes、prebuffer t_play归属以及pipe/worker证据成本。**这些不能在“接入”时顺手掩盖。**

证据：

- [阶段S.5设计审查证据 JSON](evidence/phase1847c3_s5_integration_design_review.json)：SHA-256 `a88667004c6c09a27febe426eb910ce15bd8eb871b5838b8a7ba98caddafdc10`
- 审查源码哈希见该JSON；`pcm_stream.py` SHA-256 `342cf98757dcb23becbbd1024939d6d370a9fff228c08b50fb99aeca1905aca5`，`realtime_consumption_harness.py` `ba805418a7da88d99c6e8dd46a7ac0baa5fe4f1124db14974376e8042ce07e01`。

## 1. 真实读取链路的锁、计数器与生命周期

### 1.1 一个handle一把Condition RLock

- `PCMStreamHandle.__init__`（`pcm_stream.py:252-281`）：
  - `_cv = threading.Condition(threading.RLock())`（line253）
  - `_buffer = bytearray()`；`_delivered/_consumed/_discarded/_peak/_observed_excess`初始0
  - `_state=STARTING`；`_consumer_owner=None`
  - reader/coordinator线程均引用同一handle。
- producer `_reader_loop`（308-355）：锁内检查容量/决定读取，**锁外**`os.read(fd,n)`；读后锁内`_delivered += len(data)`、`_buffer.extend(data)`、更新`_peak`、`notify_all`。
- consumer `PCMChunkReader._read`（206-240）：锁内`_claim()`单线程owner，检查state/buffer；有data则`take=min(n,len(buffer))`、复制、从buffer删除、`_consumed += take`、notify。无data则可能在`_cv.wait`睡眠。
- coordinator `_coordinate/_normal_finalize`（527-677）：锁内提交终态、清buffer/设discarded、notify；阻塞的worker reap/status/清理在锁外。
- `try_read_chunk`是`_read(max,0.0,False)`；`read_chunk`是`_read(max,timeout,True)`。二者是同一类/同一state机，不是两套reader。

### 1.2 正常计数器关系与终态例外

正常active streaming：

- producer append后`Y`与`len(buffer)`同增，`X`不变；
- consumer移除`take`后`X += take`、`len(buffer) -= take`；
- 因而锁内before/after满足`Y == X + B`，`B=len(_buffer)`。
- 正常COMPLETED路径为`X=Y=expected,B=0`；SOURCE_EOF可仍有buffer待drain。

**终态例外：**取消/fault/失败清理会设置`_discarded=len(_buffer)`然后清空buffer，不增加`_consumed`（562、576、620、674附近）。此时`Y != X+B`。因此：

- 不应在coordinator已discard后继续发DemandProbe；
- 正常probe观察只覆盖active/handoff到成功drain的合法阶段，失败/取消由core result单独归因；
- 现有`Counters`没有discarded字段，不能把终态不一致硬解读为假供应事件。

## 2. 真实read的判定顺序与Probe映射

`PCMChunkReader._read`现有顺序必须被instrumented wrapper精确尊重：

1. `FAILED` → `PCMStreamFailure`；`CANCELLED` → `PCMStreamCancelled`；
2. `COMPLETED` → 返回`b""`（EOF/completion信号）；
3. `FAILING/CANCELLING` → 不取buffer，等待终态清理；
4. 其它state且buffer有整4字节 → 移除并返回实际bytes（full或partial）；
5. `SOURCE_EOF`空buffer或active空buffer → blocking path在deadline内等待；超时抛`PCMStreamTimeout`；状态变化可能返回bytes/terminal/typed exception。

Probe字段建议：

|Probe字段|真实来源/含义|
|---|---|
|`before`|已持有真实`handle._cv`时快照`Counters(_consumed,_delivered,len(_buffer),state.value)`|
|`after`|立即try完成/失败后的同锁快照|
|`requested_bytes`|实际传给read的request，正4字节倍数且≤`read_chunk_bytes`|
|`scheduled_due_ns`|候选钟上由verification schedule算出的due，不是monotonic原文|
|`try_kind`|实际立即read结果：full/partial/empty/eof/failure/cancelled|
|`returned_bytes`|实际从真实reader取出的bytes数；empty/eof/failure/cancelled为0/None按现有形状|
|`lock_identity`|该epoch真实`id(handle._cv)`，同epoch恒定|
|`atomic_same_lock`|只有真实同一RLock持有区间内before→try→after才True；**绝不覆盖wait睡眠段**|
|`consumer_owner_ok`|实际`cv._is_owned`、同一consumer线程；不启用probe线程|
|`blocking_start/end_ns`|仅empty后的实际wait continuation；候选钟时间边界（见§4低层限制）|
|`block_kind`|真实wait结果：bytes/eof/timeout/failure/cancelled|
|`block_returned_bytes`|wait后真实拿到的bytes数；非bytes路径0|
|`after_block`|wait返回并重新取得锁后的一致Counters；只有bytes路径被verifier用于闭合shortfall；失败/取消discard后不要伪造一致快照|
|`pipe_available_bytes/worker_alive`|初始S5先保持None；它们仅归因辅助、不参与有效性，不可用昂贵/污染状态采样换归因|

**关键：**不能把一次可能等待100ms的`read_chunk()`整段标为atomic try。wait期间`Condition.wait`会释放整个RLock（包括外层RLock递归计数），producer才能append；醒来时恢复递归计数。原子证据只覆盖实际锁持有的before/try/after，等待必须用`block_*`续接证据表达。

## 3. 可行接入位置比较

### 方案A：直接使用现有S4 adapter做非阻塞真实handle烟测

已有`ReadOnlyProductionReaderContractAdapter.probe()`会：

- 验证reader属于handle，Condition有`_is_owned`；
- `with cv`取得真实RLock；检查owned、锁内快照；
- 重入调用真实`reader.try_read_chunk(requested)`；
- 锁内after快照/owned；释放后检查owned_after_release，mint Probe。

可用于**ready-buffer非阻塞短烟测**，证明真实handle的cv/RLock、计数形状、状态值和签发路径可工作。

但两个限制使它不能直接当播放接入：

1. `try_read_chunk`一旦返回bytes就已经从真实buffer删走并增加`_consumed`；adapter只返回Probe，**没有把data交给消费者**，真实PCM会丢失。
2. 它没有blocking continuation；真实消费者是`read_chunk(timeout)`,空buffer会wait，不能换成非阻塞轮询来宣称时序等价。

### 方案B（推荐先做）：验证专用instrumented read wrapper

在验证脚本/验证模块范围内，包装真实`PCMStreamHandle`的reader给S5专用consumer使用；不改生产`pcm_stream.py`：

- 必须由唯一consumer线程调用，真实handle的`_cv`是该epoch的锁；
- wrapper的`read_chunk(max,timeout)`实际上**执行并返回真实bytes**给PCM hash/消费，不是第二次读取；
- 立即path：外层持真实`cv`（同一RLock可重入），快照before→调用真实公共try/read立即路径→快照after→释放；真实bytes仍返回给调用方；
- 空buffer path：
  - 已持真实`cv`时快照before并做一次非阻塞try，得到empty原子证据；
  - 不宣称覆盖等待；调用真实公共`read_chunk`并让它自己执行原有`Condition.wait`、deadline、状态机；
  - Condition.wait释放全部RLock递归计数，允许producer/coordinator，与生产同步机制相同；醒来并取走数据后，外层RLock仍持有到after_block快照；
  - 按真实结果标`block_kind=bytes/eof/timeout/failure/cancelled`，把同一份data返回consumer；
  - 用外层RLock保证after_block时producer不能偷改；但没有内部hook时时间戳是代理，见§4。
- wrapper可视为“真实公共API的验证调用层”，所有私有handle访问（`_cv/_buffer/_consumed/_delivered/_state`）都必须标注为验证耦合，不能扩散到正式播放。
- 现有S4 adapter的立即probe可复用/重构；**新接口必须返回`(data_or_none,probe)`并保留PCM bytes**。这不是本轮实现内容。

### 方案C：未来若B不能达到所需证据精度，再评审生产内可选hook

在`PCMReader._read`已持有cv的真实点设置默认关闭的验证observer：

- 能精确获得try/actual wait/after_block边界；
- 但每次clock/快照/回调/冻结可能在锁内，直接污染读取与锁竞争；
- 必须默认零接入、生产不导入验证器，且仍不能自动称为零扰动。

**本轮/下一实现优先B，保持生产零改动；C不作为本轮授权范围。**

## 4. 不能声称“不改变时序”的地方

目前没有真实S5运行数据，因此不能确认探针不改变读取时序、锁竞争或buffer行为。设计上能做的只是减少扰动并测量它：

- wrapper持锁期间增加clock读取、计数快照、分支判断以及真实read调用的外层开销；Condition.wait后还会多持锁到after_block快照。
- `verifier.observe()`的完整字段验证/payload/冻结/ring事件必须在**释放真实cv之后**执行；不能把约30µs的内存基准塞进真实锁内。S4的30.38µs是fake-clock验证器热路径，不是真实wrapper锁内成本。
- ring append失败/overflow的fail-closed已修，但真实duration可能产生更多事件；必须预选 capacity，保证`ring_dropped==0`，不能为了通过扩到无界。
- 外层包装的**立即path**外层持真实RLock并重入public API，producer不能插入；这是可信原子证据。
- **空wait path**：Condition.wait内部 releases all recursion并恢复；普通wrapper不能在wait内部打点。`try_completed/lock_released/blocking_start`只是调用附近的代理时间，不是wake/release的精确硬件时刻；after_block则可在重获外层锁后无producer竞争地取得。若要求精确边界，需要C的reviewed hook。不得把代理timestamp冒充精确。
- 外部采样`pipe_available_bytes`会调用PeekNamedPipe；`worker_alive`可能涉及process poll/reap状态，不能声称免费。初始S5保持None，只用它们做归因的后续方案必须另行审查和测成本，不能影响PASS。
- probe增加consumer线程CPU与分配，可能使buffer更满或改变调度；不能排除它降低/提高某类underflow。必须配对baseline/perturbation比较。

## 5. 时钟、启动与封口

### 5.1 一个候选钟，不混monotonic

- 真实P0/S1 harness默认`time.monotonic_ns`；S4 verifier要求注入候选clock并授权，S3 limited仅限符合既有条件的验证候选`time.perf_counter_ns`。
- 不能把harness monotonic due原样放进perf验证器，也不能假设两钟固定offset。
- S5专用verification consumer应全程用**同一个候选perf clock**计算t_play/due/观察时间；`PCMChunkReader._read`内部timeout仍用Python Condition自身的monotonic seconds，原样不改。
- 这是新验证证据的候选时基，不改P0原测量逻辑、不把S3 limited升级为生产时基；条件不满足时结果只能INVALID，不能降级成PASS。

### 5.2 prebuffer/t_play

- `RealtimePCMConsumer.consume`在它观察`buffered_bytes>=effective`后以自身clock确定`t_play_ns`，prebuffer等待从t_call/start起算。
- verifier应使用同一候选钟的同一个t_play，并在真实buffer达到target时`prebuffer_sample(t_play,buffered)`，之前`begin_prebuffer(start)`。
- 不能通过外部抓一次`reader.buffered_bytes`后自定一个更早的t_play：它和consumer真正开始请求的t_play不同，会让planned/deficit相位错位。
- 原`RealtimePCMConsumer`没有为S4暴露“刚刚接受t_play/完成read”的hook；S5应使用新的验证专用driver/薄适配层显式调用，或未来独立审阅后加可选观察hook。**本轮不改P0 harness，不把proxy伪时间当精确。**

### 5.3 finish封口

- 实际`read_chunk`完成并drain后，先取得真实core `PCMStreamResult`；只有实际outcome=completed才向verifier传`core_outcome="completed"`。
- `consumed_bytes`传真实core/handle的consumed（或同一wrapper实际流量，需核对一致），不要凭期望值填。
- 非completed outcome传实际core outcome字符串，保留FAIL_CORE/INDETERMINATE，不被包装成PASS。
- verifier.finish在consumer读取结束后只调用一次；任何INSTRUMENTATION_INVALID原样报告，不重试挑结果。
- P0旧Stage S失败、旧300秒证据不改；S5短测是验证证据，不是重判Stage S。

## 6. 分级短时验证计划（本轮不运行）

### G0 设计签审

确认wrapper边界、候选perf钟、t_play归属、block时间戳代理、ring配置、终态解释和扰动门槛。未签审不写真实接入代码、不跑真实流。

### G1 真实handle非阻塞烟测

- 用一个短的真实MLT S1 audio-only或S2 video-placeholder epoch；不改生产。
- 只用已审过的立即try路径/其data返回修正版；不评估blocking parity。
- 检查：真实bytes实际返回且SHA/consumed与expected一致；minted attestation；真实cv锁id、owner、before/after一致；full/partial分类正确；ring无drop；worker/core/cleanup真实状态和PCM输出正确。
- 此门只证明“真实对象上探针/reader contract可工作”，不证明播放验收或低扰动。

### G2 短时真实MLT S1/S2 blocking验证

- 两种graph kind分别使用**新fresh worker epoch**，短时有界；不跑300秒。可用已接受的小型真实fixture exact drain，或以既有6秒量级有界取消做观察性诊断；取消轮不判PASS，单独归档。
- baseline：原生产read路径无probe；instrumented：验证wrapper带probe，两者相同项目/config/candidate schedule条件可比。
- 验证真实wait驱动下的empty/timeout/bytes/partial/terminal归因；每个finding必须有实际try/return/blocking证据，不从P0旧标签推定真值。
- 计数守恒：active probes `Y=X+B`，X/Y变化与实际bytes一致；正常complete `X=Y=expected`；失败取消discard后不继续probe。
- ring_drop0；所有instrumentation error必须报告并阻止PASS；core/PCM sha、worker rc、cleanup flags、lease/threads独立验证。
- 任何探针导致额外INVALID或改变PCM输出/the result，即停止，不靠调门槛掩盖。

### G3 扰动测量门槛

成对baseline/instrumented短epoch（不只一次；具体次数在实现前预注册）：

- in-lock probe采集时长分布（不是observe总时长）；
- verifier.observe时长和ring内存/容量；
- consumer read调用latency、wait/timeout次数、prebuffer达到时间；
- peak/平均buffer、buffer空样本、真实supply/consumer findings；
- host/worker CPU/RSS；cleanup与总drain时长；
- 原bytes/SHA/core flags完全一致。

**预声明可接受扰动边界后才跑；不能用n=1“看起来差不多”证明无影响。** 本轮没有测量，不能给出零扰动或真实µs结论。

### G4 再决定是否扩大

只有G1–G3和独立复审通过，才决定是否做更长但仍有界验证；300秒/Stage C/正式播放接入都需另行明确授权，不自动滚入。

## 7. 本轮交付与未做事项

- 只新增设计审查报告与证据JSON；未改`src/mediastudio/...`、PCM Worker/Reader、MLT、Feeder、UI、priority/cap/prebuffer、P0 harness或benchmark。
- 未运行任何真实MLT/PCM流、未跑300秒、未启动Stage C、未启用门禁，未改Stage S旧失败。
- S4.8 `4bf52c6`仍是当前验证层通过点；S5没有实现或性能验收结论。
- **建议：先独立签审本设计，再授权仅验证层的G1→G2→G3；不要把当前wrapper设计直接塞进正式播放。**
