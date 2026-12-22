# Phase 1.8.4-7C-3 / Stage S.4.5 — Evidence Type Boundary & Transactional Finalization

## 0. 状态与范围

**S.4.5完成：S.4.4复审的类型边界、finish异常半终态、公开ring写入面已修正；在正确性回归通过后实施了不丢证据的hot-path优化并完成7-trial重测。**

- 仅修改独立验证模块、对应S.4测试、报告及必要证据；**没有修改benchmark脚本、README、生产/PCM/MLT/Builder/Compiler/Worker/Reader/UI/Feeder/线程优先级/cap/prebuffer/P0**。
- 未启用生产门禁、未跑300秒、未进Stage C；Stage S历史失败保持。
- 全部定向：**47 passed in0.28s**；全量：**347 passed in108.49s**，本次无原生异常。
- 当前仍是可信内部验证组件，不是密码学授权或生产常驻探针。

文件/证据：

- [underrun_v2.py](../scripts/underrun_v2.py)、[S.4测试](../tests/test_phase1847c3_s4_underrun_v2.py)
- [修复复验 JSON](evidence/phase1847c3_s45_fix_verification.json)：SHA-256 `9eb1e73ec0137b0bc52d8f33c3b5329ed4184a70920fcf43c8cd17ace0c34eb9`
- [47项确定性验收 JSON](evidence/phase1847c3_s4_deterministic_acceptance.json)：SHA-256 `0789b14af7ee7376f843ef3700786ec0f04ebb3027c872a3d5608f2c53ef2d75`
- [最终7-trial开销 JSON](evidence/phase1847c3_s4_telemetry_overhead.json)：SHA-256 `d8db45354455b6b24f07b568861fd1a9b6e866ffe271a3308bd405a15525f6b2`

## 1. P0：递归证据类型allowlist

`EvidenceBoundaryError(ValueError)`带`reason/path`。`_freeze`只接受明确递归白名单：

- None、严格bool/int、有限float、str、bytes、Enum（冻结为其允许的value）
- str-key Mapping（复制键为plain str；非str键拒绝）
- list/tuple → tuple；set/frozenset → frozenset
- bytearray → **显式复制为bytes**
- memoryview、array.array、任意自定义对象/键类型 → `EVIDENCE_TYPE_UNSUPPORTED`等拒绝，不再原样引用进入结果

限制与完整性：

- seen-id环检测：循环Mapping、循环List（直接或嵌套Mapping内）→`EVIDENCE_CYCLE`
- 默认`max_depth=32`、`max_nodes=50000`，可显式传给`_freeze`/verifier；超限→`EVIDENCE_DEPTH_LIMIT`/`EVIDENCE_NODE_LIMIT`
- 非有限float（NaN/±inf）拒绝
- ring append、Finding.details、legacy、authorization全部经此边界；不支持的输入不会通过引用进入VerificationResult

### to_dict JSON-safe独立副本

- `_thaw`只输出普通dict/list/标量/枚举值；bytes用显式标签：
  `{"$evidence_type":"bytes","base64":"..."}`。
- bytearray在legacy冻结时已复制成bytes；修改原bytearray不影响结果。
- `to_dict()`输出独立plain数据；修改其嵌套内容不回写ring/legacy/finding。
- 不支持对象已在finish边界拒绝，不会在to_dict阶段意外吐出同一可变引用或JSON TypeError。

新测试覆盖支持类型、bytearray复制、Enum值、bytes编码/JSON round-trip、修改独立副本、memoryview/array/custom/object拒绝、非法键、NaN/±inf、循环Mapping/List、超深、超大节点。

## 2. P0：finish事务性

`finish`重构成：

1. 若已有`_final_result`，直接返回缓存。
2. `_finishing`防重入；输入类型检查。
3. 在任何终态提交前：
   - `_freeze(legacy)`与authorization验证/冻结
   - 在**局部副本**上追加pending supply/inflight/core/legacy findings
   - 计算status
   - 构造完整不可变`VerificationResult`
4. 全部成功后才提交局部findings/advisories/errors/legacy、清除open supply、seal ring、保存`_final_result`并置`_finished=True`。
5. `finally`复位`_finishing`；任何验证/冻结/构造异常都在提交前，状态保持原样、可安全重试。

选择语义：**无效/不可冻结legacy抛明确`EvidenceBoundaryError`（或类型错误），不缓存半终态；状态不变，允许安全重试。**未采用缓存INSTRUMENTATION_INVALID的替代路径。

验证：

