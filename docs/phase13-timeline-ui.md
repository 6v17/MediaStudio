# MediaStudio Phase 1.3.1 — React + TypeScript + Canvas 只读时间轴 UI

状态：**1.3.1 只读基线已实现并通过 20/20 验收**。后续 [Phase 1.3.2](phase132-editing.md) 已在本地草稿上增加选择/拖动/裁切/播放头/undo-redo；Python 写回/重编译预览仍未做。以下文档保留 1.3.1 只读阶段的原始边界记录（当前 UI 的 Phase badge、Program Monitor stale 标识与工具栏已由 1.3.2 更新）。

本阶段严格只做 **1.3.1 骨架 + 数据一致性 + 只读 Python 接线**；没有选择/拖动/裁切/撤销重做，也没有把编辑写回项目。

![MediaStudio Phase 1.3.1 read-only timeline](evidence/phase13_timeline.png)

- 真实窗口截图：[phase13_timeline.png](evidence/phase13_timeline.png)（初始 fit，playhead 75，全 5 轨可见）
- 缩放/滚动截图：[phase13_timeline_zoomed.png](evidence/phase13_timeline_zoomed.png)（3 次 Zoom in 后 End 到序列末尾；playhead 在可视范围外显示 `← f120` 标记）
- 验收报告：[phase13_report.json](evidence/phase13_report.json)，包含 DOM 读数、Canvas 像素、缩放/滚动数值、截图 SHA-256、版本。
- 规范演示项目：[phase12_demo.project.json](../samples/phase12/phase12_demo.project.json)（相对路径，可重定位）。

## 1. 真正启动的桌面链路

```text
Project JSON (canonical, Python source of truth)
        │
        ├─ TimelineHost(QObject) ─ getSnapshot() / getPreview() / set_playhead_frame() read-only navigation
        │       ├─ build_timeline_snapshot(): wrapper + canonical project.to_dict() verbatim
        │       └─ MltProjectCompiler → MltProjectSession.render(playhead) → PNG data URL
        │
PySide6 TimelineWindow (QMainWindow)
  ├─ QWebEngineView → localhost static server → frontend/dist (Vite production bundle)
  ├─ QWebChannel.registerObject("mediastudio", host) → page.setWebChannel(...)
  └─ vendored official qwebchannel.js client in public/
        │
React 19.3.1 + TypeScript 7.1.2 UI
  ├─ bridge.ts: getSnapshot/getPreview callbacks + snapshotChanged/previewChanged signals
  ├─ model.ts: runtime validation + presentation adapter (does not mutate)
  ├─ timelineMath.ts: frame↔pixel projection, zoom, scroll, ticks, timecode, row geometry
  ├─ TimelinePanel.tsx: Canvas host + Fit/zoom buttons + wheel/keyboard + range controls
  ├─ drawTimeline.ts: Canvas 2D ruler/lanes/clip cards/Playhead (high-DPI)
  └─ App.tsx/styles.css: product shell, Program Monitor, sequence overview, connection status
```

启动（前端已构建并在仓库中，直接可跑）：

```powershell
.\scripts\run_timeline.cmd --playhead 75
# 或： .\.venv\Scripts\python.exe -m mediastudio.timeline_app --playhead 75
# 指定项目： --project path\to\project.json [--sequence sequence_id] [--no-preview]
```

前端开发/重建（本机已执行并入库 `frontend/dist` 与 lockfile）：

```powershell
cd frontend
npm ci          # 或 npm install
npm test        # vitest: 10 passed
npm run build   # tsc --noEmit && vite build → dist/
```

Python 依赖锁定为 `PySide6-Essentials==6.12.1`, `PySide6-Addons==6.12.1`, `PySide6-WebEngine==6.12.1.140`。`qtwebchannel.js` 来自官方 Qt WebChannel v6.8.0 示例客户端，保留原始版权/SPDX 头，随 `frontend/public` 构建到 dist，不依赖运行时外网。

> **本机 WebEngine flag 说明**：这个自动化桌面在 Chromium sandbox 开启时 renderer 在首次绘制前退出；`timeline_app` 用 `QTWEBENGINE_CHROMIUM_FLAGS` 的 `setdefault` 设为 `--no-sandbox`（外部显式设置可覆盖）。页面仅服务仓库自带 localhost 静态资源，不是远程浏览界面。若目标部署环境的 Chromium sandbox 正常，可显式移除该 flag 做安全加固后再验收。

## 2. WebChannel 数据契约（版本化）

`TimelineHost.getSnapshot()` 返回 JSON **字符串**（QWebChannel `str`）：

```json
{
  "schema": "mediastudio.timeline-ui",
  "schema_version": 1,
  "mode": "read-only-preview",
  "revision": 1,
  "project": { "...": "canonical Project.to_dict()，原样嵌入，不改字段" },
  "sequence_id": "seq_phase12_demo",
  "playhead_frame": 75
}
```

