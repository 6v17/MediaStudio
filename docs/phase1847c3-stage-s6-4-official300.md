# Stage S.6.4 — 唯一一次正式300秒S2验收运行结果（待独立审查）

## 0. 状态

**正式300秒S2已按批准范围运行一次，脚本exit0；硬数据/供给/前置/lifecycle/证据门全部PASS，realtime仅诊断、resource仅观察；原始JSON已独立SHA固化。等待独立审查，不自动进入Stage C或正式播放。**

- 运行起始实际HEAD：`a0371f5f9aaecb31b7c05231db5db5a0e42a4e7c`（preflight证据提交，非代码改动）；被审查S6.4代码HEAD `76f2923…`，脚本代码SHA `e754effc…`两次一致。
- 原始证据`head_before_commit=f517be0…`是脚本中保留的实现基线常量，不是运行前实际git HEAD；实际运行HEAD/脚本hash见上，原始证据未改写。
- 只运行了一次正式300秒，**没有自动重跑**；未进入Stage C、未改正式播放/WAV路径、未重新调节参数/阈值。
- 运行前official证据不存在、无并发MLT/pytest；运行后才顺序执行full测试。

交付：

- [正式300秒原始证据](evidence/phase1847c3_s6_4_300s.json)，**5,194,024 bytes**，SHA-256 `07cb05a67052fc2f0dbc88db505669ab24ca9c1b78b2db06c3ceb8a6e9d5c6eb`
- [只读离线分析](evidence/phase1847c3_s6_4_300s_analysis.json)，SHA-256 `6f9a795f2935c9e53e4c968803544efc1132ccd5dd88745cf191eef5977ae160`
- S6.4脚本SHA `e754effc58745582c910194b090c3eb7a5f47fe7ce7389f2035ea6411e48307d`；未改代码。

原始运行：

```text
python scripts/verify_phase1847c3_s6_4_300s.py --mode official300 \
  --out docs/evidence/phase1847c3_s6_4_300s.json
exit code 0
```

原始status=`official_measurement_complete_pending_independent_review`、ok=True；`preflight_only_not_acceptance=False`、`acceptance_eligible=False`。最后一项只是永不自动验收；是否通过仍需独立审查。

## 1. 最终verdict（硬门）

```text
hard_preconditions PASS
hard_data_integrity PASS
hard_supply PASS
hard_lifecycle_cleanup PASS
evidence_clock_capacity VALID
realtime DIAGNOSTIC_ONLY / POLICY_NOT_APPROVED
resource RESOURCE_OBSERVED
```

- 这些都是本次正式原始证据的记录；没有把实时诊断或资源观察写成PASS。
- 未因SHA正确/最终full抹掉任何硬事件；hard事件原始latched=[]。

## 2. t_play前置与数据/供给

t_play真实快照：

```text
delivered_at_play=96000 < expected57600000
worker_alive_at_play=True
state_at_play=streaming
buffer_at_play=96000
buffered_at_target=96000
prebuffer_target=96000
hard_preconditions_ok=True reasons=[]
```

- 正常实际预缓冲等待从handle返回551.368ms；计划在门槛通过后才创建。
- S2 Worker PID `26804`，真实Handle/Reader/BlockingProductionReaderAdapter。
- 固定G1计划：3000分配×19200B=57,600,000B；原始计划与离线重建G1 plan完全一致。
- **3000/3000 requested=returned=19200B，全`SUPPLY_OK_FULL`**；无partial/timeout/empty/provider failure。
- 无重试/合并/跳过/扩大；tick_index与execution_index均精确1..3000，credited均singleton。
- actual=consumed=delivered=57,600,000B；SHA实际=expected=`32bc4fb211c3ce76b97c7bc3b97cc58b8d56e7d65db7ca44f0a581be020bbc10`。
- plan identity before/after一致、ledger.okTrue/reasons[]、timing transactions3000/3000 true；normal rows3000、recovery rows0。
- hard supply events=[]、真实consumer Condition.wait调用=0、wait容量overflow0、非正常recovery计数0。
- 原始JSON5,194,024B≤16MiB；reads3000/3000、waits0/8192、resources575/800，cap检查全部通过。

## 3. 生产者持续重叠与buffer

- t_play时只交付96,000B（expected5.76MB），Worker alive/streaming；不是全文件预先生成。
- 之后真实Y持续增长，`positive_delivery_steps=2981`；最大观测57,600,000B。
- **首次Y==expected在tick2981，t_play+298,100.812ms**；之后19个tick消费已交付buffer尾段。
- buffer before min/max=`19200/384000B`；after min/max=`0/364800B`；peak buffer384000、discarded0。
- k1 before/after=`217600/198400`、k2=`326400/307200`，随后到k2981保持cap384000（before恰cap2979个tick）。
- 从t_play统计**2981个正向refill steps**，与2981个正交付进展吻合。
- k2982开始平滑排空；最后：
  - k2996 before/after=96000/76800
  - k2999=38400/19200
  - k3000=19200/0
- 整个300秒无hard供给事件/真实consumer等待，buffer没有在稳态中耗尽；这只描述本次窗口。

## 4. 实时诊断（不是PASS/FAIL）

3000次读取均因call_start略晚于原due而`overdue=True/catch_up_execution=True`。这不是供给欠载：

