# MediaStudio Phase 1.1 — 剪辑项目模型与时间语义契约（v1）

状态：**v1 契约已实现并由测试约束；Phase 1.2 已将它接到 MLT；Phase 1.3.1 已将它送到 React Canvas 只读时间轴**。代码在 [`src/mediastudio/core/project.py`](../src/mediastudio/core/project.py)，可读样例在 [`docs/project-model.example.json`](project-model.example.json)，可重定位的产品演示项目在 [`samples/phase12/phase12_demo.project.json`](../samples/phase12/phase12_demo.project.json)。Phase 1.1 本身只定义/验证数据模型；后续 [Phase 1.2 编译器](phase12-mlt-compiler.md)直接消费规范 Project/Sequence 生成多视频轨/音频轨图；[Phase 1.3.1 React 时间轴](phase13-timeline-ui.md) 通过 Qt WebChannel 接收原样规范 JSON，准确画出轨道/Clip/整数帧/播放头，并从同一规范 Project 渲染真实预览帧。旧 Phase 0 PIP 工作台仍读 legacy scenario；新时间轴仍是**只读**，未实现选择/拖动/裁切/撤销或写回。

## 1. 三个不可破坏的原则

1. **JSON 是项目数据真源，MLT 只是后端。** `core.project` 只依赖 Python 标准库；独立子进程测试确认导入它不会加载 `mlt7` 或 `PySide6`。MLT XML 不会写入项目 JSON。
2. **时间是整数帧。** 所有位置、长度、素材入出点都是整数帧；帧率是有理数 `FrameRate(num, den)`（例如 `30000/1001`），不把浮点秒或毫秒时间戳存进模型。需要秒时用 `frames * den / num` 的精确 `Fraction` 派生。
3. **CFR MVP，不偷渡复杂语义。** v1 仅支持常数帧率、速度 1×、无 VFR、无时间重映射。尚未定义的扩展不塞进字段里。

## 2. 对象关系

```mermaid
flowchart TD
    P[Project] --> S[ProjectSettings 默认规格]
    P --> A[MediaAsset 素材库]
    P --> Q[Sequence 序列集合]
    P --> AS[active_sequence_id]
    Q --> T1[Track / kind=video]
    Q --> T2[Track / kind=audio]
    Q --> X[Transition 预留列表]
    T1 --> C1[Clip]
    T1 --> C2[Clip]
    T2 --> C3[Clip]
    C1 --> A
    C2 --> A
    C3 --> A
    X -. from_clip_id / to_clip_id .-> C1
    X -.-> C2
```

Python dataclass 名称：`Project`、`ProjectSettings`、`MediaAsset`、`Sequence`、`Track`、`TrackKind`、`Clip`、`Transition`、`FrameRate`。

## 3. 字段定义

所有对象序列化时写出**全部字段**；未知字段、缺失字段、错误类型（含把帧数写成 `1.0`）都会被严格拒绝，避免静默丢数据。

### 3.1 `FrameRate`（不可变值对象）

| 字段 | 类型 | 含义 |
|---|---|---|
| `num` | `int > 0` | 帧率分子 |
| `den` | `int > 0` | 帧率分母，默认 `1` |

构造时以 GCD 约分：`FrameRate(60, 2) == FrameRate(30, 1)`。`seconds_for_frames(n) -> Fraction(n * den, num)`；`fps` 浮点仅用于显示/近似观测，不参与持久化计算。

### 3.2 `ProjectSettings`（不可变默认模板）

| 字段 | 类型 / 默认 | 含义 |
|---|---|---|
| `width` | `int = 1280` | 新建序列默认宽（正偶数） |
| `height` | `int = 720` | 新建序列默认高（正偶数） |
| `frame_rate` | `FrameRate = 30/1` | 新建序列默认时间基准 |
| `audio_sample_rate` | `int = 48000` | 新建序列默认音频采样率（正数） |

它是创建新 `Sequence` 时的默认值；每个 `Sequence` 自己保存实际格式，不会被项目默认值隐式改写。

### 3.3 `MediaAsset`（不可变素材库条目）

