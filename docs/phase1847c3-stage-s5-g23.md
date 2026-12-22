# Phase 1.8.4-7C-3 / Stage S.5 / G2.3 — block bytes返回量上界

## 0. 状态

**G2.3完成：`block_kind=bytes`现要求`block_returned_bytes`为严格int且`0 < br <= requested_bytes`；超请求量的自洽伪快照在打开supply episode前即被拒绝。准备暂停，等待对整个G2验证边界的集中复审。**

- 基准HEAD `664c932`。仅修改验证器、新测试、报告/新证据、README及pytest摘要。
- 未重跑真实MLT；G2/G2.1/G2.2原证据未改。
- 未改生产PCM/Worker/MLT/Reader/UI/Feeder、P0 harness、benchmark、buffer/read chunk/prebuffer/priority/scheduling或阈值。
- 未跑300秒、未开始Stage C/G3、未接正式播放/门禁。
- 定向：**123 passed in1.42s**；全量：**423 passed in109.59s**，无原生异常。

证据：

- [G2.3上界证据](evidence/phase1847c3_s5_g23_block_return_ceiling.json)：SHA-256 `0517f7c97ba9c4e85ec67288b9c26810677d95005672689be1739df1d2fb7612`
- 保留原证据：G2真实`95db6e51…`；G2.1 `58953dfd…`；G2.2 `ab99e28d…`。

## 1. 修复

G2.2已把返回量语义检查前移到开supply episode之前，但bytes只检查了正数。G2.3将同一门槛收紧为：

```python
if p.block_kind == "bytes":
    if type(br) is not int or br <= 0 or br > p.requested_bytes:
        self._invalidate("BLOCK_RETURN_BYTES_INVALID"); return
```

错误码仍`BLOCK_RETURN_BYTES_INVALID`。位置仍在G2.1 after_block/state/race验证之后、任何`_open_supply_event`/峰值gap更新/`_last_state`更新及block_kind分类之前。

- `br == requested_bytes`：合法full blocked return，保持通过；
- `0 < br < requested_bytes`：合法blocked partial，保持通过（G2真实6400/32768证据仍满足）；
- `br <= 0`或`br > requested_bytes`：立即INVALID；
- 非bytes终态的零返回要求不变。

## 2. 自洽超请求量负向测试

新测试：[`test_phase1847c3_s5_g23_block_return_ceiling.py`](../tests/test_phase1847c3_s5_g23_block_return_ceiling.py)。

实例：

- `block_kind=bytes`，`requested_bytes=19200`；
- 声明`block_returned_bytes=19204`，超过请求4字节；
- after=`96000/96000/0/streaming`；
- forged after_block=`115204/115204/0/streaming`；
  - `after_block.Y == after_block.X + after_block.B`成立；
  - `after_block.X == after.X + block_returned_bytes`成立；
  - `after_block.Y >= after.Y`成立；
  - race严格False、state=streaming允许、Probe attested。

因此G2.1/G2.2所有前序检查均自洽通过，确实由G2.3的请求上界检查拒绝：

- `observe()`后立即`_open_supply is None`、`_pending_inflight False`、`_findings == []`；
- instrumentation_errors仅`BLOCK_RETURN_BYTES_INVALID`；
- finish为`INSTRUMENTATION_INVALID`、passed=False、`findings == ()`；
- 无SUPPLY_SHORTFALL/CORE_FAILURE残留，无open episode；
- ring dropped0、overflowFalse，ring仍有demand事件。

## 3. 回归与范围

- G2.3新测试：**1 passed in0.10s**。
- 定向合集（S4＋G1＋G1.1＋G2＋G2.1＋G2.2＋G2.3）：**123 passed in1.42s**。
- 全量：**423 passed in109.59s**。
- G2/G2.1/G2.2原证据hash保持，无真实MLT重跑。
- 生产hash保持：
  - `pcm_stream.py`：`342cf98757dcb23becbbd1024939d6d370a9fff228c08b50fb99aeca1905aca5`
  - `pcm_stream_worker.py`：`7205b4a7052f3fa159f970853a5d11bed4e9400f2f3434a8e74c83a703dd263e`
- `underrun_v2.py`最终SHA-256：`9c225f006289ee1cbb214c3876466fd769c54af8ca50f1fe6d263cc823796770`。

**G2.3完成。之后暂停，等待对整个G2验证边界的独立复审；不自动进入G3。**
