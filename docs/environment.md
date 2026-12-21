# Windows + Python + PySide6 + MLT 环境说明（Phase 0 实测）

本文件记录 **2026-12-21** 在目标 Windows 机器上实际发生的调查、构建、运行和限制。它不是对 MLT 官方支持范围的推断；机器可读证据见 [phase0_environment.json](evidence/phase0_environment.json) 与 [phase0_report.json](evidence/phase0_report.json)。

## 1. 实测机器与软件

| 项目 | 实际值 |
|---|---|
| 操作系统 | Microsoft Windows 11 家庭版 中文版，10.0.26300，x64 |
| 硬件 | 16 个逻辑处理器，15.8 GB RAM，NVIDIA GeForce RTX 3060 Laptop GPU（本阶段**未**使用 GPU 合成） |
| Python | CPython **3.11.9** x64（`Windows` 路径下的 `.venv`；未用默认 PATH 上的 3.14） |
| GUI | **PySide6-Essentials 6.12.1**（提供 `PySide6` 模块、QtCore/Gui/Widgets；不是完整 addons 包） |
| Qt 实际平台（最终证据） | `windows`（原生）；另跑过 `offscreen` 用于自动化测试 |
| 测试/像素对照 | pytest 9.2.0，numpy 2.4.6（只在测试/验证脚本使用；运行时不需要 numpy） |
| MSVC Build Tools | Visual Studio BuildTools 18 下的 MSVC 19.51.36260 x64 + Windows SDK 10.0.26100.0（存在，不在默认 PATH，经 `vcvars64.bat` 使用） |
| SWIG | 4.5.1，PyPI `swig` wheel 中的 `swig.exe`（仅构建用） |
| FFmpeg（公开 PATH） | 8.1 essentials build，用于生成合成素材、ffprobe 与独立解码验收；**不是** MLT avformat 运行时依赖 |
| MLT 原生运行时 | **7.43.0**，来自官方 Shotcut v26.11.15 的 `shotcut-win64-26.11.15.zip` |
| `mlt7` Python 绑定 | 用 MLT **7.42.0** 官方源码中的 `src/swig/mlt.i` + MLT++ 源码、SWIG 4.5.1、MSVC 本地生成 `_mlt7.pyd`（789,504 字节） |

本机 `pip` 的 TLS 证书链校验失败（自签根链），所以本次 PySide6/pytest/numpy/SWIG 的 wheel 是用 `curl` 从 PyPI 下载、对照 PyPI SHA-256 后离线安装进 `.venv`；这属于这台机器的下载环境问题，不是 MediaStudio 的运行时依赖。普通机器可正常 `pip install -e ".[dev]"`。

## 2. 官方资产调查：先证明“到底有什么”

### 2.1 MLT 官方 7.42.0

- 官方发布说明：<https://www.mltframework.org/blog/v7.42.0_released/>（2026-10-03）。
- GitHub Release `v7.42.0` 的 expanded assets 只列出 **`mlt-7.42.0.tar.gz`**（源码包，6,819,514 字节）；没有 Windows `.zip/.exe`、没有 Python wheel。
- 下载源码包 SHA-256：`8800e343f43aaa885bd5d9d23553030fa220aa3e2f0c94d9fd6a936d41638cdd`。
- 官方 Doxygen 的 Python Bindings 页说明：绑定通过 SWIG 包装 MLT C++ API，生成模块名为 **`mlt7`**，镜像 `Mlt::` 命名空间。
- 源码中确有 `src/swig/mlt.i`、`src/swig/python/CMakeLists.txt` 和 PySide6 官方示例 `play_pyside6.py`。这证明源码路径存在；**不**证明 Win 上已有可直接安装的产物。

### 2.2 PyPI

- `https://pypi.org/pypi/mlt7/json` 返回 **HTTP 404**；`https://pypi.org/simple/mlt7/` 同样 404。
- `pip install mlt7` 不可能作为本环境可复现方案，也不能假定它会装任何 DLL。
- PyPI 上另有一个 `mlt-python` 0.1.0（纯 Python wheel），但它不是 MLT 官方 SWIG `mlt7`，本阶段**没有安装也没有把它冒充成功**。

