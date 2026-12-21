# Phase 1.8.3-A · 批次二 — 正式 TimelineHost 事务协调器接入

状态：**正式 TimelineHost 新增 `preview_pipeline="formal"` 引擎模式，已将正式 PreviewSessionCoordinator 接入 ClipEdit、Undo/Redo、结构命令、空序列/render_preview=False、Save/Autosave、Open/New、Recovery、Relink特例、后台导入adoption与关闭。正式默认仍为legacy，production React/正式播放时钟切换留批次三；本批仍Qt PNG，未接fast PNG/raw，不改音频/模型。**

## 变更范围

- 修改 [timeline_window.py](../src/mediastudio/ui/timeline_window.py)：`TimelineHost(..., preview_pipeline="legacy"|"formal")`、`TimelineWindow(... preview_pipeline=...)`显式模式；新增 `projectCommandCompleted` 信号、`getPreviewPipelineState()`。
- 扩展 [worker.py](../src/mediastudio/preview/worker.py)/[coordinator.py](../src/mediastudio/preview/coordinator.py)：
  - `deactivate_current` 表示无Session上下文（空序列、关闭预览/repair后无可用Session），仍由Worker同线程关闭旧current。
  - `commit_without_preview` 用于现有无预览/空序列/显式repair策略，仍分配operation/generation/revision并关闭旧Session。
  - `allow_preview_failure=True`（仅Relink修复）在Worker验证失败时仍提交权威修复、记录preview_error、关闭旧预览Session；不会扩散到普通编辑。
  - `update_active_revision/revise_active`保留`set_playhead_frame`旧"导航也增revision"语义而无需重编译Session。
- 新增 [test_preview_host_transactions.py](../tests/test_preview_host_transactions.py) **14项正式Host测试**。
- 未改正式React、bridge、audio、Project JSON、MLT compiler/engine、fast PNG/raw；没有import experiments。

## 正式模式不变量

- `preview_pipeline="formal"` 下 `_session` 始终None；`_render_payload`与旧 `_commit_transaction` 明确raise，防止偷偷回退主线程同步渲染。
- 初始/事务候选/新generation帧全部由正式Worker线程compile/render/Qt PNG/Base64/close；真实测试观察线程ID，全部≠主线程。
- `TimelineHost.applyClipEdit/undo/redo/...`在formal下返回 **accepted/pending**：`{ok:true,accepted:true,pending:true,operation_id,candidate_revision,...}`；最终结果经 `projectCommandCompleted` 恰好一次（committed/rejected/cancelled/worker_error/commit_failed...），成功completion含snapshot/revision/generation。
- pending/validating第二个结构命令返回`transaction_busy`，不调用pause/候选/历史栈；已提交但Worker激活确认前返回`preview_switching`。
- 候选验证失败/commit_handler异常：Project/Revision/Undo/Redo/旧预览不变；旧Worker current仍有效。
- 成功后同步commit_handler一次性写 `_project/_undo_stack/_redo_stack/_sequence_id/_revision/_playhead_frame`、刷新snapshot/autosave计划、停旧音频monitor并发布snapshot；Worker随后激活新Session并关闭旧。新的`previewChanged`信封含ticket（同时保留顶层frame/data_url/width/height兼容字段）。
- 提交后activation窗口关闭不回滚成功；未提交关闭由Coordinator终态cancelled并Worker同线程清理。
- **默认仍legacy**；formal是显式完整引擎选择，不是某命令失败时fallback。

## 迁移入口覆盖

| 正式入口 | formal行为 |
|---|---|
| `applyClipEdit` | 候选ClipEdit→Coordinator验证→handler原子commit（Project+Undo+Revision）→新preview |
| `undo`/`redo`（`_history_command`） | 从栈复制候选，新Undo/Redo栈本地构造；验证成功才一次性交换/提交，失败两栈原样 |
| `createSequence` | 新空Sequence上下文走 `commit_without_preview`；旧Session在Worker关闭；返回sequence_id |
| `selectSequence` | 从空/无Session Worker候选编译非空Sequence可重新激活预览；切空序列→null |
| `addTrack`/`removeTrack` | 同一Coordinator串行事务，保留Undo/Redo及原有错误验证 |
| `removeMediaAsset` | 普通严格验证事务；失败不改素材/项目 |
| `relinkMediaAssetAt` | 保留`allow_preview_failure=True`修复语义；验证失败/Worker已不可用仍可提交修复、preview_error保留、无Session；本次成功repair显式重建新Worker从已提交状态尝试预览，失败仍不改权威；第二次repair可恢复真实帧。该"显式重建"只用于repair后的新请求，不自动重放原事务 |
| `recoverAutosave` | 作为普通事务验证后再提交，成功才清恢复候选；不再有legacy成功后重复`_publish`；失败保留recovery/Project |
| 后台`_poll_import` adoption | 探测线程保留；最终working项目作为正式事务提交；`_import_busy`保持到终态，状态adopted/revision正确，Undo/Redo覆盖 |
| 空序列/最后Clip删除 | `commit_without_preview`，revision/generation/epoch继续推进，旧current Worker线程关闭；显式null preview；Undo从无current Worker重新编译激活真实帧 |
| `render_preview=False` | 无初始/候选Session；事务走无预览原子提交，preview_error正常None；无主线程render |
| `set_playhead_frame` | 保留旧API：idle时revision+1、快照/帧异步；pending时拒绝（直接返回不修改）；通过`revise_active`同步Worker当前Session revision，不为导航重编译 |
| `playbackCommand` | formal下Pause允许幂等；Play pending→`transaction_busy`，idle→`formal_playback_pending_batch3`（未偷接时钟）；paused Seek latest合并，pending/activation时deferred，终态应用新/旧Session；本批不宣称正式播放完成 |
| `saveProject` / `saveProjectAsAt` | pending/activation时记录一个deferred save，立即返回`deferred:true/code:save_deferred`，不写候选；committed后保存新已提交Project/Revision；rejected后只保存原已提交；SaveAs idle才转换绝对路径并写盘；完成后`projectCommandCompleted kind=save/save_as,deferred=true` |
| Autosave | `_autosave_now`直接在pending/activation时推迟并重排；只写已提交dirty Project/Snapshot；Save成功清除行为保留 |
| `recoverAutosave`/`discardRecovery` | Recovery是严格结构事务（失败保留候选）；Discard pending/closing拒绝 |
| `newProjectAt/openProjectAt`及Dialog | pending/activation拒绝且无文件副作用；idle新文档重置revision1/新Worker generation1；保留Open/New"预览构建失败也采用新文档"特殊策略，异步`preview_error`在Worker初始化失败后可见；之后显式Open有效文档可重建正常Worker |
| `close` | formal设置closing→Coordinator.close取消未提交事务/保留committed成功→Worker释放current/candidate并join；Host记录`_formal_closed_info`，禁止重复关闭/迟到信号修改 |

