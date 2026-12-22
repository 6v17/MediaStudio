# Phase 1.8.4-7C-3 / Stage S.6.2 / G2.2 — 30秒正常媒体速率持续验证

## 0. 状态

**G2.2完成：真实S1/S2各一个30秒fresh Handle，保留正常96k预缓冲、固定100ms×19200B共300 tick；600/600读取full19200B、0 partial、0 timeout、0 consumer wait；两epoch最终5,760,000B/SHA exact，core/Worker/Reader/Coordinator/pipe/lease清理通过。**

- 基准HEAD `092fc477f751a48ed4bb79390020531108a50a46`。
- 仅新增G2.2独立脚本、原始证据/分析/报告并更新README/pytest摘要；未改生产PCM/Reader/Worker/MLT/Feeder/Timeline/正式播放、G1 helper、旧verifier/阈值/buffer/chunk/prebuffer/priority。
- 未运行300秒、Stage C或正式集成；只验证30秒正常媒体速率窗口，不代表Stage S整体通过。
- 首次G2.2运行实际PCM正常，但新脚本成功门误将hexdigest字符串与digest字节比较而`checks_failed`；已保留首次原始输出为attempt1证据，仅修正验证脚本比较，随后两个全新Handle重跑正式成功。未改生产或放宽实验结果。

交付：

- [G2.2脚本](../scripts/verify_phase1847c3_stage_s6_2_g22_30s.py)，SHA-256 `6f8edb1ae75beb517f59415625d5e797a19b67aa71f3ae3e7753b3afc77a0021`
- [G2.2正式原始证据](evidence/phase1847c3_s6_2_g22_30s.json)，**1,272,111 bytes**，SHA-256 `8bbe3ba11b6acf20f91c913a53217263db8028107c45f8ce4aaee842ec6428ab`
- [G2.2分析证据](evidence/phase1847c3_s6_2_g22_analysis.json)，SHA-256 `ad7c903a0224b6fad3f24ba63af65e6b762352cf19a7bfa82f1b18f0fa3092de`
- [首次attempt门比较bug原始输出](evidence/phase1847c3_s6_2_g22_30s_attempt1_gate_bug.json)，SHA-256 `07b57ea479a4499ddaf7e8c1ffabd9c75b3cb122b61dae9835f8f162ea81b641`

## 1. 实验配置

- 真实S1 audio-only、真实S2 video-placeholder；本轮为`FRAMES=900`=30秒/30fps/48kHz stereo16，expected **5,760,000B**。
- 独立生成tone SHA=`86474722b52488b9c5199c3ae2298db67b58d40cb9732c558d1843704a7ba685`；正式两epoch实际消费SHA均完全一致。
- 正常实际预缓冲target96000；实际tplay buffer96000，达到target等待S1 329.231ms/S2 422.885ms（从handle返回）；无伪造buffer。
- `PCMStreamConfig(max_buffer_bytes=384000, read_chunk_bytes=32768)`；正常媒体速率计划`build_fixed_plan`：100ms tick×19200B×300 ticks，C_k=19200…5,760,000；tick_due/last_sample_due只由固定计划生成，不按wake扩request/不合并overdue。
- 正式两fresh Handle/唯一Worker PID：S1 `19440`、S2 `30512`。
- 每读取使用真实`BlockingProductionReaderAdapter`；真实consumer `Condition.wait`运行期观察器按G1.1.1入口语义采样；目标无等待，纯`upstream_wait_ns`无猜测。

## 2. 30秒连续运行结果

### 2.1 生产/消费确实持续重叠

两个epoch在t_play时：

- `delivered_at_play=96000B`＜expected5,760,000B
- `buffer_at_play=96000B`
- state=`streaming`、Worker alive
- `producer_active_at_play=True`

之后：

- Worker继续交付，Y after随tick增长；`delivery_positive_steps=281`
- **tick281（约t_play+28.100秒）首次Y==5,760,000B**；最后19个tick消费已经交付的buffer尾段
- 最大实际交付观测=5,760,000B，等于expected
- 因此生产者在30秒窗口约前28.1秒持续并行交付，随后完成；不是全文件预先生成。

### 2.2 固定读取/供给结果

两epoch共600 reads：

- S1 300/300、S2 300/300 `requested=returned=19200B`
- 供应分类均 `SUPPLY_OK_FULL`（共600），`SUPPLY_PARTIAL=0`、`SUPPLY_TIMEOUT_SHORT=0`
- 实际consumer Condition.wait：0次（source shortage wait没有发生）
- 所有读取为full，无short return/early EOF/provider failure

600 reads与C_k计划逐tick一致；实际X/Y/R/Buffer作为独立观测，plan identity始终未改。30秒没有观测到偶发partial/timeout/wait；这只覆盖本轮窗口和计划，不是长期保证。

### 2.3 Buffer补充与尾段排空

|指标|S1|S2|
|---|---:|---:|
|buffer before min/max|19200 / 384000B|19200 / 384000B|
|buffer after min/max|0 / 364800B|0 / 364800B|
|读取前恰好cap384000的tick数|281|280|
|正向补充steps|**281**|**281**|
|peak buffer|384000B|384000B|
|discarded|0|0|

