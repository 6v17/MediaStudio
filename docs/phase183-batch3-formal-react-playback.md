# Phase 1.8.3-A · 批次三 — 正式 React/token/异步命令与播放时钟接线

状态：**正式 `TimelineWindow` 默认已切到 `preview_pipeline="formal"`；production React bundle 已重建并真窗口验证：WebChannel connected→context→formal ticket图片decode后二次校验→显示→命令等待最终completion→Undo→新generation真实显示。正式播放时钟已接最新帧调度；本批仍Qt PNG，未接fast PNG，不做最终5分钟性能达标宣称。**

## 正式默认与回滚

- `TimelineWindow(..., preview_pipeline="formal")` 为正式默认；`TimelineHost`构造默认`legacy`便于历史单测/显式回滚。正式入口`timeline_app.py`构造TimelineWindow不传该参数→使用formal。
- 回滚必须显式选择`preview_pipeline="legacy"`整个引擎；formal内不存在某命令失败后回退主线程同步render。
- production `frontend/dist`重新`tsc --noEmit && vite build`生成并入库；未使用实验dist。

## 正式预览上下文与最新帧调度

- Coordinator新增有界latest-wins帧调度：**最多1个in-flight + 1个latest pending**；Worker未返回前新request只覆盖pending，`pending_overwritten`计数；旧结果返回后自动派发最新。`advance_epoch/revise_active/提交`清pending，旧generation/epoch结果丢弃。
- TimelineHost新增正式信号`previewContextChanged(str)`与`getPreviewContext()`：
  `{pipeline,status,generation,revision,epoch,sequence_id,worker_available,has_active_session,activation_pending}`。
  在ready、commit终态、Worker error、Seek、sessionActivated/idle刷新与set_playhead时发布。
- `previewChanged`正式信封保留顶层frame/data_url/width/height并加ticket；空序列/修复失败/无预览发布明确null信封。Worker错误异步反映到`preview_error`/snapshot persistence状态。
- 正式Qt PNG仍只在Worker线程；主线程无render/encode。

## 正式React / bridge / model

### model.ts

- `PreviewPayload`新增可选`PreviewTicket`；`parsePreview`严格解析并校验`ticket.frame === preview.frame`。旧无ticket PNG仍兼容。
- `PreviewContext`与`previewTicketReason(preview,context,last)`：
  无context、wrong_generation、wrong_sequence、wrong_revision、wrong_epoch、同generation/epoch的duplicate_or_older_frame全部拒绝。

### bridge.ts

- 新proxy信号/方法：`previewContextChanged`、`projectCommandCompleted`、`getPreviewContext`（兼容旧Host optional）。
- `callHost`/结构调用/Remove/Relink等：formal immediate `{accepted:true,pending:true,operation_id}` **不直接resolve给App**；Promise保存到pendingOperations，只在`projectCommandCompleted(operation_id)`最终committed/rejected/cancelled/worker_error时resolve。
- 同步`commit_without_preview`的completion可能先于method callback到达JS：用earlyOperations缓存，随后accepted callback按operation_id取回；不会丢成功/提前清pending。
- pending Save/SaveAs的`deferred:true`等待最终`deferred:true` completion（按kind路由），不把立即deferred回应当保存成功；最终snapshot/revision来自已提交状态。
- WebChannel连接先`getPreviewContext`再`getPreview`，避免首帧比context先到而被正式React gate误拒。
- `onCommandCompleted`还向App提供最终snapshot，覆盖导入等不由Promise-driven命令触发adoption的UI刷新；snapshotChanged仍权威。

### App.tsx

- 新context状态/ref与last accepted ticket ref、accepted/rejected计数、root data属性（generation/epoch/frame/previewAccepted/previewRejected/previewCatchingUp）。
- 正式帧到达：先按当前context/last ticket验一次；创建`new Image()`解码；**onload后再按最新context/last ticket验第二次**，通过才`setPreview`并更新last；过期/解码失败不替换画面，只增加拒绝计数。onload期间epoch/revision变化同样被拒。
- `onPreviewContext`更新context；generation/revision/sequence变化立即使不匹配旧preview清空，epoch变化保留旧画面但标catching-up；新epoch新帧稳定后更新。
- `previewStale`：legacy仍按frame相等；formal按ticket generation/revision/sequence对当前权威，不再把正常异步1–2帧滞后或播放中playhead领先误标为SAVED SNAPSHOT。
- `projectCommandCompleted`成功snapshot可刷新App；现有Promise逻辑等最终结果后才清`pendingCommand`/更新snapshot/history。

## 正式播放时钟接线

- `_begin_video_playback`: formal推进Coordinator epoch，发context并请求当前帧，然后启动既有5ms QTimer。音频`_prepare_audio_monitor`/PCM/ffplay策略未改；音频preparing期间仍由既有逻辑等待，ready后才开始video clock。
- `_playback_tick` formal走`_formal_playback_tick`：按真实墙钟due/steps推进逻辑playhead/playbackChanged，按latest-wins调用Coordinator.request_frame；**不调用主线程render**。
- `_pause_playback`仅当确实在播放时停timer/ffplay，formal推进pause epoch、清pending并请求冻结帧；已暂停时的结构事务不会再多发冻结帧。
- 自然结束：到last frame停timer、paused、停audio、推进`playback_end` epoch并请求最后帧，最终帧由新epoch token显示；不会旧epoch回灌。
- 播放中Seek：推进epoch并请求新目标，重置due，按既有缓存/ffplay逻辑重启音频；paused Seek同样最新帧。pending结构事务期间Play仍`transaction_busy`、Seek deferred、Pause幂等。
- 实测正式Host真实播放：paused seek20→play→latest-wins多帧单调显示→pause冻结新epoch→tail seek→natural end paused last frame，Coordinator最终idle无in-flight/pending且`_session is None`。

## 真实窗口验收（本轮）

- `tests/test_formal_timeline_window.py` **1项真实production QWebEngine窗口测试通过（1.99s）**：
  - `TimelineWindow`默认formal；真正production React bundle经真实QWebChannel connected。
  - 首帧generation1/frame75被React gate accepted，rejected=0。
  - Host正式applyClipEdit accepted/pending→最终commit→React snapshot revision2/context generation2→图片onload后accepted→显示frame75。
  - 点击**真实React Undo按钮**：bridge Promise等待`projectCommandCompleted(operation_id)`→最终revision3/generation3→新帧accepted→Project clip回60、Undo depth0/Redo depth1。
  - 窗口关闭Worker线程finished、Session created=closed、live0、same_thread_as_create。
- 这是短功能真窗口验收，不是5分钟性能达标报告。

## 全量测试

- 批次一12项+批次二15项（新增formal播放时钟测试）+真实正式窗口1项+旧回归：**Python 144 passed in 72.35s，Vitest 25 passed**。
- `frontend npm run typecheck`通过；production build成功。

## 尚未完成 / 下一阶段

- **仍Qt PNG**：Step4 Qt PNG约28.1fps，未达最终接近30/GUI目标；本轮没有宣称5分钟正式验收达标，也没有运行正式5分钟性能采集。
- 下一步是Phase1.8.3-B：正式编码适配器接已验证的fast PNG（保持单变量、Qt PNG回退、像素/文件大小/RSS），随后C做正式5分钟playback/heartbeat/latency/CPU/RSS/无泄漏验收；本轮没有顺手接fastPNG/raw。
- 既有音频首播PCM等待问题未改；Windows monitor状态文件偶发权限问题仍是既有独立问题，本轮不改音频策略。
