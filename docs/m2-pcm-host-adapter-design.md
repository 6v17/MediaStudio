# M2 PCM Host适配层设计：冻结核心到TimelineHost的受控接入

Status: **minimal pure-Python `PCMHostAdapter` implemented in
`src/mediastudio/playback/pcm_host_adapter.py`, covered by controlled-dependency
tests and Stage F tests using the real default pipeline (real Project,
Authorizer, Coordinator, Bridge, ProductionPlayback, Feeder, Worker and
ffplay). G1 Host lifecycle is implemented: TimelineHost can be constructed
with an explicit `pcm_host_adapter`, drives it from the existing 20ms poll
timer, and performs non-blocking close waiting for phase `closed` (a failed
adapter.close call remains retryable by a later Host.close). G2 Host
Play/Seek/Pause routing is implemented for both preview pipelines: commands
return `audio_pending`; only an `audio_ready` matching the current request
intent/context invokes the existing video-start handshake; Seek awaits a new
epoch and Pause clears pending intent. Project/transaction context
invalidation (G3), GUI switch/default mode are not connected; Legacy WAV
remains the default**.

Scope: 设计一个独立主线程适配层，让TimelineHost只通过它持有并驱动
ProductionPCMAuthorizer相关对象；不改现有视频预览架构、不改默认播放路径、
不添加UI控件。本文档不实现Host接入。

## 1. 已核对的本机Host现状

`src/mediastudio/ui/timeline_window.py` 当前：

- 只在构造参数 `pcm_stream_opener is not None or pcm_decode_authorization is not None`
  时创建低层`PCMPlaybackController`并启动`_pcm_poll_timer`（20ms）。
- `_open_authorized_pcm_stream()`只接受旧的`AudioDecodeAuthorization.plan_id`
  绑定；这条路径不是`ProductionPCMAuthorizer`，没有Grant/Ticket/EpochPermit。
- `_pcm_request_play()`同步调用`PCMPlaybackController.request_play()`；
  `_poll_pcm_audio()`直接调用`controller.poll()`并按controller事件分支。
- Play返回`audio_pending`；`_poll_pcm_audio`只有在当前token收到`ready`才调用
  `_begin_video_playback()`。
- Pause、Seek、Shutdown分别直接调用controller.cancel/begin_close。
- 窗口关闭由Host通过`_pcm_close_pending`/`pcmCloseFinished`等待终态，
  非阻塞。
- `_commit_transaction()`及formal的`_formal_commit_from_descriptor()`是两个
  项目内容权威提交点；导入/undo/redo等最终经过它们。项目open/new走
  `_adopt_document`/formal adoption路径。
- **`_revision`不是纯内容版本**：`set_playhead_frame()`也会将`_revision += 1`。
  因此不能用`_revision`单独判定Grant是否过期，否则普通导航会误撤销授权。
- 当前Host只在少数Pause/Seek/Close处操作`_pcm_controller`；没有集中覆盖
  所有编辑/撤销/导入/项目切换的production上下文失效钩子。第一阶段集成需
  新增集中失效入口，而不能沿用散落的调用。

## 2. 冻结核心的边界

以下模块不改变其已验证职责：

- `ProductionPCMAuthorizer`：仅它可mint Grant/Ticket/EpochPermit；同步
  `authorize()/acquire_epoch()`继续存在作为低层/兼容API。
- `PCMAuthorizationCoordinator`：单worker验证已有Grant的epoch，主线程
  `poll()`才commit；不接受项目内容/Grant创建请求。
- `PCMPendingPlaybackBridge`：主线程请求代次/轮询/交接状态机。
- `ProductionPCMPlayback`：Permit接管、真实Controller/Feeder生命周期、
  真实CleanupEvidence回收。

新增的是**Host适配层**，不是扩展这些状态机。

## 3. 拟议组件与所有权

拟新增纯Python类`PCMHostAdapter`（名称暂定；不继承QObject、不直接连Qt
信号，由Host在owner线程调用）。Host构造并持有一个adapter；adapter持有：

```text
PCMHostAdapter
  ├─ ProductionPCMAuthorizer                应用启动时固定runtime closure
  ├─ grant准备worker（单个串行后台线程）       async authorize()，尚不存在于核心
  ├─ PCMAuthorizationCoordinator              每个当前内容上下文一个，poll_interval_ms=0
  ├─ PCMPendingPlaybackBridge                与当前Grant/项目snapshot绑定
  └─ ProductionPCMPlayback                   与当前Grant/项目snapshot绑定
```

