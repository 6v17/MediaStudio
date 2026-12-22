# Phase 1.8.4-7C-3 / Stage S.4.1 — 原子快照证据与时钟授权边界修正

> **历史阶段记录：S.4.2只读审计发现的可变scope/证据入口/生命周期问题已在 [Stage S.4.3](phase1847c3-stage-s43.md) 修正。当前模块、测试数/开销以S.4.3及其证据为准；本页旧hash/数字仅是S.4.1时点。**

## 0. 状态与范围

**S.4.1完成：原子性现在由真实`RLock`所有权及阻塞行为证明；授权按kind+明确allowed-use scope校验。S.4原27项保持，新增7项，共34项确定性测试通过。**

- 仅修改独立验证模块、测试、开销脚本/证据与报告；未改生产/PCM/MLT/Builder/Compiler/Worker/Reader/UI/Feeder/线程优先级/cap/prebuffer/P0。
- 未启用新门禁、未跑新300秒、未进入Stage C；Stage S原失败及历史证据结论不变。
- S.4.1定向：**34 passed in0.57s**；全量：**334 passed in124.89s**；本次无原生异常。
- 这是一个验证层证据修正，不是实时性能或正式播放授权。

文件：

- [underrun_v2.py](../scripts/underrun_v2.py)
- [test_phase1847c3_s4_underrun_v2.py](../tests/test_phase1847c3_s4_underrun_v2.py)
- [benchmark_stage_s4_overhead.py](../scripts/benchmark_stage_s4_overhead.py)
- [deterministic acceptance JSON](evidence/phase1847c3_s4_deterministic_acceptance.json)：SHA-256 `671f406279e815cba3d4c6fda1f2474576ce1abbf52ac5751d935027e18130ce`
- [telemetry overhead JSON](evidence/phase1847c3_s4_telemetry_overhead.json)：SHA-256 `c29148cb44258eac15a36e81152c501dc7af3e842ccd4ff963296f38772f73d9`

## 1. ControlledMemoryStream：真实RLock与证据化atomic

### 1.1 修正

`ControlledMemoryStream`现在持有一个真实`threading.RLock`：

- `deliver()`、公开`X/Y/B/snapshot()`、裸内存baseline的`consume_direct()`全部通过该RLock。
- `_probe()`由adapter在**同一个锁区间**完成：
  1. 锁外`lock_before_ns`
  2. `with self._lock`取得锁
  3. 用真实`_is_owned()`检查锁所有权
  4. `lock_acquired_ns`、before计数snapshot、try消费/partial/empty判断、after计数snapshot、`try_completed_ns`
  5. 再次检查仍持有锁，记录`lock_released_ns`，退出with
  6. 退出后检查确实不再持有锁
  7. 返回probe时`atomic_same_lock`由上述所有权证据推导，而不是固定默认True
- `DemandProbe.atomic_same_lock`默认改为**False**；新增`lock_identity`、`lock_owned_before`、`lock_owned_after`。
- verifier要求`atomic_same_lock=True`且前后实际owner标志为true、非空正整数`lock_identity`；可传`expected_lock_identity`绑定指定锁，或者至少从首个probe固定identity，后续改变即`LOCK_IDENTITY_CHANGED_WRONG_LOCK`。伪造atomic=True但缺owner证据输出`LOCK_OWNERSHIP_EVIDENCE_MISSING`，不PASS。
- before snapshot、try、after snapshot之间producer不可插入；blocking模拟在锁外完成，避免持锁等待导致死锁。

### 1.2 新增真锁/并发/异常测试

1. **真实持锁阻塞见证**：自定义clock在try_completed（同一临界区内第3次读钟）确认`stream._lock._is_owned()`；此时启动producer线程调用`deliver(4)`，等待50ms仍未完成。证明deliver确实被同一锁挡住，不是声明字段。
   - probe before `(X,Y,B)=(0,96000,96000)`，after `(19200,96000,76800)`；producer只在probe释放锁后把Y从96000增至96004。
   - `atomic_same_lock`、owned-before/after、lock identity均真实；seq1、final PASS、无findings/instrumentation error。
