# Phase 1.8.4-7C-3 / S.6.4 正式300秒S2独立验收审查（只读）

## 0. 审查结论

**结论：CONDITIONAL。**

- **本次唯一300秒S2的硬性数据完整性、供给、播放起点前置条件、证据容量/内部一致性与清理总体PASS。未发现需要宣告BLOCKED的硬失败或矛盾，不据本审查要求重跑300秒。**
- **不能判Stage S整体PASS，也不能判正式播放体验、实时调度或长期资源“无泄漏”PASS。**
- CONDITIONAL的来源不是PCM/供给失败，而是：
  1. raw的`head_before_commit`确实是过期的实现基线，且raw自身未记录实际运行HEAD/脚本hash；运行HEAD可由git对象/时间/未变代码blob强佐证，但不是raw内自包含证明。
  2. raw直接包含大多数清理事实，但`pipe_closed`等部分底层字段只进入脚本聚合判定，没有逐字段序列化；没有清理失败证据，只是独立raw-only重证不完整。
  3. 实时只有诊断、资源只有单次观察，均没有预先批准的验收标准；正式播放仍走旧WAV路径。

本报告只读：未重跑正式300秒或测试、未改代码/阈值/生产/旧证据、未进入Stage C。

## 1. 审查范围与实际HEAD

|对象|实际值|
|---|---|
|审查时HEAD/工作区|`6b1047cea3c0cde2a7ecd5bef9ee3cd2f712f029`，clean|
|正式测量证据提交|`6b1047c`|
|该提交父提交/实际运行HEAD|`a0371f5f9aaecb31b7c05231db5db5a0e42a4e7c`|
|被审查S6.4代码基线|`76f2923f338dd0a46f17b0014f9bb83278ada0f3`|
|raw内`head_before_commit`|`f517be00dad730fc81141bb3b9548ba07eaa7d36`（实现基线常量，非实际运行HEAD）|
|S6.4脚本worktree SHA-256|`e754effc58745582c910194b090c3eb7a5f47fe7ce7389f2035ea6411e48307d`|

核对：

- `git diff 76f2923 a0371f5 -- scripts/s6_4_fixed_acceptance.py scripts/verify_phase1847c3_stage_s6_4_300s.py tests/test_phase1847c3_s6_4_fixed_acceptance.py`为空。
- S6.4脚本在`76f2923`、`a0371f5`、`6b1047c`的git blob都是`477b903346751bb745e524e93b6eb69d5c8eb66c`，与worktree SHA一致。
- `a0371f5`只增加短preflight证据/README；`6b1047c`只增加正式raw/分析/报告/README/pytest摘要，均无代码文件。
- 因此实际运行所用代码与已审查`76f2923`代码一致的证据较强；但“raw内部记录了真实HEAD”不成立，详见§5。

## 2. 证据完整性与记录一致性

### 2.1 原始证据对象

|检查|结果|
|---|---|
|raw路径|`docs/evidence/phase1847c3_s6_4_300s.json`|
|大小|**5,194,024 bytes**，≤16MiB|
|SHA-256|**`07cb05a67052fc2f0dbc88db505669ab24ca9c1b78b2db06c3ceb8a6e9d5c6eb`**|
|git对象|HEAD中raw blob=`ca7eae92375f529a7386da81c606418072b66e67`，worktree `git hash-object`相同|
|JSON解析|成功|
|schema|`mediastudio.phase1847c3.stage_s6_4.fixed_plan_acceptance.v1`|
|mode|`official300`|
|status/ok|`official_measurement_complete_pending_independent_review` / `True`|
|preflight/自动验收标志|`preflight_only_not_acceptance=False`；`acceptance_eligible=False`|
|时间|UTC 2026-12-22T16:34:29.492098Z至16:39:30.174350Z；总调用到closed约300.675s，play到data约300.002s|
|worker_pid|`26804`|

