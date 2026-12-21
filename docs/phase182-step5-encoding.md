# Phase 1.8.2 · Step 5 — 编码/帧交付瓶颈验证：fast PNG vs raw RGBA→Canvas

状态：**两个独立单变量实验，均为真实窗口 + 真实Qt时钟 + 实验QThread/Scheduler；每个新模式完整重复两轮300秒（共4次完整运行，均已落盘）。结果确认：省掉PNG编码可让预览接近/达到30fps并大幅降低显示延迟；fast PNG两轮9000/9000帧全部显示、约30.00fps；raw RGBA约29.98fps但每轮有3–8个旧帧因HTTP异步晚到被React门丢弃（无倒灌）。仍仅为实验，不合入正式播放。**

![Step5 raw RGBA experiment window: 640x360 raw RGBA over local HTTP written directly to Canvas ImageData](evidence/phase182_step5_raw_rgba.png)

> 实验页头部文案沿用了Step4 harness；“TRANSPORT raw_rgba”、计数8997/3与`640×360 raw RGBA`是Step5第二轮真实显示证据。

- 汇总/重复数据：[phase182_encoding_repeats.json](evidence/phase182_encoding_repeats.json)（两轮指标、baseline、PNG尺寸样本）；第二轮完整汇总：[phase182_encoding_ab.json](evidence/phase182_encoding_ab.json)；逐轮证据：`phase182_step5_*_run1.json`为第一轮，`phase182_step5_*.json`为第二轮；脚本：[experiment_phase182_encoding_ab.py](../scripts/experiment_phase182_encoding_ab.py)。
- 代码：实验worker [preview_worker_spike.py](../src/mediastudio/experiments/preview_worker_spike.py)、实验Host/Window [preview_window.py](../src/mediastudio/experiments/preview_window.py)、实验React [ExperimentPreview.tsx](../frontend/src/experiment/ExperimentPreview.tsx)、测试 [test_preview_experiment_window.py](../tests/test_preview_experiment_window.py)。
- **未修改正式TimelineHost播放/正式React/App/bridge/compiler/音频，未做1.8.3；没有把两种实验方案并入正式链路。** QThread、PreviewSchedulerSpike、真实WebChannel、React token门全部保留。本轮只改一个主要变量。

## 单变量设计

| 实验模式 | 相对Step4基线的唯一主要变化 | 传输/显示 |
|---|---|---|
| `png_fast_data_url` | 保持data URL/WebChannel与完整worker流程；只把 `QImage.save(PNG)` 换成标准库最小PNG编码：RGBA8、每行filter-none(0)、`zlib.compress(level=1)`、标准IHDR/IDAT/IEND CRC | WebChannel大data URL → React `<img>`解码 |
| `raw_rgba` | 保持local HTTP二进制、小WebChannel元数据、React token门；worker不建QImage、不PNG、不Base64，直接返回MLT原始RGBA bytes | HTTP `/frame/<job>.rgba` → React fetch→`ImageData(new Uint8ClampedArray(buffer))`→Canvas `putImageData`；无PNG解码 |

基线与Step5使用同一项目、1920×1080@30 profile两轨9000帧、preview640×360、真实窗口与真实时钟；每轮完整300秒。**Step4基线是之前同机单轮；Step5每个新模式是在其后顺序跑的两轮独立完整300秒。**

## 实验一：替代 PNG 编码实现（只换编码器）

对照：Step4 `data_url`（Qt PNG）单轮 → Step5 `png_fast_data_url` 两轮。

| 指标 | Step4 Qt PNG data URL | fast zlib PNG Run1 | fast zlib PNG Run2 | 两轮均值/观察 |
|---|---:|---:|---:|---|
| 有效React显示fps | 28.131 | **30.002** | **30.003** | ≈30.003；两轮均9000/9000帧 |
| 主线程接受 / React显示 | 8439 / 8439 | 9000 / 9000 | 9000 / 9000 | pending覆盖0；无接受后未显示 |
| 显示时钟滞后 p95 / max | 2 / 3帧 | 1 / 2帧 | 1 / 2帧 | 明显收敛 |
| GUI 20ms心跳 p95 | 20.729ms | 20.737ms | 20.775ms | 两轮≈20.76，仍接近20ms定时精度 |
| GUI心跳 max | 33.494ms | 28.154ms | 39.475ms | 单次max有波动；均远低于生产基线125.982 |
| 请求→React显示 mean | 55.007ms | 33.190ms | 33.024ms | 两轮≈33.11ms（约−39.8%） |
| 请求→React显示 p95 | 83.423ms | 39.166ms | 38.558ms | 两轮≈38.86ms（约−53.4%） |
| 请求→React显示 max | 112.863ms | 77.990ms | 91.765ms | 两轮≈84.88ms |
| Worker MLT render mean | 13.762ms | 14.022ms | 13.921ms | ≈13.97ms，基本同负载 |
| **Worker PNG encode mean / p95** | **17.046 / 26.362ms** | **3.862 / 5.180ms** | **3.857 / 5.174ms** | **≈3.86 / 5.18ms；编码均值降低约77.4%** |
| Worker Base64 mean | 0.154ms | 0.251ms | 0.250ms | 仍≈0.25ms，小且略增（PNG更大） |
| Worker render→encoded mean / p95 | 31.640 / 41.394ms | 18.722 / 21.513ms | 18.614 / 21.209ms | 两轮≈18.67 / 21.36ms；比基线约−41.0% |
| React data URL解码 mean | 1.147ms | 1.389ms | 1.387ms | 略增约0.24ms，仍很小 |
| React收到→显示回调 mean | 12.339ms | 11.464ms | 11.421ms | ≈11.44ms |
| 宿主Python CPU（单核%） | 150.7% | 130.1% | 120.9% | 两轮均值125.5%，比基线低约25个百分点 |
| 宿主RSS峰值 | 548.26MB | 597.85MB | 586.91MB | 两轮均值592.38MB；峰值约高44MB（见限制） |

