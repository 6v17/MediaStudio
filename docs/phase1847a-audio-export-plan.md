# Phase 1.8.4-7A — Eligibility + AudioExportPlan

## 状态

**7A完成（已按审查补齐摘要安全与Policy不可变/溯源）：已新增独立生产规划模块及单元测试。没有实现7B Builder、7C AudioExportSession，也没有修改正式compiler/Host/Cache/Feeder/旧WAV路径。**

- 版本：`0.26.0a0`
- 模块：[audio_export_plan.py](../src/mediastudio/engines/mlt/audio_export_plan.py)
- 测试：[test_audio_export_plan.py](../tests/test_audio_export_plan.py)
- 包导出：`mediastudio.engines.mlt`新增 `classify_audio_export`、`plan_audio_export`、`AudioExportEligibility`、`AudioExportPlan`等；原compiler/engine API不变。

## 1. 公共接口

```python
eligibility = classify_audio_export(
    project, sequence_id=None, base_dir=None, check_files=False, policy=None
)
eligibility.mode       # AudioExportMode
eligibility.reason     # AudioExportReason
eligibility.issues     # tuple[AudioExportIssue, ...]

plan = plan_audio_export(
    project, sequence_id=None, base_dir=None, check_files=False, policy=None
)
plan.mode / plan.reason / plan.eligibility
plan.plan_id / plan.source_digest
plan.to_dict()
```

- 模块不导入MLT运行时、不启动Worker、不创建placeholder、不写缓存，只导入标准库与`core.project` dataclass定义。
- `plan_audio_export`对不符合接口的输入返回`UNSUPPORTED` plan，不抛renderer错误，不尝试修复Project。
- `classify_audio_export`是同一分类结果的简洁入口；`AudioExportEligibility`只含mode/reason/issues。
- `AudioExportPlan`和`AudioExportEligibility`/`AudioExportIssue`为frozen dataclass；plan只存值、枚举与tuple，不持有Project或可变list引用。

## 2. 分类决策

| Mode | 条件 | 后续含义 |
|---|---|---|
| `S1_AUDIO_ONLY` | 有enabled非空音频轨；没有enabled非空真实视频轨（空/禁用video轨不算） | 未来专用音频图只建音频Playlist/原生mix，不加color背景、不虚构视频轨 |
| `S2_VIDEO_PLACEHOLDER` | 有音频轨；至少一个enabled非空video轨；所有enabled video-track clip引用实际video-bearing资产（`kind=video,width>0,height>0`） | 未来Builder只替换video轨为真实H264 placeholder，保留音频轨/混音 |
| `SILENT` | 通过结构检查后没有enabled非空音频轨 | 无PCM，不进入新音频图、不算fallback |
| `UNSUPPORTED` | 任一拒绝原因 | 需要回退/报告，不能生成PCM或缓存 |

`video_placeholder_required`仅S2为true。`audio_graph_eligible`仅S1/S2为true；`needs_legacy_fallback`仅UNSUPPORTED为true；silent两者皆false。

## 3. 可解释拒绝原因

| Reason code | 说明 |
|---|---|
| `unsupported_model_shape` | Project/ProjectSettings/FrameRate/Sequence/Track/Clip/MediaAsset/Transition不是审计过的精确类型或字段shape；子类/新增字段即fail-closed |
| `unsupported_schema_version` | schema_version不是当前支持版本 |
| `unsupported_project_serialization` | 已通过shape/schema/内容校验，但canonical Project序列化抛异常或未返回字符串；返回拒绝而不是让分类抛异常 |
| `invalid_project` | 正式`Project.issues`返回结构/引用不变量错误；默认`check_files=False`仅结构，传`check_files=True`时也包含缺失文件 |
| `sequence_not_found` | 显式sequence_id或active_sequence_id找不到 |
| `no_sequences` | Project没有sequence |
| `sequence_selection_required` | 多个sequence且没有active/显式选择 |
| `unsupported_audio_sample_rate` | 可听音频工程采样率不在policy白名单（默认仅48,000） |
| `unsupported_audio_track_count` | enabled非空audio轨数超白名单（默认最多3，证据范围而非模型限制） |
| `unsupported_video_track_count` | enabled非空video轨数超白名单（默认最多3） |
| `unsupported_video_track_asset` | enabled非空video track里存在audio-only/非视频/零尺寸资产；默认compiler虽可能验证接受，规划器明确拒绝 |
| `unsupported_audio_track_asset` | 可听audio clip引用没有支持音频流的资产（大多数情况先被invalid_project拦截） |

支持模式reason：`s1_pure_audio`、`s2_real_video`、`silent_no_audio_tracks`。

`AudioExportIssue`包含稳定code、问题路径、诊断message；`eligibility.issues`保留全部shape/validation问题。`to_dict()`可JSON化，供日志/未来状态/测试使用。

## 4. 保守policy与运行时前提

### `AudioExportPolicy`

- `allowed_sample_rates = {48000}`
- `max_audio_tracks = 3`
- `max_video_tracks = 3`

这些边界来自已有canonical PCM／独立Oracle证据覆盖，不是Project模型限制。调用方可以显式传入更宽policy，但等于选择承担额外验证责任；正式接入默认保持保守。

