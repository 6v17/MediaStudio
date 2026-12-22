# Phase 1.8.4-7C-3 / Stage S.3 — perf_counter_ns 独立资格验证

## 0. 结论：**限制性授权进入下一阶段验证层时钟试验**

按实验前单独提交的协议`a6e05e7`评估，所有required numeric checks通过：单线程、线程、进程、sleep/进程suspend、CPU负载连续性、对precise wall漂移、单线程/负载调用开销。
**授权`time.perf_counter_ns()`作为下一阶段的验证层事件时钟候选，在相同host/Windows/Python/AC/平衡电源及当前电源状态下继续受控试验。**

授权不是无限制的，也不是生产授权：

- 不是正式生产/播放时钟，不改旧P0门禁、不自动启用RT-UNDERRUN-v2通过判定。
- 观察到CPU负载期间仍保持连续性，但`CurrentMhz`读数全程2304MHz、没有实际频率变化可证实；AC状态全程在线，未测电池/AC切换或OS系统睡眠S3/S0。因此**不能宣称已覆盖这些电源状态变化**。
- 下一阶段仍须独立验证coherent bracket、最小遥测开销、确定性矩阵和真实欠载判定；本轮没有启动MLT Worker、PCM Stream、Stage C或新300秒测试。
- 没有修改生产时钟、线程优先级、缓冲/预缓冲、Reader/Worker、P0 harness或旧证据。

协议：[phase1847c3-stage-s3-clock-qualification-protocol.md](phase1847c3-stage-s3-clock-qualification-protocol.md)，预注册提交`a6e05e7`。
独立脚本：[qualify_stage_s3_perf_clock.py](../scripts/qualify_stage_s3_perf_clock.py)。

原始证据：

- [phase1847c3_s3_clock_qualification.json](evidence/phase1847c3_s3_clock_qualification.json)，SHA-256 `850419e7447ce8f96e1dbf92df07830e7afd6a67678cbd10e542f1dd68fe9777`，187,211 bytes
- [phase1847c3_s3_clock_evaluation.json](evidence/phase1847c3_s3_clock_evaluation.json)，SHA-256 `9c47e05f5edcc160a4e16a1f0175df2aa86e9d7077287242367b275dcaae848b`：保留初始评估器错误的审计及按预注册协议的评估结果；**没有修改原始JSON**。

## 1. 环境与实际时长

- Python 3.11.9 [MSC v.1938 64-bit]；Windows `Windows-10-10.0.26100-SP0` AMD64
- CPU：11th Gen Intel Core i7-11800H @2.30GHz，8核/16逻辑CPU；QPC frequency=10,000,000
- 电源方案：平衡 GUID `381b4222-f694-41f0-9685-ff5bb260df2e`；探针AC online、电池100%；`CallNtPowerInformation`可用，`CurrentMhz=2304` throughout
- 时钟信息：`perf_counter_ns`=QPC，monotonic true/adjustable false/报告100ns；`monotonic_ns`=GetTickCount64，报告15.625ms
- 开始/结束UTC：2026-12-22T07:17:08.764748Z → 07:19:26.080128Z；整套资格脚本候选时长约**137.212s**
- C2长跑完整`end-start`：**120.000452800s**；约4Hz产生480条原始样本；首末样本跨119.750153200s（采样相位，不等于运行时长）
- 仅纯时钟/子进程CPU负载；没有MLT/PCM导入或Worker

## 2. 预注册判定审计

原始JSON的初始自动评估`status=failed_required_gate`、`authorization=NOT_AUTHORIZED`来自脚本把C2的“长跑≥120s”误实现成“首末样本span≥120s”。实际pre-registered C2要求的是单线程长**运行**≥120s、约4Hz采样；原始数据已经记录完整run `end_ns-start_ns=120.000452800s`合格，相邻负差0、零差0、未丢样。

处理：

1. 保留原始JSON字节不动和初始自动verdict，不掩盖该事实。
2. 不修改任何阈值、不重跑、不删样、不换端点取有利值；按协议原文区分“整个run时长”和“采样首末跨度”。
3. 在evaluation JSON记录更正；修正脚本以后使用全程时长，历史原始结果仍保留。
4. 按协议C2的完整时长读法，全部required numeric checks通过。C7仍仅限制性授权。

