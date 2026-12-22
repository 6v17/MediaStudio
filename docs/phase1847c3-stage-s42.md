# Phase 1.8.4-7C-3 / Stage S.4.2 — 验证器安全性与授权不可伪造性只读审计

## 0. 审计结论

**S.4.1核心测试结果仍成立，但审查确认：当前`ClockAuthorization`和原子证据不是不可伪造的安全边界，并且存在一个真实的运行时scope扩张缺陷。**

在HEAD `6c57754`上只读检查/最小复现，未改模块、测试、生产或证据历史，未跑300秒/Worker/Stage C，未启用门禁。原始审计证据：

- [phase1847c3_s42_security_audit.json](evidence/phase1847c3_s42_security_audit.json)，SHA-256 `0a4de234e44bf2fe20f13dc7d51653cafa62ef2e8cb38cfd15b9a367c6542cc1`
- 仅新增本报告和审计JSON；`underrun_v2.py`、S.4测试等均未修改。
- 未修改代码下复跑现有S.4测试：**34 passed in0.24s**；上一轮全量334 passed结果仍对应同一HEAD。

审阅分为两个威胁模型：

1. **可信调用方/防误用**：本程序内部adapter、测试或普通调用方意外传错scope/锁/状态。此时显式kind/name/use、真实adapter产生的锁证据和fail-closed测试有实质价值。
2. **不可信同进程调用方**：能任意构造公开dataclass、调用方法或monkeypatch Python对象的代码。此模型下不可能仅靠进程内Python类型实现“不可伪造授权”；必须有进程/库边界、受信签发者或独立验证器。本审计主要证明当前API也不能作为后者的安全边界。

## 1. 确认的绕过/不一致

|ID|发现|当前影响|严重度（按声明用途）|
|---|---|---|---|
|A|公开`ClockAuthorization`可直接构造出通过全部S3检查的对象，不需要工厂或外部证据|任意调用方在程序内自称拥有S3授权|高：若当成安全授权边界；低：若仅防误用|
|A2|`authorized`未严格限制为bool，truthy字符串`"yes"`被接受|类型校验不严格|低|
|B|`allowed_uses`传可变`set`时校验用临时frozenset，字段仍保留原set；构造后`add(ClockUse.DETERMINISTIC_TEST_ONLY)`成功|**真实运行时越过scope**：S3授权随后允许deterministic use，verifier检查通过|中高：明确的不可变/scope缺陷|
|C|公开`DemandProbe`可完全伪造；时间戳/snapshot识别/owner布尔都被信任|无真实adapter、无真实clock读、无PCM/锁也能组成PASS|高：若原子性/时间戳证据被当成可信证明|
|D|`expected_lock_identity`未指定时首次绑定信任首个probe；可用`replace`替换真实内存probe的identity作为首个probe|替换后无expected的验证器仍PASS；提供expected才捕获|中高：默认较弱，只做后续一致性检查|
|E|`finish()`可重复调用，未finished守卫；部分路径每次追加重复finding|三次finish finding数1→2→3；各次返回的不可变结果不一致|中：证据/API状态不一致|
|F|`finish()`之后仍可调用`start_play()`修改已finished verifier；随后observe才RuntimeError|结束状态被改写、没有统一状态机|中|
|G|返回的ring事件是浅拷贝dict；嵌套before/after与内部ring共享|调用方改result嵌套X，内部ring证据随之改（PASS probe from0→888888）|中高：证据非tamper-evident|
|H|`Finding`虽frozen，`details` dict可变；调用方可写`{"tampered":...}`|已返回finding证据可被原地修改|中：证据完整性|

## 2. 授权边界复现

### A/A2 公开构造器：S3授权是自声明

审计未调用工厂，直接用公开构造器：

```python
ClockAuthorization(
    "perf_counter_ns", ClockAuthorizationKind.S3_LIMITED,
    frozenset({ClockUse.S3_LIMITED_VERIFICATION_EVENT_CANDIDATE}),
    True, "audit-direct-public-constructor",
    S3原条件tuple,
)
```

