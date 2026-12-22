# Phase 1.8.4-7C-3 / Stage S.6.4 — 新300秒S2验收脚本最小实现

## 0. 状态

**S.6.4实现、确定性测试和短时真实S2 preflight完成；正式300秒未运行，等待独立代码审查。**

- 基准HEAD `f517be00dad730fc81141bb3b9548ba07eaa7d36`。
- 新增验证-only fixed-plan/ledger helper、新独立S6.4脚本、确定性测试、preflight原始证据、实现检查证据、报告；更新README/pytest摘要。
- 未改生产PCM/Reader/Worker/MLT/Feeder/Timeline/正式播放、旧验证器/阈值/参数；未改旧S6/G2/G2.1/G2.2脚本或历史证据。
- **未运行正式300秒**，未生成official300 evidence；默认CLI只运行preflight，official300只能显式`--mode official300`，本轮未调用。未进入Stage C。
- 不把preflight/测试通过称为300秒或Stage S验收通过；official运行仍需单独授权。

交付：

- [固定计划/账本helper](../scripts/s6_4_fixed_acceptance.py)，SHA-256 `32b5a5603a6064d50c5a76282549a7a5a2c7eca296e38f7ee2cdd7dd17d3866d`
- [新S6.4验收脚本](../scripts/verify_phase1847c3_stage_s6_4_300s.py)，SHA-256 `f7dd4df92faeb0344eb39139496cd907228065739b71f60875c6ffa6bcbc7041`
- [确定性测试](../tests/test_phase1847c3_s6_4_fixed_acceptance.py)，SHA-256 `a234701894454402073d4ad33e0538c8e0d5873fd5f4bd595291f1d595e57163`
- [真实S2 preflight原始JSON](evidence/phase1847c3_s6_4_preflight.json)，**110,881 bytes**，SHA-256 `930d5642403b77553d0856b70a2fd3ea9bc18347a547bf65fb9e2f460fb3a457`
- [实现检查JSON](evidence/phase1847c3_s6_4_implementation_checks.json)，SHA-256 `45962d4c1e316a67363927ce6e8d9c42c049bf12dd6e549f05f5dd29853d9d6e`

## 1. 固定计划与overdue实现

`s6_4_fixed_acceptance.py`纯stdlib验证helper：

- `build_fixed_plan`官方形状断言：3000分配×19200B=57,600,000B，原顺序/原C/原due/last_sample_due。
- `FixedPlanCursor`只取`next_allocation=plan[next_index]`，每分配一次`execute_read`后index递增；无重试/跳页/合并/扩request接口。
- `overdue`与`catch_up_execution`严格`call_start_ns > 原tick_due_ns`；按时开始但晚完成仍False；`dispatch_late=max(0,call_start-original_due)`。
- 记录包含tick/execution index、original due、C/B/last due、requested恒19200、returned、call start/return、dispatch late、overdue/catch-up、credited singleton、wait entry causes。
- `hard_supply_events`首次硬事件后latch；后续full/OK不改写。Validator接受硬事件作为失败证据但保持hard列表，不以最终full/SHA清除。
- `validate_ledger`拒绝缺失/重复/重试同tick/乱序、request非19200、returned>requested、多tick credited、deadline/C/plan identity被改、overdue/late标志不符。
- Recovery rows只作为独立`recovery_rows`计数，永不补正常count/gaps/C/hard状态。

新`verify_phase1847c3_stage_s6_4_300s.py`：

- 默认`--mode preflight`；official300必须显式`--mode official300`，读取既有bench300 S2/57.6MB/oracle SHA `32bc4f…`，本轮未调用。
- 读取用真实生产Handle/BlockingProductionReaderAdapter；normal96k实际prebuffer；固定正常100ms/19200B；无压力mode。
- 每tick独立row含original due/call_start/dispatch_late/returned/overdue/execution_index/credited singleton/wait summary。
- 硬供给事件一旦出现只latch，不因后续catch-up/full/SHA清；official计划后无recovery tail算正常数据。
- 输出分`verdict_pre_serialization`：hard data integrity、hard supply、hard lifecycle/cleanup、evidence/clock/capacity；realtime=`DIAGNOSTIC_ONLY/POLICY_NOT_APPROVED`；resource=`RESOURCE_OBSERVED`/不完整状态，不混判。
- 观测器入口快照role、same-lock metadata；真实shortage wait wall-only归因INDETERMINATE/`WAIT_WALL_NOT_SEPARABLE`、纯upstream=null，原因metadata仍可触发供给硬事件。

## 2. 有界证据与容量fail-closed