## 3. 实际结果逐项

### C1 单线程紧密读取/分辨率

- 1.0001844s候选elapsed，2,059,123次观察
- 相邻零差=0、负差=0
- 最小非零差**400ns**；非零差p99 **1,000ns**；主要差值400/500/600ns
- max相邻差342,500ns：调度长间隔，按预注册单独报告，不用max否决分辨率
- 所有阈值通过

### C3 多线程一致性

- 8线程并发约5s；总**31,420,858**次候选读数
- 每线程负差0、零差0（各约3.0–4.7百万次）
- 所有线程首/末戳位于主线程候选start/end bracket内
- 另有5,000次显式主线程→子线程happens-before传递；`t0<=child<=t1`违例**0**
- 通过

### C4 多进程一致性与跨进程可比性

- spawn 4个子进程并发约3s，每子约114k读数，共**457,526**次；全部exitcode0
- 每子负差0、零差0；首末戳均在parent候选bracket内
- 1000次parent↔persistent child进程ping-pong，直接比较候选QPC绝对纳秒值：happens-before违例**0**，worker exit0、ready成功
- 跨进程绝对值直接可比；各子内部elapsed只使用各自同clock时间戳，没有和mono混算
- 通过

### C5 睡眠、恢复及进程挂起

- `time.sleep`：1/15/50/250/1000ms各3次，共15次；全部elapsed>0、after>=before、不低于请求
  - 1ms实测约1.549–1.553ms
  - 15ms约15.075–15.590ms
  - 50ms约50.203–50.605ms
  - 250ms约250.254–250.506ms
  - 1000ms约1000.241–1000.545ms
- 对独立helper进程执行3次`NtSuspendProcess`约500ms→`NtResumeProcess`：
  - child elapsed约500.4733–500.7456ms，after>=before、无重置
  - child after都在parent挂起包围戳内；suspend/resume status全0、child rc全0
- 通过。仅**进程挂起/恢复**；未使整机进入系统S3/S0睡眠，此点列为证据缺口。

### C6/C7 CPU负载、频率、电源状态

- 长跑约20–80s启动8个独立CPU burner（16逻辑CPU一半）；240条约4Hz样本位于负载窗口；burner均按测试结束终止，退出码1（主动terminate），全量负差0，C8漂移仍合格
- 初始、负载期间、负载后`CallNtPowerInformation`与`GetSystemPowerStatus`采样成功；CPU `CurrentMhz`始终报告2304，AC始终online，电池100%
- **没有观察到实际CPU频率或AC/电源状态变化**。负载下连续性和调用分布通过，但不能据此声称已测DVFS频率转换、拔AC、电池供电或系统sleep/resume恢复。
- 按预注册规则给限制性授权，非全面电源状态授权。

### C8 对系统高精度参考的漂移

- 长跑候选首末elapsed：**119.750153200s**
- `GetSystemTimePreciseAsFileTime`独立端点delta：119.750154500s
- 差 `delta_perf - delta_ref = -1,300ns`；drift **-0.0108559ppm**（阈值±50ppm）
- 候选与precise wall每个约250ms相邻elapsed差的绝对值最大**33,800ns**（阈值2ms）
- 原始QPC换算elapsed与Python候选elapsed差 **-10,900ns**（阈值1ms）
- 参考wall负差0；未检测到wall step；候选负差0
- 通过
- 限制：precise wall可调并可能共享QPC底层硬件；它不是完全独立的外部计量源。原始QPC也主要用于Python转换/同源一致性；不能将三者相互一致过度解释成独立证明物理时间精度。

### C9 调用开销（单独与并发负载）

方法：候选钟作为outer，`t0=perf; target(); t1=perf`测round-trip；包含outer两次及target；单次round-trip的100ns级值可round到0，故报告分布统计，不把0当免费调用。另测batch mean与空循环。

|测量 ns|p50|p95|p99|mean|max|
|---|---:|---:|---:|---:|---:|
|候选单独，N=200,000|100|100|200|97.133|20,400|
|旧mono单独对照，N=200,000|100|100|100|80.031|16,700|
|候选并发负载，16 bursts×100,000=1,600,000|100|200|200|129.4195|73,200|

