# Phase 1.8.4-6 — 轻量音频图能力边界与正式集成前审查

## 最终结论：**通过（仅审查/设计阶段，不是已集成验收）**

- 已完成真实能力清单、S1/S2职责边界、独立Oracle证据补齐与正式集成设计。
- **S1纯音频无背景图**与**S2视频工程真实占位图**均具备进入后续正式实现评审的条件；二者必须保持不同MLT图，不应为统一代码强迫同形。
- 通过是有边界的：只对已实现且独立验证的语义采用新路径；未实现功能不包装为支持；未验证的编码/模型/序列特征必须**显式拒绝或整段回退旧WAV**，失败不得发布错误缓存。
- 当前仍是调查/设计，**正式compiler、Host、Cache、Feeder、旧WAV均未修改**；本轮不是“可以删除旧路径”的授权。

补充实验证据：[phase1846_boundaries.json](evidence/phase1846_boundaries.json)，脚本：[verify_1846_boundaries.py](../scripts/verify_1846_boundaries.py)。前置原始数据：[1844矩阵](evidence/phase1844_light_audio_graph.json)、[1845纯音频调查](evidence/phase1845_audio_only_pcm.json)、[1843并发](evidence/phase1843_preview_concurrency_light.json)。

## 1. 当前系统真实语义：数据模型 / compiler / 验证证据分开

### 1.1 已验证支持（当前语义+独立或canonical Oracle）

| 能力 | 实际模型/compiler | 验证结论 |
|---|---|---|
| AV素材音频流 | AV文件作为独立Producer文件使用；audio轨`hide=1`保留音频 | **已验证**：S1纯音频工程仅音频轨引用a1_blue AV MP4，S1=S2=系统FFmpeg CLI解码SHA `9be0623d…`，384000samples/1,536,000bytes exact；1844 phase12/bench AV音频轨与canonical精确 |
| AV嵌入音频不得泄漏 | video轨`hide=2`保留视频隐藏音频 | **已验证**：1844 phase12多个video轨使用带音频AV素材仍与canonical逐byte一致；换成无音频占位不丢失音轨音频 |
| 独立PCM/WAV音频素材 | audio轨引用文件Producer，支持clip范围 | **已验证**：1845 S1/S2单WAV 8/30/75/240帧、trim/gap、silent、多轨均对照独立源PCM exact |
| 独立FLAC/MP3/Opus素材 | FFmpeg文件Producer解码 | **已验证**：1845 S1/S2与系统FFmpeg CLI独立解码参考逐byte一致 |
| AAC | FFmpeg文件Producer解码 | **有条件/有限验证**：真实AV AAC示例与独立CLI exact；自制M4A AAC字节不同，详见第3节。不能笼统宣称任意AAC已验证，正式设计需fingerprint白名单/旧路回退 |
| 多音轨加法混音 | 第1 enabled nonempty audio轨为base；其余轨用MLT mix sum=1/always_active/accepts_blanks | **已验证**：1845两轨mix精确；1846 S1三轨trim/offset/gap/重叠与独立整型求和Oracle exact，含重排、禁用中间轨 |
| 轨道顺序与启用/禁用 | compiler按audio相对顺序；video叠加顺序；track.enabled=false跳过；空轨跳过 | **已验证测试到的组合**：1844 phase12重排/禁用audio；1846 S1 A,B,C与C,A,B同结果、B禁用后A+C独立Oracle精确。任意极多轨/所有首轨禁用组合未穷举，不应外推为全输入证明 |
| Clip裁剪/时间偏移/空隙/短片/尾部 | timeline_start、source_in inclusive/source_out exclusive，`playlist.blank(gap-1)` | **已验证**：1845 trim+lead gap、silent、两轨offset/重叠；1846三轨组合；1844 phase12/audio trims/gaps精确 |
| 无音轨/无PCM工程 | compiler `has_audio=false`时export_audio_wav拒绝；预览正常但PCM应标silent | **已验证**：1844纯视频工程明确无PCM；1845 silent PCM有零内容可与真正无音轨区分 |
| 多帧率静音/时间基准 | CFR按sequence rational fps、1:1native裁剪；音频输出stereo48k s16le | **已验证**：1846 S1在30、25、24、60、24000/1001、27000/1001、30000/1001均与独立WAV payload exact；S1样本数按帧网格正确；S2 1844多帧率/尾帧canonical exact |
| 多序列选择 | 只编译指定/active sequence；其他不参与 | compiler已实现；1844/1845测试基本单sequence。正式设计复用同一选择并加独立测试；未完成前视作未充分验证 |

