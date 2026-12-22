# MediaStudio — Phase 1.8.4-7C-3 / Stage S.4：RT-UNDERRUN-v2独立验证层实现，T01–T20确定性验收通过，待审查未启用

> **Stage S.4仅独立验证层/确定性内存测试；未改生产/PCM/MLT/P0，不跑300秒/StageC，不启用新门禁、不改历史StageS失败。** 模块 [underrun_v2.py](scripts/underrun_v2.py)，测试 [test_phase1847c3_s4_underrun_v2.py](tests/test_phase1847c3_s4_underrun_v2.py)，报告 [phase1847c3-stage-s4.md](docs/phase1847c3-stage-s4.md)，证据 [deterministic](docs/evidence/phase1847c3_s4_deterministic_acceptance.json) `6999aa94…` / [overhead](docs/evidence/phase1847c3_s4_telemetry_overhead.json) `b5534edd…`，脚本 [benchmark_stage_s4_overhead.py](scripts/benchmark_stage_s4_overhead.py)。**验收：S.4定向27 passed in0.28s，全量327 passed in113.62s。** 实现：默认telemetry off、需显式S.3 scope授权候选钟；单consumer同锁DemandProbe记录锁前后/候选整数ns/X,Y,B,state/D,q/前后；不原子race、遗漏seq、ring溢出、钟回退/未授权、counter不一致均INSTRUMENTATION_INVALID不可PASS。分类七类；empty/partial立即保留峰值缺口，empty后即使0.3/0.5ms成功返回也保留episode，无最短时长/字节豁免；timeout仅证据；G bracket歧义INDETERMINATE；SUPPLY归因仅READER/上游边界不冒称MLT；CONSUMER_LAG分wake/backpressure/inflight，未追平不放行；旧legacy fixture仅原样附带不重算。实际生产`PCMChunkReader.try_read_chunk`只读契约：单owner，外来线程抛OwnershipError且不消费，空streaming/EOF None、COMPLETED b""、FAILED/CANCELLED typed；不启动独立探针线程。T01–T20+ring/race/clock/lock补充共27项断言分类/起止/缺口/终态。**短时内存开销绝非零：N=50k×7，enabled median27,057.9ns/probe vs memory_only217.6 / disabled460.1；+26.84µs≈124.4×内存环、58.8×disabled，线程CPU26,562.5ns增量；仅伪钟内存observer，未含真实MLT/PCM/资源采样，不能外推实时性能；原型开销高需审查优化。** 未实现/启用真实production adapter，无StageS通过、不进入300秒。**
> **Stage S.3纯时钟资格实验完成；预注册协议先提交`a6e05e7`，未启动MLT Worker/PCM/300s/StageC，未改生产/P0/默认/线程优先级。** 报告 [phase1847c3-stage-s3.md](docs/phase1847c3-stage-s3.md)；原始证据 [qualification](docs/evidence/phase1847c3_s3_clock_qualification.json) `850419e…`；评估审计 [evaluation](docs/evidence/phase1847c3_s3_clock_evaluation.json) `9c47e05…`；脚本 [qualify_stage_s3_perf_clock.py](scripts/qualify_stage_s3_perf_clock.py)。Windows11/Python3.11.9/i7-11800H16逻辑CPU、平衡AC电池100%，总137.212s。**实测：C1 1s→2,059,123读、零/负差0、min非零400ns/p991µs；C3 8线程31,420,858读+5000传递零违例；C4 4进程457,526读+1000跨进程pingpong零违例；C5 sleep15次和3次约500ms进程suspend/resume全连续；C6 8burner负载240样本全连续；C8对GetSystemTimePreciseAsFileTime 119.7501532s drift −1300ns/−0.01086ppm、max局部差33.8µs、rawQPC差−10.9µs；C9 solo perf p50 100/p99 200ns、batch57.784ns，负载1.6m样本p50100/p95200/p99200ns max73.2µs。** 原始脚本初判C2因错用采样首末119.75s而非全程120.0004528s；未改阈值/重跑/改raw，审计后按协议C2通过，raw初始failed仍保留。所有required numeric通过 → **限制性授权perf_counter_ns为下一阶段验证层事件钟候选**；同host/AC/当前电源态才有效，CurrentMhz全程2304/AC未变、系统S3/S0与电池切换未测，非生产授权、不自动启用v2。**回归附注：首次全量299passed1failed(audio-monitor ffplay worker0xC0000374，单独复跑passed2.45s)，再次全量既有MLT teardown fatal0xC0000094；本轮未改相关代码，不报告fullgreen、不修补不隐藏。**
> **Stage S.2只读审查与设计，未运行新300秒/未改生产或正式计时基准；Stage S原失败保持，Stage C未开始。** 设计 [phase1847c3-stage-s2.md](docs/phase1847c3-stage-s2.md)，只读时钟证据 [phase1847c3_s2_clock_review.json](docs/evidence/phase1847c3_s2_clock_review.json) `1806154…`，探针 [probe_stage_s2_clocks.py](scripts/probe_stage_s2_clocks.py)。实际对比：`monotonic_ns` GetTickCount64，1s约462万调用仅64非零差且只有15ms/16ms、负差0、含循环40.616ns/call；`perf_counter_ns` QPC，观察非零差主要200/300ns（最小200ns，长间隔为调度）、负差0、含循环57.992ns/call，空循环10.497ns；候选高分辨率钟仅进入独立验证队列，非正式基准。旧P0 post-return deficit不能直接当producer不足。新提案分层：C=max(P−X) consumer progress deficit；G=max(P−Y) parent ready-supply deficit；coherent t1/t2 bracket definite/ambiguous；用现有try_read_chunk在到期D请求时直接识别ready_full/partial/empty，empty后阻塞读即便成功晚返回也保留真实短供数episode，无最短duration/byte豁免；Q只在trigger窗口做归因，区分DELIVERY/READER、UPSTREAM_SUPPLY（不冒称MLT内部）、CONSUMER_LAG、PHASE_ONLY、INDETERMINATE。v2尚未启用且不回审旧记录；无法归因/候选钟未验/ambiguous不得PASS；不靠缩短采样/加预缓冲刷绿。设计含20项确定性矩阵、低侵入事件驱动最小遥测、双时钟兼容和独立时钟验证计划。全量300 passed in114.64s；无生产代码/默认/证据改写。**
> **Stage S.1根因诊断完成；不改生产/默认/门禁，Stage S原失败保留，不进入Stage C。** 报告 [phase1847c3-stage-s1.md](docs/phase1847c3-stage-s1.md)；证据 [short](docs/evidence/phase1847c3_s1_short.json) `4e21ee7…` · [long诊断复核](docs/evidence/phase1847c3_s1_long.json) `5f221575…` · [clock probe](docs/evidence/phase1847c3_s1_clock_probe.json) `b952152…`；脚本 [stream_diagnostic.py](scripts/stream_diagnostic.py) / [verify_1847c3_stage_s1.py](scripts/verify_1847c3_stage_s1.py)。**关键发现：真实`time.monotonic_ns`只以15/16ms跳变（600.183ms内1080读数39不同值，非零差仅15ms×14/16ms×24）；P0成功read后也按返回时最新planned记deficit。原peak2880bytes=15ms需求、duration16ms；配置100ms无数据timeout若从0开始应跨多tick增加远大于2880，故原事件不可能仅由完整100ms timeout解释，更可能是read跨tick的会计假阳性。确定性反例：假时钟只在首次read跨tick、65536bytes数据一开始全可读、无timeout，P0仍reported COMPLETED且starvation_event_count=1/peak3072。** 但原Stage S raw被关闭，不能证明当时buffer非空或排除短时真实供应/调度延迟，根因非唯一确认，不称已解决。诊断：6短测（2基线/2事件型/2 poll）全0starvation；只1次新300s intrusive复核仍0、COMPLETED/57.6MB SHA`32bc4f…` exact/cleanup，无trigger故ring仅最后288907–300704ms；retained1327 poll中24瞬时deficit（最大3072、buffer≥81024且中位384000）是poll相位lag不等P0 starvation。**未复现不等于解决；诊断显著侵入：长测emitted223558、poll33669请求5ms实际平均约112Hz/周期约8.9ms、recorder线程CPU9.84375s≈3.27%单核，host CPU delta14.34→22.58s，RSS25.70→30.00MiB，可能遮住短事件。** 新增有界ring/read+Condition事件/可选poll仅验证层默认关闭；2 S1 tests passed0.16s，P0 58 passed8.35s，全量300 passed109.28s。无生产改动/版本0.33.0a0。下一独立验证应先修订门禁区分confirmed timeout与实际供应不足vs粗tick相位lag，低侵入事件trace复核；若确认真实不足再提出生产优化假设，本轮不加预缓冲/不改线程优先级/不刷绿。**
> **Stage S最终：未通过，停止，不进入更长/并发验收。** 验证脚本 [verify_1847c3_stage_s.py](scripts/verify_1847c3_stage_s.py) / [stage_s_resource_sampler.py](scripts/stage_s_resource_sampler.py)；报告 [phase1847c3-stage-s.md](docs/phase1847c3-stage-s.md)；证据 [fast](docs/evidence/phase1847c3_s_fast.json) `f9fa71…` · [realtime](docs/evidence/phase1847c3_s_realtime.json) `75a840…` · [long](docs/evidence/phase1847c3_s_long.json) `9603c8…`。**Fast-drain：S1/S2各10/10 fresh epochs全exact、10唯一PID、0失败/重试/残留；S1 oracle480000bytes SHA`cd2a19…`，S2 canonical1536000bytes SHA`22ec5d…`，完整时序/CPU/RSS等原始数在证据。phase12 realtime S1/S2均1536000bytes SHA`22ec5d…`、预缓冲96000/等待344/390ms、0starvation、peak buffer384000=cap、COMPLETED/清理全真。bench300 full300750ms：57600000bytes SHA`32bc4f…` exact、core COMPLETED/rc0/无残留、peak buffer384000，但**播放后首次欠载偏移1343ms、区间1343–1359ms/16ms、peak deficit2880bytes、累计67680byte·ms、1事件**；违反无starvation退出条件，未重跑刷绿、未降门槛、未改生产/未继续2–3轮或Stage C。资源：worker被真实写入背压长期低CPU，采样CPU delta3.34375s/298.329s alive窗均1.121%单核、OS peak210.184MiB、最后alive298422ms后exit0；host CPU14.34375s/300.657s均4.771%、RSS25.504→25.695 peak26.598MiB、threads3–7 handles165–173，最终线程[]/leasefalse。修正的是验证器：worker退出用GetExitCodeProcess识别、StageS禁全量raw event避免验证器RSS假增长，P0默认不变58 passed；全量298 passed in109.56s。仅验证层新增，不改生产/版本0.33.0a0，不宣称预览并发或正式播放通过。**
> **7C-3 Stage P0通过（仅验证层harness/测试/证据，版本保持0.33.0a0，未改生产PCM/播放/UI）。** 报告：[phase1847c3-p0.md](docs/phase1847c3-p0.md) · 证据：[phase1847c3_p0.json](docs/evidence/phase1847c3_p0.json)（SHA256 `1bd8ba23…`） · Harness：[realtime_consumption_harness.py](scripts/realtime_consumption_harness.py) · 测试：[合成/配置](tests/test_phase1847c3_p0_harness.py)、[真实短流](tests/test_phase1847c3_p0_real.py)。`RealtimeConsumptionConfig`默认prebuffer96000（500ms）/192000Bps/cap384000/chunk32768，严格类型/正数/4对齐；单调时钟按实际PCM字节，producer暂停deficit增长并恢复归零，预缓冲等待不计starvation，PREBUFFER_TIMEOUT单列。真实S1/S2 1s短流实时消费各192000bytes/SHA `cd4b3175…`与source oracle/S2 canonical一致，COMPLETED/flags/cleanup；六轮真实短epoch PID唯一/PCM不串/无worker、Reader、Coord线程、lease残留；真实取消cancelled_by_caller forced/discard4096回收；协议early EOF失败后同进程真实恢复。新增P0 58 passed in8.39s；全量 **Python298 passed in109.06s**。**仅为P0会计/短流生命周期自检，不是性能结果，未开始7C-3短测/长测/并发/soak，不宣称实时播放或正式集成通过。**
> **7C-3仅方案，尚未新增/运行实验，不接正式播放。** 方案：[phase1847c3-stream-acceptance-plan.md](docs/phase1847c3-stream-acceptance-plan.md)。目标：真实项目持续消费/长时soak/Seek多epoch/实际视频预览并发/旧WAV只读对照。定义launcher latency、first chunk from call/return、首1s PCM ready、full drain/realtime factor、buffer peak/watermark、实时欠载deficit/time/events、host与worker CPU单核%/RSS OS工作集/线程/handle/PID/lease等指标；消费分cold fast drain与1× realtime SHA sink（建议cap384000/chunk16384–32768/预缓冲一致，不改7C2默认）。Arms：preview-only、旧WAV只读、candidate S2+preview、S1、standalone。沿用且不降低1842/1844预览门槛：fps≥29、heartbeat p95≤25/max≤50ms、request→display mean≤40/p95≤50ms、lag p95≤2/max≤4、React拒绝0、自然末帧；candidate还需full SHA exact/COMPLETED/zero starvation/buffer≤cap/无残留。full300s才是并发结论，short仅preflight；明确candidate未接Feeder未出声，不能宣称听感/音画同步/体验改善。阶段P0 harness自检→S独立冷/实时/soak→T Seek/取消恢复→C真实预览并发→F收尾；若并发失败停止不降门槛。另修正7C2加固报告顶部摘要为0.32.2a0/36专项/240全量，与追加节一致。**当前未执行7C-3实验，无性能通过结论。**
> **7C-2加固完成（版本0.32.2a0，仍只独立PCM模块）：** [pcm_stream.py](src/mediastudio/engines/mlt/pcm_stream.py)退出确认终止→有界wait→必要时kill→再次wait；只有`worker_exited && reader_exited && pipe_closed && lease removed`才lease_cleanup_ok，无法确认进程退出不删租约不关reader pipe、FAILED/CLEANUP_ERROR；结果新增worker_exited/pipe_closed/cleanup_error审计。协调器最外层异常只锁内设FAILING/notify，锁外terminate/join/文件清理，完成后再锁内唯一提交FAILED（资源成功COORDINATOR_ERROR，否CLEANUP_ERROR），reader finally可正常取得Condition锁；并发read/stop/close等待者均收到同一result。父端验证status pid==Popen worker PID、plan_id/mode、runtime_root、runtime_version/binding_version对runtime manifest，auth plan/profiles/basis；worker重算plan验证授权绑定和实际runtime/version，无默认AAC。Windows发现venv redirector PID与真实worker不同，已用base interpreter+venv site-packages启动。14新增加固测试：term超时后kill确认、kill仍不退出CLEANUP_ERROR且租约保留/无虚假成功、9种PID/runtime/auth/missing/corrupt status、2种worker授权篡改、协调器异常并发read/stop/close无锁死；原17项S1/S2 SHA/Seek/七fps/反压/取消/多epoch保留。追加严格rc类型校验：`consumer_run_rc`仅`type(value) is int && ==0`成功；JSON false/true/"0"/0.0/缺失即使stdout完整、worker rc0也定义PROTOCOL_ERROR、result rc=None、不COMPLETED（新增5参数测试）。PCM模块36 passed；全量 **Python240 passed in101.06s**；无worker/lease残留。未改expected采样函数/Feeder/TimelineWindow/旧WAV/UI/Compiler/预览；打包worker与正式播放仍未验证/接入。详见 [加固报告](docs/phase1847c2-hardening.md) · [原实现报告](docs/phase1847c2-pcm-stream.md)。
> **7C-1完成（含审查后WAV完整性修正）：独立生产 `AudioExportSession`（[audio_export_session.py](src/mediastudio/engines/mlt/audio_export_session.py)）接管S1/S2 Builder图的native所有权与一次性WAV渲染Consumer生命周期。** 构造只收未关闭`S1AudioGraph|S2AudioGraph`，Builder未改；状态READY→RUNNING→COMPLETED/CANCELLED/FAILED→CLOSED，single-use，Consumer运行后脱附，Session完成仍持图直到幂等close才释放native。`render_wav`只接受.wav、在唯一partial上run；**发布前以纯整数有理数计算expected sample frames，非整除即FAILED不猜四舍五入；WAV `getnframes()`精确相等且流式读完payload字节数精确吻合才原子replace**，否则FAILED不覆盖旧目标、finally停止/脱附Consumer并删partial且图仍可close。**decode_profile_authorized仍是显式plan-bound运行时门槛**：`AudioDecodeAuthorization(plan_id,profiles,basis)`冻结值必须`plan_id==session.plan.plan_id`，无授权/错绑/非法对象在创建Consumer前拒绝；不是密码学令牌，7C-1没有生产profile registry，不自动授权AAC。22项Session真实MLT/单元测试：S1已知源PCM逐byte一致；S2含AAC phase12无授权拒绝、fixture-scoped授权后SHA `22ec5d2c…`与canonical一致；成功后图仅close释放；发布目标为目录时失败清理；授权值验证；7种fps sample边界、非整数/非法预期拒绝、header少/多1帧及真实payload截半全部拒绝且旧目标sentinel不变/无partial/可close。全量 **Python204 passed in88.05s**。**本轮只7C-1+完整性修正：未实现continuous PCM stdout/背压/EOF/Seek epoch/7C-3验收、Feeder、TimelineWindow、旧WAV、占位缓存、UI或正式播放接入。** 详见 [7C-1文档](docs/phase1847c1-audio-export-session.md) · [Session测试](tests/test_audio_export_session.py)。
> **7B-3仅验证，不扩展生产代码：真实MLT矩阵26/26 PCM用例逐byte通过。** S1 12/12同时等于独立PCM Oracle与canonical“救援clone”参考；S2 14/14直接等于同工程未改Canonical Compiler。覆盖3音轨/3视频轨、多clip、trim、leading/internal gap、重叠、尾部静音、禁用/空轨、AV只在audio轨/只在video轨、7种fps（30/25/24/60/30000:1001/24000:1001/27000:1001）。重要Oracle限制：未改canonical对纯音频仍有color污染（独立SHA `bea77d…` vs canonical `7f9fae…`），因此S1用独立源/整型求和Oracle + 测试专用“加一条有效视频轨”的救援clone canonical参考，不改原Project也不让其进入生产。S2直接对照原Project canonical。8项边界：非48k S1/S2明确unsupported拒绝、>3音轨/视频轨拒绝、audio-only资产放video轨canonical验证宽容但planner明确拒绝、silent无PCM/无图、AAC M4A profile继续未声明byte-exact。连续构建S1×5/S2×3均exact且native释放；模型/实际时长不符失败后两者均恢复精确，Builder不写缓存/PCM。脚本 [verify_1847b3_audio_builder_matrix.py](scripts/verify_1847b3_audio_builder_matrix.py) · [证据JSON](docs/evidence/phase1847b3_audio_builder_matrix.json)（SHA256 `a11320f7…`） · [报告](docs/phase1847b3-audio-builder-matrix.md)。**结论仅声明的7B-3矩阵通过，不是全编码/任意轨数/性能或已集成；未进入7C。**
> **7B-2完成：独立生产S2视频占位Builder [audio_export_s2.py](src/mediastudio/engines/mlt/audio_export_s2.py)。** `build_s2_audio_graph(project, placeholder_path=调用方路径,...)`只接受S2 plan；probe强制真实H.264、video-only无音频、CFR且fps精确匹配、长度≥完整sequence；MLT实际长度再次核对。Builder只读/probe/哈希与打开调用方素材，不生成/复制/缓存/替换。音频轨按plan保持Producer/trim/gap/hide1/加法mix；canonical black背景后，**每条enabled视频轨用连续真实H.264占位覆盖0..总帧-1**（不搬原视频cuts/gaps；若留leading gap会让color成为唯一视频源再次污染PCM，已由测试捕获并修正），原视频文件不打开，AV嵌入音频不会进入音频混音。返回图无preview/export/consumer/session接口，close幂等/失败清理。真实MLT测试9项：phase12 PCM SHA `22ec5d2c…`与canonical逐byte一致；两PCM轨trim/gap/重叠/尾静音+带AAC的原AV视频轨leading gap场景只与PCM算术Oracle一致、原AV文件未打开；缺失/带音频/非H264/fps错/过短占位明确拒绝且不生成替代；S1/silent/invalid拒绝、metadata失败清理可恢复。全量**Python182 passed in82.59s**；前端无改动。**仍只Builder：未做7B-3全矩阵、占位生成/缓存Provider、7C continuous stdout/Session，未改正式compiler/Host/Cache/Feeder/旧WAV。** 详见 [7B-2文档](docs/phase1847b2-s2-audio-builder.md) · [S2 Builder测试](tests/test_s2_audio_export.py)。
> **7A已按审查补两处并提交`64ad74d`：** `plan_audio_export`按shape/schema→内容校验→安全摘要；异常字段由validation拒绝，校验后序列化异常/非str返回`unsupported_project_serialization`；`AudioExportPolicy`初始化验证并真正规范化frozenset/正整数，Plan保存实际Policy快照纳入plan_id。22规划单测；全量当时168通过。
> **7B-1完成：仅独立生产S1纯音频Builder [audio_export_s1.py](src/mediastudio/engines/mlt/audio_export_s1.py)。** `build_s1_audio_graph(project,...)`由7A plan强制仅S1；只建enabled音频轨Playlist/native additive mix，**不加color背景、不建video/placeholder**；无preview/export/consumer/session接口，close/context管理native资源，错误显式不静默fallback。真实MLT WAV测试：单WAV已知PCM逐byte一致；三轨trim/internal gap/重叠/重排/禁用中间轨与独立算术Oracle逐byte一致；AV MP4音频源仍SHA `9be0623d…`与独立CLI参考一致；S2/silent/unsupported拒绝、metadata失败后资源清理并可恢复。新5真实MLT测试，全量**Python173 passed in75.40s**；前端无改动。**未实现S2 Builder、差异矩阵、7C continuous stdout/Session，未改正式compiler/Host/Cache/Feeder/旧WAV。** 详见 [7A文档](docs/phase1847a-audio-export-plan.md) · [7B-1文档](docs/phase1847b1-s1-audio-builder.md) · [S1 Builder测试](tests/test_s1_audio_export.py)。

