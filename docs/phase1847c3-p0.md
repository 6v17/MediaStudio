# Phase 1.8.4-7C-3 / Stage P0 — 验证层 Harness 与合成/短流自检

## 0. 状态与范围

**Stage P0通过；没有资源泄漏，没有发现生产PCM正确性缺陷。** 本轮只新增独立验证harness、测试、证据和报告；**没有修改生产`pcm_stream`、Builder/Compiler、TimelineWindow、Feeder、旧WAV、React、预览、UI或版本/README代码**。没有进行7C-3性能实验或正式播放接入。

- 版本保持`0.33.0a0`
- P0定向：58 passed in8.39s
- 全量：**Python 298 passed in109.06s**（原240 + P0 58）
- 原始证据：[phase1847c3_p0.json](evidence/phase1847c3_p0.json)
- 证据SHA-256：`1bd8ba230774c84d8b3a01d26841e559ab4239db9ca8b81d437918a2f0b312dc`

合成结果只验证时钟/会计定义，不是MLT/系统性能结果。真实短流两轮是正确性/生命周期观察，不是性能门槛。

## 1. 修改文件

|文件|职责|
|---|---|
|`scripts/realtime_consumption_harness.py`|新增验证层`RealtimeConsumptionConfig`、`RealtimePCMConsumer`、报告/欠载区间/outcome、`SyntheticPCMHandle`可控有界producer；不改生产配置。|
|`scripts/verify_1847c3_p0.py`|可复现P0证据执行器：合成场景、S1/S2真实短流、6短epoch、取消、协议失败清理，写JSON。|
|`tests/test_phase1847c3_p0_harness.py`|配置校验、合成时钟/预缓冲/欠载/EOF测试，53项（含参数化）。|
|`tests/test_phase1847c3_p0_real.py`|真实S1/S2短流实时消费、连续短epoch、取消、失败恢复测试，5项。|
|`docs/evidence/phase1847c3_p0.json`、本报告、README顶部、pytest摘要|证据与验证文档。|