### 1.2 已实现但验证不足，正式接入前必须白名单/回退

- **非48000Hz sequence.audio_sample_rate**：compiler/export接受正数并把该率传给consumer；oracle矩阵只覆盖48000Hz stereo s16le。不能因为代码看似支持就启用。
- 超过三音轨、很多层视频、大量片段边界的性能/浮点舍入；规则由模型general，但只实测到列出的组合。
- 未测试的AAC编码profile、container、decoder版本/priming差异；MP3/FLAC/Opus也只测了生成样本。
- 多个sequence选中逻辑在轻量入口的独立测试、素材/轨ID极长/重名等边缘管理。
- Project model未来新增字段（schema guard会fail closed，新语义需重新审查）。
- 这些不是“当前不支持”，而是“模型/compiler已写但本轮未充分验证”，不得写成保证。

### 1.3 当前不支持（模型/compiler没有实现）

- 变速/retime：无speed字段，compiler producer按native rate append；不会改变audio时长/采样。
- 音量/gain、逐clip静音、关键帧、自动化：无字段/filter注入；仅Track.enabled整轨禁用是真实能力。
- 淡入淡出、audio filter/effects：未实现。
- 音频转场：Sequence.transitions描述符可保存但compiler明确忽略，不形成crossfade/dissolve。
- 嵌套序列：MediaAsset仅为文件音/视频，无sequence引用/嵌套合成。
- GPU解码：未引入，不是本轮候选。

这些不能作为轻量图必须支持的“现有能力”，也不能由本轮实验宣称支持。

### 1.4 明确拒绝/回退边界

- 无enabled非空音轨：无PCM，保持silent；不是新音频图失败。
- 纯视频/无非空有效video的S2：不能把color背景或audio-only clip当有效视频；正式分类应选择S1（若只有纯音频）或unsupported→legacy，不得出垃圾。
- enabled video轨引用非视频资产：默认compiler验证意外接受并输出坏PCM（1845）；eligibility必须检查实际视频资产或直接拒绝→legacy。
- 未审计模型shape、未支持codec/采样率、无法生成/验证占位、编译异常、stream字节/SHA不完整：不支持/失败→legacy回退，不发布新缓存。

## 2. 补充实验关闭的边界

### 2.1 S1纯音频无背景：AV音频源保留

- 工程只有音频轨引用a1_blue AV MP4，默认video空轨；S1手动无背景Tractor。
- S1输出1,536,000bytes、SHA `9be0623d…`，与S2（现有compiler+真实H264 placeholder）和系统FFmpeg CLI `-vn`解码**三者逐byte相同**。
- CPU：S1 1.734s/墙钟0.98s/RSS56.73MB；S2 2.828s/1.321s/69.5MB。S1不虚构视频轨即可保留AV音频流。

### 2.2 S1三音轨/重排/禁用

75帧/2.5s/120000samples，三轨不同PCM素材带trim/offset/gap/重叠，独立整型加法sum Oracle：

| Case | 参考SHA前12 | 结果 | CPU/墙钟/RSS |
|---|---|---|---|
| 顺序A,B,C |`1c4a562faa71`|**exact**|1.344s/0.781s/53.68MB|
| 重排C,A,B |同上|**exact与原顺序同PCM**|1.344s/0.775s/53.38MB|
| B轨禁用，Oracle A+C |`16519dd4753e`|**exact**|1.109s/0.652s/52.20MB|

证明S1不只“单WAV无背景碰巧对”：额外mix transitions链、偏移/gap/重叠/禁用/顺序均正确。

### 2.3 S1多帧率已知PCM

| FPS |帧数|实际/期望samples|结果|
|---|---:|---:|---|
|30/1|30|48000/48000|**exact**|
|25/1|30|57600/57600|**exact**|
|24/1|30|60000/60000|**exact**|
|60/1|60|48000/48000|**exact**|
|30000/1001|30|48048/48048|**exact**|
|24000/1001|24|48048/48048|**exact**|
|27000/1001|27|48048/48048|**exact**|

