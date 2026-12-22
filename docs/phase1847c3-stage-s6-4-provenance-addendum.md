# Phase 1.8.4-7C-3 / S.6.4 正式300秒S2 — Provenance Addendum

## 0. 附注状态与结论

**本附注关闭独立审查报告针对这一次正式300秒S2的 provenance CONDITIONAL；不是修改历史raw，也不是Stage S整体验收通过。**

- 只新增本文件；未改raw、分析、旧失败证据、原审查报告、脚本、测试、生产代码或参数。
- 未重跑300秒，未重跑测试，未进入Stage C或接入正式播放。
- **本次历史运行的来源条件已在审查附注层面关闭**：实际运行前HEAD、被审查代码基线、证据提交和审查提交的关系可由不可变git图、相同代码blob/worktree SHA、raw对象SHA和时间链核对。
- **历史raw不自包含实际HEAD证明的缺陷仍然保留并如实记录。** 本附注不把后置Git旁证称为raw内自证；未来正式运行必须把provenance直接写入新raw并fail-closed。
- 仍不能宣布Stage S整体/正式播放体验通过；实时、资源、完整底层生命周期raw字段与正式播放接入等门见§6。

## 1. 身份角色与提交事实

|角色|提交/时间|说明|
|---|---|---|
|原始实现基线常量|`f517be00dad730fc81141bb3b9548ba07eaa7d36`，2026-12-23T00:14:39+08:00|S6.3.1固定计划overdue设计文档提交；S6.4脚本沿用了该常量为`head_before_commit`，**不是实际运行HEAD**|
|被审查代码基线|`76f2923f338dd0a46f17b0014f9bb83278ada0f3`，2026-12-23T00:30:25+08:00|保留原始`h._delivered`、不提前强转的S6.4.2代码修复；此前preflight与正式测量以此验证代码为准|
|实际运行前HEAD|`a0371f5f9aaecb31b7c05231db5db5a0e42a4e7c`，2026-12-23T00:32:50+08:00|被审查代码之上的短preflight证据提交；是正式raw证据提交的父提交；只改README/docs/evidence，不改代码|
|正式测量证据提交|`6b1047cea3c0cde2a7ecd5bef9ee3cd2f712f029`，2026-12-23T00:42:58+08:00|加入正式300秒raw/分析/报告/pytest摘要/README；不改代码|
|独立审查提交|`e815d42601804734b971f57c942b40176974b49d`，2026-12-23T00:54:40+08:00|只新增独立审查报告；结论CONDITIONAL；不改代码/raw|
|本addendum|在`e815d42`之后只新增本文件|只做外部来源审计映射，不追溯改任何旧证据|

正式raw内部仍保留：

```text
head_before_commit = f517be00dad730fc81141bb3b9548ba07eaa7d36
```

这是原始实现基线字段，不能当作实际运行前HEAD。raw保持原样，未重写、未重新序列化、未改SHA。

## 2. 正式raw与证据对象身份

|对象|大小|SHA-256 / Git身份|
|---|---:|---|
|正式300秒raw `docs/evidence/phase1847c3_s6_4_300s.json`|**5,194,024 bytes**|SHA-256 **`07cb05a67052fc2f0dbc88db505669ab24ca9c1b78b2db06c3ceb8a6e9d5c6eb`**；git blob=`ca7eae92375f529a7386da81c606418072b66e67`|
|正式raw只读分析 `docs/evidence/phase1847c3_s6_4_300s_analysis.json`|17,108 bytes|SHA-256 `6f9a795f2935c9e53e4c968803544efc1132ccd5dd88745cf191eef5977ae160`|
|新提交上的短preflight `docs/evidence/phase1847c3_s6_4_2_preflight.json`|111,534 bytes|SHA-256 `9d31612746191b90f6d61704ce0c44b9f7b2fdede3efd18a555e1000598c7e6b`|
|独立审查报告 `docs/phase1847c3-stage-s6-4-independent-review.md`|14,012 bytes|SHA-256 `b1fc7cf85d51343a24e5bf422e88e3905f86d08a31a2300f8c8dc2c8e8c43443`|

- 本附注新增前重算worktree raw SHA仍为`07cb05a6…`，且 `git hash-object`与`git rev-parse HEAD:docs/evidence/phase1847c3_s6_4_300s.json`都为`ca7eae92…`，与提交对象一致。
- raw `mode=official300`、`worker_pid=26804`、`status=official_measurement_complete_pending_independent_review`、`ok=True`、`preflight_only_not_acceptance=False`；起止UTC约2026-12-22T16:34:29.492Z至16:39:30.174Z。
- raw的分析/报告中的SHA、大小、verdict引用与之相符；本附注不重解释raw内PCM结果。

