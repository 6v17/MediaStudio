# Phase 1.8.4-2 — 渐进PCM独立集成验证原型

## 判定

**不能全部过闸，不要开始正式 Chunk Cache / Host 接入。**

- **精确长度：通过。** 55个真实项目案例的raw流与canonical WAV样本数都符合“总帧数对应时长×采样率后取最近整数”的公式，全部4-byte对齐。
- **有界缓冲、反压、取消：通过（附成本约束）。** Reader用户缓冲严格受限；Buffer满后MLT还会向内部缓冲继续渲染约1.2s，然后CPU/RSS平台化；Pause式取消、Seek新Session、Close式取消都在约15–30ms内回收Reader线程与MLT子进程。
- **并发性能：失败。** 完整300s真实production窗口+连续MLT生成，三种布局的React rAF显示都只有 **23.6–24.4fps**，请求→显示回执mean约55–58ms/p95约107–109ms，时钟滞后p95=3/max=5帧；心跳和最终帧正确性本身正常。正常优先级、below-normal子进程、以及把Reader+实时sink移到独立进程都未恢复30fps。
- 因此按负责人规定，**不进入正式Chunk Cache/Host**，本轮停止等待架构决策；没有降低性能门槛或把原型接入旧WAV正式路径。

本轮只新增原型脚本/证据/documentation/版本；正式TimelineWindow、Host、Chunk Cache、Feeder、旧整段WAV路径均未修改。

## 原型脚本与证据

- 有界Reader原型：[prototype_1842_pcm_stream.py](../scripts/prototype_1842_pcm_stream.py) — 每流fresh MLT子进程；专用Python线程阻塞读stdout；用户缓冲上限严格按byte；不把完整PCM积累在内存。
- 独立Reader bridge：[prototype_1842_reader_bridge.py](../scripts/prototype_1842_reader_bridge.py) — 将Reader线程和实时sink移出Qt宿主，用极简line-JSON与宿主同步。
- 精确长度/反压/取消脚本：[verify_1842_exact_and_backpressure.py](../scripts/verify_1842_exact_and_backpressure.py)；数据：[phase1842_exact_length_backpressure.json](evidence/phase1842_exact_length_backpressure.json)。
- 同进程Reader并发脚本：[verify_1842_preview_concurrency.py](../scripts/verify_1842_preview_concurrency.py)；正常优先级失败数据：[phase1842_preview_concurrency_normal.json](evidence/phase1842_preview_concurrency_normal.json)；below-normal失败数据：[phase1842_preview_concurrency_below_normal.json](evidence/phase1842_preview_concurrency_below_normal.json)。
- 独立Reader进程并发脚本：[verify_1842_concurrency_process.py](../scripts/verify_1842_concurrency_process.py)；数据：[phase1842_preview_concurrency_process.json](evidence/phase1842_preview_concurrency_process.json)。
- 独立bridge尾段修复回归：[phase1842_bridge_tail_fix.json](evidence/phase1842_bridge_tail_fix.json)。

## 1. 精确长度规则：通过

实测候选公式（samples需为整数，bytes再乘channels×sample_width）：

```text
exact_samples = total_sequence_frames × audio_sample_rate × fps_den / fps_num
total_samples = nearest_integer(exact_samples)   # 非负最近整数；用有理数计算，不用累计浮点
PCM_bytes = total_samples × channels(2) × sample_width_bytes(2)
          = total_samples × 4
```

- 全部55个案例：MLT raw stdout实际收到samples、canonical `export_audio_wav` WAV的nframes、上述公式三者完全一致。
- 全部收到byte数mod4=0，实际流rc0且Reader线程正常退出。
- 覆盖：
  - 真实30000/1001视频/音频素材：13个帧数`1,2,3,7,15,29,30,31,59,60,61,239,240`。
  - 真实ffmpeg生成的其他帧率素材：
    - 30/1：126帧源，测`1,7,29,30,31,125,126`
    - 25/1：105帧源，测`1,7,29,30,31,104,105`
    - 24/1：101帧源，测`1,7,29,30,31,100,101`
    - 60/1：252帧源，测`1,7,29,30,31,251,252`
    - 24000/1001：101帧源，测`1,7,29,30,31,100,101`
    - 27000/1001：113帧源，测`1,7,29,30,31,112,113`
- 30000/1001示例：1帧=1602 samples/6408 bytes；2帧=3203/12812；3帧=4805/19220；30帧=48048/192192；240帧=384384/1537536。**不是floor/ceil固定规则，而是最近整数。**
- 本次未发现舍入恰为x.5的测试点；实现时应保留标准“最近整数、0.5向上”的明确规则，并用上述矩阵/更多素材回归。
- 这解决Feeder streaming WAV header预先声明总PCM长度的问题：header data bytes应由同一canonical长度公式计算，同时用实际流EOF字节数与SHA交叉校验；不能只信rc0（Phase1.8.4-1已证明提前断管可能rc0）。

