# Phase 1.8.4-7C-3 / Stage S.6.2 / G1.1.1 — 固定 wait-entry 线程角色快照

## 0. 状态

**G1.1.1完成：`AuditedCondition.wait()`现在在进入真实`Condition.wait()`之前，与thread/state/buffer/capacity/requested/entered一并捕获registry角色；返回后不再查询或覆盖。用真实Condition/RLock与线程同步事件新增双向并发变更测试，验证入口other不会变producer、入口producer不会变other，且事后registry不一致被归因拒绝。**

- 基准HEAD `82b0fe451182e467b5762ab99e2e0bcf223c751a`。
- 仅修改验证helper与确定性测试，新增本报告/证据并更新README/pytest摘要。
- 未改生产PCM/Reader/Worker/MLT/Feeder/Timeline/正式播放；未改旧verifier/阈值/buffer/chunk/priority/prebuffer。
- 未运行真实MLT、300秒、Stage C或性能实验；全量回归含既有测试套件。
- `82b0fe4`提交及全部历史证据保留；本轮不覆盖旧G1.1证据`1d7c76e4…`。
- 测试通过不代表Stage S验收PASS或新policy生效。

当前交付：

- 辅助：[`s6_2_g1_timing.py`](../scripts/s6_2_g1_timing.py)，SHA-256 `fc922e02e41e7666fc2789e289672839a9b2016bfc1471f7602614dfbe95e0a7`
- 测试：[`test_phase1847c3_s6_2_g1_timing.py`](../tests/test_phase1847c3_s6_2_g1_timing.py)，SHA-256 `b4b47975f66817bfb2cdcc82b9b0ebc4b1dfe4e493d98cdd27671259643a50e7`
- G1.1.1证据：[phase1847c3_s6_2_g111_entry_role_snapshot.json](evidence/phase1847c3_s6_2_g111_entry_role_snapshot.json)，SHA-256 `68cc1afaaca292e98fe38ce9c60ecc06e11033860cb12fcc98b5f151cad45cf3`

## 1. 修复内容

原`AuditedCondition.wait()`顺序：

```text
捕获entered/thread/state/buffer/cap/request
→ self._cv.wait(timeout) 真实等待/唤醒/锁重取
→ returned=clock()
→ role_registry.role_of(tid)   # 错误：返回后才采样
```

现顺序：

```text
捕获entered/thread/state/buffer/cap/request
→ role = registry.role_of(tid) if registry else ROLE_UNKNOWN   # wait入口，和入口元数据一起
→ self._cv.wait(timeout) 真实等待/唤醒/锁重取
→ returned=clock()
→ 使用已捕获的role构造Observation；返回路径不再查询role、不覆盖
```

保持不变：

- `WaitRoleRegistry`显式注册机制；不恢复从`thread_id != consumer`或buffer满推断producer。
- 无registry仍记`ROLE_UNKNOWN`。
- `condition_wait_wall_ns`完整API wall诊断。
- core/reacquire分离、纯upstream仅可信确定性core证据、INDETERMINATE/null规则。
- `attribute_wait`入口角色与当前registry一致性规则：事后registry不一致时拒绝，不把记录角色追改成新角色。

## 2. 新增真实并发测试

测试文件现共25个测试函数/55 collected cases（原G1.1 53例保留）。

新增`_SignallingRoleRegistry`是测试专用registry，在目标线程入口查询自己角色时设置`snapshot_event`，并按调用线程记录自查询次数。

并发协议：

1. 等待线程在进入wait前显式注册角色（other或producer）。
2. 等待线程进入真实`threading.Condition.wait(timeout=2.0)`；wrapper入口读取role触发event。
3. 主线程等event后，获取**同一真实RLock**。只有等待线程已真实进入`Condition.wait`并释放锁后，主线程才能获得该锁。
4. 主线程持锁期间修改registry角色并`notify_all()`，退出锁。
5. 等待线程唤醒、重新获取RLock、返回；检查Observation保留入口角色，且等待线程自身角色查询次数只有入口1次。

### 2.1 other → producer

`test_wait_role_is_entry_snapshot_when_other_changes_to_producer_while_real_waiting`

- 入口显式registered role=`other`。
- 真实wait期间，主线程将registry改为`producer`。
- 返回后：
  - `observation.role == other`
  - 当前registry `role_of(tid)==producer`
  - 记录的入口role未被覆盖
  - 等待线程自身role查询计数=1（仅入口）
- `attribute_wait`使用当前registry校验：
  - `WAIT_ATTRIBUTION_INDETERMINATE`
  - reason `ROLE_NOT_TRUSTED`
  - upstream=False、`upstream_wait_ns=None`
  - wall诊断保留；不会接受事后producer身份作为`PRODUCER_BUFFER_FULL_WAIT`或上游。

### 2.2 producer → other

`test_wait_role_stays_entry_producer_when_registry_changed_to_other_during_real_wait`

- 入口显式registered role=`producer`。
- 真实wait期间，主线程将registry改为`other`。
- 返回后：
  - `observation.role == producer`
  - 当前registry `role_of(tid)==other`
  - 不会把入口producer错记为other
  - 等待线程自身role查询计数=1（仅入口）
- `attribute_wait`使用当前registry校验：
  - `WAIT_ATTRIBUTION_INDETERMINATE`
  - reason `UNTRUSTED_PRODUCER_ROLE`
  - upstream=False、`upstream_wait_ns=None`
  - wall诊断保留；不会接受被事后修改的角色，也不把记录中的入口producer重新当成已受信。

两项均真实使用`threading.Condition`/RLock及`threading.Event`同步，不是顺序模拟。

## 3. 回归与范围

|运行|结果|
|---|---|
|新测试文件首轮|**55 passed in0.38s**|
|重复5次|55 passed分别0.23/0.24/0.23/0.30/0.25s|
|合并定向（S4＋G1/G1.1真实Handle/timing＋G2/G2.1/G2.2/G2.3＋当前G1 tests）|**178 passed in1.63s**|
|全量最终|**478 passed in115.43s**，exit0，无原生异常|

日志：`.cache/pytest-phase1847c3-s6-2-g111-unit.log`、`.cache/pytest-phase1847c3-s6-2-g111-targeted.log`、`.cache/pytest-phase1847c3-s6-2-g111-full.log`。

历史与边界：

- 历史G1.1证据hash `1d7c76e4…`未改；其中记录的helper/test hash是历史版本快照，现由G1.1.1新证据记录当前hash。
- `scripts/underrun_v2.py`仍`9c225f00…`；生产`pcm_stream.py`/`pcm_stream_worker.py` hash未变；旧S6/P0/G2/G3证据未改。
- 只修验证fixture wrapper的采样时机与测试；没有在真实adapter/生产实现role快照或新policy。
- 未运行MLT/300秒/Stage C；不代表Stage S验收通过。

**G1.1.1完成，暂停等待独立复审。**
