# MediaStudio Phase 1.7.8 — 纯音频素材：导入、素材库、拖入音频轨、真实混音导出

状态：**纯音频文件现在可经桌面导入进入素材库，拖到音频轨生成 Clip，真实 MLT 编译/导出含非静音 AAC**。真实 Qt WebEngine UI **13/13**，Python **101 passed**，Vitest **24 passed**。图片/静帧、VFR、实时声卡监听仍未做。

![Phase 1.7.8: Audio Desk project, imported tone_440 WAV audio-only card, clip on A1, real black MLT preview background at frame0](evidence/phase178_audio_import.png)

- 真实报告：[phase178_report.json](evidence/phase178_report.json)；真实导出样片：[mediastudio_phase178_audio_only.mp4](../exports/mediastudio_phase178_audio_only.mp4)（40,930 bytes，H.264 黑底 + AAC，46帧≈1.533s，ffmpeg `volumedetect mean_volume=-24.2 dB`，真实 440Hz 正弦非静音）；脚本：[verify_phase178.py](../scripts/verify_phase178.py)；测试：[test_audio_media.py](../tests/test_audio_media.py)。
- **模型兼容扩展**：`MediaAsset` 增 optional `kind:"audio"`（Python dataclass 默认 `"video"`）。普通视频资产 `to_dict()` 仍不含 kind、原 v1 JSON 完全不变；音频资产写 `kind:"audio",width:0,height:0,has_audio:true,duration_frames`。`from_dict` 对旧视频无 kind 默认 video；新音频可 save/load。`Project.issues` 校验 video 正宽高/audio 0×0 与 has_audio true。
- **音频探测**：`probe_media` 纯音频由 unsupported 改为 supported，读真实 codec/sample_rate/channels/duration；图片/VFR 仍拒绝。`import_media` 对音频用**导入时 Project.settings.frame_rate** 将秒数舍入为项目帧数，存为 asset.frame_rate；因此只有与项目帧率相同的序列可加入，尚无 audio conform/time-stretch。
- **导入与库**：桌面 Import 按钮/后台线程无需改协议即可导入 WAV 等纯音频（文件过滤含 All files，可扩更多容器）。素材库显示 `♪ audio only` 占位与时长/声道/项目帧率，不请求 FFmpeg 视频缩略图；真实验收 WAV 1.5s → 45帧@30/1。
- **拖入音频轨**：`validateAddClip` 与 Python `add_clip` 一致：audio-only 只能放 audio track（video track → `video_track_without_video`），仍保持 fps 一致、空位不重叠、ID 唯一；拖入 A1 frame1 → Clip timeline[1,46) source[0,45)。普通有音轨的视频资产仍可放 video/audio track。
- **MLT 编译/导出**：音频资产 producer 按项目 profile 原生帧数匹配；纯音频序列仍有真实黑色 video background，`render` 得到黑帧 RGBA，`session.info.has_audio=true`，H.264/AAC MP4 导出正常且真正混入源音频（volumedetect −24.2 dB）。无视频轨时导出画面是黑底，这是当前简化呈现，不是占位图片。
- **缺素材/relink**：纯音频也能 `missing_media_assets` 检出；relink 要求 replacement 仍是 audio、有音频、时长达引用使用范围，按存储 grid 更新帧数。保存/重开后保持 audio kind 与独立 A1 Clip。旧测试的 `unsupported_audio` 期望已更新为成功导入。
- **真实验收**：空 Audio Desk 项目 → Import 对话框返回真实 WAV → 后台探测/导入 rev2 → React 音频卡片与详情 → HTML5 dragstart/over/drop A1 frame1 → 权威 Clip/rev3、46帧、真实黑帧 session → 点击 Export MP4 → 实际生成 H.264/AAC 非静音文件 → Save/load kind与Clip保留。
- 仍未做：**实时声卡监听**（预览仍静音、导出有声）；图片/静帧、VFR、不同 fps 音频 conform；波形；序列/轨道重命名；转场继续冻结。
