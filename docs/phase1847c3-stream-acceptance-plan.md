# Phase 1.8.4-7C-3 — 真实项目连续消费/资源/并发只读验收方案与指标定义

## 0. 状态与边界

**仅方案与指标定义，尚未执行7C-3实验。** 7C-2被验收为独立连续流能力；本计划不接Feeder/TimelineWindow/UI/Compiler/旧WAV路径，不改任何生产模块。实验harness只调用7C-2公共入口/只读性能观测，不把candidate交正式播放。

- 版本：`0.33.0a0`（方案阶段）
- 已有基线：240项全量通过、7C-2真实MLT PCM正确性通过、原生资源/取消协议通过。它们不等于真实时长并发性能通过。
- 旧证据只作方法/门槛参考：1842完整旧图并发失败（23.6–24.4fps），1844轻量诊断图并发12/12通过。7C-2新worker/Session/Consumer实现和进程边界必须重新测，不能直接继承1844数字。

## 1. 要回答的问题

1. **冷启动/独立流**：真实项目首块多久到？全部PCM多久交付？实时消费是否有欠载？buffer高水位多少？
2. **长时运行**：连续300s/full-real-time消费时，host/worker CPU、RSS、线程、handle、Worker生命周期怎样？多轮是否增长/残留？
3. **Seek/多epoch**：连续新epoch是否新PID/fresh图？旧worker取消到确认退出多久？连续切换是否残留/拖慢下一epoch？
4. **与真实视频预览并发**：在真实production窗口/React显示/预览配置下，candidate流sidecar同时生成、harness按实时速率消费时，预览FPS/显示延迟/时钟滞后/GUI心跳是否仍过既有门槛？PCM是否完整且无欠载？
5. **只读对照旧WAV**：旧整段WAV准备路径的冷/热延迟与CPU/RSS，和独立连续流的首块/完整交付/CPU/RSS差多少？哪些指标可比较、哪些不能？

**不能回答：**candidate未接Feeder/未实际出声，不能宣称端到端听感、音画同步、切歌无缝或用户体验改善。7C-3只判断独立流能否在真实资源条件下过闸，并为以后Feeder联调提供基线。

## 2. 只读harness设计（将来实现于scripts验证工具，不进产品运行路径）

### 2.1 角色隔离

- **production UI子进程/窗口**：使用现有真实TimelineWindow/视频预览与只读观测；禁止为测试改TimelineWindow，不把candidate PCM交给它播放。
- **PCM harness进程/普通工作线程**：只调用`AudioExportSession.start_pcm_stream`、`PCMChunkReader.read_chunk`、`finish/stop/close`；每epoch fresh worker/Graph/Session/Consumer。
- **实时SHA sink**：按1×实时节奏消费，不存整段PCM到内存；累计bytes/SHA/欠载/水位到小型证据。
- **采样器**：独立低频只读采样host/worker CPU、RSS、线程/PID、GUI已有遥测；不改变调度优先级，不加Qt主线程工作。
- 旧WAV对照arm只观察/运行现有路径，不替换、不编辑其配置或代码。

### 2.2 消费模式

- **冷/快读模式**：持续尽快read到b""，记录首块/首1s PCM完成/总drain/full SHA/peak buffer；用来测生成端能力与启动延迟，不是播放体验。
- **实时消费模式**：用单调时钟，从约定playback起点按192000bytes/s（48k stereo s16le）；记录buffer水位、是否欠载。建议显式cap=384000bytes（2s）、chunk=16384或32768bytes，预缓冲目标≤cap并在每arm记录；不改7C-2默认。
  - 若到应消费时间buffer无足够data，记欠载区间/字节缺口，不把EOF误当消费完成；继续处理至全部PCM已消费并终态验证。
- **暂停/取消/Seek**：stop旧epoch→等待终态/worker死亡/reader/coordinator退出→释放→新epoch。并发Seek场景另测控制线程stop与读线程、旧/新交接；不假装已接播放。

### 2.3 对照arms

| Arm | 内容 | 用途 |
|---|---|---|
| A preview-only | 真实视频预览，无音频生成/无旧WAV准备 | 机器/预览基线 |
| B old-WAV read-only | 现有整段WAV路径按通常可用方式运行/准备；冷、热缓存分开 | 旧路径延迟/CPU/RSS对照 |
| C candidate S2 | 7C-2独立流+实时SHA sink+真实预览，不输出到ffplay | 新流并发资源/预览影响 |
| D candidate S1 | 真实纯音频工程（无视频轨）独立流；需要预览并发时仅由另一个等价视频工程驱动预览，不混入同一Project语义 | 纯音频路径基线 |
| E standalone candidate | 无预览，冷快读/实时/长时 | 独立性能预算 |