Phase 1.8.4：[7C-2连续流设计（待审查）](docs/phase1847c2-pcm-stream-design.md) · [7C-1 Session文档](docs/phase1847c1-audio-export-session.md) · [Session生产模块](src/mediastudio/engines/mlt/audio_export_session.py) · [Session真实MLT测试](tests/test_audio_export_session.py) · [7B-3矩阵报告](docs/phase1847b3-audio-builder-matrix.md) · [矩阵脚本](scripts/verify_1847b3_audio_builder_matrix.py) · [矩阵证据](docs/evidence/phase1847b3_audio_builder_matrix.json) · [S2 Builder文档](docs/phase1847b2-s2-audio-builder.md) · [S2生产模块](src/mediastudio/engines/mlt/audio_export_s2.py) · [S2真实MLT测试](tests/test_s2_audio_export.py) · [S1 Builder文档](docs/phase1847b1-s1-audio-builder.md) · [S1生产模块](src/mediastudio/engines/mlt/audio_export_s1.py) · [S1真实MLT测试](tests/test_s1_audio_export.py) · [7A规划文档](docs/phase1847a-audio-export-plan.md) · [规划模块](src/mediastudio/engines/mlt/audio_export_plan.py) · [规划单测](tests/test_audio_export_plan.py) · [能力与集成审查](docs/phase1846-capability-integration-review.md) · [补充实验脚本](scripts/verify_1846_boundaries.py) · [补充原始数据](docs/evidence/phase1846_boundaries.json) · [纯音频PCM调查](docs/phase1845-audio-only-pcm.md) · [调查/矩阵脚本](scripts/investigate_1845_audio_only_pcm.py) · [调查原始数据](docs/evidence/phase1845_audio_only_pcm.json) · [轻量音频图报告](docs/phase1844-light-audio-graph.md) · [独立入口](scripts/light_audio_graph_1844.py) · [正确性矩阵脚本](scripts/verify_1844_light_audio_graph.py) · [矩阵原始数据](docs/evidence/phase1844_light_audio_graph.json) · [CPU瓶颈报告](docs/phase1843-cpu-bottleneck.md) · [连续流研究](docs/phase1841-continuous-stream.md) · [1.8.4-0门槛](docs/phase184-preflight-gates.md) · [1.8.3资源专项](docs/phase183-resource-stability.md) · [React/播放](docs/phase183-batch3-formal-react-playback.md) · [Host事务](docs/phase183-batch2-host-transactions.md) · [Worker基础](docs/phase183-batch1-foundation.md)

