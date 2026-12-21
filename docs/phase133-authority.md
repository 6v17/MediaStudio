# MediaStudio Phase 1.3.3 — Python 权威编辑闭环

状态：**React 编辑 → WebChannel → Python 校验/应用 → MLT 重编译 → 真实预览刷新已闭环**。真实 Qt WebEngine **13/13** 验收；Python **76 passed**；Vitest **18 passed**。

![Phase 1.3.3 closed loop: V3 moved by drag, React synced clean, real preview changed green→blue](evidence/phase133_closed_loop.png)

- 真实验收报告：[phase133_report.json](evidence/phase133_report.json)
- 截图：[phase133_closed_loop.png](evidence/phase133_closed_loop.png)
- 复现：`$env:QTWEBENGINE_CHROMIUM_FLAGS='--no-sandbox'; .\.venv\Scripts\python.exe scripts\verify_phase133.py`
- 权威实现：[core/editing.py](../src/mediastudio/core/editing.py) · [ui/timeline_window.py](../src/mediastudio/ui/timeline_window.py) · [frontend/src/bridge.ts](../frontend/src/bridge.ts) · [frontend/src/App.tsx](../frontend/src/App.tsx)
- 新测试：[tests/test_timeline_editing.py](../tests/test_timeline_editing.py)

## 命令协议

React 拖动期间仍是本地即时预览（`SAVED SNAPSHOT / preview not refreshed`）；pointerup 不直接 commit 本地历史，而调用 WebChannel：

```json
{ "type": "moveClip", "clipId": "clip_v3", "timelineStart": 180,
  "base_revision": 1, "playhead_frame": 90 }
```

Python `TimelineHost.applyClipEdit(raw)` 用 `core.editing.apply_clip_edit` 在权威 Project 副本上应用（与前端 reducer 同帧语义：move 只改 timeline_start；左裁同步 timeline_start/source_in；右裁 exclusive source_out；碰撞最近合法槽/边界 clamp），`draft.validate()` 后再尝试用 `MltProjectCompiler(preview_width, base_dir).compile(candidate)` 与 `render(playhead)` 编译真实预览。只有编译/渲染成功才提交权威 Project、revision+1、undo 栈 push、清 redo，然后发 `snapshotChanged` + `previewChanged`。响应：

```json
{ "ok": true, "changed": true, "revision": 2, "snapshot": { "...": "canonical wrapper + history" } }
```

失败响应 `{ok:false, code, message, revision}`，不改变权威 Project/revision/history/preview/session。错误码：`stale_revision`（base_revision 不等于当前 revision）、`invalid_command`、`unknown_clip`、`unknown_sequence`、`unknown_asset`、`preview_failed`、`nothing_to_undo`、`nothing_to_redo`。过期命令不重放/不猜测；预览编译失败事务回滚（旧 session/preview/project/revision/history 全部保留，测试 monkeypatch compile 抛错验证）。

Snapshot root 增加可选 `history: {undo_depth,redo_depth,can_undo,can_redo}`；canonical `project` 字段仍原样、不含历史/playhead。`set_playhead_frame` 仍只读导航且更新 revision/真实预览（不计历史）。`undo(raw)` / `redo(raw)` 需要 `base_revision`（与 `playhead_frame`），由 Python 权威栈交换 Project 快照并重编译预览。

## React 同步 / 回滚

- `bridge.ts` 仅暴露受控 `applyClipEdit/undo/redo` WebChannel RPC，并 Promise 化响应；不存在 replaceProject/MLT 访问。
- `onCommitEdit`：连接且有权威 history 时 `sendClipEdit(edit, snapshot.revision, localPlayhead)`；等响应。成功→`parseTimelineSnapshot(response.snapshot)` 更新 snapshot，reducer `resetFromSnapshot(... preserveSelection)`，dirty false，history counts 来自 Python `serverHistory`；预览由 Python 的 `previewChanged` 更新，Green V3 移走后 frame90 显示真实 Blue V2。
- Undo/Redo 按钮与快捷键在有权威 host 时调用 Python；成功后同样用返回的 snapshot 重置本地草稿/history 显示；Python 编译失败/过期则前端 `cancelClipEdit` + 回到权威 snapshot，保留选区并显示 `Python rejected command (code): message`，不保留假成功。
- 无 Qt 的浏览器 fixture 开发模式仍使用本地 reducer/history（不能写回），和 Qt 连接模式区分。Python `snapshotChanged` 不再覆盖正在进行的拖拽预览。
- **持久化边界**：权威状态在 Python 内存中，刷新/重开窗口会回到磁盘初始 JSON；尚未实现保存按钮/自动保存/项目文件写回与跨会话历史。没有新增删除/分割/复制粘贴/多选等功能。

## 真实验收 13/13

1. 初始 saved snapshot rev1/history0，frame75 预览真实绿色 V3。
2. Pointer 拖动 V3：frame90→210（+120帧），本地预览 `[180,240) src0–60`，past0/interaction=true/dirty=true/stale；Python revision仍1。
3. pointerup → Python 应用并重编译 rev2、Undo1/Redo0、UI 同步 dirty=false、Saved snapshot rev2、`MLT 7.42.0`/CANONICAL；真实预览 frame90 从绿变蓝（V3移走露出V2）。截图见上。
4. Undo 按钮→Python 权威 undo rev3、redo1、V3回60–120、真实预览回绿色；Redo→rev4、V3回180–240、预览回蓝色。
5. 直接向 host 发 `base_revision:1` 的过期命令 → `stale_revision`，snapshot/preview/project 字节不变。
6. `set_playhead_frame(180)` → 真实预览在新位置显示绿色 V3（说明编译图随项目更新，不是旧图缓存）。
7. Python 3 项新测试另验 stale/history/nothing_to_redo、预览编译失败全回滚、移动/左右裁切 clamp 与不 mutate 输入；全量76 passed（73+3）。前端 Vitest18 passed。

## 仍未做

项目保存/自动保存/磁盘写回、跨重启 undo、重做栈持久化、协同/冲突合并、命令日志、实时音频、更多编辑命令。当前是单窗口单权威 host 内存事务，revision 只防本会话过期命令。