### 3.1 谁构造Authorizer

应用组合根（非Host、非项目文件）在明确开启实验模式时，用已验收的
`RuntimeClosure`/runtime config构造`ProductionPCMAuthorizer`，再交给Host/
adapter。项目JSON、WebChannel命令、环境变量临时PATH查找都不得自行构造或
替换Authorizer/runtime。

Host不缓存/序列化Grant、Permit、Ticket为项目字段；全部仅内存、会话级。

### 3.2 每内容上下文一个pipeline，不原地换绑

`ProductionPCMPlayback`和Bridge在构造时绑定某一Grant/项目snapshot：

- 项目内容改变时**不能**只把新Grant交给旧Coordinator并继续用旧
  ProductionPCMPlayback；
- 旧pipeline必须先invalidate/close/revoke、等待真实清理终态；
- 同一个adapter同时最多有一个当前可播放pipeline和一个已退役但仍在等待
  清理的pipeline；
- 只有旧pipeline `bridge.state=="closed"`、Coordinator worker已退出、
  Authorizer中旧Grant无active permit且生命周期CLOSED（或已收敛）后，
  才释放旧对象并启动新上下文的Grant准备。

这避免把不同Grant/项目/Controller token混在同一个对象里，也避免
`cleanup_failed`时旧Permit/lease仍活动却允许新上下文启动Worker。

## 4. Host-facing adapter API（拟议）

所有方法仅在Host owner线程调用；adapter应自身断言owner线程。所有耗时工作
在后台，不阻塞这些调用。

```text
begin_context(project_snapshot, *,
              sequence_id, base_dir, placeholder_path=None,
              content_digest) -> context_generation
invalidate_context(reason) -> None          # 内容变化/项目切换；进入退役流程
request_play(frame) -> HostPcmCommand       # 返回 audio_pending 或明确拒绝
request_seek(frame) -> HostPcmCommand
pause(reason="pause") -> None
retry_cleanup() -> bool                     # 不自动重播
close(timeout_s=20.0) -> HostPcmCloseStatus # 非阻塞；可反复poll
poll() -> list[HostPcmEvent]                # 唯一主线程tick入口
snapshot() -> HostPcmSnapshot               # 供Host payload/诊断，不驱动状态
```

`project_snapshot`必须是传给后台的不可变深拷贝/canonical数据；Host后续修改
`self._project`不得影响后台authorize。

adapter自身的集中状态至少分开：

- `context_state`: `NO_CONTEXT | AUTHORIZING_GRANT | READY | DENIED | FAILED | RETIRING | CLOSED`
- `audio_state`: `idle | auth_pending | controller_accepted | audio_ready | draining | cleanup_failed | cleanup_retrying | closing | closing_timeout | closed`
- `closed`: adapter不再接受新的play/seek；**不等于**`state=="closed"`，后者
  必须等真实清理终态/证据。

`HostPcmEvent`应只给Host需要响应的结构化事件：

- `audio_starting`（不是ready）
- `audio_ready`（只来自当前Controller token的真实Feeder ready）
- `audio_failed` / `audio_completed`
- `authorization_denied` / `authorization_failed` / `authorization_cancelled`
- `cleanup_failed` / `cleanup_retrying` / `cleanup_recovered`
- `closed`（只有真实清理结束、pipeline可停止poll时）
- `close_timeout`

adapter内部调用顺序固定：

```text
adapter.poll() [主线程]
  1. 取grant准备worker完成结果/失败；若已stale则revoke丢弃
  2. 若旧pipeline RETIRING：bridge.poll()消费清理/closed事件；
     仅在bridge.state=="closed"后结束退役并释放对象
  3. 当前pipeline存在：bridge.poll()
       Bridge内部已保证先playback.poll再coordinator.poll
  4. 只把当前intent/当前token的audio_ready交给Host
```

Host原有20ms `_pcm_poll_timer`作为唯一主线程tick来源；Coordinator必须用
`poll_interval_ms=0`，由adapter.bridge.poll驱动，避免两个timer各自commit/
乱序。

