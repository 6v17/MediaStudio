# MediaStudio G6 实施前只读审查：最小剪辑工作流

日期：2026-12-24
审查基线：`dba90e2790ed0e43ce48e8aab164f37bd2e726f1`（G5.4 关闭后 main）
性质：**只读代码/测试/文档审查**。未修改生产代码，未新增抽象层，未重写时间线，
未接入 PCM 产品播放。只读审查不声称全量测试或 CI 通过。

## 0. 结论摘要

MediaStudio 的时间线、项目数据模型、正式预览、MP4 导出、保存/恢复**不是空白底座**：
它们已经围绕同一个 canonical `Project` 形成主要调用链，而且有实际测试和阶段证据。
当前产品入口不是旧的 Phase 0 窗口，而是 `timeline_app.py` → `TimelineWindow`
（Qt WebEngine + React timeline + WebChannel）→ `TimelineHost`。

但这些证据支持的是一款**受约束的 v1 帧精度剪辑器**，不是完整 NLE：

- 已有：单 clip 选/移/左右 trim、split、lift/ripple delete、素材拖入加 clip、撤销/重做、
  序列/轨道骨架、素材导入/库/relink、正式 MLT Worker 预览、播放/音频监听、原子保存、
  autosave/恢复、H.264/AAC MP4 导出。
- 仅有字段/占位/未接线：`transitions` 是 reserved 且编译时被忽略；`Track.enabled/locked`
  和 `Clip.name` 在 schema 中存在，但当前 UI 没有编辑入口，`locked` 也未被编辑命令执行。
- 完全缺失：canonical 路径上的 transform/position/scale/rotation/crop/opacity、
  关键帧、转场/淡化、文字/图片/标题、clip 速度/时基重映射、多选/成组/跨轨移动、
  每轨音量/pan/增益/淡化、导出设置面板、把 UI 瞬时状态（选择/缩放/滚动/undo栈）写入项目。

因此 G6 的第一步不应该是继续造项目模型或渲染基础，而应是**围绕现有闭环做一个用户可见的
小编辑面，并把它接入现有的权威命令/预览/保存/导出链**。建议见第 6 节。

## 1. 审查范围与方法

只读检查了：

- 产品入口：`src/mediastudio/timeline_app.py`、`src/mediastudio/app.py`；
- Qt/WebChannel 宿主：`src/mediastudio/ui/timeline_window.py`、`timeline_snapshot.py`；
- React 时间线与状态：`frontend/src/App.tsx`、`TimelinePanel.tsx`、`editor.ts`、
  `model.ts`、`timelineMath.ts`、`bridge.ts`、`drawTimeline.ts`、`AssetLibrary.tsx`；
- canonical 模型与编辑：`src/mediastudio/core/project.py`、`editing.py`、
  `media_import.py`；
- 预览/播放/音频监听：`src/mediastudio/preview/worker.py`、`coordinator.py`、
  `monitor_worker.py`、`project_engine.py`；
- 编译/导出：`src/mediastudio/engines/mlt/compiler.py`、`export_worker.py`；
- 相关测试与阶段文档（见各节引用）。

没有安装前端依赖：`frontend/node_modules` 不在仓库，所以本次没有执行 vitest；
只确认了源测试文件与断言存在。未跑全量 Python suite（这是只读审查，不是回归验收）。
产品运行时实际加载 checked-in `frontend/dist/index.html` 及其 assets；本次未执行
`npm run build`，也未验证 dist 与当前 `frontend/src` 的字节级构建对应关系。
这一点应作为后续首次 UI 改动前的构建核对项，不能仅凭 dist 存在推断 source 已发布。

## 2. 时间线现状：哪些交互真正可用

### 2.1 产品入口与 UI 归属