## 现在就能启动

```powershell
# React production bundle 已构建入库；直接打开真实 PySide6 + QtWebEngine 窗口
.\scripts\run_timeline.cmd --playhead 75

# 等价： .\.venv\Scripts\python.exe -m mediastudio.timeline_app --playhead 75
# 自定义项目： ... --project path\to\project.json [--sequence seq_id] [--no-preview]
```

唯一新增 Python 运行依赖（已锁定并装入本机 venv）：`PySide6-WebEngine==6.12.1.140` + `PySide6-Addons==6.12.1`；之后才能真正用 `QWebEngineView + QWebChannel`。全量 pip 解析在本机卡过，本次是直接校验 SHA-256 的官方 wheel 本地安装；`pyproject.toml` 已声明精确版本。

前端重建/测试：

```powershell
cd frontend
npm ci          # React 19.3.1 + TypeScript 7.1.2 + Vite 8.4.5 + Vitest 5.1.2，lockfile 入库
npm test        # 18 passed（10 timeline + 8 editor reducer）
npm run build   # tsc --noEmit && vite build → dist/（本仓库已入库构建产物）
```

> **本机 QtWebEngine flag**：这个自动化桌面开启 Chromium sandbox 时 renderer 会在首次绘制前退出；`timeline_app` 默认设置 `QTWEBENGINE_CHROMIUM_FLAGS=--no-sandbox`（外部可覆盖）。页面只服务仓库自带 localhost 静态资源，不加载远程网页。正式分发前需按部署环境复核 sandbox 策略。

