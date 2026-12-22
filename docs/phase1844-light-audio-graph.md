# Phase 1.8.4-4 — 轻量音频图正确性验证

## 最终结论：**部分通过**

- **现有正式编译器实际支持的结构子集通过**：独立诊断入口的 **19/19支持工程**与完整图PCM字节数、SHA-256逐byte一致；2种不安全结构明确拒绝，没有静默降级。
- **CPU收益成立**：长300s standalone基准CPU **181.625s→69.922s（−61.5%）**，RSS OS峰300.93→117.55MB；支持集合总CPU221.094→100.718s（−54.4%）。
- **并发复验通过**：实际由本轮独立入口构建的轻量图跑完整300s真实production窗口，React显示 **29.928fps**，12/12提议门槛通过，PCM仍完整精确。
- **但不能宣布完整方案验收“通过”或可正式集成**：清单中的变速、音量/增益、静音关键帧、淡入淡出、音频转场、嵌套序列在现有Project模型和正式compiler中根本没有实现；因此无法把这些语义算作已通过覆盖。纯音频-only、没有非空真实视频producer的工程，现有MLT raw基准本身输出未初始化垃圾，诊断入口只明确拒绝，不能输出音频。
- 本轮只新增独立实验模块/脚本/证据/文档，**正式compiler默认行为、Host、Cache、Feeder、旧WAV路径均未改，旧方案未删除**。

## 产物与证据

- 独立轻量入口：[light_audio_graph_1844.py](../scripts/light_audio_graph_1844.py)。未导入任何生产模块；不会自动启用。
- 正确性/资源矩阵脚本：[verify_1844_light_audio_graph.py](../scripts/verify_1844_light_audio_graph.py)；完整数据：[phase1844_light_audio_graph.json](evidence/phase1844_light_audio_graph.json)。
- 真实300s并发：[verify_1842_preview_concurrency.py](../scripts/verify_1842_preview_concurrency.py)复用上轮bounded reader；数据：[phase1844_preview_concurrency.json](evidence/phase1844_preview_concurrency.json)。
- `.cache/phase1844`是生成的可复现诊断工程/占位素材，不入运行库。所有项目、轨道映射、占位文件SHA、CPU/RSS/墙钟都在原始JSON。

## 1. 正式compiler审查

审查对象：[compiler.py](../src/mediastudio/engines/mlt/compiler.py)与[project.py](../src/mediastudio/core/project.py)，未改它们。

### 1.1 Producer与AV素材

- 每个clip在`build_clip_producer`中都通过`mlt.Producer(profile, str(path))`新建Producer。即使多个clip引用同一个MediaAsset，也各自new一个Producer，不共享实例。
- AV MP4包含视频流和音频流，但**不是靠拆流Producer分别取**，而是同一文件Producer按轨道的`hide`掩码决定输出：
  - 音频轨`hide=1`：隐藏视频，只保留音频流；AV素材的音频来自这里。
  - 视频轨`hide=2`：保留视频，隐藏嵌入音频；视频轨上AV文件的音频不会进PCM。
- 因此不能把“AV素材”整体替换成无音频占位：音频轨上的AV Producer必须保留原文件。本入口只替换**enabled video轨道**的clip引用；enabled audio轨、clip source range、asset全部保持原样。
- 基准与轻量phase12里多个视频轨使用带音频的a1/a2 AV素材，PCM仍逐byte一致，验证了视频轨嵌入音频未泄漏。

### 1.2 轨道、空隙、裁剪与映射

- enabled、非空音频轨先加入Tractor（按其工程顺序），每条Playlist设`hide=1`。
- 然后总是植入一条固定时长黑色背景Playlist（`hide=2`）。
- 再按工程顺序加入enabled非空视频轨（`hide=2`）。
- 对每条轨的clips按顺序游标：
  - `timeline_start`之前用`playlist.blank(gap-1)`插入空隙；
  - `playlist.append(producer, source_in, source_out-1)`，即`source_out`exclusive；
  - 1:1 CFR映射，clip时长=source_out-source_in，无变速、无帧率conform。
- 验证要求asset.frame_rate与sequence一致。track.enabled=false、空轨不加入图，列入info跳过列表；clip锁`locked`不改变渲染。
- 多音轨：第一条enabled audio是MLT mix base；每条额外audio轨用原生`mix` transition、`always_active=1,sum=1,accepts_blanks=1`，plant到base与b_track之间做加法混合。本轮多轨、禁用一轨、交错轨道顺序都实测。

