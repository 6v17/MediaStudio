# Phase 1.8.4-7C-3 / Stage S.5 / G2.2 — block_returned_bytes语义校验前移

## 0. 状态

**G2.2完成：`block_returned_bytes`与`block_kind`的一致性检查已前移到任何`_open_supply_event`、峰值gap更新、状态更新及供给/核心分类之前。非法返回量不再遗留supply episode或pending finding。**

- 基准HEAD `9422b09`。只改验证器、测试、报告/新证据、README及pytest摘要。
- 未重跑真实MLT；G2原真实证据与G2.1原证据不动。
- 未修改生产PCM/Worker/MLT/Reader/UI/Feeder、P0 harness、benchmark、buffer/read chunk/prebuffer/priority/scheduling或分类阈值。
- 未跑300秒、未开始Stage C/G3、未接正式播放/门禁。
- 定向：**122 passed in1.36s**；全量：**422 passed in110.25s**，无原生异常。

证据：

- [G2.2返回量边界证据](evidence/phase1847c3_s5_g22_block_return_validation.json)：SHA-256 `ab99e28d74e5d34779d5e0586cf7321b6dbd514b6e7181aeebd83248a152226c`
- 保留未改：[G2真实证据](evidence/phase1847c3_s5_g2_real_blocking.json) `95db6e51…`；[G2检查索引](evidence/phase1847c3_s5_g2_checks.json) `71fbebac…`；[G2.1证据](evidence/phase1847c3_s5_g21_snapshot_validation.json) `58953dfd…`。

## 1. 修复前问题与修改

G2.1先确认after_block/state/race，然后错误地先`_open_supply_event()`，之后才检查：

- bytes必须返回>0；
- timeout/failure/cancelled/eof必须返回0。

因此结构合法、after_block自洽但返回量非法的Probe会先打开episode，再INVALID；finish可能追加pending supply finding。

G2.2在**G2.1快照/state/race全部通过后、`_open_supply_event`/峰值gap更新/`_last_state`更新及block_kind分类之前**加入：

```python
br = p.block_returned_bytes
if p.block_kind == "bytes":
    if type(br) is not int or br <= 0: invalidate("BLOCK_RETURN_BYTES_INVALID"); return
elif p.block_kind == "timeout":
    if br != 0: invalidate("TIMEOUT_RETURNED_BYTES"); return
elif br != 0:
    invalidate("BLOCK_TERMINAL_RETURNED_BYTES_INVALID"); return
```

原分支内重复的返回量检查已移除，通过校验后的bytes/timeout/failure/cancelled/eof分类与gap/timeout/early-EOF行为保持。

错误对应：

|block_kind|要求|非法时错误|
|---|---|---|
|bytes|严格int >0|`BLOCK_RETURN_BYTES_INVALID`|
|timeout|==0|`TIMEOUT_RETURNED_BYTES`|
|failure/cancelled/eof|==0|`BLOCK_TERMINAL_RETURNED_BYTES_INVALID`|

非法立即return；不会打开/扩展supply episode，不会修改findings，最终为INSTRUMENTATION_INVALID。

## 2. G2.2测试

新测试：[`test_phase1847c3_s5_g22_block_return_validation.py`](../tests/test_phase1847c3_s5_g22_block_return_validation.py)。

10个实例覆盖五类终态：

|kind|非法block_returned_bytes|预期error|
|---|---|---|
|bytes|0、-4|BLOCK_RETURN_BYTES_INVALID|
|timeout|4、-4|TIMEOUT_RETURNED_BYTES|
|failure|4、-4|BLOCK_TERMINAL_RETURNED_BYTES_INVALID|
|cancelled|4、-4|BLOCK_TERMINAL_RETURNED_BYTES_INVALID|
|eof|4、-4|BLOCK_TERMINAL_RETURNED_BYTES_INVALID|

为避免被G2.1快照检查先拒绝，测试用可信测试private issuer重发变异Probe，并让after_block与新声明的block_returned_bytes保持**计数自洽**：

- bytes0：after_block counters等于after，无假增量；
- bytes-4：X=after.X-4、Y=after.Y、B=after.B+4；
- 非bytes +4：X=after.X+4、Y=after.Y+4、B不变；
- 非bytes -4：X=after.X-4、Y=after.Y、B=after.B+4；
- 全部满足Y=X+B、X=after.X+declared br、Y>=after.Y，race=False，state合法。

因此确实走到G2.2返回量语义门槛，而不是被G2.1其他检查遮蔽。

每个实例验证：

- `v.observe(bad)`后立即：`_open_supply is None`、`_pending_inflight is False`、`_findings == []`、instrumentation_errors恰为对应错误；
- `finish()`：INSTRUMENTATION_INVALID、passed=False、errors只含对应错误；
- `findings == ()`，无SUPPLY_SHORTFALL/CORE_FAILURE，没有pending supply finding；
- finish后`_open_supply`仍None；
- ring含demand事件、dropped0、overflowFalse。

10/10通过。

## 3. 回归与范围

- 新G2.2测试：**10 passed in0.11s**。
- 定向合集（S4＋G1 real handle＋G1.1 timing＋G2 blocking＋G2.1 snapshots＋G2.2）：**122 passed in1.36s**。
- 全量：**422 passed in110.25s**。
- G2/G2.1原有证据与原始真实MLT结果不改；没有重跑真实MLT。
- 生产hash保持：
  - `pcm_stream.py`：`342cf98757dcb23becbbd1024939d6d370a9fff228c08b50fb99aeca1905aca5`
  - `pcm_stream_worker.py`：`7205b4a7052f3fa159f970853a5d11bed4e9400f2f3434a8e74c83a703dd263e`
- `underrun_v2.py`最终SHA-256：`3b127c5fedf040b099cd0080a4bf6974da5c0a7fa5c9524a90e93a99ab4d9dfd`。

**G2.2完成，暂停等待独立审查，不进入G3。**
