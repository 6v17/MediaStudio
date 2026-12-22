# Phase 1.8.4-7C-3 / Stage S.5 / G2.1 — 阻塞终态快照验证补齐

## 0. 状态

**G2.1完成：RTUnderrunV2Verifier在所有blocking continuation的block_kind分支及供给分类之前，统一检查after_block存在、计数关系、X/Y增量、race严格False和终态state。异常统一INSTRUMENTATION_INVALID，不再形成有效SUPPLY_SHORTFALL/一般供给分类。**

- 基准HEAD `db933b0`。仅改验证器、测试、报告与新证据；README/pytest摘要更新。
- 未修改生产PCM/Worker/MLT/Reader/UI/Feeder、G2验证脚本/原始证据、分类阈值或真实时序策略。
- 未重跑真实MLT、未跑300秒、未开始Stage C/G3、未接正式播放。
- 定向：**112 passed in1.31s**；全量：**412 passed in109.90s**，无原生异常。

证据：

- [G2.1快照门槛证据](evidence/phase1847c3_s5_g21_snapshot_validation.json)：SHA-256 `58953dfd136a387723027abca285e1b47a77dc4af41cd3ae158f627678d185e4`
- G2原真实证据未改：[G2真实JSON](evidence/phase1847c3_s5_g2_real_blocking.json) SHA-256仍`95db6e51d56c59bef318c280f88f82873c7f216c2cd3e570c99abee1c7b1629f`；[G2检查索引](evidence/phase1847c3_s5_g2_checks.json)仍`71fbebaccf3744c0706b0fa566b4fdefcbcb25de1f0a98b03471e4ff5ce30a7d`。

## 1. 验证器修改：统一blocking终态门槛

`RTUnderrunV2Verifier.observe`的`short`分支中，当try为empty且存在blocking continuation时，在：

- 打开/扩展`_open_supply`
- 修改峰值gap
- 执行任何`block_kind`分支

之前统一检查：

1. `after_block is not None`；缺失→`BLOCK_AFTER_BLOCK_MISSING`。
2. Counters合法且`after_block.Y == after_block.X + after_block.B`；不满足→`BLOCK_SNAPSHOT_COUNTERS_INCONSISTENT`。
3. `after_block.X == after.X + block_returned_bytes`；否则→`BLOCK_SNAPSHOT_X_INCREMENT_INCONSISTENT`。
4. `after_block.Y >= after.Y`；否则→`BLOCK_SNAPSHOT_Y_DECREASED`。
5. `block_snapshot_race_possible is not False`→`BLOCK_SNAPSHOT_RACE_POSSIBLE`（严格布尔身份）。
6. `block_kind`与`after_block.state`合理一致：

|block_kind|允许after_block.state|
|---|---|
|bytes|streaming、source_eof|
|timeout|streaming、source_eof（仍允许继续读取，不是终态）|
|failure|failed|
|cancelled|cancelled|
|eof|completed|

不匹配→`BLOCK_TERMINAL_STATE_INCONSISTENT`。未知block_kind仍`BLOCK_KIND_INVALID`。

只有全部验证通过，才允许创建/延伸供给episode并进入原有bytes/timeout/failure/cancelled/eof分类。验证失败立即`_invalidate(...)`并return，最终INSTRUMENTATION_INVALID/passed=False。

另外：

- failure/cancelled/eof的`block_returned_bytes`必须为0；timeout的0判定保持。非零→`BLOCK_TERMINAL_RETURNED_BYTES_INVALID`或既有`TIMEOUT_RETURNED_BYTES`。
- 验证通过后才更新`_last_state=after_block`与blocking end的monotonic baseline；不再只在bytes分支处理after_block。
- 通过校验的原有bytes/timeout/failure/cancelled/eof分类与gap/timeout/early-EOF行为保持。
- `ControlledMemoryStream`测试夹具补充block_kind=failure/cancelled/eof时将模拟stream置为failed/cancelled/completed，使合法负向分类基线可生成minted Probe；它是验证模块的确定性夹具，不是生产Reader。

