# M2 PCM：Coordinator → ProductionPCMPlayback → Controller 桥接设计

Status: **design frozen; Stage C/D and Stage E1/E2 are implemented; E2 uses a
controlled Feeder/handle. E3/E4 use the real PCMPlaybackFeeder/_open_epoch/
Worker/ffplay through Coordinator→Bridge→adopt. Verified E3 natural
completion and E4 real cancellation (before Worker start/while playing),
real seek replacement, and real lease-cleanup-failure retention/block/Revoke/
retry recovery. E4-C real Close/Revoke races are also verified: close while
playing, close with an unconfirmed failed cleanup + automatic/manual retry,
and close+revoke interleaving. TimelineHost integration and default PCM
remain unimplemented**.
Scope: 设计 `PCMAuthorizationCoordinator` 到现有 `ProductionPCMPlayback` /
`PCMPlaybackController` 的异步交接。本文档不修改 TimelineHost、正式 GUI、
Controller、Feeder 或默认播放路径；Legacy WAV 仍是默认路径。

## 1. 已存在且不能混淆的三个事实

1. **Authorization ready**：`PCMAuthorizationCoordinator.poll()` 消费当前
   VERIFIED Ticket，在主线程调用 Authorizer commit，签发了一个
   `EpochPermit`。Coordinator 先在 `_owned_permit` 中暂存；此时**没有
   Controller token、没有 Feeder、没有 Worker、没有 ffplay**。
2. **Permit taken/handed**：调用方通过 `take_permit()` 取得明确的
   `CoordinatedEpochPermit`，再交给 playback 层。此时 Permit 归调用方/
   playback 层，Coordinator 不再自动回收。
3. **Audio ready**：Controller 的当前 token 收到真实 Feeder 的 `ready`
   事件，说明 Worker 已启动并完成预缓冲。只有这个事件能触发
   `_begin_video_playback()` 或恢复视频 timer。

Authorization ready 与 Audio ready 必须是两个不同事件。桥接层不能将
`resultReady("ready")` 转发成播放开始信号，也不能让旧 Controller token 的
`ready` 启动新请求对应的视频。

## 2. 拟议组件与职责

### 2.1 `PCMPendingPlaybackBridge`（新类，名称暂定；尚未实现）

位于 `TimelineHost` 与既有 playback/coordinator 之间，主线程使用；拥有
当前 UI 意图的记录，但不拥有 Authorizer、Grant 或已交给 Controller 的
Permit。

主线程 API（Stage C 的纯 Python `PCMPendingPlaybackBridge` 已实现；无 Qt
依赖，尚未接到 Host）：

```text
set_context(grant, project_revision) -> generation # 项目切换；不 revoke 旧Grant
request_play(frame, project_revision) -> BridgeCommand
request_seek(frame, project_revision) -> BridgeCommand
pause(reason)
close(timeout_s) -> pending/closed status       # 非阻塞；不直接等待清理
poll() -> list[BridgeEvent]
snapshot() -> 仅用于测试/状态显示的诊断快照
```

`BridgeCommand` 至少包含：

- `intent_generation`（等同于本次 `coordinator.request_epoch()` 返回的
  GUI request generation）
- `state`: `auth_pending`
- `audio_pending`: `true`

`BridgeEvent` 至少区分：

- `authorization_denied` / `authorization_failed`（带 Authorizer code）
- `cancelled`（Pause/Seek/Close/项目切换/新意图）
- `audio_starting`（可选状态通知，不是 ready）
- `audio_ready`（**仅来自当前 Controller token 的真实 Feeder ready**）
- `audio_failed`、`cleanup_failed`、`closed`

Bridge 必须保存并校验关联：

```text
intent_generation ↔ coordinator request generation
                  ↔ taken permit id / grant id / project revision
                  ↔ ProductionPCMPlayback controller token
```

### 2.2 `ProductionPCMPlayback.adopt_epoch_permit()`（拟新增）

