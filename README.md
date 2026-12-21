# MediaStudio — Phase 1.1：剪辑项目模型与时间语义

> **当前交付：规范项目数据模型落地。** `Project / MediaAsset / Sequence / Track / Clip / Transition` 已实现为独立于 MLT 的 Python 数据模型，JSON 是唯一项目真源，时间统一为零基整数帧。**本阶段没有画 React 时间轴，也没有让新模型驱动 MLT**；Phase 0 的锁定运行时、PySide6 验证窗口与 7/7 媒体验收原样保留。

完整字段与规则：[docs/project-model.md](docs/project-model.md) · 可读样例：[docs/project-model.example.json](docs/project-model.example.json) · 模型实现：[src/mediastudio/core/project.py](src/mediastudio/core/project.py)

## Phase 1.1 已确定的模型

| 对象 | 职责 | 核心字段（完整定义见契约文档） |
|---|---|---|
| `Project` | 项目根文档、配置、素材库、序列集合 | `schema="mediastudio.project"`, `schema_version=1`, `id`, `name`, `settings`, `media_assets`, `sequences`, `active_sequence_id` |
| `ProjectSettings` | 新建序列默认规格 | `width=1280`, `height=720`, `frame_rate=30/1`, `audio_sample_rate=48000` |
| `MediaAsset` | 素材库中的 CFR 原始素材信息 | `id`, `name`, `path`, `duration_frames`, `frame_rate`, `width`, `height`, `has_audio` |
| `Sequence` | 一条独立剪辑时间线及其时间基准 | `id`, `name`, `frame_rate`, `width`, `height`, `audio_sample_rate`, `tracks`, `transitions`；`duration_frames` 由内容派生 |
| `Track` | 视频轨或音频轨 | `id`, `name`, `kind`（`video`/`audio`）, `clips`（有序不重叠）, `enabled`, `locked` |
| `Clip` | 素材片段在时间线上的位置 + 源素材入出点 | `id`, `asset_id`, `name`, `timeline_start`, `source_in`, `source_out` |
| `Transition` | 相邻片段间转场的预留结构 | `id`, `kind`, `from_clip_id`, `to_clip_id`, `duration_frames`；只校验/持久化，不渲染 |

**时间语义（v1 冻结）**

- 全部用整数帧 + 有理数 `FrameRate(num, den)`（约分；如 `30000/1001`）；秒数用 `Fraction` 精确派生，不持久化浮点秒。
- 所有区间零基、左闭右开 `[start, end)`；`source_out` 是排他的。素材帧索引 `0..duration_frames-1`。
- **两套坐标轴分开记录**：`timeline_start` 是 Sequence 帧坐标；`source_in/source_out` 是素材原生帧坐标。例：`timeline_start=15, source_in=30, source_out=90` 表示“取源帧 30–89（60 帧），从序列帧 15 开始，占据序列 `[15,75)`”。
- v1 CFR MVP：要求 `asset.frame_rate == sequence.frame_rate` 且 1× 恒定速度；因此 `来源长度 = source_out - source_in = 时间线长度 (timeline_end - timeline_start)`。不同帧率不会偷偷取整，直接 `frame_rate_mismatch`；VFR/变速/混合帧率留给后续 schema。
- `Sequence.duration_frames` 是派生属性：所有轨道最大 `clip.timeline_end`，空序列为 0；不存冗余 duration。播放头/缩放/滚动是未来 UI/session 状态，不进 Project。
- 同一 Track 的 clips 必须按 `timeline_start` 升序且不重叠，允许间隙和首尾相邻（`next.start >= prev.end`）。移动只改 `timeline_start`；左裁改 `timeline_start` + `source_in`；右裁只改 `source_out`。
- 初始模板为一个视频轨 V1 + 可叠加 V2，模型本身支持任意数量/顺序的视频轨与音频轨。audio track 的 clip 必须引用 `has_audio=true` 的素材（纯音频资产/真实音频混音不在本轮）。
- 严格 JSON：缺失/未知字段、把帧写成 `1.5`、错误 `schema`、未来版本号均拒绝；legacy Phase 0 JSON 缺 `schema:"mediastudio.project"` 不会被误读。UTF-8、2 空格缩进、末尾换行，可确定性往返。
- `check_files=True` 才访问文件系统（相对路径以项目 JSON 所在目录为基准）；默认纯数据校验不依赖素材文件，方便跨机器/测试。
- 所有实体 ID 项目内全局唯一且不透明，新建自动带前缀 UUID；JSON 读入保留原 ID。
- `Transition` 仅预留：`from/to` 必须同轨、不同、相邻；`duration_frames>=0`（0=仅保留关系）；不改变时长、不进 MLT 图。

**为什么这样定**：整数帧 + 有理数帧率避免浮点时间累计误差；半开区间消除“出点是否包含”的经典 off-by-one；把素材坐标与时间线坐标分开，后续做裁切/移动/变速/重映射才有清晰落点；CFR 同帧率约束让 MVP 不暗藏取整策略；JSON schema 版本化避免未来升级时让旧文件被误解析。完整字段表、移动/裁切算例、不变量和扩展边界在 [project-model.md](docs/project-model.md)。