## 2. 回归矩阵

新测试：[`test_phase1847c3_s5_g21_block_snapshots.py`](../tests/test_phase1847c3_s5_g21_block_snapshots.py)。

### 2.1 合法终态快照通过

按bytes/timeout/failure/cancelled/eof五类分别生成真实minted Probe：

- bytes：after_block X增量等于真实block bytes、Y=X+B、state streaming；正常得到SUPPLY_SHORTFALL。
- timeout：after_block一致、state streaming；正常得到timeout SUPPLY_SHORTFALL。
- failure：after_block一致、state failed；正常得到CORE_FAILURE/`BLOCK_FAILURE`。
- cancelled：after_block一致、state cancelled；正常得到CORE_FAILURE/`BLOCK_CANCELLED`。
- eof：after_block一致、state completed；正常进入核心/early-EOF分类而非INSTRUMENTATION_INVALID。

五类合法实例5/5无instrumentation errors。

### 2.2 每类终态的五种异常变异

对五类分别覆盖：

|变异|预期INSTRUMENTATION错误|
|---|---|
|after_block缺失|`BLOCK_AFTER_BLOCK_MISSING`|
|X增量错误（X/Y同时+4保持Y=X+B，但X≠after.X+br）|`BLOCK_SNAPSHOT_X_INCREMENT_INCONSISTENT`|
|Y/B不一致（Y+4破坏Y=X+B）|`BLOCK_SNAPSHOT_COUNTERS_INCONSISTENT`|
|race标记True|`BLOCK_SNAPSHOT_RACE_POSSIBLE`|
|终态state不匹配（如failure→streaming、eof→source_eof等）|`BLOCK_TERMINAL_STATE_INCONSISTENT`|

**5类×5变异=25个异常实例**，全部：

- `final_status=INSTRUMENTATION_INVALID`、passed=False；
- 错误码匹配；
- `findings=()`——没有SUPPLY_SHORTFALL或CORE_FAILURE等其他有效分类；
- `_open_supply is None`、无pending inflight（异常不会打开供给episode）；
- ring未溢出/未drop。

`after_block.Y >= after.Y`在代码中显式检查；在非负计数和X增量正确的条件下，较低Y会使B为负而被Y=X+B检查拒绝，矩阵的Y/B不一致变异覆盖该计数完整性。

### 2.3 G2原始真实证据静态复核

未修改/未重跑G2脚本或真实流；对新门槛只读审计原JSON：

- 原G2 SHA-256仍`95db6e51…`。
- 原26个真实blocking Probe全部是block_kind=bytes、after_block.state=streaming。
- 26/26 after_block存在、Y=X+B、X=after.X+block_returned_bytes、Y>=after.Y、race_possible严格False、state允许。
- 原G2最终分类仍是6/6 FAIL_SUPPLY，不因G2.1改阈值或重写证据。

## 3. 测试结果与范围

- 新G2.1测试文件：**11 passed in0.11s**（5合法参数化＋5异常变异参数化循环覆盖25实例＋1原始证据静态审计）。
- 定向合集（S4＋G1真实Handle＋G1.1 timing＋G2 blocking＋G2.1）：**112 passed in1.31s**。
- 全量：**412 passed in109.90s**，无原生异常。
- 生产文件hash保持：
  - `pcm_stream.py`：`342cf98757dcb23becbbd1024939d6d370a9fff228c08b50fb99aeca1905aca5`
  - `pcm_stream_worker.py`：`7205b4a7052f3fa159f970853a5d11bed4e9400f2f3434a8e74c83a703dd263e`
- 未改G2脚本、原G2真实/检查JSON、300秒/StageS历史证据、P0 harness、benchmark、buffer cap/read chunk/prebuffer/priority。
- 无新真实MLT运行或性能结论；G2.1只是验证器语义补强，仍等待独立审查，不进入G3。

**G2.1完成，暂停等待独立审查。**