|诊断|结果|
|---|---:|
|dispatch late min/median/max|0.0391 /0.3569 /**39.1417ms**|
|dispatch late p90/p95/p99/p999/max|0.5592 /0.6002 /0.8514 /20.4735 /39.1417ms|
|dispatch late >1 /5 /10 /20ms|25 /17 /14 /3 ticks|
|read API wall min/median/max|0.0823 /0.1082 /**2.1641ms**|
|read wall p99/p999/max|0.2464 /1.2458 /2.1641ms|
|read wall >1ms / >5ms|3 /0 ticks|
|request return after due median/max|0.4742 /39.3611ms|

最大dispatch迟到tick1461=39.1417ms，read wall该tick0.2194ms，before/after=384000/364800B、returned19200、consumer waits0。tick55=28.0493ms、tick2631=20.4735ms同样当时buffer cap、full无等待。

- 没有批准实时预算，不判realtime PASS。毫秒迟到是调度/服务诊断；未导致shortfall。
- 没有shortage Condition.wait；纯wall-only/null规则本次无真实consumer wait可归因，未估造。
- 不套旧S6 WAKE统计，不把旧结果改判。

## 5. 生命周期与清理

core=`completed/completed`，delivered=consumed=expected、discarded0、peak buffer384000；Worker rc0、consumer_run_rc0/stop_calledTrue、worker_cleanup_verified、lease_cleanup_ok。

cleanup：handle closed、reader_aliveFalse、coord_aliveFalse、worker rc0、lease不存在、无PCMReader/Coord线程残留、observer restoredTrue。3000 timing transaction partitions全有效，observer/evidence有界无overflow。

## 6. 资源观察（无阈值/非泄漏证明）

0.5s `ProcessResourceSampler`：575 samples，其中Worker alive571，resource overflow0；lastalive offset298,613.806ms，之后样本worker退出码0。原始全部samples在raw JSON，分析JSON含窗口统计/快照。

Worker summary：

- CPU累计delta **75.453125s** / observed wall298.563s = **25.272% one-core平均**。
- RSS first3.164MiB；sampled peak**213.852MiB**（约t+173.1s）；OS peak working set last alive**215.582MiB**；sampled lastalive**184.91MiB**。
- threads max**128**（约t+33.8s）；handles max**29,934**（约t+293.8s）。

窗口（MiB/线程/handles为采样min~max；窗口内median可供趋势）：

|窗口|samples|Worker RSS min/median/max|threads min~max|handles min~max|
|---|---:|---|---|---|
|0–5s|10|3.164 /188.018 /189.281|1~61|28~28636|
|5–30s|47|188.027 /198.316 /205.105|64~112|27747~29199|
|30–60s|57|205.793 /208.43 /212.227|123~128|27950~29582|
|60–120s|116|208.664 /209.604 /211.816|120~125|28948~29678|
|120–180s|114|208.711 /210.074 /213.852|117~124|28742~29754|
|180–240s|115|210.004 /211.168 /213.707|117~122|28556~29850|
|240–270s|57|210.266 /210.812 /213.18|117~122|28921~29886|
|270–298.6s alive|55|184.91 /211.758 /213.223|81~122|11130~29934|

代表性快照：

```text
t+1.10s   cpu1.96875  rss184.105 threads56  handles28636
t+30.08s  cpu9.015625 rss205.793 threads123 handles29548
t+60.13s  cpu16.75    rss209.934 threads120 handles29582
t+120s    cpu31.156   rss209.621 threads120 handles29678
t+180s    cpu46.25    rss211.164 threads117 handles29743
t+240s    cpu61.0     rss210.531 threads117 handles29208
t+270s    cpu67.719   rss211.457 threads117 handles29898
t+284.8s  cpu71.406   rss212.566 threads122 handles29786
t+294.9s  cpu74.625   rss193.715 threads117 handles29934
t+298.1s  cpu75.422   rss194.004 threads117 handles27231
```

- 观察：启动约前30秒快速升温后，Worker RSS/线程/handle整体高平台并缓慢漂移；采样RSS/cpu在临近结束及清理阶段下降。约60秒到285秒RSS多在约209–214MiB，不是持续单调上升贯穿全窗；threads到128峰值后大致117–125；handles峰值接近结束，随后清理下降。
- CPU累计随真实工作增长；这些是**资源观察**，未预注册阈值，不判资源PASS/不称无泄漏/不归因测量成本之外因果。
- Host测量进程RSS start26.824→sampled peak36.742→end33.934MiB；cpu delta9.46875s/300.578s=3.15%。Host包含本验证脚本、observer、3000rows和资源samples，不是纯验证层开销。

## 7. 运行后测试与未做事项

- 正式测量结束后才跑全量Python：**533 passed in132.56s**，exit0，无原生异常；日志`.cache/pytest-phase1847c3-s6-4-official300-full.log`。
- 本轮只运行一次正式300秒；没有重跑求绿、没有改代码/阈值、没有修改旧证据、没有Stage C/正式播放集成。
- 旧S6失败仍保留；G1/G2/G2.1/G2.2及G2.2短测范围不升级。
- **本报告只提供正式300秒原始结果供独立审查；不自行宣布Stage S整体或正式播放体验通过。**
