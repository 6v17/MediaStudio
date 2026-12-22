# Phase 1.8.4-5 — 纯音频工程 MLT 输出正确性调查

## 最终结论：**部分通过**

- **异常已稳定复现并缩小到具体MLT图行为**：纯音频轨 + 当前compiler附加的MLT `color`黑色背景Playlist（`hide=2`，纯video-only，并且是唯一有效视频源）会破坏raw/WAV PCM；不是“没有视频轨”单独导致。去除该背景的纯音频Tractor（S1）输出精确；加入真实H264视频占位轨的现有compiler图（S2）也精确。
- **独立Oracle建立完成**：自生成确定PCM WAV的真实样本、解析时间线/裁剪/加法混音，以及系统FFmpeg CLI解码参考；不依赖MLT输出当唯一正确性基准。
- S1、S2各 **10/11** Oracle cases逐byte一致：单轨多时长、gap/trim、静音、两轨带空隙/重叠/裁剪的加法混音，以及MP3/FLAC/Opus独立CLI参考。
- 唯一未通过的是 **AAC**：S1和S2输出彼此完全相同、长度正确、幅度是正常解码音频；但与系统FFmpeg CLI参考并非bit-identical（主要是开头的priming/前导差异与后续±1–31舍入）。因此不能宣称AAC已通过独立逐byte Oracle，也不能给整个方案“完全通过”。
- 全程调查/实验，**正式compiler/Host/Cache/Feeder/旧WAV未修改**。找到的是可靠实验结构与后续正式设计依据，不是已集成修复。

## 脚本与原始数据

- 调查/矩阵脚本：[investigate_1845_audio_only_pcm.py](../scripts/investigate_1845_audio_only_pcm.py)
- 结构探针：[probe_1845_audio_only_graphs.py](../scripts/probe_1845_audio_only_graphs.py)
- 完整数据：[phase1845_audio_only_pcm.json](evidence/phase1845_audio_only_pcm.json)

## 1. 复现与结构定位

独立Oracle输入：自生成240帧/30fps/8s PCM WAV，48k stereo s16le、384000 samples/1,536,000bytes、峰值5000、SHA `494e1ca6…`；正常passthrough应逐byte等于源WAV。

### 1.1 当前正式compiler默认行为

对仅一条PCM WAV音轨的纯音频Project（默认空视频轨存在）：

- `MltProjectCompiler`构建音频Playlist（`hide=1`）+它总会添加的`color black`背景Playlist（`hide=2`）
- raw stdout：1536000bytes（长度碰巧对），SHA `ae4a1548…`不等于源WAV
- 零样本比例 **6.875%**、绝对峰值 **32768**（源正常比例0.2083%、峰值5000）
- CPU0.656s、墙钟0.417s、RSS峰50.87MB
- 明确是未初始化/错误数据，不是靠返回码判断：rc0也不代表正确

手动按compiler形状搭的`default_audio_bg`得到相同坏SHA/零比例/峰值，确认是图行为而不是Project保存/loader或raw stdout父进程问题。手动`audio_only_no_bg`则精确等于源WAV。

### 1.2 图结构探针

所有单音轨探针同一8s PCM输入；`two_audio_*`为同一WAV加两次，Oracle是源样本×2（峰值10000，无int16饱和）。CPU为实验/MLT子进程，RSS抽样/OS峰见JSON。

| 结构 | 输出bytes | SHA前12位 | 零样本率 | 峰值 | CPU s / 墙钟s / RSS MB | 对独立Oracle |
|---|---:|---|---:|---:|---|---|
| **无背景，仅音频Playlist（S1）** |1536000|`494e1ca6c4c6`|0.2083%|5000|1.297 /0.708 /48.45|**exact**|
| 当前compiler形状：audio + color black `hide=2` |1536000|`ae4a1548c9e0`|6.875%|32768|0.625 /0.380 /49.52|错误，和默认坏SHA相同|
| color背景放index0、audio index1 |1536000|`ae4a1548c9e0`|6.875%|32768|0.625 /0.378 /49.61|错误|
| audio+color背景+额外color蓝轨 |1536000|`ae4a1548c9e0`|6.875%|32768|0.641 /0.408 /49.42|错误|
| audio+color蓝轨、无black背景 |1536000|`ae4a1548c9e0`|6.875%|32768|0.641 /0.378 /49.41|错误|
| audio+color背景+额外空Playlist |1536000|`ae4a1548c9e0`|6.875%|32768|0.609 /0.382 /49.49|错误|
| audio+color背景，color `audio_index=-1` |1536000|`ae4a1548c9e0`|6.875%|32768|0.750 /0.410 /65.94|错误|
| audio+color背景 `hide=0` |1536000|`ae4a1548c9e0`|6.875%|32768|0.609 /0.380 /49.63|错误|
| audio+color背景 `hide=1` |1536000|`494e1ca6c4c6`|0.2083%|5000|1.344 /0.725 /49.49|**exact**|
| **audio+真实H264 tiny黑视频轨，含color背景（S2形状）** |1536000|`494e1ca6c4c6`|0.2083%|5000|2.484 /1.058 /66.75|**exact**|
| **audio+真实H264 tiny轨，无背景** |1536000|`494e1ca6c4c6`|0.2083%|5000|2.062 /1.048 /66.29|**exact**|
| audio+color背景+真实v1_base H264轨 |1536000|`494e1ca6c4c6`|0.2083%|5000|3.203 /1.238 /128.96|**exact**|
| 两音轨，无背景，原生mix sum=1 |1536000|`4967cc05d50a`|0.2083%|10000|1.547 /0.831 /50.41|**exact=2×源**|
| 两音轨+color背景，mix sum=1 |1536000|`5c29ce6560cf`|6.875%|32768|0.906 /0.515 /50.69|错误|
| 两音轨+真实H264 tiny轨，mix sum=1（无背景） |1536000|`4967cc05d50a`|0.2083%|10000|2.344 /1.178 /67.61|**exact=2×源**|
| 直接把color Producer当Tractor track（不是Playlist） |**96000000**|`9e3d4c94908c`|98.51%|32768|6.047 /4.359 /62.81|错误且60× runaway，**无效结构，不采用**|

