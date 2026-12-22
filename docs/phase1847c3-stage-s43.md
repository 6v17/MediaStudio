# Phase 1.8.4-7C-3 / Stage S.4.3 — 安全审计问题收敛修正

## 0. 状态

**S.4.3完成：审计确认的可变scope、严格bool、公开Probe证据入口、finish生命周期、返回证据可变性已修正并通过负向回归。**

- 仅修改独立验证模块、测试、开销证据与文档；未改生产/PCM/MLT/Worker/Reader/UI/Feeder/线程优先级/cap/prebuffer/P0。
- 未启用新门禁、未跑300秒/Worker、未进入Stage C；Stage S历史失败保持。
- S.4.3定向：**38 passed in0.55s**；全量：**338 passed in114.71s**，本次无原生异常。
- 未实现密码学授权/进程隔离；明确这是**可信内部验证组件**。它能限制公开证据入口、防普通误用/篡改，不能抵御拥有任意Python代码执行权的同进程对手。

文件：

- [underrun_v2.py](../scripts/underrun_v2.py)
- [test_phase1847c3_s4_underrun_v2.py](../tests/test_phase1847c3_s4_underrun_v2.py)
- [benchmark_stage_s4_overhead.py](../scripts/benchmark_stage_s4_overhead.py)
- [修复后安全复验 JSON](evidence/phase1847c3_s43_fix_verification.json)：SHA-256 `c6ceac81e1f95a6a5868b3113b72e436fb52b11cee42281f8b0bc19365bc353c`
- [deterministic acceptance JSON](evidence/phase1847c3_s4_deterministic_acceptance.json)：SHA-256 `f4deb1bcc779dd0d74e358e91d91aaf3a8f121dc939dd12e344df4747fbbb00e`
- [telemetry overhead JSON](evidence/phase1847c3_s4_telemetry_overhead.json)：SHA-256 `b4b4cc83c3db4dae4200a33b4b68eb6e2e3922aaee6cab006f3dafcaf74016c7`

## 1. 时钟授权：P0修正

`ClockAuthorization.__post_init__`现在：

1. 先严格检查`type(self.authorized) is bool`；`"yes"`、`1`等抛TypeError。
2. 将`allowed_uses`规范化为真正的`frozenset`并**写回冻结对象**。
3. conditions同样转不可变tuple写回。
4. 只有`UNAUTHORIZED` kind可以`authorized=False`；其他kind的非授权状态抛ValueError。
5. 正常TEST/S3 factory范围、时钟名、callable身份及allowed-use检查保留。

负向回归：

- 传可变set构造S3授权后`allowed_uses`字段类型为frozenset；调用方对原set`add(DETERMINISTIC_TEST_ONLY)`后：
  - `auth.allows(deterministic)`仍False
  - 原set长度变2但授权对象不随之变化，scope alias扩张已关闭。
- `replace(auth, authorized="yes")`/`authorized=1` → TypeError。
- `authorized=False`但kind=S3 → ValueError。
- 尝试把allowed_uses换为扩展后的set → ValueError。

**保留的信任边界：**公开`ClockAuthorization`的直接构造对可信内部代码仍可能自称S3 scope；这不是密码学不可伪造授权。按本轮范围不建密钥/签名/独立服务，只把模块定位为受信内部组件。普通同名fake callable仍被kind检查拒绝。

## 2. DemandProbe证据入口：P0修正

`DemandProbe`新增模块私有issuance witness `_mint`（`init=False`, repr/compare不显示）：

- `atomic_same_lock`等字段仍是显式证据；只有本模块的可信adapter通过私有`_issue_demand_probe()`签发。
- `ControlledMemoryStream._probe()`和`ReadOnlyProductionReaderContractAdapter.probe()`是公开证据产生入口。
- 公开直接构造`DemandProbe(...)`得到`attested=False`。
- 对已签发probe做`dataclasses.replace(...)`生成新对象时，`init=False` witness不会复制，`attested=False`。
- `observe()`在记录必要拒绝事件后直接`INSTRUMENTATION_INVALID/EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED`，不进入分类，不可能因伪造时间戳/锁id/owned布尔而PASS。

实测负向回归：

- 审计中“未来时间戳+500ms、lock_identity424242、所有atomic/owned布尔true”的公开伪造Probe：
  - `attested=False`
  - `final_status=INSTRUMENTATION_INVALID`、passed=False、findings0
  - ring记录`unattested_demand_rejected`
- 真实adapter生成的已签发probe，经普通`replace(lock_identity=...)`后`attested=False`，verifier同样INSTRUMENTATION_INVALID，不再被首次绑定当成真证据。

内部一致性测试需要的“已签发但字段错误”只能由测试私有helper故意重新挂witness，模拟可信adapter自身故障；这用于确保下游validators仍能抓counter/race/owner错误，不是公开绕过入口。

**保留的信任边界：**如果同进程代码主动访问私有`_mint`、monkeypatch模块或篡改可信adapter代码，仍可伪造；本轮明确不防任意恶意Python代码，也没有声称密码学不可伪造。可信adapter自身的实现正确性仍需测试/审查。

## 3. 生命周期与返回证据：P1修正

### 3.1 finish幂等、结束后禁止修改

`RTUnderrunV2Verifier`缓存`_final_result`：

- 第一次enabled finish构造并保存不可变结果；后续finish直接返回同一个对象，忽略不同参数。
- `start_play()`、`begin_prebuffer()`、`observe()`、`prebuffer_sample()`、`note_buffered_jitter()`、`note_core_failure()`在finished后抛`RuntimeError("epoch finished")`，不修改状态。
- `finish`本身在结束后返回缓存，不再追加finding。