每项SHA与独立WAV payload相同，S1纯音频PCM时间基准无错位。S2多帧率/尾帧已有1844 canonical精确证据。

## 3. AAC：独立参考差异已分类，不掩盖也不用宽松容差放行

自制signal→AAC M4A（系统FFmpeg CLI编码参考）：

- MLT S1 SHA `b8cb06a27395…`；S2 SHA完全相同；独立CLI SHA `52fe51786eee…`。两者均384000samples/1,536,000bytes、48k stereo s16le。
- 差异：
  - sample-frame0..447：MLT全为**exact zero**，CLI从0开始有信号；max diff4971/RMSE3008.64
  -448..1023：两者均有信号/priming startup，max5489/RMSE1121.50，不是稳定对齐区
  -1024..2047：max3/RMSE0.5376
  -2048..4095：max3/RMSE0.5762
  -4096..47999：max2/RMSE0.4305
  -48000..383999：max31/RMSE0.5005，偶发量化差异，无累积增长
- 整段384000 sample-frames有94,499个至少一声道字节不同；总体RMSE111.568由priming区主导。
- 在成熟区域post-2048搜索整数lag：**lag0 RMSE0.4934最小**；lag±1约208.51，lag±2约416.74。**没有整体时间轴错位或漂移**；差异是前导priming处理与解码舍入，不是丢帧/声道错/时间偏移。
- 但独立参考仍非逐byte一致，所以任意未锁定AAC M4A不列入“已验证byte-exact”；正式新路径对此类未锁profile默认不支持/旧路回退。不能用“误差很小”把前448帧差异隐藏掉。

## 4. 正式集成设计（仅设计，不实现）

### 4.1 接口分层与预览隔离

不把`light_audio_graph_1844.py`实验脚本直接搬到生产。正式新增内部独立模块（名字后续定），只服务**专用音频导出Worker**，不参与视频预览：

```text
classify_audio_export(project, sequence_id)
    -> Eligibility(mode, reason_code, fingerprint_inputs)

build_audio_export_plan(project, sequence_id, placeholder_provider)
    -> AudioExportPlan(effective graph description, provenance)

compile_audio_export(plan)
    -> AudioExportSession (仅audio PCM导出，不提供视频帧/正式preview能力)

legacy_whole_wav_export(...)  # 当前已有路径，原样保留
```

- `classify`/`build plan`是纯内存、声明式、可单测；没有全局状态，不改输入Project。
- 正式编译器`MltProjectCompiler.compile`默认行为不改；preview仍用它。音频Worker用独立`AudioExportSession`，导出方法/生命周期受限，避免把轻量session误用于预览。
- S1与S2不必共用同一图，只共享eligibility/元数据/接口类型；实现可分别验证。

### 4.2 S1 / S2选择（保守白名单）

1. 先执行与正式compiler相同的Project验证、sequence选择、enabled/nonempty音轨计算。
2. 无audible audio轨 → `silent`，不走PCM缓存/导出。
3. **S1纯音频工程**：无enabled非空真实视频轨（空video轨、disabled video轨不算实际视频）。
   - 正式专用builder仅构建enabled音频轨Playlist与原生mix，**不加color背景、不加虚构视频轨**。
   - 只用通过验证的音频源/轨道语义；AV音频轨保留原Producer。
4. **S2真实视频工程**：存在enabled非空且实际视频资产（kind=video且有视频帧）的video轨。
   - 克隆只读有效Project，给enabled video轨clip引用真实可解码、无音频、与sequence fps一致、时长覆盖source_out的H264小占位；音频轨/源/顺序/mix完全保留，现有compiler的color背景可留。
   - 必须由真实视频帧Producer避免color-only污染；占位是graph内部描述，不写回用户Project。
5. 混合/未知情况：如果video轨包含非视频资产、未知资产种类、模型shape不支持、或无法证明S2所有enabled video轨是真实视频→`unsupported`，回退旧WAV。不要为了统一代码把S1/S2合并。
6. 初始正式实现可将sample_rate限定48000、常见codec白名单和本项目实测参数；其余一律legacy。后续扩展需新增证据/版本，而不是直接放开。

### 4.3 原Project不污染与provenance