### 2.3 官方 Shotcut Windows ZIP（提供可工作的原生运行时）

- 发布：<https://github.com/mltframework/shotcut/releases/tag/v26.11.15>。
- 资产：`shotcut-win64-26.11.15.zip`，196,097,953 字节；`sha256sums.txt` 与下载后哈希一致：
  `d704c12a8ce6d1fbe1a13155578ee5cf36b749a26503500cce38d8e68f900b0d`。
- ZIP 共 5027 条目，顶层 `Shotcut/`。与 MLT 直接相关的是：
  - `Shotcut/libmlt-7.dll`（460,999 字节）、`Shotcut/libmlt++-7.dll`；
  - `Shotcut/lib/mlt/libmltavformat.dll`、`libmltcore.dll`、`libmltplus.dll` 等 **26 个模块 DLL**；
  - `Shotcut/share/mlt/`（profiles、presets、avformat/qt6/core/plus 等 YAML 元数据）；
  - `Shotcut/melt.exe`（运行 `melt.exe -version` 输出 **`melt.exe 7.43.0`**）；
  - FFmpeg 运行库 `avcodec-63.dll`、`avformat-63.dll`、`avutil-61.dll`、`swscale-10.dll`、`swresample-7.dll` 等，以及 Qt 6.12.0 的 DLL。
- ZIP 中 **没有**：`include/` 头文件、`.lib` import library、`swig`、`mlt7.py`、`_mlt7.pyd` 或 Python 扩展。只有运行所需的二进制/数据。
- 因此：Shotcut ZIP 是合法、可复现的原生运行时来源，但不是 `mlt7` 的安装包；要 Python 调用必须另建绑定。

### 2.4 为什么不能直接把官方 MLT++ DLL 拿给 MSVC 包装用

`dumpbin /exports .runtime/Shotcut/libmlt++-7.dll`：733 个导出，形如 `_ZN3Mlt10TransitionC1ERNS_7ProfileEPKcS4_` —— Itanium C++ ABI 修饰名，说明该 DLL 由 MinGW/GCC 工具链构建。用 MSVC 编译的 SWIG 包装会引用 MSVC C++ 修饰名，不能直接链接这个 C++ DLL。

而 `libmlt-7.dll` 的 **590 个 C ABI 导出** 是普通 `mlt_*` 名字（如 `mlt_factory_init`、`mlt_producer_get_frame`），Windows x64 下 MSVC `cl` 可经标准 import library 调用。于是选择：

1. 用 MSVC 把官方 7.42.0 源码中的 `src/mlt++/*.cpp`（26 个）编成私有静态 `mltpp.lib` —— 与 SWIG 包装同一个 MSVC C++ ABI；
2. 用 `dumpbin /exports` + `lib /def` 为 Shotcut 的 `libmlt-7.dll` 生成 `mlt.lib`；
3. SWIG 4.5.1 生成 `mlt7_wrap.cxx`/`mlt7.py`，MSVC 编译并链接 `_mlt7.pyd`，只从 Shotcut 导入 C 核心；
4. 最终 `_mlt7.pyd` 的动态依赖是 `libmlt-7.dll`、`python311.dll`、VC/UCRT 系统库；它**不依赖** Shotcut 的 `libmlt++-7.dll`。

构建需要两个**仅编译期**兼容 shim（写在 `.cache/build/include`，不是运行时替换库）：

- `mlt_export.h`：正常由 MLT CMake `generate_export_header()` 生成，这里给 MSVC 声明空导出宏（导入由 `.lib` 负责）；
- `pthread.h`：`mlt_types.h` 在 Windows 下包含它，`mlt_transition_s` 有一个 `pthread_mutex_t` 字段声明；MLT++ 包装不直接访问该字段，因此只需 `typedef void *pthread_mutex_t`，不链接 pthread 实现。