- `project` 是 Phase 1.1 规范 JSON 的完整副本，**不插入 UI 专用字段**；`revision/playhead_frame/sequence_id` 是 wrapper 的瞬时 UI 状态，不是项目文件。
- Python `build_timeline_snapshot(project, playhead_frame, sequence_id, revision)` 纯标准库，先 `project.validate()`；playhead 必须为 `0..duration_frames` 的整数（允许 exclusive end 边界）；revision 非负整数。非法值抛 `TimelineSnapshotError`。未知 sequence/无 sequence/多 sequence 且无 active 都明确报错。
- `getPreview()` 返回 `{"frame": int|null, "data_url": "data:image/png;base64,…", "width": 640, "height": 360}`；PNG 是 `MltProjectCompiler` 根据同一规范 Project 实际渲染的 canonical 预览帧，不是占位图。若 MLT 不可用则 `frame:null`，时间轴仍可读，错误写入 `host.preview_error`。
- Python `host.set_playhead_frame(frame)` 是这阶段唯一 live 更新：`build_timeline_snapshot` 新 revision，发 `snapshotChanged(str)`，重渲染预览并发 `previewChanged(str)`；不改任何 clip/track/project。非法帧被忽略。它是为只读导航/下一阶段 transport 接线准备的接口，**不是编辑 API**。
- WebChannel 只暴露 getters + 上述只读导航 slot；没有 update/move/trim/commit 方法。`model.ts` 对 wrapper/schema/version/字段做运行时校验再转为只读 TS 类型。

## 3. 从规范模型到时间轴的呈现规则

React 不自己重新定义时间语义：所有几何由 canonical 整数字段直接算出。

- `timelineEnd = timeline_start + (source_out - source_in)`，v1 CFR 1× 同帧率；source 轴只用于 `SRC in–out` 显示，不会拿来当播放头/位置。
- `totalFrames = max(clip.timelineEnd)`（240）；`displayFrame` 是整数；FPS 保留 `30/1` 有理数。`formatFrameTimecode` 是显示用的非 drop nominal-fps 投影：`75 → 00:00:02:15`，`120 → 00:00:04:00`，`239 → 00:00:07:29`，总长 `240 → 00:00:08:00`；不写回任何时间数据。
- **呈现顺序**：canonical `sequence.tracks` 存储顺序保持 `[V1,V2,V3,A1,A2]`；为了让上层视频在上方，UI 仅对 video tracks 逆序显示为 `V3,V2,V1`，再列 audio `A1,A2`。`sourceIndex` 保留规范索引，`layerIndex` 为 1-based 底层到上层，header 显示 `BASE LAYER / LAYER 2 / LAYER 3`。测试锁定此映射且不修改原数组。
- Clip 显示标题 = `clip.name || asset.name`；副行包含 asset 名称与 `timeline f30–150`；右上 `SRC 0–120 · 120f` 明确 native 帧坐标。颜色按 asset 索引从固定高对比 palette 取，不按时间/缩放变化。
- Clip 矩形唯一来源：`x = HEADER_WIDTH + (frame - scrollFrame) * pxPerFrame`、`width = durationFrames * pxPerFrame`；相邻边界共享同一数学位置，无半帧偏移。Clip 只在 body 区域裁剪，不画到 header 下。
- Ruler：根据 px/frame 从秒级候选选可读 major（fit 时 30 帧 = 1 s）与 minor（major/5 = 6 帧）；只画可见范围，标签在右缘会截断时省略，不画虚假半格。刻度位置与 frame 乘法一致。
- Playhead：橙色 1.5px 竖线 + caret + `f N` 标签；覆盖在 Clip 上做轻微光晕。滚出可视范围显示 `← fN` / `→ fN` 边缘标记，不静默消失。
- 背景：多轨 lane backplate、header kind tile `V/A`、clip 数量、`enabled` 指示、`locked` 状态（Phase 1.3.1 只展示，无锁操作）；空 lane/被禁轨仍按数据画；空序列（total 0）会显示无 clips 占位。

## 4. 第一阶段真正可交互的部分（仅视口）

这些操作只改 React 的 `TimelineView {pxPerFrame, scrollFrame, scrollY}`，不触碰 canonical Project：

| 交互 | 实现/验收 |
|---|---|
| Fit | 初始/`FIT`/`0`：`pxPerFrame=(viewportWidth-232-24)/totalFrames`，scrollFrame=0；把 240 帧和全部 5 行放进窗口（实际 viewport 1394×377，5 行内容 366px，初始 4.7417 px/frame） |
| Zoom in/out | 工具栏 +/− 按钮以视口中心为锚点，每次 ×1.35；`zoomAt` 保证鼠标/中心指向的 frame 位置不漂移，clamp `[0.12,40]` px/frame |
| Zoom slider | 线性 px/frame 范围控件，同样以中心锚点缩放 |
| Ctrl/⌘ + wheel | 原生 `passive:false` wheel listener 以指针位置为锚点缩放（不滚动宿主页面）；验收实际从 11.67 → 14.61 px/f |
| 横向滚动 | 滚轮（无纵向溢出时）/Shift+wheel，或底部 range；`scrollFrame` clamp 到 `[0, total - usable/px]`；`Home`/`End` 跳到首/尾；验收 3 次 zoom 后 End 到 `142.454 ≈ max` |
| 纵向轨道滚动 | 轨道总高超过 viewport 时普通 wheel 滚 `scrollY`，clamp；Fit 时保留/夹紧 scrollY |
| 键盘 | stage 聚焦时 `+`/`-` 缩放、`0` Fit、`Home`/`End` 横向边界；仅视口快捷键 |
| Fit 恢复 | 验收 Fit 后 px/frame 回到 4.7417、scrollFrame=0、fit 状态高亮 |