## Phase 1.3.3 最新闭环

- **权威命令**：`TimelineHost.applyClipEdit/undo/redo` WebChannel slots；`core/editing.py` 在规范 Project deepcopy 上执行 move/trim 后跑 `validate()`。响应 `ok/changed/revision/snapshot` 或 `ok:false/code/message/revision`；错误含 `stale_revision`, `invalid_command`, `unknown_clip`, `preview_failed`, `nothing_to_undo/redo`。
- **事务发布**：先 `MltProjectCompiler(...).compile(candidate)` 并 `render(playhead)`，成功才切换权威 project/session/preview、revision+1、undo栈更新并清redo、emit snapshotChanged+previewChanged；编译失败旧 project/revision/history/session/preview 全部保留。playhead=90，V3从60–120拖到180–240后，真实预览立即从绿V3变蓝V2；Undo回绿色、Redo回蓝色。
- **Revision/历史**：snapshot root 新增 `history {undo_depth,redo_depth,can_undo,can_redo}`；canonical project 不含临时 UI 字段。过期 base_revision 拒绝且不改状态；Undo/Redo经Python栈并重编译，前端显示后端 counts。`set_playhead_frame` 仍只读导航并更新真实预览。
- **React同步/回滚**：bridge Promise RPC；成功用返回 snapshot `resetFromSnapshot(preserveSelection)`，dirty false；失败 cancel preview/reset权威并显示错误。Qt-connected 模式走权威，纯浏览器fixture仍本地reducer。**权威状态只在Python内存，重启/刷新窗口回到磁盘JSON；尚无保存按钮/自动保存。**
- **验收**：真实 WebEngine 13/13（见 [phase133_report.json](docs/evidence/phase133_report.json)，截图 [phase133_closed_loop.png](docs/evidence/phase133_closed_loop.png)）；Python **76 passed**（+3 authoritative edit/host/stale/rollback tests）；前端 **18 passed**。旧 1.3.2 本地交互脚本其“dirty after commit”断言已被新的 clean authoritative 行为取代，保留作历史证据，不再作为当前通过口径。