- 循环Mapping、循环List嵌套、超深、超大节点、不支持对象：finish抛对应boundary错误；`_finished=False`、`_final_result=None`、`_legacy=None`、`_ring.sealed=False`，findings/errors/advisories/ring长度均不变。
- monkeypatch注入冻结过程RuntimeError：同样无半终态，`_finishing`复位。
- 同一verifier之后以合法参数finish成功PASS并缓存；重复/不同参数finish返回同一对象，不改变首次结论。
- 支持legacy正常PASS、to_dict独立性如上。

## 3. P1：ring终态边界

- verifier不再暴露公开`ring`字段；内部改用`_ring`。
- 对外只提供`ring_snapshot()`，返回tuple；元素递归不可变，不能修改内部ring。
- 成功finish提交时`_ring.seal()`。sealed后append抛`RuntimeError("event ring sealed")`，不影响capacity/dropped/overflow。
- 原容量/溢出/dropped/fail-closed语义保留：capacity1时start事件后再observe仍overflow/dropped≥1/INSTRUMENTATION_INVALID；sealed后不能再注入。
- `VerificationResult.ring_events`仍为不可变tuple、`ring_capacity/ring_dropped`保持；重复finish返回同缓存对象。
- 测试同时覆盖独立FixedEventRing seal、无公开`verifier.ring`属性、只读snapshot、finish后私有ring append拒绝、既有overflow路径。

## 4. 回归与语义保持

- 原S.4.3的38项全部保持。
- 新增9项S.4.5测试（含参数化实例）：边界允许/拒绝、to_dict bytes、循环/深度/节点、finish事务异常、ring私有/seal/overflow。
- 当前定向**47 passed in0.28s**；全量**347 passed in108.49s**。
- 分类分支没有放宽：T01–T20原分类/起止/缺口/X-Y-B/终态断言保持；授权scope/真实RLock/生产者并发/Reader契约保持。
- 旧S.4.4及S.4.2审计证据不改；Stage S原失败保持。

## 5. P2：在正确性通过后实施的优化

正确性47项通过后，仅做语义等价优化：

1. **去掉每probe两次`dataclasses.asdict(Counters)`**：改为显式4字段plain dict；避免dataclasses深复制/字段遍历。
2. **`_freeze`快路径**：常见具体type/标准Mapping快速分派；常见primitive子值内联校验，不递归调用/不构造路径字符串；path仅复杂路径需要时构造。仍执行所有类型/键/float/bytes/环/深度/节点限制，没有跳过语义校验。
3. 保留每probe完整demand事件、seq/before-after/overall归属/所有字段；没有减少事件、缩短记录、提前停止有效观测、跳过规则或放弃深只读。未采用“把成本挪到未计时finish”的取巧。

### 7-trial最终对照

与S.4.4相同内存计数/fake clock脚本，未修改脚本；50,000 probes/trial×7，D=4，真实高精度钟只做批次外时。

|变体|wall ns/probe median（min–max）|thread CPU ns/probe median|
|---|---:|---:|
|memory_only RLock|**550.648（542.146–612.092）**|625|
|observer disabled no-op|**636.218（626.626–644.940）**|625|
|enabled最终|**27,521.546（27,150.980–29,154.332）**|27,500|

- 对照S.4.4基线enabled median **65,065.97ns**：下降**37,544.424ns/probe，约−57.702%**。
- 最终约**27.52µs/probe**；比memory-only净增约26,970.9ns，wall约49.98×。
- thread CPU enabled median27,500ns/probe（S.4.4约65µs级）。
- 7/7 enabled：consumed200,000bytes、ring_events50,001、ring_dropped0、final PASS。
- 原始7轮值均在overhead JSON，可复现实验命令：

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe scripts\benchmark_stage_s4_overhead.py
.\.venv\Scripts\python.exe -m pytest tests\test_phase1847c3_s4_underrun_v2.py -q
.\scripts\run_tests.cmd -q
```

**仍不是零开销，也不宣称实时常驻可用/生产预算通过。**已回到接近S.4.1的26.4µs量级，但当前还有逐事件MappingProxy/tuple构造等空间；本轮未进一步改成自定义紧凑记录，避免在无独立审查下扩大语义面。任何后续优化必须继续保留47项+边界测试/7-trial验证。

## 6. 剩余边界

- 仍是可信内部组件：公开S3自声明、同进程恶意反射/私有issuer/浅复制witness不在密码学承诺内；S.4.4已说明，本轮未引入复杂安全系统。
- 证据白名单现在明确且fail-closed；未来若需要增加新证据类型，必须显式加入白名单、环/深度/节点处理、to_dict JSON编码与负向测试。
- 未跑300秒/Stage C、未接真实MLT/pipe、未启门禁；需独立复审后决定下一步。

**S.4.5交付完成，等待独立审查；不自行宣布Stage S通过。**
