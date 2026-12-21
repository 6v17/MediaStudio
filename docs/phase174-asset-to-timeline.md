# MediaStudio Phase 1.7.4 — 素材库拖入时间轴，自动创建 Clip

状态：**导入 → 素材库 → 拖入视频/音频轨的闭环已打通**。真实 Qt WebEngine UI **17/17**，Vitest **24 passed**，Python **93 passed**。仍是完整源范围插入到空位，不做覆盖/插入波纹/重排 Clip。

![Phase 1.7.4: Blue 440 dropped to V3 and A2; real blue preview at frame200, library open, 7 clips total](evidence/phase174_drop.png)

- 真实报告：[phase174_report.json](evidence/phase174_report.json)；脚本：[verify_phase174.py](../scripts/verify_phase174.py)；Python 测试：[test_timeline_editing.py](../tests/test_timeline_editing.py)；前端语义测试：[editor.test.ts](../frontend/src/editor.test.ts)。
- 拖拽源：素材库网格卡/列表行 `draggable`，`dragstart` 写 `application/x-mediastudio-asset` + text/plain，并将 `draggedAssetId` 提到 App（也暴露 root `data-dragged-asset` 仅用于诊断/验收）。选中信息仍来自 canonical snapshot。
- 拖拽目标：时间线 stage 的 `dragover/drop`；将指针转成真实可见轨道行（`layoutTrackRows` y）与整数目标帧 `max(0, round(xToFrame))`（2.9179+ px/f 仍精确到帧）；叠层显示预计新 Clip 的轨道/起点或结构化拒绝原因。没有可拖动的矩形或覆盖提示，因为本阶段只接受空位。
- 新权威命令 `ClipEdit = {type:"addClip", assetId, trackId, timelineStart:int, newClipId}`；React `validateAddClip` 与 Python `apply_clip_edit` 同语义。Python 先识别 addClip，无需已有 clipId。
  - `assetId` 必须来自 `Project.media_assets`；`trackId` 必须属于当前 sequence；新 ID 全项目唯一；`timelineStart` 非负整数。
  - **帧率一致**：`asset.frame_rate == sequence.frame_rate` 才可加入；25fps 素材拖入30fps序列 → `frame_rate_mismatch`（不偷偷 conform，不建 Clip）。测试里的 25fps extra 是未引用素材，仅验拒绝路径，从未加入时间线。
  - **轨道媒体类型**：视频轨允许当前 v1 CFR 视频资产；音频轨要求 `asset.has_audio`，video-only 素材 → `audio_track_without_audio`。
  - **重叠**：新区间 `[start,start+asset.duration_frames)` 与目标轨任意现有 Clip 相交 → `clip_overlap`，不改现有 Clip、不自动移动/覆盖/波纹挤压。
  - 成功追加 `Clip(id=newClipId, asset_id, timeline_start, source_in=0, source_out=asset.duration_frames)`，按 timeline_start 排序，`validate()` 后返回新 Project。
- `MediaAsset` 与 `Clip` 分离：同一 `asset_a1` 可同时被既有 clip_v2/A1-audio 以及新 V3 Clip、新 A2 Clip 引用；每个 Clip 都有独立 id/轨道/入出点，移动/裁切/删除仍只作用于那个 Clip。
- 全过程走既有权威事务：`addClip` → revision+1 → MLT 重编译真实预览 → snapshot/history → Undo 移除新 Clip/Redo恢复 → dirty/autosave/Save；真实像素验收：frame200原暗V1，V3新Clip f150–390显示后蓝色，Undo回暗，Redo回蓝。之后 A2 音频新增不改 V2/V3。Save/reopen保留新增引用。
- 前端本地 reducer 同样支持 addClip（无 Qt fixture/测试回退）；真实桌面默认走 Python RPC。边界修正：drop x 在 header 右边界 0.5px 浮点误差内仍视为 frame0。
- **自动验收方式**：在真实 Qt WebEngine DOM 用 `new DataTransfer()` + `DragEvent('dragstart'/'dragover'/'drop')` 触发真实 React handlers，不是直接调用 Host 命令；指针坐标映射到实际 Canvas 尺寸/ppf。未做人工鼠标拖动录屏；文件对话框等非本阶段不变。
- **暂不支持**：拖已有 Clip 重排、拖入重叠时覆盖/插入/自动避让、仅选素材部分源区间拖入、不同 fps conform、纯音频/图片/VFR 导入。没有素材库播放器/代理/转场/特效。