## 测试覆盖（14项新增，均真实TimelineHost+QThread+MLT）

1. formal初始预览只来自Worker线程；观察Session.render线程ID全部≠主线程；旧`_render_payload`在formal明确raise；编辑后新帧仍全Worker。
2. ClipEdit async pending/第二命令busy→commit revision2→新generation帧→Undo→pending redo busy→Redo；Project/History/帧逐一核对。
3. Worker真实render验证失败→Project/Revision/History/旧preview/snapshot不变；恢复后重试成功；commit_handler异常→candidate discard、`commit_failed`、权威不变。
4. Undo失败不弹/不交换栈；成功才交换；Redo失败同样不交换；Redo成功提交。
5. 删除最后Clip→无Session空上下文/null preview/revision推进→Undo重建Worker候选→真实帧generation3恢复；Session计数闭合。
6. `render_preview=False`正式Host完全无Session创建/提交成功/preview_error None。
7. pending时Play拒绝busy/Pause允许/Seek多次只保留最新deferred；编辑commit后新generation应用seek50并显示真正frame50；pending期间权威Project/revision未变。
8. SaveAs后pending Save deferred不写候选原文件；commit后延迟Save写新Project；pending `_autosave_now`不写，commit后写已提交autosave，状态/revision正确。
9. pending New/Open拒绝且new路径不创建；idle Open一个missing-media项目仍采用新文档、revision1，而异步preview_error可见；再显式Open有效文件重建Worker成功。
10. 两个missing资源：Worker初始化worker_error→第一Relink允许失败仍提交修复revision2/无预览/清一个missing→显式新Worker仍因剩余missing报错但权威保持→第二Relink提交revision3→显式重建Worker真实预览恢复、preview_error清空/不可Undo。
11. addTrack async→Undo→Redo；createSequence空上下文同步commit且无Session/null preview；selectSequence返回原非空Sequence时从无current Worker编译激活真实预览；ID/revision/history正确。
12. autosave recovery：真实临时项目已保存原状态、编辑后autosave记录新状态、重启Host发现recovery但权威仍原状态；Recovery经事务成功commit revision2、history、真实帧、清除recovery。
13. 真实后台导入thread：probing期间编辑被`import_in_progress`拒绝；完成后正式adoption revision2/adopted/counts正确；Undo恢复原asset/Project。
14. formal pending关闭：权威Project/revision保持、completion cancelled一次、Worker线程finished/session计数created=closed/live0。

加上批次一12项正式Worker测试与原有全部回归：最终 **Python 142 passed in 70.94s，Vitest 24 passed**。旧legacy正式路径仍通过全部旧测试。

## 已知限制 / 批次三待办

- **尚未切生产默认**：TimelineWindow默认仍`preview_pipeline="legacy"`；正式React还不识别ticket/accepted/completion协议，不能把formal直接给现有production React。
- **正式播放时钟未接**：formal下实际Play暂返回`formal_playback_pending_batch3`；Scheduler token/React二次校验/20ms心跳/ffplay正式播放接线在批次三。当前formal Pause/Seek/事务闸门已有真实测试，但不等同完整播放验收。
- 本批没接fast PNG；仍Qt PNG，基线性能沿用批次一/实验，尚未做正式窗口5分钟验收。
- 没有新增长时间内存实验；批次一双Session真实Working Set/创建关闭证据仍适用，后续正式窗口C需再测。
- 既有音频monitor Windows状态文件偶发rename权限问题未在本批改；正式音频策略/PCM仍不动。