| 字段 | 类型 | 含义 / 约束 |
|---|---|---|
| `id` | `str` | 稳定不透明 ID（生成时为 `asset_<uuid>`），项目内全局唯一 |
| `name` | non-empty `str` | 展示名 |
| `path` | non-empty `str` | 素材路径；纯模型校验不强制存在，`check_files=True` 时才检查；相对路径相对项目文件目录解析 |
| `duration_frames` | `int > 0` | 素材在自身原生 CFR 帧网格上的总帧数；合法帧索引 `0 .. duration_frames-1` |
| `frame_rate` | `FrameRate` | 素材自身原生帧率 |
| `width` / `height` | `int > 0` | 源视频像素尺寸（源允许奇数；序列导出规格要求偶数） |
| `has_audio` | `bool=False` | 是否带可用的音频流；v1 的 audio Track 只能引用 `has_audio=true` 的资产 |

`duration_seconds` 是派生属性，不持久化。v1 的素材是**视频承载的 CFR 素材**（可带音频）；纯音频资产、图片/静帧、VFR 后续扩展。

### 3.4 `Clip`（时间线片段）

| 字段 | 类型 | 含义 / 约束 |
|---|---|---|
| `id` | `str` | 稳定不透明 ID（生成时为 `clip_<uuid>`），项目内全局唯一 |
| `asset_id` | `str` | 必须引用本项目存在的 `MediaAsset.id` |
| `name` | `str = ""` | 可选的片段展示名（允许空） |
| `timeline_start` | `int >= 0` | **Sequence 帧坐标**中的零基起点（含） |
| `source_in` | `int >= 0` | **素材原生帧坐标**中的入点（含）；`0 <= source_in` |
| `source_out` | `int > source_in` | **素材原生帧坐标**中的出点（**不含**）；`source_out <= asset.duration_frames` |

派生属性（不持久化）：

- `source_duration_frames = source_out - source_in`
- `timeline_end = timeline_start + source_duration_frames`（v1 同帧率、1×速度下成立）

Clip 不存 `track_id`：它由所属 `Track.clips` 的归属确定；也不要让一个 Clip 同时出现在两条轨。

### 3.5 `Track`

| 字段 | 类型 / 默认 | 含义 / 约束 |
|---|---|---|
| `kind` | `TrackKind.VIDEO` 或 `TrackKind.AUDIO` | JSON 为 `"video"` / `"audio"`；模型内是 `StrEnum` 风格枚举 |
| `id` | `str` | 稳定不透明 ID（`track_<uuid>`），项目内全局唯一 |
| `name` | non-empty `str` | 展示名，如 `V1`、`A1` |
| `clips` | `list[Clip]` | 必须按 `timeline_start` 升序、同一轨内互不重叠；允许间隙与相邻 |
| `enabled` | `bool = True` | Phase 1.2 编译器会跳过 `enabled=False` 的轨道（不贡献视频/音频；不影响派生时长） |
| `locked` | `bool = False` | 为未来锁定编辑预留；Phase 1.2 只存储/校验，不阻止编译 |

`Sequence.tracks` 保留项目定义顺序。**Phase 1.2 编译器对 video tracks 按该相对顺序叠放：靠前 = 下层，靠后 = 上层**（如 `[V1,V2,V3]` 中 V3 在最上）；audio tracks 单独按自己的相对顺序进入混音图，与 video tracks 穿插位置无关。视频轨只贡献视频，音频轨只贡献音频；音频轨的 Clip 必须满足 `asset.has_audio=True`。

### 3.6 `Sequence`

| 字段 | 类型 / 默认 | 含义 / 约束 |
|---|---|---|
| `id` | `str` | `sequence_<uuid>`，项目内全局唯一 |
| `name` | non-empty `str` | 序列名 |
| `frame_rate` | `FrameRate = 30/1` | **本序列唯一时间基准**；位置/长度均以它的帧为单位 |
| `width` / `height` | `int = 1280/720` | 序列画布，正偶数 |
| `audio_sample_rate` | `int = 48000` | 音频工程采样率，正整数；v1 音频轨仍按序列整数帧定位，不做采样级切分 |
| `tracks` | `list[Track]` | 轨道有序列表，可含视频/音频轨；可为空 |
| `transitions` | `list[Transition]` | 转场占位列表；可为空 |

`duration_frames` 是**派生属性**，不存冗余字段：`max(clip.timeline_end for all tracks)`；空序列为 `0`。这避免“改了片段忘了更新序列长度”的双写不一致。末尾空白若未来作为编辑需要，应通过显式设计（如标记/输出范围）加入，而不是偷塞空 Clip。

### 3.7 `Transition`（仅预留，不渲染）

