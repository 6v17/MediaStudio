# Phase 1.8.4-0 — 两个技术门槛实验

结论：**Gapless Feeder 通过传输/进程级门槛；Range Fidelity 只部分通过，未通过按授权原设计进入A的门槛。**

- 30fps、多轨、gap、短尾块、300s项目start/mid240：**fresh MLT Session per range**逐字节一致。
- **同一个Session反复range export不安全**：final run前两段正确，第三段起输出半长且不等于基准；早先相同运行在第三段触发native heap corruption `0xc0000374`。恢复原in/out也无效。
- **30000/1001真实NTSC素材**：固定1秒sample网格和frame-aligned范围都未证明逐sample一致；现`tractor.set_in_and_out`只接受整数帧。
- ffplay9.0.1不能直接用`-f s16le -ar ... -ac ...` stdin（`-ac` option not found）；**单条streaming RIFF/WAV头+raw s16le连续stdin块可行**，Windows writer阻塞/终止/崩溃/seek/eof行为已实测。
- **按负责人顺序，不开始Phase1.8.4-A Chunk Cache，不碰正式Host。** 本轮只新增实验脚本/证据/文档与版本。

## Gate 1 — MLT Range Fidelity

脚本：[experiment_184_range_fidelity.py](../scripts/experiment_184_range_fidelity.py)；数据：[phase184_range_fidelity.json](evidence/phase184_range_fidelity.json)。

方法：不修改`export_audio_wav`导出引擎；在新compile的`MltProjectSession`上`tractor.set_in_and_out(in_frame,out_frame inclusive)`后导出，再与完整WAV的对应PCM byte slice比较。same-session repeated实验放独立子进程，因为MLT可能native abort。

### 通过部分：fresh Session 每区间

- 30fps phase12（3 video + 2 audio轨，8s/240帧/full 384000 samples/1,536,000 PCM bytes）：
  - ranges `[0,29]`, `[30,59]`, `[90,119]`, `[210,239]`各48000 samples精确一致；
  - 短尾`[225,239]` 24000 samples精确一致；
  - fresh compile+range总耗时约182–242ms（该短样例）。
- gap/clip边界项目：A1 active frames30..209，A2 active30..149，首尾silence；范围`[0,29]`、`[15,44]`跨A1起始、`[135,164]`跨A2结束、`[195,224]`跨A1结束、`[225,239]`短尾共6段全部逐byte一致；首尾静音块为全0。
- 300s正式长项目，已有同项目canonical full WAV参考：
  - fresh Session范围起点0s、84s、240s（各1s）全部精确一致；
  - 每chunk耗时：0s compile325.627ms+export290.934ms=**616.561ms**；84s compile312.913+export367.181=**680.094ms**；240s compile298.208+export312.705=**610.914ms**。
  - 说明long项目fresh compile成本约0.3s，总约0.61–0.68s/chunk，而不是先前整段吞吐简单外推的0.286s；两chunk初始预缓冲至少需约1.2s生成，尚未计启动。

### 未通过部分

**同一Session重复range export：不安全。**

- `noreset`最终运行：`0-29`=48000 exact、`30-59`=48000 exact、`90-119`=**24000 exact=false**、`210-239`=**24000 exact=false**，rc0但结果已错。
- 先前相同脚本运行：前两段成功，第三段attempt时进程native终止`0xc0000374`（3221226356）。
- `reset`变体：每段后恢复原in/out，rc0，但`0-29`、`30-59`正确，随后`90-119`、`210-239`仍半长且不正确。
- 因此**不能按原方案让一个持久Worker持有一个MLT Session连续多次`export_audio_wav`**。这不是Host层能靠等待/重试掩盖的正确性问题。

**NTSC 30000/1001：固定sample网格/frame-aligned范围未通过。**

- 用ffmpeg生成真实30000/1001 H.264/AAC素材，canonical full WAV：384384 samples / 240帧 = **1601.6 samples/frame**。
- `set_in_and_out` API仅frame整数；没有暴露sample范围。`[30,59]`输出48048 samples（30帧时长），不是目标1s 48000 samples，也不等于full slice at48000或frame30 round边界。
- `[0,29]`与full开头一致；但`[30,59]`、`[60,89]`、`[210,239]`在fresh-session也未能找到与full对应slice的逐byte一致匹配。故连“改成30帧一块”也不能直接判定正确。
- 非整数帧率不能沿用“持久Session+任意sample chunk”假设；需要单独解决/限制支持范围。