- Project/Sequence/Track/Clip/MediaAsset保持原模型；所有转换只在Worker内存中的effective clone或plan。
- 原Project JSON/资产路径/源范围不改，不把占位asset写项目文件、Undo栈、缩略图/导出素材库。
- `AudioExportPlan`保存只读provenance：mode S1/S2、原sequence/audio assets/replaced video clip IDs、占位版本/hash、模型shape版本、compiler/MLT/decoder版本，用于cache key与故障定位。
- 建议正式实现抽出canonical音频子图构建核心供默认compiler/S1共用或至少用差分测试锁定，防两套track/gap/mix逻辑漂移；但不在本轮重构compiler。

### 4.4 回退旧整段WAV的规则

- legacy路径保留默认/显式rollback；新路径通过独立feature flag/worker adapter接入，先影子验证/显式开关，不直接替换。
- **允许回退**：eligibility=unsupported、placeholder不可用/校验失败、音频图compile失败、Worker启动前失败、首个可用PCM发布前失败、实际解析出的长度与独立长度公式不一致（未播放任何新音频前）。
- **不允许静默回退到旧路径的时机**：已经向Feeder提交/播放了当前generation的PCM之后出现中途错误/长度不一致。此时必须停止当前音频、报告error/cancel新generation，由用户重试或显式重建；不可把整段WAV突然接到已偏移的播放头造成混合/错位。
- 回退状态/原因码必须可观测；不把回退隐藏成新路径成功。回退不得取消/删除旧WAV现有缓存。
- 无音轨silent不叫fallback；纯音频在新路径未启用/失败时可显式用legacy；旧WAV在纯音频上也有1845缺陷，回退并不能自动治愈所有纯音频工程——在正式接入前应保留旧行为并提示，不声称已修复。

### 4.5 失败不产生错误缓存

- 新音频缓存独立namespace/key，包含schema/MLT/decoder/占位fingerprint/完整canonical内容；绝不写旧WAV key。
- 可播放数据只能在generation完成Eligibility+图校验+首个数据完整性验证后发布；错误/回退run永不标记ready。
- 运行中generation/epoch标识；取消/旧epoch迟到chunks/完成通知不能promote到当前key。原子临时写入+发现截断/长度/SHA不符即删除/隔离，不能当cache命中。
- 因为完整流SHA只有结束时知道：progressive块可先作为“provisional”只供当前已准入generation；整代完全校验通过前不写持久ready manifest。失败即整代不可复用；具体chunk/cache实现后续做，不在本轮。
- legacy与新cache隔离，回退只读旧路径；缓存损坏走重建/回退，不静默播放错误数据。

### 4.6 占位素材生命周期与缓存

- 占位必须真实H264（或无音频有效视频帧）解码源，不能用MLT color generator替代。
- PlaceholderProvider按`(codec/profile,fps_num,fps_den,width=32,height=32,minimum_frames,runtime_version)`生成/查找；实际duration≥max source_out（可至少一帧率秒），probe验证kind video/has_audio=false/fps/length且计算SHA。
- 放应用管理的临时/cache目录，不放用户项目或已索引素材库；生成写唯一temp→probe/hash→atomic rename；失败清理partial。可用随应用签名的固定小占位资源避免每次ffmpeg生成依赖，需版本化/许可证/哈希。
- 版本升级变更fingerprint使旧音频缓存失效；启动/退出清孤儿partial；GC仅驱逐无活跃run且不当前/旧回退引用的占位。不得硬编码用户项目路径。

### 4.7 可独立测试的接口/放行门槛

正式实现后至少三类测试：

1. **纯逻辑单测**：eligibility决策表（S1/S2/silent/unsupported）、shape guard、Project不可变、placeholder key/生命周期、unsupported reason、无缓存副作用。
2. **PCM契约测试**：复用/扩展1844–1846独立Oracle corpus与canonical差分；S1纯音频多轨/AV/编码/fps；S2真实视频/AV嵌入音排除/gap/trim；未支持AAC profile确保回退而非“容差通过”。
3. **集成验收**：新正式builder经feature flag接入Audio Worker后重新真实300s production预览并发门槛、CPU/RSS、取消/Seek/失败注入/缓存原子性/多轮资源soak；不得仅凭实验脚本数字放行生产。

**只有这些正式实现测试通过后才切换默认；本轮只完成审查/设计，不进入实现。**