| 字段 | 类型 / 默认 | 含义 / 约束 |
|---|---|---|
| `from_clip_id` / `to_clip_id` | `str` | 必须引用同一 Sequence 中**同一 Track 的两个不同相邻 Clip**；`from.timeline_end == to.timeline_start` |
| `kind` | non-empty `str = "dissolve"` | 不透明效果标识；本阶段不解释/不渲染 |
| `duration_frames` | `int >= 0` = 0 | Sequence 帧坐标中的名义重叠帧数；0 表示“仅保留关系/尚未配置”；正值不得超过较短相邻 Clip 的源长度 |
| `id` | `str` | `transition_<uuid>`，项目内全局唯一 |

同一 `(from_clip_id, to_clip_id)` 不能重复声明。**Phase 1.1 只做关系/范围校验和 JSON 往返；Phase 1.2 编译器也显式忽略这些预留描述（`CompiledProjectInfo.ignored_transition_ids`），不改变时间线时长、不声称转场已支持。** 效果参数、渲染、音频交叉淡化等留给后续 schema 迁移。

### 3.8 `Project`（根文档）

| 字段 | 类型 / 默认 | 含义 / 约束 |
|---|---|---|
| `schema` | 常量 `"mediastudio.project"` | 与 Phase 0 legacy JSON 区分；缺失/不同即 `ProjectFormatError` |
| `schema_version` | `int = 1` | 当前读取器只接受 1；其他值报“不支持”而不是猜测 |
| `id` | `str` | `project_<uuid>`；项目内所有实体 ID（含资产/序列/轨道/片段/转场）全局唯一 |
| `name` | non-empty `str` | 项目名 |
| `settings` | `ProjectSettings` | 新序列默认规格 |
| `media_assets` | `list[MediaAsset]` | 素材库，可为空，按项目定义顺序保存 |
| `sequences` | `list[Sequence]` | 序列集合，可为空/多个，各自独立时间基准 |
| `active_sequence_id` | `str | None` | `None` 或必须引用存在的 Sequence |

项目内可有多条 Sequence（如不同剪法/不同帧率），互不共享轨道状态；素材库在项目级共享。`media_assets` / `sequences` 用有序列表而非字典，保证 JSON diff 与展示顺序稳定；查找用 `get_asset(id)` / `get_sequence(id)`。

完整样例：[project-model.example.json](project-model.example.json)，由 [`scripts/make_project_example.py`](../scripts/make_project_example.py) 生成。样例的 A1 引用真实带 AAC 440 Hz 的 [`samples/phase12/a1_blue_440.mp4`](../samples/phase12/a1_blue_440.mp4)（`has_audio=true`），V1/V2 为静音合成画面；`asset_v2.duration_frames=240` 与真实文件一致，因此样例可由 Phase 1.2 编译器直接加载、校验并导出。Phase 1.2 的验收用另一套含 440 Hz 蓝画面与 660 Hz 绿画面的三视频轨/两音轨项目，见 [phase12-mlt-compiler.md](phase12-mlt-compiler.md)。

## 4. 时间语义：零基、半开区间、两条坐标轴

### 4.1 区间约定

**所有范围都是零基、左闭右开 `[start, end)`。** 一个 120 帧的素材 `duration_frames=120` 有帧索引 `0..119`；`source_in=0, source_out=120` 恰好取完。相邻 Clip `A=[0,120)`、`B=[120,240)` 不重叠，`120` 是合法边界位置；播放头 `position` 可落在 `0..sequence.duration_frames`（结束时等于 duration），具体播放头是 UI/session 的瞬时状态，不写进 Project。

帧区间与整数秒例子（`30/1`）：

| 字段 | 值 | 解释 |
|---|---|---|
| clip 的 `source_in..source_out` | `30..90` | 取素材帧 30–89，共 60 帧 = 2 秒 |
| clip 的 `timeline_start` | `15` | 从序列第 15 帧开始出现 |
| clip 的 `timeline_end` | `75`（派生） | 覆盖序列帧 15–74；`[15,75)` |

### 4.2 两套帧坐标不要混

```text
素材原生帧网格 (MediaAsset.frame_rate)        Sequence 帧网格 (Sequence.frame_rate)
index:  0 ... source_in ... source_out ... duration-1        index: 0 ... timeline_start ... timeline_end ... duration-1
                └──── 被使用的源范围 [in,out) ────┘                  └── Clip 在时间线的占位 [start,end) ──┘
```

