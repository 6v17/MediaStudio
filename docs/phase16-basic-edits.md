# MediaStudio Phase 1.6 — 基础剪辑交互：删除、Ripple Delete、Split

状态：**前端与 Python 权威命令同步实现，自动化语义测试通过**。真实 WebEngine 的旧闭环回归 **13/13** 仍通过；本阶段新增操作的验证为 Vitest 21 passed、Python 81 passed，未另做新按钮的完整 WebEngine 录屏验收。

- **Delete (lift)**：移除选中 Clip，其他 Clip 位置不动，允许留下间隙；`Shift+Delete` 或 RIPPLE 按钮为 ripple 模式。
- **Ripple Delete**：移除 Clip，并把**同一轨**中位于其后的 Clip 左移被删片段时长；其他轨不移动。若删的是末尾，序列派生时长自然缩短；Host 会把后续 playhead 钳到新范围。
- **Split**：`Ctrl+B` / SPLIT 按钮在本地 playhead 的整数帧切开选中 Clip。左段保留原 `source_in`，`source_out=source_in+offset`；右段 `timeline_start=atFrame`、`source_in=旧source_in+offset`、`source_out=旧source_out`；两段半开区间首尾相接、源范围不重叠不丢帧。切点必须在 clip 内部；重复/空 `newClipId` 拒绝，右段新 ID 由前端生成 `clip_<uuid>`。
- 三种命令沿用现有 `ClipEdit + base_revision + playhead_frame` → Python `apply_clip_edit` → `validate()` → 候选 MLT 重编译事务 → snapshot/revision/history/真实预览；Undo/Redo 恢复完整规范 Project 快照。编辑器本地 fixture 模式仍用同一 reducer。
- 工具栏 `SPLIT / DELETE / RIPPLE` 根据选区与 playhead 是否在 Clip 内部禁用；选择 preserve 保持；选中被删则清除。
- **基准口径（待做，不急着优化）**：记录 1280×720、320×180 素材、3 视频轨/2 音频轨、240 帧的 Qt WebEngine 播放约 30fps 是样例基线；后续应单独测不同分辨率、视频轨数、时长、PNG 编码/WebChannel 往返与主线程事件循环切片，再决定 worker/缩略图传输/直接 RGBA。本阶段未宣称复杂工程实时性能。
- Phase 1.5 播放无实时声卡监听；新 split/delete 未改变该边界。
