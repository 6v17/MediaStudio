# Phase 1.8.2 · Step 4 — 预览管线专项性能实验：PNG data URL vs HTTP binary

状态：**同一真实窗口/真实时钟/QThread+Scheduler/真实 WebChannel+React 下，两种传输各跑完300秒。保持PNG/base64算法不变并拆分计时后确认：PNG编码是主要 worker 成本，Base64本身很小；HTTP二进制这一轮带来更高预览更新率（29.06 vs28.13fps），但平均请求→显示延迟基本不变、React取回+解码更慢、CPU/RSS没有更低。仍只是实验，不合入正式播放。**

![Phase 1.8.2 Step 4 binary transport experiment window: PNG bytes fetched over loopback HTTP and decoded by createImageBitmap into React canvas](evidence/phase182_step4_http_binary.png)

- 汇总数据：[phase182_transport_ab.json](evidence/phase182_transport_ab.json)；分模式原始数据：[data_url](evidence/phase182_step4_data_url.json)、[http_binary](evidence/phase182_step4_http_binary.json)；脚本：[experiment_phase182_transport_ab.py](../scripts/experiment_phase182_transport_ab.py)；实验宿主：[preview_window.py](../src/mediastudio/experiments/preview_window.py)；实验 worker：[preview_worker_spike.py](../src/mediastudio/experiments/preview_worker_spike.py)；实验 React：[ExperimentPreview.tsx](../frontend/src/experiment/ExperimentPreview.tsx)。
- 仍**未接入正式 TimelineHost/TimelineWindow正式播放/App/bridge/正式React**；QThread+Scheduler保留。仅实验模块新增了 **local HTTP binary PNG** 变体；正式PNG/base64算法未优化（只在实验worker内拆开计时）。未做1.8.3音频渐进/转场。
- 真实窗口、真实1920×1080@30 profile/640×360 preview、9000帧、V1+A1两轨、同样的300.106s计划播放（实际300.108s data URL、300.094s binary）。两个模式顺序运行、单次完整300秒，不是并发；不是多变体多次统计。

## 两种传输

| | data_url（Step3实验路径） | http_binary（Step4替代） |
|---|---|---|
| Worker | MLT render → RGBA hash → PNG编码 → Base64 → JSON字符串 → queued signal | MLT render → RGBA hash → PNG编码 → Python bytes → queued object signal |
| WebChannel payload | 大字符串 `data:image/png;base64,...` | 小JSON元数据 `{ticket,binary_url,width,height,verify_pixels}` |
| React接收 | JSON.parse → `new Image().src=data_url` → decode/onload → token再验 → `<img>` | token验→`fetch(binary_url).arrayBuffer()`→`createImageBitmap(Blob PNG)`→token再验→`<canvas>.drawImage` |
| UI像素 | RGBA hash比对 | RGBA hash + 客户端收到PNG字节SHA256比对 |

## 300 秒结果（相同条件）

| 指标 | Phase1.8.1正式主线程基线 | Step4 data_url | Step4 http_binary |
|---|---:|---:|---:|
| 有效React显示更新率 | 27.572fps | 28.131fps | **29.063fps** |
| React显示帧数（主线程接受数） | 8272 signals（生产只发snapshot信号） | 8439（8439 accepted） | 8719（8719 accepted） |
| GUI 20ms心跳 p95 | 80.009ms | 20.729ms | 20.766ms |
| GUI心跳 max | 125.982ms | 33.494ms | **22.349ms** |
| 实际播放墙钟 | 300.111s | 300.108s（+141.17ms） | 300.094s（+127.44ms） |
| 显示时钟滞后 p95 / max | — | 2 / 3帧 | 2 / 2帧 |
| pending被最新覆盖 | — | 560 | 280 |
| 主线程拒绝 / React拒绝 | — | wrong_epoch1 / 0 | wrong_epoch1 / 0 |
| 请求→React显示回调 mean / p95 / max | — | 55.007 / 83.423 / 112.863ms | 55.495 / 82.699 / 101.568ms |