- `source_in` / `source_out` 属于**源素材**；它们表示取原始媒体的哪一段，不随片段在时间线上拖动而改变。
- `timeline_start` 属于**序列**；表示该段在时间线上何时开始，不随源素材从哪个入点开始而自动改变。
- v1 的验证器要求 `asset.frame_rate == sequence.frame_rate`（按约分后的有理数比较）。因此没有重采样/取整隐藏规则，1 个源帧严格对应 1 个时间线帧，Clip 的时间线长度才可由源范围直接派生。`frame_rate_mismatch` 会明确报错；**不同帧率混剪不是已支持功能**。
- 帧率不同（例如 30000/1001）时也不转换成浮点/微秒比较；用 `Fraction`。整数帧只保证帧边界精度，不声称音频采样级精度。

### 4.3 移动与裁切在字段上的含义

假设原 Clip：`timeline_start=0, source_in=0, source_out=120`（持续 120 帧，覆盖 `[0,120)`）。

| 操作 | 改什么 | 结果 / 说明 |
|---|---|---|
| 向右移动 50 帧 | 仅 `timeline_start: 0 → 50` | 源入出点不变；覆盖 `[50,170)` |
| 左侧裁掉 10 帧（原地裁，不挪动右边缘） | `source_in: 0→10` 且 `timeline_start: 0→10` | 源范围变 `[10,120)`，持续 110 帧，覆盖 `[10,120)`；`source_out` 不变。若只改 `source_in` 不改位置，相当于同一源区间从更早时间开始播放（会延长右边缘），那是另一种编辑意图，不能混淆。 |
| 右侧裁掉 30 帧 | 仅 `source_out: 120→90` | 源范围 `[0,90)`，持续 90 帧，覆盖 `[0,90)`；位置与 `source_in` 不变。 |

Phase 1.1 提供的是**可表示、可校验的数据字段**；上面的移动/裁切是字段语义示例，不等于已经实现编辑命令或 Ripple/滚动编辑。将来 TimeLine UI 必须只通过应用层命令修改这些字段并重新校验。

## 5. 不变量（`Project.issues()` / `validate()`）

`validate()` 收集全部问题后抛 `ProjectValidationError`（`issues` 元组）；`issues()` 返回字符串列表便于 UI 定位。关键规则（均有自动化测试）：

- 项目/资产/序列/轨道/片段/转场 ID 非空、全局唯一；所有引用存在。
- `schema`、`schema_version`、未知/缺失字段、严格 JSON 类型（比 `1` 写成 `1.0` 更严格）。
- 工程/序列分辨率正偶数；帧率正有理数；采样率正整数。
- 每个 Asset：名称/路径/尺寸/时长/帧率有效；`has_audio` 为布尔。
- 每个 Clip：`timeline_start>=0`；`0<=source_in<source_out<=asset.duration_frames`；引用资产帧率等于所属 Sequence；同一 Track 上按起点升序且 `next.start >= prev.timeline_end`；音频轨引用 `has_audio=true`。
- Transition：引用同序列存在 Clip；同一 Track 相邻且不同；名义帧数非负且不超过相邻较短 Clip；无重复 pair。
- `active_sequence_id` 为 `None` 或存在。
- 可选 `check_files=True, base_dir=...` 才访问文件系统检查素材文件；默认纯数据校验不依赖文件存在，可跨机器打开/测试；相对路径以项目文件目录为基准。`Project.load(..., check_files=True)` 自动用 JSON 所在目录。

稳定错误码/前缀包括：`duplicate_id`、`frame_rate_mismatch`、`audio_track_without_audio`、`clip_overlap`、`clip_order`、`transition_not_adjacent`、`transition_track`、`transition_duration…`、`media_missing` 等；消息带 JSON 位置，便于未来 UI 把错误映射回字段。

## 6. JSON 格式、版本与迁移

根对象形状（严格）：

```json
{
  "schema": "mediastudio.project",
  "schema_version": 1,
  "id": "project_<uuid>",
  "name": "…",
  "settings": {"width": 1280, "height": 720, "frame_rate": {"num": 30, "den": 1}, "audio_sample_rate": 48000},
  "active_sequence_id": "sequence_<uuid>",
  "media_assets": [],
  "sequences": []
}
```

`Project.save(path)` 校验后写入 UTF-8 JSON（`ensure_ascii=False`, 2 空格缩进、末尾换行）；`Project.load(path)` → `Project.from_dict()` 严格形状/版本检查 → `validate()`。`to_json()` 可重现同一文本。无 MLT XML、无 Qt 对象、无派生缓存字段。

