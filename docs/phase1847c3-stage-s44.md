# Phase 1.8.4-7C-3 / Stage S.4.4 — 只读独立复审

## 0. 复审结论

**S.4.3的核心修复在普通公开API/可信内部adapter使用模型下有效；分类逻辑未见意外改变。复审发现深冻结与异常终态仍有两个实际缺口，另有公开ring残余写入面；本轮只留证，未改代码。**

- 审查对象：HEAD `9f83abc`的`underrun_v2.py`、S.4测试及`6c57754..9f83abc`差异。
- 未修改模块、测试、生产/PCM/MLT/UI/Feeder/优先级/cap/prebuffer/P0；未跑300秒/Worker/Stage C，未启用门禁；Stage S仍失败。
- 只读复跑当前S.4测试：**38 passed in0.31s**。上一轮全量338 passed in114.71s对应同一HEAD；本轮没有改代码，未重复全量。
- 新增仅审阅证据与报告，无源代码变更。

证据：

- [审查探针 JSON](evidence/phase1847c3_s44_review_probes.json)：SHA-256 `04acfe827f6f1e069799cc5a97faef7c9e3ae4d61135466ed45d05ed51386147`
- [开销剖析 JSON](evidence/phase1847c3_s44_overhead_profile.json)：SHA-256 `391f3cc897a985c590b585998aeca16158732d047a75636bd552d37ad81b1a95`

## 1. Probe签发边界：普通公开路径有效，仍有已声明信任边界

### 确认有效

- `_mint`是`init=False`私有字段；`attested`比较模块私有sentinel身份。
- 公开`DemandProbe(...)`和`dataclasses.replace()`创建的新对象都没有sentinel；verifier在语义分类前拒绝`EVIDENCE_UNATTESTED_PUBLIC_CONSTRUCTION_OR_REPLACED`，不产生SUPPLY/CONSUMER PASS。
- 当前两个公开可信adapter（内存、真实Reader契约）经模块私有`_issue_demand_probe()`签发；实际有效probe均`attested=True`。
- 普通同名/字段伪造、替换时间戳/lock identity/atomic bool的公开replace均被拒；测试覆盖。

### 残余（在本轮信任模型内，不要求密码学修复）

只读探针确认：

- `copy.copy(valid_probe).attested == True`：浅复制复制`__dict__`，包含私有sentinel引用；`copy.deepcopy`因sentinel换成新object而False。
- 浅复制本身不能正常改冻结字段；如再用`object.__setattr__`等反射改字段，sentinel仍在。可伪造任意字段的代码也可直接访问模块私有`_EVIDENCE_MINT`/`_issue_demand_probe`。
- `from underrun_v2 import _issue_demand_probe, _EVIDENCE_MINT`可import；主动重新挂私有sentinel会`attested=True`。

结论：签发边界对“普通公开构造/`replace`误用”有效，对“任意同进程恶意Python代码/主动私有符号/反射”无效，与S.4.3报告一致。没有发现无需私有访问/反射即可篡改字段并保留有效witness的新普通公开路径。不把它称安全边界；不需引入密码学。

## 2. 终态保护：公开方法已保护，但异常路径和公开ring有缺口

### 方法级检查

所有写入型公开verifier方法均检查finished：

- `begin_prebuffer`
- `prebuffer_sample`
- `start_play`
- `observe`
- `note_buffered_jitter`
- `note_core_failure`

`finish`先返回`_final_result`缓存；重复finish同对象/同findings，忽略后来参数。S.4.3测试覆盖方法级写完拒绝；正常路径一致。

### 实际新发现A：finish异常可留下“finished但无终态结果”的半终态

只读复现：给`finish(core_outcome="completed", legacy=cyclic_dict)`，其中`d["self"]=d`。

1. `finish`先执行`self._finished=True`，再调用`_freeze(legacy)`。
2. 循环Mapping使递归`_freeze`抛`RecursionError`。
3. 异常后状态：`_finished=True`、`_final_result is None`、`_legacy is None`，没有返回INSTRUMENTATION_INVALID结果。
4. 此时start/observe等会因finished拒绝，但`finish`并非检查`_finished`，只检查缓存；用不同参数再次`finish(core_outcome="completed")`会被接受并产生结果。本次样本无有效probe，结果FAIL_CORE/`COMPLETED_BUT_UNDERCONSUMED`；若已有完整有效probe，该路径可产生PASS。