2. **并发producer更新**：producer线程以同一RLock执行999次`deliver(4)`，consumer线程不预设固定probe次数——最多5000次逐demand探测直至X=4000。
   - 每次probe都断言seq连续、atomic/owned真实、`before.Y=before.X+before.B`、`after.Y=after.X+after.B`、after.Y等于before.Y、after.X=before.X+q、after.B=before.B−q。
   - 最终X=Y=4000、B=0；ring中demand事件数=seq；无instrumentation invalid；若有空的demand仅分类SUPPLY_SHORTFALL，最终只允许PASS/FAIL_SUPPLY。
3. **异常退出/重复调用**：clock在try已完成后的try_completed读取抛异常，确认`with RLock`释放、另一线程可及时拿锁、producer可继续deliver，之后正常probe仍可重复执行且atomic为真。
   - 空buffer强制full触发ValueError后锁也释放，随后deliver并正常full probe成功，无死锁。
4. **错锁/伪造证据**：
   - 绑定expected lock identity后把probe identity改错 → `LOCK_IDENTITY_CHANGED_WRONG_LOCK`、INSTRUMENTATION_INVALID。
   - 只把`atomic_same_lock=True`但`lock_owned_before=False`，即使identity真实 → `LOCK_OWNERSHIP_EVIDENCE_MISSING`、不PASS。

## 2. 真实生产PCMChunkReader只读契约adapter

新增`ReadOnlyProductionReaderContractAdapter`（只在验证层，未接真实worker/播放）：

- 构造要求reader属于同一handle，handle有现有Condition RLock所有权API；只在正式consumer线程调用，不创建探测线程。
- 先锁外候选钟timestamp，然后取得handle既有`_cv`一次；在**同一个RLock临界区**读before counters、调用真实`try_read_chunk()`、读after counters。
- `atomic_same_lock`由取得锁、try后仍持有、释放后不持有及`id(handle._cv)`推导；owner标志也来自实际锁。
- 识别真实TRY返回：bytes full/partial、None empty、`b""` EOF、production typed failure/cancel；其它异常释放锁并传播。
- 允许同一consumer线程真实重入try；外来线程仍被生产`_consumer_owner`拒绝，不会成为probe线程。

新增测试：

1. 成功probe真实读取19200/请求19200：before `(0,96000,96000)`→after `(19200,96000,76800)`；atomic/owned/identity=`id(handle._cv)`；feed verifier后PASS无findings/instrumentation error；释放后未持锁。
2. 主线程成为owner后，外来线程调用adapter抛`PCMStreamConsumerOwnershipError`，consumed/delivered/buffer均不变、锁释放；证明不存在独立探测线程偷偷调用try。
3. fake producer与真实PCMChunkReader共用handle `_cv`：producer线程999次`deliver(4)`；consumer在真实adapter上逐due探测直到X=Y=4000。
   - 每次断言原子标志、owner、锁identity、X/Y/B恒等，try期间Y不变化，X增加q、B减少q；最终buffer空、无instrumentation errors、findings仅允许SUPPLY_SHORTFALL，final只PASS/FAIL_SUPPLY。
   - 这是fake handle+内存producer合同证据，不冒充真实MLT/pipe/OS并发。

## 3. 时钟授权边界

### 3.1 明确分类与scope

`ClockAuthorizationKind`：`TEST_CONTROLLED`、`S3_LIMITED`、`UNAUTHORIZED`。
`ClockUse`：

- `DETERMINISTIC_TEST_ONLY`：仅测试用可控clock
- `S3_LIMITED_VERIFICATION_EVENT_CANDIDATE`：S.3限制性验证层事件候选，仅真实`perf_counter_ns`

`ClockAuthorization`工厂/校验：

- `test_controlled(name)`只能授权`DETERMINISTIC_TEST_ONLY`；clock callable不能是真实`time.perf_counter_ns`。
- `s3_limited()`是唯一S3 factory，固定`clock_name=perf_counter_ns`、唯一allowed-use、附原条件metadata：同host/Windows/Python、AC、同电源方案/观测电源态、仅受控验证试验、不是生产timebase、不声称OS S3/S0/电池切换。任何增加allowed-use的构造都ValueError，不能扩scope。
- `unauthorized(name)`及None不授予任何用途。
- verifier默认`required_use=S3_LIMITED_VERIFICATION_EVENT_CANDIDATE`；也检查authorization kind、allowed-use、clock名称、callable身份。测试clock即使改名`perf_counter_ns`也只有test scope，不满足真实required scope；S3 authorization套到任意lambda/fake即使名字相同也`CLOCK_KIND_MISMATCH`。
- 分别Fail-closed为`CLOCK_UNVALIDATED`、`CLOCK_NAME_MISMATCH`、`CLOCK_SCOPE_NOT_AUTHORIZED`、`CLOCK_KIND_MISMATCH`。

