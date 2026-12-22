# Phase 1.8.4-7B-1 — 独立 S1 纯音频 Builder

## 状态

**7B-1完成：新增独立生产S1 Builder，只构建纯音频无背景MLT图，并用真实MLT输出与独立已知PCM/算术Oracle逐byte验证。** 未实现S2 Builder、差异矩阵批次、AudioExportSession/continuous stdout、Host/Cache/Feeder，旧整段WAV仍原样默认。等审查7B-1后再决定7B-2。

- 模块：[audio_export_s1.py](../src/mediastudio/engines/mlt/audio_export_s1.py)
- 测试：[test_s1_audio_export.py](../tests/test_s1_audio_export.py)
- 已从`mediastudio.engines.mlt`导出S1公开类型/函数。
- 7A审查修正已在独立提交`64ad74d`完成；全量当时168通过，本批新增5个真实MLT S1测试后全量**173 passed in 75.40s**。

## 1. 公共接口

```python
from mediastudio.engines.mlt import build_s1_audio_graph

with build_s1_audio_graph(project, base_dir=..., sequence_id=None, policy=None) as graph:
    graph.info      # frozen S1AudioGraphInfo
    graph.plan      # frozen AudioExportPlan (S1_AUDIO_ONLY only)
    graph.closed    # False while native objects are alive
# close() ran; native refs released
```

- `build_s1_audio_graph(..., layout=None)`先调用7A planner并**强制check_files=True**；仅`mode == S1_AUDIO_ONLY`允许构建。
- S2/SILENT/UNSUPPORTED plan立即抛`S1AudioGraphNotEligible(plan)`，不尝试打开MLT或偷偷降级。
- 返回值`S1AudioGraph`只含builder原生图和只读info/plan；**没有preview/render/export/consumer/session接口**。后续7C负责renderer/连续PCM生命周期。
- `S1AudioGraph.close()`幂等，context manager自动调用；所有native对象必须由同一调用/worker线程拥有。
- Runtime构建错误使用`S1AudioGraphError`；成功构建后读取的是原生MLT图，失败路径释放部分native引用并gc。

## 2. Builder实际图结构（只S1）

与canonical compiler的音频部分逐项对应：

1. 仅取plan列出的enabled非空audio tracks，保持工程相对顺序作为MLT track index0..N-1。
2. 每条audio track一个新`Playlist`：
   - timeline_start之前加`blank(gap-1)`空隙；
   - 每个clip新建`mlt.Producer(profile,path)`（不共享Producer实例）；
   - 检查MLT producer有效、模型`duration_frames`与MLT长度一致；
   - `playlist.append(producer, source_in, source_out-1)`保留trim；
   - audio轨`hide=1`，保留素材音频隐藏视频。
3. 每条额外audio track：原生MLT `mix` transition，`always_active=1,sum=1,accepts_blanks=1`，plant到base audio track与该轨之间；base为第一条enabled audio轨。
4. `tractor.refresh()`后核对`get_playtime()==sequence.duration_frames`。
5. **不添加**`color`背景、background Playlist、video track或video placeholder；没有video Producer/解码/缩放。

`graph.info`记录graph_kind=`s1_audio_only`、project/sequence id、fps、总帧、采样率、audio_track_ids、clip数、mix数量、ignored reserved transition IDs、MLT runtime/binding版本，并硬声明`has_video_graph=False/has_color_background=False`。

与原1845实验S1手动图相比：生产builder使用已审计的7A plan/不可变Policy/明确错误；不直接搬实验脚本的硬编码。没有修改canonical compiler，因此后续仍需差分矩阵保证共享语义不漂移；7B-1单测已开始覆盖。

## 3. 真实MLT正确性测试

测试用**仅测试代码**内的Consumer驱动，将S1图导出WAV s16le48k stereo，再逐byte比较raw PCM；该驱动不是生产导出session，不纳入正式代码。

### 3.1 单PCM已知源

- 生成确定30帧/1s WAV（48k stereo s16le，48000samples/192000bytes）。
- Builder info：audio-only、1轨、0 mix、无video/color；原生对象服务名含tractor/Playlist/avformat，**不含color，也无video producer/mix（单轨）**。
- WAV params=`2ch,16-bit,48000Hz,48000frames`，PCM bytes与独立源WAV **逐byte一致**。
- 构建/验证后原Project JSON未改变；close后`closed=True`、`_tractor=None`、owned清空，二次close幂等。

### 3.2 三音轨trim/内部gap/重叠/重排/禁用

75帧/2.5s/120000 samples：

- A轨两clip：`timeline[0,40)`来自source[10,50)，第二clip timeline45..59来自source[60,75) → 内部gap40..44；
- B轨timeline15..74（source0..60）跨过A gap并与之重叠；
- C轨timeline30..74（source5..50）与A/B重叠。

独立整型sum→saturate int16 Oracle：

- canonical order A,B,C：raw PCM **逐byte一致**，4 clips/2 native mix，峰值9214未饱和。
- 重排C,A,B：plan/audio_track_ids顺序反映新顺序，输出仍与同一独立Oracle **逐byte一致**。
- B禁用：只建A,C，1 mix、3 clips；输出与独立A+C Oracle **逐byte一致**。

### 3.3 AV素材音频流

- 纯音频工程（只有audio轨）引用真实a1_blue AV MP4；S1 Builder使用原文件Producer并`hide=1`，未虚构视频轨或color背景。
- 输出384000 samples/1,536,000bytes，PCM SHA-256：
  `9be0623d1df79ae9d678f841e9a9922175a028c5d924bb63364b533ba74c8529`
- 与1846独立FFmpeg CLI/ S2参考 **完全一致**。证明AV音频流保留。

### 3.4 拒绝与失败清理

- phase12视频工程plan为S2 → `S1AudioGraphNotEligible`，无构建。
- 去掉audio轨仅video的silent工程 → S1拒绝，plan.mode=SILENT。
- 不存在的音频文件 → planner `UNSUPPORTED/invalid_project`，S1拒绝，不build。
- 模型duration_frames=29但真实WAV实际30帧：结构plan可S1，Builder打开producer发现metadata mismatch → `S1AudioGraphError`并释放部分native图；随后同进程构建有效图仍成功（无残留/崩溃）。

## 4. 验证结果与范围

- 新S1 Builder tests：**5 passed in2.82s**。
- 全量回归：**Python 173 passed in75.40s**；前端未改，此前Vitest25/typecheck/build有效。
- 7B-1仅S1纯音频。没有实现：
  - S2真实H.264占位Builder；
  - 7B-3全量差异矩阵（后续用已有真实项目完成）；
  - 7C Consumer/continuous PCM stdout/AudioExportSession；
  - 正式fallback/cache/Host/Feeder/WAV路径替换。
- Runtime preconditions中的decode-profile授权仍未由Builder解除；7C正式放行时须按已锁profile验证，未验证AAC等不能仅凭S1 build成功冒充支持。

**7B-1到此停止，等待审查是否进入7B-2。**
