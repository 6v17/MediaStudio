# MediaStudio 引擎基座

MediaStudio 是一个不带界面的视频剪辑引擎：整数帧的剪辑工程模型、把工程编译成 MLT 多轨图的编译器、锁版本的 MLT 7.42.0 运行时，以及无窗口的导出与混音子进程。它给上层应用提供“出画面、出声音、出片”的能力，界面由上层自己画。

- **不带动界面**：包里没有任何 Qt 代码，也没有任何第三方 Python 依赖，只用标准库。
- **版本锁定**：运行时、绑定、清单、`melt.exe` 必须同为 MLT 7.42.0，关键文件的 SHA-256 在加载前校验。
- **可嵌入**：在自己的线程里编译与取帧，或者直接起子进程出片。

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
scripts/             build_mlt7.py（装运行时 + 编绑定 + 门禁）、check_mlt.py、
                     make_fixtures.py、make_phase12_fixtures.py、run_tests.cmd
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

`status.json` 依次写入 `compiling`、`rendering`、`done`（或 `failed`）。编码、画质、尺寸、音频码率用 `--export-settings` 给一个 JSON 文件，例如 `{"video_codec": "libx265", "height": 1080}`；不给就是 H.264（crf 20）+ AAC 192k。

## 现在能做与不能做

能做：

- 多视频轨叠放（列表里靠后的轨在上）、画中画式的位置与缩放（`ClipTransform`）、多条音频轨加法混音、纯音频素材。
- 一条时间轴上混放不同帧率的镜头（24 到 60 fps 实测画面不超过 1 个源帧），竖拍视频自动转正、不同比例自动加黑边。
- 音频轨上每个片段自己的音量、淡入淡出、静音（`ClipAudio`），直接跳到淡变中间也是对的电平。
- 烧录一份字幕（SRT / ASS，`Sequence.subtitles`），可以指定字体和字号，预览和导出同一幅画面。
- 按播放顺序逐帧取画面和声音：两者出自同一帧，定位后几十毫秒就能接着读，首次出声不再等整条时间轴。
- 任意帧单独取画面（RGBA）、整条混音写成 WAV、MP4 导出，编码（H.264 / H.265）、画质、尺寸、音频码率可给（`ExportSettings`）。
- 纯 Python 的编辑命令：加、删、移、裁切、拆分片段，改位置缩放，改音量与淡变，轨道增删、锁定、启用；媒体库的引用保护与重连。

暂不支持（详见 [docs/engine.md](docs/engine.md) 的“限制”）：

- 可变帧率素材（会被明确拒绝，不会静默处理；要先转成恒定帧率）；静帧图片。
- 硬件解码和硬件编码（解码开关在这版运行时里不生效；机器上没有的编码器会让进程崩溃）；多轨字幕；转场（模型里保留字段，渲染时忽略）。

## 历史

这个仓库由完整的 MediaStudio 仓库裁剪而来（`8220d53`）。React 界面、原生窗口、预览线程、实时 PCM 授权与各阶段实验脚本、报告和证据都还在 git 历史里（`main` 上裁剪之前的提交）。