**Gate1判定：未全过。** 通过的是fresh-session frame-aligned整数30fps；失败的是原设计依赖的持久Session复用与非整数fps固定sample网格。

## Gate 2 — Gapless Feeder

脚本：[experiment_184_gapless_feeder.py](../scripts/experiment_184_gapless_feeder.py)；数据：[phase184_gapless_feeder.json](evidence/phase184_gapless_feeder.json)。

环境：Windows / `ffplay 9.0.1-full_build`。独立合成PCM，不依赖MLT分段结果。

### 环境/命令核查

- `ffplay ... -f s16le -ar 48000 -ac 2 -i pipe:0`失败rc1：`Failed to set value '2' for option 'ac': Option not found`。ffplay没有直接暴露raw PCM demuxer所需的这些CLI选项。
- 可行方案：**单个RIFF/WAV header写入stdin，header的data长度声明整个epoch应发送的完整PCM字节数；后面连续写raw s16le stereo 48k PCM chunks，不再插入header，不重启ffplay。**
- 命令：`ffplay -hide_banner -loglevel error -nodisp -autoexit -i pipe:0`。

### 实测结果

| 场景 | 结果 |
|---|---|
| Normal 5.5s：5个1s chunks + 0.5s短尾，单进程连续feed | 1个PID25684，6/6 chunks，all declared bytes written，feed_reason=complete，rc0，stderr空，wall6.330s（含ffplay启动/退出） |
| Normal写阻塞 | chunk写入耗时约48.5,5.15,9.4,0.25,**2487.95**,343.17ms；后半显著阻塞，证明消费按实时背压，不能由Qt主线程直接写 |
| Pause用terminate（writer正阻塞） | stop前process/writer均alive、已4chunks/768044 bytes；进程约5.919ms退出，writer约5.941ms退出，BrokenPipeError，无卡死线程 |
| Crash用kill | writer原先alive，kill后约6.451ms线程退出，无残留 |
| Seek替换epoch | old PID29816终止；新PID15744收到新WAV header（data长度只声明目标剩余PCM）后完整rc0，sent stream SHA256等于从sample96000开始的精确slice；旧进程先死，旧pipe不混入 |
| 强制starvation 1.8s（首chunk后暂停供给，stdin保持开启） | 37个采样均process alive、0死亡、后续继续写完整到rc0；没有异常EOF。主机会检测欠载并停视频/re-buffer；本次只是传输过程观察 |
| Early EOF：header declare4s(768000 PCM bytes)，只送1s(192000)后关stdin | ffplay仍rc0；实际发送192044 bytes incl header < declared，all_declared_payload_written=false |

**关键含义**：

- `rc0`不能证明音频完整送达；Host必须根据已送payload bytes/declared bytes、feeder reason和是否完成全部chunks判断。提前EOF的rc0必须当欠载/不完整，而不是成功。
- 写线程阻塞是正常背压；必须放独立线程，不可放Qt主线程；terminate/kill会解除阻塞，实测数毫秒退出。
- 单进程连续5.5s + 短尾无每块重启、无错误EOF；seek必须销毁整条旧pipe/进程，新epoch用新WAV header和精确目标slice。
- 这是传输/进程级验证，没有采集扬声器输出做声学“无间隙”证明；也没有测ffplay内部缓冲欠载是否产生可闻破音。真实输出仍受系统设备延迟/调度影响。

**Gate2判定：传输/进程级通过（有上述限定），可作为B阶段Feeder候选基础。**

## 对后续路线的建议（不进入A实现）

1. **暂停原“持久单Session连续生成”的A设计。** Gate1显示它在真实MLT7.42导出路径上会产生错误结果/native崩溃。
2. 若继续Phase1.8.4，应先由负责人选择并修订架构：
   - 方案A1：每个range新建compiled MLT Session（实测逐byte正确但long项目约0.61–0.68s/1秒块，含compile）；重新评估预取余量/CPU/是否仍能满足首播目标，持久Pause Worker假设需撤销。
   - 方案A2：研究并验证另一条MLT原生连续stream/安全seek接口（不得直接复用已证明损坏的重复range调用）。
   - 非整数fps需要明确支持策略：额外验证安全的sample级方案，或先声明NTSC渐进不支持并显式回退legacy整段，不能把错误PCM送入播放。
3. **Gate2可保留为已通过基础**，但等Chunk Cache输出/声道/采样格式契约稳定后再进入B；当前不改正式Host/旧整段回退。

本轮未改产品代码/架构、未实现Chunk Cache或Feeder线程。此前Python146/Vitest25回归基线不变。
