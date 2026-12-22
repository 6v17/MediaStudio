# Phase 1.8.4-7C-3 / Stage S.6.4.2 — delivered_at_play读取路径原值修复

## 0. 状态

**S.6.4.1复审指出的小缺口已修复：`delivered_at_play`不再在进入严格前置门之前被`int(...)`强转，现在是`h._delivered`原值；新增AST读取路径测试。仅跑短确定性测试，不重跑full/preflight/正式300秒。**

- 基准HEAD `7c9d4f2bbeddb690014d584edf8e36c3227e7bce`。
- 只修改`scripts/verify_phase1847c3_stage_s6_4_300s.py`与对应测试；新增本报告/检查证据、README索引；未改helper/生产/配置/历史证据。
- 未运行MLT/preflight；未运行正式300秒/Stage C。按用户指示不为这一行修复重跑长测。

当前交付：

- [S6.4脚本](../scripts/verify_phase1847c3_stage_s6_4_300s.py) — `e754effc58745582c910194b090c3eb7a5f47fe7ce7389f2035ea6411e48307d`
- [测试](../tests/test_phase1847c3_s6_4_fixed_acceptance.py) — `fb1ad252129560245c833909e4fa76b9e008d6c347dea1357afa0d3f9f284cf7`
- [检查证据](evidence/phase1847c3_s6_4_2_checks.json) — `a8c8610673b09206e7ad0af27a1cc475948214909d658a96ccc9420bafacb2cd`
- helper仍`a6e5f899…`；旧preflight/历史证据hash未改。

## 1. 修复diff

在持有真实Condition锁的t_play快照内：

```diff
- delivered_at_play = int(h._delivered); buffer_at_play = len(h._buffer); state_at_play = h._state.value
+ delivered_at_play = h._delivered; buffer_at_play = len(h._buffer); state_at_play = h._state.value
```

效果：

- `validate_play_preconditions`看到真实`h._delivered`原对象/值。
- 若底层意外成为`float`/`bool`，不会先被`int()`转成合法int；严格`type(value) is int`门将拒绝。
- `buffer_at_play`仍是`len(h._buffer)`的整数长度测量；worker boolean仍是`poll() is None`；state仍取真实`.value`；未放宽/改写其它门槛。

## 2. 读取路径测试

新增`test_precondition_read_path_passes_raw_delivered_without_preconversion`：

- AST解析真实脚本；
- 查找唯一`delivered_at_play`赋值；
- 要求RHS是`ast.Attribute(h._delivered)`，不是调用/转换表达式；
- 同时断言源码不存在`int(h._delivered)`。

此前纯函数类型测试已证明`delivered_at_play=96000.0`返回`PRECONDITION_TYPE_INVALID`并被拒绝；新测试确认实际读取路径不会再掩盖该类型。

## 3. 测试范围与结果

|运行|结果|
|---|---|
|S6.4确定性测试|**55 passed in1.16s**|
|短定向回归|**233 passed in2.68s**|
|全量最终|**本轮未重跑**；上一提交`7c9d4f2`在本次一行修改前为532 passed in116.35s|
|短preflight|**本轮未重跑**；既有`022dda2f…`证据保留不改|
|正式300秒|**未运行**，official证据不存在|

日志：`.cache/pytest-phase1847c3-s6-4-2-readpath-unit.log`、`.cache/pytest-phase1847c3-s6-4-2-readpath-targeted.log`。

历史证据未改：

- S6.4 preflight `930d5642…`
- S6.4.1 preflight `022dda2f…`
- S6.4.1 checks `a4a1a76f…`
- 上一full摘要`532 passed in116.35s`保留

**S.6.4.2单行读取路径修复完成，暂停等待独立复审；不自动重跑长测/正式300秒。**
