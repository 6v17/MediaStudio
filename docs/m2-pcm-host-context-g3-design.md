# M2 PCM Host G3设计审查：项目上下文失效与安全切换

Status: **G3.1 (Host context helper, initial context, fail-closed state),
G3.2 (Formal/Legacy authoritative commit hooks), G3.3 (Open/New adopt and
Save As context switches), G3.4 navigation cancellation, and G3.5 real
Adapter+Host fault-injection integration, and G3.6 high-level caller final
regression are implemented and tested.** Base design reviewed:
`14236bf39f3245f72ee151b13192bf224ff902bb`; G3.1 parent:
`97d1fcddf1d739c3cf9c7af75246b67da3fe07d5`.

本轮只解决：项目内容/媒体路径/sequence发生权威变化后，旧Adapter context如何
安全退役，以及新context何时才能被启用。不添加TimelineWindow实验开关，不改
默认Legacy WAV，不重新扩展底层PCM授权或播放器验证。

## 1. 核心结论

1. **失效以“权威提交成功”为唯一触发条件**，不以Host `_revision`变化为
   触发条件。播放头移动、preview刷新、Save（同路径）等可能改snapshot/
   revision，但不改授权绑定内容。
2. **项目内容身份由Adapter/Authorizer持有**。Host只交不可变Project
   snapshot、sequence_id、base_dir、placeholder_path给
   `adapter.begin_context(...)`；Host不计算第二套digest、不把Host
   `_revision`传给Bridge、不以revision比较决定Grant是否失效。
3. **每个成功内容提交生成一个新Adapter context generation**。Host不需要
   先比较canonical JSON是否“真的不同”；任何成功的权威项目替换/路径变化
   都保守地调用一次`begin_context`。Adapter已经实现旧context退役、仅保留
   最新context、Grant CLOSED/lock_release门控，Host不能让旧context继续
   接受新Play。
4. **失败不得误杀旧context**。候选验证失败、事务拒绝、legacy编译失败、
   import重复/拒绝等不调用`begin_context`。这些命令之前可能已经
   `_pause_playback()`，那只是停止播放，不应被实现成context失效/revoke。
5. **旧pipeline退役由Adapter内部完成**，Host只调用`begin_context`（不调用
   `adapter.close`，否则整个adapter会话关闭）。Host不在GUI线程同步等待
   cleanup，也不在新Grant未READY时自动改走Legacy WAV。

## 2. 已核对的权威写点与建议hook位置

以下行号基于本次审查的Host版本，实现时应以符号为准。

### 2.1 Formal提交：`_formal_commit_from_descriptor`

当前代码约335–357：

- 它是formal事务唯一修改权威`_project/_sequence_id/_revision`的位置；
- 赋值发生在338–343；
- 随后设置preview/persistence、invalidate monitor、发布snapshot；
- 只有coordinator确认commit时才会调用该handler；候选验证失败/事务拒绝
  不会进入。

**建议：**在权威赋值完成后（约343之后）、发布snapshot/发送完成通知前，
调用一次Host私有`_pcm_adapter_context_changed(reason=kind)`。不把hook放在
`_formal_propose()`接收候选时，也不放在`_on_formal_transaction_finished()`
才补做；commit handler自身是唯一成功点，也覆盖`commit_without_preview`
和异步完成两种情况。

**失败不得触发：**`_formal_propose`的`preview_worker_unavailable/
transaction_busy`拒绝、coordinator校验失败/拒绝（committed=false）均不得
调用begin_context。测试必须验证这些路径后旧Adapter context generation与
Grant仍未失效。

### 2.2 Legacy提交：`_commit_transaction`

当前约1089–1122：

- 在1096–1108先编译/渲染候选preview；失败且不允许preview_failure时返回
  false，此时尚未修改项目元组；
- 在1113–1116才正式替换`_project/_undo_stack/_redo_stack/_sequence_id/
  _playhead_frame/_revision`；
- `allow_preview_failure=True`的relink等即使preview失败也仍提交。

**建议：**在1113–1116完成、`_invalidate_audio_monitor()/._publish()`之前，
调用一次context-change helper。preview失败返回false不调用；即使
allow_preview_failure为真，只要最终提交成功就要调用。

### 2.3 Open / New / Adopt document

当前两个入口：

- Legacy：`_adopt_document()`约1194–1230；先暂停并尝试编译新preview，
  但按现有策略即使preview build失败仍adopt新文档；权威赋值约1215–1221。
