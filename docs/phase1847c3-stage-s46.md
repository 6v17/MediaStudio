# Phase 1.8.4-7C-3 / Stage S.4.6 — 只读独立复审（失败路径）

## 0. 结论

**S.4.5主体修复继续有效；初审指出的两个失败路径均已复现，且非法Probe字段异常逃逸还可在调用方捕获异常后被finish放大为PASS。本轮只读留证，未改代码。**

- 审查HEAD：`6f03213`。未修改模块/测试/生产，未跑300秒、Stage C或启用门禁；Stage S仍失败。
- 当前47项只读复跑：**47 passed in0.27s**。上一轮全量347 passed in108.49s对应同一HEAD，本轮无代码变更，未重复全量。
- 新增仅审阅证据/报告；未改S.4.5原始开销/验收证据。
- 7-trial性能重跑到独立审阅证据：结果与S.4.5基线一致，约27–28µs/probe，仍非实时常驻许可。

证据：

- [失败路径复现 JSON](evidence/phase1847c3_s46_failure_review.json)：SHA-256 `e2a33b815cc8f0013792920e76435f1fd6e3d4209744b8040ceceac9740a9746`
- [7-trial性能复现 JSON](evidence/phase1847c3_s46_overhead_reproduction.json)：SHA-256 `9105e1f7c941863c0d334a2c4a7d29e9925e1e95fbbdc5ddcb6d5c79e55ba9fa`

## 1. 发现A：满ring append冻结失败会污染dropped/overflow

`FixedEventRing.append()`当前顺序：

1. sealed检查
2. 若`len==capacity`：先`overflowed=True; dropped+=1`
3. 再`_freeze(event)`并append

实测直接ring capacity1，已合法存1个事件：

|时点|存储事件数|dropped|overflowed|
|---|---:|---:|---|
|append失败前|1|0|False|
|追加`{"bad":object()}`触发`EvidenceBoundaryError/EVIDENCE_TYPE_UNSUPPORTED`后|**1**|**1**|**True**|

没有事件被追加或驱逐，却记为丢了一个，并永久置overflow。非满ring（capacity2）冻结失败为len0/dropped0/overflowFalse，没有污染；问题限定在“满ring的失败append”路径。

同时通过verifier复现：capacity1，`start_play`已填1条，`observe`一个公开伪造Probe且`seq=object()`：

- observe先加`EVIDENCE_UNATTESTED...`，再`_record("unattested_demand_rejected", {"seq":object()})`
- `_freeze`抛`EVIDENCE_TYPE_UNSUPPORTED at $['seq']`
- 异常后ring仍len1，但dropped 0→1、overflow False→True
- 因异常在`_record`末尾`if overflowed: _invalidate(RING_OVERFLOW...)`之前逃出，errors只有unattested，没有RING_OVERFLOW；finish时局部检查才可能补上。

影响：fail-closed结论仍可能是INVALID，但事件计数/溢出诊断不真实，违反append失败原子性。

**建议修正：**先完成`_freeze(event)`到局部不可变值；只有冻结成功后才检查容量并更新dropped/overflow；最后append。任何抛异常的append不得改变ring计数或内容。

## 2. 发现B：非法Probe字段在语义校验前序列化，异常逃逸且未形成INSTRUMENTATION_INVALID

`observe()`顺序是：

1. attested检查
2. `_record("demand_probe", payload...)`：这里取`Counters`、构dict并`_freeze`
3. **之后**才校验timestamp/seq/owner/counters等字段

因此adapter/调用方字段类型错误会在序列化阶段抛问题：

### B1 已签发但字段损坏（模拟可信adapter故障）

对真实adapter签发的probe仅用反射制造坏字段：

|坏字段|observe抛出|errors后|ring后|最终对象|
|---|---|---|---|---|
|`before=None`|`AttributeError: 'NoneType' object has no attribute 'X'`|`[]`|仍只有start事件|无final_result|
|`pipe_available_bytes=object()`|`EvidenceBoundaryError/EVIDENCE_TYPE_UNSUPPORTED at $['pipe_available_bytes']`|`[]`|仍只有start事件|无final_result|

`_instrumentation_errors`没有增加，observe直接抛异常，没有返回/形成明确`INSTRUMENTATION_INVALID`。`before=None`甚至在`_record`之前取计数字段失败；不支持对象是在`_record`冻结失败；两者都没有转入verifier错误状态。

### B2 严重的后续后果：捕获异常后继续finish可以PASS

调用方若捕获上述observe异常并继续按完成状态封口：

```python
v.finish(core_outcome="completed", consumed_bytes=19200)
```

`before=None`与`pipe_available_bytes=object()`两例都得到：

- **final_status=PASS、passed=True**
- findings=[]
- instrumentation_errors=[]
- ring_result只有start事件（len1），随后sealed

因为observe在语义校验/状态更新前抛错，verifier没有保存INVALID错误，`consumed_bytes`又由调用方给出满足expected，因此最终PASS。这比单纯“异常类型不统一”更严重：它破坏了非法证据必须fail-closed的保证，前提是调用方吞掉/错误处理observe异常。正常可信adapter不会产生坏字段，所以现有47项不受影响；但在作为验收门禁前应修正。

