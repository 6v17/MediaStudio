# MediaStudio — Phase 0：MLT Windows 技术验证

> 这一阶段不开发完整剪辑软件。目标只有一个：**证明 MLT 7.x 能在 Windows + Python + PySide6 里可靠地让两路视频在同一个窗口里动起来，并能同步 Seek、实时合成画中画、导出合成视频。**

![MediaStudio Phase 0 两路视频实时叠加](docs/evidence/ui_playing.png)

上图是 **原生 Windows Qt 平台**上真实窗口的截图：V1（1280×720 深色螺旋渐变）与 V2（640×360 明亮圆形渐变）在同一帧 `00:00:00.600` 同步播放，V2 以 86% 不透明度叠加在右上角，时间显示、进度条和右侧画中画参数面板均由 MediaStudio 的 PySide6 窗口提供。

## Phase 0 验收结果：7 / 7

完整原始数据见 [phase0_report.json](docs/evidence/phase0_report.json)，本轮检测时间 `2026-12-21T16:37:37+08:00`，Qt 平台 `windows`。

| # | 验收门槛 | 结果 | 实测证据 |
|---|---|---|---|
| 1 | Windows 成功加载 MLT | ✅ | `melt.exe -version` 返回 `melt.exe 7.43.0`；`Factory.init` 成功，注册 `avformat` producer/consumer、`affine` transition、`brightness` filter，无缺失依赖 |
| 2 | Python 成功调用 `mlt7` | ✅ | 本地 MSVC 构建的 `_mlt7.pyd` 成功 import；通过 mlt7 读到真实 H.264 视频元数据：1280×720、30 fps、240 帧、8000 ms |
| 3 | 单视频预览正常 | ✅ | `overlay=None` 时单轨渲染 960×540 RGBA，全部 alpha=255，帧间 RGB 平均绝对差 15.05，画面确实在动 |
| 4 | 双视频同步播放 | ✅ | 原生窗口按墙钟推进：0.622 s 内观察到 19 个连续位置（预览约 29.0 fps）；同时间点 V1 区域变化量 7.18、V2 区域变化量 69.16；两路烧录时间码一致 |
| 5 | 画中画实时合成 | ✅ | 默认矩形内相对 V1-only 的平均差 93.01，矩形外仅 0.0104；不透明度 100/86/40/0% 对应差值 108.64/93.01/43.08/0.02；窗口内五个滑块均实时触发新帧 |
| 6 | 反复 Seek 稳定 | ✅ | 162 次确定性与随机 Seek 全部返回合法帧，含越界/重复/前后跳转；平均约 58.5 ms/次（960×540）；同一帧重复渲染 RGB 字节一致；无崩溃 |
| 7 | 合成视频导出成功 | ✅ | 经真实 GUI 的异步导出路径生成 [mediastudio_phase0_demo.mp4](exports/mediastudio_phase0_demo.mp4)：H.264 / 1280×720 / 30 fps / yuv420p / **240 帧 / 8.000 s** / 999,984 字节；导出期间 Qt 事件循环持续响应 |

自动化测试共 **21 项**（包含像素级合成断言、线程模型、滑块、窗口缩放、异常文件、重复创建/关闭引擎、导出容器探测等）。可复现证据：

- [验收报告 JSON](docs/evidence/phase0_report.json) · [环境检查 JSON](docs/evidence/phase0_environment.json)
- [播放中的原生窗口截图](docs/evidence/ui_playing.png) · [移动/缩放/降至 55% 不透明度后的截图](docs/evidence/ui_overlay_adjusted.png) · [导出完成截图](docs/evidence/ui_export_complete.png)
- [导出视频在 2.000 s 的实际解码帧](docs/evidence/export_frame_at_2s.png)：V1 与 V2 的画面和烧录时间码均为 `00:00:02.000`
- [合成器输出原始预览帧](docs/evidence/preview_composited_960x540.png) · [同帧 V1-only 对照](docs/evidence/preview_v1_only_960x540.png)

## 30 秒上手（当前工作区已就绪）

在项目根目录用 PowerShell：

