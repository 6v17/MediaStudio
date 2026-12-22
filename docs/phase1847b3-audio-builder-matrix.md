# Phase 1.8.4-7B-3 — S1/S2 轻量音频图差异验证矩阵

## 状态与结论

**7B-3完成：通过“声明支持范围内的PCM逐字节一致性”验证，不接7C。** 本批只新增验证脚本/证据/报告，**未扩展或修改生产Builder、Planner、canonical compiler、Host、Cache、Feeder、旧WAV或前端**。

- 验证脚本：[verify_1847b3_audio_builder_matrix.py](../scripts/verify_1847b3_audio_builder_matrix.py)
- 原始证据：[phase1847b3_audio_builder_matrix.json](evidence/phase1847b3_audio_builder_matrix.json)
- 证据文件SHA-256：`a11320f7e4652828e96f63f9902c8095b4b96e81980c7282a93f767f1ab8b0cd`
- 版本：`0.29.0a0`
- 结果：**26个真实MLT PCM用例全部通过**；S1 12、S2 14；另记录8项边界/拒绝/已知缺陷证据，并完成连续构建、失败恢复、native释放检查。

这是声明范围内的矩阵通过，不是“任意项目/任意编码/任意采样率兼容”或“音频优化已集成”的声明。

## 1. 参考Oracle：不能把已知坏的纯音频Canonical输出当正确答案

### S2视频工程

对原始Project**不改任何轨/素材**，使用未改`MltProjectCompiler`完整图输出WAV PCM，和S2 Builder输出逐byte比较。14/14 exact。

### S1纯音频工程

未改canonical compiler对无真实视频源的纯音频工程有Phase1845已定位的color背景污染，不能充当正确Oracle。矩阵中重新记录一个实例：

- 独立单WAV oracle SHA：`bea77d456bea…`
- 未改canonical在原纯音频工程上输出SHA：`7f9fae8879d9…`
- **不相等**，确认不能以其坏PCM作为通过标准。

S1因此使用两个共同参考：

1. **独立已知源PCM / 整型加法整型求和Oracle**；
2. **测试专用“救援clone”上的未改Canonical Compiler**：只给clone加一条有效真实无音频视频轨，避免纯音频背景缺陷，不改原Project、不保存、不让S1使用这条轨；其canonical PCM必须同时等于独立Oracle。

S1 12/12均同时满足：`S1 == 独立Oracle == canonical救援clone`。这是验证手段，不是生产回退或正式图结构。

## 2. 26个真实MLT用例

全部输出为48000Hz stereo s16le raw PCM，逐byte比较并记录长度/SHA-256。

### 2.1 S1：12/12

| Case | 帧/采样数 | PCM SHA前12 | 结果 |
|---|---|---:|---|
| 三音轨/六clip trim+gap+重叠 |120 /192000|`15f7d1e5e9ab`|三向exact|
| 重排+禁用中间B轨 |120 /192000|`6e710509ab0d`|三向exact|
| 两tone轨+第三全零PCM轨+尾静音 |120 /192000|`312ae297964d`|三向exact|
| 单轨leading gap+source trim |47 /75200|`bea77d456bea`|三向exact|
| AV只出现在audio轨（H264/AAC） |240 /384000|`9be0623d1df7`|三向exact（独立Oracle为FFmpeg CLI `-vn`解码）|
| fps30/1 |30 /48000|`fa2c18bbbd3e`|三向exact|
| fps25/1 |30 /57600|`ef854065bc42`|三向exact|
| fps24/1 |30 /60000|`34c7f1680437`|三向exact|
| fps30000/1001 |30 /48048|`a09530222f59`|三向exact|
| fps24000/1001 |24 /48048|`a09530222f59`|三向exact|
| fps27000/1001 |27 /48048|`a09530222f59`|三向exact|
| fps60/1 |60 /48000|`fa2c18bbbd3e`|三向exact|

三音轨场景包括：

