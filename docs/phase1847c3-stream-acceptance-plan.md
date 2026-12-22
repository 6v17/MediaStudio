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
- **实时消费模式**：固定48k stereo s16le、192000bytes/s。实验harness应有独立显式配置 `RealtimeConsumptionConfig`（验证层配置，不是生产`PCMStreamConfig`新字段，不改7C-2默认）：
  - `prebuffer_target_bytes: int = 96_000`（500ms）；必须正int、4倍数、`<=max_buffer_bytes`。每轮实际生效门槛=`min(prebuffer_target_bytes, expected_pcm_bytes)`，目标由配置确定，不以“感觉够快”动态决定。
  - `bytes_per_second: int = 192_000`；`clock=time.monotonic_ns`；采样周期显式记录（例如100ms，另在每个chunk完成时记事件）。
  - 生成端缓冲参数仍单独显式：实验建议`max_buffer_bytes=384_000`、`read_chunk_bytes=16_384或32_768`；它们与预缓冲目标分开记录，不修改7C-2默认。
  - 消费从`t_call_start`（调用start前）开始计时：读端/生产端可填buffer，但harness在达到上述预缓冲门槛前**不开始按实时时钟消费**。达到门槛的单调时刻为`t_prebuffer_reached`，该时刻为`t_play_start`。
  - `prebuffer_wait_ms=t_prebuffer_reached-t_call_start`是**启动预缓冲等待**；另记`prebuffer_fill_after_return_ms=t_prebuffer_reached-t_handle_return`和门槛、达到时实际buffered_bytes。等待期间尚无播放实时时钟，不计starvation。
  - 若在达到门槛前流被取消/终态失败，报告core failure/cancel；若超过显式harness上限（如`prebuffer_timeout_ms`，实验前固定并记录）仍未达到且流仍active，报告`PREBUFFER_TIMEOUT`启动失败。两者都不是“播放后starvation”，也不能用来冒充通过。
  - 从`t_play_start`起按第3.1节monotonic实时时钟消费；若到应消费时间buffer无足够data，记欠载；不把EOF误当消费完成，继续处理至全部PCM已消费并终态验证。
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
- **实时时钟唯一基准**：本harness的启动/预缓冲/播放/欠载时间都取`time.monotonic_ns()`，内部以整数纳秒计算、报告转ms/s；不得用墙钟、React `performance.now`、或“有数据才推动”的循环计数作消费时钟。进度只按`read_chunk()`实际返回且校验长度和4-byte对齐的PCM字节累计，不按时间估算字节。
- 令`t_play_start=t_prebuffer_reached`，`B0=consumed_bytes(t_play_start)`（等待期不消费，正常为0；若不为0原始记录并在所有arm一致），`R=192000`。计划累计消费：

```text
planned_bytes(t) = min(expected_bytes, B0 + R * (t - t_play_start))
actual_bytes(t)  = cumulative len(read_chunk() bytes)
deficit_bytes(t) = max(planned_bytes(t) - actual_bytes(t), 0)
```

- **生产者暂时无数据时不得暂停/重置理想时钟**：`planned_bytes(t)`继续按单调时间增长，直到expected封顶；数据回来后允许按计划追赶，实际消费仍记录真实时刻。达到expected并全部消费后的正常尾静息不再计欠载。
- 对每个返回chunk记`bytes_after`、`actual_read_completed_monotonic`、`planned_due_time=t_play_start+(bytes_after-B0)/R`、`lateness=actual-planned_due`。采样记`monotonic_time/planned_bytes/actual_bytes/deficit/current_planned_due_time`。
- 欠载区间从`deficit>0`开始至再次为0（或终态）结束：记`start_monotonic,end_monotonic,start_offset_ms,end_offset_ms,duration_ms,peak_deficit_bytes`。`first_starvation_at`是play后首次`deficit>0`的单调时间/相对`t_play_start`毫秒偏移；若从未发生则明确null。`starvation_events`只计实时播放阶段且流尚未validation/completion的区间。
- `max_deficit_bytes=max(deficit)`；`cumulative_deficit_bytes_ms`或byte·seconds为采样/事件积分`∫deficit dt`（说明积分方法/周期，原始样本保留）。同时报play后总欠载时长与首次欠载偏移。
- **启动预缓冲等待、首次欠载、持续消费期间欠载分开报告**：`prebuffer_wait_ms`不进入上式（`t<t_play_start`无deficit定义）；`first_starvation_at`只描述t≥play_start第一次；其后全部区间（含重复）汇总为持续消费期欠载。预缓冲门槛未达到的timeout/failed/cancel单列，绝不改名为starvation。
- result终态合法完成但harness提前认为EOF/最后buffer未排空，记harness bug，不能报告合格。

