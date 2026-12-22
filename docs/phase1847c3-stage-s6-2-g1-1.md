# Phase 1.8.4-7C-3 / Stage S.6.2 / G1.1 — Condition.wait 等待区间归因修正

## 0. 状态

**G1.1完成：修正验证层确定性辅助与测试，区分完整`condition_wait_wall_ns`诊断和仅由可验证core区间得出的纯`upstream_wait_ns`；标准Python Condition wrapper无法可靠分离，因此保留wall但归因INDETERMINATE/null。线程角色改为受控registry，不再从“非consumer且buffer满”推断producer。**

- 基准HEAD `e0caf62f1b6a2e204e0d7529fb0b6e9e90f7b74a`。
- 只修改`scripts/s6_2_g1_timing.py`与`tests/test_phase1847c3_s6_2_g1_timing.py`；新增G1.1证据/报告并更新README/pytest摘要。
- 未改生产PCM/Reader/Worker/MLT/Feeder/Timeline/播放链路/旧验证器/旧阈值/buffer/chunk/prebuffer/priority。
- 未运行MLT、300秒、Stage C或新性能实验；全量回归包含既有测试。
- `e0caf62`历史提交、原G1证据`phase1847c3_s6_2_g1_deterministic_tests.json`及原41结果保留未改；其记录的旧helper hash是历史快照，当前superseding G1.1证据另存。
- 测试通过不代表Stage S验收通过或新policy/生产接入。

交付：

- 当前辅助：[`s6_2_g1_timing.py`](../scripts/s6_2_g1_timing.py)，SHA-256 `73fd2c76d28d1132adde2b5427d838766886d5893abc87836ad22327408332e7`
- 当前测试：[`test_phase1847c3_s6_2_g1_timing.py`](../tests/test_phase1847c3_s6_2_g1_timing.py)，SHA-256 `3f71a36764b692357ad02ff66485eecd639bfbc9961bca615a0a733de8c8ca68`
- G1.1证据：[phase1847c3_s6_2_g11_wait_core_attribution.json](evidence/phase1847c3_s6_2_g11_wait_core_attribution.json)，SHA-256 `1d7c76e4cdc80dec868a4bcf79f919b942a03eda2e9b0df3ed7c288dd4232a03`

## 1. P0：Condition.wait wall不能直接当纯上游等待

### 1.1 问题

原`AuditedCondition.wait()`只采样API入口`entered_ns`与返回`returned_ns`。其差值是完整`Condition.wait` API wall，包含：

- Condition等待期间（等待notify/timeout）；
- 被唤醒后的底层RLock重新获取，尤其其他线程notify后仍持有锁的延迟；
- 返回前后的Python执行、线程调度和acquire内部抖动。

把整个wall标成纯`upstream_wait_ns`不成立。

### 1.2 新字段/语义

`WaitObservation`新增：

|字段|语义|
|---|---|
|`condition_wait_wall_ns`（property）|完整API wall=`returned_ns-entered_ns`，仅诊断；缺失/逆序为None|
|`role`|wait入口由受控registry查得的线程角色，不由buffer推断|
|`core_wait_start_ns`/`core_wait_end_ns`|仅确定性插桩fixture提供的内部等待core边界|
|`lock_reacquire_start_ns`/`lock_reacquire_end_ns`|被唤醒后RLock重新获取区间|
|`separation_method`|必须等于`deterministic_instrumented_wait_core`才接受为可分离证据|

`WaitAttribution`同时携带`condition_wait_wall_ns`与`upstream_wait_ns`；`WaitSummary`同时携带wall合计与纯upstream合计。

### 1.3 纯`upstream_wait_ns`门槛

在角色、consumer线程、reader/Condition、same-lock、request、streaming、buffer<request全部验证后，仍需：

```text
entered <= core_start <= core_end <= reacquire_start <= reacquire_end <= returned
separation_method == deterministic_instrumented_wait_core
```

只有全满足才`UPSTREAM_WAIT`且：

```text
upstream_wait_ns = core_wait_end_ns - core_wait_start_ns
```

`lock_reacquire_end-lock_reacquire_start`是单独诊断，不计入纯wait；pre/post Python开销也不计入。wall可大于core+reacquire，但不能把残差估作精确等待。

### 1.4 当前标准wrapper的结论

真实Python `threading.Condition.wait()`内部没有在本验证层实现可验证core/reacquire分界，故`AuditedCondition.wait()`记录：

- `condition_wait_wall_ns=returned-entered`完整保留；
- core/reacquire字段全部None；
- 即便consumer/streaming/buffer不足，也返回：
  - `category=WAIT_ATTRIBUTION_INDETERMINATE`
  - `reason=WAIT_WALL_NOT_SEPARABLE`
  - `upstream is False`
  - `upstream_wait_ns=None`

`summarize_waits`仍返回wall合计诊断，但`status=WAIT_ATTRIBUTION_INDETERMINATE`、`upstream_wait_ns=None`。不伪造成0或猜测精确上游时长。

缺失/不完整/未受信分离方法/逆序/跨边界证据同样返回INDETERMINATE与null；保留可计算的wall诊断。

## 2. P1：可信线程角色

新增`WaitRoleRegistry`受控测试身份映射：

- 构造时指定明确consumer thread ID；
- `register_producer(tid)`或`register_other(tid)`由测试harness显式注册；
- 未注册线程一律`unknown`；
- `AuditedCondition`在wait入口写入`role=registry.role_of(tid)`；无registry时为unknown。

归因不再使用`thread_id != consumer && buffer满 ⇒ producer`。

