# MediaStudio Phase 0 架构说明

## 1. 阶段目标与边界

Phase 0 是媒体引擎可行性验证，不是剪辑产品架构定稿。要回答的问题按优先级是：

1. 官方 Windows 运行时是否能在本机加载 MLT、插件是否真的可用；
2. 官方 SWIG 接口能否在本机生成可导入、可调用的 `mlt7`；
3. 同一棵 MLT Tractor 是否能稳定输出两路合成帧、支持多次 Seek、并由 Qt 窗口实时呈现与导出。

因此代码只实现一条竖直闭环：**PySide6 窗口 → 引擎接口 → MLT 适配器/工作线程 → MLT 图 → RGBA 帧/MP4 → 窗口**。没有时间线编辑器、项目文件 UI、效果库、插件系统或 React 时间轴。

## 2. 分层与依赖方向

```text
┌─────────────────────────────────────────────────────────────────────┐
│ ui/  (PySide6，可见窗口、只显示与发意图)                              │
│  MainWindow ── EngineBridge(QObject signals) ── PreviewWidget       │
└───────────────┬────────────────────────────────────▲────────────────┘
                │ MediaEngine 方法(立即返回)          │ EngineListener 回调
                │  start/play/pause/stop/seek/         │ → Qt queued signals
                │  update_overlay/export_video/close   │ → 主线程建 QImage
┌───────────────▼────────────────────────────────────┴────────────────┐
│ core/  (纯 Python；不 import PySide6，也不 import mlt7)              │
│  media_engine.py: MediaEngine ABC, EngineListener, FramePacket,     │
│                   MediaInfo, CompositionInfo, ExportResult, State     │
│  project.py: ProjectModel, OverlaySettings, JSON 往返               │
└───────────────▲─────────────────────────────────────────────────────┘
                │ 实现接口 / 只使用值对象
┌───────────────┴─────────────────────────────────────────────────────┐
│ engines/mlt/adapter.py                                               │
│  MltMediaEngine ─ 单一 worker thread + queue + 墙钟节拍              │
│      └─ MltCompositionSession ─ Profile/Producer/Playlist/Tractor/   │
│                                  affine Transition/Consumer          │
│ engines/mlt/runtime.py ─ DLL search / MLT_DATA / import mlt7 /       │
│                           Factory.init / 运行时报告                  │
└──────────────────────────────┬──────────────────────────────────────┘
                               │ SWIG generated mlt7.py + _mlt7.pyd
┌──────────────────────────────▼──────────────────────────────────────┐
│ .runtime/Shotcut/ + .runtime/mlt-modules/（均不入库）                 │
│  MSVC _mlt7.pyd ──C ABI──▶ libmlt-7.dll (7.43.0)                    │
│                            ├─ libmltcore.dll                         │
│                            ├─ libmltavformat.dll ─ Shotcut FFmpeg DLL │
│                            └─ libmltplus.dll ─ affine CPU transition │
│  .runtime/Shotcut/ share/mlt (profiles/presets/元数据) + melt.exe    │
└─────────────────────────────────────────────────────────────────────┘
```

依赖方向单向：`ui → core ← engines.mlt`。只有 `engines/mlt/runtime.py` 导入 `mlt7`；`MainWindow`、`PreviewWidget` 和 `core` 没有任何 MLT 对象变量或方法调用。

## 3. 项目模型（不是 MLT XML）

`core/project.py` 定义：

- `ProjectModel(primary, overlay, title, width=1280, height=720, fps_num=30, fps_den=1, overlay_settings=..., schema_version=1)`；
- `OverlaySettings(x=0.63, y=0.10, width=0.32, height=0.32, opacity=0.86)`，坐标/尺寸为画布归一化比例，`normalized()` 将尺寸限制在 `[0.02,1]`、位置夹到不越界、透明度夹到 `[0,1]`；
- `save/load` 用 JSON 往返；测试断言文档是 JSON 且不含 `<mlt>`, `<tractor>`。

MLT 的 Tractor/Playlist/Transition 仅由 `MltCompositionSession` 在 worker 线程内根据模型构建，是**运行时派生表示**。后续即使换引擎或增加时间线模型，应用项目数据的真源也不在 MLT XML。

