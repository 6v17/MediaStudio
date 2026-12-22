# Phase 1.8.4-7C-3 / Stage S.6.4.1 — 验收前置条件与Ledger严格类型验证

## 0. 状态

**S.6.4.1完成：P0 t_play生产状态硬门槛在创建计划和读取前fail-closed，并进入独立最终verdict；P1 ledger全部协议字段严格`type is int/bool`校验，float/bool伪造证据不再借助Python相等比较通过。新增针对性测试共54 passed；仅刷新独立短S2 preflight，未运行正式300秒。**

- 基准HEAD `45f97b6de763d67dc48a877903b92cce27e121f0`。
- 仅修改验证helper、S6.4新脚本、对应测试；新增独立preflight原始证据/实现检查/报告并更新README/pytest摘要。
- 未改生产PCM/Reader/Worker/MLT/Feeder/Timeline/正式播放、旧验证器/阈值/参数、旧S6/G2脚本；旧S6.4 preflight和历史证据未改。
- 未运行正式300秒/Stage C，official证据不存在。

当前交付：

- [固定计划/账本helper](../scripts/s6_4_fixed_acceptance.py)，SHA-256 `a6e5f8990cc22ffa93c6d5adb6d8f986a8cfd0b475ee72646084f7f371a92d99`
- [S6.4验收脚本](../scripts/verify_phase1847c3_stage_s6_4_300s.py)，SHA-256 `e17ba3b21235d97cc8108dd80571865c90d57396fed0a8ff94e82bdc182352b1`
- [确定性测试](../tests/test_phase1847c3_s6_4_fixed_acceptance.py)，SHA-256 `cfd940964f6f36a792919ba1aada97132ec0d745c6b1ee78ddee591f87f8b1df`
- [新独立短S2 preflight原始证据](evidence/phase1847c3_s6_4_1_preflight.json)，**111,582 bytes**，SHA-256 `022dda2f462be1f347c0abc52a2cdcede142973fbebc5f210bc6e1579cd2dae7`
- [S6.4.1实现检查](evidence/phase1847c3_s6_4_1_implementation_checks.json)，SHA-256 `a4a1a76fe881c97362d63ce577e4476e1e0e85423e11da25a8643d2036d8e5db`
- 旧preflight `930d5642…`、旧实现检查`45962d4c…`未改。

## 1. P0：t_play生产状态独立硬门槛

新增`validate_play_preconditions` / `PreconditionValidation`，在t_play真实快照后、`build_fixed_plan`及任何读取之前验证：

1. `delivered_at_play`为严格int、非负且`< expected_bytes`；
2. `worker_alive_at_play is True`（严格bool true）；
3. `state_at_play`为严格str且精确`streaming`；
4. `buffer_at_play`与`buffered_at_target`均为严格int且`>=prebuffer_target_bytes`（96000）。

任一不满足或类型不对：

- 立即返回，不调用计划创建/不读取任何PCM；
- `ok=False`、`reads_executed=0`、`plan_created=False`；
- `status=preflight_precondition_failed`或`official_precondition_failed`；
- `acceptance_eligible=False`；
- 最终verdict含独立`hard_preconditions="FAIL"`，其它维度为`NOT_EVALUATED_PRECONDITION_FAILED`；
- finally仍恢复observer并关闭真实Handle/清理。

全部满足：

- 才创建固定计划并开始读取；
- `hard_preconditions="PASS"`作为独立项进入最终`verdict_pre_serialization`；
-最终`row["ok"]`包含`preconditions.ok`，不再只是诊断字段。

## 2. P1：Ledger严格协议类型

`validate_ledger`现在先做类型检查、后做语义：

- 严格int字段：
  `tick_index`, `execution_index`, `nominal_bytes`, `cumulative_target`, `original_tick_due_ns`, `last_sample_due_ns`, `requested_bytes`, `call_start_ns`, `call_return_ns`, `dispatch_late_ns`
- `returned_bytes`：只允许`None`或严格int；bool/float拒绝。
- 严格bool字段：`overdue`, `catch_up_execution`；整数1不再有效。
- `credited_tick_indices`：tuple且元素全部严格int。
- `wait_entry_causes`：tuple且元素全部str。
- `supply_classification`：严格str。
- plan的`PlannedAllocation`五个整数字段也严格int；bool/float plan字段→`PLAN_FIELD_TYPE_INVALID`。