### 1.3 当前compiler边界工程

| 工程状态 | 结果 |
|---|---|
| 默认纯音频Project自带空video轨（enabled但0 clip） | compiler跳过空轨；默认坏SHA `ae4a1548…` |
| 纯音频Project + enabled真实H264 video轨 | **exact**，SHA `494e1ca6…`，CPU2.594s/墙钟1.100s/RSS68.41MB |
| 同上但video轨`enabled=false` | compiler跳过；坏SHA `ae4a1548…`、CPU0.672s/墙钟0.425s、RSS51.09MB |
| enabled video轨只有audio-only WAV clip（“有非空剪辑但不是有效视频帧”） | Project验证意外接受；raw仍坏SHA `ae4a1548…`，长度对但零率6.875%/峰值32768；CPU0.906s、墙钟0.517s、RSS52.77MB |

**重要**：不能只判断“存在enabled非空video轨”或“轨道非空”就认为音频图有效；必须是真正能产出有效视频帧的video producer，或改用S1无背景结构。

### 1.4 根因缩小

可复现地限定为：

- MLT原生`color` generator（黑色或蓝色）位于Tractor video-only轨道时，若它是最上层/唯一实际视频来源，音频被污染；加额外color、额外空Playlist、改变顺序、`hide=0`、关闭其audio_index都无效。
- 该color背景设`hide=1`时此样本恰好正常；加入真实H264解码视频轨时（不管背景是否存在）也正常。
- 纯音频Playlist(s)不带任何color背景时正常；两音轨mix也正常。
- 因此当前compiler总添加的`color black`背景不是对音频中性的；在有真实视频轨时被上层真实视频掩盖/规避，在纯音频工程中暴露。
- 这是MLT内部具体缺陷，未继续读MLT C源码/trace定位到哪个buffer；本阶段已缩小到可重复图条件/触发与规避条件。

## 2. 独立Oracle与对齐规则

- 输出格式：s16le、48,000Hz、stereo2ch、16-bit、无header raw；SHA覆盖全部payload bytes。
- 30fps测试网格：每个sequence frame=1600 PCM sample frames=3200 int16 samples=6400bytes。
- 单clip/gap：timeline_start之前插`timeline_start×1600`个PCM sample-frame的零；源`source_in..source_out`按相同映射切片。
- 多轨：各轨按timeline/source切片放在对齐的PCM帧位置，按声道逐sample做整型相加，再饱和到int16[-32768,32767]。本轮低幅度无实际clip；MLT `sum=1`输出与独立算术Oracle逐byte一致。
- PCM WAV参考：自生成确定整数PCM，直接用其源payload/切片/算术混音，不需要MLT。
- 编码参考：系统`ffmpeg -f s16le -acodec pcm_s16le -ar48000 -ac2 pipe:1`独立解码同一源文件；MLT自身输出从不作为唯一基准。
- AAC特殊处理见下；没有降低任何exact标准。

## 3. 可靠结构S1：音频-only Tractor，不加color背景

手动独立实验构建：仅enabled音频轨Playlist（同canonical producer/append/trim/gap），额外音轨用同canonical `mix sum=1`，不加入背景或视频轨。结构/代码只在调查脚本内，非生产compiler。