现有 `ProductionPCMPlayback.request_play(frame)` 是同步测试/探针兼容入口，
内部会调用阻塞的 `authorizer.acquire_epoch()`。**桥接路径不得调用它。**

拟新增明确接管的入口：

```text
adopt_epoch_permit(permit, *,
                   frame,
                   request_generation,
                   request_id,
                   project_revision) -> HandoffResult

HandoffOutcome = REJECTED_BEFORE_CONTROLLER | ACCEPTED | OWNERSHIP_UNCERTAIN
```

语义：

1. 只接受由同一 Authorizer、同一 Grant 的 Coordinator 已 `take_permit()` 的
   Permit；不接受 Ticket、不接受调用方新建的 Permit。
2. 不再调用 `prepare/verify/commit/acquire_epoch()`；只做短锁的所有权交接
   前校验。建议给 Authorizer 增加只读短锁查询，例如
   `validate_unstarted_permit_for_handoff(permit, grant)`：
   - permit属于该 Authorizer/Grant；
   - permit仍在该 Grant 的活动 permits 中；
   - 尚未调用过 `authorization_for_stream_start()`（即尚未授权 Worker launch）；
   - Grant仍OPEN，permit的 generation 与当前 grant context匹配。
3. 校验通过后，使用与现有同步路径相同的 Controller
   `request_play(frame, context={"token": token, "permit": permit, ...})`
   提交给 Controller；不得在调用前额外增加一次完整 closure/权限扫描。
   Controller仍会对当前项目 snapshot做最终的
   `authorization_for_stream_start()` 校验并标记该 Permit 为 launched。
4. 返回明确的、可判定的 `HandoffResult`，而不是让调用方靠异常类型推断所有权：
   - `outcome`：下表三个值之一；
   - `token`：仅ACCEPTED时存在；
   - `permit_id`、`request_generation`、`request_id`：用于关联诊断；
   - `code`/`message`：拒绝或不确定原因。
5. `outcome == ACCEPTED` 返回后，Permit所有权归
   `ProductionPCMPlayback`/Controller；Coordinator已失去所有权，不得再释放它。

| `HandoffOutcome` | 含义 | Permit归属 | Bridge动作 |
|---|---|---|---|
| `REJECTED_BEFORE_CONTROLLER` | 可以证明`controller.request_play()`从未被调用；Playback已完成`release_unstarted_permit()` | 已归还Authorizer；不产生token/record | 旧intent结束；可报告稳定拒绝码 |
| `ACCEPTED` | Controller已接受并返回token；Playback已建立records | Playback/Controller | 记录 `intent_generation ↔ token ↔ permit_id`；等真实Worker ready |
| `OWNERSHIP_UNCERTAIN` | Controller调用已发生但未得到可信接受结果，或未启动回收未能确认成功 | **Permit仍归Playback持有**，active_epochs不减少 | 抑制新handoff，取消已知token（如可得），等待真实终态清理；不得调用未启动回收或伪造证据 |

### 2.3 交接失败必须区分“Controller未接管”和“可能已启动”

必须避免伪造 Feeder `CleanupEvidence`，也必须区分以下两种失败：

| 发生位置 | Permit 处置 |
|---|---|
| Bridge take 之后、调用 `adopt_epoch_permit` 之前，身份/项目revision/当前generation不匹配 | Bridge 立即 `release_unstarted_permit(permit, reason=...)`；不调用 Controller |
| `adopt_epoch_permit` 在自己的前置校验中拒绝（closed、cleanup_failed、owner/grant不匹配等），且**尚未调用** Controller.request_play | `ProductionPCMPlayback` 负责调用 `release_unstarted_permit()`；只有回收确认成功才返回`REJECTED_BEFORE_CONTROLLER`；Bridge不得重复释放 |
| `controller.request_play` 返回前抛出，调用方未能证明 Controller未修改token/未启动Feeder | 返回`OWNERSHIP_UNCERTAIN`：保留 playback record/permit；取消该 Controller token，走真实终态清理路径。不得走未启动回收 |
| Controller已接受并创建 token/record | 所有权转给 Playback/Controller；后续 Pause/Seek/Close 只取消 token，Permit只由 `_drain_confirmations()` 在真实清理证据完整后 `release_permit()` |
| Feeder/Worker可能已调用 `authorization_for_stream_start()` 或启动 | `release_unstarted_permit()` 必须返回 `permit_may_be_started`，不得被当成回收成功 |
| `REJECTED_BEFORE_CONTROLLER`路径中`release_unstarted_permit()`本身失败或不能确认回收 | 不得再声称REJECTED；降级为`OWNERSHIP_UNCERTAIN`，保留记录并进入清理/人工恢复路径 |