### 3.2 资源

- CPU以单核百分比：`delta(process_cpu_time)/delta(wall)*100`；分别报UI/harness host进程、每个worker进程。worker报告创建到退出总CPU秒/平均单核%；host报采样均值/峰、总CPU秒。
- RSS：worker OS PeakWorkingSet，另报采样工作集max/mean；host进程工作集max/mean/结束值。统一MB MiB口径并在原始JSON注明。
- 线程：Python reader/coordinator名字计数、host OS线程数采样；epoch后必须回基线（允许其他系统线程噪声需同时记录）。
- handle：只读OS handle count采样/前后差；解释噪声，不把Python句柄数当OS handle。
- 进程：worker PID、退出时间、returncode；终态后poll非None，旧PID不复用视为新epoch（PID集合去重）；检查无worker/子进程/租约。
- 前后/多轮趋势：RSS斜率/首轮到末轮增长、线程/handle净差、未回收lease数、未退出worker数。不得有持续无界增长；具体预算先记录基线后定验收阈值，不以均值掩盖峰值。

### 3.3 预览/UI（沿用1842/1844口径与门槛，不降低）

- **优先复用现有遥测，不新增生产埋点。** 现有可复用测量路径/字段以`scripts/verify_phase183_formal_acceptance.py`及1842/1844只读采集为基准；它通过TimelineHost现有信号/JSON方法与React现有DOM属性观测。下列“来源”是采集位置，不代表7C-3已经运行或通过。

|指标|现有可靠来源/定义|限制/口径|
|---|---|---|
|实际显示FPS|React `frontend/src/App.tsx`：`image.onload`校验ticket后`setPreview`，在`requestAnimationFrame`回调经`frontend/src/bridge.ts reportPreviewDisplayed`回报；`TimelineHost.reportPreviewDisplayed`记录`host_ack_at=time.perf_counter()`。验收harness订阅`previewDisplayed`。`fps=(ack数-1)/(最后host_ack-first host_ack)`（在播放窗口内）|是React rAF显示回执有效率，不是GPU渲染帧率、显示器刷新率或物理呈现/光电延迟。|
|request→display延迟|同一`previewDisplayed` ticket内`ticket.requested_at`（host单调）到`host_ack_at`；harness以`(host_ack_at-ticket.requested_at)*1000`统计mean/p95/max。可选另报`previewChanged`发射时刻到ack的Host emit→ack诊断|React的`js_displayed_ms=performance.now()`与Python时钟原点不同，只作前端诊断，禁止与host时间直接相减。rAF是显示ack的上界代理，非物理屏幕证明。|
|lag时钟滞后帧数|`TimelineHost.reportPreviewDisplayed`在ack时写`clock_lag_frames=当前playhead_frame-ticket.frame`，随`previewDisplayed` JSON交付，harness统计p95/max|只表示host时钟超过显示ticket的帧数，不等同每个显示帧视觉误差。|
|GUI heartbeat|复用验收harness在GUI线程已有做法：`QTimer`20ms间隔追加`time.perf_counter()`时间戳；统计播放窗口内tick间隔p95/max ms|它是外部harness对Qt事件循环的可重复探针，不是TimelineWindow新增内置指标；不能改成后台线程心跳。|
|React reject|React `App.tsx`已有`previewRejectedCount`并渲染`.app-shell dataset previewRejected`；验收harness在结束后只读`runJavaScript("...app-shell...dataset...")`快照。其计数来自ticket预检拒绝、二次校验拒绝与`image.onerror`|只读最终DOM计数可能不含跨run历史；每次用fresh UI或先记录初始值再取差，不能清改生产状态。取不到/读异常→指标缺失。|
|自然末帧/最后回执|`TimelineHost.getPlayback()`（终态帧/state）与`previewDisplayed` acks中最后帧/epoch ticket；现有验收脚本要求自然paused、last frame、最后React ack存在|不得强制seek末帧代替自然播放；最终画面正确性用现有证据/检查。|
|pipeline/encoder/displayed计数|`TimelineHost.getPreviewPipelineState()`现有JSON：pipeline、preview_encoder、displayed_count、last_displayed、coordinator等|验证走预期formal/fast_zlib及真实React ack，不用它替代端到端ack统计。|
|Host CPU/RSS/worker帧耗时|现有验收脚本用`time.process_time`与OS工作集读取host；可选`previewChanged`帧内已有`render_ms/png_encode_ms/base64_ms/worker_total_ms`诊断|Host CPU/RSS仅覆盖Host Python进程（含其workers），**不含QtWebEngine renderer/GPU/ffplay**；worker帧耗时是已发射帧的诊断，不是7C-3流worker指标。|

