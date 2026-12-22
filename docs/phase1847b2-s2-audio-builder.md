# Phase 1.8.4-7B-2 — 独立 S2 视频占位 Builder

## 状态

**7B-2完成：新增独立生产S2 Builder，仅使用调用方提供的真实H.264无音频占位素材；每条enabled视频轨变成覆盖整个序列的连续占位轨，原音频轨/混音语义保持。没有生成/缓存占位、没有实现7B-3差异矩阵、7C Session、Host/Cache/Feeder或旧WAV接入。**

- 模块：[audio_export_s2.py](../src/mediastudio/engines/mlt/audio_export_s2.py)
- 测试：[test_s2_audio_export.py](../tests/test_s2_audio_export.py)
- 从`mediastudio.engines.mlt`导出`build_s2_audio_graph`、`S2AudioGraph`、`S2AudioGraphInfo`、`S2PlaceholderInfo`、`S2PlaceholderRejected`等。
- 本批新增9项测试；最终全量 **Python 182 passed in82.59s**。详见“测试环境备注”。

## 1. 公共接口与边界

```python
from mediastudio.engines.mlt import build_s2_audio_graph

with build_s2_audio_graph(project, placeholder_path=caller_h264_path,
                          base_dir=..., sequence_id=None, policy=None) as graph:
    graph.info      # frozen S2AudioGraphInfo
    graph.plan      # frozen AudioExportPlan (S2 only)
    graph.closed
# close自动释放native refs
```

- `placeholder_path`是**必填调用方参数**。Builder不生成、不下载、不复制、不缓存、不挑选/替换占位；仅读取/probe/哈希并打开。
- 先运行7A `plan_audio_export(check_files=True)`，只有`mode==S2_VIDEO_PLACEHOLDER`才构建；S1/SILENT/UNSUPPORTED抛`S2AudioGraphNotEligible(plan)`，不隐式切换Builder。
- 与S1一样只返回原生图和只读info/plan；**无preview/render/export/consumer/session接口**；所有runtime由调用/worker线程拥有，`close()`幂等并释放native资源。
- 失败构建清理部分native对象并抛`S2AudioGraphError`或其明确子类。

## 2. 调用方占位素材的校验

`S2PlaceholderRejected.code`：

| code | 条件 |
|---|---|
| `missing_file` | 路径不存在/不是文件 |
| `probe_failed` | ffprobe/media probe异常 |
| `not_video` | 不是受支持且有视频流的视频文件 |
| `not_h264` | 视频编码不是`h264`（拒绝MPEG-4等替代品） |
| `has_audio` | probe显示音频流或audio_codec非空 |
| `variable_frame_rate` | 非CFR |
| `fps_mismatch` | 占位rational fps与sequence帧率不相等 |
| `invalid_dimensions` | 宽高缺失/非正 |
| `too_short` | probe duration_frames小于sequence总帧数（必须覆盖整条时间轴） |
| `mlt_too_short` | MLT实际`get_length()`小于所需总帧数 |

通过后Builder计算调用方文件的SHA-256、记录codec/尺寸/frames/fps/MLT length等provenance，不修改文件。`info.placeholder.has_audio`必为false，`uses_color_as_placeholder`恒false。

## 3. 实际图结构

1. **音频轨**：按plan的enabled nonempty audio相对顺序先加入。逐项保持canonical语义：
   - 每clip新Producer/新Playlist，不共享Producer；
   - `blank(gap-1)`保留leading/internal gap；
   - `source_in..source_out-1`保留trim；
   - audio轨`hide=1`；
   - 检查模型duration与MLT实际长度。
2. **canonical黑色背景**：一个`color=black` Producer+Playlist，`hide=2`，在音频轨之后。它只作为canonical背景层，不是占位源；`uses_color_as_placeholder=False`。
3. **真实H.264占位视频轨**：每条enabled非空视频轨一个Playlist，引用调用方真实H264文件（video-only，新Producer），`hide=2`，**从source0连续append到sequence.duration_frames-1**，覆盖整个时间轴。
   - 原视频clip的cuts/gaps不搬进S2音频图；它们是视频编辑语义，不决定音频混音。若照搬原视频leading gap，gap里color成为唯一有效视频源并再次污染PCM——测试已捕获该问题，因此改为每enabled视频lane连续全时轴真实占位。
   - `original_video_clip_count_replaced`仅记录原视频clip数；`video_placeholder_clip_count`为实际连续占位clip数（等于enabled video track数）。
   - 原视频文件/原AV视频clip不被打开；仅原音频轨文件与占位被打开。