样例 JSON（已入库，并由测试 `Project.load(..., check_files=True)` 验证）：

```powershell
.\.venv\Scripts\python.exe scripts\make_project_example.py
# wrote docs/project-model.example.json; derived duration_frames=240
```

## 本阶段代码变化

- `core/project.py` 现在是规范项目模型（仅标准库，不导入 MLT/Qt；独立子进程测试验证）。
- Phase 0 的固定两层工作台输入移到 [core/phase0_scenario.py](src/mediastudio/core/phase0_scenario.py)：`ProjectModel(primary, overlay, ...)` 与 `OverlaySettings` 是 **legacy preview scenario**，不是新项目格式；`core/project.py` 只在末尾兼容 re-export。原 `app.py`/MLT adapter/PySide6 UI 改为直接引用 legacy 模块，因此媒体路径没变。
- 新模型**尚未**接入 MLT 适配器；规范 `Project/Sequence → MLT 多轨图` 的编译器、React+TypeScript+Canvas 时间轴与命令/撤销系统是后续工作。本阶段严格遵守“不急着画时间轴、不扩整个剪辑器”。

## 现在能跑什么

```powershell
# 模型契约 + Phase 0 媒体回归：当前全量 51 项通过
.\scripts\run_tests.cmd

# Phase 0.1 版本/哈希门禁仍然严格（应输出 OK，全 7.42.0）
.\.venv\Scripts\python.exe scripts\check_mlt.py

# 已有 PySide6 Phase 0 工作台（仍是固定 V1/V2 legacy 场景）
.\scripts\run_app.cmd
.\scripts\run_app.cmd --single

# 可选：重新生成 Phase 0 媒体验收证据（当前模型变更未触碰 MLT 路径）
.\.venv\Scripts\python.exe scripts\verify_phase0.py --native
```

测试结构（**51 passed in 30.52s**）：

- **29 项 Phase 1.1 契约测试**（[tests/test_project_model.py](tests/test_project_model.py)）：有理数 FrameRate 精确性/非法值；完整项目 JSON 确定性往返；时长/区间/派生；移动与左右裁切的字段语义；可选文件检查与相对路径；legacy/schema/版本/浮点/缺字段/未知字段拒绝；22 种非法状态（重复 ID、未知素材、源越界、负位置、轨道重叠/乱序、帧率不匹配、audio 轨无音频、重复轨道、非法序列规格、转场引用/跨轨/不相邻/超长/重复等）；导入模型不加载 MLT/Qt；入库样例可读且素材可解析。
- **22 项 Phase 0/0.1 回归测试**：legacy 模型 4 + runtime 3 + composition 8 + engine 4 + GUI 3，全部在锁定的 MLT 7.42.0 栈上继续通过。像素级合成、原生窗口播放、162 次 Seek、导出 240 帧等行为没有因模型拆分而回归。

## Phase 0.1 版本锁仍有效

- MLT binding / runtime API / manifest / `melt.exe` 全为 **7.42.0**，原生包 `mingw-w64-ucrt-x86_64-mlt 7.42.0-3`；8 个关键产物 SHA-256 全部校验。
- 证据仍在 [docs/evidence/phase0_report.json](docs/evidence/phase0_report.json)、[docs/evidence/runtime-manifest-7.42.0.json](docs/evidence/runtime-manifest-7.42.0.json)、[docs/evidence/version-lock-negative-checks.txt](docs/evidence/version-lock-negative-checks.txt)；原生窗口截图中运行时面板仍显示 MLT 7.42.0 + 绑定 7.42.0。
- 构建/版本锁细节在 [docs/environment.md](docs/environment.md)；线程、MLT 图、导出、生命周期在 [docs/architecture.md](docs/architecture.md)。

## 当前明确没做

- **没有** React / TypeScript / Canvas 代码、时间轴 UI、播放头、片段拖动/裁切交互、与 Python 的实时同步。
- **没有**用规范 Project 驱动 MLT：`MltCompositionSession` 仍读 legacy `ProjectModel`；新模型只是未来渲染器和编辑器的数据契约。
- **没有**真实多轨合成/音频混音/导出驱动、转场渲染、变速/VFR/混合帧率 conform、纯音频资产、撤销重做/Ripple 等；`Transition` 只是预留结构。
- Phase 0 的 CPU `affine` 合成、MP4 无音轨、固定 1280×720@30 默认规格等媒体限制不变；MSYS2 打包运行时 + 本地同源绑定仍不是上游官方 Windows Python 安装器。

## 后续边界

下一步建议二选一并分别立边界：**A.** 先把规范 `Project/Sequence` 编译为 MLT 多轨图（验证渲染侧从模型读真源）；**B.** 或在字段契约冻结后做 React+TS+Canvas 时间轴（先展示/选择/拖动/裁切/缩放/滚动 + Python 同步，再驱动 MLT）。无论哪条，UI 只能通过应用命令修改模型并重新校验，不能直接碰 MLT 对象或 MLT XML。

## 许可

仓库暂未添加 `LICENSE`，待依赖与发布策略确定后再选。MLT（LGPL）、MSYS2 打包组件、FFmpeg、PySide6、SWIG 等仍遵循各自许可证；大型运行时二进制不随仓库分发。
