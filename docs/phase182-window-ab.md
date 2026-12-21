# Phase 1.8.2 · Step 3 — 独立真实窗口 Worker Preview A/B 实验

状态：**独立实验窗口已跑完 300 秒真实 1080p30-profile 对比。主线程 GUI 心跳显著改善；预览更新率只小幅提高且仍未到30/29目标。实验未合入正式播放链路。**

![Phase 1.8.2 Step 3 experiment window: real WebChannel worker preview frame8999, React accepted/rejected counts, 640x360 PNG data URL](evidence/phase182_experiment_window.png)

- 原始数据：[phase182_window_ab.json](evidence/phase182_window_ab.json)；运行脚本：[experiment_phase182_window_ab.py](../scripts/experiment_phase182_window_ab.py)；实验宿主/窗口：[preview_window.py](../src/mediastudio/experiments/preview_window.py)；实验 React：[ExperimentPreview.tsx](../frontend/src/experiment/ExperimentPreview.tsx)；测试：[test_preview_experiment_window.py](../tests/test_preview_experiment_window.py)。
- **生产播放链路未改**：没有修改 `TimelineHost`、`TimelineWindow` 正式播放、正式 `App.tsx`/`bridge.ts`、正式 React bundle、MLT compiler 或音频；新增实验 HTML/Vite入口只构建到 `experiments/phase182_preview_window/dist`。PNG/base64/WebChannel `data_url` 格式完全保持，用于隔离“渲染解耦”的贡献。

## 实验链路

独立 `PreviewExperimentWindow` → `PreviewExperimentHost`（自己实现的真实 Qt 时钟 + `QTimer` 5ms）→ `PreviewSchedulerSpike` → `PreviewWorkerSpike`（专属 QThread，MLT compile/render/PNG/base64）→ 真实 `QWebChannel` 字符串信号 → 独立 React 实验页。

- React 收到帧后校验 generation/sequence/revision/epoch/frame 单调；`img.decode/onload` 后再次校验，更新 `<img>` 后用 `requestAnimationFrame` 回执 `reportReactDisplayed(ticket)`。
- 帧只有经主线程 token gate 后才 emit 到 WebChannel；React 是第二道防线。定向真实注入（绕过主线程 scheduler）旧 epoch/wrong revision 帧，已被 React 拒绝，屏幕保持原帧。
- 保持真实 640×360 PNG data URL、真实 WebChannel、真实 Chromium 解码；没有改二进制传输、没有做 1.8.3 音频渐进。

## 300 秒 A/B 结果

对象与 Phase1.8.1 相同：1920×1080@30 profile，V1+A1 每轨38个Clip/9000帧，preview_width=640，实际预览640×360。基线是 [Phase1.8.1 原始数据](evidence/phase181_benchmark.json)（同机保存的运行，包含已有暖 PCM/ffplay 播放路径），实验是本次独立真实窗口新跑300.106s。**不是同时并发双跑，也不是重复多次统计。**

| 指标 | Phase1.8.1 正式主线程基线 | Step3 Worker实验 | 结论 |
|---|---:|---:|---|
| 有效预览更新率 | 27.572 fps（8272信号/8999） | **28.029 fps**（8409帧到React显示/8999） | +0.457fps（约+1.66%）；**仍未到30或建议29** |
| GUI 20ms 心跳 p95 | 80.009ms | **20.722ms** | 接近20ms定时精度，明显改善 |
| GUI 20ms 心跳 max | 125.982ms | **23.413ms** | 最大尾延迟约降到1/5.4 |
| 播放实际墙钟跨度（视频请求开始→结束） | 300.111s | 300.106s | 都约300s；实验仍比理想晚约139.75ms |
| 显示帧落后时钟 | — | mean0.98 / p952 / max3帧 | 每秒30帧约33ms/帧；多数落后≤2帧 |
| 主线程接受但React未显示的帧 | — | **0** | 正常播放无接受后倒灌/丢失；React拒绝0 |

### 预览延迟分解（8409个实际 React 显示回执，ms）