建议实现时，`ProductionPCMPlayback` 在调用 Controller 前完成所有它能预检的
拒绝条件（已closed、`cleanup_failed`、frame非法、permit无效等）。一旦调用
Controller 的 `request_play`，若其抛异常但无法证明尚未污染token/Feeder，
就返回 `OWNERSHIP_UNCERTAIN`，不走未启动回收。Bridge不得根据“抛了异常”
推断Permit已经回收；只有返回的`HandoffOutcome`能决定所有权。

### 2.4 Authorizer 只读交接查询（设计前置项）

当前没有专门给 handoff 用的“活动、未launch permit”短锁查询公开API。
接口决定：实现桥接前增加这个只读方法，不能让 Bridge 通过 Python 私有字段判断：

```text
validate_unstarted_permit_for_handoff(permit, grant) -> None/raise PCMGrantError
```

此查询不改变 Grant generation、不增加 active_epochs、不消费/取消Ticket、
不标记 launched。`authorization_for_stream_start()` 仍是真实的最终流启动
授权和 launched 标记点。

## 3. 主线程轮询与调用顺序

Coordinator 默认自己启动10ms QTimer。接入 Bridge 后建议 Coordinator 使用
`poll_interval_ms=0`，由 Bridge/Host 的现有主线程 PCM tick 统一驱动，避免
两个 timer 交错造成额外竞态：

```text
Bridge.poll()                         [唯一主线程 tick]
  1. playback.poll()                  [先消费旧 epoch 的队内事件]
       → Controller处理 Feeder events
       → ProductionPCMPlayback在真实清理确认后归还旧 Permit
       → 先更新 cleanup_failed/closed 等终态，再把旧token事件交给Bridge
       → 若旧epoch的 cleanup_failed/closed 使当前/旧请求失效：
          Bridge必须在 coordinator.poll() 前 invalidate/close 对应授权请求
  2. coordinator.poll()               [再消费授权结果]
       → Authorizer commit只在 Coordinator 内部发生
       → 只接受当前 generation/request snapshot 的 ready
  3. 当前授权 ready：
       → 再检查 playback.cannot_accept_handoff 的最新状态
          （刚消费到cleanup_failed时必须在这里拒绝；不得take）
       → take_permit()
       → adopt_epoch_permit() [同一调用栈，不让出事件循环]
       → 按 HandoffOutcome 的 ACCEPTED/REJECTED_BEFORE_CONTROLLER/
         OWNERSHIP_UNCERTAIN 处理，不得靠异常类型猜所有权
  4. 如有必要，再调用 playback.poll() 处理本轮新交接产生的 Playback 事件；
     仍只把当前intent、当前已接受token的 Feeder ready 映射为 audio_ready
```

`coordinator.resultReady` 仍可作为通知信号，但 Bridge 的确定性入口应是
`coordinator.poll()` 返回的结果和同一tick的 `playback.poll()`；不能在
授权ready的signal槽里直接开始视频或跳过 `take_permit()`。