## 5. 关键缺口：初始 `authorize()` 必须后台化

Coordinator当前只做“已有Grant的epoch验证”。`ProductionPCMAuthorizer.authorize()`
仍同步执行policy、完整closure验证、有效权限检查、媒体锁/hash/probe，真实
约8-9秒。Host不得在Play回调或Qt主线程调用它。

因此适配层需要一个未在核心中实现的**后台Grant准备任务**：

1. `begin_context`捕获不可变项目snapshot/sequence/base_dir/placeholder与
   adapter内部`context_generation`，投递到单个后台线程。
2. 后台只调用`authorizer.authorize(...)`；不能调用`acquire_epoch`。
3. 主线程poll取得`AuthorizationDecision`：
   - 若实现允许且Grant对应generation/内容仍current：创建Coordinator/Playback/
     Bridge，`bridge.set_context(grant, project_revision=context_generation)`；
   - 若denied：记录稳定denial code；不创建pipeline；
   - 若异常：记录failed code；不创建pipeline；
   - 若结果已stale但包含Grant：立即`authorizer.revoke(grant)`，不设置上下文。
4. `authorize()`不能中断；旧任务可以完成，但完成结果必须被adapter generation
   丢弃。单线程grant worker避免多个authorize并行烧hash；切换上下文时，旧
   Coordinator worker若仍在验证，也应等其停止/清理后才提交下一次authorize，
   **全adapter最多一个重耗时授权/验证在跑**。
5. 若用户已有pending Play intent，adapter在grant READY后于主线程转交为
   `bridge.request_play(frame)`；授权准备期间Host仍然只得到`audio_pending`，
   不能启动视频。

建议grant worker是adapter私有线程（或应用注入的serial executor），不改变
Coordinator的公共API；实现前需要确定是否给Coordinator补只读`worker_idle`
信号/属性以便非阻塞退役判断（当前`wait_for_worker`会阻塞，不可在GUI调用）。

## 6. 项目上下文、内容失效与Grant生命周期

### 6.1 使用内容身份，不使用Host `_revision`

Grant绑定canonical项目内容、媒体、runtime等；playhead不是Grant绑定内容。
`TimelineHost._revision`在`set_playhead_frame()`也会递增，因此adapter：

- 内部维护`context_generation`：仅在项目**内容**改变/open/new/sequence改变
  时递增；
- `begin_context`传`content_digest`（canonical项目JSON摘要或Authorizer已
  绑定的等价digest）与deep-copied snapshot；
- 验证Grant结果时比较context_generation及content_digest；
- 传给Bridge的`project_revision`使用adapter content身份（或content_digest+
  内部generation），绝不使用Host `_revision`；
- 纯播放头导航 `set_playhead_frame()` 不改context_generation/Grant；播放中的
  Seek走显式`request_seek(frame)`并产生新epoch。

### 6.2 必须集中化的失效入口

未来修改Host时，在以下权威状态变化点调用adapter，而不是在各命令里复制：

- `_commit_transaction()`成功发布项目前后（legacy preview path）；
- `_formal_commit_from_descriptor()`成功提交时（formal preview path）；
- `_adopt_document()`/formal document adoption：new/open project；
- 任何其他会替换`_project`/`_sequence_id`/`base_dir`的权威入口；
- 项目内容变化请求发生在播放中：先让adapter进入invalidate/cancel/close旧
  pipeline，再发布新项目或由adapter保证旧Worker不继续作为新项目的音频。

`set_playhead_frame()`、单纯timeline滚动/选择不触发授权上下文失效。

### 6.3 内容变化/项目切换流程

```text
Host内容提交（main）
  → adapter.invalidate_context("project_changed")
      → bridge.close()：停止接受新请求；cancel/close当前真实Controller/Worker/Feeder
      → authorizer.revoke(old_grant)：阻止新epoch；active permit存在则REVOKING，
        锁保留；没有active permit才CLOSED
  → adapter旧pipeline进入RETIRING
  → Host/poll继续驱动bridge.poll直到：
      bridge.state=="closed"
      Coordinator worker已停止
      Authorizer active_epochs==0且Grant lifecycle=="CLOSED"
  → 才释放旧pipeline，开始新上下文的grant准备
```

如果旧Worker清理失败或ownership uncertain：