```text
src/mediastudio/timeline_app.py:48-58
  → TimelineWindow(..., project_path=path, prompt_on_close=True)
  → src/mediastudio/ui/timeline_window.py:2704 TimelineWindow（QWebEngineView）
       :2718 preview_pipeline 默认 "formal"
       :2738-2754 TimelineHost 注册为 WebChannel 对象 "mediastudio"
  → frontend/dist（timeline_window.py:62-67）或 --dev-url
  ↔ frontend/src/bridge.ts:250 connectWebChannel
  ↔ frontend/src/App.tsx
```

`src/mediastudio/app.py` 是早期 Phase 0 固定场景/legacy workbench，不是本次产品时间线；
不能把它的固定 PIP/旧窗口当作 G6 canonical 编辑能力。

### 2.2 已可用（有真实 UI handler 和权威服务端路径）

**Canvas 时间线**（`frontend/src/TimelinePanel.tsx`、`timelineMath.ts`、`drawTimeline.ts`）：

- 点击 clip 选择；点击 ruler/空白 seek；拖动 playhead；
- 拖动 clip 主体 = `moveClip`（整数 frame 位置，不改变 source_in/out）；
- 拖动 clip 左右边缘 = `trimClipStart` / `trimClipEnd`（调整源范围/时间位置，不改变另一边界语义）；
- 拖拽过程中是本地 preview interaction，释放时才 commit；取消不进历史；
- split（按钮或 Ctrl+B）、lift delete（Delete/Backspace）、ripple delete（Shift+Delete）；
- 素材库拖拽到兼容轨 = `addClip`，带 `validateAddClip` 预检和当前位置预览；
- wheel/ctrl+wheel/缩放/水平滚动、键盘 zoom/fit/Home/End；
- 快捷键：Space 播放/暂停，Ctrl+S 保存，Ctrl+Z / Ctrl+Shift+Z / Ctrl+Y 撤销/重做；
- 本地 fixture 模式（无 Qt transport）使用 demo snapshot 的 reducer 进行交互演示；
  它不等于持久化产品路径（`App.tsx:18-19,207`）。

**工具栏/项目骨架**（`frontend/src/App.tsx:430-590`、`bridge.ts`）：

- 项目菜单：New project / Open project / Save project as；
- Sequence select / create blank sequence；video-track/audio-track 添加；空轨移除；
- MEDIA 库：导入（后台 probe）、缩略图、网格/列表、Reveal、未引用素材移除、
  missing asset Relink、库内拖拽到时间线；
- Play/Pause、Export MP4、Save/Save as、recovery banner、export progress/取消；
- 状态区显示 revision、dirty、undo/redo 深度、缺失媒体提示等。

**权威编辑链**（不是只在 React 内存里）：

```text
TimelinePanel handler / drag release
  → App.onCommitEdit (App.tsx:232-238)
  → bridge.sendClipEdit(edit, snapshot.revision, playheadFrame)
  → TimelineHost.applyClipEdit (timeline_window.py:1206)
  → core/editing.py:24 apply_clip_edit(command)
       accepted types: moveClip | trimClipStart | trimClipEnd |
                       deleteClip | splitClip | addClip  (editing.py:27)
       deepcopy + canonical Project.validate()，失败不提交
  → TimelineHost commit revision / undo stack / _publish()
  → snapshotChanged → App parseTimelineSnapshot → editor.resetFromSnapshot
```

现有测试名提供足够强的代码证据：

- `tests/test_timeline_editing.py`：Python/前端 frame 语义一致、undo/redo authoritative、
  preview recompile 失败回滚、split/delete/ripple、addClip 校验与 preview/undo。
- `frontend/src/editor.test.ts`：move、trim、snap、split、lift/ripple、addClip、
  transaction/history reducer 的纯逻辑测试（共有多组 describe/it；本次未执行）。
- `frontend/src/timeline.test.ts`：snapshot 只读适配、派生几何、frame/timecode、
  preview ticket 验证（未执行）。
