# Phase 1.8.4-7C-2 — 独立连续 raw PCM stdout 实现与验收

## 0. 结论与范围

**7C-2独立连续流模块已实现并通过测试；后续生命周期/协议加固见[加固报告](phase1847c2-hardening.md)（PCM模块现31项测试，全量235 passed）。** 每个play/seek epoch启动独立MLT worker子进程，独占全新Graph/Session/Consumer；stdout只输出raw s16le；父进程有界PCMChunkReader、单消费线程、单一协调器。未接Feeder/TimelineWindow/旧WAV/UI/正式预览/Compiler，未实现占位缓存或正式播放切换。

- 版本：`0.32.0a0`
- 全量 **Python 221 passed in96.05s**
- 7C-1 `expected_pcm_sample_frames()`保持原样：仅接受精确整数sample边界，未改为nearest-half-up；7C-2直接复用该规则，非整数suffix在启动前拒绝。

## 1. 修改文件与职责

|文件|职责|
|---|---|
|`src/mediastudio/engines/mlt/pcm_stream.py`|新增公共`PCMStreamConfig/State/Outcome/Result`、`PCMChunkReader`、`PCMStreamHandle`、typed errors、父端启动/租约有界reader/唯一终态协调器/stop·join·finish·close。|
|`src/mediastudio/engines/mlt/pcm_stream_worker.py`|新增模块级`main(argv)` worker入口：加载不可变snapshot/launch，独立`prepare_environment(RuntimeLayout)`，重新plan，选择S1/S2 Builder fresh建图，配置raw stdout Consumer，run后强制Consumer.stop，再close Graph，status原子写。|
|`src/mediastudio/engines/mlt/audio_export_session.py`|仅新增classmethod `AudioExportSession.start_pcm_stream(...)` launcher；已有7C-1一次性WAV实现/长度函数未改。|
|`src/mediastudio/engines/mlt/__init__.py`|导出PCM流公共类型/入口。|
|`tests/test_pcm_stream.py`|17项真实worker/协议故障/生命周期测试。|
|`tests/pcm_stream_fake_worker.py`|仅测试的协议故障替身，测试通过monkeypatch内部`_worker_command`使用；生产worker无故障开关。|
|README/version/docs|文档、版本、测试摘要。|

无TimelineWindow、Feeder、旧WAV、正式Compiler、预览、UI、placeholder Provider改动。

## 2. 接口与线程/进程所有权

```python
stream = AudioExportSession.start_pcm_stream(
    project, decode_authorization=grant,
    config=PCMStreamConfig(start_frame=0,max_buffer_bytes=192_000,read_chunk_bytes=65_536,stderr_tail_bytes=16_384),
    sequence_id=None, base_dir=None, placeholder_path=None, policy=None,
)
reader = stream.reader
while (chunk := reader.read_chunk(timeout=...)):
    consume(chunk)
result = stream.finish(timeout=...)
```

- owner线程每次start生成唯一epoch租约、canonical snapshot、launch.json、fresh `subprocess.Popen` worker；返回PCMStreamHandle。
- worker子进程：fresh Graph/Session/Consumer；stdout只有PCM；stderr单独文件，status.json原子阶段/结果。原graph/native对象绝不跨进程。
- pipe-reader线程：仅OS read、严格容量等待、统计delivered/peak、tail guard；不判终态、不terminate。
- 唯一coordinator线程：唯一可terminate/kill/wait worker、join reader、读取status、核对全部条件、提交终态、删除租约、关闭句柄。
- consumer工作线程：`PCMChunkReader`单消费owner；超时/失败不改owner。所有阻塞API非Qt主线程使用。
- `start_pcm_stream`先显式`AudioDecodeAuthorization` plan_id校验；worker重算plan_id/mode等；无默认AAC授权。

## 3. Worker启动与raw stdout

worker命令为 `sys.executable -u -m mediastudio.engines.mlt.pcm_stream_worker --lease <absolute>`，模块级`main`标准入口，仅传租约原语。父端只给子进程受控环境：