## 4. MLT 图与画中画

`MltCompositionSession` 在创建它的那一个 worker 线程里拥有所有原生对象，创建顺序：

1. `Profile`：宽度、高度、帧率、逐行、方形像素、显示宽高比（约分后）由项目模型给出。
2. `Producer(profile, path)`：MLT 自动选 `avformat` 加载本地 MP4；检查 `is_valid()` 与 `get_length()>0`；调用 `probe()` 后从 `meta.media.*`/`width`/`height`/`get_fps()` 读取真实元数据为 `MediaInfo`。
3. V1 放入 `Playlist` 并 `Tractor.set_track(playlist1, 0)`。
4. 若有 V2（`overlay is not None`）：V2 同样放进第二个 Playlist 并以 **track 1** 加入同一个 Tractor；`refresh()` 后 `total_frames = tractor.get_playtime()`（本次两路均 240 帧）。
5. 两轨时才创建 `Transition(profile, "affine")`，设置：
   - `rect = "x%/y%:w%xh%:opacity%"`，例如默认 `"63.0000%/10.0000%:32.0000%x32.0000%:86.0000%"`；
   - `distort=1`（允许分别调整宽、高），`fill=1`，`always_active=1`，`threads=2`；
   - `tractor.plant_transition(transition, 0, 1)` 接在 A=track0、B=track1。

**为什么用 `affine` 而不是 `qtblend`**：Shotcut ZIP 自带 Qt 6.12.0 的 MLT `qt6` 模块，而 GUI 由 PySide6-Essentials 6.12.1 提供 Qt；把 `libmltqt6.dll` 载入同一进程会引入两套 Qt DLL 的混用风险。`affine` 位于纯 C/C++ 的 `plus` 模块，CPU 完成画中画/透明度，完全满足 Phase 0 的合成、Seek、导出验收。GPU 模块（qt6、movit、openfx、placebo 等）没有加载，也未宣称通过。Slim module 目录只复制 `libmltcore.dll`、`libmltavformat.dll`、`libmltplus.dll`。

本次关键属性含义均由运行时元数据/源码核对：`affine` 的 `rect` 支持 `X/Y:WxH[:opacity]` 且允许全百分比；`mlt_rect` 的第 5 个分量是 opacity，百分比会被除以 100。透明度滑块的像素实测（100/86/40/0% → 与 V1-only 的平均差 108.64/93.01/43.08/0.02）也独立确认了它生效。

## 5. 预览帧路径与线程模型

### 5.1 单个 worker 拥有 MLT

- `MainWindow.__init__` 不碰 MLT。它调用 `engine.set_listener(bridge)` 后 `engine.start(project)`；`MltMediaEngine._submit` 只在首次提交时创建 `threading.Thread(name="MediaStudio-MLT", daemon=True)`。
- UI 的方法（play/pause/stop/seek/update_overlay/export_video/start）只把命令入 `queue.Queue`，立即返回；任何 `mlt7` 调用都在 worker 的 `_run`。
- 所有引擎监听回调从 worker 触发 `EngineBridge` 的 Qt `Signal`；Qt 自动排队到主线程。`PreviewWidget`/`MainWindow._on_frame` 在主线程才构造 `QImage`。
- SWIG 用 `-threads` 重新生成：生成的包装对原生调用使用 `SWIG_PYTHON_THREAD_BEGIN_ALLOW/END_ALLOW`，所以 `Consumer.run()` 等长调用释放 GIL。实测约 4.4 s 导出期间，Python/Qt 事件循环被调度 520 个切片，最大单个 `processEvents` 8.09 ms，50 ms QTimer 持续触发 70 次（最大间隔 68.35 ms）。

### 5.2 墙钟驱动，慢时丢陈旧帧而不是拖慢时钟

worker 的 `PlaybackState` 只有 `STOPPED / PAUSED / PLAYING`（导出是 `MltMediaEngine` 内部字段 + UI `exporting` 布尔，不是额外媒体状态）。

