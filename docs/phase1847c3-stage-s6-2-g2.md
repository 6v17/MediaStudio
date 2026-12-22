# Phase 1.8.4-7C-3 / Stage S.6.2 / G2 — 短时真实 MLT S1/S2 验证

## 0. 状态

**G2短时真实MLT验证完成：S1/S2各2个独立fresh Handle，共4个epoch/4个唯一Worker PID；每epoch固定10个100ms tick、每tick19200B；40/40读取full、实际消费逐tick精确等于计划C_k，最终PCM 192000B与原始tone SHA一致；Worker/core/线程/lease清理全部通过。**

- 基准HEAD `acdc3dbe50aa033711e258fd551cc80bb5d2d349`；仅新增G2独立脚本、原始证据、分析、报告并更新README/pytest摘要；导入的G1.1.1 helper未改。
- 未改生产PCM/Reader/Worker/MLT/Feeder/Timeline/正式播放；未改旧verifier/阈值/buffer/chunk/priority/prebuffer。
- 未运行300秒、Stage C或正式播放链路；此验收仅为短时真实链路G2，不代表Stage S整体通过。
- 本轮真实正常预缓冲96k下consumer线程真实`Condition.wait`调用数为**0**；wrapper已装在每次真实读取上，未制造/捏造等待。G1.1.1真实wrapper测试覆盖“wall-only→INDETERMINATE/null”路径，本G2无真实等待可分类，不能据此推断任意子tick不存在等待。

交付：

- 脚本：[`verify_phase1847c3_stage_s6_2_g2.py`](../scripts/verify_phase1847c3_stage_s6_2_g2.py)，SHA-256 `10c87a9ee6a849a6ae3e627707822c50c01ad4d121192d305df52d9311dd8ab4`
- 原始证据：[phase1847c3_s6_2_g2_short_real_mlt.json](evidence/phase1847c3_s6_2_g2_short_real_mlt.json)，**173,109 bytes**，SHA-256 `467e4c9f06a93f2e9e0b57497edb6ea4d5b6775e3469e003495f24f375e52a8b`
- 分析/检查：[phase1847c3_s6_2_g2_analysis.json](evidence/phase1847c3_s6_2_g2_analysis.json)，SHA-256 `5f6f82ac28b680b18eae35b62a78d7ff28fa447867a2ef56ce2b0d2abaac5365`

## 1. 真实短链路和固定计划

- 真实S1 audio-only、真实S2 video-placeholder（同一个真实tone/placeholder fixture），30帧/30fps=1s PCM，expected=192000B。
- 每kind 2个fresh Handle；cycle0 S1→S2，cycle1 S2→S1，共4个独立Worker PID：S1 `27084, 8264`；S2 `33248, 34724`。
- 真实验证-only `BlockingProductionReaderAdapter`读取真实`PCMStreamHandle`；`PCMStreamConfig(max_buffer_bytes=384000, read_chunk_bytes=32768)`；正常实际预缓冲target96000。
- 真实预缓冲值/等待：

|kind/cycle|Worker PID|实际buffered@target|从handle返回到达target|
|---|---:|---:|---:|
|S1/0|27084|102400B|282.905ms|
|S2/0|33248|96000B|380.099ms|
|S2/1|34724|96000B|377.634ms|
|S1/1|8264|96000B|310.232ms|

无伪造buffer；t_play在真实buffer达到target后采样。

### 1.1 不可变计划

G2使用G1 helper `build_fixed_plan(t_play,192000,tick_ns=100ms,bps=192000)`，只由计划字节/时间构造：

```text
B_k = 19200
C_k = sum(j<=k) B_j = 19200,38400,...,192000
tick_due_ns            = t_play + k*100ms
last_sample_due_ns     = t_play + ceil(C_k*1e9/192000)
```

4个epoch每个均10个allocations；逐tick：`tick_due`与`last_sample_due`均为t_play+100…1000ms。实际X/Y/R/Buffer/wake/service不进入计划API。

### 1.2 真实读取结果

每个epoch：

- 10/10 `requested=nominal=19200`，返回**19200** full；无动态扩量request，无合并tick。
- 实际累计消费X after每tick=`19200,38400,57600,76800,96000,115200,134400,153600,172800,192000`，逐tick等于计划C_k。
- Worker已交付累计Y after每读取点均为192000：真实worker在首tick读取前已交付全短文件，随后实际消费buffer。
- buffer before=`192000,172800,...,19200`→after=`172800,153600,...,0`，初始peak192000，discard0。
- 实际返回bytes R按tick=19200；实际R/X、实际交付Y、buffer B与计划C分别记录，计划未由实际值改写。
- 每个epoch最终`data_bytes=192000`、SHA=`0ce9e98472cf2a08615e645e0fc44ffb2f527791e34ce0e05b560275173e0af7`与原始tone一致；40/40 supply分类`SUPPLY_OK_FULL`。
- 40/40 timing transaction分段校验通过：读取调用区间内仅真实observer wall（本轮0个）或service gap，无重叠/缺口/总和一致。