## 3. 验证脚本、helper、测试版本证据

以下是实际运行前所审查代码及相关的固定版本；SHA-256为worktree文件字节，Git blob为提交对象身份。

|文件|大小|SHA-256|Git blob|核对|
|---|---:|---|---|---|
|`scripts/verify_phase1847c3_stage_s6_4_300s.py`|28,768|`e754effc58745582c910194b090c3eb7a5f47fe7ce7389f2035ea6411e48307d`|`477b903346751bb745e524e93b6eb69d5c8eb66c`|`76f2923`、`a0371f5`、`6b1047c`、`e815d42`及当前worktree一致|
|`scripts/s6_4_fixed_acceptance.py`|17,762|`a6e5f8990cc22ffa93c6d5adb6d8f986a8cfd0b475ee72646084f7f371a92d99`|`bfa525f24f596736926799750e9a24d0369b30e1`|同四处一致|
|`tests/test_phase1847c3_s6_4_fixed_acceptance.py`|17,855|`fb1ad252129560245c833909e4fa76b9e008d6c347dea1357afa0d3f9f284cf7`|`f6c55874b2b178b6445b42492336b8334421c2b5`|同四处一致|

S6.4使用的其他相关固定版本：

|文件|SHA-256|角色|
|---|---|---|
|`scripts/s6_2_g1_timing.py`|`fc922e02e41e7666fc2789e289672839a9b2016bfc1471f7602614dfbe95e0a7`|G1固定tick计划/timing helper（未改）|
|`scripts/underrun_v2.py`|`9c225f006289ee1cbb214c3876466fd769c54af8ca50f1fe6d263cc823796770`|真实BlockingProductionReaderAdapter验证helper（未改）|
|`src/mediastudio/engines/mlt/pcm_stream.py`|`342cf98757dcb23becbbd1024939d6d370a9fff228c08b50fb99aeca1905aca5`|生产PCM流文件版本记录（未改）|
|`src/mediastudio/engines/mlt/pcm_stream_worker.py`|`7205b4a7052f3fa159f970853a5d11bed4e9400f2f3434a8e74c83a703dd263e`|生产PCM Worker版本记录（未改）|

`git diff 76f2923 a0371f5 -- scripts/s6_4_fixed_acceptance.py scripts/verify_phase1847c3_stage_s6_4_300s.py tests/test_phase1847c3_s6_4_fixed_acceptance.py`为空；三份文件的Git blob在`76f2923`与`a0371f5`一致，也与后续证据/审查提交一致。

## 4. 实际运行代码与被审查代码一致的Git旁证

1. **代码内容相同**：被审查代码提交`76f2923`到实际运行前HEAD`a0371f5`，三份S6.4验证代码无diff且blob相同；脚本worktree SHA=`e754effc…`。因此实际运行前仓库指向的S6.4验证代码内容与审查过的`76f2923`相同。
2. **中间提交不改代码**：`a0371f5`只改README、短preflight证据/checks/报告；正式证据提交`6b1047c`只改README、raw/分析/pytest摘要/正式报告；独立审查`e815d42`只新增审查报告。它们均不动脚本/helper/test或生产代码。
3. **时间链**（UTC）：`76f2923`16:30:25 → `a0371f5`16:32:50 → raw started16:34:29.492 → raw finished16:39:30.174 → 本地official日志mtime约16:39:30.409 → 正式raw证据提交`6b1047c`16:42:58 → 独立审查提交`e815d42`16:54:40。
4. **对象身份**：提交入git的raw blob与工作树raw `git hash-object`相同，SHA-256独立重算=`07cb…`；正式raw/分析/报告中的对象引用一致。
5. **实证内容旁证**：raw是`official300`而非preflight，目标57,600,000B/SHA canonical、3000读行、575资源samples、Worker PID等与正式运行记录一致；但来源结论主要基于上述Git对象/内容同一性，不靠“结果看起来对”替代来源证明。

## 5. 旁证的局限与关闭范围

### 5.1 局限

- 这些Git提交/对象、工作树哈希与本地日志是**运行后的旁证**；不是运行时由raw内签名的自包含证明，也不是硬件级远程证明。
- raw内没有`actual_run_head`、运行时dirty状态或脚本/helper SHA；单看raw只能看到过期的`head_before_commit=f517be0`，会得到错误的实际HEAD印象。
- `head_before_commit`字段已污染，不能靠本附注重写/重签让它变正确；本附注是外置更正记录。
- 本附注能确认**实际运行前HEAD下的被审代码内容一致**，不能替代对实时/资源/正式播放的验收，也不声称隔离了所有未知环境或本地操作者误差。
- 没有为了补字段而重跑300秒；旧raw、旧失败证据和原CONDITIONAL报告都原样保留。