**为什么必须先poll旧 playback 事件：**旧 epoch 的 `cleanup_failed` 可能已在
Feeder/Controller inbox 中、但上一tick尚未消费；Playback当前可见状态看起来
正常。如果先poll Coordinator并take/handoff，下一轮才读到旧`cleanup_failed`，
就会违反“cleanup_failed时禁止新handoff”。因此必须先 `playback.poll()` 更新
终态；一旦看到 cleanup_failed/closed 对当前意图不利，就在 `coordinator.poll()`
之前 `invalidate/close`，这样即使后台已经VERIFIED，也不会被commit/新Permit。

`adopt_epoch_permit()`自身仍必须在调用Controller前检查Playback最新终态和
活动records（closed、cleanup_failed、旧的未确认清理等），不能只依赖Bridge
在上一tick看到的快照或刚做完的一次poll。检查与Controller调用在同一主线程
同步调用栈中，中间不能处理新的Qt事件。

若 `poll()` 的 timer 回调被Qt合并，最多延迟一个 UI event-loop 周期；不能
从工作线程调用 Coordinator 或 playback 的任何会修改状态的 API。

## 4. 桥接状态机

### 4.1 单次意图的状态

| 状态 | 进入条件 | 谁持有许可/资源 | 视频 |
|---|---|---|---|
| `AUTH_PENDING` | Bridge 调用 `coordinator.request_epoch()`；Controller尚未收到新请求 | Coordinator 的PREPARED/VERIFYING Ticket；**无Permit** | 不能启动；已有视频按 Host/Pause 语义停止 |
| `AUTH_READY_TRANSIENT` | 本tick已先poll Playback；`coordinator.poll()`返回当前request ready | Coordinator暂持 `_owned_permit`；同一主线程调用栈内马上 take | 仍不能启动 |
| `HANDOFF` | Bridge已take | Bridge/ProductionPCMPlayback | 仍不能启动 |
| `AUDIO_STARTING` | Controller.request_play已接受并返回token | Playback/Controller；可能已有Worker线程启动 | **仍不能启动** |
| `AUDIO_READY` | Controller.poll返回当前token Feeder `ready` | Playback/Controller；Worker/ffplay运行 | Host可调用 `_begin_video_playback()` |
| `AUTH_DENIED/AUTH_FAILED` | Authorizer拒绝或commit失败 | 无Permit（或已回收未启动Permit） | 不启动 |
| `CANCELLED` | 新Play/Seek/Pause/项目切换/编辑/Close使旧intent失效 | 若已handoff，Playback/Controller仍持有旧Permit直到真实清理；不能由Coordinator释放 | 不启动旧意图；旧ready/terminal事件不得恢复视频 |
| `CLEANUP_FAILED` | Controller报告cleanup未确认 | Playback/Controller保留Permit和锁 | 禁止新handoff/Worker；人工retry清理 |
| `CLOSED` | close后的终态 | 所有旧epoch终态确认并释放后关闭 | 不恢复 |

`AUTH_READY_TRANSIENT`/`HANDOFF` 不应作为可供宿主启动视频的状态。它们应在
同一个 `Bridge.poll()` 调用栈内完成或失败；若中途抛出
`PCMCoordinatorThreadError` 或 `adopt_epoch_permit` 返回非ACCEPTED，不得留下
半交接状态。只有 `HandoffOutcome` 能决定所有权，异常类型不决定。

### 4.2 `resultReady("ready")` 到达时的必检条件

0. 本tick已经先执行 `playback.poll()`；若它消费到旧epoch的
   `cleanup_failed`/`closed` 并对当前intent不利，Bridge已在此前
   `coordinator.invalidate/close`，因此旧generation不会进入以下接受流程；
1. Bridge未closed；
2. `result.request_generation` 等于当前intent的generation；
3. 当前intent的 frame 是最新意图（Play/Seek尚未被Pause/Close/项目切换覆盖）；
4. 当前project revision等于发起request时的captured revision；
5. `coordinator.take_permit()` 返回非None，且 wrapper 的
   `request_generation/request_id/grant_id/project_revision` 均匹配；
6. `authorizer` 的只读handoff查询确认Permit仍active/未launch/Grant OPEN；
7. 刚poll过的Playback未closed/`cleanup_failed`，且
   `adopt_epoch_permit` 内部还会再检查一次最新终态/records。

