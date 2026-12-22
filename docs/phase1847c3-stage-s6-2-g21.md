# Phase 1.8.4-7C-3 / Stage S.6.2 / G2.1 — 短时真实生产者/消费者重叠验证

## 0. 状态

**G2.1完成：6秒真实S1/S2短素材，8个fresh Handle/8个唯一Worker PID；正常100ms/19200B计划4个epoch全部60 reads full，t_play时Worker仍active且Y=96000<expected，之后继续交付至1152000；真实验证-only固定5ms/32768B超需求drain压力4个epoch使真实buffer降到0并实际触发8次consumer Condition.wait，wall全部完整保留、纯upstream_wait_ns全部null、归因全部INDETERMINATE/WAIT_WALL_NOT_SEPARABLE。8/8最终PCM/SHA/Worker/线程/lease清理通过。**

- 基准HEAD `247fc7c885c2c7cd3340a4314c1480617a8feba0`。
- 仅新增G2.1验证脚本/原始证据/分析/报告，并修正G2验证-only运行期observer对production `Condition.wait(remaining)`位置timeout参数的兼容；更新README/pytest摘要。未改G1 helper、生产PCM/Reader/Worker/MLT/Feeder/Timeline/正式播放/旧verifier/阈值/buffer/chunk/prebuffer/priority。
- 未运行300秒、Stage C或正式集成；这不是Stage S整体验收通过。
- 旧G2原始证据`467e4c9f…`未改；G2脚本当前hash变化仅因验证-only observer参数兼容修复，旧证据记录的是当时脚本快照。
- 开发/Pilot均写`.cache`：初始drain压力未触发等待，逐步改为明确标注的验证-only固定5ms/32768B超需求才真实命中buffer0/wait；Pilot不计正式证据。期间发现并修正G2 observer只接受keyword timeout、不接production位置参数的验证层bug。

交付：

- [G2.1脚本](../scripts/verify_phase1847c3_stage_s6_2_g21_overlap.py)，SHA-256 `b544aaf2d6521d1b39774e0fab7ded7d966a96524c5452a0ddc5c1a23f5b4912`
- [G2.1原始证据](evidence/phase1847c3_s6_2_g21_overlap.json)，**2,135,646 bytes**，SHA-256 `2d565909c6d90e5b873fecbe04601db952e252da819356ce237eb3c98b3629a0`
- [G2.1分析证据](evidence/phase1847c3_s6_2_g21_analysis.json)，SHA-256 `134596f5f0c5d1df44e3e7ba0bb3873f6b18618ac79daaabd93f69ec5c872a16`
- G2 observer所在脚本当前SHA-256 `43fa359d5d5cc6edf2aadf01cfc26e728d77b932312044d82eeaec488bc2356e`

## 1. 实验边界和真实重叠

真实tone `FRAMES=180`=6s/48000Hz stereo16→expected **1,152,000B**，独立tone SHA `ebfda24feaa72ab931184ceb4f787b0842bc19a9bb1766723a522a55a3974aa`。真实S1 audio-only和S2 video-placeholder；每mode每kind两个cycle，cycle0 S1→S2、cycle1 S2→S1。共8个fresh Handle：

- normal：S1 PID `19480,24704`；S2 `28416,23100`
- drain stress：S1 `29716,25884`；S2 `33848,6780`

全部使用正常实际预缓冲target96000，8/8 t_play时：

- `delivered_at_play = 96000B < 1152000B`
- `buffer_at_play = 96000B`
- state=`streaming`、Worker alive、`producer_active_at_play=True`
- 所有mode/kind `producer_delivery_progressed_after_play=True`，最终观测交付到expected

这不再是一秒素材已经全部生成的情况：开始消费时生产者明确仍在持续交付。

## 2. 正常media-rate重叠：realtime_overlap

固定不可变计划：100ms tick，每tick19200B，60个tick，C_k=19200…1152000，tick_due与last_sample_due按计划；不按wake扩request/不合并overdue。

4个epoch结果：

- 240/240读取 requested=returned=19200B，全部full；consumer wait调用0。
- 每epoch真实buffer before：初始96000，随后被Worker补充到cap384000，最高384000；消费末段逐步降至19200，最后读后0。
- 每次都有真实交付进展，Y从t_play 96000继续增长到1152000；每epoch记录41个正buffer refill steps（相邻读取前水位比上一读取后高）。
- peak buffer384000、discarded0；无SUPPLY_PARTIAL/WAIT；240/240 `SUPPLY_OK_FULL`。
- 读取dispatch late：min79.6µs、median362.4µs、max1007.7µs、mean367.84µs；读取API wall中位96.3µs、max346.6µs。仅是固定计划时间诊断，无实时预算不自行判实时PASS。
- normal overlap证明真实生产者与消费者同时推进：初始Y=96k、buffer96k→cap384k、Worker继续交付直到1.152MB，消费逐tick取真实bytes且buffer有消耗/补充。此mode没有阻塞等待（buffer余量始终足够），不能由0等待推断更短尺度不存在等待。

## 3. 验证-only超需求drain压力与真实等待归因

### 3.1 明确非正常播放的压力计划

`drain_wait_stress`是**刻意超需求的验证-only模式**，不是正常播放计划/Stage S验收计划：