| Oracle case | 样本数 | 独立参考SHA前12位 | S1 exact | S1 CPU s / 墙钟s / RSS MB |
|---|---:|---|---|---|
| 单PCM WAV8帧/0.267s |12800|`f0935a58beb3`|**是**|0.438 /0.301 /50.45|
| 单PCM WAV30帧/1s |48000|`e878414ef02e`|**是**|0.578 /0.348 /50.39|
| 单PCM WAV75帧/2.5s |120000|`59c8864f87cd`|**是**|0.672 /0.427 /50.36|
| 单PCM WAV240帧/8s |384000|`494e1ca6c4c6`|**是**|1.266 /0.724 /51.41|
| asset trim source[10,40)+5帧lead gap，总35帧 |56000|`02e9e1d9c48f`|**是**|0.500 /0.347 /50.05|
| 静音WAV45帧 |72000|`0e89e5d755de`|**是**|0.562 /0.358 /50.21|
| 两轨A两次trim/gap+重叠B，100帧，加法混合 |160000|`abd461661a90`|**是**|1.172 /0.659 /52.92|
| MP3独立CLI解码参考 |384000|`261ccf1b00c5`|**是**|1.234 /0.660 /51.25|
| FLAC |384000|`494e1ca6c4c6`|**是**|1.188 /0.664 /51.05|
| Opus |384000|`f06347767381`|**是**|1.234 /0.694 /52.32|
| **AAC** |384000|CLI `52fe51786eee`|**否**|1.219 /0.671 /52.08|

S1共 **10/11 exact**；完整全64位SHA、wall/rss/zero/peak在原始JSON全部cases。它避免所有背景/video成本，是纯音频**专用音频导出图**最简洁候选；不改变音频mix语义（两轨验证）。因为正式compiler同时用于预览，不能直接删除它的背景；未来只能单独audio-export模式/worker采用，未在本轮改。

## 4. 备选可靠结构S2：现有compiler + 真正有效H264占位视频轨

不改compiler，只在诊断克隆添加enabled video轨，clip引用32×32纯黑无音频真实H264 mp4，保留文件时长覆盖总帧。正式完整compiler构建，所以继续有color背景，但真实H264轨使图恢复正确。

- **10/11 exact**，与S1完全相同的通过cases和AAC例外。
- CPU/RSS均高于S1：例如8s PCM S2 CPU2.672s/RSS68.42MB vs S11.266s/51.41MB；1s S20.750s/RSS61.23MB vsS10.578s/50.39MB。S2适合作为Phase1844诊断入口对“没有任何有效视频轨项目”的扩展方向，但不是最低成本。
- 这证明加入真实H264 placeholder不会改变纯音频已知PCM，也不会改变两轨加法混合（S2 two-track exact）。
- 对已有真实视频的工程，Phase1844已证明占位不改变canonical；正式预览路径未改，所以不受影响。本轮实验图是独立进程，不接入TimelineWindow。

## 5. AAC未通过独立逐byte Oracle：保留失败与解释

- S1与S2的AAC raw SHA完全相同：`b8cb06a27395…`；长度384000 samples/1,536,000bytes正确，零样本率0.1267%、峰值5829，有正常音频信号，不是未初始化垃圾。
- 系统FFmpeg CLI独立解码同一M4A：SHA `52fe51786eee…`、零样本率0.0118%、长度也384000。
- MLT后段与CLI基本一致但非bit-identical：384000 PCM sample-frames中94,499个至少一声道不同；0..1023段max diff5489/RMSE2160（MLT开头是priming/前导零，CLI立即解码出波形）；1024..2047 max3/RMSE0.538；2048以后max31/RMSE0.493。
- 说明是AAC有损解码/priming/舍入实现差异，不是color背景污染模式（坏模式SHA不同、满幅峰值32768、零率6.875%、两结构也不会相同）。但没有“独立参考逐byte一致”，所以AAC不能计入通过，也没有把参考改成MLT自身来作弊。
- 若未来要纳入AAC，需锁定可复现的decoder版本/priming规则与允许误差政策；本阶段不改验收标准。

## 6. 建议与限制

1. **推荐下一阶段采用S1形状做纯音频专用音频导出图**：仅音频轨/原生mix，不添加color背景或假视频。它独立Oracle10/11 exact，最低CPU/RSS。需在正式设计时确保这只用于专用音频导出，不影响视频预览需要的黑背景。
2. S2可作为现有compiler低改动的备选：只对有纯音频工程合成真实H264占位视频轨；正确性同样10/11，但消耗更高。Phase1844入口目前拒绝无真实视频轨，后续可据此扩展并加强“真实视频producer”校验，不能把audio-only WAV clip当有效视频。
3. 不要把`color hide=1`、`audio_index=-1`或直接Producer当track这些实验偶然/异常路径写进产品；仅S1/S2是可靠候选。
4. AAC独立Oracle未逐byte通过、MLT内部根因未到C源码级；因此本阶段**部分通过**，不宣布完整方案验收或集成完成。

**本轮只调查/实验，不改正式compiler/Host/Cache/Feeder/旧WAV。**
