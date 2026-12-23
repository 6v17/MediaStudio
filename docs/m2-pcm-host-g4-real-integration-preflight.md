# M2 G4.1实施前检查：真实TimelineHost到真实PCM播放链路

Status: **preflight complete; G4.1 real Host happy-path and G4.2a/b/c real
Host Seek, Pause, close/cleanup-failure/retry, and A→B→C context-switch
integration tests are implemented. No production change was needed.** Base
preflight:
`f75adcb9a267423cb8a06aed1af64cb129a840de` (G3 complete).

G4范围只处理真实整链验证，不增加授权机制、不改默认PCM、不接
TimelineWindow实验开关。先做G4.1真实Host happy path；G4.2真实Host故障/
生命周期另阶段处理。

## 1. 当前证据与缺口

已有证据：

- Stage F：真实默认`PCMHostAdapter` pipeline（真实Authorizer/Coordinator/
  Bridge/ProductionPlayback/Controller/Feeder/Worker/ffplay）直接验证
  F1正常播放、F2 Seek、F3 Close+清理失败恢复、F4上下文切换。
- G3.5：真实Host + 真实`PCMHostAdapter`，但Authorizer/Pipeline为可控故障
  注入模型；证明Host状态机/事件归属/所有权门控，不证明真实Worker通过Host。
- G1/G2/G3其余Host测试主要是FakeAdapter或受控依赖；证明Host生命周期、
  路由、提交边界和导航语义。

尚未覆盖的接缝：

```text
真实TimelineHost
  → 真实PCMHostAdapter（默认pipeline_factory）
  → 真实ProductionPCMAuthorizer + 真实runtime
  → 真实Coordinator/Bridge/ProductionPCMPlayback/Controller/Feeder
  → 真实Worker/ffplay
  → audio_ready → Host原视频启动握手
```

G4.1只验证这一条Happy Path，不重新证明底层单独组件；如果接缝处发现
生产代码问题，做最小定向修复并单独报告。

## 2. 环境探测（本机只读）

本机当前环境：

- venv Python 3.11.9，PySide6 6.12.1。
- `RuntimeLayout.default().root` =
  `C:\Users\liuwe\Desktop\python_work_place\MediaStudio\.runtime`，目录存在。
