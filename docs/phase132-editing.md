# MediaStudio Phase 1.3.2 — 前端编辑命令、时间轴交互与撤销/重做

状态：**前端本地编辑已实现并通过真实窗口 12/12 验收**。React 在规范 Project 的**本地副本**上执行选择、拖动、左右裁切、点击/拖动播放头、撤销/重做；**不碰 MLT、不调用 Python 编辑 slot、不写回 JSON**。Python 写回/重编译预览是下一步 1.3.3，当前界面明确标记草稿和旧预览。

![Phase 1.3.2 local draft: selected Blue clip moved 30 frames, preview remains saved snapshot](evidence/phase132_editing.png)

- 验收报告：[phase132_report.json](evidence/phase132_report.json)
- 截图：[phase132_editing.png](evidence/phase132_editing.png)（拖动提交后：选中 `clip_v2`，timeline `[30,150)→[60,180)`，源 `0–120` 不变；历史 Undo 1；Program Monitor 标 `SAVED SNAPSHOT / preview not refreshed`）
- 源码：[editor.ts](../frontend/src/editor.ts) · [editor.test.ts](../frontend/src/editor.test.ts) · [TimelinePanel.tsx](../frontend/src/TimelinePanel.tsx) · [App.tsx](../frontend/src/App.tsx)
- 验收脚本：[verify_phase132.py](../scripts/verify_phase132.py)

## 纯命令/reducer（可脱离 UI 测试）

`editor.ts` 不 import MLT/Qt。`EditorState` 持 canonical `project`、`baseline`、`playheadFrame`、`selectedClipId`、`past/future` 快照栈、`interaction`（拖动预览事务）和 `dirty`。

`ClipEdit` 都是**绝对目标整数帧**，`applyClipEdit(project, sequenceId, edit)` 返回新 Project（无变化返回原引用），从不 mutate 输入：

| 命令 | 语义 / 边界 |
|---|---|
| `moveClip {clipId,timelineStart}` | 只改 `timeline_start`；`source_in/source_out`、时长不变。目标若重叠，在**同一轨**找距离最近且能放下的边界（0 或其它 clip 的 start/end）；无可用位置保留原值；提交后按 timeline_start 排序 |
| `trimClipStart {clipId,timelineStart}` | 左裁/扩展：`delta = newStart-oldStart`，同时 `timeline_start += delta`、`source_in += delta`；`source_out` 和 right edge 固定。范围 clamp：`newStart>=prev.end`、`newStart>=oldStart-source_in`、至少剩1帧 |
| `trimClipEnd {clipId,timelineEnd}` | 右裁/扩展：`timeline_start/source_in` 固定，`source_out = source_in + (newEnd-oldStart)`（exclusive 出点）；clamp 到 `next.timeline_start`、`oldStart + asset.duration_frames-source_in`、至少1帧 |
| `setPlayhead {frame}` | `clamp(round(frame),0,sequence.duration_frames)`；不进 undo、不 dirty |
| `selectClip {clipId|null}` | 不存在 ID 忽略；不进 undo、不改 Project |
| preview / commit / cancel | pointer move 期间 `previewClipEdit` 每次都从**拖动前的 committed base**计算（不会累积重复 delta），`past` 不增长；pointerup 提交一条历史，pointercancel/Esc 丢弃；无变化预览不提交 |
| undo / redo | 交换完整 canonical Project 快照；新编辑清空 future；历史上限100；dirty 以 `project` vs `baseline` JSON 判断；Undo 回到 baseline 自动 clean |

Playhead 是瞬时视图状态，不是 Project 字段/历史命令；拖动态 `previewClipEdit` 的 `project` 是候选草稿，`interaction.base` 保存事务前快照。

## Canvas 交互