- 移除Qt/QTWEBENGINE专用变量；加入source根PYTHONPATH/PYTHONUTF8/PYTHONUNBUFFERED和`MEDIASTUDIO_RUNTIME_DIR`。
- cwd为中性epoch租约目录，不靠GUI CWD。
- worker先`RuntimeLayout(root)`→`prepare_environment(layout)`，由runtime设置DLL目录cookie、PATH、MLT_DATA/Profiles/Presets/REPOSITORY/runtime python path；S1/S2 Builder再`initialize_mlt`/Factory.init。worker不import PySide6/Qt/TimelineWindow。

MLT raw stdout属性全部set并检查返回码：

`target=pipe:1, f=s16le, format=s16le, acodec=pcm_s16le, ar=48000, ac=2, vn=1, real_time=-1`。

正常worker顺序：consumer.run→无论rc先consumer.stop→释放consumer→graph.close→status done/failed。Normal完成父协调器要求pipe EOF/reader退出、worker rc0、status done且consumer_run_rc0/stop_called/graph_closed/cleanup_verified、delivered==consumed==expected、4-byte对齐、无extra、buffer空/discarded0。

## 4. Reader/终态契约落实

- `PCMStreamConfig`验证正整数/4倍数/读写关系；`PCMStreamState` STARTING/STREAMING/SOURCE_EOF/CANCELLING/FAILING/COMPLETED/CANCELLED/FAILED。
- Reader每次OS read量≤min(chunk,capacity剩余,expected-delivered)；**delivered永不超过expected，buffer永不超过cap**。
- delivered==expected后tail guard不写buffer，只探测额外bytes或EOF；extra立即`INTEGRITY_MISMATCH`、observed_excess计数、协调器终止并丢弃buffer。
- 非4byte尾→完整性失败；短EOF（即使rc0）→EARLY_EOF；worker非0/Consumer rc非0/status失败→CONSUMER_ERROR；协议/清理失败不成功。
- `read_chunk`仅verified COMPLETED返回`b""`；FAILED→`PCMStreamFailure(result)`，CANCELLED→`PCMStreamCancelled(result)`；超时`PCMStreamTimeout`状态/计数/owner不变。
- `finish`: STARTING/STREAMING/CANCELLING/FAILING或SOURCE_EOF有未读buffer立即`PCMStreamStateError`；仅SOURCE_EOF buffer空可等最终校验；COMPLETED返回同一frozen result；FAILED/CANCELLED抛携带已有result typed错误。
- `join`: STARTING/STREAMING无取消或SOURCE_EOF有未消费buffer无取消立即StateError；终态返回已有result（失败/取消不抛异常但不表示成功）；已取消/清理中/SOURCE_EOF空buffer可等；不是成功API。
- `stop/close/request_stop`并发幂等；主动cancel direct terminate阻塞worker，超时kill；清理租约Windows短暂文件锁有界重试；失败不宣称资源已回收。
- EOF后buffer未消费不COMPLETED；读至空且消费完成才协调器原子COMPLETED。

## 5. 自动化测试与真实MLT结果

`tests/test_pcm_stream.py` **17 passed**（真实worker + 测试协议替身）。

### 5.1 真实MLT正确性

- S1 30帧/1s已知PCM：raw流bytes与已知源逐byte一致；result COMPLETED、delivered==consumed==expected192000、peak≤8192、worker rc0/Consumer rc0/cleanup true；read到b""后finish同一result、join/stop幂等。
- S2真实phase12（3视频/2AAC音频轨）raw流1,536,000bytes，SHA-256：
  `22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653`
  等于canonical WAV payload/7B-3矩阵参考；独立新worker/Session。
- S2 suffix start90：新worker pid不同于full，960,000bytes，SHA-256：
  `f30bbc867f26e58805b3571036b4be52f9ea94dcfb7f0e450cdd9119846037a2`
  与canonical PCM后缀逐byte一致；S1 start7 suffix也逐byte与已知源切片一致。