这违反“终态提交要么成功缓存、要么无副作用”的一致性：一次finish异常后再finish能给出另一结论。应把legacy验证/冻结、结果构造放在提交点上，异常转为缓存的INSTRUMENTATION_INVALID或保持可重试且状态不变；不能先置finished再处理可失败输入。

### 实际新发现B：公开`verifier.ring.append()`可绕过finished

复现：

- 正常verifier finish后，缓存结果ring长度2。
- 直接`verifier.ring.append({"kind":"after_finish_caller_injected"})`成功；内部ring长度变3、最后项为新注入。
- 再finish仍返回同一缓存结果（ring长度2）。结论对象保持不可变，但内部ring与冻结证据分叉。
- `verifier.ring`、`expected_bytes`等属性是公开可写；`FixedEventRing.append`没有终态/所有者概念。直接`object.__setattr__/_findings`等私有修改本来不在防恶意范围，但`ring`不是下划线属性。

影响：正常方法调用与缓存结论一致；但“所有状态写入都被终态保护”的表述不精确。内部ring仍可事后改动，审计/快照工具若读取`verifier.ring.snapshot()`会看到与返回结果不同的事件。建议把ring改为私有，只暴露只读snapshot或明确过期/冻结；或文档明确ring为运行期内部可变缓存，不是已签发结果。

### 其他

- `note_core_failure`设计上先置finished供随后finish封口，正常；再次调用拒绝。
- verifier没有并发锁，finish/observe若被多线程同时调用未定义/未测；当前可信使用是单控制线程，应继续约束。

## 3. 深冻结：支持类型正确，但缺白名单/循环检测

### 已覆盖

`_freeze`递归处理：

- `Mapping` → 新`MappingProxyType`，嵌套值递归
- `set`/`frozenset` → `frozenset`，元素递归
- `list`/`tuple` → `tuple`，元素递归
- 其他值原样返回

正常内部证据/测试使用的基本类型（int/str/bool/None、dict、list、tuple、set、Enum等）实际深只读：ring嵌套修改、Finding.details、legacy list赋值均抛TypeError，原对象不变。对本轮普通测试路径，冻结有效。

### 实际缺口C：不支持类型共享可变对象，to_dict不再是独立副本

`finish(legacy=...)`接受任意嵌套值，没有类型校验。实测：

- `legacy["blob"]=bytearray(b"abcd")`：结果`r.legacy["blob"] is blob`为True；修改返回结果bytearray首字节后，原对象/结果变`[90,98,99,100]`。
- `r.to_dict()["legacy"]["blob"]`也是同一个bytearray；改它同样改写`r.legacy`与原始payload为`[90,89,99,100]`。所以to_dict“独立plain副本”仅对支持类型成立。
- 自定义可变对象`box`：结果仍持同一对象；外部`box.v=99`后`r.legacy["box"].v==99`。
- 该自定义对象使`json.dumps(r.to_dict())`抛TypeError；bytearray本身JSON serializable，但非独立。
- 同类未覆盖还包括memoryview、array.array、其他自定义可变对象；带可变自定义键的Mapping也可能破坏哈希/不可变假设。

**这不是需要通用任意对象冻结魔法；合理修法是严格限制证据可包含的数据类型。** 建议定义递归allowlist，例如仅None/bool/int/有限float/str/bytes(不可变)/Enum、str键Mapping、list/tuple、set/frozenset；对bytearray可复制为bytes或拒绝，对任意自定义对象、memoryview/array等直接TypeError/INSTRUMENTATION_INVALID。`to_dict`只输出该allowlist对应的JSON-safe类型；legacy不可JSON类型就明确拒绝而不是称深只读。

### 实际缺口D：循环/过深输入未拒绝，直接RecursionError

循环dict/list或恶意深嵌套legacy触发RecursionError；与§2A合并成finish异常半终态。方案是冻结/验证时用seen ids检环路、限制合理深度/节点数，失败返回INSTRUMENTATION_INVALID而不是逸出；该错误也应在缓存最终结果中固化。

影响范围：当前可信adapter自身产生的内部证据均只含支持的基本类型，因此正常分类路径没有因此改变。缺口主要在公开`legacy`输入、“任意Python对象深只读”的保证及finish异常一致性。

## 4. 分类逻辑回归

- `6c57754..9f83abc`的模块diff只在授权规范化、`_mint`、Finding/result/ring冻结、终态守卫、finish缓存/冻结与适配器改走issuer；`observe`后半的分类/归因/interval代码没有语义修改。
- 为保留T14/T19对真实跨tick相位的覆盖，测试改用adapter内部实际推进的假钟生成已签发probe；没有放宽时间或分类门槛。公开replace现在应被unattested拒绝。
- 原34项+4项S.4.3负向回归，共**38 passed in0.31s**；原T01–T20分类、findings、X/Y/B、终态保持。
- 没有发现修复过程中无意改变正常供应/CONSUMER/INDETERMINATE分支的证据。