- Formal：`_adopt_document_formal()`约1232–1262；在现有formal idle/未busy
  条件后暂停并adopt新文档；权威赋值约1240–1259。

**建议：**两者在完成新project/path/base_dir/sequence/playhead赋值后，调用
helper传入新snapshot/new base_dir/new sequence。它同时覆盖newProjectAt、
openProjectAt、profile/恢复等最终走adopt的入口。旧context由Adapter通过
`begin_context(new)`自然退役，不调用adapter.close。

新文档adopt即使preview构建失败，只要现有Host策略仍adopt它，就必须为新
上下文调用begin_context；不能继续用旧项目的Grant去play新项目。

### 2.4 Save As：会改变base_dir和媒体路径，必须失效

`saveProjectAsAt()`约1318–1356目前会：

- 可能在候选里把相对media路径改为基于旧base解析后的路径；
- 成功后设置新的`_project`、`_project_path`、`_base_dir`。

这不是“只写同一文件”的save。**建议：**在Save As成功替换
`_project/_base_dir`之后调用begin_context新上下文。

- 同路径的`saveProject()`只持久化、不改项目/base_dir，不触发context失效。
- formal deferred save在`_formal_after_idle()`中最终调用Save/SaveAs；SaveAs
  仍会经过同一hook，不可遗漏。
- placeholder_path按配置原样传给Adapter；新base_dir由Authorizer绑定/
  resolve，Host不自行重算digest。

### 2.5 Undo / Redo / Import / 各类编辑与媒体变化

这些入口不需要各自重复写一套失效逻辑，只要最终成功进入2.1/2.2的
commit handler即会被覆盖，但要确认没有旁路：

- `_history_command()` undo/redo：formal经`_formal_propose`，legacy经
  `_commit_transaction`；成功才会进commit handler。
- import：后台`_import_worker`不修改Host权威project；`_poll_import()`在
  candidate确有变化后formal propose/legacy commit。probing/progress、重复
  import没有commit，不失效。formal proposal拒绝亦不失效。
- create/selectSequence、add/removeTrack、applyClipEdit、removeMediaAsset、
  relinkMediaAssetAt、recover autosave等都经commit/propose；统一hook覆盖。
- relink有`allow_preview_failure=True`：仍属成功提交，必须失效旧媒体
  授权/锁绑定。
- import/undo等上游若先调用`_pause_playback()`，只停止播放，不能因此提前
  revoke/新context；commit成功才切换。

### 2.6 不能触发的点

- `set_playhead_frame()`：只读导航，无clip/content修改。当前formal/legacy
  都会增加`_revision`（约2405–2421）。绝不能用`_revision`变化来失效Grant。
  导航后新的Play仍使用原context的同一Grant，由Adapter创建新epoch。
- 预览渲染完成/刷新、thumbnail、UI选择、滚动、hover等。
- 同路径saveProject、autosave写盘、recovery探测本身（不改变project）。
- `_formal_propose()`被接收但尚未commit（pending）；拒绝/失败更不能触发。
- context请求期间的播放头/视频tick：不改变授权绑定内容。

## 3. Host helper的拟议行为（G3实现时）

新增一个仅在有`_pcm_host_adapter`时生效的私有helper，例如
`_pcm_adapter_context_changed(reason: str)`。只在Host owner main thread调用。

```text
on authoritative content/path/sequence commit (already assigned):
  if no adapter: return
  stop video timer; playback_state = paused
  clear Host pending/active intent + _pcm_deferred_resume
  try:
      adapter.begin_context(
          project_snapshot=self._project,
          sequence_id=self._sequence_id,
          base_dir=self._formal_base_dir(),
          placeholder_path=self._pcm_placeholder_path,
      )
  except Exception:
      fail closed: attempt adapter.invalidate_context(...),
      record explicit Host error, keep video stopped/paused,
      do not auto-fallback to Legacy WAV
  emit playback/pcm diagnostics
```

要点：

- `begin_context`内部deepcopy/规范序列化snapshot，并把Grant授权放后台；
  Host不调用同步`authorize()`/`acquire_epoch()`，也不在commit handler里
  等待pipeline cleanup。
- Host先清自己的pending/active/视频状态，确保旧context的迟到
  `audio_ready`绝不可能启动视频；Adapter的retiring事件本来也不会穿透为
  audio_ready。