- `tests/test_preview_host_transactions.py`：正式 host 的 pending/busy、失败原子性、
  撤销恢复、空序列、save defer、recovery、import/relink、playback tick 等。

### 2.3 原型/受限，不应误称为完整 NLE

- **只有单 clip 的上述基本编辑**。没有多选/成组/复制粘贴/duplicate/跨轨移动；
  move/trim 都在当前 track 内，冲突时按现有规则 clamp/snap，不提供 ripple trim、
  roll、slip、slide、insert/overwrite 模式。
- **`ClipEdit` 只有 6 种类型**（`editor.ts:5-11`）；没有属性编辑、效果、转场、
  speed/time-remap、volume、opacity 等命令。
- `addClip` 总是使用素材完整 `source_out = duration_frames`，不提供入点选择；
  见 `core/editing.py:54-63`。
- **`Track.locked` 目前不是有效行为**：schema 保存/校验 `locked` 和 `enabled`
  (`core/project.py` 的 Track 字段与 `to_dict/from_dict`)，但 `apply_clip_edit`
  没有检查 `locked`；React App/TimelinePanel 也不引用这两个字段（grep 计数为 0）。
  因此“锁定轨不能编辑”目前不能算已实现。
- `TimelineHost` 中仍有 legacy preview / PCM adapter 等可选代码路径；正式
  `TimelineWindow` 默认 `preview_pipeline="formal"`，`timeline_app` 不向
  TimelineWindow 传任何 PCM 参数（`timeline_app.py` 无 `pcm`）。PCM 仍是实验
  可选能力，不属于 G6 默认产品播放；本次不接、不改它。

## 3. 项目模型：是否统一

### 3.1 单一 canonical 模型已存在

`src/mediastudio/core/project.py` 的 dataclass 是权威结构；React 的
`frontend/src/model.ts` 是它的只读镜像，**不是第二份项目模型**。

```text
Project (schema="mediastudio.project", schema_version=1)
  id / name / settings(width,height,frame_rate,audio_sample_rate)
  active_sequence_id
  media_assets: MediaAsset[]
  sequences: Sequence[]
       id/name/frame_rate/width/height/audio_sample_rate
       tracks: Track[]
           id/name/kind(video|audio)/enabled/locked/clips[]
               Clip: id/name/asset_id/timeline_start/source_in/source_out
       transitions: Transition[]  ← reserved placeholder
           id/kind/from_clip_id/to_clip_id/duration_frames
```

- 所有位置/范围是**整数帧**，时间基准是 `FrameRate(num,den)`；`Clip` 的
  `source_in`/`source_out` 是源素材帧轴，`timeline_start` 是序列帧轴
  （`docs/project-model.md`、`core/project.py`）。
- React 通过 `build_timeline_snapshot` 收到 verbatim Project（`model.ts` 注释；
  `TimelineHost._make_snapshot`），本地 reducer 只对副本做 preview，
  authoritative 成功后才 `resetFromSnapshot`。
- `Project.validate()` 是语义权威；`apply_clip_edit` 每次用 deepcopy 应用，
  `draft.validate()` 后才返回新 Project；因此 preview/export/save 读的是同一模型。
- `Project` 的 schema 是严格的 v1 key set，`from_dict` 读取当前唯一版本；
  未见可用的 schema migration/兼容旧 v2 字段。把新属性直接塞进 v1 不是安全做法；
  未来 transform/transition 需要明确的 schema/version 与 compiler 支持。

### 3.2 缺失/仅是字段

- **没有 transform/effect 任何字段**：position、scale、rotation、crop、opacity、
  anchor、keyframe、speed、clip gain 等均不存在；`Project` 严格校验会拒绝未知字段。
  `MltProjectEngine.update_overlay()` 仍明确抛出
  `NotImplementedError("Phase 1.2 canonical renderer has no editable PIP/transform parameters")`
  （`engines/mlt/project_engine.py:70-71`）。