- 对比Step3 Worker data URL 300s：28.029fps/心跳p9520.722/max23.413；本轮重复data URL为28.131/20.729/33.494，说明单次运行有波动（fps约0.1、心跳max可变化）。
- 对比data URL→binary：**fps +0.932（约+3.31%）**，max心跳更低（但data_url的33ms仍远好于主线程基线126ms）；平均请求→显示几乎一样（+0.488ms），p95略低0.7ms、max低11.3ms，差异小且单次运行不能证明binary更实时。
- http_binary 达到29.063fps（超过建议29的阶段门槛一点点），但仍未到30；data_url28.131也未到30。GUI在两种实验模式下都保持接近20ms定时精度。

## 成本拆分（毫秒，mean / p95 / p99 / max）

| 阶段 | data_url | http_binary |
|---|---|---|
| Worker MLT render | **13.762 / 15.890 / 17.940 / 64.828** | **12.723 / 14.124 / 15.942 / 53.785** |
| Worker RGBA hash（仅实验校验） | 0.580 / 0.692 / 0.820 / 2.248 | 0.561 / 0.606 / 0.688 / 1.737 |
| Worker PNG encode | **17.046 / 26.362 / 29.148 / 38.273** | **16.776 / 25.533 / 28.368 / 30.510** |
| Worker Base64 | 0.154 / 0.238 / 0.299 / 0.834 | **0.002**（主动跳过） |
| Worker render→encoded总时长（不计随后JSON/emit） | **31.640 / 41.394 / 45.172 / 78.190** | **30.153 / 39.338 / 42.064 / 66.455** |
| dispatch→主线程accept（含worker完成等待） | 32.499 / 42.450 / — / 79.035 | 30.611 / 39.879 / — / 67.460 |
| 主线程accept→emit开始 | 0.010 / 0.017 | 0.031 / 0.051 |
| 主线程emit调用本身 | 0.336 / 0.490 / 0.575 / 1.044 | 0.070 / 0.099 / 0.130 / 0.297 |
| emit返回→React收到并回调Python（含回调往返） | 0.904 / 1.181 / 1.582 / 6.843 | 0.665 / 0.988 / 1.440 / 3.252 |
| React收到→decode开始 | 0.097 / 0.200 | 4.967 / 6.000（主要是HTTP fetch） |
| React **data URL图片解码** | **1.147 / 1.700 / 2.000 / 3.900** | — |
| React **HTTP fetch arrayBuffer** | — | **4.910 / 5.900 / 6.700 / 9.400** |
| React **createImageBitmap PNG解码** | — | **3.201 / 3.700 / 4.100 / 10.800** |
| React decode→state commit | 0.029 / 0.100 | 0.025 / 0.100 |
| React收到→显示回调（fetch/decode/commit/rAF/回调） | **12.339 / 17.031 / 18.850 / 43.990** | **16.553 / 18.928 / 22.048 / 31.176** |
| **请求→React显示回调** | **55.007 / 83.423 / 91.072 / 112.863** | **55.495 / 82.699 / 89.068 / 101.568** |

### 归因判断

1. **PNG编码是最大可优化项**：约17ms均值，占worker render→encoded总时长31.64ms的约54%；render约13.76ms；两者合计已31ms，接近30fps的33.33ms。高尾PNG编码p99≈29ms、render+encode p99≈45ms，是掉帧主要原因之一。
2. **Base64本身几乎免费**：仅0.154ms mean/p950.238ms，不是主要瓶颈；取消它只省不到0.2ms。
3. **WebChannel大字符串传输只占很小增量**：emit调用+React收到路径 data URL合计约1.24ms，binary小元数据约0.74ms；差约0.5ms。没有证据把大WebChannel字符串当主因。React端data URL解码仅1.15ms；binary额外fetch4.91+decode3.20≈8.11ms，比data URL解码慢约7ms。
4. **binary的fps略高但延迟总量near flat**：它缩短了worker/主线程的大payload路径（worker总时长约少1.49ms，dispatch→accept少约1.9ms），但React额外取回+解码抵消。该提速可能也含运行间波动；不能断言二进制一定优于data URL，也不能由一次跑定最终架构。
5. **保持QThread+Scheduler确实解决主线程卡顿**：两种模式GUI心跳p95均≈20.7ms，对比生产基线80ms；但30fps仍未达到，接下来若要继续优化预览更应研究PNG编码/渲染本身的成本或帧交付策略，而不是只换传输格式。