- 清除`_pcm_deferred_resume`，避免一个旧音频deferred resume在新项目上
  自动Play。`_formal_deferred_seek`是UI导航目标，是否保留由现有deferred
  seek策略决定，但不能带起旧音频resume。
- 不调用`adapter.close()`；`begin_context`自己会retire current并让旧
  Coordinator worker退出，连续B/C只更新Adapter内部latest context。
- Host不持有/比较/自算project digest；`GrantSnapshot.project_digest`和
  Adapter内部`context_generation`才是权威。Host只在G2已有
  `_pcm_adapter_pending/active`中匹配Adapter返回的generation。

### 3.1 初始上下文

G3还需要在Host构造完成（project/sequence/base_dir确定之后、明确传入了
adapter时）调用一次`begin_context(initial project, ...)`，作为初始
background Grant准备。G2的FakeAdapter测试默认“adapter ready”不会覆盖
这个初始化点；G3测试应记录构造时调用并校验传入initial snapshot/sequence/
base。默认无adapter时不得调用；不能自动创建Adapter。

### 3.2 context切换失败的处理

项目已被Host权威提交后，`begin_context`若因canonicalization/closed等抛
异常，不能继续把旧context当成新项目可用授权，也不能撤销已提交的项目数据。
建议捕获并记录显式Host错误、停视频/清intent，尝试调用
`invalidate_context`让旧pipeline进入退役；之后保持阻断，无自动WAV回退。
具体错误字段/恢复API在实现前确认。

## 4. 连续切换、旧Grant清理与播放请求

Adapter已实现以下语义，Host只需触发`begin_context`并正确响应其状态：

- A → B → C：每次成功commit调用begin_context；旧A仍retiring时，B/C只更新
  latest context。Adapter只为最终C启动一次后台Grant authorize，不为B并行
  启动。Host不能自己创建第二套Adapter/worker或补发B授权。
- cleanup_failed / ownership_uncertain：旧pipeline和Permit保留，Adapter
  blocking新Grant/Pipeline；Host保持旧视频已停、pending/active清空。
  retry_cleanup只恢复旧清理，不自动在新项目Play。
- old Grant REVOKING：Authorizer锁与activity保持到真实release；Grant
  CLOSED/lock_count=0前Adapter不放行新authorize。
- 新context在Adapter phase恢复/ready前，Host的Play只可把请求交给Adapter
  的pending机制，不能自己启动视频或fallback到Legacy。
- G3不新增“后台自动续播”：context切换不自动对最新项目发Play；必须用户
  后续显式Play。Adapter pending已有明确决定：context变化会清旧intent。

## 5. G3.4导航处理（已实现）

原formal分支只检查`_pcm_controller`活跃状态；Adapter模式下
`_pcm_controller is None`。最终实现采用“先取消旧音频intent，再允许导航”的
语义：

- `_pcm_adapter_cancel_for_navigation()`仅在显式Adapter模式且
  `_pcm_adapter_pending`/`_pcm_adapter_active`存在或
  `_playback_state=="playing"`时动作；
- 先调用`adapter.pause("navigation")`取消旧intent/音频epoch，再停video
  timer、state转paused、清Host pending/active与`_pcm_deferred_resume`；
- 取消成功后继续正常的Formal或Legacy preview导航，playhead/revision按原
  导航语义更新；
- 导航不是项目内容变化：不调用`begin_context`，不revoke Grant，不改变
  Adapter context generation；
- `adapter.pause("navigation")`抛异常时fail-closed：不得改变playhead/
  revision或隐藏旧intent，记录`navigation_cancel_failed`，保留原状态；
- 默认无Adapter及旧`_pcm_controller`（Legacy WAV）路径保持原行为；Legacy
  preview的Adapter模式也使用同一cancel-before-navigation语义。

## 6. G3故障注入/接口测试清单（实现阶段）

使用可控FakeAdapter记录`begin_context/invalidate_context/request_*`调用，
再辅以既有真实Adapter测试；至少覆盖：

1. Host构造带adapter时调用一次初始begin_context，传入initial project copy/
   sequence/base/placeholder；默认Host不调用/不创建adapter。
2. Formal commit成功：在commit handler内恰一次begin_context，传入已提交
   candidate/new sequence/base；state已权威更新；视频停、pending/active清。
