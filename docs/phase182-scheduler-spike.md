# Phase 1.8.2 · Step 2 — 独立 Bounded Latest-Wins 调度器 Spike

状态：**独立调度器验证通过；仍只存在于 `mediastudio.experiments`，没有接入正式 TimelineHost/时钟/WebChannel/React，没有做性能 A/B。** Python **111 passed in 57.91s**，Vitest **24 passed**。

- 调度器：[preview_scheduler_spike.py](../src/mediastudio/experiments/preview_scheduler_spike.py)；复用的实验 MLT worker：[preview_worker_spike.py](../src/mediastudio/experiments/preview_worker_spike.py)；证据脚本：[experiment_phase182_scheduler_spike.py](../scripts/experiment_phase182_scheduler_spike.py)；原始报告：[phase182_scheduler_spike.json](evidence/phase182_scheduler_spike.json)；测试：[test_preview_scheduler_spike.py](../tests/test_preview_scheduler_spike.py)。
- 本轮只做评审要求的 **Step 2**：有界队列、最新优先、token 过期拦截、快速 Seek A→B→C、暂停 settle。未改 `TimelineHost`、`_render_payload`、正式播放时钟、项目模型、编辑事务、React/WebChannel 或音频；没有测 GUI 心跳/GIL/FPS/CPU。

## 调度器契约

- 主线程状态机（实验模拟权威视图）：`generation / sequence_id / revision / epoch / mode`。真实 project/playhead 权威仍不在实验里。
- 请求 token 字段：`job_id, generation, sequence_id, revision, epoch, frame, requested_at`。`requested_at` 仅作观测，**不参与正确性判断**。
- **有界**：`in_flight` 最多1个已交给后端；`pending_latest` 最多1个，时钟更新只覆盖 pending，绝不把所有 tick 塞进 Qt 队列。
- **接受结果前**：必须匹配当前 generation/sequence/revision/epoch，必须是已派发的 active job（旧 job 不得释放新的 active job），`result.frame == ticket.frame`；同 epoch 不接受低于/等于已接受帧；可选 `max_lag_frames` 策略会把“虽按序但落后时钟太多的播放帧”标 `too_late`。
- **旧结果不会让主线程推进权威**：本实验只更新模拟预览状态/token；正式合入时 preview result 绝不能修改 project/revision/playhead/undo。
- **view epoch**：`begin_play`、`seek`、`pause`、`switch_context` 都会使旧 epoch 失效。时钟 tick 在播放中不递增 epoch，只在同一 epoch 递增帧号。
- **Pause settle 语义**：`pause(frozen_frame)` 立即保存冻结目标、`mode=paused`、`epoch++`、丢弃旧 pending、为冻结帧排 settle 请求；旧 in-flight 返回后因 `wrong_epoch` 被拒；只有当前新 epoch 的 settle 结果被接受才 `pause_settled=True` 并发 `pauseSettled(frame)`。暂停状态下的时钟 tick 被忽略，不能覆盖 settle。
- **快速 Seek**：每个 seek 更新 epoch、丢弃旧 pending，目标进入 latest pending；旧 in-flight 仍占唯一 worker 槽直到返回/被丢，期间不会并发派发第二帧。暂停中 seek 会把新的最终目标设为 settle frame；A→B→C 最终必须 C 落地才算 settled。

## 确定性假后端验证（非性能，流程可重复）

| 场景 | 结果 |
|---|---|
| 播放时钟连续 tick 0..9，第1帧仍在渲染 | 只派发 `[0]`；busy期间 pending被覆盖为新最新 `9`；`pending_overwritten=8`；max in_flight=1、max pending=1 |
| 释放第1帧结果 | 接受 `[0]` 后立即只派发 `[9]`；最终 accepted `[0,9]`，没有中间帧积压，最终 in_flight/pending=None |
| playing 中快速 seek A=100→B=200→C=300 | 旧 in-flight 仍为0；pending最新300；旧0返回 → `wrong_epoch`，随后只派发300；accepted `[300]`；迟到的旧结果再次被拒 |
| 暂停冻结2：旧in-flight0，tick1/2挂起，再pause(2) | epoch递增，冻结target2，旧结果被拒；pause_settled在接受前=false；当前epoch settle2结果接受后才true，settled事件`[2]`；暂停中 tick3=false |
| 暂停中 seek 100→180→250 | 最终 settle target/pending=250；100旧结果被拒；最终 accepted `[250]`、settled true、事件frame250 |
| token 维度定向过期 | 旧token分别得到 `wrong_sequence` / `wrong_revision` / `wrong_generation`，accepted均为0 |
| 旧 job 结果在新 active job 等待期间到达 | `wrong_job` 被拒，且**不清除/不释放**当前 active job；真 job 结果随后仍被接受 |
| result.frame 与 ticket.frame 不一致 | `result_ticket_frame_mismatch`，accepted0 |
| 可选 max_lag_frames=1：旧帧0落后到最新5 | 0被标 `too_late`，pending最新5最终落地 accepted `[5]` |

## 真实 QThread MLT Worker +调度器

用 Step 1 的 `PreviewWorkerSpike`（真实 MLT Session）作为后端，scheduler 负责派发/令牌；worker owner thread=39664，main=39864。

1. **播放式突发**：主线程连续 tick `0,15,30,...,225`（16次）不等结果。worker只收到 `[0,225]`；accepted `[0,225]`，两个结果都来自 worker owner thread39664。整体 max in-flight=1、max pending=1。
2. **真实快速 Seek**：连续 `seek 10 → 120 → 239`。派发序列 `[0,225,10,239]`；10的真实渲染返回因旧 epoch 被 `wrong_epoch` 拒绝；最终 accepted只有 `[239]`，图片结果来自 owner thread39664。
3. **真实暂停 settle**：`begin_play → tick5 → tick60 → pause(60)`。在5仍渲染时冻结60；5返回 `wrong_epoch`，只派发settle60，接受后 `pause_settled=true`、settled事件`[60]`、accepted该阶段只有`[60]`。
4. 全程 accepted `[0,225,239,60]`， dispatched `[0,225,10,239,5,60]`， requests enqueued22，pending overwritten14，拒绝reason计数 `wrong_epoch:2`。最终 snapshot mode paused、max in_flight=1、max pending=1；worker shutdown：session_closed=true、same_thread_as_create=true、thread_finished=true、close_ms约29.1。

## 没有做 / 不能据此宣称

- **没有性能结论**：未测 GUI 心跳、GIL、FPS、显示延迟、CPU/RSS或WebChannel/React；这只证明调度语义与token/lifecycle。
- **没有正式集成**：scheduler/worker 都未被 `TimelineHost` / `TimelineWindow` / 生产App导入；未改正式播放/音频。
- 实验的模拟权威是 scheduler 内部 fields，不是实际 `TimelineHost._playhead_frame`；正式合入前需把 seek/pause/edit/revision/sequence切换事件准确映射到 epoch/context，并保留真实权威。
- 这是“独立调度器 Spike”，不是完整 preview pipeline 集成或 Step3 真实窗口 A/B；Step3/瓶颈归因/是否合入及1.8.3均未开始。
- token/result 通过实验 Python回调传递，没有测 WebChannel 序列化/排队或 React `useRef` 二次守卫；正式合入时仍需在传输/React层做 defense-in-depth。
