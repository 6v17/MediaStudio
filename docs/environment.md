# 环境：Windows + CPython + MLT 7.42.0

`.runtime/`、`.cache/`、`.venv/` 都被 git 忽略，克隆后是空的，需要按第 2 节搭建一次。

## 1. 需要什么

| 项 | 要求 |
|---|---|
| 系统 | Windows x64（实测 Windows 11 26300） |
| Python | CPython 3.11 或 3.12，x64（实测 3.11.9、3.12.16） |
| 编译器 | Visual Studio Build Tools 的 MSVC x64 工具链（脚本自己调 `vcvars64.bat`），只在构建绑定时用 |
| 系统工具 | `curl.exe`、`tar.exe`（Windows 自带）；PATH 上有 `ffmpeg`、`ffprobe`（探测素材、生成测试素材和缩略图用，不是 MLT 的运行时） |
| 网络 | 能下载 GitHub Release、MSYS2 包仓库和 PyPI |

Python 包本身没有任何运行时依赖。测试另外需要 `pytest` 和 `numpy`。

## 2. 从零搭建（Windows PowerShell）

```powershell
# 2.1 虚拟环境
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install pytest==9.2.0 numpy==2.4.6 wheel==0.48.0 "setuptools>=64"
.\.venv\Scripts\python.exe -m pip install --no-deps --no-build-isolation -e .

# 2.2 一键：下载并解压 MSYS2 → 安装锁定的 MLT 运行时 → 编译 mlt7 绑定 → 写清单 → 跑门禁
$env:PYTHONUTF8 = "1"
.\.venv\Scripts\python.exe scripts\build_mlt7.py --force

# 2.3 以后单独复检
.\.venv\Scripts\python.exe scripts\check_mlt.py
.\.venv\Scripts\python.exe scripts\check_mlt.py --json

# 2.4 测试
.\scripts\run_tests.cmd
```

用 3.12 时有一处不同：3.12 的 `venv` 不再自带 `setuptools`，所以上面把它和 `wheel` 一起显式装上；`--no-build-isolation` 的安装离不开它（2026-12-24 在 CPython 3.12.16 上构建并通过门禁）。

首次运行 `build_mlt7.py` 时，如果 `pacman -Sy` 报 `Public keyring not found`，是因为刚解压的 MSYS2 base 还没初始化密钥环。先开一次它的登录 shell 把密钥环建好，再重跑（在仓库根目录的 Git Bash 里）：

```bash
MSYS_NO_PATHCONV=1 MSYSTEM=UCRT64 CHERE_INVOKING=1 .cache/msys64/msys64/usr/bin/bash.exe -lc 'pacman-key --init && pacman-key --populate'
```

MSYS2 的默认镜像连不上时，可以编辑 `.cache\msys64\msys64\etc\pacman.d\mirrorlist.mingw` 和 `mirrorlist.msys`，把可达的镜像放到第一行（实测清华镜像可用）。

## 3. 锁定的版本与哈希

`build_mlt7.py` 的输入：

| 输入 | 来源 | SHA-256 |
|---|---|---|
| MSYS2 base 20261120 | `msys2/msys2-installer` 的 `msys2-base-x86_64-20261120.tar.zst` | `adde59fcb53760bd0fd2aa3c3e8da516f03159b771dc62b77c340e4ac187fcdd` |
| MLT 源码 | `mltframework/mlt` 的 `v7.42.0`，`mlt-7.42.0.tar.gz` | `8800e343f43aaa885bd5d9d23553030fa220aa3e2f0c94d9fd6a936d41638cdd` |
| SWIG | PyPI 的 `swig==4.5.1`，win_amd64 wheel | `0e9218aacd2f221bc6c29282cf9e0546ec68b6aab826239f3d383ff975565914` |

运行时包由 pacman 安装，装完后脚本用 `pacman -Q` 严格核对版本，不一致就失败，不会静默换库：

```text
mingw-w64-ucrt-x86_64-mlt          7.42.0-3
mingw-w64-ucrt-x86_64-ffmpeg       9.1-3
mingw-w64-ucrt-x86_64-fftw         3.3.11-2
mingw-w64-ucrt-x86_64-libebur128   1.2.6-2
```

这些是 2026-12-21 MSYS2 仓库解析到的版本。传递依赖由 pacman 按当时的仓库解析；关键产物的字节由清单里的 SHA-256 锁住。MSYS2 的仓库内容会随时间变化，要多年后还能重建，需要把 `.cache/msys64/var/cache/pacman/pkg` 里的包另行归档（不属于本仓库）。

## 4. 运行时布局与加载顺序

```text
.runtime/
├── mlt-7.42.0/
│   ├── bin/        libmlt-7.dll、libmlt++-7.dll、melt.exe 和它们的 DLL 依赖
│   ├── modules/    只放 libmltcore、libmltavformat、libmltplus 三个模块
│   └── share/mlt/
├── python/         mlt7.py、_mlt7.pyd（用当前解释器编译）
└── runtime-manifest.json
```

整个运行时约 319 MB，绑定约 0.7 MB。不加载 Qt、OpenGL、Movit 等 GPU 模块（包里虽然有），合成只用 CPU 的 `affine`。

绑定由 `scripts/mlt7_python.i` 生成：原样包进 MLT 官方的 `src/swig/mlt.i`，再加上“取一帧的音频”这一个辅助函数。官方接口里这一处用的是 C++ 引用参数，SWIG 把它当成指针，Python 调不了；没有它引擎就没法逐帧出声。这个文件的路径和哈希记在清单的 `binding_build` 里。

`engines/mlt/runtime.py` 是唯一知道这些文件在哪的模块。`initialize_mlt()` 的顺序：检查必需文件（含清单）→ `os.add_dll_directory(bin)` 并保留句柄 → 把 `bin` 放到 PATH 最前 → 设置 `MLT_DATA`、`MLT_PROFILES_PATH`、`MLT_PRESETS_PATH`、`MLT_REPOSITORY` → 把 `.runtime/python` 插入 `sys.path` → `import mlt7` → `Factory.init(modules)`。任何一步不满足都抛 `MltRuntimeUnavailable`，不会退回到 PATH 上别的 MLT。

`runtime_info()` 每次调用都重新核验：绑定编译时的版本、`libmlt` 运行时的版本、清单里的版本、`melt.exe -version` 四者都等于 7.42.0，清单里 8 个文件的哈希逐一吻合，必需的服务（`producers:avformat`、`transitions:affine`、`filters:brightness`，以及 avformat 模块里的 `avfilter.volume`、`avfilter.afade`、`avfilter.subtitles`、`avfilter.ass`——片段的音量、淡变和烧录字幕用的就是它们）都已注册，绑定里带着取音频的辅助函数（旧绑定没有，门禁会要求重建）。`scripts/check_mlt.py` 把这份证据打印出来，退出码 0 才算环境可用。

烧录字幕的字体不随运行时带：libass 通过 fontconfig 找系统的字体目录（Windows 上就是 `C:\Windows\Fonts`），不需要额外的配置文件或环境变量。工程里指定的字体在这台机器上没有时，回落到默认字体，不报错。

## 5. 仍然存在的限制

1. **不是 pip 能装的公开 wheel**：克隆后必须运行 `build_mlt7.py`，需要 MSVC 和联网，耗时几分钟。
2. **绑定跟解释器走**：`_mlt7.pyd` 是为运行构建脚本的那个解释器编译的，换 Python 小版本要重建。
3. **只用 CPU**：没有 GPU 合成或硬件编码的结论。
4. **只实测过 Windows**：代码里的路径、DLL 加载和权限判断都是按 Windows 写的。