3. Formal proposal被拒绝/validation失败：不调用begin_context/invalidate，
   old context generation/Grant仍可被再次Play；之前暂停不等于退役。
4. Legacy编译成功commit调用一次；编译失败返回False不调用；
   allow_preview_failure成功提交仍调用一次。
5. Undo、Redo、Import成功各触发一次；Import拒绝/重复不触发。
6. create/selectSequence触发新sequence context；add/removeTrack、clip edit、
   removeMedia、relink、recover autosave均通过commit hook触发。
7. Open/New（legacy与formal）切换旧context到新project/base/sequence；旧
   pending/active不残留；新上下文ready前Play仍audio_pending/不启视频。
8. Save As路径/base变化触发；同路径saveProject不触发。
9. `set_playhead_frame()`（空闲可导航时）不改context generation、不
   begin_context、不revoke旧Grant；仅`_revision`/playhead变。
10. Adapter模式下播放/音频pending时导航被拒绝（guard缺口修复）。
11. 连续A→B→C成功提交：Host发起最新context，Adapter只授权最终C；旧A
    cleanup_failed/ownership_uncertain时无新Grant/新Pipeline/新视频启动。
12. 旧context的迟到audio_ready在新generation下被忽略，不启动视频。
13. 新context尚未ready时显式Play只交给Adapter pending，不提前video start，
    不自动旧WAV fallback；切context清掉未派发旧intent，不自动续播。
14. begin_context异常时fail-closed：视频停/intent清/记录错误/旧context
    invalidate，无Legacy WAV自动回退。
15. G1 close retry、G2 Play/Seek/Pause、真实Adapter F1–F4和legacy默认
    回归仍保持通过。

## 7. 实现前待确认

1. hook放在`_formal_commit_from_descriptor`/`_commit_transaction`权威赋值
   之后、`_publish`之前是否与现有信号/transaction完成通知顺序兼容。
2. `begin_context`异常时采用invalidate+显式错误状态的具体Host字段/返回码。
3. 是否本轮同时修复`set_playhead_frame`对Adapter pending/active的guard（建议
   是，至少formal）。
4. Save As即使project JSON语义相同但base/media path变化也必须视为新
   context；需确认placeholder配置是否随路径变更。
5. `_formal_deferred_seek`在内容提交后的现有语义（保留UI目标但不自动旧
   音频resume）是否按本设计确认。
6. G3只改Host接线和测试；TimelineWindow实验开关、默认启用、G3之后的UI
   行为仍留待单独审查。

## 8. G3.1实现记录（本轮）

- Host显式Adapter构造完成后调用恰好一次
  `_pcm_adapter_context_changed("initial")`，交初始Project copy、sequence、
  base_dir、placeholder给`adapter.begin_context(...)`；无Adapter时不调用。
- helper先停止video timer、paused并清Host pending/active/`_pcm_deferred_resume`，
  再调用后台适配的`begin_context`；不在GUI线程等待清理。
- `begin_context`异常在helper内捕获，不让异常逃出Host构造或后续commit
  handler：Host级`_pcm_adapter_context_error`设为
  `code="pcm_context_unavailable"`并保存reason/message；随后单独调用
  `adapter.invalidate_context("context_prepare_failed:<reason>")`并单独捕获
  其异常（保存invalidate_message）。
- 故障状态持久保留到之后的context准备成功；该状态下新的Adapter Play返回
  `ok=False, code="pcm_context_unavailable"`，内部request入口也会拒绝，
  不启动视频、不调用旧WAV monitor、不回退Legacy WAV。
- `_pcm_adapter_context_generation`只记录成功begin_context返回的generation，
  失败置None。成功准备清除错误状态并记录context_requested。
- G3.1测试使用FakeAdapter验证：构造一次初始context绑定、
  begin与invalidate同时抛异常的独立捕获/不逃逸/持久fail-closed、
  失败期Play拒绝与无WAV回退、成功重试清故障、停视频/清active与pending、
  旧generation迟到audio_ready不能重启视频。

## 9. G3.2实现记录（本轮）

- Formal唯一hook点：`_formal_commit_from_descriptor()`在权威字段全部赋值后、
  `_refresh_persistence/_publish`前，调用
  `_pcm_adapter_context_changed("formal_commit")`；`commit_without_preview`/
  preview_failed但真实提交的handler也经过同一路径。