- 分析与正式报告引用的raw SHA/大小与独立重算一致。
- 本地official日志mtime约16:39:30.409Z，在raw finished后约0.24s；相关证据提交时间16:42:58+08:00在其后。该`.cache`日志只是本地旁证，不是git内自包含来源证明。
- raw原始`verdict_pre_serialization`与报告一致；本审查未改raw/分析/历史报告。

### 2.2 测试记录

- 正式测量完成之后才运行full；本地日志最终为**533 passed in132.56s**，exit0。
- 提交的`docs/evidence/pytest-summary.txt`尾行/失败标记与日志一致，无失败条目。
- `.cache` full日志mtime晚于raw finished，符合“测量后顺序跑测试”；日志未作为正式git证据提交，只是旁证。
- 533项是运行后回归证据，不是300秒供给/实时/资源验收的替代证明。

## 3. 3000条Ledger与固定计划独立重验

直接读取raw并用S.6.4纯验证helper/G1重建计划重验，不只读报告字段：

|项目|独立结果|
|---|---|
|raw allocations对重建G1计划|完全相等|
|分配数/读行数|3000/3000|
|tick_index序列|严格1..3000|
|execution_index序列|严格1..3000|
|每行nominal/requested|19200B/19200B|
|每行C_k|等于原计划；最后57,600,000B|
|original tick due/last sample due|逐行等于原G1 plan，未重算|
|credited tick|每行仅本tick singleton|
|returned|3000行全部19200B|
|supply classification|3000行全部`SUPPLY_OK_FULL`|
|overdue/catch-up|3000行均为True；由positive dispatch lateness导致，见§4|
|timing transactions|3000/3000 True|
|wait events|每行consumer_wait_calls合计0、wait_events合计0|
|恢复行|normal recovery rows=0|
|validate_ledger|ok=True、reasons=[]、hard ticks=[]|
|plan identity|before==after，plan_unchanged=True|

**硬数据完整性判定：PASS。**

- expected=delivered=consumed=data bytes=57,600,000B。
- 实际/预期SHA=`32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10`。
- discarded0；peak buffer384000B。
- 无缺失、重复、乱序、重试、扩量、合并、跳过、拆分、deadline/C/identity改写。

**硬供给判定：PASS。**

- 零partial/timeout/empty/provider failure/shortage wait；无hard事件latch；无recovery冒充。
- `requested=returned=19200`及full分类逐行一致，不是仅最终SHA相同。

### 3.1 容量

读3000/3000、真实consumer waits0/8192、资源samples575/800、JSON5,194,024B/16MiB；overflow全0。**证据容量/内部一致判定：PASS。**

## 4. 实时调度仅诊断

3000次call_start均为正dispatch lateness，所以全部被如实标overdue；这不是供给欠载。原始诊断：

|指标|值|
|---|---:|
|dispatch late median/p99/max|0.3569 /0.8514 /39.1417ms|
|dispatch >1/5/10/20ms|25/17/14/3 ticks|
|read API wall median/p99/max|0.1082 /0.2464 /2.1641ms|
|read wall >1ms/>5ms|3/0 ticks|

- 最大dispatch迟到tick1461约39.14ms；当次buffer before/after=384000/364800B、returned19200、wait0。
- 其他显著dispatch迟到tick55约28.05ms、tick2631约20.47ms亦full/无等待。
- 本次没有真实consumer shortage wait；G1.1.1 wall-only/null路径未被本次300秒实际触发，不能把G2.1压力结果外推成这次的结果。
- 没有预先批准的实时预算/用户可接受阈值：**实时状态只能`DIAGNOSTIC_ONLY / POLICY_NOT_APPROVED`，不是PASS**。不得把调度迟到叫欠载，也不得用full/SHA给实时体验背书。

## 5. HEAD记录差异：事实、来源评估、最小修正

### 5.1 事实