### 3.2 新增scope测试

- TEST authorization只允许deterministic use；S3 limited不允许deterministic use。
- 同名test clock尝试默认真实required use → CLOCK_SCOPE_NOT_AUTHORIZED。
- S3 factory仅配真实`time.perf_counter_ns`且默认required use被接受；同一S3 auth配deterministic use拒绝；配同名lambda拒绝CLOCK_KIND_MISMATCH。
- unauthorized与None拒绝。
- S3 allowed_uses加入deterministic、或S3 kind配其他scope→ValueError，不能扩大授权。

**边界/限制：**scope/kind/callable校验是程序化fail-closed；同host/AC/当前电源状态等S.3条件仍由授权对象metadata和外部执行环境保证，模块不读取电源/硬件指纹来自动证明当前机器属于S3测量主机。没有修改S.3原始证据/哈希，没有声称新增电池/系统S3/S0/频率切换资格。

## 4. 原矩阵保持与确定性回归

- S.4原T01–T20、T18a–d、T19b、default-off等**27项全部保持通过**，分类门槛未放宽。
- 新增7项S.4.1测试见§1–3；定向总计**34 passed in0.57s**。
- 测试命令：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_phase1847c3_s4_underrun_v2.py -q
# 34 passed in 0.57s
.\scripts\run_tests.cmd -q
# 334 passed in 124.89s
```

全量本次未出现MLT/ffplay原生异常；没有修改既有Stage S/S.1/S.2/S.3证据。

## 5. 重新测量的遥测开销

RLock成本现在计入memory_only/disabled/enabled三种路径；50,000 probes/trial×7，D=4，expected200,000，仅内存计数器+受控fake clock，真实高精度钟只作批次外时。

|变体|wall ns/probe median（min–max）|thread CPU ns/probe median（min–max）|
|---|---:|---:|
|memory_only（真实RLock+consume_direct）|**593.23（546.23–735.426）**|625（625–625）|
|observer_disabled（同RLock，no-op observe）|**657.31（625.828–972.842）**|625（625–937.5）|
|enabled完整真实锁snapshot+try+证据+ring+分类|**26,423.93（24,977.584–31,874.164）**|26,562.5（24,062.5–31,562.5）|

- enabled比memory_only多**25,830.7ns/probe**，wall约**44.54×**；比disabled多25,766.62ns/probe，约**40.20×**。
- 线程CPU enabled比两种baseline均约42.5×（Windows thread-time粒度625ns，比例是粗粒度观测）。
- 7/7 enabled trials：200,000bytes、50,001 ring events、dropped0、PASS。
- 先前约27µs/probe的数量级保持；baseline加入RLock后明显上升，所以比率从S.4旧测量下降，不是优化。
- **仍有显著非零开销，未完成性能优化，不能声称低侵入或可上线。**fake clock调用不是真实perf API成本；未包含真实worker/pipe/OS/调度。原始每个trial数值在overhead JSON，hash见§0。

## 6. 仍未解决/待独立审查

1. 真实MLT worker/pipe/OS下的production adapter集成与实际开销尚未验证；本轮只有真实reader+fake handle的只读契约。
2. 环境条件（同host/AC/电源态）没有硬件指纹自动绑定；只做授权kind/scope/callable检查，不代表跨机/电池可用。
3. observer每probe约26µs仍高，需独立优化审查；任何优化必须重跑原T01–T20、真实RLock/并发/异常/授权边界及开销。
4. 严格INDETERMINATE/fail-closed行为保持；不降低分类门槛、不加预缓冲、不改变P0、不启新门禁。

**S.4.1交付完成，等待独立审查；未进入300秒或生产接入。**
