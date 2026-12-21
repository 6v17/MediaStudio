# MediaStudio Phase 1.2 — 规范项目到 MLT 多轨图编译器

状态：**已实现并通过真媒体验收**。Phase 1.1 的 JSON 模型现在不只是数据契约：`Project → Sequence → Track → Clip → MediaAsset` 可直接编译为 MLT graph，并由新后端完成多视频层、音频混音、预览 Seek 与导出。

- 编译器与会话：[`src/mediastudio/engines/mlt/compiler.py`](../src/mediastudio/engines/mlt/compiler.py)（`MltProjectCompiler`, `MltProjectSession`, `CompiledProjectInfo`, `CompiledTrack`, `ProjectCompileError`）
- 新异步引擎：[`src/mediastudio/engines/mlt/project_engine.py`](../src/mediastudio/engines/mlt/project_engine.py)（`MltProjectEngine`，worker 线程 `MediaStudio-MLT-Project`）
- Phase 1.2 本阶段**没有** React / TypeScript / Canvas 时间轴 UI、没有实时音频监听设备、没有转场/画中画变换编辑器、没有重写 legacy Phase 0 窗口。（后续 [Phase 1.3.1](phase13-timeline-ui.md) 已新增只读 React 时间轴并通过 `TimelineHost` 调用本 compiler 输出真实预览；编辑/写回与异步 transport 仍未接入。）

证据：[phase12_report.json](evidence/phase12_report.json)（37/37 checks）· [phase12_contact_sheet.png](evidence/phase12_contact_sheet.png) · [Phase 1.2 样例导出](../exports/mediastudio_phase12_multitrack_demo.mp4)

![Phase 1.2 canonical multi-track contact sheet](evidence/phase12_contact_sheet.png)

## 1. 编译边界

```text
canonical Project (JSON dataclasses, no MLT imports)
        │ project.validate(check_files=True, base_dir=...)
        │ sequence = explicit id / active_sequence_id / single sequence
        ▼
MltProjectCompiler.compile()                         ← caller/worker thread owns everything
  Profile(width,height,fraerate,progressive,SAR,DAR)
  Tractor
    ├─ Playlist audio track(s)  hide=1 (video hidden; audio visible)
    ├─ Playlist color:black     hide=2 (synthetic video-only background)
    └─ Playlist video track(s)  hide=2 (embedded audio hidden)
  MLT mix transitions for extra audio tracks (always_active, additive)
        ▼
MltProjectSession { info: CompiledProjectInfo, render(), export(), close() }
        ▼
MltProjectEngine (queue + single worker thread; play/pause/stop/seek/export)
```

`MltProjectCompiler` 只在真正 `compile()` 时从锁定的运行时布局导入/初始化 `mlt7`；`core.project` 仍然不依赖 MLT/Qt。`CompiledProjectInfo` 是可 JSON 序列化的纯数据映射，不是 MLT 对象，也不成为项目真源。

```python
from pathlib import Path
from mediastudio.core.project import Project
from mediastudio.engines.mlt import MltProjectCompiler

path = Path("docs/project-model.example.json")
project = Project.load(path, check_files=True)
session = MltProjectCompiler().compile(project, base_dir=path.parent)
try:
    frame = session.render(60)                 # 960x540 RGBA FramePacket by default
    session.export("out.mp4")                  # H.264 + AAC, atomic publish
finally:
    session.close()
```

相对素材路径按 `base_dir`（通常为项目 JSON 所在目录）解析；不传时按当前工作目录。引擎的 `start(project, base_dir=...)` 同样支持。

## 2. 轨道映射与合成优先级

canonical 模型不改字段；编译时按以下规则生成 MLT tracks：

| MLT track 顺序 | 来源 | `hide` | 作用 |
|---|---|---|---|
| `0 .. A-1` | canonical 中 **enabled 且 clips 非空**的 audio tracks，保持它们彼此的相对顺序 | `1` | 仅音频。第 1 条是 MLT mix bus（`a_track=0`） |
| `A` | 合成的 `color:black` Playlist，裁剪到 `sequence.duration_frames` | `2` | 仅视频；保证空隙/全部禁用时输出黑色而不是 MLT 测试白卡 |
| `A+1 .. A+V` | canonical 中 enabled 且 clips 非空的 video tracks，保持顺序 | `2` | 仅视频；**越靠后越在上层**，最高 active video 层覆盖下层 |

`CompiledProjectInfo.tracks` 给出每个 canonical Track 的 `mlt_track_index` 与 clip IDs；`background_track_index` 指向合成黑底；`disabled_or_empty_track_ids` 记录被跳过的 canonical 轨道。`locked` 是未来编辑锁，不影响渲染；`enabled=False` 的轨道不贡献视频/音频。

**层顺序的 canonical 语义（Phase 1.2 起）**：对 `sequence.tracks` 中筛选出的 video tracks，列表中靠前 = 下层，靠后 = 上层，即 V1 → V2 → V3 的自然叠放。Audio tracks 与 video tracks 分别编译，不受彼此列表位置影响。`Track.kind` 决定贡献：**video track 即使引用带音频的资产也只贡献视频；audio track 只贡献音频**（`hide` 位分别隐藏）。

