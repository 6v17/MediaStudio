# Phase 1.8.3-A · 批次一 — 正式 PreviewWorker / SessionCoordinator

状态：**批次一正式基础模块已实现并通过独立真实QThread/MLT测试。尚未接入 TimelineHost/React/正式窗口；不是Phase1.8.3-A完成。本轮仍只用Qt PNG，未接fast PNG/raw RGBA，未改Project模型、MLT引擎、音频或正式正式播放链路。**

## 交付物

- 正式包 `src/mediastudio/preview/`：
  - [contracts.py](../src/mediastudio/preview/contracts.py)：`TransactionState`、`PreviewTicket`、`PreviewFrame`、`ValidatedCandidate`。
  - [worker.py](../src/mediastudio/preview/worker.py)：`PreviewWorker`；唯一QThread后端独占`MltProjectSession`的compile/render/Qt PNG/Base64/close。
  - [coordinator.py](../src/mediastudio/preview/coordinator.py)：`PreviewSessionCoordinator`；主线程管理operation_id/generation/revision/epoch/job_id、单事务串行、候选验证回调、提交后激活与关闭。
- 测试：[test_preview_worker_foundation.py](../tests/test_preview_worker_foundation.py) **12项通过**（2.50s）；全量 **Python 128 passed in 63.69s，Vitest 24 passed**。
- 真实资源验证：[verify_phase183_worker_resources.py](../scripts/verify_phase183_worker_resources.py) → [phase183_batch1_resources.json](evidence/phase183_batch1_resources.json)。
- **没有import `mediastudio.experiments`**；实验代码继续是历史性能证据，不是正式依赖。正式 `timeline_window.py` / `frontend/src` / `bridge.ts` 尚未改。

## Worker / Session生命周期

- Worker启动：`initialize`在线程内`initialize_mlt`→从纯数据快照compile初始current Session。失败进入粘滞`worker_error`，没有自动重试/重放。无项目/`render_preview=False`表达为`project=None`：ready `has_session=false`、零Session，帧请求得到`no_active_session`。
- `begin_transaction`：Worker线程保留current，编译并创建candidate，再对候选render验证帧；只有验证成功才把candidate保存在Worker等待激活。
- 编译/render失败：只关闭candidate（本线程），current仍live可继续render；不提交任何权威字段。
- 主线程`transactionValidated`：协调器调用同步`commit_handler(ValidatedCandidate)`。回调成功才把revision/generation/sequence切到candidate，并立即发`transactionCommitted`+`transactionFinished(status=committed)`；随后发`activate_candidate`。回调抛异常则发`discard_candidate`，终态`rejected/commit_failed`，权威不变。
- `activate_candidate`：Worker线程把current切换到candidate，然后关闭旧current，发`sessionActivated`（含旧Session close耗时/统计）。主线程收到后才恢复`idle`并允许新generation帧。
- 提交后激活阶段失败/关闭**不回滚已提交的成功事务**：关闭发生在`committed`后的事件序列只有成功终态，不会补发cancelled。
- `cancel_active`/关闭未提交事务：协调器记录cancelled终态，Worker丢弃candidate；关闭期间current+candidate都在同线程关闭，主线程有界join，不terminate。
- 最多current+candidate两个Session；测试与资源验证确认没有累积。

### 主线程协调器关键契约

- 状态：`idle/pending/validating/committed/rejected/cancelled/worker_error/closing`。
- `propose_transaction`只接受一个结构事务；不匹配revision→`stale_revision`；已有事务→`transaction_busy`；已提交但activation未确认→`preview_switching`；Worker不可用→`preview_worker_unavailable`；关闭→`closing`。
- candidate revision = base+1，**只在handler成功时由协调器记一次**；每次验证尝试分配全新generation，失败不复用。
- commit使epoch+1，旧generation/epoch在途帧由协调器丢弃并发`frameDiscarded(reason=stale_generation_or_revision|stale_epoch)`；新generation在activation确认前不接受新帧请求。
- `request_frame`产生唯一job ticket；验证pending/validating期间旧current帧请求仍可发（但同Worker串行），提交后旧generation结果被丢。
- `transactionFinished`每个接受的结构事务恰好一次；`transactionCommitted`只用于成功；关闭/Worker错误后的迟到Worker信号被lifecycle门忽略。
- `render_preview=False/无Session`目前作为基础Worker能力受测，Batch2仍需把该状态正式映射到Host的preview loading/unavailable/空序列语义。

## 真实QThread/MLT独立测试覆盖（12项）