- **Legacy 边界**：Phase 0 的 `ProjectModel(primary, overlay...)` / `OverlaySettings` 是固定两层工作台输入，移到 [`core/phase0_scenario.py`](../src/mediastudio/core/phase0_scenario.py)；`core.project` 仅保留兼容 re-export 供已发布的 Phase 0 入口使用。旧 JSON 没有 `schema:"mediastudio.project"`，不能冒充新模型加载。Phase 1.2 新增 `MltProjectCompiler` 与 `MltProjectEngine` 从规范 Project 生成/运行 MLT；Phase 0 的 `MltCompositionSession`/`MltMediaEngine`/PySide6 窗口仍只读 legacy scenario 并继续做回归保护。两条后端路径并存，legacy XML 从不写入项目 JSON。
- **版本策略**：读取器只认 `schema_version=1`；未来 VFR、变速/时间重映射、音频资产/采样精度、转场效果等是 schema 迁移（新增版本 + 显式升级），不在 v1 偷加字段。实验字段（如 `speed`）会被当前严格解码拒绝，避免 UI 误以为已支持。
- **稳定 ID**：写入后不能复用/重新分配给另一实体；未来 UI 的选择/命令/undo 将引用这些 ID。Python 构造未传 `id` 时生成带类型前缀的 UUID；JSON 读入完全保留显式 `id`。当前未实现 ID 变更/删除后的引用清理命令。

## 7. 本阶段明确没做 / 后续进展

**Phase 1.1 当时没有做**：React + TypeScript + Canvas 时间轴、播放头/拖动/裁切 UI、Python↔浏览器同步、渲染新模型，以及转场/音频/GPU/VFR/变速等扩展。

**Phase 1.2 随后补上**：规范 Project/Sequence → MLT 多轨编译、opaque 多视频层优先级、enabled audio tracks 解码与 MLT `sum` 混音、H.264/AAC 导出、新异步引擎的播放/暂停/Seek/导出。

**Phase 1.3.1 现已补上**：React 19 + TypeScript + Canvas 只读时间轴产品窗口，通过 Qt WebEngine/Qt WebChannel 读 canonical Project snapshot，显示五条轨道、Clip 卡、时间刻度、播放头、真实 MLT 预览，支持 Fit/zoom/scroll。仍**只读**：没有选择/拖拽/裁切/撤销/写回/实时播放 transport，也没有实时声卡监听、转场渲染、逐轨透明度/几何变换、音量/削波控制或混合帧率；旧 Phase 0 PIP 窗口仍读 legacy scenario，其22项测试继续回归保护。细节见 [phase13-timeline-ui.md](phase13-timeline-ui.md) 与 [phase12-mlt-compiler.md](phase12-mlt-compiler.md)。

## 8. 代码/验证清单

- 规范模型实现：[`src/mediastudio/core/project.py`](../src/mediastudio/core/project.py)
- Phase 0 legacy input：[`src/mediastudio/core/phase0_scenario.py`](../src/mediastudio/core/phase0_scenario.py)
- 样例生成：[`scripts/make_project_example.py`](../scripts/make_project_example.py) → [`docs/project-model.example.json`](project-model.example.json)
- 契约测试：[`tests/test_project_model.py`](../tests/test_project_model.py)（FrameRate 精确性、JSON 严格往返、移动/裁切字段语义、可选文件检查、legacy/schema 拒绝、20+ 种非法轨道/片段/转场/归属、MLT/Qt 无导入）
- Phase 1.2 编译器/引擎：[`compiler.py`](../src/mediastudio/engines/mlt/compiler.py)、[`project_engine.py`](../src/mediastudio/engines/mlt/project_engine.py)、[`tests/test_project_compiler.py`](../tests/test_project_compiler.py)、[`tests/test_project_engine.py`](../tests/test_project_engine.py)

## 9. G6.4b ClipTransform：最小位置/缩放数据契约

`Clip.transform` 是 v1 的**向后兼容追加字段**（`CURRENT_SCHEMA_VERSION` 仍为 `1`）：
旧 Clip 缺少该 key 时加载为全画幅 identity；新的 `Clip.to_dict()` 总是输出它。
没有第二套 `scale/position` 字段——归一化矩形是唯一权威几何表达。

```json
"transform": {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5}
```

- `x`,`y`：画面左上角位置（原点在 Sequence 画布左上，x向右/y向下）；
- `width`,`height`：画面宽高；都是相对 Sequence 画布的归一化值；
- identity/默认值：`{"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}`；
- 四个字段都必须是有限 JSON 数字（bool/字符串/NaN/Inf 拒绝）；非法 shape
  （缺 key、多余 `rotation`/`opacity`/`speed` 等）拒绝；