三层验收（真实 30 fps、1280×720 sequence）：

| 时间线帧 | V1 base | V2 blue | V3 green | 输出（中心像素实测） |
|---|---|---|---|---|
| 0–29 | 全程 | 未开始 | 未开始 | V1 底层（深蓝渐变） |
| 30–59 | 全程 | `[30,150)` active | 未开始 | V2 opaque 全帧覆盖 → 蓝色 |
| 60–119 | 全程 | active | `[60,120)` active | V3 在最高层 → 绿色 |
| 120–149 | 全程 | active | 已结束 | 露出下层 active 的 V2 → 蓝色 |
| 150–239 | 全程 | 已结束 | 已结束 | 回到底层 V1 |

这验证的是 opaque 多视频层优先级/空隙回退，不是 alpha 混合、逐轨透明度或几何变换（这些尚无模型字段，见限制）。

## 3. Clip → Producer/Playlist：整数帧不被改写

每个 canonical Clip 独立创建一个 `mlt.Producer(profile, resolved_asset_path)`，然后：

1. 校验 producer 有效、文件存在；读取 `producer.get_length()`（资产原生帧数）并与 `MediaAsset.duration_frames` 比对，不一致抛 `ProjectCompileError("metadata mismatch…")`，不静默截断或越界。
2. 若有前置空隙 `gap = clip.timeline_start - cursor > 0`，调用 `playlist.blank(gap - 1)`（MLT blank 的 out 为 inclusive），让时间线游标落在正确 Sequence 帧。
3. `playlist.append(producer, clip.source_in, clip.source_out - 1)`：MLT 的 in/out inclusive；canonical `source_out` exclusive，所以传 `out-1`。Producer native frame 60 就对应 canonical `source_in=60`，不发生时间拉伸或 fps 换算。
4. 同一 track 的 canonical `timeline_start` 排序/不重叠已由模型验证；不需要 MLT 排序。
5. `Tractor.get_playtime()` 必须等于 canonical `sequence.duration_frames`，否则编译失败。

专门测试：`timeline_start=10, source_in=60, source_out=120` 的片段在第 10 帧与整条素材第 60 帧 **RGBA 逐字节相等**；第 69 帧等于源第 119 帧；第 0–9 帧是黑底；右端点不再显示。这直接锁住 Phase 1.1 的“源坐标/时间线坐标分开 + 半开区间”语义。

## 4. 音频：原生 MLT 解码与加法混音

v1 模型没有 volume/pan/mute 字段。Phase 1.2 对 enabled、非空 audio tracks 的语义是：

- 各 audio track 的 Playlist `hide=1`（视频隐藏，音频可见）；视频轨和黑底的 `hide=2`，因此资产内嵌音轨不会因放在 video track 而泄漏进输出。
- A=0：没有活动 audio track，预览无音频；导出明确 `an=1`，输出无音频流。
- A=1：直接使用该 audio track 的音频，不加混音 transition。
- A≥2：对 MLT track `1..A-1` 各创建一个原生 `mix` transition，`a_track=0`, `b_track=i`, 参数 `always_active=1`, `sum=1`, `accepts_blanks=1`。每条额外轨叠加到第 0 条 mix bus，逐层形成多轨和。`sum=1` 是线性样本相加、不自动减半；当前无音量/限幅控制，多个满幅素材可能削波，生产音量/防削波将在后续加入。

两音轨实测（导出 MP4 → ffmpeg 解码 f32le → 48 kHz stereo；100 ms Hann 窗 FFT 单通道）：

| 时间 | 活动音频轨 | 440 Hz bin | 660 Hz bin | 单窗峰值 |
|---|---|---|---|---|
| 0.25 s / 0.75 s | A1 440 Hz | ≈37.3 | 0.0 | ≈0.032 |
| 1.25 / 2.0 / 3.0 / 4.0 / 4.8 s | A1 + A2 同时 | ≈37.3 | ≈37.3 | ≈0.060 |
| 5.25 / 6.0 / 7.5 s | A2 已结束，A1 | ≈37.3 | 0.0 | ≈0.031 |

A1 从序列 `[0,240)` 播放 440 Hz；A2 从 `[30,150)` 播放 660 Hz。重叠区同时出现两个频率、峰值/ RMS 明显高于独奏区，结束后回到单 440 Hz。三条音轨（两条 440 + 一条 660）还验证了连续两个 mix transition：额外 440 段的 440 bin 约翻倍而 660 保持，证明叠加可链式扩展。AAC 是有损编码，幅度/窗口数值不要求逐位固定，只用频率存在性与明显增益关系判定；`phase12_report.json` 保存该次测量值。

> 实时音频监听（声卡播放）尚未实现。Phase 1.2 的预览是视频帧拉取；音频通过同一编译图由 MLT 解码、混合并写入导出 MP4。不要把这描述成已经有声音的播放器。