- 两epoch读取前buffer从首tick（S1=384000；S2=262400后很快到384000）至约tick281基本保持cap；Worker持续写入/补充。
- tick281交付完成后buffer开始按19200B/tick平滑下降；末8个before值均`153600,134400,115200,96000,76800,57600,38400,19200`→最后after0。
- 每epoch281个正补充步骤，与281次交付进展吻合；无buffer震荡/偶发耗尽/partial。

### 2.4 时间诊断

- S1 dispatch late：min77.7µs、median343.05µs、max946.3µs；read API wall median95.7µs、max511.2µs。
- S2 dispatch late：min104.7µs、median401.7µs、max12.812ms；read wall median95.7µs、max1.2972ms。S2有一个ms级调度/服务outlier但读取仍full、无partial/timeout/wait。
- 这些是固定deadline下真实时间诊断；没有预先批准实时预算，不自行判实时PASS/FAIL；S2 outlier不构成供给短少证据，值得后续统计/实时policy审查。

## 3. Worker资源趋势（30秒窗口）

使用现有`ProcessResourceSampler` 0.5s采样，59 samples/epoch；worker alive samples S1=54、S2=55。原始samples在正式JSON `resources.samples`，分析JSON给出early(~1s)/mid(~15s)/near(~25s)/lastalive快照。

|kind|Worker PID|CPU delta/observed wall / one-core avg|Worker RSS early→mid→near→lastalive，峰值|Worker threads max|Worker handles max|late handles|
|---|---:|---|---:|---:|---:|---:|
|S1|19440|3.453125s/27.891s =12.381%|99.172→102.586→102.586→102.586MiB；peak102.586|10|12116|10082|
|S2|30512|6.1875s/28.391s =21.794%|113.637→118.457→119.211→117.477MiB；peak119.309|46|17451|10117|

解释边界：

- 两Worker在启动后约1秒内RSS/线程/handle迅速上升（加载/线程池/管道初始化），进入运行中段后基本平台；S2 RSS从mid到near有约0.75MiB波动/上升，near到lastalive回落，peak119.309，未呈持续单调增长贯穿整个30秒。
- Worker线程数S1早7→稳定10；S2早40→43~46采到最大46，后期稳定43；handle计数启动后达峰，随后平台并在退出前下降，未见贯穿运行持续增长。
- Worker CPU cumulative随真实解码工作增长（S2视频占更多CPU）；这是工作量而非泄漏指标。
- Host测量进程：S1 RSS start31.934→end33.125MiB/peak34.121；S2 start33.195→end33.75/peak34.824；host CPU delta S1 1.46875s、S2 0.90625s。Host包含本验证脚本、observer、读事件/资源samples；不是纯验证开销，未做CPU/RSS配对归因。
- **30秒单epoch/kind、单一主机/时钟，只能说明本窗口内未见持续资源失控；不能证明长时间无增长/无泄漏，也不构成资源验收阈值。**

## 4. 完整性与清理

2/2 epochs：

- final `data_bytes=5,760,000`、SHA exact；core expected=delivered=consumed=5,760,000、discarded0、peak buffer384000。
- state/outcome=`completed/completed`、worker rc0、consumer_run_rc0、stop_calledTrue、worker_exited/reader_exited/pipe_closed。
- worker_cleanup_verified、lease_cleanup_ok、cleanup_errorNone。
- handle closed、reader/coordinator aliveFalse、lease不存在、无PCM线程残留、`observer_restored=True`。
- 13项acceptance gates（含SHA/core/cleanup/timing/plan/active overlap/full nominal/supply/无wait）全True；正式无失败epoch。

## 5. 门比较bug、attempt1与回归

- 首次G2.2原始运行（两个30秒fresh Handles）实际：每kind 300 full、bytes/SHA正确、buffer补充/资源正常；但新增脚本用`sha.hexdigest() == hashlib.sha256(raw).digest()`错误比较str与bytes，导致门False/`checks_failed`。该原始输出完整保留为attempt1证据，未删除/未掩盖；其SHA `07b57ea4…`。
- 只修正验证脚本为hexdigest对hexdigest；重新运行正式S1/S2两个全新30秒Handle，得到成功原始证据`8bbe3ba1…`。未修改生产/config/阈值；attempt1不计正式通过，仅保留脚本自检错误。
- 全量最终：**478 passed in115.55s**，exit0，无原生异常，日志`.cache/pytest-phase1847c3-s6-2-g22-full.log`。
- `underrun_v2.py`仍`9c225f00…`；生产`pcm_stream.py` `342cf987…`、`pcm_stream_worker.py` `7205b4a7…`；G1 helper `fc922e02…`；G2脚本`43fa359d…`未改。旧G2/G2.1/S6/P0证据未改。

## 6. 局限与复审重点

1. 30秒正常模式2个epoch、每kind1个；没有多轮重复统计、没有300秒/Stage C。不能据此宣布Stage S整体验收通过。
2. 正常速率下无真实consumer阻塞等待；真实等待wall-only规则由G2.1压力与G1.1.1测试覆盖，本轮只确认正常30秒无等待。
3. 资源采样显示启动后平台/局部波动，不是完整泄漏分析或长期趋势；host包含测量成本，未做验证层成本配对归因。
4. 是否足够进入新的300秒需独立复审本30秒结果、调度outlier、资源边界与采样计划后决定；本轮不自动升级。

**S.6.2/G2.2 30秒正常媒体速率持续验证完成，等待独立复审；不自动进入300秒、Stage C或正式集成。**