验证工程：

- 真实phase12（S2 AV，240帧/8s）用于冷启动/Seek/正确性快速检查。
- 既有真实bench300（S2，30fps/9000帧/300s）用于full长度资源与预览并发；caller提供已验收真实H264占位，不实现Provider。
- 真实S1纯音频长工程（从bench/phase12合法音频轨派生并保存为测试fixture）用于S1长时/实时。两份工程必须保持明确来源/哈希。

## 3. 指标定义（全部单调钟/采样原始值，不只给均值）

### 3.1 启动、交付、实时性

- `t_call_start`：调用start_pcm_stream前；`t_handle_return`：返回handle；`t_first_chunk`：reader首次返回非空；`t_eof_observed`：首次读到b""；`t_terminal`：finish/result终态。
- `launcher_latency_ms=t_handle_return-t_call_start`。
- `first_chunk_from_call_ms=t_first_chunk-t_call_start`；`first_chunk_from_return_ms=t_first_chunk-t_handle_return`。给出每轮值、p50/p95/max、轮数。
- `first_1s_audio_ready_ms`：累计合法PCM达到1s对应192000bytes的时刻减call；首块/首1s用于体现增量到达而非整段完成后才可用。
- `audio_duration_s=consumed_pcm_bytes/192000`；`full_drain_wall_s=t_terminal-t_call_start`；`generation_realtime_factor=audio_duration_s/(t_last_pcm_received-t_first_chunk)`（另报整call口径）。
- correctness：expected/delivered/consumed字节、SHA-256对canonical/chunks；终态COMPLETED、worker rc0、Consumer rc0/stop、cleanup flags。
- `buffer_watermark_bytes`：周期性采样buffered_bytes的max/mean/p95，并以result.peak_buffer_bytes为权威hard max；必须≤capacity且≤expected。
- 实时欠载：以playback起点计算`ideal_consumed_bytes(t)=192000*(t-play_start)`（play开始前预缓冲单独列）；`deficit_bytes(t)=max(ideal-consumed,0)`采样max、非零持续时间、欠载事件次数。预缓冲应计入offset并在所有arm一致。`starvation_events`只在流仍应有数据且未完成时计；完成后正常尾不算欠载。
- result终态合法完成但harness提前认为EOF/最后buffer未排空，记harness bug，不能报告合格。

### 3.2 资源

- CPU以单核百分比：`delta(process_cpu_time)/delta(wall)*100`；分别报UI/harness host进程、每个worker进程。worker报告创建到退出总CPU秒/平均单核%；host报采样均值/峰、总CPU秒。
- RSS：worker OS PeakWorkingSet，另报采样工作集max/mean；host进程工作集max/mean/结束值。统一MB MiB口径并在原始JSON注明。
- 线程：Python reader/coordinator名字计数、host OS线程数采样；epoch后必须回基线（允许其他系统线程噪声需同时记录）。
- handle：只读OS handle count采样/前后差；解释噪声，不把Python句柄数当OS handle。
- 进程：worker PID、退出时间、returncode；终态后poll非None，旧PID不复用视为新epoch（PID集合去重）；检查无worker/子进程/租约。
- 前后/多轮趋势：RSS斜率/首轮到末轮增长、线程/handle净差、未回收lease数、未退出worker数。不得有持续无界增长；具体预算先记录基线后定验收阈值，不以均值掩盖峰值。

### 3.3 预览/UI（沿用1842/1844口径与门槛，不降低）

- React实际rAF显示fps、显示回执数/拒绝数、请求→显示回执mean/p95、时钟滞后p95/max帧、GUI心跳p95/max ms。
- 自然播放到末帧（非强制截断）；最终显示回执正常；视频正确性/已有帧校验保留。
- 预览既有gate：**fps≥29、心跳p95≤25ms/max≤50ms、请求→显示mean≤40ms/p95≤50ms、lag p95≤2/max≤4、React拒绝0、自然末帧、最后帧显示正常**。candidate并发也必须同时过这些门槛，而不是拿整体avg掩盖。
- PCM stream gates：full bytes/SHA exact、COMPLETED、zero starvation（实时arm）、buffer不越cap、worker正常/取消按arm符合、无资源残留。取消arm可非正常退出但必须CANCELLED/forced且回收确认。