SWIG 生成时传了 **`-threads`**（源码接口原本没写线程选项）。检查生成 C++ 可见 `_wrap_Consumer_run` 等调用被 `SWIG_PYTHON_THREAD_BEGIN_ALLOW/END_ALLOW` 包住；否则在 worker 线程里 `consumer.run()` 会一直持 GIL，冻结整个 Python/Qt 主线程。复现时不要省略该选项。

### 2.5 必须诚实标注的版本事实

本机最终实际被 Python 调用的是 **Shotcut 26.11.15 自带的 libmlt 7.43.0**；而 SWIG 头文件里的 `LIBMLT_VERSION` 是构建它的源码版本 **7.42.0**（`mlt_version_get_string()` 在运行时返回 7.43.0，验证了这一点）。这是“7.42 绑定源码/私有 MLT++ 静态库 + 7.43 官方 Shotcut C 核心运行时”的**混配**。

为什么这么做：官方 MLT 7.42.0 在此次调查中没有 Windows 二进制；Shotcut 最新官方 Windows 包已带 7.43.0。为了不把 200 MB 的运行时/整棵 MLT 构建提交进仓库，也不把 DLL 重新分发，我们使用官方运行时 + 固定源码绑定的本地验证路线。**这不是 MLT 官方支持的 ABI 组合**；Phase 0 的 21 项测试（含 162 次随机 Seek、240 帧编码、GUI 导出、线程创建关闭循环）证明它足以验证技术路线，但生产化应锁定同版本运行时与绑定或等待/推动官方 Windows Python 发行支持。

### 2.6 为什么隔离成 3 个模块

Shotcut 包内 Qt6Core.dll 版本为 6.12.0.0，PySide6-Essentials 6.12.1 带 6.12.1.0；Shotcut 的 `libmltqt6.dll` 依赖 `Qt6Core/Gui/Widgets/Svg/Xml`、`libmlt++-7.dll` 等，而 `libmltavformat.dll`/`libmltplus.dll` 只依赖系统库、GNU runtime、FFmpeg/FFTW 和 `libmlt-7.dll`。

为了让 PySide6 使用自己的 Qt 且不混载 Shotcut 的第二个 Qt / GCC C++ 运行时，本阶段只复制：

```text
.runtime/mlt-modules/libmltcore.dll
.runtime/mlt-modules/libmltavformat.dll
.runtime/mlt-modules/libmltplus.dll
```

并把 `Factory.init()` 的仓库目录指定为该精简目录；`MLT_DATA`/profiles/presets 指向 Shotcut 的只读数据目录，Shotcut 根目录通过 `os.add_dll_directory()` 与 PATH 供 FFmpeg/FFTW/GNU runtime 解析。结果：无 `qtblend`，有 `affine`/`composite`、`avformat` producer/consumer、`brightness` filter 等。服务统计（精简模块）：producer 19、transition 5、filter 347、consumer 4。

## 3. 从零复现

以下命令在仓库根目录 PowerShell 中执行。`.runtime/` 与 `.cache/` 已在 `.gitignore`，克隆后为空。

### 3.1 基础 Python 环境

