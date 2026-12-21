# MediaStudio — Phase 1.2：规范项目模型驱动 MLT 多轨合成、音频混音与导出

> **当前交付：A 方向已打通。** Phase 1.1 的 `Project / MediaAsset / Sequence / Track / Clip` 现在由 `MltProjectCompiler` 编译成 MLT 多轨图，并由异步 `MltProjectEngine` 完成预览播放、暂停、Seek、导出。多视频层、两条/三条音频轨混音、H.264/AAC 输出和真实媒体验收已完成。**仍没有 React 时间轴 UI；旧 Phase 0 引擎、PySide6 窗口和 22 项回归保持原样。**

![Phase 1.2 canonical multi-track contact sheet](docs/evidence/phase12_contact_sheet.png)

完整编译器契约：[docs/phase12-mlt-compiler.md](docs/phase12-mlt-compiler.md) · 验收报告：[docs/evidence/phase12_report.json](docs/evidence/phase12_report.json) · 样例导出：[exports/mediastudio_phase12_multitrack_demo.mp4](exports/mediastudio_phase12_multitrack_demo.mp4) · 模型契约：[docs/project-model.md](docs/project-model.md)

## Phase 1.2 已实现

| 组件 | 能力 |
|---|---|
| `MltProjectCompiler` | 读取规范 Project/Sequence，校验素材存在，建立 MLT `Profile / Tractor / Playlist / Producer`；每个 canonical Clip 独立 producer，按 `source_in..source_out-1` 取源、`timeline_start` 放置，不改写整数帧语义 |
| `MltProjectSession` | `render(position,w,h)` 返回 RGBA `FramePacket`；`export(path)` 写 H.264/AAC MP4；`info: CompiledProjectInfo` 暴露轨道映射、混音 transition 数、被忽略的预留转场 IDs、禁用/空轨道 |
| `MltProjectEngine` | worker 线程 `MediaStudio-MLT-Project` + queue；`start/play/pause/stop/seek/export_video/close` 立即返回；加载回调发 `CompiledProjectInfo`，导出后恢复之前预览位置 |
| 规范多视频轨 | opaque 层按 canonical video track 顺序叠放：靠前=下层，靠后=上层；上层结束后露回下层 active clip；没有 active 层时黑底而不是 MLT 白测试卡 |
| 规范音频轨 | audio tracks 进入独立混音图；第一条为 MLT mix bus，其余每条用原生 `mix` transition `always_active=1, sum=1` 线性相加；视频轨隐藏内嵌音频，音频轨隐藏视频 |
| 导出 | video tracks + audio tracks 同图输出；无活动音频轨时明确 `an=1`；导出前 `set_speed(1.0)` 修复预览到 EOF/重复导出后 speed=0 产生空容器的问题 |
| Phase 0 legacy | `MltMediaEngine / MltCompositionSession / PySide6 PIP 工作台` 继续读 `phase0_scenario.ProjectModel`，未改路径；`core/project.py` 继续兼容 re-export 旧名字 |

### 验收用的真实轨道例子

`verify_phase12.py` 用 8 s、30 fps、1280×720 的规范项目，素材都是实际 H.264 视频；两个音轨素材还带真实 AAC 正弦音：

- **V1**：`v1_base.mp4`，时间线 `[0,240)` 全程。
- **V2**：蓝色 `a1_blue_440.mp4`，时间线 `[30,150)`，覆盖 V1。
- **V3**：绿色 `a2_green_660.mp4`，时间线 `[60,120)`，覆盖 V2/V1。
- **A1**：蓝色素材的音频 440 Hz，时间线 `[0,240)`。
- **A2**：绿色素材的音频 660 Hz，时间线 `[30,150)`。

| 时间线帧 | 画面（像素实测） | 音频（FFT 实测，100 ms 窗） |
|---|---|---|
| 0–29 | 仅 V1 深蓝渐变底 | 只剩 440 Hz |
| 30–59 | V2 蓝色全覆盖 | 440 Hz + 660 Hz 开始同时存在 |
| 60–119 | V3 绿色在最高层 | 440 + 660；三音轨测试里再叠一条 440，440 频点幅度约翻倍 |
| 120–149 | V3 已结束 → 重新露出 V2 蓝色 | 440 + 660 |
| 150–239 | V2 已结束 → 回到 V1 底层 | 只剩 440 Hz |

导出实测：**633,836 bytes**，SHA-256 `63b65564901e3c2f2e1a6da340fe6a941fb59c7c828bb3c7a7aba99508c3657d`；H.264 1280×720 / 30 fps / 240 帧 + AAC stereo 48 kHz / 8.000 s。共 **37/37 真实 checks**：16 个分层/间隙时间点、50 次随机/非单调 Seek RGBA、10 个音频窗口的 440/660 幅度、重叠区峰值/RMS 增长、新引擎播放/暂停/6 点 Seek、EOF Seek 后异步导出与预览位置恢复。报告含帧中心 RGB、FFT 值、ffprobe 与耗时；联系表由 canonical 编译图真实帧生成。

### 编译图关键规则