- `load`：关旧 session（如果切换了素材）→ 建新 session → 发 `CompositionInfo` → 渲染第 0 帧 → 发 `PAUSED(0)`。
- `play`：到末尾则先回 0；`due=now`、发 `PLAYING`。主循环在 `now >= due` 时调用 `session.render(position)`，发 `FramePacket`，然后 `position += 1`、`due += 1/fps`。若某个渲染让 `due` 落后超过一帧，按 `skip = int((now-due)/period)` 跳过陈旧帧，保持墙钟节拍。
- `pause`：停止推进并把当前待显示位置渲染/发送一次 → `PAUSED(position)`，所以 UI 时间与预览一致；暂停后 250 ms 内帧计数不变。
- `stop`：位置归 0、渲染并发送第 0 帧 → `STOPPED(0)`。
- `seek(target)`：夹到 `[0,total-1]` → 渲染该帧 → 若正在播放则把下一截止时间设为 `now+period` 继续播放；若 STOPPED 则转 PAUSED。拖动时间线时 UI 在滑块释放前按 28 ms 去抖发有界数量的 seek，而不是每个像素都排队。
- `update_overlay`：在 worker 内对已存在 transition 调 `set("rect", 新字符串)`；暂停/停止时立即重渲当前帧，播放时下一帧生效。UI 归一化并动态限制 X/Y 上限（`100-width`/`100-height`），宽或高改变时位置自动夹在画布内。
- `export`：见第 7 节。worker 在导出完成前不处理其他命令；UI 禁用控件，worker 完成后恢复当前预览帧并发送 `ExportResult`。

### 5.3 帧的数据形态

`MltCompositionSession.render(position, width, height)`：

1. `tractor.seek(pos)` → `tractor.get_frame()`；
2. `frame.get_image(mlt.mlt_image_rgba, w, h)`（SWIG typemap 返回 `bytearray`，大小必须正好 `w*h*4`）；
3. `bytes(image)` 复制脱离 MLT frame 生命周期，发 `FramePacket(rgba, w, h, position, total_frames, fps_num, fps_den)`。

预览默认目标为项目宽度上限 960（保持宽高比，减去奇数到偶数）：1280×720 → **960×540 RGBA**。导出直接让 MLT avformat 在项目规格输出 1280×720。`PreviewWidget` 仅按控件大小等比 letterbox 绘制 `QImage.Format_RGBA8888`；窗口缩放测试验证预览控件变大而帧数据保持完整。帧复制和 UI 绘制是纯呈现工作，不涉及解码/编码/合成。

## 6. 错误处理、切换与资源生命周期

- 模型校验：不存在/非文件、非法画布/帧率抛 `ValueError`。
- MLT 加载失败：`Producer.is_valid()==False` 或 `length<=0` 抛 `MediaLoadError("MLT 无法加载 主视频 V1: ...")`；worker 捕获后发 `on_engine_error` 与 `STOPPED`，**线程不退出**，可继续 `start(valid_project)` 恢复。测试覆盖损坏的 `.mp4` 后加载正常项目。
- UI：错误进入独立红/黄状态 Pill、消息行与占位图，播放/停止/导出禁用；没有未捕获异常/弹窗依赖。
- `start(new_project)`（视频切换）：先在 worker 关闭旧 `MltCompositionSession` 再建新的；旧图释放后才发新 `CompositionInfo` 与第 0 帧。测试在旧片播放中切到另一条单轨视频并继续关闭，无错。
- `MltCompositionSession.close()`：按 Transition → Tractor → Playlists → Producers → Profile 顺序丢引用（Python refcount 立即调用 SWIG 析构/C close）并 `gc.collect()`；`closed=True` 后拒绝 render/export。
- `MltMediaEngine.close()`：加生命周期锁、标记关闭、投 `shutdown`、join worker（上限 20 s；正常应即时）；关闭后 `worker_alive=False`。测试连续三轮创建→加载→播放态就绪→关闭均释放线程；`MainWindow.closeEvent` 释放引擎并把引用清空。

## 7. 导出管线

`MltCompositionSession.export(output_path)` 只在 worker 中同步执行：