- A轨两clip：timeline0..39来自source10..49；timeline45..74来自source60..89 → leading?无，有内部gap40..44及重叠；
- B轨两clip：timeline15..74、85..104；
- C轨两clip：timeline30..74、80..119 → trim、gap、第二段与B/A交叠；
- 每轨clip数量不同（2/2/2共6），总时长由最晚clip120帧决定。

禁用/重排场景工程顺序为`C(启用), B(禁用), A(启用)`；启用的C第二段与禁用的B尾部clip都到120帧，但B音频不参与；启用相对顺序C,A保留。该场景含内部空隙/重叠，不担任“整段尾静音”证据。

`silent_track_tail`中两tone轨实际贡献到104帧，第三轨为启用且内容全零PCM，延伸到120帧，提供真实尾部零样本而不是省略该轨。

### 2.2 S2：14/14 直接等于同工程Canonical

| Case | 工程要点 | PCM SHA前12 | 结果 |
|---|---|---:|---|
| phase12 real full |3视频（含AV嵌入音）+2 AV音频轨 |`22ec5d2c3e2a`|direct exact|
| phase12 trimmed/split/gaps |A1拆两段trim/gap，A2 trim+offset |`3aef419afee0`|direct exact|
| phase12 reordered |video/audio工程顺序交错 |`22ec5d2c3e2a`|direct exact|
| phase12 disabled audio |A2禁用，仅A1 |`9be0623d1df7`|direct exact|
| phase12 disabled/empty video |V3禁用+enabled空video轨+disabled额外video轨 |`22ec5d2c3e2a`|direct exact|
| 三音轨/三视频轨 rich |6音频clip+3视频clip，纯H264+两个AV嵌音，轨交错 |`15f7d1e5e9ab`|direct exact；另与独立音频Oracle三向exact|
| AV只在video轨 |视频仅a1_blue AV；音频两独立WAV，trim/gap/重叠/tail |`e35f804f745b`|direct exact；另与独立Oracle exact|
| fps30/1 |真实H264占位+已知PCM |`fa2c18bbbd3e`|direct+独立源exact|
| fps25/1 | |`ef854065bc42`|direct+独立源exact|
| fps24/1 | |`34c7f1680437`|direct+独立源exact|
| fps30000/1001 | |`a09530222f59`|direct+独立源exact|
| fps24000/1001 | |`a09530222f59`|direct+独立源exact|
| fps27000/1001 | |`a09530222f59`|direct+独立源exact|
| fps60/1 | |`fa2c18bbbd3e`|direct+独立源exact|

rich场景中，三条音频轨为上面的六clip组合；三个视频lane分别使用真实纯H264和两个真实带AAC的AV源。S2图的PCM与只含三张PCM音轨的独立算术Oracle一致，说明原AV视频轨内嵌音频没有混入。

S2 `AV只在video轨`：video lane完全不含独立PCM资产，音频仅两张PCM WAV轨；输出不仅等于canonical，也等于独立PCM求和Oracle。原AV的AAC没有进入输出。

所有S2用例均记录：

- plan mode S2；
- caller-provided真实H264占位codec、无音频、fps匹配、帧数/MLT长度覆盖；
- `uses_color_as_placeholder=False`；
- audio相对顺序、video lane ID、audio clip count、placeholder clip count、mix count；
- 每case native close后`closed=True`、`tractor/profile/mlt=None`、owned清空；
- canonical direct reference仅用于验证，没有写回Project。

## 3. 明确不支持/未声明边界（8项证据）