- 命中：pointer 坐标 → row（`layoutTrackRows` 当前 scrollY）→ Clip 矩形（`clipGeometry`，当前 zoom/scroll）→ 左右 8px 内为 trim-start/trim-end，其余为 move。必须在 body 内；header 不响应。每次 pointerdown 同时 `setPlayhead(floor(xToFrame))`，所以点击/拖动 ruler、空白或 Clip 都会定位到**整数帧**播放头；ruler 开始拖动可 scrub。
- 选择：点击 Clip → `selectClip` 蓝白高亮描边、两侧白色 trim grips、工具栏 `SELECTED clip_v2` 与 Overview 内选中片段详情；选择不 dirty/不入历史。
- 拖动：pointerdown 保存 `originFrame = xToFrame(x)`、原 start/end；pointermove `delta=round(xToFrame(x)-originFrame)` → `previewClipEdit` 绝对目标；pointerup `commitClipEdit`。拖 Clip 本体移动时间线；拖左右边缘裁切并维护源范围。
- 鼠标捕获：`setPointerCapture`（对合成 PointerEvent 也容错），pointercancel 撤销事务。Esc 取消预览；Stage 聚焦时 `Ctrl/Cmd+Z` Undo、`Ctrl/Cmd+Shift+Z` 或 `Ctrl/Cmd+Y` Redo。工具栏 `↶ Undo n` / `Redo ↷ n` 按钮同样可用，并显示 past/future 数量/disabled 状态。
- 视口快捷键仍保留：`+/-/0/Home/End`、wheel/Shift+wheel/Ctrl+wheel；它们只改 view state，不进历史也不改 Project。
- **诚实预览边界**：`previewStale = dirty || preview.frame !== localPlayhead`。本地草稿或播放头改变而 Python 尚未重渲染时，Program Monitor/Pill 显示 `SAVED SNAPSHOT`、`preview not refreshed`，top phase badge 显示 `LOCAL DRAFT / EDIT ENABLED`，底部 `LOCAL DRAFT · not written to Python` 或 `clean · synced snapshot`。不把旧 MLT 预览伪装成已编辑结果。
- Python `snapshotChanged` 只在 `!dirty && !interaction` 时 `resetFromSnapshot`（保持原 1.3.1 live playhead→preview 验收仍过）；一旦有本地编辑，外部快照不覆盖草稿（避免静默丢编辑），待 1.3.3 做版本/冲突和写回。

## 验收（真实 Qt WebEngine，12/12）

`verify_phase132.py` 在真实窗口通过 PointerEvent 驱动 React Canvas，并读 DOM dataset/Overview 验证：

1. 初始 clean、playhead75、past/future0；pointerdown frame90 选中 `clip_v2`，Overview `Selected Blue 440: f30–150, src 0–120`，本地 playhead90（preview 仍 frame75 → 标 stale）。
2. pointermove 到 frame120 → `interaction=true`、`past=0/future=0`、dirty true、Overview `f60–180, src 0–120`；此时未入历史。截图（pointerup 提交后）中 Blue Clip 已右移30帧、有选中描边/handles，top `LOCAL DRAFT`，Program Monitor `SAVED SNAPSHOT`。
3. pointerup → past1、dirty、future0、`f60–180, src 0–120`；Undo → past0/future1、clean、原 `f30–150`；Redo → moved；再 Undo。
4. 右缘拖左20帧并提交 → `f30–130, src 0–100`（source_out exclusive）；Undo 还原。
5. 左缘拖右20帧预览/提交 → `f50–150, src 20–120`（右缘/source_out固定）；焦点在 Stage 发 Ctrl+Z → 回 `f30–150`、future1、clean。
6. 点 ruler frame200 → 本地 playhead200、readout `00:00:06:20`、clean、selection保留、preview badge仍 stale（Python未写回）。

自动测试：**Vitest 18 passed**（旧10 + 新8 editor reducer 测试：clone/selection/playhead无历史、移动仅 timeline、碰撞最近合法槽/排序、左右裁切 source 轴/asset上限/下一clip边界/1帧最小、预览事务不累计不入历史、取消还原、commit单条历史、undo/redo、新编辑清 future、no-op不提交、reset）。Python 全量 **73 passed** 仍绿（后端未改）。1.3.1 的只读20/20、Phase1.2 37/37 与 MLT版本锁不回归（旧 verify_phase13 在编辑 UI 上仍通过其只读断言；其历史报告/screenshot 是 1.3.1 时期证据）。

## 明确未做（1.3.3 边界）

- **没有 Python 写回**：WebChannel 没有 `applyEdit/commitProject/save` 等 slot；React 本地副本、undo栈不会发给 Python或磁盘；刷新/重新加载丢失本地编辑。
- **预览/导出不随草稿刷新**：Program Monitor 明确显示 saved snapshot；不得把移动后的 UI 当作最终 MLT 输出。
- 没有删除/复制/粘贴/分割/ripple/多选/框选/吸附开关/键盘微调/项目文件保存；只有 1.3.2 指定的基础五类与 undo/redo。
- 没有历史持久化/跨项目 undo/协同冲突解决；单序列、单草稿、100步内存历史。
- 下一步：把 `ClipEdit` + revision/base project hash 发给 Python，Python用 canonical validation/apply 命令修改权威 Project、返回新 snapshot/revision，再 `MltProjectCompiler` 重编译预览；编辑事务/冲突/stale graph 仍需设计，React绝不能直接操作 MLT。