1. 只接受 `.mp4` 后缀；确保父目录存在；目标用同目录临时名 `.<stem>.<pid>.partial.mp4`，原子 `os.replace` 发布，失败清理临时文件，不把旧的同名文件误当成功。
2. `Consumer(profile, "avformat")`，逐项设 `target=partial`、`format=mp4`、`vcodec=libx264`、`preset=veryfast`、`crf=20`、`pix_fmt=yuv420p`、`an=1`（显式无音轨）、`real_time=-1`、`movflags=+faststart`。
3. **先 `tractor.seek(0)` 再 `consumer.connect(tractor)` / `consumer.run()`**。这是实测发现的关键点：consumer 从 tractor 当前播放位置开始；不归零时在 frame200 之后导出会只剩 150 帧（5 s）。修正后无论之前 Seek 到哪里，输出均为完整 240 帧/8 s。
4. 检查返回码 0、临时文件存在且非空 → 原子替换目标；worker 然后 `render(position)` 恢复暂停帧并发 `ExportResult(ok, elapsed, return_code, size_bytes)`。

验收导出 `exports/mediastudio_phase0_demo.mp4`：H.264 / yuv420p / 1280×720 / 30 fps / 240 帧 / 8.000 s / 999,984 bytes，SHA-256 `f81c2f90b3828b4f498bb4f871f3e360c7c7c51a81185e08d1f811c52b8dc7a1`。独立 ffmpeg 解码 2.000 s 帧保存于 `docs/evidence/export_frame_at_2s.png`，眼见 V1、V2 同一时间码，且测试用像素对照确认 PIP 区确有 V2、区外为 V1。

## 8. Qt 集成方式与风格

- `app.py` 是唯一组合根：解析 `--primary/--overlay/--single` → 建 `ProjectModel` → 创建/复用 `QApplication` → 设微软雅黑 UI 字体 → `MltMediaEngine()` + `MainWindow(project, engine)` → `exec()`。`scripts/run_app.cmd` 是等价的轻量启动包装（不依赖 PowerShell 执行策略）。
- 主窗口：深色工作台；顶部品牌和状态 Pill；左侧大预览 + 底部播放控制卡；右侧参数卡（V2 位置/宽/高/不透明度 5 个水平 QSlider，实时数值标签，运行时/版本/源元数据）。状态色：播放中绿、暂停黄、停止灰蓝、导出蓝、错误红。单轨模式标题/说明/参数区变成只读 “单视频 · V1”，滑块禁用并显示 —。
- `PreviewWidget` 是无 MLT 依赖的 QWidget：`paintEvent` 中圆角裁剪、深色渐变占位、SmoothPixmapTransform 等比居中；`set_frame` 把 RGBA 字节转为带深拷贝的 QImage；`current_image` 供测试。
- 时间线是带 `QSignalBlocker` 的 QSlider（范围 0..total_frames-1）；拖动时进入 `_slider_down`，若原在播放先 pause，值变化只更新时间文案并发去抖 seek，释放后对最终值 seek 并按需恢复播放。
- 导出按钮先开 `QFileDialog` 选 `.mp4`；实际测试调用按钮背后的 `start_export(path)`，与用户选择后的路径完全同一路径。无音轨/无进度百分比仅文案+禁用状态，符合 Phase 0 最小目标。

## 9. 后续演进锚点（不在 Phase 0 实现）

- 生产化首先解决**版本锁**：用同一 MLT 版本的绑定与 libmlt，或上游官方 Windows Python wheels；再考虑替换当前的 7.42/7.43 混配。
- `MediaEngine` 已是 UI/业务与 MLT 的契约边界；未来换/扩展引擎不应改 UI 对 mlt7 的可见性。
- 当前预览是主线程 `QImage` 绘制，实测 960×540 足够顺；若加高分辨率/多轨/效果，需再评估帧跨线程复制成本或引入原生呈现面，但不得绕过适配层。
- 时间线编辑、音频、GPU、打包、更多格式与上游 CI 均等 Phase 0 结论被接受后再排期；本仓库没有提前铺开这些模块。
