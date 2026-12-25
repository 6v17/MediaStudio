# MediaStudio 引擎基座

MediaStudio 是一个不带界面的视频剪辑引擎：整数帧的剪辑工程模型、把工程编译成 MLT 多轨图的编译器、锁版本的 MLT 7.42.0 运行时，以及无窗口的导出与混音子进程。它给上层应用提供“出画面、出声音、出片”的能力，界面由上层自己画。

- **不带动界面**：包里没有任何 Qt 代码；界面由调用方自己画。
- **依赖分层**：`core/`（工程模型、编辑命令）只用标准库；MLT 引擎（编译、取帧、导出）需要本地 MLT 7.42.0 运行时和用 `scripts/build_mlt7.py` 编译的 mlt7 绑定；测试需要 pytest、numpy；素材探测、缩略图和静帧转码需要外部 FFmpeg 工具（ffprobe / ffmpeg）。Python 包本身的 pip 运行时依赖为空。
- **版本锁定**：运行时、绑定、清单、`melt.exe` 必须同为 MLT 7.42.0，关键文件的 SHA-256 在加载前校验。
- **可嵌入**：在自己的线程里编译与取帧，或者直接起子进程出片。

静帧图片（PNG / JPEG 等）是一等素材：导入时分配时长（默认 5 秒），编译阶段自动转成缓存的 CFR 短视频再参与合成，预览与导出和视频一致；缓存位于 `<base_dir>/.mediastudio-cache/stills/`。

## 目录

```text
src/mediastudio/
  core/              工程模型（project.py）、编辑命令、生命周期、媒体库、导入、导出参数（export_settings.py）
  engines/mlt/       runtime.py         运行时的发现、隔离与校验
                     compiler.py        工程编译成 MLT 图；会话上取帧、导出
                     project_engine.py  自带线程的播放/导出引擎，用回调通知
                     media_probe.py     用 ffprobe + MLT 探测素材
                     media_thumbnails.py
  export_worker.py   无窗口导出子进程
  monitor_worker.py  无窗口混音子进程（整条时间轴 → 一个 WAV）
  timeline_worker.py 按时间轴请求出片的子进程（秒描述的镜头、声音、字幕 → MP4）
scripts/             build_mlt7.py（装运行时 + 编绑定 + 门禁）、check_mlt.py、
                     make_fixtures.py、make_phase12_fixtures.py、run_tests.cmd、
                     consumer_demo.py（独立消费者示例：工程 → 取帧 → 导出）
tests/               基座测试
samples/             测试与示例素材
docs/                environment.md（环境）、engine.md（引擎契约）、project-model.example.json
```

## 快速开始（Windows PowerShell）

完整说明见 [docs/environment.md](docs/environment.md)。最短路径：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install pytest==9.2.0 numpy==2.4.6 wheel==0.48.0 "setuptools>=64"
.\.venv\Scripts\python.exe -m pip install --no-deps --no-build-isolation -e .
$env:PYTHONUTF8 = "1"
.\.venv\Scripts\python.exe scripts\build_mlt7.py --force     # 装 MLT 运行时、编绑定、跑门禁
.\scripts\run_tests.cmd
```

出片（在任何工作目录下都可以）：

```powershell
.\.venv\Scripts\python.exe -m mediastudio.export_worker `
  --snapshot samples\phase12\phase12_demo.project.json `
  --base-dir samples\phase12 --sequence-id seq_phase12_demo `
  --output out.mp4 --status status.json
```

`status.json` 依次写入 `compiling`、`rendering`（带 `rendered_frames` / `total_frames`，约 4 次/秒刷新）、`done`（或 `failed`）。编码、画质、尺寸、音频码率、导出范围用 `--export-settings` 给一个 JSON 文件，例如 `{"video_codec": "libx265", "height": 1080, "start_frame": 60, "end_frame": 90}`（范围是左闭右开的序列帧坐标，不给就是整条）；不给就是 H.264（crf 20）+ AAC 192k。子进程崩溃时状态文件会停在当时的阶段，所以除了轮询它，还要看进程的退出码。

自己有时间轴、不想先学工程模型的应用，把时间轴按秒写成一份请求交给 `timeline_worker` 就能出片，见 [docs/engine.md](docs/engine.md) 第 8 节的“按时间轴请求出片”。

## 现在能做与不能做

能做：

- 多视频轨叠放（列表里靠后的轨在上）、画中画式的位置与缩放（`ClipTransform`）、多条音频轨加法混音、纯音频素材。
- 一条时间轴上混放不同帧率的镜头（24 到 60 fps 实测画面不超过 1 个源帧），竖拍视频自动转正、不同比例自动加黑边。
- 音频轨上每个片段自己的音量、淡入淡出、静音（`ClipAudio`），直接跳到淡变中间也是对的电平。
- 烧录多份字幕（SRT / ASS 列表，`Sequence.subtitles`，列表顺序即叠放顺序，每条可单独启停），可以指定字体和字号，预览和导出同一幅画面。
- 按播放顺序逐帧取画面和声音：两者出自同一帧，定位后几十毫秒就能接着读，首次出声不再等整条时间轴。
- 任意帧单独取画面（RGBA）、整条混音写成 WAV、MP4 导出，编码（H.264 / H.265）、画质、尺寸、音频码率可给（`ExportSettings`）。
- 纯 Python 的编辑命令：加、删、移、裁切、拆分片段，改位置缩放，改音量与淡变，轨道增删、锁定、启用；媒体库的引用保护与重连。

暂不支持（详见 [docs/engine.md](docs/engine.md) 的“限制”）：

- 可变帧率素材（会被明确拒绝，不会静默处理；要先转成恒定帧率）。
- 硬件解码（解码开关在这版运行时里不生效）；dissolve 以外的转场种类。硬件编码可用：`probe_hardware_encoders` 在子进程里探测，崩掉的自动排除，NVENC 等可直接导出。

## 历史

这个仓库由完整的 MediaStudio 仓库裁剪而来（`8220d53`）。React 界面、原生窗口、预览线程、实时 PCM 授权与各阶段实验脚本、报告和证据都还在 git 历史里（`main` 上裁剪之前的提交）。
