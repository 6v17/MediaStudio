# MediaStudio — Phase 0.1：MLT Windows 运行时已锁定 7.42.0

> **v0.1 的结果：版本混配已消除，原有能力零回归。** 这一阶段没有新增剪辑功能；先把绑定、原生运行时、插件和数据的版本/哈希统一锁死，再让 Phase 0 的全部验收重新跑绿。

![MediaStudio 在锁定的 MLT 7.42.0 上同步播放两路视频](docs/evidence/ui_playing.png)

原生 Windows Qt 窗口实拍：V1（1280×720）与 V2（640×360）同一帧 `00:00:00.600` 同步播放，右侧运行时面板清楚显示 **MLT 运行时 7.42.0 / mlt7 绑定 7.42.0**，V2 以 86% 不透明度叠在右上角。

## Phase 0.1：版本对齐门禁 ✅

| 检查对象 | 锁定来源 | 自报 / 声明版本 |
|---|---|---|
| `libmlt-7.dll` 原生运行时 | MSYS2 UCRT64 二进制包 `mingw-w64-ucrt-x86_64-mlt 7.42.0-3`（[PKGBUILD 从 MLT 官方 7.42.0 源码构建](https://github.com/msys2/MINGW-packages/tree/master/mingw-w64-mlt)） | **7.42.0** |
| `mlt7` 绑定 / `libmlt++` 静态包装 | MLT 官方 `mlt-7.42.0.tar.gz` 源码（SHA-256 校验）+ SWIG 4.5.1 + 本机 MSVC x64 | **7.42.0** |
| `melt.exe` CLI | 同一个 MSYS2 `mlt 7.42.0-3` 包 | `melt.exe 7.42.0` |
| `core` / `avformat` / `plus` 插件与 `share/mlt` 数据 | 同一个 `mlt 7.42.0-3` 包 | 同包同源 |
| FFmpeg / FFTW / libebur128 运行依赖 | MSYS2 UCRT64 锁定包：`ffmpeg 9.1-3`、`fftw 3.3.11-2`、`libebur128 1.2.6-2` | 低于 MLT 的应用版本锁定 |
| 运行时封印清单 | `.runtime/runtime-manifest.json`（副本：[runtime-manifest-7.42.0.json](docs/evidence/runtime-manifest-7.42.0.json)） | **8 个关键产物的 SHA-256 全部校验通过** |

**硬门禁不是打印版本号**：`runtime_info()` 与 [check_mlt.py](scripts/check_mlt.py) 现在要求 `binding_header_version == runtime_version == manifest.mlt_version == 7.42.0`，同时要求 `melt.exe -version` 与运行时一致，并逐个核对 `libmlt-7.dll`、`libmlt++-7.dll`、`melt.exe`、三个插件、`mlt7.py`、`_mlt7.pyd` 的 SHA-256。版本/清单任一不一致都返回 `ok=false`、进程退出码 1；测试覆盖了版本不匹配与哈希篡改两种失败闭合路径。

从零构建入口仍是 [scripts/build_mlt7.py](scripts/build_mlt7.py)：它自动安装/校验固定版本的 MSYS2 运行时依赖、生成隔离的 `.runtime/mlt-7.42.0`、重新编译同源 7.42.0 绑定并重新封印 manifest。旧的 7.42 绑定 ↔ 7.43 Shotcut 运行时混配已从代码和当前环境中移除。

### Phase 0 回归验收（在锁定的 7.42.0 栈上）：仍为 7 / 7

| # | 门槛 | 结果 | 对齐后实测证据 |
|---|---|---|---|
| 1 | Windows 成功加载 MLT | ✅ | `melt.exe 7.42.0`、libmlt API 7.42.0、绑定 7.42.0、manifest 7.42.0；必需服务齐全（producer 19 / transition 5 / filter 375 / consumer 4） |
| 2 | Python 成功调用 `mlt7` | ✅ | 本地 MSVC `_mlt7.pyd` 可导入并驱动真实解码；8 个产物哈希通过；元数据为 1280×720@30、240 帧、8000 ms |
| 3 | 单视频预览正常 | ✅ | 单轨 960×540 RGBA，alpha=255，帧间 RGB 平均绝对差约 15.05 |
| 4 | 双视频同步播放 | ✅ | 原生窗口约 **28–29 fps** 实际推进；V1/V2 同一帧烧录时间码一致；两路区域运动量均显著 |
| 5 | 画中画实时合成 | ✅ | 默认 PIP 内相对 V1-only 平均差 93.01、区外 0.0104；不透明度与几何修改、五个真实滑块均实时生效 |
| 6 | 反复 Seek 稳定 | ✅ | 162 次随机/重复/越界 Seek 全部合法并字节确定，平均约 60–66 ms/次（960×540） |
| 7 | 合成视频导出成功 | ✅ | [合成演示 MP4](exports/mediastudio_phase0_demo.mp4)：H.264、1280×720、30 fps、**240 帧 / 8.000 s**、999,985 字节；导出期间 Qt 事件循环持续响应 |

自动化测试 **22 项全部通过**（新增版本/哈希失败闭合用例；原 21 项全部在 7.42.0 上回归通过）。最终证据以 [phase0_report.json](docs/evidence/phase0_report.json)（schema `mediastudio.phase0.evidence.v2`）为准，其中 `phase01_version_lock.passed = true`、`overall_pass = true`。配套证据：

- [环境检查 JSON](docs/evidence/phase0_environment.json) · [运行时封印清单](docs/evidence/runtime-manifest-7.42.0.json) · [真实篡改门禁复检记录](docs/evidence/version-lock-negative-checks.txt)
- [原生窗口播放截图](docs/evidence/ui_playing.png) · [移动/缩小/降至 55% 不透明度后的截图](docs/evidence/ui_overlay_adjusted.png) · [导出完成截图](docs/evidence/ui_export_complete.png)
- [导出视频 2.000 s 的实际解码帧](docs/evidence/export_frame_at_2s.png) · [960×540 合成输出](docs/evidence/preview_composited_960x540.png) · [同帧 V1-only 对照](docs/evidence/preview_v1_only_960x540.png)

## 快速开始（当前工作区已就绪）

```powershell
# 0) 版本/哈希严格门禁：必须全绿
.\.venv\Scripts\python.exe scripts\check_mlt.py

# 1) 打开原生 PySide6 工作台（或只预览单路 V1）
.\scripts\run_app.cmd
.\scripts\run_app.cmd --single

# 2) 全量测试（22 项）
.\scripts\run_tests.cmd

# 3) 重新生成原生截图、验收报告与演示导出（约 15–20 秒）
.\.venv\Scripts\python.exe scripts\verify_phase0.py --native
```

窗口仍是 **▶ 播放 / Ⅱ 暂停 / ■ 停止 / 同步 Seek / 右侧五个滑块实时改画中画 X、Y、宽、高、不透明度 / 导出合成 MP4…**。测试素材为仓库内两段 8 秒、带毫秒烧录时间码的程序合成视频。

## 为什么还要自行构建绑定

**运行时已经同版本，但官方仍没有给 CPython 3.11 的 Windows `mlt7` PyPI wheel。**

1. MLT 官方 `v7.42.0` Release 只提供源码 `mlt-7.42.0.tar.gz`，没有官方 Windows `.exe` 或 Python wheel；PyPI 的 `mlt7` 仍是 404。
2. MSYS2 的 `mingw-w64-ucrt-x86_64-mlt 7.42.0-3` 提供了由官方 `7.42.0` 源码编译的 `libmlt-7.dll`、`libmlt++-7.dll`、`melt.exe`、插件、数据甚至 Python 3.14 绑定；它来自另一套 UCRT64 工具链，不能直接给项目的 CPython 3.11 MSVC 环境使用。
3. 所以 [runtime.py](src/mediastudio/engines/mlt/runtime.py) 使用这套同版本的 C 运行时与数据；[build_mlt7.py](scripts/build_mlt7.py) 用**同一份官方 7.42.0 源码**通过 SWIG 4.5.1 + MSVC 生成 CPython 3.11 的 `mlt7`，并且只从 `libmlt-7.dll` 导入 7.42.0 的 C ABI，不混入不同版本的 C++ DLL。
4. `.runtime/` 与 `.cache/` 依然不入库；从零安装所需的 MSYS2 基线、源码、SWIG 与包版本都固定在脚本/清单里。详见 [docs/environment.md](docs/environment.md)。

> Phase 0 曾临时使用 Shotcut 26.11.15 自带的 MLT 7.43.0 运行时搭配 7.42.0 源码绑定；那是当时的可行性验证路径。本阶段已用 MSYS2 7.42.0 运行时替换，当前环境、代码、截图与证据不再含 7.43/Shotcut 运行时依赖。

## 项目结构

```text
MediaStudio/
├── src/mediastudio/
│   ├── app.py / __main__.py             # CLI + QApplication 组合根
│   ├── core/{project,media_engine}.py   # 项目 JSON 模型 + 引擎接口/值对象（不依赖 Qt/MLT）
│   ├── engines/mlt/
│   │   ├── runtime.py                   # 7.42.0 路径隔离、版本一致性、manifest SHA-256 门禁
│   │   └── adapter.py                   # MltCompositionSession + 工作线程 MltMediaEngine
│   └── ui/{main_window,preview_widget}.py  # PySide6 控制界面、纯呈现 RGBA 预览
├── tests/                               # 22 项 pytest
├── scripts/
│   ├── build_mlt7.py                    # MSYS2 运行时引导 + 同源 7.42.0 SWIG/MSVC 绑定 + manifest
│   ├── check_mlt.py                     # 版本/哈希/服务 FAIL-CLOSED 环境门禁
│   ├── make_fixtures.py                 # FFmpeg 生成两段带时间码的测试素材
│   ├── verify_phase0.py                 # 7 项验收 + Phase 0.1 版本锁证据/截图/导出
│   └── run_app.cmd / run_tests.cmd
├── samples/                             # 两段小型 H.264 合成测试片（入库）
├── docs/
│   ├── architecture.md                  # 分层、线程、MLT 图、导出、生命周期
│   ├── environment.md                   # 7.42.0 锁定方案、调查证据、从零复现、已知限制
│   └── evidence/                        # 验收/环境 JSON、运行时 manifest、截图、导出帧
├── exports/mediastudio_phase0_demo.mp4  # 锁定运行时下的合成导出
├── pyproject.toml
└── .gitignore                           # .venv / .cache / .runtime / 临时导出不入库
```

**不入库的本机产物**：`.runtime/`（约 317 MB 的 MSYS2 MLT 7.42.0 运行时及本地 `_mlt7.pyd`）、`.cache/`（MSYS2 基线与包缓存、官方源码、SWIG、MSVC 中间物）、`.venv/`。由脚本重建；仓库只保留小体积测试素材、证据与演示导出。

## 工程约束仍然成立

- `core` 与 UI 不接触 `mlt7` 对象；MLT 的创建、渲染、Seek、切换、导出依旧只在命名 worker 线程 `MediaStudio-MLT`。
- SWIG 仍以 `-threads` 构建释放 GIL；对齐版本后导出期间 Qt 事件循环实测仍持续调度（见报告 `gui_export.event_loop_slices_observed`）。
- 仍只启用 CPU `affine` 合成；继续避开 MLT Qt 插件与 PySide6 的 Qt 混用，不声称 GPU/音频混合已支持。
- 项目模型仍是独立 JSON dataclass，MLT XML 不是数据真源；没有修改 VideoSeek。

## 仍未做的（Phase 0.1 刻意不扩 scope）

- **没有新增**音频/多轨混音、任意分辨率/帧率、GPU、时间轴编辑器等 Phase 1 候选项；本轮只为后续工作清除版本债。
- 运行时由 MSYS2 打包，绑定与 manifest 由本项目构建；这是良好可追溯的版本锁，不等同于 MLT 上游官方提供的 Windows Python 安装器。
- 导出仍是无音轨 H.264 MP4；仅 CPU 合成；固定 1280×720@30 项目默认规格；Windows x64 / CPython 3.11.9 / PySide6-Essentials 6.12.1 实测。
- 没有长时间播出发热/内存曲线、代码签名、安装器或 Python 3.12/ARM64 验证。

完整操作、源包/版本/哈希与边界见 [docs/environment.md](docs/environment.md)，设计说明见 [docs/architecture.md](docs/architecture.md)。

## 许可

仓库暂未添加 `LICENSE`，待依赖与发布策略确定后再选。MLT（LGPL）、MSYS2 打包组件、FFmpeg、PySide6、SWIG 等仍遵循各自许可证；大型运行时二进制不随仓库分发。