## Phase 1.3.2 基线：本地编辑与历史

- **纯 reducer/命令**：[frontend/src/editor.ts](frontend/src/editor.ts) + [editor.test.ts](frontend/src/editor.test.ts)。`EditorState` 持本地 canonical Project 副本、baseline、选择、playhead、past/future、拖动预览 `interaction`；`applyClipEdit` 返回新对象不 mutate。
- **移动**：只改 `timeline_start`，源 `source_in/out` 不变；同轨重叠时 snap 到最近合法边界；提交后排序。
- **左裁**：`timeline_start` 与 `source_in` 同步移动，右缘/`source_out` 固定；不能早于源帧0/前一个 Clip，至少1帧。
- **右裁**：`source_out = source_in + 新时长`（exclusive），固定 start/source_in；不能超过 `asset.duration_frames`/下一 Clip，至少1帧。
- **交互**：Canvas 命中左右8px为裁切手柄，其余 Clip 本体为移动；pointerdown同时定位整数帧 playhead，ruler可点击/拖动；选择有高亮边框、两端白色 grips、SELECTED chip 与 Overview 选中详情。
- **历史**：拖动中只预览不入历史；pointerup提交一条，Esc/pointercancel取消；Undo/Redo按钮和 `Ctrl/Cmd+Z`、`Ctrl/Cmd+Shift+Z`/`Ctrl+Y`；新编辑清 future，上限100。选择与 playhead 不入历史、不 dirty。
- **诚实边界**：Program Monitor 仍是 Python 保存的规范快照预览；草稿/本地playhead未写回时显示 `SAVED SNAPSHOT`、`preview not refreshed`、`LOCAL DRAFT`、`not written to Python`，不会假装预览已跟随编辑。`snapshotChanged`只覆盖 clean 本地状态，dirty草稿不会 silent 丢失。WebChannel仍无编辑/save slot。
- **验收**：真实 Qt WebEngine 12/12——选中 `clip_v2`、拖右30帧 `[30,150)→[60,180)` 且源仍0–120、预览事务 past=0 后提交 past=1、Undo/Redo恢复、右裁→`[30,130) src0–100`、左裁→`[50,150) src20–120`、Ctrl+Z恢复、ruler点frame200→`00:00:06:20`且仍标旧预览。截图：[phase132_editing.png](docs/evidence/phase132_editing.png)；报告：[phase132_report.json](docs/evidence/phase132_report.json)；完整语义：[phase132-editing.md](docs/phase132-editing.md)。
- **测试**：Vitest **18 passed**（原10+editor8）；Python **73 passed** 未变（本轮纯前端）。Python写回、重编译预览、保存、删除/分割/复制粘贴、多选/吸附/持久化历史均未做，留 1.3.3+。