`AudioExportPolicy.__post_init__`验证并规范化：

- `allowed_sample_rates`可为可迭代输入，但会复制/规范化为真正`frozenset[int]`；不能为空、元素必须是非bool正整数，调用方之后修改原list不会影响policy。
- `max_audio_tracks`/`max_video_tracks`必须是正整数，拒绝0/负数/bool/float/str/None等。
- Plan保存实际采用的冻结Policy快照；`to_dict()["policy"]`输出排序后的采样率、两个最大值。
- `plan_id`包含实际Policy（采样率集合与轨道上限），所以同工程放宽白名单后plan_id会变化；同Policy同输入仍稳定。

### 关键：7A只做**结构资格**，不是最终codec授权

`plan.runtime_preconditions`明确列出后续Builder/Session必须满足：

- 未传`check_files=True`时：`media_files_accessible`
- 所有可听plan：`decode_profile_authorized`
- S2额外：`video_placeholder_materializable`

**AAC等有损编码不能从MediaAsset模型字段判断profile/priming。** 因此AAC M4A物理上可能被结构分类为S1/S2，但带`decode_profile_authorized`前提，不代表已授权进入新路径。7C/B必须按验证过的decoder/profile白名单授权；未授权就拒绝/回退旧WAV。不会在7A偷读文件猜扩展名，也不会宽容容差掩盖差异。

## 5. Project不可变与plan provenance

- 分类只读Project；不调用任何修改字段/资产/路径的方法。Project仍是可变dataclass，本模块不改变模型。
- 安全顺序：**shape/schema检查 → `project.issues`内容校验 → 再尝试canonical序列化计算`source_digest`**。异常字段值（如`project.name=object()`）先在内容校验被`invalid_project`拒绝；即使校验通过后序列化仍抛异常/返回非str，也返回`unsupported_project_serialization`，不向调用方抛异常、不尝试修复Project。
- `source_digest = sha256(project.to_json())`，仅成功序列化时存在，用于源快照稳定标识。
- `plan_id`是planner schema、model shape version、source digest、selected sequence、mode/reason、**实际Policy快照**的domain-separated SHA-256；不是最终PCM缓存key。
- `model_shape_version = phase1846-v1`；`planner_schema = mediastudio.audio-export-plan.v1`。
- Plan记录selected sequence id/name、fps num/den、total_frames、sample_rate、enabled audio/video track IDs、canonical audio asset IDs、original video asset IDs、ignored disabled/empty video track IDs、`max_video_source_out`、`ignored_transition_ids`、`files_checked`。
- `ignored_transition_ids`明确记录被canonical compiler忽略的保留descriptor，不表示实现了音频转场。
- `max_video_source_out`供未来7B placeholder至少覆盖所需source范围，但7A不生成任何placeholder。
- 占位/effective clone/原图缓存都未在7A实现。

## 6. 测试覆盖

新文件22个测试全部通过：

- S1无真实video轨；空video轨/禁用video轨被忽略并记录。
- S2真实视频+AV音频；同一AV资产在video/audio轨分别记录。
- silent：无音轨、空音轨、禁用音轨；即使video存在也无音频plan/preconditions。
- enabled video轨误引用audio-only资产：`Project.validate`接受但planner返回`unsupported_video_track_asset`。
- 非48kHz可听工程拒绝；纯silent非48k仍silent。
- 4 audio/4 video tracks超默认policy拒绝；显式放宽policy可分类，证明policy边界可测。
- invalid project（missing asset/audio轨无音频流）→`invalid_project`，不修复。
- schema版本、缺失/未知sequence、无sequence、多sequence无active、显式/active选择。
- 未知shape（未来带speed字段的Clip子类/非Project对象）fail-closed，无异常/无mutation。
- plan冻结、无Project/list引用、hash稳定；同输入同`plan_id`；内容改动digest/plan_id变化；`to_dict`修改不影响plan。
- `runtime_preconditions`不把结构分类冒充codec授权。
- 异常字段值在serialize前被validation拒绝；校验通过后的serializer异常/非str返回`unsupported_project_serialization`且稳定。
- Policy list被复制成真frozenset、后续外部mutation无影响；非法采样率/轨道数被拒绝；放宽Policy后Plan保存其快照且`plan_id`变化；自定义采样率覆盖可审计。
- 保留transition只记录ignored，不宣称转场支持。
- 真实phase12 fixture带`check_files=True`分类S2，字段只读、原JSON不变。

全量回归：**Python 168 passed in 77.31s**（原146 + 新22）。前端无改动，之前Vitest25/typecheck/build仍有效。

## 7. 本轮未做 / 下一步审查点

- 未实现S1/S2 Builder，未生成任何placeholder或MLT图。
- 未实现AudioExportSession、PCM stdout、consumer stop/release。
- 未接Host/Cache/Feeder，旧整段WAV仍默认原样。
- 未实现fallback执行/cache发布逻辑，只输出分类/原因/前提供后续设计实现。
- 需要负责人审查7A的policy边界、silent/S1/S2决策、shape/reason代码与runtime codec授权分层后，才决定进入7B。