**结论**：PNG编码确实是可优化的核心瓶颈。只替换编码器后，worker render→encoded从约31.6ms降到约18.7ms，请求→React显示p95从约83.4ms降到约38.9ms；两轮都完整显示9000帧并刚好达到30fps节拍。Base64与WebChannel仍不是主因。

**代价**：fast zlib是更快的“大文件”取舍。30个640×360样例帧（240帧素材循环每8帧抽取，见repeats JSON `png_size_tradeoff`）：

- Qt PNG均值 **25,011.4 bytes**（min1,777 / max75,191）；fast PNG均值 **42,312.1 bytes**（min5,380 / max127,435）；平均 **1.692倍（约+69%）**。
- 30帧fast PNG经QImage回读RGBA全部与worker原始RGBA一致；React真实窗口抽样帧RGBA hash与主线程从data URL解码PNG hash均4/4一致。
- 两轮fast模式正常播放主线程拒绝0、React拒绝0；无倒灌、无丢显示帧；关闭worker/session/thread干净。

## 实验二：raw RGBA 直接写 Canvas（省掉PNG编码与解码）

对照：Step4 `http_binary`（HTTP PNG→createImageBitmap）单轮 → Step5 `raw_rgba`（HTTP原始RGBA→ImageData/Canvas）两轮。

| 指标 | Step4 HTTP PNG binary | raw RGBA Run1 | raw RGBA Run2 | 两轮观察 |
|---|---:|---:|---:|---|
| 有效React显示fps | 29.063 | **29.975** | **29.992** | ≈29.98；接近30但非全帧显示 |
| 主线程接受 / React显示 | 8719 / 8719 | 9000 / 8992 | 9000 / 8997 | 主线程全部接受；**每轮少显示8/3帧** |
| React拒绝原因 | 0 | `duplicate_or_older_frame` 8 | `duplicate_or_older_frame` 3 | 异步HTTP晚到的旧帧被第二道门拦下，**未倒灌** |
| 显示时钟滞后 p95 / max | 2 / 2帧 | 1 / 2帧 | 1 / 2帧 | 显示出来的顺序保持单调 |
| GUI心跳 p95 / max | 20.766 / 22.349ms | 20.701 / 22.240ms | 20.761 / 23.604ms | ≈20.73 / 22.92ms，稳定 |
| 请求→React显示 mean | 55.495ms | 23.767ms | 24.324ms | 两轮≈24.05ms（约−56.7%） |
| 请求→React显示 p95 | 82.699ms | 37.104ms | 39.227ms | 两轮≈38.17ms（约−53.9%） |
| 请求→React显示 max | 101.568ms | 80.446ms | 76.785ms | ≈78.62ms |
| Worker MLT render mean | 12.723ms | 12.981ms | 13.197ms | ≈13.09ms，同负载 |
| Worker PNG encode mean | 16.776ms | **0** | **0** | 完全不执行 |
| Worker Base64 mean | 0.002ms | 0 | 0 | 完全不执行 |
| Worker render→交付 mean / p95 | 30.153 / 39.338ms | 13.541 / 14.850ms | 13.764 / 15.568ms | 两轮≈13.65 / 15.21ms（相对−54.7%） |
| React HTTP fetch mean / p95 | 4.910ms（PNG） | 6.957 / 15.200ms | 6.925 / 15.100ms | 原始帧每帧921,600 bytes；取回均值更大且尾部更重 |
| React PNG解码 createImageBitmap | 3.201ms | — | — | — |
| React ImageData构造 mean | — | 0.029ms | 0.029ms | 几乎免费；Canvas put/commit计入总回调 |
| React收到→显示回调 mean / p95 | 16.553 / — | 8.833 / 21.668ms | 9.117 / 22.826ms | 均值≈8.98ms；高尾仍受HTTP取回异步影响 |
| 宿主Python CPU（单核%） | 154.4% | 125.7% | 123.0% | 两轮均值124.35%，比HTTP PNG基线低约30个百分点 |
| 宿主RSS峰值 | 585.68MB | 663.51MB | 601.24MB | 两轮均值632.38MB；高峰值需关注（见限制） |