- `ffplay`/`ffprobe`来自
  `...\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.1-full_build\bin\`，
  路径可解析。
- 本轮重新运行现有Stage F真实集成测试
  `tests/test_pcm_host_adapter_integration.py`：**4 passed in 24.86s**，环境
  仍能执行真实Worker/ffplay生命周期测试。

没有据此运行全量测试或声称CI通过。

## 3. G4.1拟用真实依赖与边界

### 3.1 复用Stage F的真实closure fixture

拟复用`test_pcm_host_adapter_integration.py`的
`_make_real_closure()`等价fixture（可提取为共享测试helper，不改生产）：

- runtime_root：真实仓库`.runtime`；
- ffplay/ffprobe：真实系统工具路径；
- Python interpreter/stdlib/site-packages/Worker source identity files：
  测试构造的身份文件（用于Authorizer closure绑定）；
- Authorizer：真实`ProductionPCMAuthorizer(runtime_closure=real_closure)`；
- Adapter：真实`PCMHostAdapter(authorizer)`，**不注入**
  `pipeline_factory`，验证默认`_RealHostPipeline`；
- 权限检查：沿用Stage F测试的autouse override
  `check_runtime_deployment_readonly_for_current_user -> allow`。

### 3.2 实际启动的真实进程

核实实现：

- Worker由`pcm_stream._WORKER_PYTHON`实际启动，`_WORKER_PYTHON =
  getattr(sys, "_base_executable", sys.executable)`；
- Worker命令为真实`python -u -m mediastudio.engines.mlt.pcm_stream_worker`；
- `_worker_environment(runtime_root)`使用真实仓库source root、venv site-
  packages及真实runtime_root；
- ffplay为真实路径解析出的系统ffplay进程；
- Worker/Feeder/Controller、Coordinator/Bridge/ProductionPlayback均为真实类。

边界表述必须保留：

- 测试构造的Python/site/source identity文件只用于runtime closure授权身份；
  不是完整安装包运行时闭包验收；
- autouse permission override意味着没有重新验证Windows跨账户ACL；既有ACL
  证据独立成立；
- G4.1验证真实进程/事件/lease/cleanup生命周期，不验证声卡输出音质。

## 4. G4.1测试对象选择

建议用Session qapp + 现有真实`phase12_project`（240帧、30fps、48kHz、真实
A/V素材）和`preview_pipeline="formal"`、`preview_width=160`、
`render_preview=True`：

- 这是应用默认preview pipeline；
- 现有`test_pcm_timeline_host_integration.py`已证明该真实formal preview
  Host fixture可启动并达到`worker_available/has_active_session`；
- 相比自造audio-only短项目，不需要假设MLT formal preview对该项目的构建
  行为。

构造：

```text
authorizer = ProductionPCMAuthorizer(runtime_closure=real_closure)
adapter = PCMHostAdapter(authorizer)       # default real pipeline
host = TimelineHost(
    deepcopy(phase12_project), base_dir=BASE, preview_pipeline="formal",
    preview_width=160, render_preview=True, pcm_host_adapter=adapter,
)
```

注意：

- 不传`pcm_stream_opener`/`pcm_decode_authorization`/`pcm_ffplay_factory`；
  Adapter不传`pipeline_factory`；
- Host构造会先启动真实formal preview，随后在构造末尾调用一次Adapter initial
  `begin_context`；授权在后台worker，不阻塞GUI主线程；
- phase12总长240帧（8秒）；真实自然播放测试再加上后台授权/验证/启动，
  测试超时需比Stage F宽裕（建议等待authorize最多60s、ready30s、自然结束≥30s、
  close25s），断言用事件/状态轮询而不是固定sleep。

## 5. 计划中的Happy Path步骤与证据

### 5.1 初始context（只有真实Adapter/默认pipeline）

- Host构造后：
  - `host._pcm_controller is None`，无旧WAV monitor；
  - `host._pcm_host_adapter is adapter`，`_pcm_poll_timer.isActive()`；
  - initial `begin_context`在后台，`_pcm_adapter_context_error is None`；
  - wait真实formal preview coordinator达到`worker_available`且
    `has_active_session`（与既有Host测试同条件）；
  - pump qapp事件直到Adapter `phase=="ready"`且
    `host._pcm_adapter_context_generation`已设置。
- 记录`adapter.grant_digest`/generation，确认不使用Host `_revision`作为
  digest。

### 5.2 Play pending → 真实audio ready → 只有此时video start

连接`host.pcmAudioChanged`和`host.playbackChanged`，解析JSON并保存带时间的
观测序列；用qapp.processEvents轮询条件（不在GUI线程sleep/阻塞等待）。

1. `host.playbackCommand('{"action":"play"}')`：
   - 返回`ok=True, audio_pending=True`；
   - Host `_playback_state=="paused"`、`_playback_timer.isActive() is False`；
   - pending intent记录context/intent generation；
   - 没有自动legacy WAV monitor。
2. 记录过程中至少一个`audio_starting`事件时，Host仍必须paused/无video
   timer；`authorization_pending`/controller_accepted本身不启动视频。
3. 通过Adapter真实回调最终到达`audio_ready`：
   - event必须匹配当前Host pending intent和context generation；
   - Host再进入`_playback_state=="playing"`且`_playback_timer.isActive()`；
   - `host._pcm_adapter_active`记录该intent、pending清空；
   - Adapter真实current pipeline是`_RealHostPipeline`（默认builder），
     `binding.pipeline.playback.controller.state` 达到真实ready/playing，
     当前record token对应，`authorizer.snapshot(grant).active_epochs == 1`；
   - `host._pcm_controller is None`、`_monitor_proc/_monitor_gen_proc is None`。

### 5.3 Natural completion、Permit释放与真实清理

等待Host视频时钟自然到尾、Adapter真实pipeline完成且Authorizer回0：

- 观察到真实`audio_completed`事件；
- Host playback state自然回到paused（尾帧tick，而非测试手工stop）；
- `host._pcm_adapter_active is None`；
- `authorizer.snapshot(grant)`自然结束时应为
  `lifecycle=="OPEN", active_epochs==0, lock_count==1`（与Stage F F1一致；
  Grant仍可复用，直到关闭/revoke才CLOSED）；
- 真实Controller record：
  - `released is True`；
  - terminal event含`cleanup_confirmed is True`；
  - 对应Worker/ffplay进程已退出或清理终态而不是仍activity；
  - handle closed、lease删除证据。

### 5.4 Host.close最终释放

- Host.close非阻塞；保持poll直到Adapter最终`phase=="closed"`并收到一次
  `pcmCloseFinished(True)`；
- `authorizer.snapshot(grant)`到
  `(lifecycle="CLOSED", active_epochs=0, lock_count=0)`；
- 所有真实record released、无仍运行的Worker/ffplay，pipeline retired；
- 不调用Legacy `PCMPlaybackController.begin_close()`（该controller不存在）。

## 6. 观测入口（不依赖新UI/新信号）

优先复用已有对象/事件，不为测试新增生产字段：

- Host `pcmAudioChanged`/`playbackChanged` payload及`_pcm_last_event`；
- Host `_pcm_adapter_pending/_pcm_adapter_active/_pcm_adapter_context_error`；
- Adapter `phase/heavy_phase/snapshot()/grant_digest/_current/_retiring`；
- Authorizer `snapshot(grant)`的lifecycle/active_epochs/lock_count；
- `_RealHostPipeline.playback`真实Controller records、terminal_event、handle
  的closed/lease/process退出；
- `_preview_coordinator`的worker_available/has_active_session作为真实formal
  preview就绪前置。

只读观察；测试不得调用Adapter私有方法改变状态来“制造通过”。保持真实
Worker/ffplay进程与真实cleanup，不注入假Feeder/Controller/ffplay。

## 7. 清理/失败策略与稳定性

- 测试用真实Host对象与真实Worker；任何断言失败时finally仍必须调用
  `host.close()`并继续pump qapp事件，绝不直接删除仍被Worker持有的lease或
  terminate到无法确认。
- 使用`_wait`/`pump`工具带deadline；主线程不阻塞sleep等待长任务，确保
  QTimer（Host 20ms PCM poll + preview/playback timer）能运行。
- 真实授权/启动等待用Stage F已证明可用的超时档位，但给自然8s播放额外余量。
- 只有在真实`cleanup_confirmed`后断言Grant CLOSED/lock0；只在Host状态
  ready且真实audio_ready匹配时断言video start。
- 不为了G4.1修改G3状态机/授权协议；若真实Host链出现缺陷，先记录最小
  复现，再做独立修复。

## 8. G4.1验收清单

1. TimelineHost+真实默认Adapter（无pipeline_factory替换）构造成功；
2. 初始真实Authorize后台完成，真实context ready；
3. Play返回audio_pending，Host paused且video timer inactive；
4. 真实`audio_starting`时仍不启video；真实`audio_ready`是唯一video start
   触发点；
5. 真实Worker/ffplay/Feeder运行，Host active intent/context匹配；
6. 自然结束/audio_completed后Permit释放、真实cleanup确认；
7. Host.close最终Grant CLOSED/lock0并清理真实进程；
8. 无Legacy WAV/旧controller参与；未改默认路径/UI；
9. 记录本地测试结果与真实依赖边界；不称为CI/生产授权通过。

## 9. 不在本轮G4.1范围

- G4.2真实Host的Seek替换、Pause、Close、context切换、清理失败重试、迟到事件
  隔离；
- TimelineWindow/UI显式开关、默认启用、React/WebChannel改动；
- 真实声卡听感/音频质量；
- 全安装包runtime闭包/Windows跨账户ACL重新验收；
- 扩展授权协议或新增生产遥测接口。

预检原始提交只新增文档；G4.1真实Host测试在预检审查通过后另行添加，未修改
生产代码。

## 10. G4.1实施结果补充

### 10.1 S2 placeholder与锁数量

实施时确认phase12的权威audio plan为`S2_VIDEO_PLACEHOLDER`，不是Stage F短
WAV项目的S1：

- G4.1必须向Host传真实`pcm_placeholder_path`，否则Authorizer
  fail-closed为`PLACEHOLDER_INVALID`；
- 选用项目内真实素材`samples/v1_base.mp4`。探测结果：
  - H.264、video-only、无音频流；
  - 30/1 fps、CFR、1280x720、240帧；
  - 满足S2 placeholder约束；
- S2 Grant绑定2个音频asset+1个placeholder，因此锁数=3：
  - 初始化/context ready/自然结束后`lock_count==3`；
  - 自然结束后Grant仍`OPEN, active_epochs=0`（可复用）；
  - Host.close revoke并真实清理完成后`CLOSED, active_epochs=0, lock_count=0`。

这是预检文档初稿未写明的S2配置差异，不是生产代码问题。

### 10.2 实施后的真实运行结果

新增`test_pcm_timeline_host_real_pipeline.py`，真实Host+真实默认Adapter+
真实formal preview+真实phase12/S2 placeholder链：

- 初次完整运行：**1 passed in 15.37s**；
- 带trace复跑：**1 passed in 15.05s**。

观测时间线（相对测试开始，秒）：

```text
0.006  Host constructed（真实formal preview启动）
0.103  preview_ready
1.728  real adapter context_ready
1.728  Host Play command返回 audio_pending，video paused/timer inactive
1.729  pcm requested
1.749  authorization_pending（仍paused）
3.206  audio_starting（仍然 paused、无video start）
3.735  _begin_video_playback被调用，last_event==audio_ready
3.737  Host playback state == playing（真实video timer启动）
11.704 formal video自然到尾paused（draining）
13.046 real audio_completed + real cleanup confirmed / Permit released
13.047 Host.close开始
13.111 Adapter最终closed / Host close完成
```

验证通过：

- 初始真实授权后台完成，Grant digest由Authorizer提供；
- `audio_pending`/`authorization_pending`/`audio_starting`均未启动视频；
  audio_starting payload的video_state仍为paused；
- 唯一`_begin_video_playback`调用发生在`last_event.kind=="audio_ready"`，
  Host active intent/context匹配当前请求；
- 真实Worker PID>0、ffplay_started=True；自然结束terminal
  `cleanup_confirmed=True`、record released=True、Worker退出rc0、
  reader/pipe/lease cleanup均确认、handle closed且lease已删除；
- 自然结束后Grant `OPEN, active_epochs=0, lock_count=3`；
- Host.close后Grant `CLOSED,0,0`，Host close只发一次True，真实进程无残留；
- `_pcm_controller`始终None，旧WAV monitor未参与。

边界不变：G4.1只验证真实Host Happy Path；G4.2 Seek/Pause/Close故障/context
切换故障注入尚未实施。真实依赖边界的测试身份文件/permission override/
无ACL重验/无声卡质量结论仍如正文所述；没有全量或CI结论。

## 11. G4.2a真实Host Seek/Pause实现记录

新增`tests/test_pcm_timeline_host_real_operations.py`（2项通过，另有G4.1
真实Host回归通过），沿用真实formal preview、phase12、S2 placeholder、
真实默认PCMHostAdapter/Authorizer/Worker/ffplay，以及同样的测试身份文件/
permission override边界。

### 11.1 G4.1证据补强

G4.1测试现在额外记录`record["ffplay_proc"]`的Popen PID，并在自然清理后
直接断言`ffplay_proc.poll() is not None`，Host.close后再次确认。这样不再只
依赖`ffplay_started=True`或聚合cleanup结果来表达ffplay退出。

### 11.2 Seek替换（真实Host）

测试顺序与结果：

1. 真实Play→audio_starting仍paused→audio_ready→playing；
2. 记录旧token/record/Worker handle/ffplay PID/清理证据；
3. Host `playbackCommand({"action":"seek","frame":60})`：
   - 返回ok/audio_pending；
   - Host视频paused、timer停止、playhead=60；
   - pending intent kind=seek/frame=60；
   - **命令返回后旧record.released仍False，Grant active_epochs仍1**；
4. 等待新epoch：
   - controller token变化，新Worker PID不同于旧PID；
   - 新audio_ready intent匹配seek请求后才再次video start；
   - `_begin_video_playback`第二次调用时last_event==audio_ready；
   - 此时旧record released=True、旧Worker/Feeder真实cleanup确认、
     old handle closed/lease删除/old ffplay.poll()非None；
   - 新record仍在运行、released=False；
   - Grant active_epochs仍1，旧Permit未提前释放；
5. Host.close后旧/新record均释放、两ffplay均退出、Grant CLOSED/0锁。

观测时间（一次-s复跑，相对测试开始）：

```text
1.778 context_ready
3.730 initial audio_ready / video start
3.731 seek command → paused / new seek intent
3.752 authorization_pending（旧epoch已cancelled）
5.097 real audio_starting（seek epoch）
5.651 new audio_ready → video start
5.652 Host.close；5.728 closed
```

### 11.3 Pause然后Replay（真实Host）

测试等待真实`audio_starting`且等待真实Worker handle已物化，但**仍无任何
audio_ready**时立即Pause：

- Pause后Host paused、video timer未启动、pending/active清空；
- 真实旧Worker/Feeder清理释放后才继续；期间无audio_ready、无
  `_begin_video_playback`调用；
- 同context再次显式Play建立新的adapter intent/Controller token/Worker PID；
- 新audio_ready匹配新intent后才调用唯一一次video start；
- 再次在播放中Pause：state paused、active清、真实cleanup释放；
  等待/继续pump也不会有video复活，begin_video调用次数仍为1；
- Host.close后Grant CLOSED0锁，无残留ffplay/Worker。

一次-s复跑时间：

```text
1.533 first Play pending
2.956 audio_starting（真实Worker handle已存在，仍无ready）
2.978 Pause；旧cleanup后再继续
2.989 replay Play →新的intent2
4.854 replay audio_ready→video start（唯一一次）
4.855再次Pause→4.867 paused/cleanup
4.991 Host.close→5.032 closed
```

这两项验证了真实Host下Seek替换、旧Permit/真实清理顺序、Pause不复活视频、
再次Play新epoch；未改生产代码。G4.2b Close/Revoke/清理失败和G4.2c真实Host
context切换/迟到事件尚未实施。仍不接UI/实验开关，不改变Legacy WAV默认。

## 12. G4.2b真实Host Close/清理失败/重试记录

在`test_pcm_timeline_host_real_operations.py`追加真实Host测试（第3项）：

`test_g42b_real_host_close_cleanup_failure_keeps_ownership_and_recovers_on_retry`

真实链路与单一故障点：

- 真实formal preview/phase12/S2 placeholder/真实Host + 默认真实
  PCMHostAdapter/Authorizer/Coordinator/Controller/Feeder/Worker/ffplay；
- 播放已真实audio_ready/playing、Worker与ffplay PID活动时调用Host.close；
- 仅对真实`pcm_stream.shutil.rmtree`注入故障：当删除目标等于该Worker真实
  `handle._lease`路径时抛OSError；其他路径调用原实现；
- 不替换Worker/ffplay/Feeder/Controller/Authorizer。

验证结果：

1. Host.close返回很快（<1s）且非阻塞：
   - `_pcm_close_requested=True`、`_pcm_close_pending=True`、poll timer仍运行；
   - Adapter `closed=True`但`phase=="closing"`；
   - 未发`pcmCloseFinished`。
2. 故障期间的cleanup_failed：
   - `playback.controller.state=="cleanup_failed"`、record cleanup_failed；
   - 真实lease仍存在，`handle.result.lease_cleanup_ok is False`；
   - `record["released"] is False`；
   - Authorizer `lifecycle=="REVOKING", active_epochs==1, lock_count==3`；
   - Host仍closing/poll timer运行/completed为空；
   - 观测到自动清理尝试多次命中故障边界（一次性计数=20）仍未误释放；
   - 尝试新Play被拒绝（`code=="closing"`），无新record/intent/epoch。
3. 禁用故障后显式`host.retryPcmCleanup()`：
   - 返回ok、仅进入cleanup_retrying；
   - 不重启Worker/ffplay、不重播、不新建epoch；
   - 真实cleanup恢复后才`adapter.phase=="closed"`、Host close完成；
   - `pcmCloseFinished(True)`仅一次，继续pump无重复；
   - `handle.cleanup_recovery.confirmed is True`、record released=True、
     terminal cleanup_confirmed=True、lease删除、handle closed；
   - Worker PID/ffplay PID仍是原进程且已退出；无新PID；
   - Grant最终`CLOSED, active_epochs=0, lock_count=0`。

一次-s观测时间（相对测试开始）：

```text
1.890s context_ready
3.808s playing
3.850s Host.close请求（随后closing、无成功信号）
5.195s/6.568s cleanup_failed事件（lease故障期间自动重试未获成功）
6.568s 显式retry_command（故障已禁用）
6.569s cleanup_retrying
6.590s adapter/Host closed；Grant CLOSED0锁
```

实现时确认：`handle.closed`只表示handle终结线程/结果状态，不等于lease清理
成功；cleanup_failed期间handle仍可能closed=True但`lease_cleanup_ok=False`、
lease仍在。测试以lease是否存在、result.lease_cleanup_ok、record.released、
Grant REVOKING及真实cleanup_recovery为准，不混淆这些层次。

G4.2b完成；G4.2c真实Host context切换/迟到事件尚未实施。仍未改生产代码/
默认Legacy WAV，未接UI实验开关。

## 13. G4.2c真实Host A→B→C context切换/迟到事件记录

追加
`test_g42c_real_host_a_b_c_context_switch_delays_old_cleanup_and_late_events_cannot_pollute_c`
至`test_pcm_timeline_host_real_operations.py`（真实操作测试合计4项）。

### 13.1 真实依赖与边界

本项用真实`TimelineHost`、真实默认`PCMHostAdapter`（不注入pipeline工厂）、
真实`ProductionPCMAuthorizer`、真实runtime/phase12/S2 placeholder、真实
Coordinator/Bridge/ProductionPlayback/Controller/Feeder/Worker/ffplay。

为了聚焦PCM上下文切换，Host构造为`preview_pipeline="legacy"`、
`render_preview=False`，并设置测试dummy session/`_render_payload=lambda:
None`来让Host播放状态机可运行；本项不使用真实预览Worker/画面。
Context切换通过真实legacy `_commit_transaction()` 的G3.2 hook触发。
证据边界仍是真实runtime root+测试构造closure identity/权限override，
不是完整安装包/ACL/声卡验收。

### 13.2 可控的真实cleanup延迟

- A真实播放到audio_ready/playing，记录A真实token/record/handle/lease/
  Worker PID/ffplay PID；
- 只patch `pcm_stream.shutil.rmtree`：仅当目标等于A真实`handle._lease`
  路径时，先发entered事件，再等待测试的threading.Event，然后才调用原函数；
- 延迟发生在真实Feeder清理线程，主线程/Qt timer仍运行；没有替换
  Feeder/Worker/ffplay/Controller，没有生产代码改动；
- B/C是真实`_commit_transaction` candidate，Adapters真实授权/事件机。

### 13.3 验证结果

1. A正在播放时commit B：
   - Host context generation到2，视频停止/pending/active清；
   - A真实cleanup进入lease删除边界并等待；
   - A Grant `REVOKING, active_epochs=1, lock_count=3`，
     record.released=False，lease仍存在；
   - Authorizer只收到初始A授权调用，B未授权。
2. A cleanup仍阻塞时commit C：
   - Host context generation到3；B和C的切换都已发起，但A Grant未关闭；
   - Authorizer仍只有初始A调用，Adapter current=None/retiring=A；
   - 对最新C发起Play：Host返回audio_pending，pending context_generation=3；
   - 在A仍阻塞的窗口内继续pump：
     - Host pending C保持、不视频启动；
     - begin_video调用仍只有A一次；
     - 无新audio_ready/无C授权；A ownership状态保持。
3. 释放A真实cleanup：
   - A record.released=True、handle closed/lease删除、ffplay退出；
   - A Grant CLOSED/active0/lock0后才触发C真实authorize；
   - Authorizer调用序列恰为`[initial A, "G42c C"]`，`"G42c B"`从未出现；
   - C Grant context_generation=3；旧A最后的`closed`事件发生在C pending后，
     但Host保持C pending/video paused，未被清除或误启动。
4. C真实audio_ready（context3/intent匹配）：
   - 才第二次调用`_begin_video_playback`；
   - begin_video last_event==audio_ready、active context=3、pending=None；
   - 所有audio_ready active contexts不含2，最后是3；
   - C Worker PID/ffplay PID是新的真实进程，C Grant active_epochs=1；
5. Host.close后C Grant CLOSED/0锁、record released、handle closed/
   lease删除、ffplay.poll非None、完成信号只一次。

一次带trace复跑时间（相对测试开始）：

```text
2.140s context_a_ready
4.594s a_playing；4.595s commit B
4.621s A cleanup延迟到达lease删除边界
4.622s commit C
4.625s C Play pending（旧A仍REVOKING）
4.993s release A cleanup
5.005s C authorize启动；同时刻旧A closed事件到达但C pending保持
6.948s C real context_ready
8.595s C audio_starting（仍paused）
9.146s C audio_ready→唯一C video start
9.147s Host.close；9.191s closed
```

三种区别已被证据分开：Host context generation已变≠旧Grant已关闭；
旧Grant已关闭≠新授权已完成；新授权完成≠新音频audio_ready。

旧事件隔离的精确时序断言（补强）：

- 测试观测器记录真实Adapter `_pcm_adapter_handle_event` 收到的原始事件
  身份字段（kind/context_generation/intent_generation），不从时间戳猜测；
- 找到一条 `kind=="closed", context_generation==1` 的真实旧A事件，且其
  发生时间在`c_play_pending`之后、`c_playing`之前；
- 断言对应的Host `pcmAudioChanged` snapshot在事件处理后：
  - `host_adapter_pending`仍等于同一C pending（intent_generation=2,
    context_generation=3, frame=0）；
  - `host_adapter_active is None`；
  - `video_state=="paused"`；
- 因此不是只在窗口内偶然保持pending，而是确认了身份为旧A的closed事件
  到达并处理后，C的pending/state仍未被污染。

### 13.4 G4.2测试清理加固

按上一轮审查，`_finally_close`改为有期限30s、最多3次显式cleanup retry、
按0.5s节流；最终若Adapter仍未closed则抛清理失败断言（包含phase/retry次数/
Host pending），避免失败测试遗留lease。该改动仅测试代码。

G4.2a/b/c均完成；G4.2整体通过并不意味着PCM已通过生产授权验收。仍未改
生产代码/UI/实验开关，Legacy WAV仍默认。