|类别|硬上限|实现/超限|
|---|---:|---|
|读行|3000|`BoundedRecords`只append未满；溢出`overflow_count`增加、旧行不覆盖；cursor.validate加`READ_CAPACITY_EXCEEDED`并fail|
|真实wait记录|8192|`BoundedProductionConsumerWaitObserver`使用BoundedRecords；溢出计数→evidence invalid；不删除/覆盖旧wait|
|资源samples|800|`BoundedProcessResourceSampler`继承现有sampler仅前800保留，超限计数→evidence invalid；0.5s间隔|
|最终JSON|16MiB|`_write_capacity_safe`：≤cap写最终；若超限保留full raw sidecar，并写≤cap的INVALID_EVIDENCE marker，不截断伪装|

容量/ledger任一不满足→`evidence_clock_capacity=INVALID`，不输出可接受。Preflight实际：reads60/3000、wait0/8192、resources14/800、JSON110,881B≤16MiB，无overflow。

## 3. 确定性测试

新测试文件15个函数、20 collected cases：

- 官方3000分配immutable原字段/顺序/C/due；正常3000 tick顺序执行无overdue。
- 单tick overdue仅由call_start决定；多tick同wake连续按原序逐个19200B，分别原due/late/returned/overdue。
- A5 partial→A6/A7 full：A6仍19200、hard事件[tick5]latch；full-with-upstream-wait硬事件同样不消。
- timeout/empty/provider failure/early EOF记录且硬锁存。
- 同tick重试重复、缺失/重复/乱序拒绝。
- request扩大/多tick合并/return超量/credited多tick拆分拒绝。
- row deadline/C/plan identity篡改fail closed。
- recovery tail不能填缺失normal tick或C。
- 按时开始但晚完成不算overdue。
- `BoundedRecords`溢出保留旧项不覆盖；cursor容量溢出拒绝。
- 上限3000/8192/800/16MiB边界通过与+1失败。

结果：

|运行|结果|
|---|---|
|S6.4新测试|**20 passed in1.15s**|
|合并定向|**198 passed in2.66s**|
|全量最终|**498 passed in115.09s**，exit0，无原生异常|

日志：`.cache/pytest-phase1847c3-s6-4-unit.log`、`.cache/pytest-phase1847c3-s6-4-targeted.log`、`.cache/pytest-phase1847c3-s6-4-full.log`。

## 4. 短时真实S2 preflight结果

preflight标记：`mode=preflight`、`preflight_only_not_acceptance=True`、`acceptance_eligible=False`、`status=preflight_wiring_pass`。

- 真实S2 video-placeholder，6秒180帧tone，expected1,152,000B；真实Handle、BlockingAdapter、normal prebuffer96k。
- prebuffer actual96000，等待418.231ms；t_play Y=96000、buffer96000、state streaming、Worker active。
- 固定计划60 ticks×19200B=1,152,000；60/60 full、returned全部19200、`SUPPLY_OK_FULL`60。
- actual SHA=`ebfda24f…`与expected一致；plan identity before==after，ledger ok、hard supply events[]、timing transactions ok、real consumer waits0。
- 60次overdue均因call_start比原due晚约0.1–0.9ms被如实标True；这是实时诊断，不是供给失败/计划修改。
- core completed/delivered=consumed=expected/discarded0/peak buffer384000；worker rc0、consumer stop、Reader/Coord、pipe、lease cleanup；observer restored。
- 资源14 samples、worker alive9、上限800、overflow0；host/worker指标RESOURCE_OBSERVED，无阈值。
- 最终preflight JSON 110,881B<cap；verdict：
  - hard data integrity PASS
  - hard supply PASS
  - hard lifecycle/cleanup PASS
  - evidence/clock/capacity VALID
  - realtime `DIAGNOSTIC_ONLY / POLICY_NOT_APPROVED`
  - resource `RESOURCE_OBSERVED`
- **Preflight只验证真实接线、固定计划/字段、有界证据、SHA/清理；不是300秒验收，也不是实时/资源PASS。**

正式300秒未运行：`docs/evidence/phase1847c3_s6_4_300s.json`不存在；未创建official raw/结论。

## 5. 变更清单与范围

新增：

- `scripts/s6_4_fixed_acceptance.py`
- `scripts/verify_phase1847c3_stage_s6_4_300s.py`
- `tests/test_phase1847c3_s6_4_fixed_acceptance.py`
- `docs/evidence/phase1847c3_s6_4_preflight.json`
- `docs/evidence/phase1847c3_s6_4_implementation_checks.json`
- `docs/phase1847c3-stage-s6-4.md`

更新README/pytest摘要。未改旧脚本/证据/生产；`underrun_v2.py`仍`9c225f00…`、生产`pcm_stream.py` `342cf987…`/`pcm_stream_worker.py` `7205b4a7…`、G1 helper `fc922e02…`、G2/G2.1/G2.2脚本和证据hash未变。

## 6. 复审关注

- 实现是否完全符合固定计划/overdue与recovery隔离；
- 硬供给latch、capacity fail-closed、官方CLI隔离（默认preflight，未自动300）；
- 之后才决定是否授权唯一正式300秒S2；本轮不自动运行，不进入Stage C/正式播放。

**S.6.4实现、测试与preflight完成，暂停等待独立代码审查。**