- Legacy唯一hook点：`_commit_transaction()`在preview编译失败提前返回之后、
  首次发布/刷新前完成`_project/_undo/_redo/_sequence_id/_playhead/_revision`
  替换，再调用`_pcm_adapter_context_changed("legacy_commit")`。
- 没有新增Open/New/SaveAs/Undo/Redo/Import独立hook；已确认这些入口最终
  汇入上述commit handler或legacy commit（G3.3继续审查adopt/SaveAs）。
- G3.2测试验证：Formal接受真实提交调用恰一次且传committed candidate/
  sequence/base；Formal候选拒绝与提交无预览路径（commit_without_preview）
  的行为；Legacy成功恰一次；Legacy编译失败不调用且旧context仍能Play；
  Legacy allow_preview_failure但最终提交成功仍调用；失败的提交不清理/重试
  持久context_unavailable错误状态。

## 10. G3.3实现记录（本轮）

- Legacy `_adopt_document()`在完成新Project/path/base_dir/sequence/revision、
  recovery/thumbnail状态处理后、`_publish()`前调用
  `_pcm_adapter_context_changed("adopt_document_legacy")`；同时在文档切换
  清`_formal_deferred_seek=None`（helper已清`_pcm_deferred_resume`）。
- Formal `_adopt_document_formal()`在完整新状态赋值、清除formal pending/
  deferred save/seek并调用`_start_formal_preview()`之后、`_publish()`前调用
  `_pcm_adapter_context_changed("adopt_document_formal")`。
- `saveProjectAsAt()`在保存成功、`_project/_project_path/_base_dir/_saved_json`
  等全部替换并刷新thumbnail目录后、`_publish()`前调用
  `_pcm_adapter_context_changed("save_as")`。不比较JSON是否相同；两次连续
  Save As即使第二次JSON与第一次一致，也因路径/base变化再次切换。
- 失败路径不调用/不提前切换：文件不存在/读取失败、项目validation失败、
  Save As保存异常均发生在hook前；旧context generation/error状态保持，
  旧context仍可发起Play。
- G3.3测试验证：Legacy/Formal adopt成功传新project/sequence/base并更新
  generation；旧deferred seek/resume清除；open缺失文件失败；文档校验失败
  （legacy+formal）；SaveAs成功切换；第二次SaveAs内容相同仍切换；
  SaveAs保存失败不切换且旧context可Play。

## 11. G3.4实现记录（本轮）

- `set_playhead_frame()`顶部在显式Adapter模式调用
  `_pcm_adapter_cancel_for_navigation()`；pending/active/playing时先
  `adapter.pause("navigation")`，停播放timer并清pending/active/deferred
  resume，然后照常更新playhead/revision/preview。
- 取消旧音频不触发`begin_context`、不revoke、不改Adapter context generation；
  空闲导航不会额外调用adapter.pause。
- 取消调用抛异常时返回False并停止导航，record
  `navigation_cancel_failed`，保留playhead/revision与旧intent（fail-closed）。
- 只影响显式Adapter模式；旧`_pcm_controller` guard与默认Legacy WAV导航
  行为未改。Formal和Legacy preview的Adapter分支均测试。
- G3.4测试验证：空闲导航仍允许且不切换context；pending时导航取消intent
  后更新playhead；playing时导航cancel旧音频、state paused、timer停止；
  取消后context generation与begin_context次数不变；adapter.pause异常时
  导航完全被阻止；无Adapter的Legacy WAV默认导航仍正常。

## 12. G3.5实现记录（本轮）

Host级故障注入改为使用**真实`PCMHostAdapter`状态机**，通过其可控
Authorizer/Pipeline依赖模拟Grant/Permit/cleanup所有权；不是Fake Adapter。
真实Worker/ffplay默认Pipeline的Stage F证据继续独立保留。

发现并修复的Adapter竞态：

- 原`pause()`清空`_intent_map`，而`_poll_binding`对未找到的Bridge
  generation回退原始数字。原Bridge generation可能恰好等于Host新pending的
  adapter intent generation（例如pause后Bridge gen2/新adapter intent2），
  使旧`cancelled`/`audio_ready`/`audio_failed`误命中新intent。
- 修复：`pause()`保留同一pipeline已有的Bridge→adapter intent映射（context
  begin/invalidate/close时仍清空）；`_poll_binding`只查映射，未映射则为
  None，不再把原始Bridge generation透传给Host。
