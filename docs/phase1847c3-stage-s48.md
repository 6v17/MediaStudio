# Phase 1.8.4-7C-3 / Stage S.4.8 — DemandProbe证明字段缺失边界

## 0. 状态与范围

**S.4.8完成：attestation读取不再因`_mint`缺失抛AttributeError；缺失/错误/替换witness统一确定INVALID；unattested拒绝摘要不读取任何Probe实例字段。**

- 仅修改验证模块、对应S.4测试、本阶段报告及必要证据；未改生产PCM/MLT/Worker/Reader/Feeder/UI/P0、benchmark脚本或README。
- 未跑300秒、未启动Stage C、未启用门禁；Stage S历史失败保持。
- 定向：**89 passed in0.67s**（原79项保持，新增10项实例）。
- 全量：**389 passed in108.38s**，本次无原生异常。
- 仍是可信内部验证组件，不是密码学授权或实时常驻探针。

证据：

- [修复复验 JSON](evidence/phase1847c3_s48_fix_verification.json)：SHA-256 `3617ad042e39b3d4c51a92169bc08bb2596c1f48a5c17b6f0ad50af6b43bee89`
- [89项确定性验收 JSON](evidence/phase1847c3_s4_deterministic_acceptance.json)：SHA-256 `9fd13af38cb98917bcb2f9ed429e0f126993cb6ea3dbf7020b02081af89e0c52`
- [最终7-trial开销 JSON](evidence/phase1847c3_s4_telemetry_overhead.json)：SHA-256 `52e95777c0e28db889ed1a05fef13f2c03cc94a4c755c605e1d86ef49fabbd8e`

## 1. attestation访问边界修复

`DemandProbe.attested`从直接`self._mint`改为：

```python
return getattr(self, "_mint", None) is _EVIDENCE_MINT
```

- 实例缺失`_mint`（如`object.__delattr__`）→安全False，不抛AttributeError。
- `_mint=None`、错误对象、字符串、True等只要不是模块sentinel身份→False。
- 没有宽泛`try/except`包裹`attested`或observe；若属性本身出现未知内部RuntimeError，继续透传，不被吞成输入INVALID。
- 普通公开构造、`dataclasses.replace`产生的对象仍无witness→False。
- 正常可信adapter的`_issue_demand_probe`仍设置同一sentinel→`attested=True`，签发/分类不变。

## 2. 安全拒绝摘要不读取Probe字段

观察失败进入unattested分支后，不再读取`p.seq`或任何实例字段，也不再制作含原值的seq摘要。只记录模块自有固定内容：

```python
{
  "kind": "unattested_demand_rejected",
  "reason": "missing, invalid, or replaced module-private adapter mint"
}
```

- ring摘要只有这两个字符串字段；不包含Probe引用、seq、Counters或其他不可信值。
- `object.__new__(DemandProbe)`这种完全未初始化的异常Probe也无需读取任何业务字段即可安全拒绝。
- 原有公开未签发Probe和replace拒绝行为保持，错误仍为：
  `EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED`。
- 为符合更严格的“不读取不可信字段”，原S.4.7一条断言从“摘要seq为None”更新为“摘要不含seq字段”；拒绝错误/不可PASS语义不变。

## 3. 确定INVALID且后续不能清除

对以下10项新增实例逐项复验：

- 正常公开构造Probe
- `dataclasses.replace(valid_probe)`
- `object.__delattr__(valid_probe, "_mint")`
- `_mint=None`
- `_mint=object()`
- `_mint="not-the-module-sentinel"`
- `_mint=True`
- `object.__new__(DemandProbe)`完全缺失初始化字段
- 全字段缺失对象的安全摘要/不可PASS独立复验
- 未知内部attestation错误透传、without mutation

结果：

- 所有无效attestation情况`attested is False`且attested读取无异常。
- observe无输入边界异常逃逸，不设finished/final_result，不推进`_last_seq`。
- instrumentation_errors确定含`EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED`。
- ring追加固定安全摘要，dropped0/overflowFalse；不存异常Probe。
- 即使调用方在try/except后继续`finish(core_outcome="completed", consumed_bytes=19200)`，仍为**INSTRUMENTATION_INVALID、passed=False、findings=[]**，绝不PASS。
- 后续送正常已签发Probe，会记录demand事件但错误列表不清空、_last_seq仍不推进，finish仍INVALID。
- to_dict仍JSON-safe，INVALID判定不变。

## 4. 正常签发、分类与未知内部错误

- 正常可信adapter Probe仍`attested=True`；内存对照样例PASS、findings0、errors[]、ring两条（play_start＋demand_probe）。
- 原79项全部保持，T01–T20分类、时间/字节/ownership/sequence/fail-closed均未放宽或修改。
- 注入`DemandProbe.attested`属性读取抛未知RuntimeError：从observe透传，ring/errors/last_seq状态不变，证明没有吞掉未知内部程序错误。
- S.4.7的`_record`未知RuntimeError透传测试仍通过；输入边界EvidenceBoundaryError转换语义保持。

## 5. 正常热路径开销复核

本轮未做优化，仅因attested访问改为安全`getattr`而顺带用未修改benchmark脚本重测，50,000×7：

| ns/probe | S.4.7 | S.4.8 |
|---|---:|---:|
| memory_only中位|549.972|**550.278**|
| disabled中位|659.288|**643.712**|
| enabled中位|30,805.480|**30,383.510**|
| enabled范围|30,474.716–31,313.648|**30,257.586–33,204.630**|
| enabled CPU中位|30,625|**30,312.5**|

- 当前约30.38µs/probe，中位数比S.4.7低约0.42µs，范围有一次较高尾部；属运行波动，不宣称性能优化。
- 相对memory-only约55.21×；仍比S.4.4的65.07µs基线低约53.3%。
- **7/7 PASS**：consumed200,000、ring_events50,001、ring_dropped0。
- 只是内存/fake clock验证器成本，不是实际worker/pipe、300秒或生产实时许可。

## 6. 验收

- [x] 普通公开构造、replace仍拒绝。
- [x] 删除`_mint`、错误witness、缺失初始化字段均确定性INVALID且无AttributeError。
- [x] 安全拒绝摘要不读取/序列化Probe字段；ring不包含异常对象。
- [x] 捕获后继续finish仍INSTRUMENTATION_INVALID，绝不PASS。
- [x] 后续合法Probe不清除既有INVALID。
- [x] 正常adapter签发与分类不变；未知内部错误不被吞。
- [x] 原79项保持＋10项新增通过；全量389 passed。
- [x] 仅修改验证模块、S4测试、本阶段报告及必要证据；未改生产或benchmark脚本。

**S.4.8完成，等待独立复审；不自行宣布Stage S通过。未跑300秒或Stage C。**