负向回归：

- completed-underconsumed调用finish三次：同一对象、status均FAIL_CORE、finding数**1/1/1**（旧为1/2/3）。
- legacy ambiguous三次：同一对象、status INDETERMINATE、finding数1/1/1。
- PASS完成后尝试start_play、begin_prebuffer、note_core_failure、note_buffered_jitter、observe、prebuffer_sample：全部RuntimeError；`_t_play_ns`保持不变。
- 结束时换不同finish参数仍返回第一次缓存结果，不改变已签发结论。

### 3.2 深只读/深拷贝证据

- 新增递归`_freeze`：Mapping→`MappingProxyType`，list/tuple→tuple，set→frozenset；`_thaw`只用于显式`to_dict()`生成独立plain data。
- `FixedEventRing.append()`存储冻结事件；`snapshot()`返回这些不可变元素的新list，不再共享可变嵌套dict。
- `Finding.__post_init__`将details转递归不可变映射；frozen dataclass不再暴露可写details dict。
- `VerificationResult.ring_events`、findings.details、legacy、authorization全部深只读；legacy里的list变tuple。
- `VerificationResult.to_dict()`返回独立plain数据，可`json.dumps`；修改它不会回写内部ring。

负向回归：

- 对PASS结果`ring_events[idx]["before"]["X"]=888888` → TypeError；内部ring仍为0。
- 对Finding.details写tampered → TypeError。
- legacy records类型tuple，对嵌套元素赋值 → TypeError；finding details内legacy同样不可写。
- to_dict修改后内部ring不变，JSON序列化成功。

## 4. 八项审计发现回归映射

|S.4.2项|S.4.3结果|
|---|---|
|A 公开构造自称S3授权|**按受信内部组件定位保留，不声称不可伪造**；不建复杂密码学。普通同名fake callable仍拒。|
|A2 authorized truthy非bool|已修：严格bool，`"yes"`/1 TypeError。|
|B allowed_uses可变set扩张scope|已修：规范化frozenset写回；原set变异不再影响授权。|
|C 公开伪造DemandProbe得PASS|已修：公开构造无witness，INSTRUMENTATION_INVALID/unattested，不PASS。|
|D 无expected首次绑定被replace替换|普通replace不再保留witness，先被拒；可信adapter有效证据才进入first-binding。int expected仍不等于强身份证明，真实集成应由可信锁对象提供。|
|E finish重复追加finding|已修：缓存幂等，同对象同findings。|
|F finish后start_play仍接受|已修：所有写入口finished后拒绝且状态不变。|
|G ring嵌套可变回写|已修：递归只读映射/tuple；修改抛TypeError。|
|H Finding.details可变|已修：details递归不可变。|

原T01–T20及S.4.1全部矩阵保持。其中T14/T19原先通过`replace`改时间，现改为在可信adapter内用实际会跨tick的候选假钟产生证据；不是放宽时间校验。验证器下游一致性validator继续由测试私有故障注入覆盖。

## 5. 回归与遥测开销重测

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_phase1847c3_s4_underrun_v2.py -q
# 38 passed in 0.55s
.\scripts\run_tests.cmd -q
# 338 passed in 114.71s
```

新增4个S.4.3负向回归函数，合计覆盖八项审计问题；原34项全部保留。

重新运行纯内存/可控fake clock的短开销对照（不是实时性能），现在包括真实RLock、witness签发以及深只读证据成本：

|变体|wall ns/probe median（min–max）|thread CPU ns/probe median（min–max）|
|---|---:|---:|
|memory_only真实RLock|**702.462（519.882–898.35）**|625（625–937.5）|
|observer_disabled no-op|**820.68（649.226–1122.358）**|625（625–1250）|
|enabled完整签发/证据/深只读ring/分类|**65,065.97（62,189.714–68,781.962）**|64,062.5（62,187.5–68,750）|

- enabled比memory-only净增**64,363.5ns/probe**，约**92.63×**；比disabled净增64,245.3ns，约79.28×。
- 线程CPU enabled比baseline约102.5×（thread-time粒度约625ns）。
- 7/7 enabled：200kbytes、50,001ring事件、drop0、7/7 PASS。
- **开销比S.4.1的约26.4µs/probe升到约65.1µs/probe。**这是为递归不可变证据/签发校验付出的真实成本；本轮未优化、未隐藏、不宣称低开销/实时常驻可用。
- 任何后续优化需保持全部fail-closed/不可变/签发语义，重跑原矩阵、八项负向回归及开销；当前仍只是验证层确定性证据，不是300秒/生产授权。

## 6. 仍未解决/审查边界

- 授权不是密码学不可伪造；仅可信内部组件防误用/公开API伪造。同进程恶意代码、monkeypatch、主动使用模块私有issuer不在防御承诺内。
- 可信adapter自身代码必须审查：它签发的字段若内部有错仍需下游validators发现；测试私有reseal仅模拟这一层故障。
- `expected_lock_identity`仍是整数身份一致性约束，强烈建议真实模式由可信锁对象提供；不是硬件/内核证词。
- 深只读增加了明显overhead，需后续性能工程设计，但不得以放宽证据语义换取。
- 未接真实MLT/pipe/Worker、未跑300秒/Stage C、未启新门禁；Stage S失败保持。

**S.4.3完成，等待独立审查；先修已确认问题，不进入新战场。**