1. Worker初始化Session/帧 request/render/Qt PNG/Base64全部在Worker线程；解码RGBA SHA256与Worker原始RGBA一致。
2. 候选验证成功后handler恰好一次；revision/generation更新；新帧像素哈希变化；提交到激活的窗口拒绝新帧(`preview_switching`)。
3. 激活关闭旧Session；activation事件显示`old_session_closed=true`、`live_sessions=1`、`max_live_sessions=2`、`sessions_created=2`、`sessions_closed=1`；随后idle可请求新帧。
4. 候选编译失败不创建新Session，旧current继续render；Revision/generation/历史回调不变。
5. 真实candidate Session建立后验证render失败：只关闭candidate；统计created2/closed1/live1/max2；恢复后旧current仍可render。
6. Host提交回调抛异常：candidate丢弃，`rejected/commit_failed`；旧context继续有效。
7. pending取消：不调用handler，candidate关闭，旧current继续render。
8. pending关闭：未提交事务终态cancelled；Worker完成current+candidate关闭、线程finished、无迟到修改。
9. **提交后关闭**：已提交成功保持，绝不发cancelled/回滚。
10. stale epoch请求以及提交期间迟到的旧generation结果被丢弃，不作为当前帧；新generation帧正常接收。
11. 初始化失败进入粘滞worker_error，不自动重试；Worker错误时不接受事务/帧请求，close仍能清理线程。
12. 快速连续5个成功事务：每次峰值/存活Session计数正确，最终created=closed=6、live=0、max_live=2、无残留。
13. 无Session Worker模型`render_preview=False`，无创建Session，帧返回`no_active_session`，关闭正常。

## 真实资源观测

脚本运行正式Coordinator+真实MLT，在Windows宿主Python进程用`K32GetProcessMemoryInfo`采样Working Set（包含Python/Qt等线程和库；不含其他OS进程）。**RSS不能证明Session对象释放，所以同时保存Worker线程的精确创建/关闭/告警计数。**

| 时点 | Working Set MB |
|---|---:|
| Worker/current初始Session就绪后基线 | 61.54 |
| 第1次验证成功、两Session在commit handler内（旧尚未关闭） | 90.17 |
| 第2次同阶段 | 121.42 |
| 第3次 | 123.04 |
| 第4次 | 123.07 |
| 第5次 | **124.71** |
| 5次成功后空闲（已激活并关闭旧） | 99.84 |
| render验证失败、candidate已关闭后空闲 | 101.02 |
| host提交回调失败、candidate已discard后空闲 | 100.55 |

Worker最终统计：

- `sessions_created=8`, `sessions_closed=8`, `live_sessions=0`, `max_live_sessions=2`
- `activations=5`, `rollbacks=1`（显式discard的回调失败）, `candidates_validated=6`, `candidates_rejected=1`（验证render失败）
- `close_errors=0`, `thread_violations=0`, `all_created_sessions_closed=true`
- `thread_finished=true`, `same_thread_as_create=true`

解释与限制：

- 确认两Session共存是实际成本：本次样例从61.5MB基线升到约124.7MB观测峰值。包含首个Session分配/缓存逐步建立，不能把全部63MB差值归结为“固定两个Session本身”；这是宿主流真实观测值。
- Session释放后Working Set约100MB，没有回落到61.5MB；这是native分配器/缓存保留。**不能用RSS未回落就断定Session泄漏**，也不能仅凭Python测试宣称无泄漏。已用created/closed/live=8/8/0、同线程close、zero close errors交叉证明对象释放；真实OS内存保留成本仍需在后续正式窗口长播验收继续观察平台/上界。
- Working Set采样周期约10ms，瞬时native峰值可能高于采样；不是独立进程隔离测量，也不是正式窗口/WebEngine/React验收数据。

## 范围限制 / 下一步（批次二）

- **未做**：TimelineHost事务迁移、所有`_commit_transaction`/`_adopt_document`接线、frontend异步回执/token、playback时钟接线、正式窗口验收、fast PNG/B阶段、音频PCM/ffplay改动。
- Batch1只提供可测试的正式基础模块。Batch2应把Host授权状态/历史/持久化回调交给这个协调器，并证明所有正式入口无主线程MLT render；Batch3才接正式React与播放时钟。
- 测试回归中观察到既有`test_audio_monitor.py`的Windows状态临时文件rename偶发`PermissionError`（本轮stderr诊断捕获）；该行为非预览模块引起，随后全量重跑128通过。未在本批次修改音频策略/PCM/ffplay；需作为独立稳定性问题跟踪，不能宣称音频已验证无flakiness。
