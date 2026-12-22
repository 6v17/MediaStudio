# Phase 1.8.4-7C-3 / Stage S.5 / G1.1 — 实时测量语义修正

## 0. 状态

**G1.1完成：计划截止时间不再被调用时钟覆盖；锁时间字段明确标为退出前边界而非真实释锁后时间。G1.1真实Handle证据单独保存，未覆盖G1原JSON，未进入G2。**

- 基准HEAD `b713f14`。只改验证模块、G1验证脚本、测试、报告/证据和README；未改生产PCM/MLT/Builder/Compiler/Worker/Reader/UI/Feeder/priority/cap/prebuffer/P0 harness/benchmark脚本。
- 未跑300秒/Stage C/G2，未改verifier分类阈值，未将非阻塞烟测冒充实时PASS。
- 定向：**94 passed in0.96s**（原S4 89＋G1 2＋G1.1 3）。
- 全量：**394 passed in109.84s**。另有一次先行的原生MLT崩溃见§6，未隐藏、未计为通过。

证据/报告：

- [G1.1真实Handle证据](evidence/phase1847c3_s5_g11_real_handle.json)：SHA-256 `0415f0cf9fb31b910c7d08926de5163a4d3842af5280820bcd13bc9bf7389360`
- [G1.1检查索引](evidence/phase1847c3_s5_g11_checks.json)：SHA-256 `799c125312ceb33f251ee0e4952386fbc2c62b6e7b9a77fcd88a8424e057d097`
- G1原证据保持不动：[G1真实JSON](evidence/phase1847c3_s5_g1_real_handle.json) SHA-256仍`9b418fcd2f2283536a54241b0b9230ff0ea6770077aa66fb9d80b6c4cb74dd16`；[G1检查索引](evidence/phase1847c3_s5_g1_checks.json)仍`1c647008…`。

## 1. 修改文件清单

相对`b713f14`：

- `scripts/verify_phase1847c3_stage_s5_g1.py`
  - 默认输出改为新G1.1 JSON，schema/head/stage更新；原G1 JSON不覆盖。
  - 新增纯函数`_scheduled_due_ns(t_play, consumed, request)`：原始计划截止时间。
  - 新增`_timing_sample(...)`：只接受S3候选perf clock身份；明确拒绝monotonic/time等域。
  - 删除“sleep后`due=clock()`覆盖计划”的路径；逐样本分别记录due/call_start/call_return/try_completed/call_late/read_service。
  - 脚本断言`probe.scheduled_due_ns == scheduled_due_ns`。
- `scripts/underrun_v2.py`
  - `DemandProbe.lock_released_ns`重命名为`lock_release_boundary_before_exit_ns`。
  - comments/doc明确：仍在持锁时、退出acquisition boundary之前的采样，**不是**真实释锁/唤醒之后的时间；无精确释锁时间声明。
  - 记录字段、字段结构验证、顺序验证、planned h_hi、block校验、G_CLOCK finding、三处adapter issuer全部使用新字段；旧字段名不再存在。阈值和分类规则未改。
- `tests/test_phase1847c3_s4_underrun_v2.py`
  - 只适配新字段名（构造/冻结字段检查/ring键名）；原89项语义保持。
- `tests/test_phase1847c3_s5_g11_timing_semantics.py`（新增）
  - 3项：due不被call start/return覆盖；clock域明确拒绝其他钟；旧锁字段移除、新边界名与文档语义。
- `docs/evidence/phase1847c3_s5_g11_real_handle.json`、`docs/evidence/phase1847c3_s5_g11_checks.json`（新增）
- `docs/evidence/pytest-summary.txt`更新为最终通过结果；README标记G1.1；本报告新增。

## 2. 计划截止时间修正

G1旧行为：计算due后，等待醒来又执行`due=clock()`，adapter/Probe收到的是唤醒时刻而非原计划。

G1.1：

