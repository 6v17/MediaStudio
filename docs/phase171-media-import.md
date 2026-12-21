# MediaStudio Phase 1.7.1 — 媒体导入与元数据探测

状态：**素材元数据探测与规范 Project 的多文件导入服务已实现**。Python **86 passed**。本阶段只做 1.7.1：没有素材库 React UI、拖拽入轨、缩略图或新 schema；没有把不可表示的媒体强塞进 `MediaAsset v1`。

- 探测：[src/mediastudio/engines/mlt/media_probe.py](../src/mediastudio/engines/mlt/media_probe.py) `probe_media(path)`；导入：[src/mediastudio/core/media_import.py](../src/mediastudio/core/media_import.py) `import_media(project, paths, probe)`；证据：[phase171_import_report.json](evidence/phase171_import_report.json)；测试：[tests/test_media_import.py](../tests/test_media_import.py)。
- **MediaAsset 与 Clip 保持分离**：导入只 `Project.media_assets.append(MediaAsset)`；不创建 Track/Clip/Sequence、不改现有 Project（`deepcopy` 后返回新 Project）。同一素材可以日后被多个独立 Clip 引用；本轮不做拖拽入轨。
- **真实探测**：`ffprobe -show_streams -show_format -of json` 分类/读取 codec、r_frame_rate/avg_frame_rate、时长、分辨率、audio sample_rate/channels；对支持候选再用与 compiler 相同的 native MLT `Profile` + `Producer.probe()` 核对真实原生 `get_length()`，以 MLT 帧数为 `duration_frames`。缺 ffprobe/MLT 失败/文件无效 → `MediaProbeError` 结构化 code。
- **支持（v1）**：CFR 视频容器，可同时有音频流；`FrameRate(num, den)` 约分；`duration_frames` 来自 MLT；`has_audio` 按真实流；`MediaAsset` 存规范化绝对路径。
- **探测但明确拒绝**：纯音频 `kind=audio / unsupported_audio`（v1 无音频资产时长模型）；图片 `kind=image / unsupported_image`（静帧时长/kind 语义未建模）；VFR（`avg_frame_rate != r_frame_rate`）→ `unsupported_vfr`；带非零 rotation metadata → `supported=false`（避免宽高/显示方向错误）；未知流 → `unknown`。
- **多文件导入**：支持单次批量路径；逐项状态 `imported / duplicate / rejected`。同一规范化路径（项目已有或本批重复）→ `duplicate`，不新增；存在/不支持/探测失败只拒绝该项，不中断其他合法项。ID 按传入顺序用 `new_id("asset")` 或测试注入 factory；name 默认文件名 stem。返回 `MediaImportReport(project, items)`，`project.validate()` 后才返回。
- **保存/重开/编译衔接**：测试将导入后的 Project 添加 Clip 引用导入的 `MediaAsset`（a1_blue_440），保存 JSON → `Project.load(check_files=True)` 等于原 Project → `MltProjectCompiler` 真实编译/渲染，验证 source/timeline 语义与 MLT 素材引用可用。素材库引用就是 Project.media_assets；same asset multiple Clip 由 model/compiler 已支持。
- **边界/后续**：不做自动转码/代理/缩略图/波形/复杂分类；缺文件与 relink 属于 1.7.2/1.7.4；拖拽入轨要求未来处理不同 fps conform（当前 compiler v1 仍要求 asset.frame_rate==sequence.frame_rate，导入不会偷偷转换）。纯音频/图片需要 schema 迁移与 compiler 支持后才能 import。
- 自动证据：`scripts/verify_phase171.py` 真实生成 wav/png 并探测 v1_base/a1_blue/wav/png/missing：2 imported（v1/a1）、1 duplicate（a1第二次）、3 rejected（missing_file/unsupported_audio/unsupported_image）；报告路径已脱敏为 `<workspace>`。