- 候选单独batch mean含Python循环：**57.784ns/call**（旧mono40.584ns；空循环10.253ns/iteration）
- 负载阶段8个CPU burn子进程同时活跃，候选总采样耗时480.5928ms；p50=100ns,p95=200ns,p99=200ns,max=73,200ns。尾最大是调度离群，报告不减掉。
- 预注册阈值：单独p50≤1,000ns、p99≤5,000ns通过；负载p50≤2,000ns、p95≤20,000ns、p99≤100,000ns且N≥1m通过。候选单独p99=200ns、负载p99=200ns、batch≤500ns通过。
- 旧的monotonic_ns只作对照，不用于候选判定或混算。

### C10 与旧monotonic_ns的偏差/量化差异

- 候选是QPC高分辨率事件钟；短时紧循环400ns级起、p991µs，无粗15ms台阶。
- 旧`monotonic_ns`本机是GetTickCount64粗tick，S.3长跑span119.75s只前进119.75s（步长15/16ms），而候选对wall仅-1.3µs；两者不能混算绝对时间差。
- 只将旧mono原始值保留对照；不重算旧Stage S、不启用新gate。

## 4. 结论与未通过/证据缺口

**授权结论：限制性通过，允许`perf_counter_ns`进入下一阶段作为验证层事件时钟候选继续受控试验。** required numeric gates全部通过。若按原始自动verdict看，C2为失败；审计确认是评估端点错误而非测量不符协议，已在evaluation文件透明保留。

未验证/不能声称：

1. 实际系统sleep/S3/S0 resume未做（仅sleep函数和进程suspend/resume）。
2. 电池/AC切换未做；CPU频率读数全程2304MHz，未证明实际DVFS切换下行为；只观察负载下连续稳定。
3. 本机137s实验不是无限期/跨机保证；下一阶段仍须实际测量新遥测开销和coherent bracket，不能只凭高分辨率就忽略相位误差。
4. precise wall参考是可调时间且可能同底层硬件，非独立计量认证；没有做跨机/外部原子钟比对。
5. 未授权生产时钟替换、P0旧门禁修改或RT-UNDERRUN-v2直接启用；Stage S原失败保持，Stage C未开始。

**S.3完成的是候选时钟的独立验证层资格，不是Stage S改判或新性能测试结果。**

## 5. 回归附注（不归入时钟资格阈值）

本轮没有改现有测试或生产代码；资格脚本是独立stdlib/Win32-only脚本。收尾尝试既有全量回归时观察到两次非时钟项目异常：

结构化回归附注：[phase1847c3_s3_regression_notes.json](evidence/phase1847c3_s3_regression_notes.json)，SHA-256 `f853dd6034198117e8b960c8ec3b79d0229351b47194252724a64f3a090be5a6`（含三次命令/log哈希及崩溃残留lease清理）。

1. 第一次`.\scripts\run_tests.cmd -q`：**299 passed,1 failed**，耗时129.70s。失败为`tests/test_audio_monitor.py::test_host_monitor_real_pcm_play_pause_seek_end_and_invalidate`：ffplay audio mixdown worker退出`3221226356`（`0xC0000374`）。没有clock/power进程残留；同一测试单独原样复跑**1 passed in2.45s**。
2. 第二次全量原样复跑在既有P0 real fixture的`compiler.py:close()` teardown发生Windows fatal exception `0xC0000094`（除以0），进程退出`0xC0000094`。不是新的S3脚本调用路径。

崩溃留下了一个未跟踪的测试lease目录；确认无worker/audio进程存活后已按解析出的工作区路径清理，不把该残留当S3资格证据或提交。
因此本轮不能报告“全量300 passed”；先前S2的全量green摘要不覆盖这次观察。该原生异常/疑似既有flake需作为独立稳定性问题留证，不属于S.3候选时钟判据，本轮没有修改MLT/音频/测试来修补或隐藏，也没有以此把时钟结论改判为通过/失败。时钟原始JSON与脚本执行均已完成。