## 2. 时间与真实Condition等待

### 2.1 固定deadline迟到实测只是诊断

40个真实读取（全部满分）：dispatch_late min92.5µs、median441.55µs、max632.6µs、mean383.18µs；读取API wall min80.5µs、median101.45µs、max259.8µs；读取返回相对该allocation原last_sample_due的差 min208.1µs、median561.8µs、max767.6µs。

这些是固定tick已过去/读取完成后与计划的时间关系，未塞回deadline、未扩大本次request、未用实际消费计算新样本期限。G2没有批准的实时播放预算，故不把这些微秒/亚毫秒结果擅自判PASS/FAIL或称为播放欠载；它们只是真实时间诊断。

### 2.2 Condition.wait观察器

验证-only运行期包装真实`handle._cv.wait`实例方法，只对consumer thread进入真实等待的调用采样，入口获取：

- thread_id、reader/Condition identity、role（受控消费身份）、state、buffer、capacity、requested、timeout、entered_ns；
- 返回后recorded returned_ns、notified/woke；
- 不hook内层core/reacquire边界，因此若真实consumer shortage wait出现，只保留完整`condition_wait_wall_ns`诊断，G1 `attribute_wait`会返回`WAIT_ATTRIBUTION_INDETERMINATE`/`WAIT_WALL_NOT_SEPARABLE`，纯`upstream_wait_ns=null`；不猜测。

实际结果：

- **consumer真实wait调用：0/40 reads；consumer wait wall总量=0ns；纯upstream_wait_ns=0**（没有任何等待frame，故无需也不得编造INDETERMINATE frame）。
- 其他线程真实wait调用计数4epoch各40次、总160次，仅记录数量，不当作consumer读取等待；其角色不由线程ID或buffer猜测，未用于归因/供给判断。
- wrapper在每个epoch读取阶段安装、读取后恢复；4/4 `observer_restored=True`。
- G2正常96k预缓冲的短full读取没有触发真实consumer等待；G1.1.1确定性真实wrapper测试已验证wall-only/null路径，本轮不把真实MLT中的0等待夸大为短时间尺度保证。

## 3. 数据、清理和生命周期

- 4/4 core `state=completed`、`outcome=completed`、worker_returncode0、consumer_run_rc0、consumer_stop_calledTrue、worker_exited、reader_exited、pipe_closed、worker_cleanup_verified、lease_cleanup_ok。
- 4/4 expected/delivered/consumed=192000、discarded0、peak_buffer192000。
- 4/4 cleanup：handle.closed、reader/coordinator aliveFalse、lease_existsFalse、无PCM线程残留、observer restored；4个worker PID全部不同且正常退出。
- 4/4 SHA与bytes匹配；无partial/empty/timeout/earlyEOF/provider failure；无supply硬事件。
- 原始证据`failures=[]`；G2正式4/4 ok，无失败epoch需要保留。

## 4. 范围与测试

- 仅新增独立G2脚本/原始证据/分析/报告，更新README/pytest摘要；没有改生产或旧验证器/阈值/buffer/chunk/priority/prebuffer。
- 不把旧RT-UNDERRUN-v2 WAKE分类或旧阈值用于本轮通过结论；使用G1固定计划/等待归因语义作短时验证。未实现全量新policy/状态机。
- 开发自检仅写`.cache`：先发现脚本字段名与成功门取值错误，修正后才运行正式G2；自检不计正式证据。正式原始JSON的4个epoch均成功。
- 全量回归：第一次运行在既有`test_phase1847c3_p0_real.py` fixture setup发生原生MLT `compiler.close` `int divide by zero`，退出`0xc0000094`，不计通过；核对无runtime进程后清理该崩溃遗留临时lease `mediastudio-pcm-ep5wzetz`并保留日志`.cache/pytest-phase1847c3-s6-2-g2-full.log`。重试最终**478 passed in114.76s**，exit0，日志`.cache/pytest-phase1847c3-s6-2-g2-full-retry.log`。
- 旧`underrun_v2.py` hash仍`9c225f00…`；生产`pcm_stream.py`/`pcm_stream_worker.py` hash未变；旧S6/P0/G2/G3及G1/G1.1/G1.1.1证据未改。

## 5. 局限与复审重点

1. 仅1秒/短时、每kind2个epoch；不是长期soak、实时性能或Stage C证据，不代表Stage S整体通过。
2. 真实consumer Condition.wait=0；本G2验证了包装/记录与无等待正常路径，真实MLT等待wall-only→INDETERMINATE/null仍主要由G1.1.1真实Condition测试覆盖。不能从0等待推断不存在更短尺度供给波动。
3. 读取返回比原sample due晚数百µs；G2不擅自建立实时容差或宣称实时PASS，需独立policy/预算复审。
4. G2短测未做CPU/RSS归因，不能与历史S6 worker CPU/host RSS增长建立因果结论。

**S.6.2/G2短时真实MLT验证完成，等待独立复审；不自动进入300秒、Stage C或正式集成。**
