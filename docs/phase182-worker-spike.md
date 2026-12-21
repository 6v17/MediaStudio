# Phase 1.8.2 · Step 1 — 独立 MLT QThread Worker Spike

状态：**独立实验通过（10/10次重复生命周期）；未接入正式播放链路，尚不能据此声称 GUI 更流畅或线程方案性能更好。** Python **106 passed in 56.92s**，Vitest **24 passed**。

- 代码：[preview_worker_spike.py](../src/mediastudio/experiments/preview_worker_spike.py)（`mediastudio.experiments`，**未被 TimelineHost / TimelineWindow / timeline_app 导入**）；证据脚本：[experiment_phase182_worker_spike.py](../scripts/experiment_phase182_worker_spike.py)；原始报告：[phase182_worker_spike.json](evidence/phase182_worker_spike.json)；测试：[test_preview_worker_spike.py](../tests/test_preview_worker_spike.py)。
- 本轮只做用户/评审要求的 **Step 1：MLT Worker 线程 Spike**。不改 `TimelineHost`、`_render_payload`、播放时钟、WebChannel、React、项目模型或编辑事务；不含调度器、Seek压力、A/B性能、GIL/GUI心跳、音频渐进准备。

## Worker 结构

- `PreviewWorkerSpike`（主线程句柄）持有 `QThread`；内部 `_Worker(QObject)` `moveToThread` 后：
  1. `QThread.started → worker.initialize`：**在 worker 线程** `initialize_mlt`、从纯 JSON Project 快照 `Project.from_dict`、`MltProjectCompiler.compile` 创建该线程独占的 `MltProjectSession`；
  2. 主线程只 `request_frame(int)`，通过 queued signal 调 worker `render`：**在 worker 线程** `session.render → RGBA SHA-256 → QImage PNG → base64`；返回的是元数据 JSON/哈希，不是 MLT句柄；
  3. `shutdown()`：主线程 queued signal `_shutdownRequested → worker.shutdown`，worker 在**创建它的同一线程** `session.close()`，记录线程ID，再 `QThread.currentThread().quit()`；主线程 `thread.wait(timeout=8s)`，实验超时直接报错且**不调用 terminate**。
- 仅传递 `project.to_dict()` JSON 字符串、base_dir、sequence_id、preview_width；主线程不触碰实验 session。
- 实验每次只请求一帧、等待结果后再下一帧。它还没有 `in_flight/pending_latest`、epoch/token过期规则或真实时钟，**这些仍属于下一步独立调度器验证**。

## 真实验收结果

环境：Windows / Python3.11.9 / PySide6 6.12.1 / MLT7.42.0；真实 canonical sample `phase12_demo`，240帧，preview_width=640（640×360）。

| 检查 | 实测 |
|---|---|
| fresh-process MLT Factory 尚未初始化（`runtime._REPOSITORY is None`） | True；首次 `initialize_mlt` 确实在 worker 线程发生 |
| 主线程 native ID / worker owner native ID | 23896 / **21568**（不同） |
| worker 信号 handler 所在线程 | ready/rendered所有回调均在主线程（23896） |
| worker initialization / compile | 43.500ms / 34.379ms |
| 渲染结果线程归属 | frame0/75/239 的 `worker_thread_id` 全部 == owner21568 != main |
| 与主线程基线的 RGBA SHA-256 对比（0/75/239） | **3/3 完全一致** |
| PNG 编码 | 36191 / 1777 / 26678 bytes；base64 48256 / 2372 / 35572 chars |
| 单帧观测 render_ms | 44.487 / 24.746 / 96.144ms |
| 单帧观测 encode_ms（PNG+base64） | 20.372 / 8.207 / 11.944ms |
| 首次 worker shutdown | session_closed=true，close_thread_id==owner21568，same_thread_as_create=true，close_ms=28.766，thread_finished=true，thread_running_after_wait=false |

像素 parity 方法：worker 与 session **完全关闭后**，主线程才用同一 Project/base_dir/sequence/preview_width 编译基线 session，渲染同3帧比较 RGBA SHA-256。PNG 字节大小随帧内容变化很大（纯色帧1.7KB vs 渐变/复杂帧26–36KB），这三个单帧耗时只是 spike 观测，**不是基准/性能结论**。

### 重复生命周期

连续10次：新建独立 worker/QThread → ready → 渲染一个不同帧 → shutdown/wait。全部：

- owner thread ID != main；
- `session_closed=true`；
- `same_thread_as_create=true`；
- `thread_finished=true`、`thread_running_after_wait=false`；
- close_ms：min15.85 / mean**18.134** / max21.199ms（单次观测，不含调度/基准结论）。

回归测试另做8次循环；全量 Python 106 passed（新增1测试文件2项）。

## 重要边界与仍未回答的问题

1. **QThread 只是候选，不是已证明的性能优化。** 本轮没有运行正式播放，也没有测 GUI 心跳/GIL竞争、主线程负载、FPS、预览显示延迟、CPU/RSS、WebChannel/React耗时，不能宣称比主线程快。
2. `initialize_mlt` 的 runtime `_REPOSITORY` 是进程级缓存。本次 fresh process 首次初始化确实在 worker，之后同进程复用；spike **不证明多个 factory 并发初始化安全**，也不证明多个 MLT session 同进程并发运行的性能/安全；正式合入前需进一步约束单预览 worker 与其它导出/监听子进程边界。
3. 实验没有线程调度队列、过期结果、快速 Seek/暂停 settle，也不涉及编辑事务并发；下一阶段独立调度器验证需按评审修正定义：暂停后 epoch++、冻结 playhead、只有一个 settle 请求；快速 A→B→C 必须最终 C 落地。
4. 没有做 Step 2/3/4（调度器、真实窗口A/B、瓶颈归因、是否合入）；也没有修改音频/ffprobe/导出/monitor worker。
5. 下一步应先提交这份 spike 证据评审；只有确认线程归属/lifecycle可靠，才做独立调度器验证。QThread方案若后续在GIL/GUI心跳上不达标，应评估独立进程，不为保住方案降低验收标准。
