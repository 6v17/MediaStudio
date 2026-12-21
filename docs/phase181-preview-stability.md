# MediaStudio Phase 1.8.1 — Real-time Preview Stability & A/V Sync Benchmark

日期：2026-12-21。环境：Windows / Python 3.11.9 / PySide6 6.12.1 / MLT 7.42.0 / Qt WebEngine / 真实 ffplay。原始数据：[phase181_benchmark.json](evidence/phase181_benchmark.json)；脚本：[benchmark_phase181.py](../scripts/benchmark_phase181.py)。最终 Python **104 passed in 55.32s**，Vitest **24 passed**。

**结论先说：5分钟真实播放能走完、名义墙钟偏差在±100ms内、Seek 无残留/偏移、PCM 首播不卡主线程；但桌面默认下采样预览只到约27.6fps（目标30），播放期间主线程心跳最大126ms，且5分钟首次PCM要83秒——所以还不能称“1080p30稳定”，建议下一步先优化预览/音频准备路径，而不是继续加时间轴功能。**

## 基准对象与口径

- 真实生成规范长项目：Sequence/MLT profile **1920×1080 @30/1**，两轨 V1 视频 + A1 音频；复用真实 samples `v1_base.mp4` 与 `a1_blue_440.mp4`，每8秒一个独立 Clip 首尾相接。5分钟=9000帧，38个Clip/轨；10分钟=18000帧，75个Clip/轨。
- 桌面真实 `TimelineWindow`：Qt WebEngine、React UI、WebChannel、主线程 MLT preview、ffplay；默认 `preview_width=640`，因此5分钟主基准实际送达 React 的 PNG 预览为 **640×360**（MLT 在1080p profile上合成后缩放）。另做20秒 `preview_width=1920` 全尺寸补充。
- **名义音画偏差不是声学同步**：`video_displayed_frame/fps − (requested_audio_offset + perf_counter − ffplay Popen返回时刻)`，单位ms。负数表示视频显示帧时间戳落后请求的音频时钟。FFplay进程内部启动时延、系统混音/声卡输出延迟、蓝牙等未在此模型内；本轮无麦克风回采、无外部声画同步仪、无长时设备时基漂移测量。所有“±100ms内”仅指这个墙钟调度口径。

## 1）5分钟连续真实播放（300.111s）

| 指标 | 实测 | 目标/判断 |
|---|---:|---|
| 自然结束 | frame8999 / paused / monitor ready / ffplay gone | 完整播完 |
| 期望播放秒数 | 299.967s | — |
| 实际 video-start→结束 | 300.111s | 晚144.41ms（完成延迟，不是音画偏差） |
| 预览信号数 / 期望帧更新 | 8272 / 8999（91.92%） | 有跳帧/丢更新 |
| 有效预览更新率 | **27.572 fps** | 未达30fps；约少8.1%更新 |
| 预览信号间隔 | p50 36.031ms / p95 43.973ms / p99 48.055ms / max 80.223ms | 有明显抖动 |
| GUI 20ms 心跳（播放期间） | mean 33.642ms / p95 80.009ms / p99 89.575ms / max **125.982ms** | 主线程被预览渲染/编码/WebChannel负载阻塞，不流畅 |
| ffplay 播放进程结束后 | 已退出（进程存活检查 false） | 通过 |

### 音画名义偏差（播放1秒后，1196个250ms采样）

| 指标 | 实测 |
|---|---:|
| 初始偏差（视频开始瞬间） | −0.182ms |
| 带符号偏差 min / mean / max | −80.400 / −45.804 / −25.592ms |
| 绝对偏差 p95 / p99 / max | 69.888 / 74.351 / **80.400ms** |
| 绝对偏差 ≤100ms 比例 | **1196/1196 =100%** |

**判定**：墙钟名义模型满足±100ms；但这是模型值，不是实测耳朵/声卡输出，且视频更新率实际27.57fps并存在最长80ms间隔。不能据此宣称专业级A/V同步已验收。

### 首次播放 PCM 准备期间的 GUI 响应

- 300秒项目首次准备（独立 worker生成整段PCM）到视频真正开始：**83.278s**；视频等待 PCM，期间没有偷偷先播。
- 20ms心跳在准备期间：4158 ticks，mean **20.000ms**、p95 20.741ms、max **22.326ms**。→ 后台PCM生成没有阻塞主线程，但**首播等待83秒**对剪辑工作流很差。
- 准备后首次启动 ffplay、视频时钟放行；准备耗时列在下表。

## 2）Seek / Pause / Resume 压力（真实窗口，PCM已缓存）

40轮播放中跳转（0/1/120/300/777/2400/3300/4320/6000/8400/8700帧循环） + 每5轮一次暂停/恢复，共8次。热缓存，避免把首次PCM生成混进Seek测量。

| 指标 | 实测 |
|---|---:|
| failures | **0** |
| 旧ffplay确认已退出 | 40/40（另暂停/恢复分支也验证） |
| 结束时仍存活的历史ffplay PID | **[]** |
| 恢复后偏移误差（audio_offset_seconds vs target/fps） | max **0.033ms**（来自 offset 秒值小数舍入，不是实际误差累积） |
| Seek后播放头目标帧误差 | max **0** |
| 播放中Seek命令本身延迟 | mean 105.784ms / p95 **149.713ms** / max 163.153ms |
| 暂停命令延迟 | mean 3.161ms / max 3.528ms |
| 恢复命令返回延迟（缓存命中，不含ffplay内部起播） | mean 30.434ms / max 34.279ms |
| 暂停后 | playback paused、monitor ready、当前ffplay None、mix worker None |