- S1与S2分别覆盖7种fps：30/1、25/1、24/1、60/1、30000/1001、24000/1001、27000/1001；全部raw流等于已知源PCM bytes/SHA，expected样本数/consumed一致。

### 5.2 反压/取消/生命周期

- 真实S1 300帧长流，cap6400：不消费时buffer=6400稳定、peak≤6400、worker仍alive被反压；期间finish/join立即StateError不改状态/buffer；恢复drain后全部PCM exact且peak≤cap。
- 真实MLT worker阻塞stdout写时由控制线程stop：被终止并回收，CANCELLED/forced_terminated、discarded=6400、reader/coordinator/子进程退出、pipe/stderr关闭、租约删除；后续read/finish抛携带同result的Cancelled，join/stop幂等。
- SOURCE_EOF且buffer非空：finish/join立即StateError；drain至b""后finish成功，peak=expected。
- 单消费线程：owner绑定；其他线程read抛OwnershipError不改state/buffer/owner；timeout只抛Timeout，同owner可重试。
- 6次协议-blocked worker取消循环：每次阻塞read被stop唤醒→PCMStreamCancelled同一result；每epoch新PID；无PCMReader/PCMCoord线程、无子进程/lease残留。
- 4次真实worker完成epoch PID均不同；随后协议earlyEOF失败epoch，再重建真实worker输出exact，无残留。

### 5.3 故障分类（测试协议替身，不进入生产）

|注入|结果|
|---|---|
|early EOF但worker rc0/status done|FAILED/EARLY_EOF，delivered<expected，不COMPLETED|
|extra4bytes|FAILED/INTEGRITY_MISMATCH，observed_excess=4，delivered≤expected，不装载extra|
|worker exit2/status failed|FAILED/CONSUMER_ERROR|
|Consumer run rc1|FAILED/CONSUMER_ERROR|
|rc0但graph_closed/cleanup缺失|FAILED/CONSUMER_ERROR|
|非4byte对齐输出|FAILED/INTEGRITY_MISMATCH|

每种失败typed exception携带可审计frozen result；finish再次抛同result；join返回同result；不静默回退旧WAV；lease/子进程/线程清理。

## 6. Windows worker启动验证

- 本机Windows 11 PowerShell环境、项目venv Python3.11，真实测试通过 `subprocess.Popen` 新解释器模块级worker入口启动；每个epoch独立PID。
- worker在子进程重新加载Project snapshot/plan/S1或S2 Builder/MLT runtime；未把父Qt对象、Graph或native句柄传入。
- 真实测试证明DLL/插件/runtime环境在独立worker可用（S1/S2七fps与phase12均成功）。

**未验证：**正式打包后的worker入口/独立exe或打包分发环境。当前启动器是源码/venv `sys.executable -m`；未来打包需提供合适worker command并在实际产物验证，不能假定本结果自动覆盖打包。

## 7. 未完成项/已知限制

- 未接Feeder/TimelineWindow/旧WAV/正式播放/UI/预览/Compiler/GPU/占位缓存；不宣称正式音频播放已完成。
- `decode_profile_authorized`仍是显式plan-bound attestation，不是生产profile verifier/registry；未放宽AAC。
- 7C-1严格整数采样规则未改；nearest-half-up候选及真实MLT half-up证据仍是后续独立工作。非整除suffix会在start前拒绝。
- 仅源码venv Windows worker启动已实测；打包worker未测。
- 有界仅指Python用户buffer/reader；MLT子进程内部C++缓冲/RSS可继续增长到平台，stop直接终止子进程，不靠等buffer空。
- 测试协议故障替身不是MLT native故障注入；真实MLT异常退出由早期research证据+完成清理/取消测试覆盖，未尝试故意破坏native堆。
- 未做正式长300s并发预览/Feeder吞吐/CPU/RSS验收；先前1842并发失败记录仍限制正式接入。

**交付停止点：独立可启动、读取、取消、校验、回收的连续PCM模块；尚未正式集成。**