- `Project.validate(check_files=True, base_dir=...)` 先执行；素材相对路径按 `base_dir`（通常项目 JSON 所在目录）解析；producer 真实 `get_length()` 必须等于 `MediaAsset.duration_frames`，否则编译失败，不静默截断。
- 每个 Clip `playlist.append(producer, source_in, source_out-1)`（MLT in/out inclusive），前置空隙 `blank(gap-1)`；测试证明 `timeline_start=10, source_in=60, source_out=120` 的 timeline 帧 10 与整条素材源帧 60 的 RGBA **逐字节相等**，右端 exclusive。
- 生成的 MLT track 顺序：**enabled 且非空 audio tracks**（index `0..A-1`, `hide=1`） → **合成 `color:black` 背景**（index `A`, `hide=2`, 裁剪到 canonical total frames） → **enabled 且非空 video tracks**（canonical 顺序，靠后越上层，`hide=2`）。这样音频轨先进入让 `mix` 的 `a_track=0` 是可见音轨；视频轨只贡献画面、音频轨只贡献声音。
- `CompiledProjectInfo.tracks` 记录 canonical track → MLT index/clip IDs；`background_track_index`、`audio_mix_transition_count`、`disabled_or_empty_track_ids`、`ignored_transition_ids` 都可序列化检查。
- **canonical `Transition` 仍只预留**：Phase 1.2 不渲染任何转场，`ignored_transition_ids` 明示，不改变时长。
- 当前混音 `sum=1` 不做自动半幅/限幅；多个满幅音轨可能削波，音量/防削波属于后续。**没有实时声卡监听**：规范引擎播放是视频帧拉取；音频解码/混音已由导出 MP4 的真实 PCM 验证。旧 `update_overlay()` 五滑块 PIP 不在规范引擎内，会明确 `NotImplementedError`。
- 尚无 alpha 混合、逐轨透明度/几何变换、音量/静音/pan、采样级音频裁切；模型仍只支持 CFR、1×、资产帧率等于 Sequence 帧率。

## 仍保留的 Phase 1.1 模型与 Phase 0.1 基线

Phase 1.1 的 JSON 真源契约未破坏：`Project` 根文档、共享 `media_assets`、独立 `sequences`、`tracks`、`clips`、预留 `transitions`；整数帧、零基半开 `[start,end)`、有理数 `FrameRate(num,den)`、`source_*` / `timeline_*` 两套坐标分离；严格 schema/字段类型校验与确定性 JSON 往返。样例 [project-model.example.json](docs/project-model.example.json) 已更新为与实际素材一致：V2 时长 240，A1 引用真实带 AAC 的 `samples/phase12/a1_blue_440.mp4`（`has_audio=true`），所以可直接被新 compiler 加载。

Phase 0.1 MLT 栈仍锁定 **7.42.0**（binding/runtime/manifest/melt/package 对齐、8 哈希），`check_mlt.py` exit 0；CPU affine 双路验证、原 7/7 原生验收和 22 项回归都没改。Phase 1.2 新增 14 项测试（10 编译器/音频/导出 + 4 异步引擎），当前全量 **65 passed in 43.33s**，见 [pytest-summary.txt](docs/evidence/pytest-summary.txt)。测试包括三音轨连续两个 `mix` transition 的叠加增幅/结束回落，禁用轨与黑底空隙，metadata mismatch/空序列/未知 sequence 错误，视频-only 导出无音频流等。

## 复现

```powershell
# 1) 生成 Phase 1.2 小型 A/V 测试素材（已入库；仅在需要重生成时跑）
.\.venv\Scripts\python.exe scripts\make_phase12_fixtures.py

# 2) 全量测试：65 passed（约 43 s）
.\scripts\run_tests.cmd

# 3) 真实 MLT 验收：37/37；刷新报告/联系表/样例导出
.\.venv\Scripts\python.exe scripts\verify_phase12.py

# 4) Phase 0.1 版本/哈希门禁（应 OK，全 7.42.0）
.\.venv\Scripts\python.exe scripts\check_mlt.py

# 旧 Phase 0 PySide6 工作台（仍是 legacy 固定 V1/V2 PIP；不是规范 UI）
.\scripts\run_app.cmd
```

代码入口：

- 编译器与会话：[src/mediastudio/engines/mlt/compiler.py](src/mediastudio/engines/mlt/compiler.py)
- 规范异步引擎：[src/mediastudio/engines/mlt/project_engine.py](src/mediastudio/engines/mlt/project_engine.py)
- 规范模型与严格 JSON：[src/mediastudio/core/project.py](src/mediastudio/core/project.py)
- legacy Phase 0：[src/mediastudio/engines/mlt/adapter.py](src/mediastudio/engines/mlt/adapter.py) / [src/mediastudio/core/phase0_scenario.py](src/mediastudio/core/phase0_scenario.py)
- 新测试：[tests/test_project_compiler.py](tests/test_project_compiler.py) / [tests/test_project_engine.py](tests/test_project_engine.py)

## 下一步

A 已完成，下一步是 **B：React + TypeScript + Canvas 时间轴编辑器 + 规范引擎 UI 接线**。编辑器每次移动/裁切/添加片段都必须通过命令层改规范 Project 并重新校验；随后调用 `MltProjectCompiler` 的新 graph 或规范引擎来更新真实预览/导出。**不能直接改 MLT 对象，也不能把 MLT XML 当项目真源。** 当前 `MltProjectEngine` 已可用但尚未接入 UI；旧 PySide6 窗口仍是 Phase 0 legacy，不应误称它已由新模型驱动。

仍未计划/未实现：实时音频监听与音量控制、转场渲染、逐轨 opacity/transform、GPU、打包安装器、VFR/变速/混合帧率、上游 CI。