**判定**：无残留音频、无错误偏移目标达成；Seek命令自身 p95≈150ms（实际听到新声音还包含ffplay启动/声卡延迟，未测），交互并不瞬时。

## 3）不同长度首次 PCM 生成 vs 缓存命中

Host 真实 `playbackCommand`（预缓存先清理，30fps项目，暂停后立即测缓存路径）：

| 项目长度 | 帧数 | 首次准备→开始播放 | 缓存查找 | 缓存命中恢复命令 | PCM WAV大小 |
|---:|---:|---:|---:|---:|---:|
| 30s | 900 | **9.491s** | 10.002ms | 26.804ms | 5.76MB |
| 120s | 3600 | **35.110s** | 10.745ms | 27.275ms | 23.04MB |
| 300s | 9000 | **84.609s** | 12.676ms | 31.101ms | 57.60MB |
| 600s | 18000 | **172.353s** | 12.032ms | 32.145ms | 115.20MB |

- 首次准备随长度近似线性（约0.28秒/媒体秒，约3.5×实时）；它在独立worker里不卡GUI，但视频须等整段WAV完成才播。
- 缓存命中查找约10–13ms，恢复命令约27–32ms；可用，但首次等待是当前最大首播体验问题。
- 初次失败迭代曾在90s超时后发现300s PCM已写约54/57.6MB仍在继续，已放宽基准阈值至240s并成功；不是产品真实耗时变短。

## 4）全尺寸1080p预览补充（20s，preview_width=1920）

| 指标 | 实测 |
|---|---:|
| 实际payload | 1920×1080 PNG |
| 20.11s内预览信号 | 163次，**有效8.116fps** |
| 间隔 | mean 123.215ms / p95 143.211ms / max 155.143ms |

**判定**：全尺寸1080p预览远不能实时30fps；默认产品设置用640×360下采样预览达到约27.6fps，但仍有长帧/主线程阻塞。当前瓶颈在预览帧路径（主线程MLT render→PNG编码→WebChannel/React），不是单纯GPU问题。

## 5）资源生命周期（40轮Seek后真实窗口）与基准发现的修复

| 场景 | 实测结果 |
|---|---|
| 播放中 `createSequence` 切到空序列 | 旧 ffplay 已退出；旧 MLT session.closed=true；新空session=None；monitor idle；playback paused |
| 切回原序列后再次播放，再 `addTrack` 修改工程 | 旧 ffplay 已退出；旧 MLT session.closed=true；monitor idle；无混音worker |
| 播放中直接关闭窗口 | ffplay退出；host._session=None；MLT session.closed=true；无monitor worker |
| 首次PCM生成中关闭窗口 | Python worker已退出；MLT session.closed=true；临时目录清理；**无partial WAV残留** |
| 5分钟播放自然结束 | ffplay已退出；关闭后旧session.closed=true |

**基准发现的真实缺陷与修复**：

1. 初次90s阈值失败时，取消生成留下 `.partial.wav`；补充取消时清理 partial。
2. 进一步定位：Windows venv `python.exe` 是launcher，原来 `Popen.pid` 是launcher，直接 terminate 只杀launcher，真正从base Python运行的worker继续写partial（实测子PID不同）。修复为 worker直接使用 `sys._base_executable` + `PYTHONPATH=src+venv site-packages`，取消/关闭对进程树使用 `taskkill /T /F`（非Windows fallback terminate），监视WAV与导出MP4共用。新增回归测试确认 worker PID不再存活、partial清空、导出取消后worker PID已死。
3. 上述生命周期表是**修复后**重跑结果；最终全套测试104 passed（新增1项取消清理测试）。修复的是资源释放，不是新功能。

## 验收对照与建议

| 建议目标 | 结论 |
|---|---|
| 1080p30播放尽量稳定 | **未达严格30fps**：1080p profile默认640×360预览27.57fps，全尺寸1080p约8.12fps；5分钟能完整走完但跳更新/长帧 |
| 音画偏差 ±100ms | **墙钟名义模型达标**：max80.4ms、全部≤100ms；**未做声学/设备延迟/长时硬件时基验证**，不能等同真实输出偏差 |
| Seek后恢复无残留/错误偏移 | **通过**：40轮无失败、旧PID全退、偏移误差≤0.033ms、帧error0；Seek命令p95≈150ms |
| GUI不因PCM生成卡死 | **PCM准备期间通过**（心跳max22.326ms）；播放期间主线程被预览路径拖慢（心跳max125.982ms），另首次PCM等待最长83s（300s）/172s（600s） |
| 退出无残留 Worker/ffplay | **修复后通过**：正常结束/切序列/改工程/关窗/准备中强关均无残留，回归测试覆盖 |

**下一步优先级建议**：先做预览帧路径优化与渐进/分段音频准备（PCM首播等待问题），再复测同一基准；暂不建议GPU大重构或继续做转场。候选方向：减少每帧主线程MLT render+PNG编码、降低WebChannel大PNG载荷/用更高效传输、帧管线下沉worker并做背压/准确时间戳；音频可先准备靠近播放位置的小段而非整段等待。以上只是由数据支持的下一轮候选，本轮未实现。