- **transitions 只是 reserved**：模型校验关系/时长，但 `MltProjectCompiler`
  把它们放入 `ignored_transition_ids`（`compiler.py:501`），不生成 MLT 转场；
  `test_project_compiler.py::test_compiler_handles_example_transition_as_reserved_noop`
  明确这是 noop。
- **`lock/enabled` 只有字段**：见上；没有 UI toggle，也没有锁定拒绝。
- **`Clip.name` 只在 split 时复制**（`editing.py` split 分支），没有 clip 改名入口。
- 没有图片/标题/文字素材：canonical media import 支持 video 与 audio；
  probe 的 image 被作为 unsupported 分类，MediaAsset kind 只有 video/audio
  （`media_import.py`、`model.ts:18-28`）。

## 4. 预览链路：同一状态能否驱动 MLT 合成预览

**能，且不是只靠旧引擎**：

```text
TimelineWindow 默认 preview_pipeline="formal" (timeline_window.py:2718)
  → TimelineHost 的 formal PreviewSessionCoordinator
  → preview/worker.py
       :133 Project.from_dict(snapshot)
       :181 重新从 snapshot 建立 project（后续）
       MltProjectCompiler(...).compile(project, sequence_id, base_dir)
       session.render(frame) → PreviewFrame
  → host._on_formal_frame_ready / _on_formal_transaction_finished
  → previewChanged / previewContextChanged / projectCommandCompleted 信号
  → frontend bridge.ts:266-304 事件入口
  → App.tsx 的 preview/ticket/epoch/generation 门禁（model.ts previewTicketReason）
  → <img src={preview.data_url}> 显示 640px canonical preview
```

证据与约束：

- `tests/test_formal_timeline_window.py` 确认 production window 默认 formal ticket/
  completed command；`test_preview_host_transactions.py` 覆盖异步 pending、stale seek
  合并、revision/generation/epoch、失败回滚、空序列、播放 tick 等。
- 预览是**正式 Worker 异步逐帧结果**（PNG/data URL 路径），不是主线程临时渲染；
  UI 明确区分 `CANONICAL` / `SAVED SNAPSHOT`，拖动本地预览期间可见 stale 标记。
- 播放：formal playback tick 用 coordinator 的 session 推进 frame；音频监听默认是
  `_prepare_audio_monitor` → `monitor_worker.py` → `MltProjectSession.export_audio_wav`
  → ffplay（`timeline_window.py:1943-1983`）。`ffplay` 不在 PATH 时 audio unavailable，
  视频仍可静音播放；无音频轨时状态为 silent。
- **不能从现有预览推出“实时广播级 NLE”**：仍是快照/事务式 Worker 编译与逐帧渲染，
  性能、延迟、长片连续播放稳定性不是本次审查的验收；只确认产品入口存在可用的
  正式预览闭环。
- `TimelineHost` 存在 PCM experimental 分支；默认调用没有传 PCM opener/launch，
  不属 G6；不能把 PCM 实验代码算作预览基础。

## 5. 渲染链路与保存恢复

### 5.1 MP4 渲染使用同一 Project

```text
App.onExportMp4 (App.tsx:306-314)
  → bridge.exportMp4Dialog
  → TimelineHost.exportMp4Dialog / exportMp4At (timeline_window.py:1585-1649)
  → export_worker.py:35 Project.load(snapshot.json, check_files=False)
  → MltProjectCompiler(preview_width=320).compile(project, sequence_id, base_dir)
  → session.export(output_path)
       compiler.py:159-223 avformat consumer; H.264/AAC MP4
  → exportChanged 进度/完成/失败/取消 → App export panel
```

- 预览和导出**都**在各自 worker 中从同一 canonical JSON 重新构造 `Project`
  并调用 `MltProjectCompiler`；不是两套手写渲染数据。
- `tests/test_desktop_export.py`：真实 H.264/AAC 导出、后台进度、
  authority 不变、验证/取消并保留既有目标文件。