- 有效范围：`x >= 0`, `y >= 0`, `width > 0`, `height > 0`,
  `x + width <= 1`, `y + height <= 1`，边界判定使用 `1e-12` 浮点容差；
  超出画布的裁剪/放大暂不支持，**拒绝而不是 silently clamp**；
- 数值存为 Python float（IEEE-754 double），不量化/不舍入；identity 保持精确
  `0/0/1/1`，旧项目打开后画面不变；
- 精确错误码（`transform_invalid`）覆盖类型、越界与非有限值。

**权威窄切片 validator**（`Project.validate`，所以旧 JSON 手工修改、save、
`apply_clip_edit`、enabled切换等都会走同一检查）：

- 只有 **enabled video track** 上的非 identity transform 参与当前合成计划；
  disabled video track 上的 transform 数据保留但当前忽略，重新启用时重新校验；
  enabled audio track 上的非 identity transform 为 `transform_video_only`；
  disabled audio track 的数据保留但当前忽略；
- 同一帧最多一个活动的非 identity transform Clip；活动区间
  `[timeline_start,timeline_end)` 重叠 → `transform_overlap`；
- 变换 Clip 的直接下层（compiler 使用的 enabled/非空 video track 列表的前一轨）
  必须完整覆盖该 Clip 的活动区间；否则 `transform_lower_layer_not_opaque`；
  最底层 enabled video track 的 base 是 opaque black background。

锁定轨的 transform 编辑由 `apply_clip_edit` 的统一 lock 检查拒绝为
`track_locked`；`setClipTransform` 非法命令不会改 revision/Undo/Preview。

**G6.4d.2 更新**：生产 MLT compiler 已实现 transform 图，真实 Preview Worker、
Export Worker（真实 MP4）与 Audio Monitor worker 验收已通过；默认
`MltProjectCompiler` 不再需要内部 opt-in，G6.4d.1 的
`clip_transform_not_implemented` gate 已在 d2 验收后移除。
**G6.4d.3 更新**：`runtime.py::missing_paths` 现已要求
`plus/filter_affine.yml`；默认部署 `missing_paths()==[]`，缺失时
`prepare_environment` 在启动前抛 `MltRuntimeUnavailable` 并明确列出路径。
UI 仍尚未暴露 transform。

**独立 flake 修复更新**：G6.4d.3 验收过程中发现既有 `monitor_worker` 在
`export_audio_wav` 阶段偶发原生崩溃；identity 与 transformed 紧凑项目均能复现，
故与 transform/d3 无关。已在 **b83ce46** 定位为 MLT avformat Consumer 的 SWIG
析构边界，并在 consumer 释放前显式 `stop()`；修复后500次实际 Worker
（identity300/transformed200）无崩溃，详见
[m2-monitor-worker-native-crash-fix.md](m2-monitor-worker-native-crash-fix.md)。

**G6.4d.4 更新**：React Clip Inspector 已提供归一化 X/Y/WIDTH/HEIGHT 数值
编辑，走既有 `setClipTransform` 权威命令、Undo/Redo、保存重载和真实 Preview；
并有 normalized/编辑顺序提示与 Reset Transform 按钮；未做 Canvas 拖拽，
schema/MLT 图未变。

**G6.5 更新**：前端支持 Ctrl/Cmd-click 多选与严格共同 delta 组拖动（不换轨、
不group snapping）；后端 `moveClips` 一个命令一个候选/一次revision/一次Undo。
多选时显示数量/轨道数/总时长/时间范围摘要并隐藏单Clip Inspector；碰撞等
blocked预览不提交、不部分移动。selection仍是前端临时状态，不在Project schema。

**G6.6 验收更新**：已通过真实素材导入→排列→组移动→Transform→保存→重开→
Preview→MP4导出的端到端验收；工作流摩擦（素材库无一键添加等）见
[m2-g6.6-real-editing-workflow-acceptance.md](m2-g6.6-real-editing-workflow-acceptance.md)。

**G6.7 更新**：选中素材后可使用 `ADD AT PLAYHEAD`（首个可容纳的未锁兼容轨）与
`APPEND`（最长未锁兼容轨的sequence末端）一键添加，目标/拒绝原因在素材库显示；
仍复用既有 `addClip`/validator/Undo/Preview，无schema/MLT改动。