4. **原生加法混音**：为每条额外audio轨plant `mix`，`always_active=1,sum=1,accepts_blanks=1`，base为第一enabled audio轨；顺序和S1/canonical一致。
5. `tractor.refresh()`核对playtime==sequence total frames。

Builder不会把原始视频的嵌入音频带入：video轨只打开无音频的H.264占位；原AV素材若出现在audio轨仍走audio轨Producer/hide1保留其音频；若仅出现在video轨，Builder完全不打开该原AV文件。

## 4. 真实MLT验证

测试内仅用测试Consumer导出WAV s16le48k stereo后比较raw PCM；不是生产7C实现。

### 4.1 真实phase12工程

- 工程原素材：V1纯视频、V2/V3带音频AV，A1/A2两个带trim/offset的音频轨共240帧。
- 调用方临时生成32x32、30fps、240帧、真实libx264、`-an` MP4占位。
- S2 info：audio IDs `(track_a1,track_a2)`；video IDs `(track_v1,track_v2,track_v3)`；3条连续占位；2个原音频clip；1个native mix。
- 原生对象含1个color背景、1个mix、3条真实avformat占位Producer；producer资源：
  - **没有V1原视频**；
  - 原AV音频文件a1/a2各只出现1次（原音频轨）；
  - 占位路径出现3次（3条视频lane）。
- 输出384000samples/1,536,000bytes，SHA-256：
  `22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653`
  **逐byte等于canonical完整图PCM参考**。
- 原Project JSON未变；close后native refs清空；占位目录前后无新增文件、文件SHA不变。

### 4.2 原音频trim/gap/重叠/尾部 + AV嵌音排除

- 合成80帧项目：两条PCM WAV音轨（低幅度不同频率）：
  - A轨两clip：timeline0..39来自source10..49；timeline45..59来自source60..74 → 内部gap40..44，第二段与B重叠；
  - B轨timeline15..74来自source0..59；
  - 75..79尾部静音保持。
- 唯一视频轨引用真实a1_blue AV AAC文件，原clip有**leading gap**、trim到source30..99，起点timeline10。
- S2 Builder把该视频lane替换为连续0..79的真实无音频H.264占位；原生资源中**原AV视频文件完全没有出现**。
- 输出raw PCM与仅A+B两张PCM音轨独立整型求和Oracle **逐byte一致**（512000bytes/128000 samples），其中没有AV嵌入音频。音频顺序/裁剪/gap/重叠/尾部均保持。

### 4.3 占位拒绝、分类拒绝、失败清理

参数化真实probe测试：

- 不存在路径 →`missing_file`
- 带AAC/H264的AV MP4 →`has_audio`
- 仅30帧的H264 →phase12需240帧，`too_short`
- 25fps H264 →`fps_mismatch`
- MPEG-4编码视频 →`not_h264`
- 每次拒绝后目录清单不变，证明Builder没有生成/缓存替代素材

其他：

- 仅audio的S1工程 →`S2AudioGraphNotEligible`，plan.mode=S1。
- 仅video的silent工程 →拒绝，plan.mode=SILENT。
- 缺asset invalid工程 →拒绝，plan.mode=UNSUPPORTED。
- 模型音频声明29帧/实际30帧 →S2 Builder发现metadata mismatch抛`S2AudioGraphError`释放部分native图；随后同进程有效S2构建/export成功。

## 5. 测试环境备注

- 最终干净全量：**Python 182 passed in82.59s**（原173+S2新9）。
- 前端未改，Vitest25/typecheck/build此前后续仍有效。
- 首次全量曾出现既有`test_audio_monitor` worker exit1及`test_desktop_export` status.json Windows `WinError 5`，均发生在既有GUI/ffmpeg集成测试；两测试隔离重跑通过，`test_audio_monitor + S2 tests`一起跑10 passed，最终全量无失败。未修改这些旧路径以掩盖环境抖动。
- 这些S2测试真实调用MLT/libx264/ffprobe/ffmpeg，只在pytest临时目录生成测试用占位；生产Builder自己不生成任何素材。

## 6. 未做 / 停止点

- 未做7B-3系统差异矩阵（本批仅代表/边界用例，不是全矩阵验收）。
- 未做占位素材生成、版本、缓存、GC、磁盘预算；调用方完全负责提供路径。7B-1文档中曾作为后续设计的Provider仍未实现。
- 未做7C独立AudioExportSession、continuous PCM stdout、consumer stop/release生产实现。
- 未接正式播放、Host、Cache、Feeder、旧WAV替换，未改正式compiler。
- Runtime decode-profile授权仍未由Builder替代；S2仅验证占位video契约与音频图。

**7B-2到此停止，等待审查后再决定7B-3。**