任何错误类型产生`TYPE_INVALID:<row>:<field>:<typename>`或`PLAN_FIELD_TYPE_INVALID:<field>`并使`ok=False`；不会继续利用Python的`True==1`/`19200.0==19200`相等来判通过。

## 3. 新增测试

测试从20例扩至**54 collected cases**，原S6.4覆盖保留。

P0：

- 四项全部满足：ok/五条件全true；
- Worker已退出（False及非bool 1）；
- delivered==expected、>expected；
- state completed/cancelling/source_eof；
- buffer_at_play低于96k、buffered_at_target低于96k；
- 错误类型float delivered/bool buffer/None state；
- 静态接线断言：`if not preconditions.ok`分支位于`build_fixed_plan`前，FAIL/PASS进入verdict且ok依赖preconditions.ok。

P1伪造证据（全部fail closed且reason带对应TYPE_INVALID/PLAN_FIELD_TYPE_INVALID）：

- `execution_index=True`、`execution_index=1.0`
- `tick_index=True`
- `nominal_bytes=True`/float、`cumulative_target=float`
- original deadline float、last_sample_due float
- `requested_bytes=True`
- `returned_bytes=float`/True
- call_start float、call_return float、dispatch_late float
- `overdue=1`、`catch_up_execution=1`
- credited_tick_indices list、wait_entry_causes list
- supply_classification int
- plan nominal_bytes float、plan tick_index bool

## 4. 独立新preflight

只重跑短时真实S2 preflight（6秒180帧），写新文件`phase1847c3_s6_4_1_preflight.json`，旧preflight不覆盖。

- `mode=preflight`、`preflight_only_not_acceptance=True`、`acceptance_eligible=False`、`status=preflight_wiring_pass`
- t_play实测：
  - delivered_at_play=96000、expected=1,152,000（<成立）
  - worker_alive_at_play=True
  - state_at_play=`streaming`
  - buffer_at_play=96000、buffered_at_target=96000≥96000
  - preconditions.ok=True，无失败reasons
- 60/60固定19200B full、SHA一致、plan immutable、ledger/timing通过、hard supply events[]、consumer waits0
- Worker/Reader/Coordinator/pipe/lease清理、observer restored
- final verdict：
  ```text
  hard_preconditions PASS
  hard_data_integrity PASS
  hard_supply PASS
  hard_lifecycle_cleanup PASS
  evidence_clock_capacity VALID
  realtime DIAGNOSTIC_ONLY / POLICY_NOT_APPROVED
  resource RESOURCE_OBSERVED
  ```
- 新preflight JSON111,582B≤16MiB；仅接线验证，不是300秒/Stage S验收。

## 5. 测试结果与范围

|运行|结果|
|---|---|
|S6.4.1单测|**54 passed in1.23s**|
|合并定向|**232 passed in2.66s**|
|全量最终|**532 passed in116.35s**，exit0，无原生异常|

日志：`.cache/pytest-phase1847c3-s6-4-1-unit.log`、`.cache/pytest-phase1847c3-s6-4-1-targeted.log`、`.cache/pytest-phase1847c3-s6-4-1-full.log`。

修改文件：

- `scripts/s6_4_fixed_acceptance.py`
- `scripts/verify_phase1847c3_stage_s6_4_300s.py`
- `tests/test_phase1847c3_s6_4_fixed_acceptance.py`

新增文档/证据：本报告、`phase1847c3_s6_4_1_preflight.json`、`phase1847c3_s6_4_1_implementation_checks.json`，更新README/pytest摘要。

未改旧S6.4 preflight/检查、旧S6/G2脚本/证据、生产文件；`underrun_v2.py`仍`9c225f00…`、生产`pcm_stream.py` `342cf987…`/`pcm_stream_worker.py` `7205b4a7…`。正式300秒未运行，official证据不存在。

**S.6.4.1完成，暂停等待独立复审；不自动运行正式300秒或进入Stage C。**