**明确缺口/不得伪造：**

- 物理显示器呈现延迟、显示器实际刷新fps、音频设备输出延迟/underrun/可听体验没有可靠现成测量来源，标`not_measured_source_missing`；本轮不测，不能拿React rAF/host时钟代替。
- QtWebEngine renderer/GPU子进程的CPU/RSS分解不在现有host-only遥测中，标`not_measured_source_missing`；若未来有独立只读OS采样再另列，不能冒称host指标，更不能为本轮在TimelineWindow加埋点。
- React `js_displayed_ms`与Python perf_counter/monotonic不同原点，不能混算；本计划实时PCM时钟只用monotonic_ns，预览延迟按其既有host perf_counter口径独立报告，两者不直接跨来源相减。
- 若某个既有gate所需遥测缺失/采集失败，该gate记缺失/不确定，不能判通过，也不能为拿数字修改TimelineWindow、React或生产预览路径。

- 自然播放到末帧（非强制截断）；最终显示回执正常；视频正确性/已有帧校验保留。
- 预览既有gate：**fps≥29、心跳p95≤25ms/max≤50ms、请求→显示mean≤40ms/p95≤50ms、lag p95≤2/max≤4、React拒绝0、自然末帧、最后帧显示正常**。candidate并发也必须同时过这些门槛，而不是拿整体avg掩盖。
- PCM stream gates：full bytes/SHA exact、COMPLETED、zero starvation（实时arm）、buffer不越cap、worker正常/取消按arm符合、无资源残留。取消arm可非正常退出但必须CANCELLED/forced且回收确认。

### 3.4 旧WAV vs candidate可比较指标

- 冷WAV准备：无该实验cache条目时，调用至完整WAV ready（精确定义见4.1）的wall/CPU/hostRSS；candidate：first-chunk、首1s ready、完整消费wall/CPU/RSS。
- 热WAV已有cache：同一实验cache key前次已完整生成并校验，ready后启动/恢复延迟；candidate没有对应正式缓存，不比较“热命中”，每个candidate都是fresh epoch（不是cold OS cache的承诺）。
- 并发预览：旧WAV准备/恢复与candidate实时流分别对FPS/延迟/心跳/CPU/RSS的影响。
- 旧WAV整段先完成后可用，candidate增量首块/流式内存边界；二者不是相同交付模型，不能用单个总墙钟宣布用户体验改善。
- 实际出声/音画同步/暂停恢复听感留待Feeder集成后AB；7C-3报告必须明确“未验证端到端体验”。

## 4. 实验批次（先预检→短→full，不先跑结论）

### 4.1 冷热、预热状态与执行顺序（所有arm显式记录）