需要 64 位 CPython **3.11.9**（脚本明确检查 3.11 + 64 位）、联网、`git`、`curl.exe`、`tar.exe`。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install PySide6-Essentials==6.12.1 pytest==9.2.0 numpy==2.4.6
# 如果网络/TLS 正常，也可安装本项目元数据（可选）：
# .\.venv\Scripts\python.exe -m pip install -e . --no-deps
```

SWIG 不需要手动安装到 PATH：构建脚本会从 `.cache/wheels` 的固定 wheel 解到 `.cache/tools/swig`。

### 3.2 构建本地 `mlt7`（需要 MSVC x64 C++ Build Tools）

```powershell
$env:PYTHONUTF8 = "1"
.\.venv\Scripts\python.exe scripts\build_mlt7.py --force
```

脚本只从 `.cache/` 复用哈希匹配的下载；如果不存在会 `curl -fL --retry 3` 获取并用固定 SHA-256 验证：

| 输入 | 固定版本/URL | SHA-256 |
|---|---|---|
| Shotcut 官方 ZIP | `mltframework/shotcut` `v26.11.15` 的 `shotcut-win64-26.11.15.zip` | `d704c12a8ce6d1fbe1a13155578ee5cf36b749a26503500cce38d8e68f900b0d` |
| MLT 官方源码 | `mltframework/mlt` `v7.42.0` 的 `mlt-7.42.0.tar.gz` | `8800e343f43aaa885bd5d9d23553030fa220aa3e2f0c94d9fd6a936d41638cdd` |
| SWIG wheel | PyPI `swig==4.5.1` 的 `swig-4.5.1-py3-none-win_amd64.whl` | `0e9218aacd2f221bc6c29282cf9e0546ec68b6aab826239f3d383ff975565914` |

构建产物：

```text
.runtime/Shotcut/                 # 官方 ZIP 解压（运行库、melt.exe、share/mlt）
.runtime/mlt-modules/             # 仅 core、avformat、plus 三个 MLT 模块
.runtime/python/mlt7.py           # SWIG 生成代理（82,597 字节）
.runtime/python/_mlt7.pyd         # MSVC 链接的原生扩展（789,504 字节）
```

构建脚本额外做了两件本机踩坑后的稳健化：

- Windows `lib.exe` 的 `.def`/response 文件用 CRLF 写；DEF 列表直接来自 `dumpbin` 的导出表。
- 在 DSH 受限 shell 里 `link.exe` 需要 `%TEMP%` 临时文件；脚本把 MSVC 子进程的 `TEMP/TMP` 指向工作区 `.cache/tmp`，否则会出现 `LNK1104 无法打开 ...lnk{GUID}.tmp`。普通桌面终端通常不需要，但脚本保留这一设置。

本脚本已从已有缓存完整 `--force` 重建并自行调用环境门禁，最终输出 `[OK]`（重建后的 `_mlt7.pyd` 与后续 21 项测试/7 项验收全部通过）。

### 3.3 环境门禁

```powershell
.\.venv\Scripts\python.exe scripts\check_mlt.py
# 机器可读：
.\.venv\Scripts\python.exe scripts\check_mlt.py --json
```

实际输出摘要：

```text
Platform            : Windows AMD64
Python              : 3.11.9 x64
PySide6             : 6.12.1
Binding build header: 7.42.0
Runtime libmlt API  : 7.43.0
melt.exe -version   : melt.exe 7.43.0
Services registered : producers=19, transitions=5, filters=347, consumers=4
[OK] producers:avformat   [OK] transitions:affine
[OK] filters:brightness   [OK] consumers:avformat
```

`runtime.py` 的关键动作顺序（不可把 import mlt7 放最前）：先核对 `.runtime` 文件 → `os.add_dll_directory(Shotcut)` 并保留 cookie → 设置 PATH 前置 Shotcut → 设 `MLT_DATA`、`MLT_PROFILES_PATH`、`MLT_PRESETS_PATH`、`MLT_REPOSITORY` → 把 `.runtime/python` 插入 `sys.path` → 仅此时 `import mlt7` → `Factory.init(.runtime/mlt-modules)` → 用 `Repository.producers()/transitions()/filters()/consumers()` 返回的 Properties `count()/get_name(i)` 核对服务。SWIG 绑定没有包装 `mlt_properties_get_name` 而用 `Properties.get_name(index)`；绑定也未包装 `mlt_log` 级别设置，故没有依赖它。

### 3.4 合成测试素材

仓库已含生成好的两段（总计约 0.9 MB），也可重新生成：

```powershell
.\.venv\Scripts\python.exe scripts\make_fixtures.py
```

`scripts/make_fixtures.py` 用系统 FFmpeg 8.1 的 `gradients` + `drawtext` 生成：

| 文件 | 规格 | 用途 |
|---|---|---|
| `samples/v1_base.mp4` | 1280×720，30 fps，8.0 s=240 帧，H.264 yuv420p，无音轨，整幅深蓝→青/紫螺旋渐变 | V1 基础层；左下有 `V1 BASE \| 毫秒时间码` |
| `samples/v2_pip.mp4` | 640×360，30 fps，8.0 s=240 帧，H.264 yuv420p，无音轨，橙/黄/青/紫圆形旋转渐变 | V2 画中画；左下有 `V2 PIP \| 毫秒时间码` |

两段都是程序合成、无版权外部素材；时间码逐帧跟 `pts` 变化，使截图可直接核对两路是否同一时刻。

### 3.5 运行窗口与自动化

```powershell
.\scripts\run_app.cmd                          # V1 + V2 默认画中画
.\scripts\run_app.cmd --single                 # 只 V1
.\scripts\run_app.cmd --primary C:\path\a.mp4 --overlay C:\path\b.mp4
.\scripts\run_tests.cmd                        # 21 项 pytest（约半分钟）
.\.venv\Scripts\python.exe scripts\verify_phase0.py --native   # 原生 Qt 证据+导出演示片，约 15 s
```

`run_app.cmd` 只设置 `PYTHONPATH=<repo>/src` 后用 `.venv` Python 运行 `-m mediastudio`。也可 `.\.venv\Scripts\python.exe -m pip install -e . --no-deps` 后直接 `mediastudio`。

`verify_phase0.py --native` 在本机真实 Windows Qt 平台运行了一次；证据报告 `qt_platform="windows"`、7/7 gates PASS；`ui_playing.png` 是它的窗口 `grab()` 截图（并非网页模拟/设计稿）。默认不带 `--native` 时用 `QT_QPA_PLATFORM=offscreen`，便于无桌面 CI。

## 4. 实测结果摘要与测试覆盖

最终证据（[phase0_report.json](evidence/phase0_report.json)）：

- **运行时**：`melt.exe 7.43.0`，Python `mlt_version_get_string()` 7.43.0，`LIBMLT_VERSION` 7.42.0；必需服务无缺失。
- **元数据**：两路源均被 MLT avformat 正确解析：V1 1280×720、V2 640×360，二者 30 fps、240 帧、8000 ms；合成 `total_frames=240`，预览输出 960×540 RGBA（alpha 全 255）。
- **合成/画中画（960×540，第 60 帧）**：默认 PIP 内相对 V1-only 的平均绝对 RGB 差 **93.012**，区外 **0.0104**；V1 底层在 30→60 帧变化量 7.178，V2 PIP 内变化量 69.164；透明度假值单调：1.0→108.641，0.86→93.012，0.4→43.083，0→0.020。移动 PIP 到 (12%,56%)、宽高 26%、透明度 80%：新矩形内差 98.881，旧 PIP 内相对 V1-only 的平均差 0.0205/最大 2（回到 V1 背景，少量编码舍入）。
- **实时播放**：原生 Qt 平台，`btn_play.click()` 后 0.622 s 内观察到 0→18 共 19 个位置，预览有效约 **29.0 fps**（项目 30 fps）；最后一个预览帧的快照时间文本 `00:00:00.700 / 00:08.000`，V1/V2 画面烧录时间码一致。暂停后状态收到 PAUSED，位置保持。
- **交互**：通过真实 QSlider 依次改 X=12、Y=56、宽=26、高=26、不透明度=55；每次 `frame_updated=true`，帧位置保持不跳；截图保存了移动/缩小/半透明后的画面。
- **反复 Seek**：162 次（12 个边界/重复/规划值 + 150 个固定种子随机值）全部合法；帧均为 960×540×4 字节，alpha 哨兵 255；总耗时 9.480 s，平均 58.52 ms/次；重复到 frame77 的 RGB 与首次一致；上越界夹到 239、下越界夹到 0。
- **导出**：经 GUI `start_export` → worker `avformat consumer.run()` 生成 999,984 字节 MP4；ffprobe `-count_frames`：codec h264、1280×720、`r_frame_rate=30/1`、`nb_read_frames=240`、pix_fmt yuv420p、duration 8.000000 s。GUI 导出墙钟约 4.393 s；期间事件循环 520 个切片，最大 `processEvents` 8.09 ms、QTimer 70 次、最大间隔 68.35 ms，证明没有把 4 s 的编码阻塞塞进 UI 线程。

21 项 pytest（`tests/`）：

- `test_project.py`（4）：归一化/越界、JSON 往返非 XML、缺失与非法参数校验。
- `test_runtime.py`（2）：运行时版本/服务/文件证据；精简模块确含 affine/composite、不带第二个 qtblend。
- `test_composition.py`（8）：MLT 元数据、单轨运动性/alpha、双轨合成与区外不干扰、两路运动、透明度/几何运行时可改、162 次 Seek/边界/确定性、损坏/缺失文件异常、H.264 导出完整 240 帧且解码帧确有 PIP、原子替换。
- `test_engine.py`（4）：worker 线程归属/回调线程名、播放推进/暂停稳定/暂停下 Seek/改 PIP/停止/播放中 Seek/播放中切换片段、异步导出完成并恢复暂停帧、损坏文件恢复、三轮创建/加载/关闭线程释放。
- `test_gui.py`（3）：窗口加载、缩放、播放/暂停、所有 PIP 滑块实时更新、真实 QSlider 拖动、导出期间事件循环响应、关闭释放；单视频模式、禁用叠加控件且可播放/停止；损坏素材错误态不崩。

注：pytest 的 `tmp_path` 在本机默认落在工作区 `pytest-of-liuwe`；`pyproject.toml` 用 `--basetemp=.cache/pytest-tmp` 将其固定进已忽略的 `.cache`，验证脚本产物在 `docs/evidence/` 与 `exports/`。

## 已知限制与边界

1. **版本混配风险（首要）**：本地绑定头文件/MLT++ 来自 7.42.0，实际核心是 Shotcut 26.11.15 的 7.43.0；API `mlt_version_get_string()` 自报 7.43.0。没有官方 ABI 保证。建议生产前锁到同版本或官方分发的 Windows 绑定；Phase 0 不把这一验证性组合包装成长期依赖方案。
2. **不是 pip 可安装的公开发行物**：`.runtime/` 不入库，克隆后必须运行 `build_mlt7.py`。需要 MSVC x64 Build Tools、SWIG wheel（脚本下载）与固定官方 ZIP/源码；未提供 PyPI 包/wheel 发布。
3. **CPU only**：只隔离加载 core/avformat/plus；没有加载或验证 Qt/OpenGL/Movit/OpenFX/placebo GPU 功能，也不声称 `qtblend` 可用（故意不加载以避开 Qt 6.12.0 vs 6.12.1 的双运行时）。无硬件编码测试。
4. **导出视频无音轨**：`an=1`；源素材本身也无音轨。音频混合/同步/音频导出未验证。
5. **固定规格**：项目 canvas 默认 1280×720@30，预览 960×540；读取显示源元数据，但没有 UI 新建不同规格项目/任意帧率适配/旋转/非方形像素/VFR 的验证；源片段不同长度、不同帧率的行为也未纳入验收（当前两段等长 30 fps）。
6. **GUI Phase 0 极简**：不能打开任意新素材（需命令行 `--primary/--overlay`），没有时间线编辑、撤销、多轨 UI、进度百分比、取消导出、音频控件、主题、国际化；已足够验证引擎但不具备产品级交互。
7. **平台**：只在本机 Windows 11 x64 + CPython 3.11.9 + PySide6-Essentials 6.12.1 实测。Python 3.12/ARM64/Windows 10/多 DPI 显示器组合未测（本次 Qt 抓图为 125% 缩放下 1650×1025 像素，显示正常）。`pyproject.toml` 明确 `requires-python >=3.11,<3.12`。
8. **非官方支持**：`mlt7.pyd` 是本地构建；`mlt7.py` 为 SWIG 生成，`.gitignore` 不提交二进制。构建脚本中的 `mlt_export.h`/`pthread.h` shim、TEMP 指向工作区仅为本地构建鲁棒性措施；上游未来改变导出/ABI 时脚本可能需更新。
9. **未做长期资源泄漏剖析**：验证了 3 轮创建/加载/关闭后 worker 线程退出、162 次 Seek 后仍稳定、窗口关闭正常；没有用 ETW/ASAN/连续数小时压力或内存增长曲线，不能把 Phase 0 稳定性结果当作长时间播出认证。