## Phase 1.3.1 基线：只读时间轴与真实预览

| 层 | 交付 |
|---|---|
| React 产品外壳 | 深色专业界面：品牌栏、项目/序列标题、Python 连接状态、PHASE 1.3.1 READ ONLY 标识；Program Monitor 显示真实 canonical MLT 预览帧与 `00:00:02:15 / frame 75`；Sequence Overview 显示 240 帧 / 3V+2A / 5 clips / 30/1 有理数帧率 |
| Canvas 时间轴 | 高 DPI（DPR 1.25 实测 backing 1743×471 / CSS 1394×377）完整 Canvas 绘制：自适 Ruler 刻度、5 条 lane、视频/音频 header、Clip 卡（标题、素材名、timeline 范围、SRC 原生帧范围、帧数）、橙色 Playhead + caret + f 标签 + 屏外标记 |
| 数据呈现契约 | React 只读解析规范 `Project`；`timelineEnd=start+(source_out-source_in)`；`source_*` 与 `timeline_*` 两轴不混；canonical 存储顺序不变，只对显示把 video 逆序成 `V3,V2,V1` 顶层在上，再接 `A1,A2`；`layerIndex/sourceIndex` 保留映射 |
| 缩放/滚动 | FIT 初始/按钮/`0`；+/− 按钮与 slider 以中心锚点 ×1.35；Ctrl/⌘+wheel 以指针为锚点缩放（实际 11.67→14.61 px/f）；滚轮/Shift+wheel/底部 range/Home/End 横向滚动；轨道超高时纵向 wheel；Fit 恢复 4.7417 px/f、scrollFrame 0 |
| Qt WebChannel | `TimelineHost(QObject)` 注册为 `mediastudio`；`getSnapshot()` 返回版本化 JSON wrapper，内嵌 canonical `Project.to_dict()` 原样；`getPreview()` 返回 MltProjectCompiler 渲出的 640×360 PNG data URL；Python `set_playhead_frame()` 只读导航 → `snapshotChanged/previewChanged` 实时驱动 React/预览更新 |
| 真实预览 | frame 75 显示绿色 V3；Python 推到 frame 120 时实时变为蓝色 V2 并更新 `00:00:04:00` / `Snapshot rev 2`；OCR 不参与——直接读 Qt WebEngine DOM 并比较 data URL/PNG |
| 工程 | `frontend/` React+TS 源码；`frontend/dist` 生产构建 + vendored 官方 `qwebchannel.js`；`TimelineWindow` 内嵌 `QWebEngineView` + `QWebChannel` + 127.0.0.1 随机端口静态服务器；退出关闭 host/MLT session/server；`run_timeline.cmd` / `mediastudio-timeline` 入口 |