- 固定5ms tick、每tick最多32768B；需求约6.55MB/s，远高于媒体192000B/s。
- 计划仍不可变、每分配原deadline/C不被实际X/Y改写，不用wake扩request。
- 35个32768B+最后5120B的固定计划覆盖expected；实际在buffer耗尽前只执行前缀allocations（各epoch7/4/4/6，共21个plan reads），随后按规则记录剩余为压力预期events。
- 发现真实buffer耗尽后，立即对该真实Handle做`post_drain_wait_probe`：请求32768B、timeout2s的blocking adapter调用；随后`recovery_tail`逐tick消耗剩余expected，共57/124/124/66=371 recovery reads。Recovery只补完剩余bytes，不改写原计划C/deadline。
- 压力下`SUPPLY_PARTIAL`是预期超需求现象：共375个partial（每epoch58/125/125/67）；其余21个为计划full。这些是刻意压力事件，**不能用来声称正常MLT实时供给不足，也不能据此否定正常realtime_overlap的full结果**。
- 尽管压力partial为预期，实际返回的bytes全部真实消费计入X/SHA；4/4仍最终1,152,000B、SHA exact、core completed、无discard、清理通过。

### 3.2 真实Condition.wait命中与归因

压力下buffer before最小值4/4 epoch均为 **0**；真实consumer等待调用每epoch **1/1/5/1，共8次**，wall：

`1.4835, 0.3816, 2.1313, 0.9132, 0.3857, 0.3842, 0.2044, 1.6871 ms`，合计约**7.571ms**。

8/8 wait入口证据全部满足：

- `thread_id == consumer_thread_id`
- `reader_id == condition_id == 真实Condition identity`
- role=`consumer`（受控registry入口快照）
- `lock_owned_at_entry=True`
- state=`streaming`
- `buffer_bytes=0`、`buffer_capacity_bytes=384000`
- `requested_bytes=32768`、timeout=2.0、entered/returned/wall正值
- `condition_wait_wall_ns`完整保留诊断
- **category=`WAIT_ATTRIBUTION_INDETERMINATE`**
- **reason=`WAIT_WALL_NOT_SEPARABLE`**
- **upstream_wait_ns=`null`**
- entry cause=`UPSTREAM_WAIT_CAUSE_CONFIRMED_BY_ENTRY_METADATA_PURE_DURATION_INDETERMINATE`

这真实命中并验证了G1.1.1设计的边界：同锁入口metadata确认等待发生在streaming且无buffer供给时，但Python `Condition.wait`完整wall包含唤醒后RLock重取/Python调度，不能可靠拆出纯等待；因此只确认wait原因与完整wall，**不把wall当纯upstream_wait_ns，不估算残差，不伪造精确时长**。

其中S2 cycle1有5次wait（1次触发probe+4次后续recovery），其余epoch各1次触发probe；所有均按同一规则保留。每个读取仍在真实call_start→call_return事务内对observer wall与service gaps精确分段，8/8 epochs `all_timing_partitions_ok=True`。

## 4. 数据完整性、生命周期与哈希

- 8/8 epochs：expected=delivered=consumed=1,152,000B、SHA exact、discarded0、Worker/Consumer rc0/stop_called、worker/reader exits、pipe_closed、lease cleanup verified、worker_cleanup verified、cleanup_errorNone。
- 8/8：handle closed、reader/coordinator aliveFalse、lease不存在、无PCM线程残留、`observer_restored=True`。
- 8个Worker PID全部唯一；正式结果`all_ok=True`、`failures=[]`。
- 全量最终：**478 passed in114.22s**，exit0，无原生异常；日志`.cache/pytest-phase1847c3-s6-2-g21-full.log`。
- 当前`underrun_v2.py` hash仍`9c225f00…`；生产`pcm_stream.py` `342cf987…`、`pcm_stream_worker.py` `7205b4a7…`未改；G1 helper `fc922e02…`未改；旧G2原始证据`467e4c9f…`未改。
- G2验证脚本当前hash `43fa359d…`仅是与G2.1共享的验证-only `ProductionConsumerWaitObserver`修复：接受production实际调用的位置timeout `wait(remaining)`；此前正常G2无等待故未触发。此修复不改变旧G2原始证据、不改变生产；新G2.1压力实际使用了该路径。

## 5. 局限与复审重点

1. 正常realtime_overlap确实生产/消费并发并消耗/补充真实buffer、Worker持续交付，但buffer始终非空（min19200），consumer waits=0；实时供给能力未因此自动验收。
2. 真正等待归因由**刻意超需求5ms/32768B压力**触发；该mode不是正常播放节拍/需求，不进入任何正常实时PASS或供给不足结论。不能把压力partial当作MLT故障。
3. 压力固定计划只有前缀执行，后续由明确标注的probe/recovery完成；不能把它当固定计划完整执行率或C_k逐tick一致样本。Normal realtime模式才提供完整计划一致/full结果。
4. 仍仅6秒短时、单一主机/时钟、正常S1/S2各2重复；未做300s/Stage C/正式播放/资源配对归因，不代表Stage S整体通过。
5. wall-only等待的纯时长仍未知；G2.1验证的是INDETERMINATE/null和wall诊断诚实，不猜测内部等待与RLock重取占比。

**S.6.2/G2.1短时真实重叠验证完成，等待独立复审；不自动进入300秒、Stage C或正式集成。**