```powershell
# 1) 环境门禁：检查 DLL / mlt7 / Factory / 必需插件
.\.venv\Scripts\python.exe scripts\check_mlt.py

# 2) 打开 PySide6 窗口：V1 底层 + V2 画中画
.\scripts\run_app.cmd

# 只预览单路 V1
.\scripts\run_app.cmd --single

# 3) 全量自动化测试
.\scripts\run_tests.cmd

# 4) 重新生成原生窗口截图、证据报告与演示导出（约 15 s）
.\.venv\Scripts\python.exe scripts\verify_phase0.py --native
```

窗口操作：**▶ 播放 / Ⅱ 暂停 / ■ 停止 / 拖时间线同步 Seek / 右侧五个滑块实时改 X、Y、宽、高、不透明度 / 导出合成 MP4…**。默认素材是仓库里的两段 8 秒合成测试片，均带毫秒级烧录时间码，方便肉眼核对音画以外的同步关系（本阶段导出不含音轨，见限制）。

从全新机器开始需要哪些工具、如何构建本地 `mlt7`，全部步骤和本次实测环境见 [docs/environment.md](docs/environment.md)。

## 第一道门槛的真实结论

**可行，但不是 `pip install mlt7` 那种开箱即用。** 本次核查结果：

1. MLT 官方 `v7.42.0` Release 只有源码资产 `mlt-7.42.0.tar.gz`，没有 Windows 二进制或 Python wheel。
2. PyPI 上没有官方 `mlt7` 发行包（`/pypi/mlt7/json` 返回 404）；官方文档说明 `mlt7` 是 SWIG 包装 MLT C++ API 生成的 Python 模块。
3. 官方 Shotcut `v26.11.15` 的 Windows ZIP 带有可工作的 MLT 运行时：`melt.exe 7.43.0`、`libmlt-7.dll`、GCC 导出的 `libmlt++-7.dll`、26 个模块和 `share/mlt` 数据；但**不含** C++ 头文件、import library、SWIG 包装或 `.pyd`。
4. 因此本项目在 `.runtime/`（不入库）准备本地环境：从 Shotcut 官方包取运行时；用 MLT 官方 `7.42.0` 源码 + SWIG 4.5.1 + MSVC 构建 `_mlt7.pyd`，**仅通过 C ABI 调用 Shotcut 的 `libmlt-7.dll`**。构建完全脚本化：[scripts/build_mlt7.py](scripts/build_mlt7.py)。