### 只读契约：没有提前偷做编辑

`getSnapshot()` 形状：

```json
{
  "schema": "mediastudio.timeline-ui", "schema_version": 1, "mode": "read-only-preview",
  "revision": 1, "sequence_id": "seq_phase12_demo", "playhead_frame": 75,
  "project": { "...canonical Project JSON..." }
}
```

- canonical `project` 中**没有** playhead/revision/UI 坐标；wrapper 的 playhead/revision 是临时会话状态。Python `build_timeline_snapshot` 先校验 Project，playhead 必须为 `[0,duration_frames]` 整数（允许 exclusive end 边界），错误明确抛 `TimelineSnapshotError`。
- WebChannel 对象只暴露 getters + 只读导航 `set_playhead_frame(int)`；**没有** move/trim/select/update/save slot。React 不修改收到的 snapshot；zoom/scroll 只改 `TimelineView {pxPerFrame,scrollFrame,scrollY}`。
- 显示时间码 `HH:MM:SS:FF` 是非 drop nominal fps 的投影（75→`00:00:02:15`、120→`00:00:04:00`），Project 里仍只有整数帧和 `FrameRate(num,den)`；不把格式化后的时间写回。
- 还没有：点击/框选 Clip、高亮选择、拖拽、左右裁切、鼠标移动播放头、编辑命令层、撤销重做、写回 JSON。`set_playhead_frame` 仅是 read-only 导航/未来 transport 接线，当前 UI 不提供时间轴点击或拖动调用。

### 验收结果

**真实 Qt WebEngine 窗口：20/20 checks**（不是 jsdom/mock）：

