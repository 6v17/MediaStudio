# M2 G4.1实施前检查：真实TimelineHost到真实PCM播放链路

Status: **preflight/review only; no G4 Host test or production change is
implemented in this commit**. Base: `f75adcb9a267423cb8a06aed1af64cb129a840de`
(G3 complete).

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

本轮只新增预检文档，不修改生产代码或测试；G4.1测试待此检查确认后再实施。