### 1.3 音频处理：现有模型/编译器实际范围

| 要求项 | 审查结论 |
|---|---|
| 音量/gain、静音enabled、关键帧 | Clip没有volume/gain/filter字段；没有逐clip静音或关键帧API。只有Track.enabled整轨禁用，已测。 |
| 淡入淡出 | 无audio fade模型，也无MLT filter/transition注入 |
| 音频转场 | `Sequence.transitions`只是保留描述符，`compile`明确记入`ignored_transition_ids`，没有渲染；`audio_mix_transition_count`仅指多音轨加法mix |
| 播放速度 | Clip/MediaAsset无speed属性；compiler不set_speed，始终1:1 native append；`set_speed(1.0)`只在导出前复位时钟 |
| 嵌套序列 | Track/Clip只能引用文件MediaAsset；没有sequence引用类型；compiler只为一个选定sequence建文件Producer图。项目可含多个sequence但只编译选中的那个。 |

**所以清单中这些处理项不是“本轮没测到”或轻量入口丢了；是正式完整图本身就没有实现。** 不能伪造测试结果；若将来模型/compiler加入这些字段，独立入口的schema guard会拒绝未审计的新模型shape。

## 2. 独立轻量入口设计

函数：`build_light_audio_project(...)`返回克隆Project+审计元数据；`compile_light_audio_graph(...)`用未修改的`MltProjectCompiler`编译克隆并返回session。默认生产compiler无任何变化。

步骤：

1. `project.validate(check_files=True)`，不修改输入Project对象。
2. **模型shape fail-closed guard**：核对Project/ProjectSettings/Sequence/Track/Clip/MediaAsset/Transition字段集合。如未来新增未知语义字段，立即`unsupported_project_model_shape`。
3. 找选中sequence的enabled非空音/视频轨。无音轨→明确拒绝`no_enabled_nonempty_audio_track`；有音轨但无非空视频轨→拒绝`no_enabled_nonempty_video_track`。
4. 根据sequence fps/所有video clip的最大source_out生成/复用32×32、H264、`has_audio=false`的纯黑占位MP4（ffmpeg libx264 ultrafast yuv420p，至少一个fps时长以避开脆弱1帧视频）；用probe核对kind/video/no-audio/fps/duration。
5. 只对enabled video轨：每个clip的`asset_id`改为占位资产，保留clip id/timeline_start/source_in/source_out/name与轨道顺序；占位长度覆盖所有source_out。
6. enabled audio轨、音源、混音顺序原样保留；保留原资产并解析为绝对路径，新增一个占位MediaAsset；保留transitions描述符原样（基准也忽略）。
7. 克隆validate后交给原compiler。输出metadata记录替换轨/片段数、保留音频资产/片段/顺序、占位文件hash等。

### 明确不支持/拒绝

- 纯视频无音轨：没有PCM可比较；`no_enabled_nonempty_audio_track`，不是静默输出。
- **纯音频只用音频轨、没有enabled非空video轨**：Phase1843已发现这种MLT raw输出是满幅垃圾/未初始化值；本轮再次看到无视频轨时基准损坏。入口拒绝`no_enabled_nonempty_video_track`，绝不拿这样的错误O​​racle去宣称匹配。该问题需要另行修复/审查正式monitor，不属于本轮。
- 未来模型shape变化：schema guard拒绝。
- 占位生成/探测错误：明确异常码，不降级输出。

## 3. 正确性测试集

方法：同环境fresh MLT子进程，比较完整原图`avformat` raw stdout与独立入口克隆的s16le48k stereo stdout。必须**总bytes相同且完整SHA256相同**才算exact；不比较“听起来差不多”。CPU为子进程全线程、RSS为OS PeakWorkingSet，包含compile+run，小样例受启动成本影响。

### 3.1 支持工程19/19逐byte一致

SHA列是基准与轻量图共同完整SHA-256，可在原始JSON逐项核对。