| 阶段 | mean | p95 | p99 | max |
|---|---:|---:|---:|---:|
| 请求等 worker 空槽→实际 dispatch | 9.060 | 30.701 | 34.725 | 36.437 |
| dispatch→主线程收到并接受结果（含 worker 渲染/编码） | 32.582 | 42.710 | 47.182 | 71.702 |
| Worker render（仅 MLT） | 13.954 | 15.605 | 19.224 | 57.018 |
| Worker encode（PNG+base64） | 17.776 | 27.322 | 30.191 | 36.393 |
| 主线程接受到 emit（实验调度/序列化） | 0.007 | 0.008 | 0.022 | 0.097 |
| emit→React收到并回调Python（往返包含回调） | 1.241 | 1.605 | 1.940 | 4.297 |
| React收到→显示回调（解码/React提交/rAF） | 6.581 | 17.190 | 18.529 | 27.447 |
| **请求→React显示回调总计** | **49.472** | **79.644** | **89.183** | **109.566** |
| 请求→主线程接受 | 41.642 | 69.024 | 74.590 | 88.380 |

解读：

- 主线程不再同步 render/encode，20ms心跳保持稳定，说明解耦对交互底座确实有效。
- 但有效更新率只升到28.03，离30仍有差距。Worker render+encode均值约31.73ms，已接近/超过30fps的33.33ms预算，高尾更慢；调度器 latest-wins 合理覆盖了 **590** 个 pending 更新（9000请求，实际 dispatch8410，结果接受8409）。主线程拒绝1次 `wrong_epoch`（自然结束时新暂停epoch的旧结果），React正常播放拒绝0。
- 请求到React显示回调 p95≈79.6ms、max109.6ms，说明虽然GUI顺滑，用户看到的画面仍有异步预览延迟；这是后续优化/取舍的重要指标。
- `request_to_dispatch`均值9.06ms是等待唯一 worker 槽的平均排队；p9530.7是覆盖滞后帧后重新派发。PNG/base64编码仍占 worker 时间的大部分；本轮按评审要求**没有顺手优化传输或编码**。

### CPU / RSS（仅实验，无基线数值可直接对比）

- 实验宿主 Python 进程（主线程 + worker线程）CPU time delta **443.984s** / wall300.106s = **147.9%单核利用率**（`time.process_time`跨线程）。
- RSS startup≈261.65MB，峰值 Working Set **560.9MB**，采样最大约559.18MB。
- **基线 Phase1.8.1 没采集 CPU/RSS**，因此不能声称“额外开销增加了多少”；只能确认 Worker 方案自身有显著 CPU 和峰值内存成本。注意该数值**不含** QtWebEngine renderer/GPU 子进程和 ffplay，基线也非同口径采集；需下一轮在相同采样下比较。
- 实验窗口没有接入音频监听/PCM准备，而基线已有暖音频路径；因此 A/B 不是完全对称的音频负载。主线程心跳差异主要归因于移走同步预览渲染/编码，但应包括音频负载差异的保留说明。

## 真实 WebChannel/React token gate 与关闭生命周期

- 单独真实窗口测试（320px/短项目）：worker帧经真实WebChannel到实验React；React正确显示frame75；播放后pause settle显示冻结帧；DOM计数与Host回执一致。
- **定向旧帧注入**：绕过主线程scheduler直接经`experimentFrameChanged`发送旧epoch帧、wrong revision帧；React分别报`wrong_epoch`、`wrong_revision`，acceptedCount与DOM displayedFrame保持原值。证明UI第二道过滤实际有效。
- 300s实验关闭：`host_closed=true`，worker `session_closed=true`、`same_thread_as_create=true`、`worker_thread_finished=true`、`worker_thread_running=false`、scheduler.closed=true，最终in_flight/pending false，close_ms≈80.031。
- 真实窗口测试新增1项；最终全量 **Python 112 passed in 58.99s**，Vitest24。测试环境在conftest设置`QTWEBENGINE_CHROMIUM_FLAGS=--no-sandbox`（仅测试自动化桌面所需，和timeline_app原有默认一致）。

## 结论 / 是否合入

**有明确价值，但不应原样合入正式链路。**

- 已证明：QThread worker + 有界 latest-wins + token双 gate 能在真实Qt时钟/真实WebChannel/React下稳定运行5分钟；GUI心跳大幅改善（p9580→20.7ms，max126→23.4ms）；无React过期帧、无worker/session残留。
- 未证明：达到30fps（28.03仍不够）、达到≤29目标、预览延迟足够低（p9580ms）、CPU/RSS不增。单独解耦解决了主线程卡顿，但未解决 worker render/PNG/base64 吞吐及显示延迟。
- 下一步 Step4/决策前应先补齐：同口径CPU/RSS基线、在相同音频负载下复测、多次运行/方差；或按数据评估降低worker每帧编码/传输成本，但那是下一轮且需你认可。**本轮没有改PNG/Base64/二进制传输，也没有动1.8.3或正式播放。**