### 3.4 旧WAV vs candidate可比较指标

- 冷WAV准备：调用至完整WAV ready的wall/CPU/hostRSS；candidate：first-chunk、首1s ready、完整消费wall/CPU/RSS。
- 热WAV已有cache：ready后启动/恢复延迟；candidate没有对应正式缓存，不比较“热命中”。
- 并发预览：旧WAV准备/恢复与candidate实时流分别对FPS/延迟/心跳/CPU/RSS的影响。
- 旧WAV整段先完成后可用，candidate增量首块/流式内存边界；二者不是相同交付模型，不能用单个总墙钟宣布用户体验改善。
- 实际出声/音画同步/暂停恢复听感留待Feeder集成后AB；7C-3报告必须明确“未验证端到端体验”。

## 4. 实验批次（先预检→短→full，不先跑结论）

### Stage P0 harness/测量自检（无性能结论）

- 合成/真实小流校验采样时钟、SHA、欠载计算、EOF后drain（防止1842曾出现的“提前EOF=消费完”harness bug）。
- 验证所有阻塞调用只在工作线程；重复短epoch确认无残留/观测不干扰。

### Stage S 独立流

- cold phase12 S2、S1各至少10个fresh epochs：首块/首1s/全drain/peak/launcher/失败数/PID唯一。
- realtime standalone phase12与bench300：buffer水位/欠载/peaks；300s至少完整一轮，做多轮连续（建议至少2–3轮，资源增长单独报告；具体重复数在预检后确认，不靠短测代替）。
- worker CPU/RSS/host threads/handle/lease；full SHA。

### Stage T Seek/多epoch

- phase12按合法严格可整除suffix起点（如0,5,10,...）连续20–30次新epoch，每轮新PID/fresh图，校验suffix exact/旧worker退出/无残留。
- bench300在0/90s/中段/后段多个Seek，旧epoch stop→终态/确认死亡后新epoch；记录stop-to-worker-exit/stop-to-terminal、下一次first-chunk、残留。
- 一轮取消/失败注入后同进程恢复真实流，确保旧资源不影响；这不代替7C2协议测试。

### Stage C 真实预览并发

- 同一机器/同一bench300/同一预览/生产构建；先quick preflight诊断harness，再**full300s**。短测不得代替full并发结论。
- Arms A/B/C/D按第2.3节；至少覆盖S2 candidate+preview与preview-only/old-WAV对照；S1长时独立/并发报告。避免并行跑多个实验互相污染；记录执行顺序/冷热/预热，必要时重复/交换顺序验证不是偶然。
- 同步记录UI门槛、PCM完整/zero starvation、CPU/RSS/线程/handle。若candidate并发低于门槛，按1842先停，不修改正式播放/不降低门槛；报告哪项失败。

### Stage F 长时稳定性/收尾

- 连续多epoch full或至少完整300s soak结果；检查CPU/RSS平台/增长、Worker/线程/handle/lease无残留。
- 取消/停止后GUI仍正常、后续新epoch可成功；不要求candidate接入ffplay。

## 5. 报告/证据格式与停止规则

- 每次run JSON：git commit、版本、PM/runtime/MLT/Python/OS、工程路径/哈希、graph mode S1/S2、config(cap/chunk/start/prebuffer/priority)、placeholder hash、consumer模式、原始时点采样/摘要、终态result、预览gates、baseline arm、顺序/warmup、异常。
- 报告分开：实测原始数值；比较结论；限制/未测。禁止把prototype1842/1844数字直接当7C-2结果或把单次快测当full验收。
- 硬失败：任何PCM不exact/非COMPLETED却声称成功、漏字节、starvation而宣称达标、预览gate低于既定、资源残留/worker未退出、GUI崩溃。
- 若full300并发预览过、standalone/soak过，可判7C-3性能验收通过并进入后续Feeder设计审查；也不自动等于用户体验改善或正式集成授权。
- 若并发失败：不接Feeder、不调整正式路径；提出经独立实验验证的资源策略后再议。
- 读只读观测不足时先停下提出测量需求，不在测试中偷偷修改TimelineWindow。

## 6. 下一步

本文件先作为7C-3方案/指标定义供审查；确认后仅新增验证harness/脚本并执行Stage P0→S/T→C/F。当前没有运行7C-3实验，没有性能通过结论，没有正式播放接入。