> ⚠️ **重要版本事实**：本机验证的 `mlt7` 绑定头文件/MLT++ 源码版本是 `7.42.0`，而 Shotcut 26.11.15 提供的 `libmlt` 运行时 API 自报 `7.43.0`。这是刻意的可行性验证路径，不是 MLT 官方支持的发行组合；生产阶段应锁定同一版本的运行时与绑定，或评估官方后续提供的 Windows Python 发行物。详见 [已知限制](docs/environment.md#已知限制与边界)。

## 项目结构

```text
MediaStudio/
├── src/mediastudio/
│   ├── app.py / __main__.py         # CLI + QApplication 组合根
│   ├── core/
│   │   ├── project.py               # ProjectModel / OverlaySettings，JSON 序列化
│   │   └── media_engine.py          # 引擎接口、帧/状态/导出结果值对象（不依赖 Qt/MLT）
│   ├── engines/mlt/
│   │   ├── runtime.py               # DLL 搜索路径、MLT_DATA、导入 mlt7、服务探测
│   │   └── adapter.py               # MltCompositionSession + 工作线程 MltMediaEngine
│   └── ui/
│       ├── main_window.py           # 播放控制、进度、时间、PIP 滑块、导出、错误态
│       └── preview_widget.py        # 只负责等比缩放/绘制 RGBA 帧
├── tests/                           # 21 项 pytest：模型、运行时、像素、线程、GUI
├── scripts/
│   ├── build_mlt7.py                # SHA-256 校验的本地绑定构建脚本
│   ├── check_mlt.py                 # 第一道环境门禁
│   ├── make_fixtures.py             # FFmpeg 生成两段带时间码的确定性测试素材
│   ├── verify_phase0.py             # 7 项验收的实测报告/截图/导出
│   └── run_app.cmd / run_tests.cmd
├── samples/                         # 两段很小的 H.264 合成测试素材
├── docs/
│   ├── architecture.md              # 分层、线程、MLT 图、导出、生命周期
│   ├── environment.md               # 实际环境、调查证据、从零复现、已知限制
│   └── evidence/                    # 验收 JSON、UI 截图、导出帧
├── exports/mediastudio_phase0_demo.mp4   # 本次 7/7 验收的合成导出
├── pyproject.toml
└── .gitignore                       # .venv / .cache / .runtime / 临时导出均不入库
```

**没有提交到 Git 的东西**：`.runtime/`（约 200+ MB 的官方运行时与本地构建 `.pyd`）、`.cache/`（源码/工具链/构建中间物）、`.venv/`。它们是本机可复现产物，由上面的脚本生成。仓库只保留小体积测试素材、证据与当前演示导出。

## 工程约束对照

| 约束 | 落实方式 |
|---|---|
| 适配层与业务逻辑分离 | `core` 只有 dataclass/接口；只有 `engines/mlt/adapter.py` 和 `runtime.py` 导入/接触 `mlt7` |
| UI 不直接操作底层 MLT 对象 | `MainWindow`/`PreviewWidget` 只调用 `MediaEngine` 方法并接收 `FramePacket` / `CompositionInfo` / `ExportResult` 值对象 |
| UI 主线程不执行阻塞式媒体处理 | MLT 对象创建、渲染、Seek、切换、导出全部在命名后台线程 `MediaStudio-MLT`；SWIG 以 `-threads` 构建，`consumer.run()` 释放 GIL。导出期间实测 Qt 事件循环持续获得 520 次调度 |
| 不提前设计复杂插件系统 | 无插件机制；只有一条明确选择：CPU `affine` 合成，避开 PySide6 与 Shotcut 的第二个 Qt 运行时混用 |
| 不修改 VideoSeek | 完全独立的新仓库，没有读写 VideoSeek 的文件或进程 |
| 不把 MLT XML 当唯一项目模型 | `ProjectModel` + `OverlaySettings` 是可 JSON 往返的 Python 数据模型；MLT 图是运行时适配器从模型构建出来的 |
| 所有实验可复现 | 固定版本/URL/SHA-256 的构建脚本、合成素材生成脚本、环境门禁、自动化测试、验收 JSON |

更细的设计见 [docs/architecture.md](docs/architecture.md)。

## 已知限制与边界

- **不是官方二进制**：`mlt7` 是本地构建的，且存在 7.42 绑定源码 ↔ 7.43 运行时的小版本混配。本次稳定性证据支持 Phase 0 结论，不替代上游 ABI 保证。
- **只走 CPU 合成路径**：只复制 `core`、`avformat`、`plus` 三个 MLT 模块；**没有加载/验证** `qt6`、`movit`、`openfx` 或新 `placebo` GPU 模块，因此不声称 GPU 合成已通过。
- **导出是视频合成验证片**：MP4/H.264、1280×720、30 fps、yuv420p，`an=1` 显式禁用音轨；多轨音频混合、硬件编码、代理/预览缩放档位未做。
- **固定项目规格**：当前项目模型/UI 固定默认 1280×720@30；读取并显示真实源元数据，但暂未做任意分辨率/帧率/旋转/可变帧率的工程适配。
- **不是剪辑器**：没有时间线编辑器、剪切/转场 UI、撤销重做、字幕、音频、项目管理 UI、打包安装器。只验证媒体引擎与最小窗口闭环。
- **仅本机 x64 实测**：Windows 11 x64、CPython 3.11.9、PySide6-Essentials 6.12.1、MSVC Build Tools；Python 3.12、ARM64、Windows 10 尚未实测。

完整说明见 [docs/environment.md](docs/environment.md#已知限制与边界)。

## 许可

仓库暂未添加 `LICENSE`，待依赖与发布策略确定后再选。MLT、Shotcut、FFmpeg、PySide6、SWIG 等仍是各自许可证；运行时二进制不随仓库分发。
