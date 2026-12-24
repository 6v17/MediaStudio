# Windows + Python + PySide6 + MLT 环境说明（Phase 0.1 版本锁定 → Phase 1.3.1 UI）

本文件记录 **2026-12-21** 的最终实测环境与复现方法。Phase 0 先证明了可行性；**Phase 0.1 把当时发现的 7.42 绑定源码 ↔ 7.43 Shotcut 运行时混配彻底移除**，现在所有 MLT 组件都锁定在 **7.42.0**，且有失败闭合的哈希门禁。最终证据见 [phase0_report.json](evidence/phase0_report.json)、[phase0_environment.json](evidence/phase0_environment.json)、[runtime-manifest-7.42.0.json](evidence/runtime-manifest-7.42.0.json)。

## 1. 最终实测机器与软件

| 项目 | 实际值 |
|---|---|
| 操作系统 | Microsoft Windows 11 家庭版 中文版，10.0.26300，x64 |
| 硬件 | 16 逻辑处理器，15.8 GB RAM，RTX 3060 Laptop GPU（本阶段仍未用 GPU 合成） |
| Python | CPython **3.11.9** x64（项目 `.venv`；未用默认 PATH 的 3.14） |
| GUI | **PySide6-Essentials 6.12.1**（旧窗口）；**PySide6-Addons 6.12.1 + PySide6-WebEngine 6.12.1.140**（Phase 1.3.1 React 时间轴嵌在真实 Qt WebEngine）；原生证据 `qt_platform=windows` |
| 测试/像素对照 / 前端 | pytest 9.2.0，numpy 2.4.6（仅测试/验收脚本）；Node v24.21.0 / npm 11.19.0；React 19.3.1、TypeScript 7.1.2、Vite 8.4.5、Vitest 5.1.2（`frontend/package-lock.json` 锁定） |
| 编译器（只构建绑定） | MSVC 19.51.36260 x64 / Windows SDK 10.0.26100.0（VS BuildTools 18，经 `vcvars64.bat`） |
| SWIG | 4.5.1；PyPI `swig` wheel 里的 `swig.exe`（仅构建用） |
| **MLT 原生运行时** | **7.42.0**，MSYS2 UCRT64 包 `mingw-w64-ucrt-x86_64-mlt 7.42.0-3` |
| **mlt7 绑定** | 官方 `mlt-7.42.0.tar.gz` 的 SWIG 接口 + 同源 MLT++，SWIG 4.5.1 + MSVC，生成 CPython 3.11 `_mlt7.pyd`（789,504 字节） |
| 原生运行依赖（同包管理器锁定） | `mingw-w64-ucrt-x86_64-ffmpeg 9.1-3`、`fftw 3.3.11-2`、`libebur128 1.2.6-2`，另有 pacman 自动装入的传递依赖 |
| MSYS2 基线 | `msys2-base-x86_64-20261120.tar.zst`，SHA-256 `adde59fcb53760bd0fd2aa3c3e8da516f03159b771dc62b77c340e4ac187fcdd` |
| 系统 FFmpeg（公开 PATH） | 8.1 essentials build：只用于 `make_fixtures.py`、验收 `ffprobe` 与独立解码导出片；**不是** MLT avformat 的运行时（MLT 用的是 staged 的 FFmpeg 9.1） |

本机 `pip` 的 TLS 证书链校验失败（自签根链），所以 PySide6/pytest/numpy/SWIG/wheel 的 wheel 是 `curl` 从 PyPI 下载并核对 SHA-256 后离线安装进 `.venv`。这属于本机下载环境问题；普通机器可正常 `pip install -e ".[dev]"`。Phase 1.3.1 的 Addons（40,544,147 B，SHA-256 `14c5264550e47d0a0647cee989bb1568021c37c8cec976c39a492a14e9ca2bb7`）与 WebEngine（131,976,157 B，SHA-256 `53e48784eb270d75e2f6551bcb7285a9774f2a645c75d9be1f001d45caea65b6`）wheel 也由 PyPI JSON 直链下载校验后 `pip install --no-deps` 本地安装；普通 pip resolver 在本机卡住，所以绕开 resolver。锁定版本已写入 `pyproject.toml`。