## 像素一致性与顺序/Seek/Pause承诺

- 正常300s两种模式：max in-flight=1、max pending=1；React显示数==主线程接受数；accepted但未显示=0；React正常播放拒绝=0；仅结束settle时旧播放结果被主线程`wrong_epoch`拒绝1次。之前Step2/3的快速Seek A→B→C、pause冻结/旧epoch注入React拒绝测试仍保留并回归通过。
- 像素验证按确定采样帧 `[2250,4500,6750,8999]`（总帧的25/50/75%与最后一帧）：
  - data URL：React解码后的RGBA SHA-256 **4/4 == worker原始RGBA**；主线程从data URL base64解码出的PNG SHA-256 **4/4 == worker PNG**。
  - http_binary：React取回的PNG bytes SHA-256 **4/4 == worker PNG**；`createImageBitmap`后绘制canvas读回RGBA SHA-256 **4/4 == worker原始RGBA**。
  - 两模式对应采样帧的RGBA hash一致，例如frame2250 `45786bc8…c60c2e`、frame8999 `adbe1ae1…4a0b537`。
- 诊断hash仅在4个采样帧开启；正常所有帧走同一token gate/显示计时，没有每帧SHA-256带来的持续开销。
- 关闭生命周期：两模式`host_closed=true`、worker `session_closed=true`、`same_thread_as_create=true`、`worker_thread_finished=true`、`thread_running=false`、scheduler closed、in_flight/pending空。close_ms data≈90.082ms、binary≈107.506ms。

## CPU / RSS（宿主Python进程，不含QtWebEngine renderer/GPU子进程）

| 模式 | CPU time / wall | 单核百分比 | RSS启动 | RSS峰值Working Set |
|---|---:|---:|---:|---:|
| data_url | 452.344s / 300.108s | 150.7% | 262.66MB | 548.26MB |
| http_binary | 463.359s / 300.094s | **154.4%** | 404.52MB | **585.68MB** |

- binary本轮CPU约多11s（+3.7个百分点），峰值约多37MB；但两窗口在同一Python进程顺序运行，binary启动RSS已404.5MB（分配器保留上一窗口内存），峰值不能干净归因为binary额外开销。只能确认两种都在高CPU/高内存量级，binary没有显示资源更省。
- 仍没有生产Phase1.8.1同口径CPU/RSS基线；这些数字不能与旧基线直接算增量。CPU/RSS都不含Chromium renderer/GPU子进程。

## 结论与建议

- **已验证**：真实窗口/真实时钟/真实WebChannel/React下，data URL与local HTTP binary PNG都能像素一致地完成5分钟；帧序/过期token/暂停settle/关闭清理可靠。
- **性能结论**：QThread+Scheduler显著改善GUI心跳；当前主要成本是MLT render ~13ms + PNG encode ~17ms。Base64/大WebChannel不是主瓶颈；HTTP binary在这轮把显示fps从28.13升到29.06，但请求→React显示延迟基本不变且React取回/解码更重、资源不低。仍低于30fps，不能据此决定合入。
- **不建议现在并入正式TimelineHost。** 下一步若要继续：优化PNG编码/渲染路径或更高效帧编码（例如换编码器/质量/raw/GPU编码需单独experiment），并在相同5分钟条件下多次重复、同口径基线CPU/RSS、包括音频负载后再对比。本轮未优化PNG/base64算法，也未改1.8.3。
- 为捕获一次测试环境偶发monitor worker退出，本轮在正式Host增加仅诊断用的只读stderr记录（写入临时错误消息），不改变播放/音频逻辑；非实验功能合入。