1. 页面真实 `connection=connected`，DOM 读数 `5 tracks=3V+2A / 5 clips / 240 frames / rev1 / playhead75 / 00:00:02:15`。
2. `<img>` real preview 640×360 complete；Canvas backing `[1743,471]` 与 CSS/DPR 一致。
3. Canvas `getImageData` 采样 frame100 的 V3/V2/V1 中心像素，确认三层分别在正确轨道区间绘制；V3 `[60,120)` 之前的 lane 是背景。
4. Python `set_playhead_frame(120)` → 真实 DOM 更新 playhead120/rev2/readout/alt/preview data URL，Python 预览帧也是 120；再回75。
5. 真实点击 Zoom in ×3：4.7417→11.6663 px/f（×2.4604≈1.35³），fit 取消；End 滚到 142.454（clamp）；Home 归0；Ctrl+wheel→14.6111；FIT 回 4.7417/0。
6. 保存 native Chromium+Canvas 截图及数值/版本/sha256 到 [phase13_report.json](docs/evidence/phase13_report.json)。

自动测试：**前端 Vitest 10 passed**（snapshot 解析、呈现顺序、帧字段、非法 wrapper/preview、fit/zoom anchor/clamp、横向滚动、tick/timecode、Clip 矩形与行布局、纵向滚动）；**Python 新增 8 项**（7 snapshot +1 TimelineHost 真 MLT PNG preview/live signal），全量 **73 passed in 40.32s**（Phase 1.3.1 前 65 项全部回归）；证据在 [pytest-summary.txt](docs/evidence/pytest-summary.txt)。

## 之前阶段仍然有效

- **Phase 1.2**：规范 `Project/Sequence` → `MltProjectCompiler` 多轨图、三层 opaque 视频、双/三音轨加法混音、H.264/AAC 导出、异步 `MltProjectEngine` 播放/Seek/导出。37/37 真实媒体验收、导出样片与证据仍在：[编译器契约](docs/phase12-mlt-compiler.md)、[phase12_report.json](docs/evidence/phase12_report.json)、[样片 MP4](exports/mediastudio_phase12_multitrack_demo.mp4)。新的 Program Monitor 正是从这个 compiler/session 渲染真正当前帧，不是假缩略图。
- **Phase 1.1**：规范 JSON 模型、零基半开整数帧、有理数 `FrameRate`、`source_* / timeline_*` 两轴、严格校验/版本/schema：[project-model.md](docs/project-model.md)、[project-model.example.json](docs/project-model.example.json)。`samples/phase12/phase12_demo.project.json` 是相对路径可重定位的演示文件。
- **Phase 0.1 / legacy**：旧 PySide6 固定 V1/V2 PIP 工作台、`MltMediaEngine/MltCompositionSession`、`phase0_scenario` 仍保留；旧 22 项回归仍过，MLT 栈仍锁 **7.42.0**、8 哈希门禁 exit0。新 `TimelineWindow` 只读，不与旧 PIP 窗口混用引擎或改它。

## 仓库导航

- 前端源码：[frontend/src/App.tsx](frontend/src/App.tsx) · [TimelinePanel.tsx](frontend/src/TimelinePanel.tsx) · [drawTimeline.ts](frontend/src/drawTimeline.ts) · [timelineMath.ts](frontend/src/timelineMath.ts) · [model.ts](frontend/src/model.ts) · [bridge.ts](frontend/src/bridge.ts) · [styles.css](frontend/src/styles.css)
- 前端测试/构建：[frontend/src/timeline.test.ts](frontend/src/timeline.test.ts) · [frontend/package.json](frontend/package.json) · [frontend/dist/index.html](frontend/dist/index.html)
- Python 宿主/契约：[ui/timeline_window.py](src/mediastudio/ui/timeline_window.py) · [ui/timeline_snapshot.py](src/mediastudio/ui/timeline_snapshot.py) · [timeline_app.py](src/mediastudio/timeline_app.py)
- 验收/样例生成：[scripts/verify_phase13.py](scripts/verify_phase13.py) · [scripts/make_ui_snapshot.py](scripts/make_ui_snapshot.py) · [scripts/run_timeline.cmd](scripts/run_timeline.cmd)
- 新测试：[tests/test_timeline_snapshot.py](tests/test_timeline_snapshot.py)
- 详细字段/布局/WebChannel 契约：[docs/phase13-timeline-ui.md](docs/phase13-timeline-ui.md)；分层/线程更新见 [docs/architecture.md](docs/architecture.md)。

## 下一步（Phase 1.3.2 / 1.3.3）

1. **1.3.2 编辑交互**：在现有 `model.ts/timelineMath.ts` 上先做纯命令/reducer 测试——选择 Clip、拖动、左右裁切、移动播放头、撤销重做；仍只改 canonical JSON 的副本/事务，不碰 MLT。
2. **1.3.3 Python 写回收口**：Qt WebChannel 发命令 ID + 参数，Python 校验/应用规范 Project，更新 snapshot/revision；重新编译预览并处理 stale graph。不能直接改 MLT 对象或把 MLT XML 当项目。
3. 之后再考虑实时 Play/Pause transport 与音频监听；本轮规范引擎的播放仍是视频帧拉取，`TimelineWindow` 只显示静态 playhead/真实帧，不假装已经能播放。

仍未实现：实时音频监听/音量控制、转场渲染、逐轨 opacity/transform/alpha、GPU、VFR/变速/混合帧率、打包安装器、上游 CI。