## 5. 65µs开销组成与不牺牲完整性的优化空间

### 当前真实测量

上一轮7 trials的正式短对照（含签发、RLock、深冻结）仍为：

- enabled median **65,065.97ns/probe**（62,189.714–68,781.962）
- memory_only median702.462ns；disabled no-op820.68ns
- 相对memory-only约92.63×；相对S.4.1约26.4µs明显上升。

本轮只读单次profile（不是替代7 trials，未改代码）：

- 直接调用内存probe签发/RLock而不调verifier：**7,507.55ns/probe**（50,000 probes）。
- 同一路径enabled记录/分类：**50,959.17ns/probe**（50,000 probes；与65µs正式中位有运行波动，量级一致）。
- 对单个典型ring事件直接`_freeze()`：**23,149.67ns/event**；作为对照`copy.deepcopy`同事件15,260.5ns。
- cProfile（有探针自身开销，只用相对归因）：observe累计8.36s，其中`_record`5.03s、ring.append4.96s、`_freeze`4.90s；hot spots包括递归Mapping类型检查（大批`typing.Mapping.__instancecheck__`/ABC检查）、dictcomp/MappingProxy创建、以及每个probe两次`dataclasses.asdict(Counters)`触发深复制/字段遍历（合计约2.24s累计）。

结论：**主要成本不在真实RLock或probe签发本身，而在每probe把嵌套dict经`dataclasses.asdict`+通用递归`_freeze`变成大量MappingProxy/frozenset。开销有明确结构性优化空间。**

### 合理优化方向（未实施、无性能承诺）

1. **限制并扁平化内部事件表示**：定义证据数据类型的窄allowlist，内部ring存frozen dataclass/slots或短tuple列，不存多层通用dict；只对真正需要输出的最终结果构造只读映射。这样同时修复§3类型边界并减少递归/类型判断。
2. **避免每probe `dataclasses.asdict`**：Counters字段已知，直接生成元组/不可变记录；禁止深复制嵌套基本值。不同时保留不必要的Type checking热点。
3. **冻结放到结果边界/按需**：运行中ring若只需固定容量+溢出检测，可存已经不可变的紧凑记录；返回`VerificationResult`时一次性生成只读表示。单纯把现有`_freeze`推迟到finish只改变延迟分布、总CPU仍O(N)，必须配合紧凑不可变记录才有总开销收益。若继续公开`ring.snapshot()`，它必须按需返回只读副本或明确只读视图。
4. **错误/溢出后停止记录**：ring已溢出/已确定INSTRUMENTATION_INVALID后继续每probe构造并冻结无益；保留首个完整无效证据状态后可短路。不得用提前停止掩盖/漏掉有效事件。
5. **验证hot path精简**：纯局部函数、显式类型比较、避免反复typing抽象`isinstance`；仍需保留全部integer/range/ownership/seq/bracket检查，不可为速度跳过。

预期可减少较多通用冻结/复制成本；未原型验证，不给具体目标µs或倍率。任何优化必须保持所有字段、事件、溢出/fail-closed/签发/深只读/终态语义，先补§2–3测试，重跑38+新增、全量及7trial开销。

## 6. 建议优先修正

**复审判断：S.4.3核心修正通过，但上述新发现需后续收敛，暂不宜把“深只读/所有写入受保护”当作无例外保证。**

优先级建议：

1. **P1**：证据类型递归allowlist + bytearray/custom拒绝或显式复制 +循环/深度检测（修复§3C/D）。
2. **P1**：finish事务性——在提交`_finished/_final_result`前验证/冻结，异常固化为INVALID或保持原状态，禁止二次不同结果（§2A）。
3. **P2**：内部ring私有/冻结或明确运行期可变边界（§2B）；记录单控制线程假设或加验证。
4. **P2**：在不改变证据语义下先做§5紧凑记录优化，再重测；当前约65µs只证明确定性验证可用，不是实时常驻许可。
5. 已声明不修的：公开S3自声明信任边界、同进程恶意代码访问私有issuer/反射/浅复制witness；可信内部使用约束继续有效。

**S.4.4只读复审完成，未改代码、未跑300秒/Stage C、未启用门禁；Stage S仍未通过，等待独立决定是否修正上述缺口。**