### 5.2 provenance条件是否关闭

**对本次唯一300秒S2运行：关闭。** 依据是提交图、三处相同Git blob/worktree SHA、仅证据/文档提交范围、raw对象SHA与时间链相互吻合；实际运行前HEAD明确为`a0371f5`，其代码与`76f2923`被审代码一致，而不是raw常量`f517be0`。因此独立审查中“运行来源可追溯性CONDITIONAL”的该项，经本外置addendum关闭。

**这不等于raw已经自包含或未来运行可豁免provenance门。** 历史raw的元数据缺陷保留记录；未来正式运行仍须按§6内嵌来源记录并fail closed。

## 6. 未来正式运行要求（本轮只规定，不实现）

### 6.1 新raw的运行时provenance

后续版本在创建固定计划/开始任何测量读取前，将以下信息直接序列化进新的raw，并冻结不改写：

```json
{
  "runtime_provenance": {
    "captured_utc": "...",
    "actual_head": "<git rev-parse HEAD原值>",
    "worktree_dirty": false,
    "dirty_paths": [],
    "implementation_baseline_commit": "<单独命名，不能冒充actual_head>",
    "reviewed_code_commit": "<若由流程提供>",
    "script_path": "...",
    "script_sha256": "...",
    "helper_path": "...",
    "helper_sha256": "...",
    "test_sha256": "...",
    "capture_error": null
  }
}
```

- 实际值来自运行时git/文件字节，不得用硬编码常量代替，也不得在测量后补填后冒充当时捕获。
- `implementation_baseline_commit`与`actual_run_head`分开命名和解释；后续报告不能再把基线当运行HEAD。
- 至少绑定S6.4脚本、fixed-plan/ledger helper、对应测试；记录生产PCM/Worker版本hash作为环境上下文。
- 如对版本/来源有更严格供应链需求，可用签名/CI attestation进一步绑定；本附注不声称已存在。

### 6.2 fail-closed

未来正式测量在开始读取前若发生任一：

- 无法取得实际HEAD或provenance捕获异常/字段缺失；
- 工作区dirty、存在未审查修改、必要代码hash不匹配；
- 实际HEAD与批准/被审查代码不匹配；

则标记`INVALID_EVIDENCE`/`SOURCE_UNVERIFIED`或对应硬失败，**不得给出正式验收PASS**；不进入正常读取，仍必须恢复observer、关闭Handle/Worker/lease。可留下明确失败证据，不自动重跑求绿。若允许证据输出路径造成dirty，必须在启动前明确白名单且不能掩盖代码dirty。

### 6.3 后续raw直接存入底层生命周期字段

独立审查指出的raw字段完整性欠项，后续新raw应直接原样序列化：

- `pipe_closed`
- `worker_exited`
- `reader_exited`
- `cleanup_error`

以及现有`closed`、`observer_restored`、reader/coordinator alive状态、worker/consumer rc、stop called、lease cleanup/最终不存在、残留线程等。不得只存聚合`hard_lifecycle_ok=True`；审查人应能仅从raw重算每个生命周期子门。本轮不修改旧raw或现有脚本。

## 7. 剩余验收门（provenance关闭后仍未通过）

|门|当前状态|仍需|
|---|---|---|
|S6.4硬数据完整性/供给/前置/证据容量|已有PASS证据|不因本附注重开；也不是Stage S整体通过|
|已有raw的provenance可审计性|**本次已由外置附注关闭**|未来运行内嵌provenance/fail-closed，不能追溯洗raw|
|实时调度|仅DIAGNOSTIC_ONLY|批准实时SLO/容差/统计与outlier处理；本次只有诊断（如dispatch max39.14ms），不是实时PASS|
|CPU/RSS/threads/handles|仅RESOURCE_OBSERVED|批准资源指标/增长界限/重复或更长观察/对照归因；不称无泄漏|
|底层生命周期字段完备性|旧raw缺逐字段pipe等，只有聚合/旁证|未来raw直接序列化§6.3字段；本轮不改旧证据|
|正式播放/Stage C|未验收且未启动|单独设计审查、接入/回滚/体验与回归门；旧WAV正式路径仍在，不自动进入|
|Stage S整体|尚未验收|仍需覆盖场景/时长/重复/平台范围与独立审查；不由provenance附注或533 tests升级|

**最终：本次S6.4正式300秒S2的provenance条件经本外置addendum关闭；硬数据/供给已有强证据；Stage S整体、正式播放体验、实时SLA和无泄漏资源结论仍未通过。旧S6失败与历史raw原样保留，不进入Stage C。**