- 旧Permit保持active，媒体锁保持；
- adapter保持RETIRING/BLOCKED，不开始新上下文Worker、不接受新handoff；
- `retry_cleanup()`只重试旧的真实清理，不重播、不自动换项目；
- 恢复并真实CleanupEvidence确认后，才允许上下文迁移。

项目open/new/profile替换可先退役旧pipeline再准备新；旧Grant revocation始终
由adapter/authorizer完成，Coordinator不负责revoke。

撤销本身也是fail-closed门控：`authorizer.revoke()`失败时旧Grant进入
`_pending_revocations`，有限重试（默认最多3次）；revoke成功但返回
REVOKING时继续等待真实清理使Grant CLOSED/lock_count==0；在确认旧Grant
CLOSED且锁释放之前不启动新Grant授权或Pipeline。重试预算耗尽进入显式
`phase=="revoke_failed"`，不再自动重试，只有
`retry_revocations()`重新打开预算。`begin_context()`/`invalidate_context()`
清空上一Grant的`grant_digest`，避免诊断状态泄漏旧项目身份。

## 7. 显式实验开关与Legacy默认

必须新增一个与旧测试注入完全分开的显式配置，例如：

```text
PCMHostMode = "legacy_wav"                 # default
            | "experimental_production_pcm" # explicit, caller-constructed config
```

- 默认`legacy_wav`：不创建adapter、不调用生产`authorize()`、不启动任何
  新Worker；现有legacy WAV/测试注入路径保持不变。
- `experimental_production_pcm` 仅在应用组合根明确请求且提供已固定runtime/
  Authorizer时创建adapter。
- 该模式不得由项目JSON、media has_audio、Grant存在、导入成功、失败重试或
  默认行为自动打开；不是WebChannel/项目持久化开关。
- 与现有`pcm_stream_opener`/`pcm_decode_authorization`测试注入互斥；同时
  请求应显式报配置错误，避免两个PCM控制权并存。
- audio ready前不启动视频；不可用时不自动切换到legacy WAV或静音混播。
  Legacy只作为明确的另一backend/下一次显式Play；生产Worker/cleanup未确认
  前禁止切backend（否则资源/音频重叠）。
- 若未来要提供用户可见toggle，应是独立后续设计；本轮只考虑应用级显式开关。

## 8. Host现有握手如何映射（后续实现清单，不在本提交修改）

必须保留现有`audio_pending → current token ready → _begin_video_playback()`：

- `_pcm_request_play`：改为`adapter.request_play(frame)`；返回audio_pending；
  禁止直接同步`acquire_epoch`。
- `_poll_pcm_audio`：由adapter.poll替代直接controller.poll；只有
  `HostPcmEvent(kind="audio_ready")`对应当前context/intent/token才
  `_begin_video_playback`。`audio_starting`/authorization ready不启动视频。
- `_pcm_seek_action`：走`adapter.request_seek`，旧的adapter请求代次失效；
  不能在resume前启动视频；无音频/silent语义还需Design Review再确认，避免
  把已有silent分支直接当production。
- `_pause_playback`：`adapter.pause("pause")`；不等待清理、不释放Permit。
- `retryPcmCleanup()`：`adapter.retry_cleanup()`；只允许真实恢复，不重播。
- `Host.close()`：`adapter.close(timeout_s=20.0)`；`adapter.closed==True`
  只表示不再接受新请求，必须保留poll timer直到事件`closed`（内部
  `state=="closed"`且真实清理确认）；`pcmCloseFinished`只在最终确认后发。
- `_pcm_payload()`/getPcmAudioState：由adapter snapshot派生，保留Host现有
  字段形状/兼容字段，另加backend/context/handoff诊断。
- `_pcm_plan_is_silent`：只是计划分类，不能借此绕过生产授权；什么时候
  跳过生产授权继续视频要单独review。
- 旧`_pcm_controller`路径与`_open_authorized_pcm_stream`在显式生产模式
  禁用/不构造，不与此adapter共存。
- Host窗口关闭仍由Host管理完成；adapter负责组件关闭和状态转发，不调用
  Qt quit或真实阻塞`wait_for_worker`。

## 9. 必须的接口竞态审查/验收测试（先于改Host）

在改TimelineHost之前，用纯adapter+可控grant worker/真实Coordinator/真实
Playback（可替换测试feeder）验证：