## 5. 导出与线程状态

`MltProjectSession.export(output_path)` 与 Phase 0 一样只在单个 worker 调用者线程中同步执行：

- 只接受 `.mp4`；先写同目录隐藏 partial，成功后 `os.replace` 原子发布，失败清理 partial，不把旧同名文件当成功。
- 视频：`libx264`, `preset=veryfast`, `crf=20`, `pix_fmt=yuv420p`, `movflags=+faststart`, `real_time=-1`，profile 来自 canonical Sequence（1280×720@30 验收文件 240 帧）。
- 有活动 audio tracks：`acodec=aac`, `ab=192k`, `ar=sequence.audio_sample_rate`；验收文件为 AAC stereo 48 kHz，容器时长 8.000 s。
- **关键状态复位**：MLT preview 拉到 sequence 末帧或上一次 export 结束后，tractor 的 playback speed 可能停在 0；若直接 `seek(0)` 再导出会生成空容器。export 在 rewind 前显式 `tractor.set_speed(1.0)`。回归覆盖“先随机 Seek/拉到 239，再导出”和“同一 session 连续导出第二次”。这修的是新 compiler session；legacy Phase 0 adapter 不改。
- `MltProjectEngine` 把 compile/render/export 都放在 worker 线程：`start/play/pause/stop/seek/export_video` 立即返回；监听回调沿用 `on_frame`, `on_state_changed(PlaybackState, position)`, `on_export_finished(ExportResult)`, `on_engine_error`，加载回调是 `on_composition_loaded(CompiledProjectInfo)`（不是 Phase 0 的 `CompositionInfo`）。导出一完成恢复导出前预览位置/暂停态，错误不会杀死 worker，可再用合法 canonical project `start()` 恢复。
- 播放器用墙钟节拍拉整帧预览（最高预览宽 960，保持比例且高取偶），支持暂停、停止归零、播放中 Seek、末帧自动暂停；没有实时音频输出。`update_overlay()` 在规范引擎上明确 `NotImplementedError`——旧 Phase 0 的五滑块 PIP 仍只属于 legacy 场景，没有伪装成 canonical 能力。

## 6. 明确未实现 / 后续

- Phase 1.2 当时**没有** React/TS/Canvas 时间轴 UI、Python↔浏览器模型同步、撤销/重做、拖拽/裁切命令层；其中只读时间轴/WebChannel 快照现已由 [Phase 1.3.1](phase13-timeline-ui.md) 接上，编辑命令层仍未做。
- 没有 real-time audio monitoring、音轨增益/静音/pan、音频淡化、音频波形采样级切分；当前只有整帧级轨道开关与 MLT 加法混音。
- 没有把 canonical `Transition` 编译成效果、交叉淡化或缩短时长；它们仍只是被验证的预留描述，`info.ignored_transition_ids` 明示未参与渲染。
- 没有逐轨 opacity/transform/PIP、alpha 混合、混合帧率/VFR/变速/时间重映射；模型 v1 的 CFR 同帧率约束与 Phase 1.1 一致。
- 旧 Phase 0 `MltMediaEngine` / `MltCompositionSession` / PySide6 窗口仍读 `phase0_scenario.ProjectModel`，继续由原 22 项测试保护。新 `MltProjectEngine` 是独立规范后端；不是 UI 已切换到新引擎。旧路径保留正是为了不改变已验证的媒体回归。

## 7. 验收与复现

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe scripts\make_phase12_fixtures.py
.\.venv\Scripts\python.exe scripts\verify_phase12.py
.\scripts\run_tests.cmd -q
```

`verify_phase12.py` 是真实 MLT + ffmpeg/ffprobe 验收，不 mock：37/37 checks，包括 16 个分层/间隙时间点、50 次随机/非单调 Seek RGBA、完整 H.264/AAC 导出、音频 10 个窗口的频率/幅度、新引擎异步播放/暂停/Seek 6 点、EOF Seek 后导出与预览恢复。产物：

- 导出：`exports/mediastudio_phase12_multitrack_demo.mp4`，**633,836 bytes**，SHA-256 `63b65564901e3c2f2e1a6da340fe6a941fb59c7c828bb3c7a7aba99508c3657d`；H.264 1280×720 / 30 fps / 240 帧 + AAC 48 kHz stereo；8.000 s。
- 证据报告：[phase12_report.json](evidence/phase12_report.json)，记录全部 check 名称、帧中心 RGB、音频 FFT 幅度、ffprobe、耗时与引擎状态。
- 联系表：[phase12_contact_sheet.png](evidence/phase12_contact_sheet.png)，由 canonical 编译图第 0/45/75/135/180/239 帧真实 RGBA 生成。
- 完整 pytest 结果见 [pytest-summary.txt](evidence/pytest-summary.txt)：Phase 1.1 原有 51 项 + Phase 1.2 新增编译器/引擎测试全部通过；版本锁门禁仍 exit 0、7.42.0、8 哈希。