- `tests/test_project_compiler.py`：多视频轨 opaque 层级/空档黑底/trim 边界、
  多音频轨 mix、源帧 vs 时间轴帧、seek 确定性、保留 transition noop、
  真实导出音视频存在。
- Compiler 当前实现能力边界：enabled audio tracks 用 MLT `mix` additive 混音；
  加黑色背景和多个 video playlist；**没有 video composite/transform/transition**；
  `hide` 按 video/audio 轨控制。多视频轨的语义是 opaque 层级覆盖，不是可调画中画。
- 导出 UI 只看到 MP4 dialog + 进度/取消；没有编码器/码率/分辨率设置面板。
  预览固定默认宽度（640），导出 worker 用 preview_width=320 仅用于编译/profile 兼容；
  不能把当前 MP4 导出说成“任意编码设置”。

### 5.2 保存、重开与恢复

```text
Save: App.onSave → sendSaveProject → TimelineHost.saveProject (timeline_window.py:1731)
  → Project.save (core/project.py:732-749)
       validate → to_json → mkstemp same dir → flush/fsync → os.replace
Open: TimelineHost.openProjectAt (timeline_window.py:1377)
  → Project.load → new Project → adopt/reset editor & snapshot
Autosave: TimelineHost._autosave_now (timeline_window.py:1122-1140)
  → <project>.autosave.json → _discover_recovery → recovery banner → explicit recover
```

- 原子保存、失败保持磁盘/脏状态、临时文件清理、autosave recovery 显式选择、recovery
  事务化：`tests/test_project_persistence.py`、
  `test_preview_host_transactions.py::test_formal_*recovery*` 有对应断言。
- 打开 missing media 后项目引用仍加载、preview/export 等 relink 修复，relink 走同一
  authoritative preview 事务并有测试（`tests/test_media_relink.py`）。
- **恢复的是 Project 编辑内容**：Project JSON 不含 selection、scroll/zoom、ticket、
  撤销栈、临时 preview 等 UI 状态；当前 Project schema 也不保存这些。
  playhead 可在启动参数/运行期传入，但不属于 Project 文件。关闭重开应恢复
  assets/sequences/tracks/clips/settings，不应承诺恢复瞬时 UI。
- 没有观察到项目 schema migration；v1 之外版本直接拒绝（`Project.from_dict`）。

## 6. 最小可交付闭环与第一笔代码建议

### 6.1 G6 最小可交付闭环（建议作为 G6.0 验收脚本）

**单序列、单轨视频的最小真实剪辑闭环**（音频轨、库管理、多轨作为现有增强可回归但
不作为首轮新增范围）：

1. 用 `python -m mediastudio.timeline_app --project <project.json>` 打开 canonical
   project；或 UI 新建空 project。
2. 通过 Import media 选择一段受支持 CFR 视频；后台 probe 成为 MediaAsset；
   在 Media library 中看到它。
3. 把 asset 拖到一条 video track，产生 `addClip`；Project 中出现 canonical Clip。
4. 选中该 Clip，拖动/左右 trim，在 playhead 处 split，执行 lift 与 ripple delete，
   再 undo/redo；每一步 React 只做 preview，释放后 Python authoritative commit，
   preview（与 stale ticket gate）随 revision 更新。
5. 保存（原子 `Project.save`），关闭并重新打开同一 JSON；Clip/Track/Sequence
   编辑内容与保存前一致；如存在 autosave 且 dirty，banner 可显式恢复。
6. Export MP4；输出 H.264/AAC 文件，预览与导出都由同一 Project 经
   `MltProjectCompiler` 得到（无 transform/transition 等未实现字段）。

这个闭环的**底层已经是现有代码**，不需要新模型/新渲染适配器。G6 的第一笔工作应
把它固定为可回归的端到端验收，再增量补用户真正缺的编辑面。

### 6.2 推荐第一笔代码改在哪里