## 2. Phase 0.1 最终方案：一个版本，来源可追溯

### 2.1 为什么之前混配、以及怎么消除

Phase 0 的原始调查事实：MLT 官方 `v7.42.0` Release 只有源码资产，没有官方 Windows 二进制/Python wheel；PyPI `/pypi/mlt7/json` 返回 404，`pip install mlt7` 不可行。当时为了先验证可行性，临时用 Shotcut 26.11.15 的官方 Windows 运行时（自报 **7.43.0**）搭配从官方 7.42.0 源码编出的绑定，因而存在版本混配。

Phase 0.1 实际核查：

- Shotcut 26.10.30、26.11.15 官方 zip 的 `melt.exe -version` 都是 **7.43.0**（前者 SHA-256 也核对过）；不能用来配 7.42 绑定。
- MLT 官方上游 `v7.42.0` 仍只有源码；其 MSVC 完整构建需要整套依赖，不适合作为模型项目本机复现入口。
- **MSYS2 当前 UCRT64 MLT 包是 `7.42.0-3`**。其 [PKGBUILD](https://github.com/msys2/MINGW-packages/tree/master/mingw-w64-mlt) 的 source 明确是 `https://github.com/mltframework/mlt/releases/download/v7.42.0/mlt-7.42.0.tar.gz`（加 MSYS2 打包补丁），包内同时有 `libmlt-7.dll`、`libmlt++-7.dll`、`melt.exe`、25 个模块 DLL、`share/mlt` 数据和头文件。因此选用它作为**锁定原生运行时**。

最终版本证据（机器可读于 [phase0_environment.json](evidence/phase0_environment.json)）：

```text
binding_header_version            7.42.0   (LIBMLT_VERSION compiled into mlt7)
runtime_version                   7.42.0   (mlt_version_get_string() from loaded libmlt)
declared_mlt_version              7.42.0   (.runtime/runtime-manifest.json)
melt.exe -version                 melt.exe 7.42.0
runtime_package_version           7.42.0-3 (mingw-w64-ucrt-x86_64-mlt)
versions_aligned                  true
verified_artifact_hashes          8 / 8
gate                               [OK]
```

### 2.2 锁定并封印的 8 个关键产物

见 [runtime-manifest-7.42.0.json](evidence/runtime-manifest-7.42.0.json)；`.runtime/runtime-manifest.json` 是运行时副本，不入库，构建脚本 `--force` 重新生成。

| 相对 `.runtime/` | SHA-256 |
|---|---|
| `mlt-7.42.0/bin/libmlt-7.dll` | `1e38d840b004339b0a186d6cbeaa42523fa99be95190c46fc21d04540d745dc7` |
| `mlt-7.42.0/bin/libmlt++-7.dll` | `34005d1ec8b0f138680ac8147cd027d0775c2d19cb5438ece0fb18174a12c642` |
| `mlt-7.42.0/bin/melt.exe` | `549eac484a9ebc51bb91f16d55701d84a0cd628f71fe6f1bf9bd1a992a6f82ca` |
| `mlt-7.42.0/modules/libmltcore.dll` | `474f07f0e4df8388042eef650d3d7ef26424ed2cd35262acba322d2db1e4073e` |
| `mlt-7.42.0/modules/libmltavformat.dll` | `07a8d3c7c36a451177627d7831cafa219af84327a13fa33f538ccd5bfcdfb8ad` |
| `mlt-7.42.0/modules/libmltplus.dll` | `0b8f182d1ac6dabec27946aaf738214e6db456dabac95cc38b50ec82653a5a04` |
| `python/mlt7.py` | `4b933a84faef13dde0d11a75624b0187cf24573aa3fcd61ede7cdc2382387599` |
| `python/_mlt7.pyd` | `10f70d3d370810bb37406ade1d99d9cc1a837faa49816b4eca20fff0ec64442e` |

manifest 还保存官方源码 URL/哈希（源码 SHA-256 `8800e343f43aaa885bd5d9d23553030fa220aa3e2f0c94d9fd6a936d41638cdd`）、MSYS2 base 哈希、4 个直接包版本、SWIG 版本/哈希与构建说明。

### 2.3 为什么绑定仍要本地构建

MSYS2 MLT 包其实还顺带带了用 UCRT64 Python 3.14 构建的 `mlt7.py`/`_mlt7.pyd`；本项目是 CPython 3.11 x64 MSVC + PySide6，不能导入那个 3.14 ABI 的 `.pyd`，也不应把 Python 升级偷偷带进版本对齐范围。

旧方案的关键工程经验仍适用：

- MSYS2 的 `libmlt++-7.dll` 是 MinGW GCC C++ ABI；本机 MSVC 编的 SWIG 包装不能直接链接它。因此把官方 7.42.0 `src/mlt++/*.cpp`（26 个）用 MSVC 编成私有静态 `mltpp.lib`，与包装同 ABI。
- `libmlt-7.dll` 提供稳定 C ABI；MSVC `dumpbin /exports` 得 **588** 个 7.42.0 导出，脚本用 `lib /def` 生成 import library，`_mlt7.pyd` 只通过 C ABI 调用该 DLL，**不依赖** MSYS2 的 `libmlt++-7.dll`（它仍随 runtime staged，供 `melt.exe` 等使用）。
- SWIG 4.5.1 以 `-threads` 生成：`_wrap_Consumer_run` 等被 `SWIG_PYTHON_THREAD_BEGIN_ALLOW/END_ALLOW` 包住，worker 中耗时 MLT 调用释放 GIL，Qt 主线程才能保持响应。
- 仅构建期使用的 `.cache/build/include/mlt_export.h`、`pthread.h` 是导出宏/pthread 类型 shim，不替换任何运行时库。

### 2.4 隔离与哈希门禁

`runtime.py` 的 `RuntimeLayout`：

```text
.runtime/
├── mlt-7.42.0/
│   ├── bin/             # 211 个 UCRT64 DLL + melt.exe；含 libmlt-7.dll / libmlt++-7.dll / FFmpeg9.1 等
│   ├── modules/         # 只放同包的 libmltcore.dll / libmltavformat.dll / libmltplus.dll
│   └── share/mlt/       # 同包 profiles/presets/模块 YAML（378 文件）
├── python/
│   ├── mlt7.py
│   └── _mlt7.pyd
└── runtime-manifest.json
```

整个 staged runtime 约 316 MB + 绑定约 1 MB，均在 `.gitignore`。不加载 `libmltqt6.dll` 等其它插件（包中虽存在），只使用 CPU `affine`；把 MSYS2 `ucrt64/bin` 的全部 DLL 依赖闭包 staged 到 `bin/` 后，运行时不再需要 PATH 指向 `.cache` 的 MSYS2 树。

`prepare_environment()` 的加载顺序：检查必需文件（含 manifest）→ `os.add_dll_directory(bin)` 并保留 cookie → PATH 前置 `bin` → 设 `MLT_DATA/MLT_PROFILES_PATH/MLT_PRESETS_PATH/MLT_REPOSITORY` → 把 `.runtime/python` 插入 `sys.path` → `import mlt7` → `Factory.init(.runtime/mlt-7.42.0/modules)`。

`runtime_info()` 每次执行：

1. 从加载的 `mlt7` 取 `LIBMLT_VERSION`；从已加载 `libmlt` 调 `mlt_version_get_string()`；
2. 读 manifest 的 `mlt_version`，要求三者与 pin 的 `RUNTIME_VERSION="7.42.0"` 完全相等；
3. 校验 `schema=="mediastudio.mlt-runtime-manifest.v2"`，遍历 `artifacts` 计算 SHA-256（并阻止路径逃逸），任何缺失/不一致写入 `missing_requirements`；
4. 核对必需服务（avformat producer/consumer、brightness filter、affine transition）；`ok = not missing_requirements`。

`check_mlt.py` 还在 `bin` 内运行 `melt.exe -version`，要求输出精确 `melt.exe 7.42.0`；否则 `ok=false`、退出码 1。**不是只打印版本**：`tests/test_runtime.py::test_gate_fails_closed_on_version_mismatch_or_hash_mismatch` 用一个声明 7.43.0 的假 manifest 与一个篡改哈希的假 artifact 分别验证门禁失败并返回明确原因。

另外对真实安装做了一次失败闭合复检（临时篡改后逐字节恢复；见 [version-lock-negative-checks.txt](evidence/version-lock-negative-checks.txt)）：

```text
version-mismatch: exit=1 ok=False versions_aligned=False
  reasons=version:binding=7.42.0/runtime=7.42.0/manifest=7.43.0
hash-tamper: exit=1 ok=False versions_aligned=True
  reasons=hash:mlt-7.42.0/bin/libmlt-7.dll
restored: exit=0 ok=True versions_aligned=True hashes=8
```

最终注册服务计数（3 个 staged 模块）：producer **19**、transition **5**、filter **375**、consumer **4**；含 affine、composite、brightness、avformat，无 qtblend。

## 3. 从零复现（Windows PowerShell）

`.runtime/`、`.cache/`、`.venv/` 都在 `.gitignore`；克隆后为空。需要 Windows x64、CPython 3.11.9 x64、联网、`curl.exe`、`tar.exe`（Windows 自带 bsdtar 支持 zstd）、MSVC x64 Build Tools。脚本会自己下载并解压 MSYS2（无需安装全局 MSYS2/管理员权限）。

```powershell
# 3.1 基础虚拟环境
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install PySide6-Essentials==6.12.1 pytest==9.2.0 numpy==2.4.6 wheel==0.48.0

# （可选）把本项目装成 editable；离线/受限环境需已装 wheel
.\.venv\Scripts\python.exe -m pip install --no-deps --no-build-isolation -e .

# 3.2 一键引导锁定运行时 + 编译 mlt7 + 写 manifest + 自动跑门禁
$env:PYTHONUTF8 = "1"
.\.venv\Scripts\python.exe scripts\build_mlt7.py --force

# 3.3 后续单独复检
.\.venv\Scripts\python.exe scripts\check_mlt.py
.\.venv\Scripts\python.exe scripts\check_mlt.py --json

# 3.4 素材（仓库已有，可省）、GUI、测试、原生验收
.\.venv\Scripts\python.exe scripts\make_fixtures.py
.\scripts\run_app.cmd
.\scripts\run_tests.cmd
.\.venv\Scripts\python.exe scripts\verify_phase0.py --native
```

**用 3.12 也可以**（`pyproject` 放宽到 `<3.13`，绑定按当前解释器重新编译；2026-12-24 在 CPython 3.12.16 上构建并通过门禁）。两处与 3.11 不同：

1. 3.12 的 `venv` 不再自带 `setuptools`，上面 `--no-build-isolation` 的 editable 安装和 `scripts/g51_standalone_prototype.py` 都需要它，创建环境时一并装：`.\.venv\Scripts\python.exe -m pip install "setuptools>=64"`。
2. 首次解压的 MSYS2 base 没有密钥环，`pacman -Sy` 会报 `Public keyring not found`；先开一次 MSYS2 登录 shell 让它完成初始化（`pacman-key --init` / `--populate`）再运行 `build_mlt7.py`。

`build_mlt7.py` 的输入 pin / 哈希：

| 输入 | 来源 | SHA-256 |
|---|---|---|
| MSYS2 base 20261120 | `msys2/msys2-installer` release 的 `msys2-base-x86_64-20261120.tar.zst` | `adde59fcb53760bd0fd2aa3c3e8da516f03159b771dc62b77c340e4ac187fcdd` |
| MLT 源码 | `mltframework/mlt` `v7.42.0` 的 `mlt-7.42.0.tar.gz` | `8800e343f43aaa885bd5d9d23553030fa220aa3e2f0c94d9fd6a936d41638cdd` |
| SWIG | PyPI `swig==4.5.1` win_amd64 wheel | `0e9218aacd2f221bc6c29282cf9e0546ec68b6aab826239f3d383ff975565914` |

脚本通过 MSYS2 `pacman -Sy` 同步，然后 `pacman -S --noconfirm --needed` 安装并 **`pacman -Q` 严格核对版本**：

```text
mingw-w64-ucrt-x86_64-mlt          7.42.0-3
mingw-w64-ucrt-x86_64-ffmpeg       9.1-3
mingw-w64-ucrt-x86_64-fftw         3.3.11-2
mingw-w64-ucrt-x86_64-libebur128   1.2.6-2
```

这些是 2026-12-21 MSYS2 仓库解析到的版本；如上游包更新，脚本会因版本与 pin 不一致而失败并要求显式更新锁定，而不是静默换库。传递依赖由 pacman 按当时仓库解析（已安装的 199 个包）；关键产物字节由 manifest SHA-256 锁住。MSYS2 的包/仓库内容会随镜像时间变化，若需多年后可重建，建议将本次 `.cache/msys64/var/cache/pacman/pkg` 里的包归档另行保存（不属于本仓库）。

构建脚本的关键细节：

- MSYS2 解压后实际根是 `.cache/msys64/msys64`；脚本兼容这一层嵌套。
- `staged runtime` 在 `.runtime/mlt-7.42.0` 生成：`ucrt64/bin/*.dll`（7.42 包闭包）→`bin/`，`bin/melt.exe`→`bin/`，`lib/mlt/` 中只复制 core/avformat/plus 三个模块→`modules/`，`share/mlt` 原样→`share/mlt`。每次重建先清空这个生成目录再复制。
- MSVC `lib.exe` 的 `.def`/response 文件用 CRLF；在受限/可移植 shell 中 `link.exe` 需要写 `%TEMP%`，脚本把 MSVC 子进程的 `TEMP/TMP` 指到 `.cache/tmp`，避免 `LNK1104 ...lnk{GUID}.tmp`。
- 构建完 `write_runtime_manifest()` 才写 manifest；随后脚本调用 `check_mlt.py`，实际重建输出 `[OK]`：binding/runtime/manifest/melt/包版本全 7.42.0，8 个哈希验证。

## 4. 对齐后的实测结果（最终原生验收）

完整数据见 [phase0_report.json](evidence/phase0_report.json)，`generated_at=2026-12-21T17:21:12+08:00`，`qt_platform=windows`，`schema=mediastudio.phase0.evidence.v2`。

- **Phase 0.1 版本锁**：`phase01_version_lock.passed=true`；binding 7.42.0 / runtime 7.42.0 / manifest 7.42.0 / `melt.exe 7.42.0` / 包 7.42.0-3 / 8 个哈希。
- **元数据**：V1 1280×720、V2 640×360，均 30 fps、240 帧、8000 ms，codec h264、service avformat；合成 total_frames=240；预览 960×540 RGBA、alpha 全 255。
- **像素级合成（960×540，第 60 帧）**：默认 PIP 内相对 V1-only 平均绝对 RGB 差 **93.012**，区外 **0.0104**；V1 底层 30→60 帧变化量 **7.178**，V2 PIP 内变化量 **69.164**；单轨 V1 第 0→60 帧变化量 15.048。不透明度 100/86/40/0% 的 PIP 差值 108.641/93.012/43.083/0.020；PIP 移到 (12%,56%)、26%×26%、80%：新区域内差 98.881，旧 PIP 区平均差 0.0205/最大 2（回到 V1，仅有舍入）。
- **原生窗口实时播放**：`btn_play.click()` 后 0.629 s 内观察到 0→18 共 19 个连续位置，预览约 **28.6 fps**（项目 30 fps）；截图 `ui_playing.png` 中 V1/V2 烧录时间码同为 `00:00:00.600`，右侧运行时/绑定均显示 7.42.0。暂停后 PAUSED，250 ms 内帧不推进。
- **交互**：通过真实 QSlider 改 X=12、Y=56、宽=26、高=26、不透明度=55，五个控件全部 `frame_updated=true`；位置保持同一帧；截图 `ui_overlay_adjusted.png`。
- **反复 Seek**：162 次全部合法，总耗时 9.880 s，平均 **60.99 ms/次**；重复到 frame77 的 RGB 字节确定；越界夹到 239/0。
- **导出（同源 7.42.0 工具链）**：经 GUI `start_export` → worker `avformat consumer.run()` 得到 999,985 字节 H.264 MP4；ffprobe 解码计数：codec h264、1280×720、r_frame_rate 30/1、**nb_read_frames=240**、pix_fmt yuv420p、duration 8.000000 s。导出墙钟 **4.512 s**，期间 Qt 事件循环获得 **533** 个切片，最大单个 `processEvents` **7.32 ms**，50 ms QTimer 72 次、最大间隔 75.64 ms。输出文件 SHA-256 `b0c0a43957051956cc9e549b8c710e1817a6ae9788d865c596fb27b0d5d33931`（相较 Phase 0 的 FFmpeg 9.0 编码结果字节变化，帧数/规格/像素验收不变）。
- **自动化测试**：Phase 0.1 交付时为 **22 passed**（31.06 s）：legacy 模型 4 + runtime 3 + composition 8 + engine 4 + GUI 3。Phase 1.1 加入 29 项规范模型契约测试后为 51 项；Phase 1.2 再加入 14 项编译器/混音/导出/异步引擎测试为 65 项；Phase 1.3.1 加入 8 项 snapshot/preview host 测试，Phase 1.3.3 再加 3 项权威编辑/事务/host 测试，当前 Python 全量 **76 passed**（41.78 s）。前端 Vitest 为 **18 passed**（10 timeline + 8 editor reducer）；真实 Qt WebEngine：只读基线 **20/20**、本地编辑交互 **12/12**、权威闭环 **13/13**。模型见 [project-model.md](project-model.md)，编译后端见 [phase12-mlt-compiler.md](phase12-mlt-compiler.md)，UI 见 [phase13-timeline-ui.md](phase13-timeline-ui.md)、[phase132-editing.md](phase132-editing.md) 与 [phase133-authority.md](phase133-authority.md)；运行时版本/哈希锁定本身未变。

## 5. 仍未改变的限制与边界

1. **不是官方 MLT Windows 安装器**：运行时 DLL/插件是 MSYS2 的 7.42.0-3 二进制包（PKGBUILD 从 MLT 官方 7.42.0 源构建并含打包补丁）；绑定是本地同源构建。两端语义版本一致、字节哈希被封印，但不等于 MLT 上游官方支持矩阵中的 Windows Python 发行物；后续若 MSYS2 包退库/更新，应归档包或改自建同源运行时。
2. **不是 pip 可安装的公开 wheel**：克隆后仍需运行 `build_mlt7.py`（MSVC x64 Build Tools、联网拉取 MSYS2 包、约数分钟）；`.runtime/` 与 `.cache/` 不入库。
3. **仅 CPU `affine`**：staged runtime 隔离了 core/avformat/plus，不加载 Qt/OpenGL/Movit/OpenFX/placebo GPU 模块（即便 MSYS2 包含它们）；无 GPU 合成/硬件编码结论。
4. **导出仍无音轨**：`an=1`，素材无音轨；音频混合/同步未测。
5. **固定规格**：项目默认 1280×720@30，预览 960×540；任意源分辨率/帧率、VFR、旋转、不同时长组合等未纳入本轮（也刻意不在本轮扩 scope）。
6. **不是剪辑器**：没有时间线编辑器/效果/撤销/音频控件/取消导出；本轮没有新增 UI 功能。
7. **平台**：只实测 Windows 11 x64 + CPython 3.11.9 + PySide6-Essentials 6.12.1；`pyproject.toml` 明确 `requires-python >=3.11,<3.12`。
8. **未做长期泄漏/数小时压力**：验证了 162 次 Seek、3 轮创建/加载/关闭 worker、损坏文件恢复、导出事件循环响应与正常关闭；不等同长期播出认证。
9. **Phase 0 历史记录**：Phase 0 曾用 Shotcut 7.43.0 运行时 + 7.42.0 绑定并被如实标注为技术债；Phase 0.1 起当前代码/文档/证据均改为上述单一 7.42.0 栈，旧运行时已从 `.runtime` 清除。

## 6. 本项目文件入口

- 七项验收 + 版本锁证据：[docs/evidence/phase0_report.json](evidence/phase0_report.json)
- 环境门禁证据：[docs/evidence/phase0_environment.json](evidence/phase0_environment.json)
- 封印清单副本：[docs/evidence/runtime-manifest-7.42.0.json](evidence/runtime-manifest-7.42.0.json)
- 构建/门禁/复现脚本：[scripts/build_mlt7.py](../scripts/build_mlt7.py)、[scripts/check_mlt.py](../scripts/check_mlt.py)、[scripts/verify_phase0.py](../scripts/verify_phase0.py)
- 设计说明：[docs/architecture.md](architecture.md)；项目总览：[README.md](../README.md)