1. **未改canonical原纯音频缺陷复现**：S1独立Oracle `bea77d…`，canonical坏输出`7f9fae…`，不等；仅作为“为何S1不能直接用原canonical当Oracle”的证据。
2. **非48000Hz S1**：默认plan `mode=unsupported,reason=unsupported_audio_sample_rate`；S1 Builder拒绝`S1AudioGraphNotEligible`，没有构建/PCM。
3. **非48000Hz S2**：同reason；S2拒绝`S2AudioGraphNotEligible`，即使提供了合法占位也不构建。
4. **4条音频轨**：超过默认已验证policy上限3，`unsupported_audio_track_count`；S1拒绝，不偷偷用新图。
5. **4条视频轨**：`unsupported_video_track_count`；S2拒绝。
6. **audio-only资产放到enabled video轨**：canonical `Project.validate`问题列表为空（已知模型宽容），planner必须明确`unsupported_video_track_asset`，S2拒绝，不输出看起来成功的PCM。
7. **无任何可听音轨（silent）**：`SILENT / silent_no_audio_tracks`；S1/S2都不构建、无PCM，不算fallback错误。
8. **AAC未验证profile**：引用tracked 1846证据；生成的AAC M4A S1=S2但不等独立CLI（94499 sample-frames不同，前448帧MLT全零，post-2048 lag0最小RMSE0.4934，无时间轴漂移；不是bit-exact）。继续归为runtime `decode_profile_authorized`未授权/不声明byte-exact支持，不使用容差放行。

允许显式放宽Policy不等于自动获得验证；矩阵默认仍48k、最多3音轨/3视频轨。非48k和更复杂轨数不在本批声明支持范围。

## 4. 连续构建、失败恢复与native释放

验证脚本实际执行：

- S1：连续5次`build→WAV PCM→close`，每次精确等于已知源；每次closed/owned=0/profile/tractor/mlt释放。
- S2：连续3次真实占位`build→export→close`，每次精确等于canonical及已知源；每次native释放检查通过。
- 失败注入S1/S2：真实WAV为30帧，模型/asset/clip错误声明29帧；结构plan仍可通过，但Builder打开producer发现metadata mismatch，分别抛`S1AudioGraphError`/`S2AudioGraphError`。不返回图、不输出PCM。
- 失败后立即同进程重建：S1恢复输出等于独立Oracle，S2恢复输出等于canonical，close后native释放检查通过。失败没有污染后续图。
- Builder本身不写任何PCM/缓存文件；PCM WAV输出全部由验证脚本的测试Consumer写验证目录。

## 5. 声明支持范围 vs 未证明

### 本矩阵实证范围

- 声明的默认结构policy：48000Hz stereo s16le输出、最多3 enabled音轨/3 enabled视频轨；
- S1：纯音频无真实视频轨（空/禁用video不算）；
- S2：真实enabled视频轨，调用方提供匹配fps/全时轴的真实H264无音频占位；
- 支持的音频图语义：enabled轨相对顺序、Producer/trim、leading/internal gap、重叠、加法mix、尾部静音、禁用/空轨、AV音频轨保留、AV视频轨嵌入音排除；
- 7种rational fps：30、25、24、60、30000/1001、24000/1001、27000/1001。

### 仍未证明/不在本批

- AAC所有编码profile/容器/decoder版本逐byte一致；只保留已验证fixture和已知未授权profile边界。
- 非48kHz、>3音轨/视频轨、极端素材数量长度、其他codec生产输入全部兼容；
- 长300s并发/CPU/RSS/取消/Seek等7C/生产集成性能指标。本批是正确性差异矩阵，不是性能/并发/soak验收。
- S1/S2 Builder没有Consumer、Session、continuous stdout、缓存、Worker或fallback责任；这些仍待7C。

## 6. 复现

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe scripts\verify_1847b3_audio_builder_matrix.py
```

脚本在`.cache/phase1847b3`生成测试用WAV/H264 fixtures、读取真实phase12样例；真实MLT执行后写回上述evidence JSON。生产文件无变更。既有Python全量仍为上一提交验证的**182 passed in82.59s**；本批没有新增/改动pytest测试或生产模块。

**7B-3到此结束。下一步若获准才进入7C：独立AudioExportSession与continuous PCM stdout；本轮不改正式播放链路。**