| 工程/覆盖 | PCM samples | 共同SHA-256 | 基准CPU s | 轻量CPU s | CPU降% | 基准→轻量墙钟s | 基准→轻量RSS MB(OS峰) |
|---|---:|---|---:|---:|---:|---|---|
| phase12_multitrack：3视频轨含AV内嵌音轨、2 AV音轨、多轨/偏移/裁剪/嵌入音排除 |384000|`22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653`|4.297|3.031|29.5|1.689→1.438|171.58→97.04|
| phase12_audio_trims_gaps：A1拆两段带trim/首尾及内部gap；A2偏移trim |384000|`3aef419afee0091a93cefc7024383b1cb466daee3f5374692be245b494e96c74`|4.438|3.281|26.1|1.651→1.412|176.98→103.53|
| phase12_disabled_audio_track |384000|`9be0623d1df79ae9d678f841e9a9922175a028c5d924bb63364b533ba74c8529`|4.062|3.141|22.7|1.535→1.314|167.71→91.16|
| phase12_reordered_tracks交错顺序，同PCM |384000|`22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653`|4.141|2.703|34.7|1.540→1.374|150.59→85.97|
| independent_pcm_gap_trim：纯视频v1_base+独立PCM WAV音轨、lead gap/source trim |99200|`7abc95cc7ed9c8a546d4bae71aba5315bea13650caf9b55d136b43e1410a4e10`|1.531|1.141|25.5|0.620→0.603|127.61→64.12|
| codec_aac_m4a独立音频素材 |115200|`3db38e50db03a9ee6b9e18ec6d59ef4ca2187f6907c96c4cf0181cdd271b3c4c`|1.562|1.156|26.0|0.608→0.530|128.67→64.54|
| codec_mp3 |115200|`74ee408143c5755068ce26136a5ee2ada54615c18df67f53db03207f38459b9f`|1.500|1.156|22.9|0.609→0.566|127.60→63.97|
| codec_flac |115200|`ec4c19c78e0bedd8a2fdbe637e4eaae0382c7a8eb4148060c88b1c670adfaa38`|1.562|0.922|41.0|0.624→0.564|127.21→63.78|
| codec_opus |115200|`92ebe276de807d6fe5897928ee78fedf3c2a76adc972b341408e9635fe7853a9`|1.422|0.969|31.9|0.552→0.484|127.55→64.14|
| silent_pcm_track：音轨存在但全零静音内容 |96000|`fec9afb531a8e036eba1d81651896e1b2c1f78b0234dbadc8e7549563f09407b`|1.328|1.078|18.8|0.575→0.494|127.49→63.88|
| fps30_126 |201600|`44f378dc9de9d7155ff4e00380ede96cd18744e0976172bcceb21042fb228f48`|1.547|1.484|4.1|0.799→0.696|71.53→69.20|
| fps25_105 |201600|同上`44f378…`|1.453|1.344|7.5|0.682→0.615|70.93→68.60|
| fps24_101 |202000|`5b1985ef069c12b387b7180e007f2bb10c1ccb7357337b260431d85ccd5458d0`|1.422|1.453|**−2.2%**|0.649→0.680|70.76→68.63|
| fps60_252 |201600|`44f378…`|3.078|2.359|23.4|1.233→1.155|76.76→73.46|
| fps23976_101（24000/1001） |202202|`238be1b3d2349296ef218d4dbaee50f6f006351ef6b29c115752bff8509ffa6e`|1.266|1.203|5.0|0.649→0.643|70.61→68.04|
| fps27000_113（27000/1001） |201090|`27383d431ad93d590430559bb2e3176f37fa30852c6d743c6638f6236a01d838`|1.453|1.281|11.8|0.694→0.652|71.18→68.61|
| ntsc30000_240（30000/1001 AV） |384384|`9068ef6a632821cde2658cfe5de8f8bdac5d03ba1834d2d6760c68a50486eef1`|2.688|2.547|5.2|1.286→1.147|81.66→73.85|
| ntsc30000_31（NTSC短/尾） |49650|`8a67bab396532067220e22dcc98aebf612f9683f70a9a734798002c2709d6a00`|0.719|0.547|23.9|0.377→0.352|74.22→67.15|
| **long300_av_single_tracks** 300s/9000帧、38视频clip+38 AV音频clip |**14400000**|**`32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10`**|**181.625**|**69.922**|**61.5**|**84.205→45.399**|**300.93→117.55**|

注：silent PCM共同SHA也是384000个全零字节的SHA-256；测试断言使用原始JSON的完整等值。

### 3.2 资源/性能结论

- 全部支持集合总CPU **221.094s→100.718s = −54.4%**；总墙钟100.577s→60.118s。
- 长工程是主要目标：CPU−61.5%、墙钟−46%、OS峰RSS约−60.9%；它证明CPU开销确实下降。
- 小样例包含固定启动/compile成本，收益不一致：fps24_101轻量一次高约2.2%（1.422→1.453 CPU秒），18/19 cases下降；不能声称每个工程都更快，也不能据小样例微小差异作结论。长工程和集合总体收益明确。