- raw顶层`head_before_commit=f517be0…`，是S6.4最初实现时的基线；脚本把该值写成常量，不能随运行HEAD更新。
- 实际运行前HEAD是`a0371f5…`；被审查代码是`76f2923…`。
- raw没有独立字段记录实际运行`git rev-parse HEAD`、worktree dirty状态或脚本/helper SHA；只有过期`head_before_commit`及执行数据/时长/worker PID/时间等。
- 因此仅凭raw的内部字段会得到错误结论“运行在f517be0”。证据raw不是完全自描述来源。

### 5.2 来源是否仍充分

**对于“本次是否实际跑了被审查代码”，旁证强，未发现错码/错版本导致数据无效：**

- `git diff 76f2923 a0371f5`对三份验证代码为空，三处脚本git blob一致，并与worktree SHA相同。
- `a0371f5`仅证据/README，`6b1047c`仅证据/报告，不含代码。
- 提交时间：`a0371f5` 00:32:50+08、raw started00:34:29+08、finished00:39:30+08、证据提交00:42:58+08；本地日志mtime与finished相邻。
- raw明确是`official300`而非preflight、mode/expected/SHA/canonical300数据及575资源样本与本次运行一致；git提交raw对象SHA与本地重算一致。

**但这不是自包含的不可抵赖运行时证明：**git提交/本地日志是后置旁证；不能排除更低概率的本地时钟/操作记录误差，也未由raw内记录实际HEAD或脚本hash。结论是来源**CONDITIONAL**而不是BLOCKED：无需因元数据缺陷判PCM失败或重跑300秒，但不能声称raw自身正确记录了实际HEAD。

### 5.3 最小修正建议（本轮不实施）

1. **不修改历史raw**。另加审查附注/证据addendum：raw SHA、实际运行HEAD `a0371f5`、被审查代码`76f2923`、脚本/helper/test blob/SHA与两提交仅证据变更的事实；保留旧字段原样作为缺陷记录。
2. 未来正式运行脚本在测量启动前捕获并写入raw的`runtime_provenance`：
   - `git rev-parse HEAD`原值、启动/结束时间、git状态是否clean及dirty路径；
   - 本脚本/helper/相关test或配置文件的SHA-256；
   - 明确区分`implementation_baseline_commit`与`actual_run_head`，不要继续用旧名字承载实际HEAD。
3. 正式验收门将“dirty/来源未知/实际HEAD与审查提交不一致”标为INVALID_EVIDENCE或需重审；证据附注不能追溯修改旧raw。
4. 这一步是后续小修/元数据加固，不是要求为了HEAD字段重跑已完成的唯一300秒。

## 6. 生命周期与清理逐项核对

|对象|raw可见证据|判定|
|---|---|---|
|Consumer|core state/outcome completed；run_rc0；stop_calledTrue；consumed57.6MB|PASS|
|Worker|core worker_returncode0；worker_cleanup_verifiedTrue；最终采样worker_aliveFalse/exit_code0|PASS|
|Reader|cleanup.reader_aliveFalse；最终python_threads=[]|PASS|
|Coordinator|cleanup.coord_aliveFalse；最终python_threads=[]|PASS|
|Lease|lease_cleanup_okTrue；cleanup.lease_existsFalse；最终采样lease_existsFalse|PASS|
|PCM线程残留|cleanup.pcm_threads_remaining=[]；最终采样[]|PASS|
|Handle/observer|cleanup.closedTrue；observer_restoredTrue|PASS|
|Data/timing|expected/delivered/consumed一致、discarded0；3000 timing transactions true|PASS|
|Pipe/部分底层退出字段|raw core未直接存`pipe_closed`/`worker_exited`/`reader_exited`/`cleanup_error`；脚本聚合hard_lifecycle_okTrue声称已检查|**raw-only独立重证不完整；CONDITIONAL字段完整性备注**|

- 没有发现清理失败或残留的迹象；raw有多个强旁证。不把缺少逐字段序列化误报成“管道泄漏”。
- 但若要独立地从raw逐项重算完整hard lifecycle，未来应把上述底层布尔值原样写入raw，而非只写聚合结论。
- **生命周期/清理判定：总体PASS（附带原始字段完整性备注）；该备注不改变没有硬失败证据的结论。**