- Adapter单元测试构造Bridge gen2与新adapter intent2碰撞，验证旧事件映射
  回旧intent1，unknown generation映射None，新pending不受污染。

G3.5真实Adapter+Host测试（5项）：

1. A→B→C连续commit：Host context generation已到3，但旧Grant仍REVOKING/
   active1/lock1时Authorizer只收到初始A调用，B/C都未授权；实际清理确认后
   才只为最新C授权并创建Pipeline，B始终无调用。
2. cleanup_failed：旧Grant/Permit保持REVOKING/active1/lock1；新context的
   Host pending被清、视频paused；`retryPcmCleanup()`只转发旧pipeline；
   在真实cleanup确认前不授权新context，确认后才启动B授权。
3. ownership_uncertain：旧Grant/Permit不被误release；Host pending清、
   视频停、新context不授权，多次poll不自动释放或猜cleanup成功。
4. 同context导航取消后立即新Play：旧Bridge gen2碰撞新adapter intent2；
   旧cancelled/audio_ready/audio_failed和unknown generation均不能取消新
   pending或提前启动视频；只有新Bridge gen3→adapter intent2的ready才启动。
5. Close与切换交错：旧Grant清理未确认时Host保持closing、timer不停止、
   不发pcmCloseFinished、不授权新context；旧迟到事件不复活音频/视频；
   确认真实cleanup后才发一次True并到adapter phase closed。

## 13. G3.6高层调用者最终核对（本轮）

只读审查所有`_formal_propose`/`_commit_transaction`调用点以及所有
`_project/_sequence_id/_base_dir`权威写入点；未发现绕过公共hook的新路径，
未修改TimelineHost。

| 高层入口 | 最终权威路径 | context切换 |
|---|---|---|
| applyClipEdit | formal `_formal_propose("clip_edit")` / legacy `_commit_transaction` | 成功后恰一次 |
| `_history_command`：undo / redo | formal `_formal_propose("undo"/"redo")` / legacy `_commit_transaction` | 成功后恰一次 |
| createSequence / selectSequence | formal propose ("create_sequence"/"select_sequence") / legacy commit | 成功后恰一次，新sequence传递 |
| addTrack / removeTrack / removeMediaAsset | formal propose / legacy commit | 成功后恰一次 |
| recoverAutosave | formal propose / legacy commit | 成功后恰一次 |
| `_poll_import` import | candidate确有JSON差异→formal propose("import") / legacy commit | 成功后恰一次；重复、worker失败、formal拒绝不切 |
| `relinkMediaAssetAt` | `relink_media_asset`成功→formal propose/legacy commit<br>`allow_preview_failure=True` | 成功后恰一次；probe/relink失败不切 |
| Open/New → `_adopt_document` / `_adopt_document_formal` | adopt hook | 成功后恰一次 |
| `saveProject`同路径 | 只持久化，不改_project/base_dir | 不切 |
| `saveProjectAsAt`（含formal deferred save最终进入） | save_as hook | 成功保存及路径/base替换后恰一次 |
| `set_playhead_frame` | G3.4只取消旧音频intent/继续导航 | 不调用begin_context，不改context generation |
| Host构造初始context | initial begin_context | 显式Adapter时恰一次 |

直接写入审查结果：除构造器、Formal commit、Legacy commit、两个adopt、
SaveAs外没有其他`_project/_sequence_id/_base_dir`权威赋值；普通save和导航
不改变这些内容身份。

G3.6新增8项高层测试（FakeAdapter记录begin_context次数/参数）：

1. Legacy undo+redo：各成功一次、各新增一个context且project正确。
2. Formal undo：经propose→commit handler仅一次。
3. Legacy import成功恰一次；重复import（JSON相同）不切。
4. Formal import成功恰一次；候选被拒绝不切、旧project保持。
5. Import worker失败/取消事件不切context、不污染旧context。
6. Relink成功更新媒体路径并恰一次；relink失败（probe异常）不切、旧context保持。
7. SaveAs成功切换；同路径普通Save不切context/generation。
8. 初始context失败后，失败的高层undo（nothing_to_undo）不清除
   `pcm_context_unavailable`；只有之后真正成功的权威undo提交建立新context
   后才清除错误并更新generation。

G3.6完成结论：高层操作最终只通过权威提交点触发context切换；失败/拒绝/无
变化不污染旧context；成功操作未发现重复切换。未新增UI/实验开关，Legacy WAV
仍默认。
