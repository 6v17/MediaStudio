# Phase 1.8.3-B/C — fast PNG 正式接入与 production 窗口 5 分钟验收

状态：**B完成：formal引擎默认接fast zlib PNG，Qt PNG为显式回退，像素/事务/播放/真窗口回归通过。C完成一次完整300s production TimelineWindow+production React+真实QWebChannel验收：9项预定性能/正确性门槛全部通过，React rAF显示29.964fps，GUI心跳p95 20.809ms/max23.516ms。Worker/Session关闭干净；宿主RSS峰值686MB、关闭后仍494MB（起点371MB），因此不能宣称已经证明“零native内存保留/绝无泄漏”，资源上界仍需负责人判断或后续重复cycle观察。**

## B：正式编码适配器

- 新增正式 [encoder.py](../src/mediastudio/preview/encoder.py)：`qt`与`fast_zlib`两适配器，共同输入detached RGBA bytes，输出标准PNG bytes；纯函数，只由PreviewWorker线程调用。
- `fast_zlib`：RGBA8、每行filter-none、zlib level1、标准IHDR/IDAT/IEND+CRC；无辅助元数据。是已在Step5验证的快速/大文件取舍，不属于raw RGBA路线。
- `PreviewFrame`增加`encoder`元数据并随信封发WebChannel；Host/Coordinator快照暴露`preview_encoder`。
- 配置：
  - `TimelineHost(..., preview_pipeline="formal")`未指定时默认`fast_zlib`；`preview_encoder="qt"`显式回退。
  - legacy仍Qt PNG；直接基础PreviewWorker/Coordinator默认仍`qt`供历史独立测试。
  - production `TimelineWindow`默认formal→fast；显式`preview_pipeline="legacy"`回滚。
- 新 [test_preview_encoder.py](../tests/test_preview_encoder.py)：
  - 合成RGBA经Qt/fast PNG解码回RGBA完全一致；坏尺寸/长度/策略报错。
  - 正式Host fast与qt编码实际MLT帧：PNG字节不同但解码RGBA逐字节一致，`rgba_sha256`一致；encoder选择/快照/关闭正确。
- 原Worker12项、Host15项、production真窗口1项在formal默认fast下全部通过；token/延迟/像素一致性未回退。

## C：production窗口5分钟验收

脚本：[verify_phase183_formal_acceptance.py](../scripts/verify_phase183_formal_acceptance.py)

数据：[phase183_formal_acceptance.json](evidence/phase183_formal_acceptance.json)；截图：[phase183_formal_acceptance.png](evidence/phase183_formal_acceptance.png)。

对象：production `TimelineWindow`（默认formal/fast）× production React bundle ×真实QtWebEngine/Qt WebChannel×真实QThread/MLT Worker；`bench_300s.project.json` 1280×720@30、9000帧、2轨/76 clips、preview640×360；既有暖PCM缓存/ffplay ready。不存在任何experiments窗口/代码参与。

### 性能 / 正确性结果

| 指标 | 结果 | 提议门槛 | 判定 |
|---|---:|---:|---|
| React rAF显示回执有效fps | **29.964**（8990 acks） | ≥29.0 | 通过 |
| GUI 20ms心跳 p95 / max | **20.809 / 23.516ms**（15002 ticks） | ≤25 / ≤50 | 通过 |
| 请求→React显示回执 mean / p95 | **32.977 / 45.024ms** | ≤40 / ≤50 | 通过 |
| 显示回执 max | 90.340ms | 仅记录 | — |
| 显示时钟滞后 mean / p95 / max | 0.449 / 1 / **2帧** | p95≤2,max≤4 | 通过 |
| React拒绝帧 | **0** | 0 | 通过 |
| 自然结束 | 最后帧8999，paused，最后帧有React显示回执 | 必须 | 通过 |
| 实际墙钟（起播到最后帧） | 300.032s（理想299.967s，+64.91ms） | 仅记录 | — |
| previewChanged通知 / rAF显示回执 | 8998 / 8990（DOM accepted8999，rejected0） | 仅记录 | rAF合并/被更新帧替代的少量accepted不会各产生一次显示回执；不宣称每帧都有独立回执 |
| 总门槛 | **9/9通过** | — | 性能/功能通过 |

其他：

- 暖PCM音频等待0.029s，窗口ready+首帧显示0.536s；这是暖缓存验收，**不是**解决冷首播约83s PCM等待。
- 请求→显示回执包括Worker render/PNG/base64、主线程调度、WebChannel大data URL、React onload解码/state提交/rAF回调及回主线程ack；不是物理显示器/光电测量。
- Host emit→React显示回执 mean13.060ms / p95 24.719ms。
- 回执间隔 mean33.373ms / p50 33.500 / p95 53.438 / p99 57.661 / max99.085ms：均值接近30Hz，但仍有偶发较高帧间隔，不能宣称零抖动。

### Worker成本（平台实际帧）

| 阶段 | mean | p95 | p99 | max |
|---|---:|---:|---:|---:|
| MLT render | 14.200ms | 16.391 | 19.255 | 66.255 |
| fast PNG encode | **3.835ms** | 5.075 | 5.630 | 9.532 |
| Base64 | 0.251ms | 0.387 | 0.443 | 2.044 |
| Worker render→encoded | **18.863ms** | 21.562 | 24.467 | 70.430 |

fast PNG使worker总量稳定低于33.33ms预算均值；生产React/WebEngine/audio等负载下有效显示29.96fps。

### CPU/RSS与清理（宿主Python进程）

- CPU time delta683.359s / wall300.032s = **227.8% 单核利用率**。包含宿主main+preview worker及相关宿主线程，不含独立renderer/GPU/ffplay进程；生产React/WebEngine负载下比实验窗口更高，不能忽略成本。
- RSS Working Set：start **370.94MB** → sampled peak **686.14MB** → playback end **683.05MB** → after window close **493.71MB**。
- Worker cleanup：`thread_finished=true`、`thread_running=false`、`sessions_created=1`、`sessions_closed=1`、`live_sessions=0`、`max_live_sessions=1`、`same_thread_as_create=true`、`host._session is None`。
- **资源结论必须保留**：Worker线程/Session无残留、close释放约189MB宿主RSS；但关闭后仍比start高约123MB，native/QtWebEngine分配器保留不能仅凭一次数据归为泄漏或安全。没有做多轮连续5分钟或强制native分配器回收，因此“长期无资源泄漏”没有完全证明；性能门槛通过不等于资源验收全过。

### 仪器修正说明

首次完整采集脚本把每帧完整data URL保留在Python列表，产生明显虚高RSS（约1.7GB），该结果不能代表产品。已修正验收脚本：只保留ticket/耗时/元数据，绝不保留data URL；清空并重新运行完整300s，以上RSS686MB/494MB和数据全部来自修正后的最终运行。验收脚本本身不再人为留存数万帧payload。

## 最终测试与范围

- **Python 146 passed in 70.57s；Vitest 25 passed；npm typecheck/build通过。**
- 未改Project JSON、MLT引擎/compiler、音频PCM/ffplay策略；未接raw RGBA。
- 验收是单次300s；之前short12s preflight也全通过。未做多次方差/多轮内存soak。
- 当前结论：**1.8.3-B fast PNG正式接入完成；C性能/正确性提议门槛通过，资源长期释放结论保留，等待负责人决定是否接受当前内存平台或要求更多轮次后结束阶段。**