```python
request = target_request
scheduled_due_ns = _scheduled_due_ns(t_play, consumed, request)
while clock() < scheduled_due_ns:
    time.sleep(...)
call_start_ns = clock()
# adapter.try_read(..., scheduled_due_ns=scheduled_due_ns)
call_return_ns = clock()
assert probe.scheduled_due_ns == scheduled_due_ns
```

计划公式（整数纳秒）：

```text
scheduled_due_ns = t_play + ceil((consumed_bytes + requested_bytes) * 1e9 / 192000)
call_late_ns = max(0, call_start_ns - scheduled_due_ns)
read_service_ns = call_return_ns - call_start_ns
```

`try_completed_ns`单独来自Probe，`call_return_ns`是adapter/直读调用已返回的时钟采样；`observe`另计时。所有上述量测都来自同一S3受限验证候选`time.perf_counter_ns`（`_timing_sample`检查函数身份；脚本无`time.monotonic`调用）；没有跨clock域换算/混合。

### 样本（G1.1新证据，cycle0 adapter_enabled）

|量|第一条请求ns|最后一条请求ns|
|---|---:|---:|
|计划截止scheduled_due_ns|64,506,069,211,467|64,506,898,544,800|
|调用开始call_start_ns|64,506,069,525,900|64,506,898,833,400|
|Probe try_completed_ns|64,506,069,608,800|64,506,898,903,300|
|锁释放边界（退出前）ns|64,506,069,609,200|64,506,898,903,600|
|调用返回call_return_ns|64,506,069,664,800|64,506,898,929,300|
|调用迟到call_late_ns|314,433|288,600|
|读取服务read_service_ns|138,900|95,900|

- 第一条：due与call_start不同；迟到314,433ns，服务138,900ns，返回不是due。
- 最后一条：原始due仍保留；迟到288,600ns，服务95,900ns。
- 每一条G1.1 adapter Probe都断言其`scheduled_due_ns`等于原计划due；不覆盖。
- 逐样本原始时间及`try_completed_ns`在G1.1 JSON的`modes[*].timing_samples`；Probe锁时间和边界在`modes[*].probes[*]`。
- 未运行环境sleep保证精确唤醒；采样到正迟到量正是实际结果，没有把它隐去或改成零。

## 3. 锁时间戳语义

旧字段`lock_released_ns`容易暗示“已释放后的时间”，但旧代码在退出`with self.cv`之前就采样。

G1.1从DemandProbe及ring记录中改用唯一名称：

```text
lock_release_boundary_before_exit_ns
```

- 语义：当前线程仍拥有RLock、即将离开acquisition boundary的边界采样。
- **不是**实际`__exit__`完成后的时间，也不是Condition.wait的精确release/wakeup时间。
- 没有修改生产Reader去埋精确点，也没有伪造精确值；旧名不再作为API字段存在。
- `try_completed_ns`仍在锁内读取；退出with后单独检查`owned_after_release=False`，所以`atomic_same_lock`仍由实际锁持有证据决定，未变。
- G1旧JSON保留旧语义快照，不重写；G1.1新JSON中所有Probe均含新边界字段。

## 4. G1.1真实Handle结果、分类与解释

同一短时真实MLT S1 audio-only、30帧/192000bytes、S3候选钟；3轮×3模式=9 fresh真实Handle：

- **9/9**所有模式bytes/SHA与oracle一致，core COMPLETED、cleanup normal；G1数据完整性未受影响。
- 18个enabled Probe仍全部full、attested、atomic、owner正确、observe释锁后；ring dropped0、无instrumentation errors。
- **18条enabled分类仍为`NOT_PASS_CONSUMER / WAKE_OR_SERVICE_LATE`，没有PASS，也没有改变阈值去求PASS。**

正确保留due后，可以更清楚地解释分类：