任何一项不满足都不得调用Controller：

- 若只是generation/revision过期：Coordinator的invalidate/下一次request已经
  或将会回收它；Bridge不得take或take后立即回收。
- 已经take但后续校验失败：只能 `release_unstarted_permit()`，不能伪造
  Feeder证据。
- `adopt_epoch_permit` 返回 `OWNERSHIP_UNCERTAIN` 时：Bridge不得自行调用
  `release_unstarted_permit()`，不得把Permit从记录中删除；保留等真实清理。

### 4.3 用户动作映射

| 用户/项目事件 | Coordinator/Bridge动作 | Playback/Controller动作 | Permit |
|---|---|---|---|
| Play（新epoch） | `coordinator.request_epoch()`；返回 `audio_pending` | 旧活动epoch先 `cancel("superseded")`；等待新授权ready后才handoff | 旧epoch的Permit不动；新auth尚未产生Permit |
| Seek | 先取消旧授权请求/递增intent gen；再为新frame请求epoch | `cancel("seek")`旧token；不让旧token ready启动视频 | 旧Permit等真实清理；新Permit只在handoff后存在 |
| Pause | `invalidate("pause")`；当前intent失效 | `cancel("pause")`；停止视频timer | 未take：Coordinator回收；已handoff：只等Controller清理证据 |
| Close | `coordinator.close()`；不再接受新请求 | `begin_close(timeout)`非阻塞；窗口继续等待现有`pcmCloseFinished` | 未take回收；已handoff等待终端确认 |
| 项目切换/Edit | 递增intent/修改context；旧result一律丢弃 | 取消旧token/旧audio；Grant owner决定是否revoke旧Grant | 旧Grant的active Permit只能等待真实清理 |
| 旧异步结果晚到 | generation不匹配：丢弃；不take不handoff | 无动作 | 未take的readyPermit由Coordinator的invalidate/close回收 |
| 旧epoch `cleanup_failed` 已入队但上一tick未读 | 本tick先`playback.poll()`消费到终态；在`coordinator.poll()`前invalidate/close | 更新cleanup_failed；保留active/record，禁止新handoff | 新Ticket不commit/不发Permit；旧Permit保持active等真实清理 |
| cleanup_failed | 不允许新handoff | 保留active/record，禁止启动pending | 必须保持active，直到有完整真实清理证据 |

### 4.4 三个独立 identity

- **GUI request generation**（Coordinator维护，主线程）：决定“这是不是当前
  用户意图”。失效只代表旧结果不得被采用，不代表已发出的Permit被撤销。
- **Grant generation/lifecycle**（Authorizer维护）：决定“这个Grant现在能否
  为新epoch commit Ticket/发Permit”。不代替Controller token。
- **Controller token / Permit id**：决定“某个已接受的epoch是谁、何时允许
  Worker启动、何时能按清理证据释放”。

Bridge只协调映射，不合并这三者；任何一步不得用GUI generation直接释放
Permit或启动Worker。

## 5. 现有 Host 握手保留

未来真正接 TimelineHost 时，仍保留现有
`audio_pending → Controller/Feeder ready → _begin_video_playback()`：

```text
Host Play命令
  → Bridge.request_play(...) 返回 {"audio_pending": true}
  → Host return，不调用 _begin_video_playback()
  → [背景] Coordinator验证/commit
  → [主线程] Bridge take + handoff + Controller.request_play
  → Controller state starting / switching，仍不启动视频
  → [以后某个tick] Feeder ready(current token)
  → Bridge.poll发出 audio_ready，Host校验intent generation/revision
  → Host才调用 _begin_video_playback()
```

`audio_pending` 的含义必须是“当前intent仍在等待授权或等待真实音频ready”，
不能把授权ready当作audio_pending已完成。授权denied/failed需返回明确错误，
不启动视频，不自动回退到Legacy WAV。

## 6. 状态转换测试方案（实现前先定义，不依赖真实等待）