## 7. 资源仅为观察

实际采样575条、worker alive571、overflow0，0.5s间隔；原始samples在raw。

- Worker CPU delta75.453125s/298.563s=25.272% one-core平均。
- Worker RSS first3.164MiB、sampled peak213.852MiB、OS peak215.582MiB、lastalive184.91MiB。
- threads max128、handles max29,934。
- 启动约前30s升温，随后RSS多在约209–214MiB高平台缓慢漂移；threads大致117–125；handles高位平台后清理下降；末段RSS回落到约184–194MiB，Worker随后exit0。
- Host RSS26.824→sampled peak36.742→end33.934MiB；Host CPU约3.15%，含脚本/observer/3000rows/samples，不是纯验证开销。
- 单机/单次300s、没有预注册增长界限、没有baseline/配对归因；只能描述趋势，**不能证明无泄漏、不能归因、不能给资源PASS**。采样点也可能漏掉短于0.5s的瞬态。

## 8. 硬门汇总与结论

|维度|独立判定|
|---|---|
|证据对象SHA/大小/内部一致性|PASS|
|播放起点前置条件|PASS（Y96000<57.6MB、Worker true、streaming、buffer两观测96000）|
|硬数据完整性|PASS（3000行、57.6MB、SHA一致、plan/timing/ledger有效）|
|硬供给|PASS（全部full、hard0、consumer wait0、无partial/timeout）|
|证据容量|PASS（3000/0/575/5.19MB均在上限内，overflow0）|
|生命周期/清理|PASS附带raw字段完整性备注；pipe_closed等未逐字段存证|
|运行来源可追溯性|**CONDITIONAL**（实际HEAD强旁证、raw元数据过期且不自我绑定）|
|实时调度|仅DIAGNOSTIC_ONLY，不是PASS|
|CPU/RSS/threads/handles|仅RESOURCE_OBSERVED，不是PASS/无泄漏证明|
|Stage S整体/正式播放体验|**尚未验收，不通过本审查自动升级**|

**独立审查最终结论：CONDITIONAL。**

- 不是BLOCKED：硬数据/供给/前置/容量没有发现失败，缺少的是来源元数据/部分字段完整性和下一层验收标准，不要求重跑300秒。
- 不是PASS（指Stage S整体）：不能把硬门局部通过或533项测试提升成Stage S/正式播放/实时/资源整体通过。

## 9. 下一阶段准入条件

本次证据可支持“S6.4唯一300秒S2硬数据/供给/清理已获得强证据、待补齐来源审计附注”的结论；进入下一阶段前至少：

1. **关闭来源条件**：按§5.3追加不改raw的provenance附注；后续正式脚本写实际HEAD/dirty状态/代码hash并fail-closed。当前审查不要求因这一元数据问题重跑300秒。
2. **实时单独验收**：先批准实时SLO/容差、测量与统计窗口、outlier/尾巴处理；本次最大dispatch迟到39.14ms、read wall2.164ms且无等待只能作输入，不能沿用旧S6 WAKE或把millisecond outlier硬当供给故障。
3. **资源单独验收**：批准资源指标/增长界限/重复或更长观察/对照与归因；当前高平台、threads/handles/RSS趋势只供设计，资源无阈值仍不判PASS。
4. **字段完整性小修**：后续正式raw保存`pipe_closed/worker_exited/reader_exited/cleanup_error`等逐项值，不重写现有raw。
5. **正式播放/Stage C另行设计审查**：旧WAV路径仍是正式播放；接入、rollback、可用性/延迟/质量等验收不在本轮证据范围，必须单独批准，不能因300秒硬门通过自动启动。
6. 若以Stage S整体为目标，还缺覆盖其他宣告场景/时长/重复与平台范围的证据计划和独立审查；当前仅一次S2/单机/单窗口，不据此给整体PASS。

**保持历史旧S6失败证据与结论不变；不进入Stage C。**