**不是本阶段的交互**：点击选中 Clip、高亮选择、拖动、左右裁切、移动播放头（鼠标时间轴）、撤销/重做、命令层、项目写回。虽然 Python host 有 `set_playhead_frame` 用于验收/未来 transport，当前 React 界面没有时间轴点击/拖动调用，也没有暴露任何编辑命令；所有编辑入口留给 1.3.2/1.3.3。

## 5. 真实 QWebEngine 验收（20/20）

`scripts/verify_phase13.py` 启动真的 `TimelineWindow`（1440×900 logical，1800×1055 物理截图，DPR 1.25），不 mock WebChannel/Canvas：

1. 等待真实页面 `data-ui-ready=true`、`connection=connected`；读 DOM：5 tracks=3V+2A、5 clips、240 frames、project/sequence IDs、rev1、playhead75、readout `00:00:02:15`。
2. `<img>` 真预览 `<img src="data:image/png…">`：`naturalWidth/Height=640×360`、complete、alt frame75；Python QImage 像素测试另外验证 frame75 是绿色 V3、frame120 是蓝色 V2。
3. Canvas backing store `[1743,471]` = CSS `1394×377` × DPR1.25；用 Canvas `getImageData` 采样 frame100 的 V3/V2/V1 中心像素确认三层分别绘制，V3 在 `[60,120)` 之前 lane 是背景不是 clip。
4. Python `window.set_playhead_frame(120)` → 实时收到 `snapshotChanged`/`previewChanged`：DOM playhead120、rev2、readout `00:00:04:00`、preview alt frame120、PNG data URL 改变；Python host 预览帧/像素与 UI 对齐。再设回75恢复。
5. 点真实 Zoom in 按钮 3 次：4.7417→11.6663（×2.46≈1.35^3）、fit 状态取消。End 键滚到 max；Home 回0；Ctrl+wheel 增到14.61 px/f；FIT 回到 fit/0。全部只改视图 DOM dataset，canonical snapshots/track 数据不变。
6. 保存整个真实窗口截图（含 native Chromium 文字与 Canvas）与 zoom/scroll 截图；报告记录 sha256、版本、数值。

## 6. 测试与回归

- 前端 **Vitest 10 passed**：规范 fixture parse、presentation 顺序/source-timeline 字段、非法 wrapper/preview 拒绝、fit/zoom anchor/clamp、横向滚动、刻度选择/时间码、Clip 矩形与 5 行布局、纵向滚动。
- Python 新增 **8 项**：snapshot verbatim project/transient playhead/整数 frame、非法 playhead（5 参数）、sequence 选择/错误、真实 `TimelineHost` PNG/QImage 预览与 live signal。全量 pytest：**73 passed in 40.32s**（65 旧 + 8 新）。
- 旧 Phase 0 7/7 原生验收、Phase 1.2 37/37 多轨/音频验收、MLT 7.42.0 门禁保持；本阶段未改 MLT/编译器或 legacy 窗口。
- 构建产物 `frontend/dist` 入库（index + hashed JS/CSS + vendored qwebchannel.js）；`frontend/node_modules` 不入库；lockfile 版本锁定。UI 截图与报告在 [evidence/phase13_report.json](evidence/phase13_report.json)。

## 7. 边界与下一步

已做到的"真实产品界面"：可运行的桌面窗口、产品外壳、真实规范项目数据、真实 MLT 预览、Canvas 高 DPI 时间轴、数据驱动刻度/Clip/播放头、可交互缩放滚动。

仍没有：React 编辑交互 1.3.2、Python 编辑命令层/undo 1.3.3、实时播放 transport（Play/Pause 按钮与播放头随 MLT 引擎持续推进）、拖拽/裁切、项目保存/写回、实时音频。旧 Phase 0 PySide6 PIP 窗口仍在；新 TimelineWindow 只读，二者不混用引擎。`timeline_app` 的 WebEngine sandbox flag 是当前自动化桌面特例，需在正式分发前按部署环境安全复核。

下一阶段 1.3.2 应在现有 `model.ts/timelineMath.ts` 契约上先做命令层与纯 reducer 测试（选择、拖动、左右裁切、播放头、撤销重做），再由 Python 校验/应用；不要从 Canvas 直接改 React state 或 MLT。