测试建议分三层：

1. **纯 Bridge 状态机**：注入可控 Coordinator/Playback 替身，手动投递
   `auth pending/ready/denied`、`adopt rejected`、`controller ready/cleanup`
   事件，断言无真实线程/时钟依赖。
2. **真实 Authorizer + Coordinator**：使用项目现有可控慢验证 hook
   （在 `_validate_environment` 或 `verify_epoch_verification` 处阻塞/注入
   异常），真实两段准入/容量/generation规则，不启动真正Worker。
3. **真实 ProductionPCMPlayback/Controller/Feeder**：只在桥接状态机测试
   通过后接真实媒体；启动全部用带token的fake feeder或现有test opener，最后
   才用真实Worker做happy path。

必须至少覆盖：

| # | 场景 | 期望 |
|---:|---|---|
| 1 | Play进入慢verify，未ready | Bridge=`AUTH_PENDING`；Controller.request_play调用次数0；无Permit；无`audio_ready`；Host不启动视频timer |
| 2 | 当前verify成功 resultReady(ready) | 同一tick检查generation/revision/grant；take一次；handoff传入的原Permit与take相同；之后Coordinator所有权已清 |
| 3 | resultReady为旧generation / 旧revision / 旧grant | 不take、不handoff、不启动Controller；旧未领取permit最终被回收 |
| 4 | verify denied / failed / ticket_expired | 事件为授权拒绝；无Controller调用，无Permit，无视频 |
| 5 | 授权ready但Controller `cleanup_failed`（含刚在步骤1 poll中才读到的情况） | 步骤1先更新终态；若当前intent受影响，在coordinator.poll前invalidate/close；不得take/handoff；不启动pending；无新Permit（若已有未takePermit则release_unstarted，active回0） |
| 6 | take后Controller在接管前明确拒绝（closed/非法frame等） | `adopt_epoch_permit`返回`REJECTED_BEFORE_CONTROLLER`；`release_unstarted_permit`恰好一次；无Worker；无伪造CleanupEvidence；Coordinator若再次释放得到错误/不重复成功 |
| 7 | Controller.request_play在可能已创建token/启动Feeder后抛异常 | `adopt_epoch_permit`返回`OWNERSHIP_UNCERTAIN`；不调用未启动回收；保留playback record/permit并取消token，等待真实终态清理；Bridge不得把异常当回收成功 |
| 8 | handoff成功但Feeder尚未ready | `AUDIO_STARTING`；`audio_ready`计数0；Host不启动视频 |
| 9 | 只有当前Controller token收到Feeder ready | `audio_ready`恰好一次，Host can begin video；授权ready本身从未发过`audio_ready` |
| 10 | 旧token ready/错误晚到当前intent | Controller和Bridge双层过滤；不启动、不改变当前intent |
| 11 | 授权pending时Pause | generation递增；late ready/denied被丢弃；Controller.request_play0；无Permit |
| 12 | Coordinator ready未take时Pause/Seek/Close | Coordinator auto-release未启动permit；active_epochs0；不handoff |
| 13 | Play A slow；连续Seek到B（pending已合并） | 仅B可handoff；A/B旧Ticket CANCELLED或过期；Controller只接收当前 |
| 14 | A已handoff/Worker ready，Seek到B | A立即被取消token；A的permit仍active直到A清理确认；A晚到ready不能启动视频；B新auth后才可handoff |
| 15 | Pause已handoff的epoch | 只Controller.cancel；`active_epochs`仍1；必须等真实terminal cleanup后释放 |
| 16 | terminal带`cleanup_confirmed=false` | `CLEANUP_FAILED`；Permit保持active；禁止新handoff，显示可重试错误；绝不释放锁 |
| 17 | terminal清理确认完整 | ProductionPCMPlayback.poll→_drain_confirmations→release_permit一次；activity IDLE，Grant可复用；随后新请求能成功 |
| 18 | Close在AUTH_PENDING/READY未take/HANDOFF后 | 分别：丢弃旧结果/回收未take permit/Controller.close等真实closed；窗口仅在现有pcmCloseFinished后完成；无阻塞等待 |
| 19 | 项目切换/Edit在AUTH_PENDING/已ready/已handoff | 旧generation/revision结果均不能handoff；旧已交接Permit只等清理；新context/new Grant逻辑隔离 |
| 20 | take后invalidate/close | Coordinator不擅自release；Owner是Bridge/Playback；调用方须按ownership表处理 |
| 21 | handoff前permit被Authorizer判定无效/revoked | 不调用Controller；若已take且未launch→release_unstarted；若Authorizer报permit_may_be_started→保留并走清理 |
| 22 | 错误线程调用Bridge/Coordinator | 抛线程所有权错误、状态不变（复用Coordinator已有测试） |
| 23 | 默认路径回归 | Legacy WAV仍默认；未启用production PCM；没有自动fallback；没有UI/Controller代码被意外改写 |
| 24 | 旧epoch `cleanup_failed` 事件已在Feeder/Controller inbox，上一tick未消费；后台授权也刚好ready | 本tick必须先`playback.poll()`消费到cleanup_failed；在`coordinator.poll()`前invalidate/close，使后台VERIFIED结果不作commit；无新Permit/handoff；旧Permit仍active等真实清理 |
| 25 | `adopt_epoch_permit`返回三种HandoffOutcome之外的异常/未知结果 | Bridge不得猜所有权，按`OWNERSHIP_UNCERTAIN`保守处理：保留Permit/record，不调用release_unstarted，禁止新handoff |

