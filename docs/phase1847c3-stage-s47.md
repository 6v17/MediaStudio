# Phase 1.8.4-7C-3 / Stage S.4.7 — RT-UNDERRUN-v2 失败路径原子性与 Fail-Closed 修复

## 0. 状态与范围

**S.4.7完成S.4.6指出的两个失败路径：满ring冻结失败不再污染计数；损坏Probe字段在任何payload/ring写入前确定INVALID、不逃逸、捕获后也不能PASS。**

- 仅修改允许范围：`scripts/underrun_v2.py`、对应S.4测试、本阶段报告及必要证据。
- 未修改benchmark脚本、README、生产PCM/MLT/Builder/Compiler/Worker/Reader/UI/Feeder/线程优先级/cap/prebuffer/P0。
- 未启用门禁、未跑300秒、未启动Stage C；Stage S历史失败保持。
- 定向：**79 passed in0.56s**（原47项保持＋32项新增实例）。
- 全量：**379 passed in108.38s**，本次无原生异常。
- 仍是可信内部验证组件，不是生产实时性能或密码学授权。

证据：

- [修复复验 JSON](evidence/phase1847c3_s47_fix_verification.json)：SHA-256 `eeca4625b5e5c5f1f6392c1dbb1dceb8d073dc07909648517a51ad29e7647976`
- [79项确定性验收 JSON](evidence/phase1847c3_s4_deterministic_acceptance.json)：SHA-256 `7efad424d26575e23a92bba30647c27aca515c445f3c6d56946a4e9e6fd24fad`
- [最终7-trial开销 JSON](evidence/phase1847c3_s4_telemetry_overhead.json)：SHA-256 `77a9d0b09c1538b5436048efbd01abe701bbbb9ee51e1abd5fb409ba1acd214e`

## 1. A：FixedEventRing.append 原子性

新顺序：

1. sealed检查（sealed行为不变，仍先抛RuntimeError且无副作用）；
2. `_freeze(event)`到局部不可变值；若失败直接抛`EvidenceBoundaryError`，此前不读取/修改容量统计；
3. 仅冻结成功后检查满容量并更新`overflowed/dropped`；
4. 追加冻结后事件。

复验：

|场景|结果|
|---|---|
|满ring capacity1已有合法事件＋非法事件|抛EVIDENCE_TYPE_UNSUPPORTED；存储仍1、dropped仍0、overflow仍False，内容原样|
|非满ring＋非法事件|抛EVIDENCE_TYPE_UNSUPPORTED；len0/dropped0/overflowFalse，内容原样|
|满ring＋合法事件|正常驱逐旧项，len1/dropped1/overflowTrue，新事件留存|
|已满但失败后再次非法|统计/内容不再变化|
|sealed后合法或非法append|均RuntimeError("event ring sealed")，内容/dropped/overflow不变|

新增测试直接覆盖全部场景；与verifier `_record`失败组合见下。

## 2. B：Probe结构先验证，边界错误确定性INVALID

### 2.1 全部字段结构验证器

新增`_probe_structure_error(p)`，在读取嵌套计数做payload、调用`_record`或更新seq/state之前验证全部Probe字段：

- seq严格int；
- 5个时间戳严格int且非负；
- before/after/after_block严格`Counters`，X/Y/B严格int，state为受支持状态字符串；非法Counters/枚举值明确拒绝；
- requested_bytes/returned_bytes/block_returned_bytes类型；
- try_kind与block_kind值域；
- atomic_same_lock/race_possible/consumer_owner_ok/lock_owned_before/lock_owned_after/block_snapshot_race_possible严格bool；
- lock_identity可选int，pipe_available_bytes可选非负int，worker_alive可选bool；
- blocking_start/end_ns可选非负int，block_kind可选合法值；
- 缺字段等AttributeError只作为输入边界处理，不吞未知内部异常。

验证失败：

1. 不构造包含坏值的demand payload，不接触嵌套坏对象；
2. `_invalidate("PROBE_FIELD_INVALID:<field>")`（嵌套counter可报告`before.X`/`after.state`）；
3. ring只追加安全的`invalid_demand_rejected`摘要（字段名/原因/安全seq），不追加坏对象；
4. 不更新`_last_seq`、计数、findings；observe正常返回，不抛AttributeError/EvidenceBoundaryError；
5. finish即使收到`core_outcome="completed", consumed_bytes=19200`，仍因instrumentation error为INSTRUMENTATION_INVALID，不PASS。

