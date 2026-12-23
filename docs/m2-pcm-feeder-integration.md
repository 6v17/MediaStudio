# M2 PCM Feeder — 正式 TimelineWindow 有限接入设计

状态：实现依据。范围仅限音频接入；PreviewWorker、PreviewSessionCoordinator、
React 显示协议与旧 WAV monitor 实现保持不变。

## 决策

1. **PCM 显式启用，默认仍走旧 WAV。** `TimelineWindow(pcm_playback=...)` 不传时不创建
   PCM 音频，也不改变旧路径。第一版 **不做自动 fallback**：PCM 启动/prebuffer 失败
   会取消 PCM 并向调用方报告错误；调用方要用旧 WAV 必须显式选择旧后端。旧 WAV 实现
   与缓存不改。
2. **自然结束允许音频 drain，drain 可被中断。** 视频到末帧时停止视频 timer、
   UI 进入 paused，PCM 状态转 `draining`。Feeder 继续读剩余 PCM、关闭 stdin，让
   ffplay 自然退出，之后做 EOF/字节数/cleanup 校验并释放。新的 Play、Seek、Pause、
   编辑停播或 close 都作废旧 token 并取消旧 drain，等待它清理后才可以启动新 epoch。
3. **授权必须由调用方显式提供。** 控制器/Feeder 不从 Project 内容推断授权，不接受
   默认授权。S1 fixture-scoped 的 `AudioDecodeAuthorization` 不能自动用于正式窗口；
   没有生产授权时 PCM 分支不可启动。真实视频项目由 planner 选择 S2 placeholder，
   调用方必须提供该模式所需的 placeholder 路径。
4. **audio token 独立于 preview epoch。** Host 的 `PCMPlaybackController` 自己生成
   单调递增 token；Feeder 的 ready/feeder-done/failed 回调及 Host 收到的事件都带 token。
   旧 token 的事件不能改变 UI 当前状态、不能启动视频、不能恢复计时器。预览 coordinator
   的 epoch/重建不参与音频身份。

## 线程与所有权

- `PCMPlaybackFeeder` 是唯一 feeder 线程；它调用 stream opener、拥有 `PCMChunkReader`、
  写 WAV header 与 raw s16le 到 ffplay stdin，并在该线程做全部阻塞等待和 teardown。
  `PCMChunkReader` 只有这一个消费者线程。
- GUI/控制线程不调用 `read_chunk`/`finish`/可能等待的 `stop`。控制请求只更新线程安全的
  取消状态并解除阻塞（`request_stop()`，必要时非阻塞 kill ffplay），随后 Feeder 线程
  用 S1 验证过的顺序 join writer、清理 handle、关闭 ffplay。
- 每轮 Play/Seek 创建全新 PCM epoch：fresh `start_pcm_stream(start_frame=目标帧)`、
  fresh worker/reader/ffplay。没有 pause/resume/reuse handle。
- 旧 Feeder 未完成清理时不启动新 Feeder。控制器把新请求挂为 pending，旧 Feeder 的
  terminal 事件到达后，才按最新目标创建新 epoch。被再次 supersede 的 pending 直接丢弃。

## Host 生命周期边界（唯一接缝集中点）

`TimelineHost` 仅增加可选 PCM 分支与一个主线程 poll timer：

- **Play**：若 PCM 显式启用且当前 state 为 paused/idle，以 rewind 后的当前 playhead
  调 `controller.request_play(frame)`；首帧/seek 后等 PCM `ready` 事件后才调用现有
  `_begin_video_playback()`。若 PCM 已在 starting/playing 或pending，不重复开始。
- **Pause / 所有编辑前停播**：现有 `_pause_playback()` 调 `controller.cancel(reason)`；
  旧 token 立即失效，旧 worker 清理可异步完成。它同时覆盖 Undo、导入、剪 edit 等
  已调用 `_pause_playback()` 的路径。
- **Seek（立即）**：播放中 seek 先作废旧 PCM epoch，并以目标帧 request 新 epoch；
  新 PCM ready 前不恢复视频播放 timer，不重启旧 ffplay。暂停时 seek 只作废 pending，
  不启动 PCM；下次 Play 从目标帧开始。
- **deferred Seek**：Preview 正忙时记录的目标帧仍由现有机制在 `_formal_after_idle()`
  应用；PCM 在那一刻才 cancel 旧 token、等待清理、以已应用的 playhead 建新 epoch，
  ready 后恢复视频 timer。旧 epoch ready/失败绝不能触发恢复。
- **自然结束**：`_formal_playback_tick` 到末帧后停止视频 timer、UI paused，调用
  `controller.begin_drain()`；不立即 kill ffplay。drain 的 terminal 事件只清理，不改变
  UI 状态；若用户已有新的 request，则旧 token 已被作废。
- **Close**：`TimelineHost.close()` 只发起 `begin_close(timeout)` 并立即返回，由主线程
  poll timer 继续消费清理事件。`TimelineWindow.closeEvent` 在 PCM 尚未确认清理时
  `ignore()`，直到 `pcmCloseFinished(True)` 才真正关闭；超时只发 `close_timeout`，
  保留 active 和轮询责任，不伪装成 `closed`。
- **`set_playhead_frame()` 播放中调用**：PCM 模式下视为不支持的直接导航并拒绝（或由
  上层路由成 playbackCommand seek），不能无操作地留下旧音频。正常前端 seek 走
  `playbackCommand("seek")`。

`PreviewSessionCoordinator.epoch`、generation/revision 可以用于日志，但不作为音频
token 的依据。每次 Pause、Seek、Play rewind、End、Close/失效都使 token 失效或递增。

取消清理以 `PCMStreamResult` 的真实资源字段为准：主动取消时
`worker_cleanup_verified` 按 PCM 合同可以为 False（它记录正常 graceful 标记），
Feeder 要求 `worker_exited/worker_returncode`、`reader_exited`、`pipe_closed`、
`lease_cleanup_ok`、无 `cleanup_error` 且 handle.closed，并确认 ffplay 已退出。
任何一项不成立只发 `cleanup_failed`，Controller 保留 active，禁止启动 pending。
Feeder 同时保留失败的 handle/proc 与原 terminal kind。`Controller.retry_cleanup()`
（Host 入口 `retryPcmCleanup()`）调用底层 `PCMStreamHandle.retry_cleanup(wait_timeout)`：
底层先确认原 coordinator 已退出并串行回收，只重试未完成的资源步骤，返回独立的
`PCMCleanupRecoveryResult`，原 frozen `PCMStreamResult` 保持不变。Feeder 只有在新
结果中 Worker/Reader/Pipe/Lease/closed 全部确认后才补发原 terminal 并释放 active；
再次失败继续 `cleanup_failed(cleanup_attempt)`，资源仍归 Controller 所有。
关闭过程中收到 `cleanup_failed` 会自动升级一次重试，超时不会伪装成 closed；
仍无法恢复时保留可诊断的失败状态和 `retry_available`。
`wait_timeout` 仅限制等待其他 retry 的恢复锁及原 coordinator 退出；一旦取得恢复锁，
实际 terminate/kill/Reader/lease 回收沿用底层已有内部有界等待，不会被该等待超时截断。

## 第一版明确不做

- 不自动回退旧 WAV，不中途热切后端，不删旧 WAV cache。
- 不改 PreviewWorker、Coordinator、React、预览 ack/阈值。
- 不承诺声学同步、设备 underrun 或物理显示；只验证本地生命周期/线程/清理与已接受
  的 S1 PCM 字节正确性。
- 不在没有生产 authorization 时把 PCM 分支设为默认或宣称安装态 UI 默认启用。