- enabled样本`call_late_ns`中位309.867µs、范围97.966–531.800µs；`read_service_ns`中位98.9µs、范围88.7–146.5µs。
- 计划due是仍到期的原始边界；线程实际开始已晚于它，读取服务还继续耗时。在`lock_release_boundary_before_exit_ns`附近计算的`p_hi`略超前于`after.X`/到due计划量；verifier现有逻辑对完整读取但consumer晚到/服务晚到的真实情况报`WAKE_OR_SERVICE_LATE`。
- 这是非阻塞G1 driver的实际唤醒/服务迟到分类，既不是SUPPLY_SHORTFALL，也不是instrumentation invalid；**不能把它改写成实时PASS，也不能据此声称阻塞读取通过。**
- 本次修正没有更改分类阈值或重试挑PASS；它让时间evidence更真实，并允许这样解释。

基础耗时是新一次短样本，不可与旧G1逐值比较：

|模式（n=18）|read服务中位（min–max）|call迟到中位（min–max）|observe中位|
|---|---:|---:|---:|
|plain_try|65.50µs（51.90–116.70）|293.40µs（42.10–632.60）|—|
|adapter_disabled|111.00µs（88.30–148.80）|292.38µs（98.23–659.23）|—|
|adapter_enabled|98.90µs（88.70–146.50）|309.87µs（97.97–531.80）|67.30µs（54.70–208.40）|

短时/顺序/小样本，只作基础对照，不是零扰动或生产性能验收。

## 5. 测试与全量

定向：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_phase1847c3_s4_underrun_v2.py tests/test_phase1847c3_s5_g1_real_handle.py tests/test_phase1847c3_s5_g11_timing_semantics.py -q
# 94 passed in 0.96s
```

新增G1.1测试检查：

- 多种consumed/request下due公式精确；人为晚调用/返回/different try_completed不会覆盖due；
- call_late/read_service数值分别正确；
- `time.monotonic_ns`/`time.time_ns`/新lambda钟被拒绝；脚本无monotonic读取；
- 旧`lock_released_ns`字段和源码名已移除，新长名和文档“不是真实释锁后”存在。

全量最终：

```powershell
.\scripts\run_tests.cmd -q
# 394 passed in 109.84s
```

## 6. 全量中的一次原生崩溃（如实记录）

第一次全量尝试在较早的`tests/test_phase1847c3_p0_real.py::p0_real` fixture构建阶段，Windows原生异常`int divide by zero`、进程退出`0xc0000094`；堆栈是`src/mediastudio/engines/mlt/compiler.py:286 close`，不是本次验证代码帧。日志`.cache/pytest-phase1847c3-s511-full.log`，**这次未完成，不计通过**。

未修改生产/编译器和门槛；确认无残留进程后，同一最终代码重试全量一次，**394 passed in109.84s**，日志`.cache/pytest-phase1847c3-s511-full-retry.log`。这记录一次原生MLT瞬时崩溃，不把它隐藏成一直全绿，也不以此改变代码范围。

崩溃另留下一个未跟踪的临时lease目录`mediastudio-pcm-q2jilv0q`（launch/snapshot/status/stderr，无活进程）；已核对该工作区内的精确路径后只清理该崩溃产物，未触碰跟踪文件或历史证据；最终工作区不包含该残留。

## 7. 生产文件未修改证明

- `src/mediastudio/engines/mlt/pcm_stream.py`: SHA-256 `342cf98757dcb23becbbd1024939d6d370a9fff228c08b50fb99aeca1905aca5`
- `src/mediastudio/engines/mlt/pcm_stream_worker.py`: SHA-256 `7205b4a7052f3fa159f970853a5d11bed4e9400f2f3434a8e74c83a703dd263e`
- 与G1/S.5设计时相同；git范围只有验证脚本/验证模块/测试/报告证据/README。未改MLT Builder/Compiler、UI/Feeder/正式播放/P0 harness/benchmark或调度、cap、chunk、prebuffer、priority。

## 8. 未验证边界与暂停

- G1.1仍只是非阻塞真实Handle烟测；未实现/验证阻塞`cv.wait`、blocking continuation、真实S2 graph、真实MLT partial/empty/supply gaps、discard终态等。
- 无零扰动/低扰动结论；真实enabled仍NOT_PASS_CONSUMER。
- 未跑300秒/Stage C/G2，未接正式播放/门禁。
- **G1.1完成，提交后暂停，等待独立审查；不自动进入G2。**