参数化新增29种损坏字段实例，覆盖`before=None`、非法Counters、非法timestamp、非法enum、非bool标志、对象字段、负值、after_block损坏等。修复复验另记录6类代表性结果，全部observe_exception=null / final INSTRUMENTATION_INVALID / passedFalse / findings0。

### 2.2 公开unattested Probe

- 未签发Probe仍先记录原有`EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED`，不改变拒绝行为。
- `seq=object()`不再进入ring原始payload；只取严格int seq或None，记录安全拒绝摘要，无异常逃逸。
- 后续合法minted事件不会清除该错误；finish INSTRUMENTATION_INVALID；未更新`_last_seq`。

### 2.3 `_record`序列化边界与内部错误

`_record`只捕获`EvidenceBoundaryError`：

- 将其转为确定instrumentation error `EVIDENCE_EVENT_SERIALIZATION_INVALID:<kind>`并返回False，observe/finish确定INVALID；
- 失败追加在A修复后不改变ring内容、dropped、overflow；
- 未知内部错误如RuntimeError/KeyError/bug不捕获、不伪装成输入INVALID，继续抛给调用方。

新增测试：

- 满capacity1＋有效Probe＋注入`_freeze` EvidenceBoundaryError：observe不逃逸，ring len1/dropped0/overflowFalse不变，errors为序列化INVALID，finish INSTRUMENTATION_INVALID；
- 注入未知RuntimeError：从observe透传，ring/errors状态不变，确认没有吞掉未知内部错误。

### 2.4 已INVALID不可清除

先以损坏字段形成INVALID，再送结构合法minted Probe：errors保留原`PROBE_FIELD_INVALID:*`，失败observe未推进_last_seq；finish仍INSTRUMENTATION_INVALID。错误列表只增/去重，不因后续合法输入清空。

## 3. 原分类保持

- 原47项全部通过，包括T01–T20、原RLock/真实Reader契约、授权scope、S4.3/S4.5负向。
- 正常可信adapter字段全部满足结构验证；结构通过后原时间/字节/ownership/sequence/缺口/分类分支不变。
- 结构验证不改变语义类：非法时间仍明确INVALID；结构合法但语义异常继续走原reason/finding。
- 全量379 passed无原生异常，未改生产路径。

## 4. 7-trial遥测开销复测

脚本未修改，50,000 probes/trial×7，与S4.4/S4.5同方法：

| ns/probe | S.4.5官方 | S.4.6复现 | **S.4.7当前** |
|---|---:|---:|---:|
| memory_only中位|550.648|547.472|**549.972**|
| disabled中位|636.218|646.774|**659.288**|
| enabled中位|27,521.546|28,136.202|**30,805.480**|
| enabled范围|27,150.980–29,154.332|27,411.296–30,024.386|**30,474.716–31,313.648**|
| enabled CPU中位|27,500|28,125|**30,625**|

- 当前约**30.81µs/probe**，比memory-only高约**56.01×**。
- 相对S.4.5官方增**3,283.934ns（约+11.9%）**；相对S.4.6复现增2,669.278ns（约+9.5%）。成本来自正常路径上也必须运行的完整Probe字段结构验证/严格bool/enum/Counters检查；这是fail-closed修复的必要成本，本轮未再优化或隐藏。
- 仍比S.4.4 65,065.97ns基线低约**52.66%**。
- **7/7 PASS**：consumed200,000、ring_events50,001、ring_dropped0。
- 只是内存/fake clock确定性遥测开销，不代表真实worker/pipe、实时常驻或生产预算。

## 5. 验收与待审查

- [x] 原47项保持；新增32项失败路径实例通过。
- [x] 捕获observe边界异常后继续finish不能得到PASS；实际上输入边界异常已不逃逸，直接确定INVALID。
- [x] 满/非满ring失败append无内容/统计污染；合法满append仍overflow/drop；sealed保持。
- [x] 已INVALID不被后续合法事件清除；未知内部错误不吞。
- [x] 7-trial原始证据和最终哈希保留；全量379 passed。
- [x] 只改允许范围：验证模块、对应S4测试、本阶段报告/证据/验收摘要；未改生产或benchmark脚本。

**S.4.7完成，等待独立复审；不自行宣布Stage S通过。未进入300秒或Stage C。**
