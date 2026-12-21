# MediaStudio Phase 1.7.9 — 预览实时音频监听（真实混音 PCM + ffplay 输出）

状态：**Play 时生成真实规范时间线混音 PCM，并启动真实 `ffplay` 音频输出进程随视频播放；暂停停声、seek 从新偏移重启、缓存恢复不重算**。真实 Qt WebEngine UI **10/10**，Python **103 passed**，Vitest **24 passed**。

![Phase 1.7.9: real playback at frame85, preview overlay AUDIO ON, video clock advancing while ffplay process owns mixed PCM](evidence/phase179_audio_monitor.png)

- 真实报告：[phase179_report.json](evidence/phase179_report.json)；脚本：[verify_phase179.py](../scripts/verify_phase179.py)；测试：[test_audio_monitor.py](../tests/test_audio_monitor.py)；混音：[compiler.py](../src/mediastudio/engines/mlt/compiler.py) `export_audio_wav`；后台：[monitor_worker.py](../src/mediastudio/monitor_worker.py)。
- **真实混音**：`MltProjectSession.export_audio_wav` 使用与导出相同的 compiled tractor/audio mix，经 MLT avformat 写 stereo 16-bit 48k PCM WAV（`vn=1`, `pcm_s16le`, `ac=2`），不是从某一个源文件直接播放，也不是假进度。真实验收 demo：WAV **384,000 samples / 48k = 8.000s**、双声道/16bit，ffmpeg volumedetect mean −31.4 dB 真实非静音电平（见 report）；纯音频与多音轨视频项目适用。缓存 `<项目目录>/.mediastudio-cache/monitor/<sha256(project+sequence)>.wav`（与缩略图同类的项目本地隐藏缓存；无项目路径时为当前目录下 `.mediastudio-cache/monitor`），项目内容变则 key 变；缓存目前无自动 GC。运行期 WAV 临时缓存不进 Git。
- **后台**：主线程 Play 遇到无缓存时不阻塞，`MediaStudio monitor_worker` 独立进程加载当前 canonical snapshot、编译、导出 PCM；Host 80ms QTimer poll。状态经 `audioMonitorChanged` 到 React：`preparing → ready → playing`；首次 prep 时视频保持 paused，PCM 就绪后启动 ffplay 并开始视频时钟。若只是视频轨/无启用音频轨 → `silent`，视频正常播放静音。无 ffplay/音频设备错误 → `unavailable/error` + 消息，视频继续、不假装 AUDIO ON。
- **同步控制**：
  - Play：`ffplay -nodisp -autoexit -loglevel error -ss <frame/fps> -i <cached.wav>`；stderr 收集，退出非零转 `unavailable`。
  - Pause：terminate ffplay，视频 paused，缓存 WAV/ready 保留。
  - Seek while playing：视频 seek 后将 ffplay 以新偏移重启（真实验收 seek frame120/30fps → offset 4.000s）。
  - Resume：缓存命中直接重启 ffplay，不启动混音 worker。
  - 自然到末帧：停视频与音频，回 paused/ready；编辑/track 变更/import commit 使 key 失效并终止正在播放/生成，状态回 idle。关闭窗口停 ffplay/取消 worker/清临时目录。
- **UI**：预览右下覆盖小型 `AUDIO ON`（播放）/`AUDIO READY`/`AUDIO BUFFER…`/`NO AUDIO`/`AUDIO OFF`；从拥挤的顶栏移到预览内，保留工程标题。`data-audio-monitor` 根属性可用于测试。
- **真实验收**：真实窗口 Play → 后台 PCM + 真正 ffplay 进程运行（非只做 UI 动画）→ 视频从75推进到>75且 ffplay 仍存活；PCM 非静音、时长8s；播放时截图 `AUDIO ON`；点 ruler seek120 播放仍继续且 ffplay 新偏移4s；Pause 后 ffplay 已终止且 ready；Resume 复用缓存无 worker；最终项目 revision1/未变脏/真实预览不受影响。
- **验证边界（诚实）**：自动化桌面能启动/驱动真实系统 ffplay 且 rc0，PCM 有可测量信号；没有麦克风回采/声学测量实际扬声器分贝，也还没有专业设备同步延迟/长时间音画漂移 benchmark。音频基于系统默认输出与 ffplay CLI，不是 Qt 内嵌 mixer/ASIO/WASAPI exclusive；实时监听使用墙钟视频时钟，无采样级锁相。请在本机按 Play 人工听一次确认默认输出设备音量。
- 未做：图片/静帧、VFR、不同 fps conform、波形、轨道/序列重命名、转场；这些继续留作后续基础/增强。