**建议 G6.1 先做“选中 Clip 的数值属性检查器”，而不是先做 transform/转场或新底座。**

理由：

- 用户已经能在 canvas 上拖 clip/trim，但右侧只有只读的 contract note
  （`App.tsx:536-539` 显示 timeline_start/source 范围），没有可编辑的属性面；
  这使现有时间精度能力只停留在鼠标拖动。
- 它只需要复用**现有字段和现有命令**，不新增 schema：
  - 显示并编辑 `timeline_start`、`source_in`、`source_out`（按帧）；
  - 写入分别复用 `ClipEdit.moveClip` / `trimClipStart` / `trimClipEnd`；
  - 经现有 `onCommitEdit → sendClipEdit → TimelineHost.applyClipEdit →
    core/editing.apply_clip_edit → validate → preview transaction`；
  - pending/busy、revision、undo/redo、preview refresh 全部沿用现有机制。
- 改动落点优先在 `frontend/src/App.tsx` 的选中 Clip 区域，使用
  `TimelinePanel` 已暴露的 `ClipEdit`/`onCommitEdit` 约定；不需要改
  `Project` schema、编译器、PCM 或 legacy Phase 0 窗口。
- 先用现有 `frontend/src/editor.test.ts` 的 frame 语义与
  `tests/test_timeline_editing.py` 的 authoritative 测试做边界回归，
  再补 UI 交互测试；不要先把 transform/transition 的 schema 改动混进来。

紧随其后的两个小缺口（仍不做新抽象）：

1. **`Track.enabled/locked` 的产品化**：当前字段存在但不影响编辑；先明确语义并补
   authoritative 拒绝锁定轨编辑、UI toggle/持久化同链。
2. **属性/媒体 UX 修正**：例如音频-only 素材可导入但主文件 filter 文案仍称
   “Video files”，库空状态文案也偏视频；这些小文案不应混进模型改动。

### 6.3 明确不应现在做（避免把边界搅在一起）

- 不要在 v1 Project 里临时塞 transform/opacity/transition 字段然后只在 UI 显示；
  那会制造“保存了但预览/导出不生效”的假能力。它们需要独立 G6 子阶段：
  模型/版本、编辑命令、MLT 图、preview/export 同一语义、真实渲染与回归证据。
- 不要借 G6 改 PCM 默认、PCM UI、hardlink/TOCTOU/E07/E11。
- 不要重写 React timeline 或另起一套 canvas/模型；当前 authoritative 链已经成立，
  优先增补面而不是换底座。

## 7. 关键调用链索引（按审查问题）

| 问题 | 结论 | 主要证据 |
|---|---|---|
| 时间线交互 | 存在真实可操作 canvas+工具栏；有限 v1 编辑 | `TimelinePanel.tsx:169-370`, `App.tsx:430-590`, `editor.ts`；`test_timeline_editing.py` |
| 项目模型 | Python canonical `Project` 单一模型，React只读镜像 | `core/project.py:72-432,717-800`, `model.ts`；`docs/project-model.md` |
| 预览 | 正式 Worker 由同一 Project 编译 render，票务门禁真实 | `timeline_window.py:2707-2772`, `preview/worker.py:133,181`, `preview/coordinator.py`；`test_preview_host_transactions.py` |
| 渲染 | 导出 worker reload 同一 Project → compiler.export H264/AAC | `export_worker.py:35`, `compiler.py:159-223,324-501`, `timeline_window.py:1585-1649`；`test_desktop_export.py`, `test_project_compiler.py` |
| 保存恢复 | atomic save + autosave/recovery + reopen；UI瞬时状态不持久 | `core/project.py:732-800`, `timeline_window.py:1090-1148,1731-1808`；`test_project_persistence.py` |

**最终审查判断：当前最值得做的是把“已在后台成立的闭环”变成用户可见、可精确操作的
编辑体验；不是再建一套模型/时间线。**