### 3.3 明确拒绝项

| 工程 | 结果 |
|---|---|
| unsupported_pure_video_no_audio：纯视频，无音轨 | `no_enabled_nonempty_audio_track`明确拒绝；无PCM预期 |
| unsupported_audio_only_no_video：独立WAV纯音频项目、无非空视频producer | `no_enabled_nonempty_video_track`明确拒绝。完整图raw基准在这种结构上输出未初始化满幅垃圾（Phase1843数据；本轮未用它当有效匹配） |

两个拒绝都符合预期；不把失败/不支持变成全零或近似PCM。

## 4. 完整300s真实production窗口并发复验

只有前述支持矩阵全部exact后才运行。使用本轮入口实际构建的`long300_av_single_tracks.light.project.json`（不是1843手写诊断克隆）作为连续MLT source；原型bounded Reader同进程normal优先级、cap384000bytes(2s)、实时SHA sink；正式production `TimelineWindow`、production React/QtWebEngine/WebChannel、640×360、旧暖WAV/ffplay保持工作，仍不替正式音频链路。

| 场景 | React显示fps | 回执/通知 | 请求→显示mean/p95 ms | 滞后p95/max帧 | 心跳p95/max ms | 宿主CPU%单核 | 生成平均CPU%单核 | 生成RSS峰MB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1.8.3正式基线 |29.964|8990/8998|32.977/45.024|1/2|20.809/23.516|227.8|—|—|
| 1843诊断占位图并发 |29.927|8979/8999|35.246/46.949|1/4|20.879/39.900|238.0|30.5|225.23|
| **1844独立入口构建图并发** |**29.928**|**8979/9000通知；DOM accepted9001**|**34.507/46.963**|**1/3**|**20.818/34.218**|**241.5**|**30.5**|**224.54**|

本轮完整run细节：

- playback wall300.022s，末帧8999 paused、最后帧React显示回执正常；React拒绝0。
- 显示回执8979；全部12项提议gate为true：fps≥29、心跳p95≤25/max≤50、显示回执mean≤40/p95≤50、lag p95≤2/max≤4、零拒绝、自然末帧、buffer不越限、完整PCM exact、zero starvation。
- prototype实际收到并消费57,600,000bytes，SHA `32bc4fb2…`完整见JSON = canonical；rc0、Reader退出、Buffer峰384000=cap、max lag bytes0。
- 首PCM459.122ms、预缓冲填满786.994ms；旧WAV audio wait0.035s、status ready。
- 宿主CPU241.5%单核，生成30.5%；对比1843近似一致，均较原重图并发宿主279.1/gen86.8/RSS411明显好；仍略高于无生成基线227.8。请求p95距50ms门槛约3ms，需保留余量风险。
- Preview Worker cleanup：thread_finished=true、thread_running=false、sessions1/1、live0、max1、same_thread=true。旧整段播放未改。

## 5. 最终判定与限制

**部分通过。**

可以认可：

- 在现有compiler实际支持的静态图语义内，独立入口广泛语料PCM精确；
- AV音频保留、视频轨嵌入音频排除、多轨/空隙/trim/禁用/顺序/编码/fps/NTSC/静音都通过；
- 不支持结构明确拒绝，CPU确实下降，完整300秒并发通过。

不能认可为完整/正式可集成：

- 请求清单中的音量、gain、静音关键帧、淡入淡出、音频转场、变速、嵌套序列在正式模型中不存在；没有对应PCM标准或实现，不可宣称已覆盖。
- 入口是诊断脚本，依赖ffmpeg生成32×32占位H264与克隆Project；没有改正式compiler，没有默认启用。正式实现需决定占位图生成/缓存/版本/失效及是否用更原生方式。
- 无真实非空视频轨的纯音频工程目前明确不支持；正式monitor在这一边界本身有错误PCM风险，应单独修复而不是由轻量方案掩盖。
- 余量较窄、长期资源/多轮soak及更广素材（复杂AV编码、长多音轨）尚未验收；本轮只bench300最长规模。

**本轮完成，建议先评审这些支持边界与占位图实现方式，再决定是否作为后续正式接入前置；不要直接把诊断入口当生产compiler替换。**