|可信注册身份/条件|结果|
|---|---|
|consumer、同thread/reader/Condition、same-lock、streaming、buffer<request且core/reacquire证据有效|`UPSTREAM_WAIT`，只为core时长|
|明确注册producer、streaming、buffer≥capacity|`PRODUCER_BUFFER_FULL_WAIT`，非上游|
|明确注册producer但buffer不满/原因不明|`WAIT_ATTRIBUTION_INDETERMINATE`，`PRODUCER_WAIT_REASON_UNCONFIRMED`|
|明确注册other|`OTHER_THREAD_WAIT`，非上游|
|未注册/unknown线程，即使buffer满|`WAIT_ATTRIBUTION_INDETERMINATE`，`UNKNOWN_THREAD_ROLE`|
|线程自称producer、role=producer但registry未注册该tid|`WAIT_ATTRIBUTION_INDETERMINATE`，`UNTRUSTED_PRODUCER_ROLE`|
|observation role与registry不一致|`WAIT_ATTRIBUTION_INDETERMINATE`，`ROLE_NOT_TRUSTED`|

原`buffer sufficient`、`terminal cleanup`、`same-lock missing`、`cross reader/condition`等规则保留；unknown或伪造producer永不进入`PRODUCER_BUFFER_FULL_WAIT`或上游。

## 3. 测试变更与新增

原19个函数/41用例全部保留并更新必要预期：

- 原真实wrapper的consumer shortage等待现在断言：完整wall保留、归因INDET/null、无fake pure upstream；
- 原zero/one/multiple/spurious/timeout/observer中需要验证纯上游求和的部分改用显式可信确定性core/reacquire证据；
- 原“spurious...two upstream waits”函数更名为`...keeps_two_wall_only_waits`，反映真实wrapper只保留两个wall诊断，不把wall当pure；原语义覆盖仍保留。

新增4个G1.1函数（总23函数/53 collected cases）：

1. `test_real_condition_wait_includes_thread_delayed_release_and_reacquire_wall_is_not_pure_upstream`
   - producer先notify但继续持同一RLock15ms；
   - consumer的完整wall≥10ms，包含唤醒后锁重取延迟；
   - wrapper无core/reacquire边界→wall保留诊断，pure upstream=None/INDET。
2. `test_separated_core_wait_and_lock_reacquire_intervals_are_disjoint_and_sum_to_wall`
   - 确定性证据：wall1000ns；core等待700ns；RLock reacquire50ns；pre/post Python共250ns；
   - core/reacquire不重叠，pure upstream仅700，不等于wall1000，不把reacquire计入上游；
   - 分段严格合计wall1000。
3. `test_unseparable_deterministic_wall_preserves_diagnostic_but_returns_null_pure_upstream`
   - wall1000ns但无core/reacquire证据→INDET/null，wall仍1000完整分段。
4. `test_role_registry_unknown_and_forged_producer_never_become_producer_full_wait`
   - unknown线程、buffer满仍unknown INDET；
   - 未注册线程自称producer→UNTRUSTED INDET；
   - 只有registry注册producer且buffer满才PRODUCER，归NO_UPSTREAM。

参数表另覆盖：

- separation core逆序/不完整/未受信方法→INDET/null并保留wall；
- producer未满buffer→INDET；
- other→非上游；
- consumer observation自称unknown/role mismatch→不信任；
- 原跨线程测试改为明确unknown而不是从thread ID推断producer。

所有有效分段仍由`validate_transaction`强制无重叠、无缺口、总和精确；缺失/逆序/重叠负例被拒。

## 4. G2历史真实blocking回归修正

原G2原始JSON未改（SHA `95db6e51…`）。原先将真实`Condition.wait` wrapper记录的244,888,200ns整段称为纯upstream等待，是G1的错误解释；G1.1修正为：

- `condition_wait_wall_ns=244,888,200ns`保留为真实完整API wall诊断；
- 旧raw没有core等待结束点与RLock重取开始点，无法把244ms拆成纯upstream与reacquire：
  - `category=WAIT_ATTRIBUTION_INDETERMINATE`
  - `reason=WAIT_WALL_NOT_SEPARABLE`
  - `upstream_wait_ns=None`
- 分段仍精确：initial try18,100ns；wait API wall244,888,200ns；API shell中非wait40,500ns；after-block/finalize48,600ns；caller return7,400ns；总245,025,800ns与历史`read_duration_ns` exact。
- 不把244ms全部归MLT供给，也不把未知锁重取/调度部分猜成0；旧G2证据不改写，只修正验证层解释。

## 5. 测试结果

|运行|结果|
|---|---|
|G1.1测试首轮|**53 passed in0.38s**|
|重复5次|53 passed分别0.37/0.23/0.24/0.24/0.23s，全部通过|
|合并定向（S4/G1.1真实Handle/G2系列/新G1.1）|**176 passed in1.64s**|
|全量最终|**476 passed in116.53s**，exit0，无原生异常|

日志：`.cache/pytest-phase1847c3-s6-2-g11-unit.log`、`.cache/pytest-phase1847c3-s6-2-g11-targeted.log`、`.cache/pytest-phase1847c3-s6-2-g11-full.log`。

## 6. 范围与历史保留

- 旧`e0caf62`提交、G1原始证据hash `c4b035c5…`保持未改；历史证据中的旧helper/test hash是当时快照，当前superseding G1.1证据记录新hash。
- 修改仅验证层辅助模块与新确定性测试；旧`underrun_v2.py`仍`9c225f006…`，生产`pcm_stream.py`/`pcm_stream_worker.py`hash未变。
- `AuditedCondition`仍是fixture wrapper，未在真实adapter/生产实现core等待或锁重取hook，也未实现新policy/阈值/门禁。
- 没运行真实MLT/300秒/Stage C；测试通过不等于Stage S验收PASS，也不追认历史S6。

**G1.1完成，暂停等待独立复审。**
