# Stage S.6.4.2 — 新提交上的独立短S2 preflight验证

## 0. 状态

**在`76f2923f338dd0a46f17b0014f9bb83278ada0f3`上重新运行了一次独立短真实S2 preflight；原始`h._delivered`未经强转通过严格前置门的实测确认；没有运行正式300秒。**

- 测试前HEAD `76f2923`，工作区clean；未改脚本/helper/测试/生产。
- 新增独立preflight原始JSON、检查证据和本报告，更新README索引；历史preflight/历史证据未改。
- 未重跑full或300秒；未进入Stage C；未修改正式播放（旧WAV路径保持原样）。

交付：

- [新preflight原始JSON](evidence/phase1847c3_s6_4_2_preflight.json)，**111,534 bytes**，SHA-256 `9d31612746191b90f6d61704ce0c44b9f7b2fdede3efd18a555e1000598c7e6b`
- [本轮验证检查](evidence/phase1847c3_s6_4_2_preflight_checks.json)，SHA-256 `f8a0bb5806a4b6b7386b5df33c7e356ed6be3997edde854fb86b516cd0777278`
- 测试脚本 `e754effc…`、helper `a6e5f899…`、测试文件`fb1ad252…`与本轮测试前一致。

## 1. 原始`_delivered`值通过实际严格门

新脚本t_play锁内读取为直接`h._delivered`，没有`int()`转换。实际preflight结果：

```text
mode=preflight
preflight_only_not_acceptance=True
acceptance_eligible=False
worker_pid=32100

delivered_at_play=96000
expected_bytes=1152000
worker_alive_at_play=True
state_at_play=streaming
buffer_at_play=96000
buffered_at_target=96000
prebuffer_target_bytes=96000
hard_preconditions_ok=True
reasons=[]
```

通过决定是在进程内对原Python值做的；如果真实`h._delivered`是float/bool，严格门将拒绝为`PRECONDITION_TYPE_INVALID`，不会创建计划/读取。此次实际通过后才有：

```text
plan_created=True
planned_tick_count=60
reads_executed=60
```

因此实际MLT Handle的原始`_delivered`经新路径仍满足严格int门。

## 2. 其余运行结果

- verdict：
  - `hard_preconditions PASS`
  - `hard_data_integrity PASS`
  - `hard_supply PASS`
  - `hard_lifecycle_cleanup PASS`
  - `evidence_clock_capacity VALID`
  - `realtime DIAGNOSTIC_ONLY / POLICY_NOT_APPROVED`
  - `resource RESOURCE_OBSERVED`
- 60/60固定requested/returned=19200B，`SUPPLY_OK_FULL`60；所有60次微秒级overdue仅诊断。
- actual=expected=1,152,000B；SHA=`ebfda24f…`一致。
- hard supply events=[]、真实consumer waits0、ledger.okTrue/reasons[]、plan immutable。
- core completed、discarded0、peak buffer384000；Worker/Consumer rc0/stop，Reader/Coordinator/pipe/lease清理、observer restored。
- resources14 samples/上限800、overflow0；JSON111,534B≤16MiB。
- 历史preflight hash仍：
  - S6.4 `930d5642…`
  - S6.4.1 `022dda2f…`
  - S6.4.1检查`a4a1a76f…`

## 3. 未做与下一步

- 本轮未重跑full：上一`76f2923`单测55/定向233 passed，最近full在`7c9d4f2`为532 passed；本轮只做用户要求的新preflight。
- **正式300秒未运行；`docs/evidence/phase1847c3_s6_4_300s.json`不存在。**
- 此轮只确认新读取路径在实际MLT Handle上通过短时preflight；不宣称300秒/Stage S验收通过或正式播放体验通过。正式唯一一次300秒仍需按批准设计单独授权，不自动重跑求绿/Stage C。