关键断言不只检查最终文本状态，还要检查：

- Authorizer `snapshot().active_epochs`/`generation`；
- Coordinator `state`/`generation`/pending count/`take_permit()` 返回值；
- Controller `request_play` 接受次数与token；
- `release_unstarted_permit` 调用次数、`release_permit`只在真实清理确认后调用；
- `audio_ready`事件次数、其token/intent generation；
- Host的视频启动回调次数为0或1。

## 7. 已确认的接口决定

1. Bridge 是独立的主线程类（不是 `ProductionPCMPlayback` 的 façade），
   可脱离 Host/GUI 做纯状态机测试。
2. Authorizer 增加只读短锁
   `validate_unstarted_permit_for_handoff(permit, grant)`；Bridge/Playback
   不能靠私有集合判断。
3. `ProductionPCMPlayback.adopt_epoch_permit()` 返回结构化三态
   `HandoffResult(outcome=REJECTED_BEFORE_CONTROLLER | ACCEPTED |
   OWNERSHIP_UNCERTAIN, ...)`；Bridge不靠异常类型猜Permit归属。
4. Host/Bridge外层管理窗口关闭完成；Bridge协调Coordinator/Playback组件
   关闭并转发状态。GUI不使用阻塞的`ProductionPCMPlayback.close(timeout)`，
   仍走现有非阻塞`pcmCloseFinished`握手。
5. 每tick顺序固定为：先`playback.poll()`消费旧事件并更新终态；若
   cleanup_failed/closed 对当前intent不利，先invalidate/close授权请求；
   再`coordinator.poll()`；当前ready才take+handoff；如有必要再做一次
   `playback.poll()`处理本轮新产生事件。`adopt_epoch_permit()`内部仍必须
   再检查最新Playback终态和records，不能只依赖Bridge检查。

## 8. 明确不做

- 本文档不是GUI接入实现；不修改TimelineHost、React/WebChannel、Timeline
  UI、默认后端或Legacy WAV。
- 不在Bridge里重新调用`ProductionPCMPlayback.request_play()`（其同步
  `acquire_epoch()`会重新阻塞GUI）。
- 不把authorization ready与Worker ready合并；不在授权ready的signal槽里启动
  video timer。
- 不在Pause/Seek/Close路径直接`release_permit()`；不伪造CleanupEvidence。
- 不新增协议/规范版本。