结果：`kind=S3_LIMITED`、`clock_name=perf_counter_ns`、allowed-use恰为S3、包含全部条件字符串；在`clock=time.perf_counter_ns`的verifier上`_check_authorization()`返回True、instrumentation errors空。工厂不是唯一签发路径，也没有签名、注册表、主机证明、调用者身份或不可复制token。

另外`authorized="yes"`通过构造并`allows(S3 use)==True`：字段没有`type(...) is bool`校验。它本身不扩大allowed-use，但表明构造校验是松散truthiness。

### B 可变set在验证后扩张scope

实际步骤：

```python
uses = {S3_USE}
a = ClockAuthorization("perf_counter_ns", S3_LIMITED, uses, True, ..., S3_conditions)
# 构造后：
a.allows(DETERMINISTIC_TEST_ONLY) == False
uses.add(DETERMINISTIC_TEST_ONLY)
a.allows(DETERMINISTIC_TEST_ONLY) == True
```

原因：`__post_init__`使用`uses = frozenset(self.allowed_uses)`做局部校验，却没有把规范化后的frozenset写回冻结字段。公开API类型标注为frozenset但运行时接收set；`frozen=True`只阻止重新赋值，不阻止调用方持有的set变异。

进一步用`required_use=DETERMINISTIC_TEST_ONLY`、真实perf clock和该S3 authorization构造verifier：`_check_authorization()==True`、errors空。**这不是理论威胁模型，而是实际运行时绕过scope限制。**

### 仍有效的防线

- 正常TEST factory生成的对象allowed-use确实是不可变frozenset，不能通过普通赋值改变。
- 正常kind/name/use/callable检查能拒绝同名fixture、S3授权套到lambda、S3授权用于deterministic required-use、None/unauthorized。
- 但这些不能阻止A公开自构造，也不能阻止B持有可变容器后扩张。

## 3. 原子证据可被外部声明/替换

### C 完全构造的假probe可获得PASS

审计直接公开构造一个`DemandProbe`：

- seq=1；时间戳取`now+500ms`的未来整数（墙钟没有等待500ms）
- before `(X,Y,B)=(0,96000,96000)`，after `(96000,96000,0)`
- D=96000、q=96000、kind=full
- `atomic_same_lock=True`、owned-before/after=True、`lock_identity=424242`
- 没有adapter、没有真实锁、没有实际clock读取/真实PCM

在S3自声明authorization+真实`perf_counter_ns` callable的verifier上，`start_play()`后`observe()`、`finish(completed)`结果：

**PASS、passed=True、findings0、instrumentation_errors[]。**

原因：verifier的信任输入是已构造probe字段。`atomic_same_lock`/owned/lock identity都是调用方可填的bool/int；`start_play`/`observe`/`finish`不使用`self.clock()`重新读取时间，也不认证probe来源。授权只检查clock callable配置，不能认证输入时间戳。

这不否定真实adapter/正常测试产生证据的价值；它否定“对外部构造probe也能证明真实锁/时钟”的保证。

### D 首次绑定只能做后续一致性检查

取一个真实`ControlledMemoryStream`产生的合法probe（atomic/owned均真），只`replace(lock_identity=+123456789)`：

- `expected_lock_identity`未提供：首probe建立基线 → **PASS**、无错误。
- 提供真实锁identity：同一篡改 → `LOCK_IDENTITY_CHANGED_WRONG_LOCK`、INSTRUMENTATION_INVALID。

因此首次绑定不能证明“真实锁身份”，只是相信第一份证据后防后续变化。若expected本身也是调用方给的任意int，恶意/错误调用方同样可以自称expected=forged值。真实集成需由可信handle/锁对象提供期望身份；更强的认证需要不可伪造witness，而非公开字段。

## 4. Ring、findings与finish状态一致性

### E 重复finish不是幂等

1. 创建/开始verifier后以`core_outcome="completed"`但underconsumed调用finish三次：
   - status：FAIL_CORE、FAIL_CORE、FAIL_CORE
   - finding count：1→2→3
   - 每次都追加`COMPLETED_BUT_UNDERCONSUMED`