## 2. 实际执行命令与结果

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe -m pytest tests\test_phase1847c3_p0_harness.py -q
# 53 passed in2.53s（最终harness版本单独跑）
.\.venv\Scripts\python.exe -m pytest tests\test_phase1847c3_p0_real.py -q
# 5 passed in5.96s
.\.venv\Scripts\python.exe -m pytest tests\test_phase1847c3_p0_harness.py tests\test_phase1847c3_p0_real.py -q
# 58 passed in8.39s
.\.venv\Scripts\python.exe scripts\verify_1847c3_p0.py
# exit0, status complete, evidence SHA-256 1bd8ba23...
.\.venv\Scripts\python.exe -m pytest ...full suite...
# 298 passed in109.06s
```

全量入口实际为项目`scripts/run_tests.cmd -q`。

## 3. RealtimeConsumptionConfig与合成时钟

验证层配置（frozen、非生产字段）：

- `prebuffer_target_bytes=96_000`（500ms）、`bytes_per_second=192_000`
- 实验`max_buffer_bytes=384_000`、`request_chunk_bytes=32_768`
- `sample_interval_ms=50`默认；合成测试显式10ms
- `prebuffer_timeout_ms=5_000`默认；超时测试显式50ms
- 严格int（bool/float/str/None拒绝）；正数、4-byte倍数、request/target≤capacity；冻结不可写
- `effective_target(expected)=min(target,expected)`；测试expected48000时有效目标48000

`RealtimePCMConsumer`只用`time.monotonic_ns`作为播放时钟，按实际`read_chunk`返回字节累计。理想消费按时间继续，不因producer暂停而暂停；只有真正读取失败超时才计deficit/欠载，普通的“醒来稍晚但buffer有data”不误报starvation。

### 3.1 合成暂停/恢复实跑值

脚本：启动延迟80ms→emit96000→暂停850ms→emit288000；expected384000；cap384000；tick10ms。实际证据：

|指标|值|
|---|---:|
|outcome/core|completed/completed|
|prebuffer目标/达到时buffer|96000/96000 bytes|
|prebuffer等待（含合成启动延迟）|93ms；等待期间starvation=0|
|首次播放后欠载偏移|532ms|
|欠载区间|532–860ms|
|区间时长/peak deficit|328ms / 66048 bytes|
|累计deficit积分|12,179,456 byte·ms|
|恢复后final deficit|0 bytes|
|expected后starvation事件/tail samples|0 / 2|
|最终planned/actual|384000/384000 bytes|
|合成payload SHA|`37feddcc53574867b57630218b4b21d4ed27b62967a3550c9ab2a50ed912e27e`|

这些毫秒值由测试脚本的合成停顿/采样决定，只证明时钟推进和欠载区间回落，不是性能成绩。

### 3.2 PREBUFFER_TIMEOUT与有效门槛

- 启动延迟500ms、显式timeout50ms、expected192000：`outcome=prebuffer_timeout`、`play_started=false`、`core_outcome=null`、`starvation_event_count=0`、`max_deficit_bytes=0`、累计deficit0、消费0字节；synthetic producer被停止且writer退出。证明启动超时与播放后starvation严格区分。
- expected48000小于默认target96000：有效门槛48000；达门槛后消费48000，outcome completed、final deficit0、无expected后starvation。

## 4. 真实MLT短流（实时消费）

短素材：30帧/30fps/1s、48k stereo s16le；S2视频为真实libx264无音频H264，audio为真实PCM WAV；每轮生产7C-2 worker新PID。

|路径|PCM字节|SHA-256|终态|prebuffer达96000时实际buffer|该次prebuffer等待(仅观察)|
|---|---:|---|---|---:|---:|
|S1纯音频|192000|`cd4b3175fc05f5b02f88aff8c15afb38ff34b67d783ab558ba69f59b91e006fd`|report completed/core completed/state completed|96000|375ms|
|S2 canonical|192000|同上 `cd4b3175fc05f5b02f88aff8c15afb38ff34b67d783ab558ba69f59b91e006fd`|report completed/core completed/state completed|96000|391ms|

S1参考是7B-3已接受独立已知源PCM Oracle：原纯音频canonical已知有color背景缺陷，不拿其坏输出作标准。S2参考是未改`MltProjectCompiler`同工程完整WAV payload。两者实际consumed==delivered==expected192000、SHA与各自参考一致。

两轮核心result：

- `state=completed`、`outcome=completed`
- `worker_returncode=0`、`consumer_run_rc=0`、`consumer_stop_called=true`
- `worker_exited=true`、`reader_exited=true`、`pipe_closed=true`
- `lease_cleanup_ok=true`、`worker_cleanup_verified=true`、`cleanup_error=null`
- 这些短流本次观测starvation=0、final deficit0、expected后starvation0；只作P0健康检查，不作吞吐/并发性能结论。

## 5. 重复Epoch、取消与失败清理

### 5.1 六个真实短Epoch（同进程顺序）

每轮不同帧数/频率/源PCM，确证新epoch不是继续读旧PCM；冷快读只检生命周期，不是实时性能。

|Epoch|帧|expected bytes|源PCM SHA前12|终态|Worker PID|退出码|reader/coord线程剩余|lease存在|
|---|---:|---:|---|---|---:|---:|---|---|
|0|5|32000|`07ab7b21040b`|completed|20416|0|[]|false|
|1|6|38400|`267d42f76d33`|completed|35692|0|[]|false|
|2|7|44800|`a161c8f4dab8`|completed|22768|0|[]|false|
|3|8|51200|`c61ab54bca45`|completed|22876|0|[]|false|
|4|9|57600|`b619dae261b8`|completed|8484|0|[]|false|
|5|10|64000|`bab8f64d85c5`|completed|36800|0|[]|false|

6/6字节与SHA exact、PID唯一6个、全部worker_exited/reader_exited/pipe_closed/lease_cleanup、线程空、lease不存在。完整SHA在各result/证据JSON。

### 5.2 真实取消

- 1s S1真实worker，cap4096，不消费直到buffer=4096且worker仍active，然后stop。
- result：`state=cancelled`、`outcome=cancelled_by_caller`、`forced_terminated=true`、discarded_buffer=4096。
- worker PID5184；worker exit code1（强制取消，非正常成功）、worker_exited/reader_exited/pipe_closed/lease_cleanup_ok均true。
- close后PCMReader/PCMCoord线程[]、lease不存在、handle.closed=true；随后同进程新真实epoch成功且PID不同、PCM exact（测试`test_real_cancel_then_new_epoch_no_residue`）。

### 5.3 协议失败后恢复

- 测试替身`early_eof_rc0`在租约stdout写半段后正常退出0；result=`FAILED/EARLY_EOF`、worker_returncode0、delivered96000/192000，不COMPLETED。
- worker PID21704；close后退出码0、worker已退出、reader/coord线程[]、lease不存在。
- 同一进程恢复真实worker新epoch，输出192000bytes与正常源SHA exact、PID不同。

## 6. 发现的问题与未覆盖

- **未发现生产PCM模块正确性或资源缺陷。** 首次harness试跑发现的是验证器自身误差：在尝试read前采样计划时间，会把调度晚醒误判starvation；已改为只有实际读取超时/拿不到应得bytes才计deficit，之后合成/真实P0通过。未改生产模块。
- 合成producer是Python有界Condition buffer，不是OS pipe/MLT；它只验证预缓冲/时钟/欠载/EOF会计，不证明生产反压或性能。
- 失败清理使用测试协议替身早期EOF，不是故意破坏MLT native；真实取消路径已用真实MLT worker。
- 真实短流仅30帧/1s S1/S2及五个短epoch；不是7C-3性能矩阵，不包含300s、长时间soak、Seek风暴、旧WAV冷热对照、真实视频预览并发、CPU/RSS门槛或用户听感。
- 没有接Feeder/TimelineWindow/UI，没有实际播放，不宣称实时播放/正式集成通过。

**P0退出条件满足：验证层harness/时钟/合成与真实短流测试全部通过，无残留worker/线程/lease。下一步才可进入7C-3短测与长测；本轮未开始。**