- **Candidate fresh epoch**：每次调用都新`AudioExportSession.start_pcm_stream`，worker PID、Graph、Session、Consumer、Buffer、reader/coordinator全新；旧epoch已终态/close且无资源残留才开启下一轮。它是进程/图/数据buffer冷，但**不保证OS文件页缓存、DLL映像、CPU频点/GPU预热为冷**。禁止把“新epoch”写成“系统完全冷缓存”；区分`first_candidate_epoch_after_ui_boot`与后续fresh epochs，并同时报告。
- **旧WAV cold**：仅使用harness拥有的实验临时cache根/命名空间，该Project/audio key在此前没有完整ready条目；调用现有整段WAV准备路径，从调用前到完整WAV校验ready并可用为一次cold准备。不得删除或污染用户全局cache，不修改旧路径；记录cache根标识/key摘要/初始entry状态。旧WAV准备会受益于OS页缓存，记`os_cache_state_observed`但不谎称盘缓存清空。
- **旧WAV warm**：同一实验cache key已在同组先前cold运行完整生成并校验且未被失效；再次启动/恢复时使用已有ready条目，不触发整段生成。分别记录cache命中证据、ready/恢复延迟、是否发生regeneration。若意外regenerate，该轮不是warm，应作废/重跑而非混入。
- **Preview warmup**：每个独立UI测量实例先走相同生产窗口启动/初始formal帧/React首次ack/encoder确认流程并完成固定预热（沿用验收脚本已证的formal/fast_zlib与初始ack；现有脚本显示后等待再开始heartbeat/play的预热范式），进入`preview_ready`才计时。未达到warmup状态的run不能作为A/C预览基线。预热耗时单列，不计入request→display统计。
- **每轮环境快照**：commit/version/runtime pins、OS/Python/MLT、逻辑CPU、显存/GPU或电源状态若不可读标不可用、已知并发负载/杀软扫描/其他实验、UI进程是否fresh启动及PID、React/encoder状态、candidate worker PID、placeholder/hash、cache key状态（oldWAV cold/warm/miss/hit）、OS cache warmth只能观察不能保证、顺序group/position、时间戳、prebuffer/config、异常/重试原因。重试保留原失败记录，不覆盖。

**顺序与反偏措施：**

1. 每个arm测量用独立fresh production UI进程（warm cache arm可跨进程复用**仅实验owned cache**）；同一时刻只跑一个性能run，不并行arm。
2. 先做不用于正式结论的warmup/diagnostic preflight（检查harness/遥测/ready，不把quick数字当full验收）。
3. 至少两组交换对照位置的full对照：Order O1=`A preview-only → B oldWAV cold(O1新namespace) → B oldWAV warm(同O1 key) → C candidate S2`；Order O2=`C candidate S2 → A preview-only → B oldWAV cold(O2另一个新namespace) → B oldWAV warm(同O2 key)`。O1中A在C之前、O2中C在A之前，形成反偏；B的cold→warm是同key因果依赖，不能把warm放cold前假装反序，故两组各自保持cold→warm并各自新建只属于harness的cold namespace。若一个组内有多个重复run，保持组内轮次/冷热状态明确；S1/standalone单独组也至少交换candidate/基线顺序各一次或明确未反偏限制。
4. O2开始时OS/DLL/CPU已有O1遗留热度，不能用它证明“冷”；报告按order分组/last/median/worst，若两序结果显著不同，保留为顺序/预热混杂并扩大重复，不能只取较好序。至少一次交换是硬要求，缺交换只能报探索性结果、不能作最终性能验收。
5. candidate每一轮fresh，因此C在O1是first-after-preview，在O2是UI新实例首candidate；两序都仍需分别标“OS warm-up历史”，不能把旧WAV warm cache当成candidate复用。

### Stage P0 harness/测量自检（无性能结论）

- 合成/真实小流校验采样时钟、SHA、欠载计算、EOF后drain（防止1842曾出现的“提前EOF=消费完”harness bug）。用可控停顿的合成producer专门验证：达到96000bytes门槛前等待不计starvation；`t_play_start`后producer停发而monotonic计划时钟继续，deficit从0变正并累计；恢复后有界buffer追赶至0；expected封顶后正常尾不欠载；目标500ms由显式配置/JSON证实。
- 验证所有阻塞调用只在工作线程；重复短epoch确认无残留/观测不干扰。

### Stage S 独立流

- cold/fast-drain phase12 S2、S1各至少10个fresh epochs（fresh按4.1定义，不声称OS冷页缓存）：首块/首1s/全drain/peak/launcher/失败数/PID唯一；首轮与后续fresh分别标出。
- realtime standalone phase12与bench300：显式`prebuffer_target_bytes=96000`（实际门槛取min expected，若测试素材短于500ms必须标有效目标），记录预缓冲门槛/达到时间/等待时长、首次starvation、所有欠载区间/max及累计deficit、buffer水位、CPU/RSS；300s至少完整一轮，多轮连续（建议至少2–3轮，资源增长单独报告；具体重复数在预检后确认，不靠短测代替）。执行顺序/预热按4.1记录。
- worker CPU/RSS/host threads/handle/lease；full SHA。