**结论**：raw RGBA把所有PNG编码/解码开销去掉，worker render→交付降到约13.65ms，请求→React显示p95约38.2ms、平均约24.0ms，GUI仍稳定。这是目前端到端实时性最好的实验路径；但原始字节流量远大于压缩PNG（640×360×4=921,600B/帧，本地HTTP取回且存在高峰值），并出现少量旧帧被丢弃。

### raw RGBA 的帧序/旧帧行为

- 主线程scheduler仍严格有界：两轮都 max in-flight=1、max pending=1、requests=enqueued=dispatched=accepted=9000，主线程拒绝0。
- 但HTTP fetch是异步的：较旧的raw帧可能比较新的帧更晚完成，到达React时 `frame <= 已显示同epoch最后帧`；React第二道校验报 **`duplicate_or_older_frame`** 并直接丢弃。Run1 8帧、Run2 3帧；因此显示8992/8997，而不是9000。
- **显示顺序/内容未被旧帧倒灌**：所有被接受的显示在同一epoch内按帧单调递增；晚到旧帧没有覆盖新画面。代价是每300s少显示3–8帧（0.03–0.09%）。这说明latest-wins UI验证有效，也说明raw HTTP若正式产品化需评估乱序/取消在途fetch或有序提交策略；本轮没有新增/正式化这类策略。
- 真实窗口专项测试：raw模式下播放中快速seek160→seek40→pause，只有当前epoch冻结帧settle并显示；绕过主线程注入旧epoch raw帧，React报`wrong_epoch`，DOM显示与acceptedCount不回到旧帧；两轮完整运行关闭时worker session同线程关闭、QThread finished、scheduler closed、in_flight/pending空。

## 像素与完整性

- 每轮两模式按确定采样帧 `[2250,4500,6750,8999]`：
  - fast PNG data URL：React解码RGBA SHA-256 **4/4==worker原始RGBA**；主线程从data URL解码PNG SHA-256 **4/4==worker fast PNG**。两轮均通过。
  - raw RGBA：React取回raw SHA-256 **4/4==worker RGBA**；Canvas `getImageData`回读RGBA SHA-256 **4/4==worker RGBA**。两轮均通过。
- 额外30帧样例fast PNG经QImage完整回读RGBA全部一致。
- 正常所有帧继续由主线程token + React二次token门保护；抽样hash只在4帧进行，不作为持续性能开销。

## 资源与限制

- CPU/RSS是宿主Python进程（主线程+worker线程），**不含**QtWebEngine renderer/GPU子进程；无生产Phase1.8.1同口径CPU/RSS。两轮是顺序单机样本（每个新模式n=2，仍非统计置信区间）。
- fast PNG和raw实验都显示宿主CPU下降，但同时RSS峰值较高；raw的两轮进程均是在前一个fast运行之后启动，启动RSS已432–443MB（分配器保留），峰值比较有偏，不能简单归为方案自身永久内存。
- fast PNG文件变大约69%，可能增加WebChannel字符串/解码/内存压力；这是自定义实验编码器，不含生产级压缩策略、元数据或异常处理，不应直接作为最终编码库选择。
- raw HTTP是受控实验传输，不是正式WebChannel二进制契约；本地回环取回、浏览器解码/Canvas绘制/React提交均计入显示回调，不是光电/物理显示器延迟。
- 实验窗口没有音频监听/PCM准备，不能直接替代正式播放的音频/CPU结论；未做1.8.3。

## 建议

1. **正式合入前仍不合入这两条实验路径**；继续保留QThread+Scheduler结论。
2. 下一轮若要选架构：优先评估 **fast/更可控的PNG编码器**（降低编码时间且接受/优化文件大小，需重复及真实音频负载）；raw RGBA在延迟/吞吐上更好，但必须解决或接受异步HTTP旧帧丢弃，并验证更大的内存/带宽成本。
3. 本轮已确认PNG编码是主要可优化费用，而不是Base64；“解耦主线程”与“降低帧成本”两步都得到真实300秒重复证据。最终仍需把CPU/RSS、音频负载、多种运行方差和更可靠编码实现纳入正式架构评审。

测试：**Python 116 passed in 65.42s，Vitest 24 passed**（新增fast PNG像素测试、raw RGBA像素测试、raw快速seek/pause/旧epoch防倒灌测试；原有5项真实窗口相关测试全部通过）。