## 2. 有界缓冲、反压和取消：通过，但有重要成本约束

### 2.1 用户缓冲严格受限，恢复消费得到完整精确PCM

phase12，Reader cap=192000 bytes（1s，stereo s16le）：

- 约**468.8ms**填满Buffer；此时total_received=192000，buffer=192000；Reader线程活着并等待空间，MLT子进程仍活着。
- 不再消费时，Reader不再从pipe读，total_received不再增长；MLT writer被OS pipe反压阻塞。
- 保持约2s后恢复drain：全部收到1,536,000 bytes，SHA256 `22ec5d2c…`等于canonical，rc0；全程peak_buffer_bytes=192000，从未越界。

### 2.2 但MLT并不会在用户Buffer满的瞬间停止CPU/RSS

- 短暂2s反压：填满时子进程RSS127.87MB/CPU0.797s；1.5s不消费后RSS200.18MB/CPU1.797s；即使用户字节没增长，MLT仍继续向内部queue/SWR等缓冲渲染。
- 单独10s观察（不消费）：样本从约1.15s的RSS141.99MB/CPU2.547s到约1.65s的**251.60MB/3.547s**；之后直到11.17s的样本全部完全不变。
- 即：**用户Reader内存有界，不等于整个MLT子进程内存/CPU立即可控。** 在本环境1s用户cap下，MLT先额外渲染/保留约1.1s内部缓冲，RSS约252MB后才进入CPU/RSS平台。
- 因此Pause/Close不能只靠“Buffer满”等待降载；原型取消时直接终止MLT子进程，实测快速回收。

### 2.3 取消/新Seek Session/关闭

| 场景 | 结果 |
|---|---|
| Pause式取消：长流Reader满且MLT被反压 | 子进程alive时terminate：约**29.5ms**子进程退出，Reader join约**29.5ms**；thread_exited=true、child dead、丢弃buffer192000 bytes；终止rc1是预期取消不是失败 |
| Seek：取消旧流后新Session `start_frame=90` | 旧流约14.8ms子进程/Reader退出；新PID不同；新流960000 bytes、rc0、期间Buffer≤192000，**与canonical从90帧开始的全部后缀精确一致**；首PCM约289.5ms |
| Close式取消：刚收到首批6400bytes即取消 | 子进程约**17.9ms**退出，Reader join约**18.0ms**，reader_exited=true、child dead；没有阻塞线程残留 |
| 更长反压后取消 | 10s观察结束取消，Reader join约28.9ms；子进程已dead |

所有阻塞pipe IO在专用Python线程，不在Qt主线程。取消顺序先唤醒/停止Reader等待，再terminate子进程，wait并join，最后可安全释放文件。正常完成则继续使用Phase1.8.4-1已证的`consumer.stop()`→释放顺序。

## 3. 并发性能：完整300s失败

### 3.1 正式对象与原型接入方式

- 真实production `TimelineWindow`，默认formal+fast PNG，真实QtWebEngine/Qt WebEngine/React production bundle，640×360预览，bench_300s项目，1280×720@30/9000帧。
- 旧整段WAV路径仍保留并实际工作：warm cache/ffplay ready，audio wait约0.03s；**没有替换旧WAV播放，也没有把原型PCM接给ffplay。** 原型只作为独立sidecar，证明并发成本，不属于正式音频输出验收。
- 原型MLT从300s项目start0连续导出；先在用户Buffer攒2s(384000 bytes)预缓冲，之后真实墙钟以1×实时(192000 bytes/s)消费到SHA sink。全流仍收到57.6MB并与canonical SHA一致。
- 3种原型布局：
  1. 同进程Python Reader+sink线程，MLT子进程normal优先级。
  2. 同上，MLT子进程below-normal优先级。
  3. Reader线程+实时sink移到独立bridge OS进程，Qt宿主仅做UI/timers与极简JSON IPC；MLT仍是bridge的孙进程，normal优先级。
- 三种完整300s都在**同一台机器/同一项目/同一预览设置**下测；完整时长才暴露问题，12s quick preflight曾都看似通过（同进程normal quick 29.841fps、below-normal quick30.016fps），不能替代300s。

### 3.2 结果