### Stage T Seek/多epoch

- phase12按合法严格可整除suffix起点（如0,5,10,...）连续20–30次新epoch，每轮新PID/fresh图，校验suffix exact/旧worker退出/无残留。
- bench300在0/90s/中段/后段多个Seek，旧epoch stop→终态/确认死亡后新epoch；记录stop-to-worker-exit/stop-to-terminal、下一次first-chunk、残留。
- 一轮取消/失败注入后同进程恢复真实流，确保旧资源不影响；这不代替7C2协议测试。

### Stage C 真实预览并发

- 同一机器/同一bench300/同一预览/生产构建；先quick preflight诊断harness，再**full300s**。短测不得代替full并发结论。
- Arms A/B/C/D按第2.3节；至少覆盖S2 candidate+preview与preview-only/old-WAV对照；S1长时独立/并发报告。避免并行跑多个实验互相污染；严格按4.1记录/执行，至少交换A与C位置的两组顺序（O1 A→Bcold→Bwarm→C；O2 C→A→Bcold→Bwarm，各自独立cold namespace），保持/报告OS预热混杂，不能只取有利序。
- 同步记录UI门槛（来源缺口按3.3标未测）、PCM完整/zero starvation/预缓冲等待与首次欠载、CPU/RSS/线程/handle。若candidate并发低于门槛，按1842先停，不修改正式播放/不降低门槛；报告哪项失败。

### Stage F 长时稳定性/收尾

- 连续多epoch full或至少完整300s soak结果；检查CPU/RSS平台/增长、Worker/线程/handle/lease无残留。
- 取消/停止后GUI仍正常、后续新epoch可成功；不要求candidate接入ffplay。

## 5. 报告/证据格式与停止规则

- 每次run JSON：git commit、版本、PM/runtime/MLT/Python/OS、工程路径/哈希、graph mode S1/S2、完整`RealtimeConsumptionConfig`（`prebuffer_target_bytes`、生效门槛、`bytes_per_second`、clock单调基准、采样周期/超时）、PCM config(cap/chunk/start/priority)、placeholder hash、consumer模式、原始时点采样/摘要、终态result、预览gates与每项遥测来源/缺失状态、baseline arm、顺序组/位次/交换信息、每条cache状态（oldWAV cold/warm、hit/miss/regenerated）、UI是否fresh/PID、preview warmup状态、OS热度观察、异常/重试。
- 启动阶段：预缓冲配置/生效门槛、`t_prebuffer_start/t_prebuffer_reached`、实际达到buffered bytes、`prebuffer_wait_ms`、到达前是否timeout/cancel/fail；实时阶段：`t_play_start/B0`、每个chunk计划due/实际时间、首次starvation偏移、欠载区间、peak/cumulative deficit、最终actual/planned bytes和EOF后drain。
- 报告分开：实测原始数值；比较结论；限制/未测。禁止把prototype1842/1844数字直接当7C-2结果或把单次快测当full验收。
- 硬失败：任何PCM不exact/非COMPLETED却声称成功、漏字节、starvation（仅play后定义；预缓冲等待不计）而宣称达标、预缓冲门槛在timeout前未达到且仍active（`PREBUFFER_TIMEOUT`，不是starvation但该轮不能通过）、预览gate低于既定或gate所需遥测缺失/无法可靠取得、资源残留/worker未退出、GUI崩溃。
- 若旧WAV warm轮意外发生regeneration或cache状态不明，该轮作废重跑；若缺少反向顺序组，只能报探索性结果，不能最终性能验收。禁止用短测/单一顺序/预缓冲等待时间冒充正式full结论。
- 若full300并发预览过、standalone/soak过，可判7C-3性能验收通过并进入后续Feeder设计审查；也不自动等于用户体验改善或正式集成授权。
- 若并发失败：不接Feeder、不调整正式路径；提出经独立实验验证的资源策略后再议。
- 读只读观测不足时先停下提出测量需求，不在测试中偷偷修改TimelineWindow。

## 6. 下一步

本文件先作为7C-3方案/指标定义供审查；确认后仅新增验证harness/脚本并执行Stage P0→S/T→C/F。当前没有运行7C-3实验，没有性能通过结论，没有正式播放接入。