### B3 公开未签发Probe

`DemandProbe(seq=object(),...)`：

- observe先`_invalidate(EVIDENCE_UNATTESTED...)`
- `_record`冻结seq失败抛EvidenceBoundaryError
- errors非空，即使调用方捕获后finish，也会因unattested错误成INVALID；不能用此路PASS
- 但异常仍不是确定返回的INSTRUMENTATION_INVALID，且与A叠加污染计数。

### 建议修正

1. 在写任何ring事件/改状态前，对Probe所有字段做allowlist scalar/shape校验；坏字段→只`_invalidate("PROBE_FIELD_INVALID:...")`，不更新seq/state/findings，并记录一条**只由安全类型组成的**拒绝摘要（或只在ring空间可用时记录）。
2. `_record`/序列化边界应事务性：捕获`EvidenceBoundaryError`/类型/属性错误并转为明确的`INSTRUMENTATION_INVALID`（例如`EVIDENCE_EVENT_SERIALIZATION_INVALID`），不得从observe逃逸；内部编程错误可用专门内部异常，但公共边界最终应形成不可PASS的确定性结果。
3. ring追加失败不得污染计数（见A）；已经INVALID后后续有效observe不得清除错误。
4. 加入回归：坏字段逐项、捕获异常后finish仍必须INVALID、不能PASS；ring满失败后dropped/overflow/内容不变。

## 3. finish事务性与提交前副作用复核

### 已确认仍成立

对带一个有效probe的verifier，finish前记录完整状态：

- `_finished=false`、`_final_result=None`、`_finishing=false`、legacy/open_supply/pending
- findings类型与列表对象id、advisories、instrumentation_errors
- ring长度/dropped/overflow/sealed、last_seq/last_monotonic/next_event/lock_identity

触发循环Mapping legacy的`EvidenceBoundaryError/EVIDENCE_CYCLE`后，全状态逐项相等；`_finishing`复位。

注入`_freeze` RuntimeError后也全状态相等，finished/finishing仍false。

随后正常finish结果PASS，成功缓存；再次不同参数finish返回同对象。S.4.5事务性修复有效。

### 未发现其它持久预提交副作用

- 成功提交前的输入验证/冻结/局部findings/result构造不写`_findings/_legacy/_ring`或finished。
- `_finishing=True`是短暂的防重入副作用，finally复位；单线程外部看不到，若自定义Mapping在_freeze回调重入可观察此临时状态，属恶意/重入边界，不是持久状态。
- 提交语句为纯赋值+seal+缓存，之后无fallible外部输入处理；没有并发锁，仍须单控制线程使用。
- finish本身未发现新的持久半终态；主要问题在observe/_record/ring失败路径把状态污染或异常留在finish之外。

## 4. 回归与性能复现

### 47项回归

未改代码下：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_phase1847c3_s4_underrun_v2.py -q
# 47 passed in 0.27s
```

原38项及S4.5新增9项正常路径全部保持；上述失败路径尚未有对应回归测试。

### 7-trial性能只读重现

通过导入未修改的benchmark模块，仅把输出路径改到新审阅证据，不覆盖S4.5官方JSON：

|指标 ns/probe|S.4.5官方（HEAD同）|S.4.6复现|差异|
|---|---:|---:|---:|
|memory_only median|550.648|547.472|−3.176ns|
||range 542.146–612.092|528.73–555.962||
|disabled median|636.218|646.774|+10.556ns|
||626.626–644.940|629.990–715.278||
|enabled median|**27,521.546**|**28,136.202**|+614.656ns（+2.23%）|
||27,150.980–29,154.332|27,411.296–30,024.386||
|enabled CPU median|27,500|28,125|+625ns（thread-time粒度）|

- 复现7/7 enabled均：consumed200,000、ring_events50,001、ring_dropped0、PASS。
- 同一数量级，约28.1µs/probe，与27.52µs基线相差约2.2%，属短期运行波动；S4.5相对65µs基线约58%的下降结论仍成立。不是精确到百ns的可移植常数。
- 仍只是fake clock/内存计数，绝不代表真实worker/pipe/300秒/生产性能。

## 5. 复审意见与建议优先级

- **正常可信路径**：S.4.5事务finish、私有sealed ring、allowlist与优化均保持；47 passed、性能复现合理。
- **发现A（P1/P2）**：满ring追加冻结失败污染dropped/overflow；应改成先freeze后提交计数，必须补测试。
- **发现B（P1，建议在进入真实验收前修）**：非法Probe字段从observe逃逸且instrumentation_errors为空；捕获异常后finish可以PASS。应做到任何不可序列化/类型错误的是明确INSTRUMENTATION_INVALID并不可PASS。它目前不破坏47项正常可信adapter结果，但不能称为完整fail-closed。
- 无需新开性能优化战场；先修失败路径原子性/错误化，再重跑47+新负向测试与7-trial数据。
- Stage S仍未通过；不开Stage C、不跑300秒、不接生产。等待独立决定修正范围。

**S.4.6只读复审完成：两个失败路径确认，finish事务主体未发现新持久副作用，性能可复现。本轮未改任何代码。**