2. legacy positive但raw缺失finish三次：
   - status：INDETERMINATE每次
   - finding count：1→2→3
   - 每次追加`LEGACY_AMBIGUOUS_RAW_MISSING`

`finish()`没有`if self._finished: return cached/raise`守卫，重复追加findings。前一次返回tuple是快照，不含后来追加项，所以不同调用返回的findings数量不同；状态在本例相同。若重复调用改变`core_outcome`/legacy参数，还可能追加更多不同类别finding。正常无追加finding的路径可能看起来幂等，但没有统一保证。

### F finished后start_play仍接受

正常PASS finish后再次`start_play(TBASE+12345,buffered)`：

- 未抛异常；
- `_t_play_ns`确实改变；
- `_finished`仍True；
- 随后observe才因`epoch finished`抛RuntimeError。

说明`start_play()`没有与`begin_prebuffer()`/`observe()`一致的started/finished状态守卫，能改写已完成验证器的内部时间基准。

### G/H 返回证据可变

- 对有效PASS probe返回结果，找到`ring_events`中`demand_probe`的嵌套`before` dict，直接赋`X=888888`；内部`verifier.ring.snapshot()`随后读到888888（原值0）。ring和result只做浅层dict复制，嵌套对象共享。
- 对一个真实的`CORE_FAILURE/COMPLETED_BUT_UNDERCONSUMED` finding，`details.clear()`类原地写入成功；实际写入`tampered`后frozen字段的dict变`{"tampered":"caller-mutated"}`。

这不会回溯改变已经返回的枚举`final_status`，但会破坏保留证据的完整性与可复现性。当前没有sealed/hash链或只读映射保护。

## 5. 哪些S.4.1结论保持

- 原34项确定性测试在未改代码HEAD上仍**34 passed in0.24s**。
- 正常可信adapter路径：真实RLock见证、真实`PCMChunkReader`同Condition RLock选择、owner拒绝外来线程、异常释放、T01–T20分类等真实测试仍有效。
- 新发现不是“测试造假”，而是测试/adapter只覆盖可信产生证据的幸运路径；缺少伪造/可变输入/重复生命周期对抗测试。
- 没有修改S.4.1原始证据、Stage S/S.1–S.3证据；没有运行实时或生产接入。

## 6. 建议的修正方向（本轮未修，需先决定范围）

优先级建议：

1. **P0：规范化不可变字段。** `allowed_uses`用`object.__setattr__(self,"allowed_uses",frozenset(uses))`写回，strict bool检查`authorized`，conditions也转tuple；回归加入set/list别名变异测试。这个修复必要但不足以解决公开伪造。
2. **P0/P1：明确信任模型。** 若只是防误用的说明性scope，应降级名称/文档，不能称授权不可伪造；若需要不可伪造，进程内公开dataclass+int/bool做不到。需受信签发能力、私有不可复制token、外部验证器/独立进程签名或受保护密钥；同进程恶意代码始终可monkeypatch模块。
3. **P0/P1：原子证据来源认证。** 真实门禁不能让调用方自由构造DemandProbe后当证明。应让受信任adapter/验证器自身驱动锁与读操作，返回带私有不透明witness的sealed证据；外部只有描述性结果。真实模式要求expected锁来自真实对象/受信绑定，首次绑定只允许显式deterministic test模式。时间戳也应由可信adapter直接读取clock，而非接受任意int。
4. **P1：生命周期幂等。** finish首检已finished并返回缓存不可变结果或抛明确状态错；禁止finish后start_play/begin/observe/note_*。重复finish不得增长findings。
5. **P1：证据只读/防篡改。** 返回嵌套不可变结构或深拷贝，Finding.details冻结映射；可附哈希/序列化证据链。否则至少声明证据仅描述性、非tamper-evident。
6. **补充负向测试**：这些审计repro可转为回归测试，但**本轮只留证，未加入测试/未修代码**。

**S.4.2审计结论：当前不能把程序内scope声明和DemandProbe布尔/int当作不可伪造授权/原子证明；存在一个真实可变scope绕过和多个生命周期/证据一致性问题。Stage S仍未通过，不进入300秒或生产；等待独立审查决定是否实施修正并复验。**