| 布局 | React rAF显示fps | 显示回执 / 通知 | 请求→显示mean / p95 ms | 时钟滞后p95 / max帧 | GUI心跳p95 / max ms | 宿主CPU%单核 | 生成子进程平均CPU%单核 | 生成子进程抽样RSS峰MB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 先前正式验收基线（无原型生成） | 29.964 | 8990 / 8998 | 32.977 /45.024 | 1 /2 | 20.809 /23.516 | 227.8 | — | — |
| 同进程normal | **24.417** | 7327 /8973 | **54.616 /108.878** | **3 /5** | 20.981 /47.239 | 279.1 | 86.8% | 411.15 |
| 同进程below-normal | **23.619** | 7087 /8970 | **57.524 /109.066** | **3 /5** | 20.941 /32.821 | 285.2 | 87.4% | 405.17 |
| Reader+sink独立进程，normal | **24.237** | 7272 /8967 | **56.319 /107.424** | **3 /5** | 21.062 /39.408 | 266.7 | 88.7% | 411.32 |

所有完整运行共同结果：

- React拒绝0；自然到末帧8999、paused、最后帧仍得到React显示回执，视频正确性路径没有崩。
- GUI心跳p95约20.9–21.1ms、max32.8–47.2ms，仍在提议≤25/≤50内；**不是Qt主线程定时器卡死**。
- 但实际React显示回执降到约24fps（比基线少约18–21%），显示请求延迟几乎翻倍，时钟滞后p95从1升到3帧。**性能门槛失败。**
- 同进程variant宿主CPU含Reader/sink；独立进程variant宿主CPU266.7%仍高于基线，排除了“主要只是宿主Python Reader线程占GIL”的单一解释；MLT生成进程本身约87–89%单核平均、RSS峰405–411MB。
- below-normal优先级没有保护出30fps，反而观测为三布局最低；不能把降优先级当作已通过缓解。
- 机器报告16 logical CPUs。总平均单核占用并非接近1600%，因此不能仅凭总CPU百分比解释；具体瓶颈可能是环境CPU配额/调度、缓存/内存带宽或MLT线程争用，本轮未做profiling下结论。
- 正常同进程与below-normal完整运行：原型收到/消费57,600,000 bytes，SHA `32bc4fb2…`匹配canonical，MLT rc0、Reader exit、Buffer峰384000≤cap。独立Reader进程完整run也收到完整57.6MB、SHA匹配、rc0；但**原型bridge在298.1s误把EOF当作尾部已消费完，只消费57,231,761/57,600,000 bytes就输出完成**，属harness bug。已修正为EOF后继续按实时pace排空Buffer，并用真实phase12 8s full模式验证：消费1,536,000/1,536,000、SHA匹配、rc0、starvation0；未为这个harness修复重跑第四遍300s，因为三种布局均已有明确预览失败数据，且该bug只影响out-of-process报告的full_drain门，不影响其并发fps/延迟或收到的PCM正确性。
- 同进程旧sink曾有27个`starve_ticks`发生在300.0007s之后，是sink允许target超过声明总字节导致的多问尾部，不是中途欠载；源已补`target=min(target,expected_bytes)`。out-of-process bridge从一开始即cap到expected，在提前EOF bug之前starvation=0。

### 3.3 结论

1. 连续raw流与正式预览**不能在当前原型资源占用下同时维持原已验收30fps性能**。三布局一致失败不是偶然quick噪声。
2. 把Reader移出Qt宿主、降低MLT子进程优先级均未解决，所以不能把问题简单归为GIL或优先级；需要架构决策/进一步定位。
3. 本轮未尝试降低正确性门槛，也未修改正式预览或音频路径掩盖竞争；按负责人约定，暂不开始正式Chunk Cache/Host接入。

## 4. 建议与尚未解决风险

- **保留并采用已通过的两块语义基础**：精确长度公式（需继续用更多真实素材回归）；有界Reader的byte计数/反压/取消协议。取消必须直接终止MLT子进程，不能只等用户Buffer满；正常完成继续强制`consumer.stop()`。
- **并发性能是阻塞项。** 下一阶段如继续，需要先决定资源策略/架构再开发，例如（只是候选，未验证）：限制MLT生成线程/吞吐或burst策略、让生成在预览空闲时进行、减少生成与预览的缓存/内存竞争、或接受较低预览帧率（不建议，等于回退已验收性能）。必须先有新的独立实验证明能恢复门槛，不能直接进正式接入。
- 原型PCM未接Feeder/声卡，仍是sidecar；真实融合后还要验证音频启动门控、time base、Seek取消竞态、回退旧WAV路径。
- MLT进程内部RSS不受Reader cap限制：1s cap静止后仍约252MB；实时300s并发观测峰约405–411MB。正式设计需要把这些计入资源预算，并做多轮soak。
- 尚未验证多种非整数fps/复杂素材seek后的整段suffix；精确长度矩阵覆盖6种fps/短尾，但音频Seek的后续还需正式实现前验证。

**本轮完成后停止，等待架构决策。**
