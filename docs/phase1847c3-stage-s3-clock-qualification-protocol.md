# Phase 1.8.4-7C-3 / Stage S.3 — perf_counter_ns 资格验证预注册协议

状态：**在运行S.3资格实验之前固定。** 后续只能报告通过/失败/缺口，不得看到结果后改阈值、缩短要求、换参考或删项目。设计依据为S.2审查；不是新性能门禁或生产时钟授权。

## 1. 范围/环境

- 唯一候选：`time.perf_counter_ns()`；Python 3.11.9 Windows 11（10.0.26100 AMD64），16 logical CPUs（11th Gen Intel i7-11800H，8核，标称约2.30GHz）；初始电源方案“平衡”、接AC、电池100%。最终值以证据metadata为准。
- 不启动MLT Worker/PCM Stream/实时播放，不改生产代码、时钟、线程优先级、缓冲/预缓冲，不运行新300s性能实验；不启用RT-UNDERRUN-v2。
- 所有时间戳为整数纳秒。**同一段elapsed两个端点必须来自同一clock**；比较不同clock只比较各自独立计算的elapsed（或同属于该clock的原始值），不相减两种clock的绝对时间戳。
- `GetSystemTimePreciseAsFileTime`（系统precise wall FILETIME，100ns单位）作为可用外部wall参考；它是可调系统时间，可能同时共享底层计时硬件，不能称完全独立计量源。另记原始QPC/frequency作内部一致性对照。检测到参考wall跳变时照实报告，不能静默删样。
- 主实验进程只做时钟工作；系统CPU负载由独立Python CPU burn子进程提供，不用MLT。实际系统休眠（S3/S0）和拔AC切换不强制触发，避免中断本机；若未发生，只作证据缺口。

## 2. 预注册测试与通过标准

所有数值阈值在实验前固定；结果按原始值和阈值判定，不按四舍五入到阈值边缘改写。

|ID|实验|通过标准|
|---|---|---|
|C1|单线程紧密连续读取候选钟约1s|观察≥1,000,000次；相邻负差=0；零差需为0（候选调用间至少前进）；最小非零差≤1,000ns；非零差的p99≤5,000ns。单次调度长间隔单独报告，不用max否决高分辨率。（若实际出现零差/负差必须按结果报告失败，不能放宽。）|
|C2|单线程长连续运行≥120s，约4Hz采样候选/perf参考/原始QPC/旧mono|所有相邻候选差≥0、负差=0；结束晚于开始；原始采样与汇总不丢。|
|C3|8线程并发读候选约5s；另5000次父子线程happens-before传递|各线程相邻差负=0；各线程全部戳落在主线程开始前/结束后的候选bracket内；传递中`parent_before<=child<=parent_after`违例=0。|
|C4|4个spawn子进程并发读候选约3s；另1000次父子进程ping-pong|子进程相邻负差=0；各子首末戳落在parent候选bracket内；跨进程原始QPC候选值直接比较的happens-before `parent_before<=child<=parent_after`违例=0；子进程内elapsed只用自己的戳。|
|C5|主线程`time.sleep`覆盖1/15/50/250/1000ms各3次；子进程挂起/恢复500ms×3|sleep每次elapsed>0、nearest requested不低于要求、无负差；进程suspend后子候选after>=before，child elapsed≥400ms且≤5000ms；子after/before在parent包围戳范围，无回退/重置。实际系统S3/S0不做，列缺口。|
|C6|长跑约20–80s启动8个CPU burn子进程（16逻辑CPU一半），之后恢复低负载|全程及负载窗口相邻负差=0；C8漂移标准在全程仍满足；记录负载子进程启动/退出和CPU/频率/电源状态。负载造成的采样调度间隙不冒充分辨率变化。|
|C7|电源/CPU频率|记录OS电源方案、AC/battery状态、CPU型号与可获得的CurrentMhz/MaxMhz在低负载和负载阶段；记录变化是否实际发生。若未观察到实际频率或AC/电源状态转变，只能给限制性授权并明确缺口，不声称覆盖所有电源状态。|
|C8|长跑对precise wall参考与原始QPC drift|长跑实测elapsed≥60s（计划≥120s）；`abs(delta_perf_ns-delta_ref_ns)<=5,000,000ns`；drift ppm=`(delta_perf-delta_ref)/delta_ref*1e6`绝对值≤50ppm；每个约250ms相邻样本的绝对差≤2,000,000ns；原始QPC换算elapsed与候选elapsed绝对差≤1,000,000ns。若系统时间参考发生step，保留并单列，不静默剔除。|
|C9|调用开销：单独无负载与并发CPU负载|单线程N=200,000次round-trip：t0=候选时钟，调用目标clock，t1=候选时钟；候选/旧mono各测。候选round-trip p50≤1,000ns、p99≤5,000ns；批次mean含Python循环≤500ns/call。负载阶段16个独立100,000-call burst（共≥1,000,000样本，8个burner活跃）候选round-trip p50≤2,000ns、p95≤20,000ns、p99≤100,000ns；同时测旧mono仅供对照、不要求相同阈值。报告p50/p95/p99/max、loop baseline、负载下调度尾。|
|C10|量化/兼容|全程保留两钟原始值，不串联相减；候选连续非零差典型/最小与旧mono的15/16ms量化分别报告。旧`monotonic_ns`输出仅作比较，不用作候选失败的替代通过。|

## 3. 预设判定与授权规则

- **required numeric gates：C1–C4、C5的sleep+进程suspend、C6负载连续性、C8 drift、C9开销。** 任一失败或证据缺失 → 本轮“不授权”；不能事后调阈值重跑挑选通过。
- C7收集成功且实际观察到负载引发频率变化、无异常，则可考虑全面进入下一验证阶段；若电源/频率实际转移没有发生，则仅可给**限制性授权**：在相同host、Windows版本、AC/平衡电源、相同电源管理条件下，将`perf_counter_ns`作为下一阶段**验证层事件时钟候选**继续独立试验和开销验证；不得声称已覆盖电池/AC切换或系统S3/S0恢复。
- 即使授权，也不修改正式生产时钟、P0旧门禁或默认；不直接启用RT-UNDERRUN-v2通过判定。下一阶段仍须把该clock与coherent bracket/开销验证结合，不能单凭本clock-only资格实验宣称欠载门禁已验证。
- 原始JSON、报告和probe脚本一起提交；pre-registration文件在结果产生前单独提交可审计。不得修改本协议标准/结果。