1. 默认模式：不构造adapter/不调用authorize；legacy路径和UI行为完全不变。
2. experimental开关：主线程调用立即返回；`authorize()`只在后台；主线程
   期间保持响应。
3. authorize返回allowed但context_generation已变/stale：Grant被revoke，
   不创建Pipeline/不播放。
4. authorize denied/exception：明确事件/错误，无Grant/Pipeline/Worker；
   不自动启动WAV，不启动视频。
5. grant READY后创建唯一Coordinator/Bridge/Playback并`set_context`；不会
   同时存在旧legacy controller与production pipeline。
6. pending Play在grant准备期间只保留最新intent；grant ready后如果intent还
   有效才request_epoch；Paused/Seek/Close后的旧intent不启动。
7. 内容digest不变、仅`_revision`因playhead变化：不invalidate Grant，
   不revoke、不丢弃pipeline；playing中的显式Seek走Bridge路径。
8. 内容digest改变/undo/import/formal commit：旧intent失效、旧Grant
   revoke、旧Worker cancel/cleanup；新上下文在旧清理确认前不得启动。
9. cleanup_failed/ownership_uncertain：旧Permit/lease保持、adapter不得退役
   或创建新上下文Worker；retry_cleanup只恢复清理，不自动重播。
10. close：adapter.closed立即true，但state保持closing直到真实cleanup确认
   的closed；Host `pcmCloseFinished`只发一次最终true；失败时不发false
    提前关窗。
11. close+revoke+context switch交错：Grant REVOKING、锁与Permit保持到
    最终确认；跨context没有新Worker/新Controller token混用。
12. 授权/播放失败后的显式回退：在清理已确认/无活动资源后才允许用户
    显式切回legacy；无自动回退、无音频重叠。
13. Host主线程所有权：adapter/Coordinator/Bridge/Playback错线程入口拒绝；
    后台grant worker不能直接调Qt或修改adapter状态。
14. 非Windows/真实ACL不在该层重测：继续引用既有Windows ACL证据/仍fail
    closed；不能把synthetic closure autouse permission override当生产验收。

## 10. 进入实现前的待确认接口点

更新（最小Adapter实现已落地）：本轮采纳①adapter私有串行grant worker；②给
Coordinator增加只读`work_in_progress`；③给Authorizer增加只读
`validate_grant_context()`，Adapter的唯一内容身份取Grant绑定后
`GrantSnapshot.project_digest`，不自行重新哈希。第4–8项仍需在Host接入前
随Host调用点一起定稿。

1. grant准备worker归属adapter还是后续独立的Authorizer coordinator？
   本文建议adapter私有一个串行grant worker，以冻结现有核心API；但必须确保
   与Coordinator验证不同时并行重hash。
2. Coordinator缺少非阻塞“worker已停止/idle”只读查询。需新增一个只读属性
   （例如worker_idle）或由adapter使用非阻塞`worker_alive`+close状态判断；
   不能在GUI线程调用`wait_for_worker`。
3. adapter content digest的来源与比较（canonical project JSON hash vs
   Authorizer绑定digest）；需要和`ProductionPCMAuthorizer`现有
   `GrantSnapshot.project_digest`对齐，不能使用Host `_revision`。
4. Host在项目内容提交的哪一瞬间调用invalidate/cancel：要在新项目发布前
   停止旧Worker，又要避免preview validation失败时错误停止音频；建议只在
   已确定candidate可提交的commit point动作。
5. pending Play在grant准备期间的语义（保留最新intent还是只返回audio_pending
   要求再按一次）：本文建议adapter保留最多一个最新intent并在grant ready时
   重新检查context_generation。
6. 显式实验开关最终放在应用启动入口还是Host构造参数；必须默认关闭、
   不持久化项目、不对WebChannel公开为普通用户toggle。
7. 失败回退定义：本文建议无自动回退；只有清理确认后用户显式切backend。
8. 项目open/new时旧窗口/新窗口是否共享Authorizer/adapter；建议Host持有
   adapter，不同Host实例不共享可变Grant/Pipeline。

以上确认后，先实现纯HostAdapter及接口测试（不修改TimelineHost），通过后才
在TimelineHost中接入；本轮没有修改Host、视频预览或默认PCM路径。
