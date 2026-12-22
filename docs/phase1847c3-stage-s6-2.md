# Phase 1.8.4-7C-3 / Stage S.6.2 + S.6.2.1 + S.6.2.2 — PCM 实时供给验收语义设计

## 0. 设计审查结论

**本轮只设计，不实现、不运行MLT、不重跑300秒。**

- 原S.6.2设计基准HEAD `6e56ea11294e3ac909929303edb4edb4d7a8000a`；S.6.2.1仅修正本文档的固定sample deadline定义，基于HEAD `e92c08543511990b144c1edcb527f8fe1dfeb306`，只修改本文档与README索引，不改代码/测试、不运行MLT/测试/300秒。
- S.6.2.2仅澄清读取服务时间与上游等待边界，基于HEAD `37a9abecf3a0c436575490038dece05fd94a5d9e`；仍只改本文档/README，未改代码/测试/证据，未运行MLT/测试/300秒。
- 只新增本设计报告并更新README；未改验证器/生产/测试/阈值/buffer/chunk/priority/正式播放链路。
- 新语义采用三个独立维度：**数据完整性、供给能力、消费实时性**；另设证据有效性与清理卫生为不可绕过的门。
- **固定tick deadline不可被实际唤醒改写；固定sample deadline只由计划累计目标`C_k`定义，不可被实际消费`X`、返回/交付或buffer改写。** 派发迟到、读取服务耗时、上游等待、最后sample媒体期限分开记录。Missed tick逐个保留原deadline和原`C_k`；不得把多个tick欠发合并成大request并挂到较晚deadline来掩盖迟到，也不得因前序实际消费落后移动后续计划deadline。
- **只有实际上游不可用导致的empty/partial/timeout/early EOF/blocking wait才是供给证据。** 真实阻塞等待即使最终full、真实partial/timeout即使最终补齐，都属于硬供给事件，不能降成advisory。正常微秒读取服务、buffer headroom偏低但full立即返回不是供给不足。
- 正常微秒服务不再自动触发硬“播放欠载”。它属于消费实时性的timing诊断；实时性硬失败必须依赖预先独立验证的播放预算/期限，不是任意正credit deficit。无有效预算时实时性为**不确定**，不能自行判PASS。
- **`try_completed_ns`是初始nonblocking snapshot+try的完成边界，不是整个逻辑读取完成。** 真实blocking continuation的等待、后续读取、after_block重取锁/snapshot与返回finalization都发生在其后；不得拿`try_completed-lock_acquired`当整个read不含wait的服务时长。读取各阶段必须不重叠地分解，`upstream_wait_ns`只来自实际Condition.wait观测区间；归因不清标记INDETERMINATE。
- 历史S6原证据、原3000 WAKE、原`NOT_PASS_CONSUMER`和旧Stage S失败记录**全部不改写**。新规则没有追溯改判历史S6为PASS的权限。
- CPU/RSS原因仍未确认。后续配对测量设计见§7，本轮不做性能实验或归因。

## 1. 时间模型

### 1.1 四类时间量

|名称（未来schema建议）|定义|用途|禁止|
|---|---|---|---|
|`tick_due_ns` / `dispatch_deadline_ns`|固定计划第k个tick的`t_play+tick_index*tick_ns`|派发迟到基线，不可变|不得用唤醒后的now、实际request bytes或服务完成时间重算|
|`call_start_late_ns`|`call_start_ns - tick_due_ns`，允许≥0；早到可记录负值诊断|调度/唤醒迟到|不得与正常读取服务时长混成一个数|
|`upstream_wait_ns`|只取已绑定的实际Condition.wait wrapper区间之和（且须验证因buffer不足进入）；精确边界见§1.5.3|供给阻塞证据|不得用public API/read总wall或残差推算；归因不清为INDETERMINATE/null|
|各阶段service耗时|按§1.5拆成初始RLock取得、初始nonblocking try/copy、finalize、blocking continuation非wait、after-block重取锁/snapshot、return/observer等独立桶|区分正常服务/锁/调度/finalization成本|不得合成一个“try_duration”声称whole-read service不含wait|
|`last_sample_due_ns`|该逻辑分配最后PCM sample的固定媒体计划时刻，由计划累计目标`C_k`定义，见§1.3|该请求内容最晚应在何时可消费/完成，用于实时性credit|不得拿它当tick派发deadline；不得用实际消费`X`、实际返回/交付、唤醒或完成时间算|

已消费媒体时间`consumed*1e9/BPS`是**进度**，不是deadline。`planned(t)=floor(max(0,t-t_play)*BPS/1e9)`也是进度上界，不是某次派发的期限。

### 1.2 固定tick与逻辑分配

第k个tick创建不可变逻辑分配：

```text
A_k = (tick_index=k, tick_due_ns=D_k=t_play+k*T,
       nominal_bytes=B_k, cumulative_target=C_k=sum_{j<=k} B_j)
```

对正常固定tick，`T=100ms`、rate=192000B/s，`B_k=19200`，最后不足一个名义量则取剩余；累计目标和expected精确对齐。`B_k`是计划量，不是按实际唤醒后`planned(now)-consumed`临时算出的catch-up量。

**计划量与实际观测必须用不同符号、不同数据来源：**

|符号|含义|由什么决定/可否回写|
|---|---|---|
|`C_k`|逻辑分配A_k的计划累计目标bytes，`sum(j<=k)B_j`|只由不可变计划B序列决定；不读实际消费/交付/buffer/wake/service|
|`B_k`|第k个逻辑分配的名义计划bytes|固定计划分配；注意与buffer水位不是同一量|
|`R_k`|第k次实际读取尝试返回的bytes|实际观测；只用于归属/供给结果/消费更新，不回写计划期限|
|`X(t)`|实际累计已消费bytes（消费进度，例如Probe的X before/after）|实际观测；只用于进度、credit、欠账、恢复|
|`Y(t)`|实际累计已交付bytes（生产端已交付累计，例如Probe的Y before/after）|实际观测；用于完整性/进度，不改计划|
|`B_buf(t)`|当前buffer可用bytes（快照/水位/Probe的B before/after）|实际观测；用于供给/容量，不决定计划期限|

`C_k`不是实际累计消费`X`，不是实际累计交付`Y`，也不是当前buffer `B_buf`或本次返回`R_k`。实际消费落后/超前、交付速度、buffer多少、实际request取整都只作观测，不改变`D_k`、`C_k`或`last_sample_due_ns`。

```text
简化边界（完整不重叠分区见§1.5）：
call_start  lock_before  lock_acquired  try_completed  release_boundary  ... adapter_return  caller_return  observe_start..end
    |----------|------------|--------------|---------------|                    |               |             |
    |<--------------- non-overlap phases; see§1.5 table ---------------------->|               |             |

仅初始try为空且走blocking continuation时，try_completed之后另行发生：
release_boundary ... blocking_start  [predicate ... Condition.wait ... return ...]  blocking_end ... after_block ... adapter_return
```

- `call_start - D_k`是tick派发迟到，不等于后续service。
- `try_completed`是初始nonblocking snapshot+try完成，不是整个逻辑读取完成；其后的Condition.wait/continuation/finalization/observe按§1.5逐段归属。
- 只有实际Condition.wait wrapper区间且已验证因buffer不足进入才计`upstream_wait_ns`，并与timeout预算、结果字节数一起判供给；public API外壳不是wait。
- timeout是调用方给的等待上限；它本身不是“正常服务时长”。超时是否供给事件取决于当时buffer/结果与实际等待原因，见§3。

### 1.3 `last_sample_due_ns`单独定义

逻辑分配A_k的计划累计目标字节为`C_k=sum(j<=k)B_j`。该分配最后PCM sample的固定计划deadline是：

```text
last_sample_due_ns(C_k) = t_play + ceil(C_k*1e9/BPS)
C_k = sum(B_j, j <= k)
```

**禁止**在计划deadline中使用实际`consumed`/`X`、实际返回`R_k`、实际累计交付`Y`、buffer水位、实际唤醒时刻或服务完成时刻。`C_k`只由逻辑计划B序列累加，run开始时/分配创建时即固定，不能由任何实际观测重新计算。实际消费量`X`只进入消费进度、credit、欠账、恢复和实时性判定。

当`B_k=rate*T`且计划对齐时，`last_sample_due_ns(C_k)`通常等于D_k，但二者语义不同，必须分字段保存。实际request若因协议/对齐有少量取整，`nominal_bytes`、actual `requested_bytes`、实际`R_k`都要原样记录；禁止用actual bytes回写tick_due或last_sample_due。即使前序tick实际消费落后、交付不足、buffer偏低，当前及后续tick的`C_k`和`last_sample_due_ns(C_k)`仍是原计划值。

若未来物理读取允许合并catch-up，也必须保存每个逻辑子分配各自的原始`C_k`、`tick_due_ns`、`last_sample_due_ns(C_k)`和`nominal_bytes`；不得用实际累计`X`、本次返回总量、后一个子分配的较大期限替代任一子分配的原期限。catch-up只改变实际处理时机/归属，不重算计划目标。

### 1.4 S.6.2.1反例：前序tick只消费部分，下一tick deadline不移动

设`T=100ms`、`BPS=192000B/s`、每tick名义`B_k=19200B`、`t_play=0`：

|逻辑分配|计划累计目标`C_k`|固定tick due`D_k`|固定sample deadline`last_sample_due_ns(C_k)`|
|---|---:|---:|---:|
|A1|`C_1=19200`|100ms|`ceil(19200*1e9/192000)=100ms`|
|A2|`C_2=38400`|200ms|`ceil(38400*1e9/192000)=200ms`|
|A3|`C_3=57600`|300ms|`ceil(57600*1e9/192000)=300ms`|

假设A1在100ms按时派发，计划请求19200B，但实际读取只返回partial `R_1=9600B`，实际累计消费因此只有`X=9600B`（落后于计划19200B）。该partial按§3仍是供给硬事件，不能因本时间反例降级。到A2时计划累计目标仍为38400B，实际`X=9600B`:

- **正确固定deadline**：`C_2`仍是原计划38400B，`last_sample_due_ns(A2)=t_play+ceil(38400*1e9/192000)=200ms`。实际只消费9600B不进入公式；A2仍是200ms到期且已经/将迟到，不能用“实际进度落后”把计划截止时间提前或推后。
- 若错误地用实际消费量加计划`B_2`（实际9600+计划19200=28800B），会算成`t_play+150ms`；这把sample deadline随实际消费落后移动了−50ms，丢失了“原计划200ms”的语义，**已删除，不允许**。
- 若错误地用实际返回/累计交付或buffer填充量代替`C_2`，同样可能得到150ms、超过200ms或其他任意值；这些实际观测只用于供给/进度/credit，不是计划deadline。
- A3仍为`C_3=57600B→300ms`；无论A1/A2实际消费多少、是否missed、是否已catch-up、buffer是否满，计划期限都不变。实际`X`与其差用于计算欠账/是否恢复，不能用于重定义欠账的到期时刻。

### 1.5 读取服务与上游等待边界（S.6.2.2）

#### 1.5.1 现有字段的真实采样语义

以下按当前验证模块代码/历史G2证据只读核对；本轮不修改这些代码或旧raw：

|字段（现有）|真实含义|不能当作|
|---|---|---|
|`lock_before_ns`|初始获取真实Condition RLock前采样|不是service开始后某阶段|
|`lock_acquired_ns`|初始`with cv`内已获得锁后采样，随后才before snapshot/try|不是读取完成|
|`try_completed_ns`|**初始nonblocking snapshot+try已完成**时采样：before snapshot、`try_read_chunk(max_bytes)`（full/partial可能含buffer拷贝）、after snapshot之后；仍在初始锁内|**不是整个逻辑read完成**；对BlockingAdapter的empty→continuation不代表blocking读取完成；也不包含release/finalization/observe|
|`lock_release_boundary_before_exit_ns`|`try_completed`后采样owner等布尔值、仍拥有RLock、即将退出with前；不是实际释锁后时间戳|不是实际锁已释放或wakeup时间|
|`blocking_start_ns`|初始try返回empty且退出初始with/返回adapter后，在调用public `reader.read_chunk(...)`前采样的public API边界|不是第一次实际Condition.wait进入时刻|
|`blocking_end_ns`|public `reader.read_chunk`返回或抛异常后、after_block重取锁前的public API边界|不是Condition.wait返回时刻；不是完整logical return|
|`BlockingReadResult.call_return_ns`（adapter return）|blocking结果经after_block重取锁/snapshot/Probe签发后、adapter返回前采样|不是caller观察到返回的时刻；历史S6/G3驱动另采external caller return|
|external `call_return_ns`（driver）|调用adapter返回后由driver采样的caller边界；G2实际例比adapter return晚7400ns|不等同初始try完成；不包含其后`observe`|
|`observe_ns`/future `observe_start_ns`→`observe_end_ns`|adapter返回且释放锁后，driver调用`RTUnderrunV2Verifier.observe(p)`的wall区间；包含校验、finding/ring处理和finalization|不是读取服务或MLT上游等待；不能从read总耗时残差猜|

因此：

- `try_completed-lock_acquired`在现有命名下只能称**初始nonblocking snapshot+try阶段**`initial_try_phase_ns`，它不是“整个read不含upstream wait的服务时长”。即使是immediate full/partial，它也发生在release boundary、adapter return和observer之前。
- 发生真实Condition.wait时，实际等待在`try_completed`之后很久才开始；历史G2真实例中`try_completed`后约244.9ms的Condition.wait完全不在该差内（§1.5.4）。
- 历史finding/raw里的`try_duration_ns=try_completed-lock_acquired`不改写，只保留legacy语义；新schema建议另名`initial_try_phase_ns`或`initial_try_completed_ns`，禁止用它代表whole-read service。

#### 1.5.2 未来schema的非重叠区间

同一clock、整数ns、非逆序；`t0=call_start_ns`是driver进入adapter调用前，`t11=caller_return_ns`是driver观察到adapter返回后。Blocking continuation路径未来建议显式采样：

```text
t0  call_start_ns                     driver before adapter call
t1  lock_before_ns                    before initial cv acquire
t2  lock_acquired_ns                  inside initial cv, after acquire
t3  initial_try_completed_ns          after before snapshot + initial try/copy + after snapshot
t4  release_boundary_before_exit_ns   still owns initial lock, after t3 owner checks
t5  blocking_start_ns                 after initial try exits, before public read_chunk
    w1s..w1e, w2s..w2e ...             actual Condition.wait wrapper intervals inside [t5,t6]
t6  blocking_end_ns                   after public read_chunk returns/raises
t7  after_block_lock_before_ns        new: before reacquiring cv for after_block
t8  after_block_lock_acquired_ns      new: inside reacquired cv
t9  after_block_snapshot_completed_ns new: after snapshot/counter validation sampling
t10 adapter_return_ns                 BlockingReadResult boundary before adapter return
t11 caller_return_ns                  driver immediately after adapter returns
t12 observe_start_ns                  new: immediately before verifier.observe
t13 observe_end_ns                    new: immediately after verifier.observe
t14 driver_finalized_ns               new: after bounded read-summary/finalization and ready for next scheduler action
```

`t3`是legacy `try_completed_ns`的明确化名称；`t10`对应现有adapter return语义。`t7..t9,t12..t14`是未来实现新增采样点，本轮只设计。Immediate full/partial/failure/cancelled/eof不进入blocking continuation，`t5..t9`不存在/为null，不伪造零等待样本；其从`t4`到`t10`只记合并的`immediate_exit_and_return_finalization_ns`，不能拆猜。

Blocking continuation总事务`t14-t0`的唯一非重叠分区：

|区间|名称|含义|
|---|---|---|
|`t0→t1`|`call_dispatch_pre_lock_ns`|driver进入adapter至采样lock_before，Python调用/前处理|
|`t1→t2`|`lock_acquisition_ns`|初始RLock获取wall；可能是未争用acquire+Python开销，不能自动称contention或MLT等待|
|`t2→t3`|`initial_try_phase_ns`|before snapshot+nonblocking try/可能buffer拷贝+after snapshot+Python/时钟工作|
|`t3→t4`|`initial_try_finalize_ns`|try后owner检查/release boundary采样，锁仍持有|
|`t4→t5`|`initial_exit_to_block_start_ns`|实际释放/退出with、返回try_read、进入blocking public调用；不是上游等待|
|`t5→t6`|`blocking_public_api_interval_ns`|public read_chunk wall粗外壳；再拆成下面F1+F2|
|F1=Σ(`w_i.end−w_i.start`)|`validated_upstream_wait_ns`|**唯一可作`upstream_wait_ns`来源**：实际Condition.wait wrapper进入/返回区间；须验证等待因buffer数据不足；不含wait调用之间间隔|
|F2=`(t6−t5)−F1`|`blocking_continuation_other_service_ns`|blocking API外壳内wait之外的predicate检查、wait调用进入前/返回后Python、等待之间间隔、拷贝/返回实际bytes、异常/超时处理、时钟/记账等；不是MLT等待。wait内已发生的锁重取属于F1，不重复计|
|`t6→t7`|`post_read_lock_approach_ns`|public read返回后至准备重取after_block锁；含adapter Python处理|
|`t7→t8`|`post_read_lock_acquisition_ns`|重取after_block锁的wall；锁竞争/调度归此，不是MLT上游等待|
|`t8→t9`|`after_block_snapshot_service_ns`|after_block计数snapshot/校验等|
|`t9→t10`|`after_block_finalize_to_adapter_return_ns`|Probe构造/owner检查/释放锁/结果构造至adapter return边界|
|`t10→t11`|`adapter_return_to_caller_ns`|Python返回/调用方观察到返回开销|
|`t11→t12`|`pre_observer_driver_ns`|返回后driver检查/读取buffer水位等准备|
|`t12→t13`|`observer_ns`|verifier.observe校验/finding/ring/finalization，独立开销|
|`t13→t14`|`post_observer_driver_finalization_ns`|有界读摘要追加、统计/状态更新、准备下一次调度；不能算read或upstream|

对唯一blocking路径：

```text
t14 - t0 = (t1-t0)+(t2-t1)+(t3-t2)+(t4-t3)+(t5-t4)
           + (t6-t5)+(t10-t6)+(t11-t10)
           +(t12-t11)+(t13-t12)+(t14-t13)
```

其中`t6-t5 = F1 + F2`，`t10-t6 = (t7-t6)+(t8-t7)+(t9-t8)+(t10-t9)`；每一段只归属一个桶，无重叠、无重复。`t6→t10`可合并报告，但只在没有细分边界时整段归post-read finalization，不能把其中锁等待归MLT。Run级`v.finish()`/cleanup等`run_finalization`另计时，不属于单次read事务。

#### 1.5.3 `upstream_wait_ns`硬边界

1. **只来自实际等待区间**：必须安装实际Condition.wait wrapper（同线程、同reader、每call进入/返回一对），保存每个`[entered_ns,returned_ns]`；同一调用嵌套在内且按时间排序不重叠，单线程依次发生，union为和。不得从`call_return-call_start`、`blocking_end-blocking_start`、总PCM时长或未解释残差推一个“等待时间”。
2. **原因验证**：wait实际是在reader因buffer不足需要数据时进入，且在真实timeout内；wrapper区间同时记录thread/reader/identity/timeout/predicate证据，能绑定到该逻辑读取。只有这样的wait才可标`upstream_wait_ns`。wait内包含Python/OS被调度唤醒/锁重取wall，它不是“MLT纯CPU/处理时长”或纯producer latency；它确认的是consumer在该区间等待上游数据可用，责任时长不能再细分归给MLT或OS除非另有证据。
3. **不能冒充**：初始RLock获取（B）、after_block重取锁（t7→t8）、Python调度/GC、普通buffer拷贝/try（C）、wait外循环/拷贝/异常处理（F2）、Probe/finalization（D/E/G/H/J/L）和observer（K）都不是`upstream_wait_ns`。其中任何长耗时只进自己的桶；是否影响实时性由预算/credit评估。
4. **无法区分则INDETERMINATE**：未安装/未记录/记录丢/跨线程或reader不匹配/wait期间原因未验证/wrapper边界不包含在[t5,t6]/时间逆序或区间重叠/只有public API总时长可用，都不能可靠拆出upstream wait。输出`WAIT_ATTRIBUTION_INDETERMINATE`；`upstream_wait_ns=null`，不得写0伪装无等待，也不得把整个blocking API标成wait。供给维度也不会因“不清楚”自动变OK或自动硬FAIL；按E/归因不确定处理。
5. **真实blocking是供给硬证据**：一旦可靠确认有实际Condition.wait因buffer不足进入，即使之后full返回，也按§3`SUPPLY_BLOCKING_WAIT_FULL`硬事件，不因wait时长短或实时容差降advisory。无实际wait的微秒service仍非供给事件。S6历史全immediate full没有blocking wait；G2有真实blocking但旧raw未全面细分，保留legacy。
6. **observer/finalization**：`observe_ns`和driver后续finalization可在读返回后产生CPU/调度成本并影响下一个tick的dispatch_late/credit，但不能计入当前read service或upstream wait，也不能用作MLT供给不足证据。若影响下一tick，按下一tick消费实时性维度度量。

#### 1.5.4 真实blocking wait数值例：历史G2真实Probe，不修改证据

来源：[G2真实blocking证据](evidence/phase1847c3_s5_g2_real_blocking.json)，`modes[0].probes[0]`（legacy只读；真实Condition.wait wrapper有一条记录，实际读取返回bytes）。下列时间戳全部同一perf候选clock，ns；这是旧Probe可用字段的实测分解，不是假想等待：

|边界/区间|时间戳ns|段长ns|桶|
|---|---:|---:|---|
|t0 call_start|65196391461300|—|—|
|t1 lock_before|65196391466900|5600|A call pre-lock dispatch|
|t2 lock_acquired|65196391467800|900|B initial lock acquisition wall|
|t3 try_completed|65196391485900|18100|C **仅初始nonblocking try阶段**|
|t4 release boundary|65196391486100|200|D initial try finalize|
|t5 blocking_start|65196391502400|16300|E exit/dispatch to blocking public API|
|w1 entered|65196391506900|4500|F2 wait前predicate/public API非wait|
|w1 returned|65196636395100|244888200|**F1实际Condition.wait区间**|
|t6 blocking_end|65196636431100|36000|F2 wait返回后public API非wait（复制/返回/异常处理等）|
|t10 adapter_return|65196636479700|48600|G after_block重取锁/snapshot/Probe签发/释放至adapter return合并（legacy无更细边界，不猜细分）|
|t11 caller_return|65196636487100|7400|H adapter返回至caller观察|

校验：

```text
F  = t6-t5 = 244,928,700ns
F1 = wait returned-entered = 244,888,200ns（=旧evidence的duration_ns）
F2 = F-F1 = 40,500ns
读取总wall（caller return-call_start）=
5600+900+18100+200+16300+244888200+40500+48600+7400
= 245,025,800ns = 旧Probe read_duration_ns exact
```

- `initial_try_phase=18,100ns`仅是初始try，同一真实逻辑读取的wait为244,888,200ns；两者相差四个数量级，说明把try差当whole read服务会漏掉真实244ms等待及其后finalization。
- `upstream_wait_ns`只能取F1=244,888,200ns；若误用blocking外壳F=244,928,700ns会多算40,500ns非wait；若用read总wall245,025,800ns会多算137,600ns（A/B/C/D/E/F2/G/H相加）。读取总wall减wait=137,600ns包含调度/锁/拷贝/finalization，不能称纯service或MLT等待。
- `F1`是真实Condition.wait wrapper区间，包含OS/Python调度/锁重取wall；不把它全归因MLT处理耗时。确认消费者因buffer空进入等待，按供给硬事件处理。
- 旧G2 per-Probe没有observer_start/end或t7..t9细分，因此示例总wall到caller return为止；observer/post-observer未知，**不能从差值猜0**。未来schema按§1.5.2独立计`observer_ns`/`post_observer_driver_finalization_ns`，并加到transaction总长，不塞进F/H或upstream。

#### 1.5.5 对历史S6原始字段的解释

- S6原始3000次读取全部initial `full`、blocking continuation=0；`try_completed_ns`是初始full try/读取阶段完成，其后仍有release boundary→adapter return finalization→caller return→observe→driver摘要。S6 driver的`read_duration_ns=call_return-call_start`是整个adapter读调用wall（immediate路径），不包含observe，也不是纯initial try/service；`observe_ns`独立记录。
- S6历史finding details的`try_duration_ns=try_completed-lock_acquired`只能称初始try阶段，不是whole-read成本或MLT等待；原raw不改写，新schema改名/补全区间。
- S6没有真实Condition.wait，不能拿S6的微秒service来代表blocking阶段的成本；真实blocking成本例见§1.5.4 G2 legacy。

## 2. 固定tick、missed tick与catch-up

### 2.1 最小规则：一个逻辑tick一次名义请求，不合并掩盖

1. 计划tick到D_k时，handler若正常醒来，创建A_k，请求固定B_k。
2. handler若醒来已超过后续tick期限，仍把所有到期未处理的tick逐个列入overdue队列，每个保留原D_k/B_k/C_k及迟到量。最小实现**每个 overdue逻辑tick独立一次read/记录**，不用`planned(now)-consumed`把多个tick的量合成一次request。
3. 一次request返回的bytes只能记给其自己的逻辑分配A_k。不得把返回量跨多个tick任意摊销来消掉missed tick。
4. 处理晚了的tick仍标`dispatch_late>0`；后续tick也按自己原D_k标迟到，不能因handler现在还来得及处理就“恢复正常”。
5. `last_sample_due_ns(C_k)`不因实际call晚、实际消费落后/超前、实际返回/交付或buffer变化而移动；missed tick后后续tick仍用各自原始计划`C_j`计算。`consumption_lag/credit`用固定schedule与实际`X`比较来度量欠账/恢复。
6. 最终expected以内的最后分配/余数仍必须全部处理；不得丢掉尾部或把EOF/取消当正常完成。

### 2.2 时序图：正常tick

```text
time ->       D(k-1)                  D(k)                    D(k+1)
              |                       |                       |
tick record   |                       A_k(due=D_k,B_k=C_k-C(k-1)); C_k immutable planned target
call/read                               [start.....return]
dispatch lateness                       start-D_k >= 0
service/wait                             return-start (split)
supply evidence                          only if upstream wait/short/timeout/EOF
realtime credit                           evaluated separately; microsecond service not auto-fail
```

### 2.3 时序图：一次唤醒迟到但只有一个tick到期

```text
              D_k          wake/handler              D(k+1)
               |---------------|------------------------|
               |<--late--------|                        |
               |               call_start              |
tick k: due=D_k, B_k fixed     request B_k, NOT B_k+extra_lateness_bytes
                               last_sample_due_k=t_play+ceil(C_k*1e9/BPS), NOT actual X/R/Y/wake
```

若醒来仍早于D(k+1)，只处理k；不要因为现在planned已超过名义值而扩大本次request，把它当“提前补回”后续tick。

### 2.4 时序图：missed ticks必须逐个保留

```text
          D_k       D(k+1)         wake at W                    D(k+2)
           |-----------|--------------|---------------------------|
overdue:   A_k(due=D_k,B_k,C_k)   A(k+1)(due=D(k+1),B(k+1),C(k+1))
processing             k start/ret             k+1 start/ret
dispatch late          start_k-D_k             start_(k+1)-D(k+1)
credit                  never cleared/relabelled by moving D_k to D(k+1)
```

禁止：

```text
           D_k       D(k+1)             wake W
            |----------|------------------|
            |<--- both missed, merge ---->|
            request=B_k+B(k+1), scheduled_due=D(k+1)或后一子分配last-sample期限
            => hides D_k missed allocation/late; REJECTED
```

### 2.5 Catch-up选项

- **最小实现**：不合并；逐overdue逻辑tick独立读取。
- 若以后因性能需要允许物理批量读取，唯一可考虑形式是显式catchup group：保留每个子tick的原due/bytes/原计划`C_k`/`last_sample_due_ns(C_k)`/late；即使前一个子tick实际只消费部分或missed，后续子tick仍用自己原始`C_k`和deadline。返回bytes按先进先出归属到子分配；实际`X`、返回总量、实际服务完成时间只更新进度/归属，不能重算任何子tick的`C_k`或deadline。批内实际服务/等待时间可记录为共享，但不得把子tick的deadline改成较晚的一条，也不得用批量成功清除先前missed标记。该形式需单独设计/审查，不属于最小实现。
- 无论是否catch-up，**增加本次request大小都不能清除已经发生的调度迟到，更不能把迟到的request字节记成当前tick提前完成的credit**。

## 3. 供给能力：什么证据才算真实供给事件

### 3.1 观察字段

每次逻辑读取记录至少：

- 计划分配：tick_index、不可变`tick_due=D_k`、计划`nominal_bytes=B_k`、计划`cumulative_target=C_k`、由计划`C_k`计算的`last_sample_due_ns(C_k)`；计划字段一经创建不由实际观测回写；
- 实际请求/观测：actual requested bytes、本次返回`R_k`、实际累计消费`X before/after`、实际累计交付`Y before/after`、当前buffer `B_buf before/after`、state before/after；分别与计划C_k/B_k区分；
- 结果：returned bytes（或none）、`try_kind`/terminal kind：full/partial/empty/timeout/early_eof/failure/cancelled；
- 等待：每个实际Condition.wait `entered_ns/returned_ns`、`upstream_wait_ns`及绑定/原因验证；已完整观测并验证确无等待才记0，未安装/缺记录或归因不明记null/WAIT_ATTRIBUTION_INDETERMINATE，不得用read总wall推算或默认0；
- 时间：call_start、lock before/acquired、**初始try**的`try_completed_ns`、lock_release_boundary_before_exit、blocking_start/end（若走continuation）、实际Condition.wait区间、after_block重取锁/snapshot边界、adapter return、caller return、observer start/end；timeout budget；精确边界语义与拆分见§1.5/§4.1；
- 归因：等待时buffer是否不足、是否有producer state/pipe/worker alive证据。未知就保留未知，不凭时长猜原因。

### 3.2 供给分类表

|结果/条件|供给分类|严重性|说明|
|---|---|---|---|
|请求≤可用buffer；full返回；实际upstream wait=0|`SUPPLY_OK_FULL`|通过|有或无微秒服务、有无调度迟到都属其他维度|
|buffer headroom低于predeclared comfort waterline，但full立即返回、无实际upstream wait、无短返回|`BUFFER_LOW_HEADROOM`|**诊断advisory**|仅容量余量告警；不能叫真实供给不足|
|实际因上游buffer不足进入阻塞等待，最终full|`SUPPLY_BLOCKING_WAIT_FULL`|**供给硬事件**|确认在该request时刻没有足够数据；即使最终补齐、无数据丢失也不能降advisory|
|返回`0<returned<requested`（无论有无等待）|`SUPPLY_PARTIAL`|**供给硬事件**|请求未满足，记录缺口bytes；后续补齐不清除|
|立即返回0bytes/empty而非合法EOF|`SUPPLY_EMPTY`|**供给硬事件**|若adapter协议用blocking/timeout表达empty，仍按实际结果归类|
|真实等待后在timeout预算内无足够数据/仅partial|`SUPPLY_TIMEOUT_SHORT`|**供给硬事件**|记录wait/预算/缺口；timeout不得当正常EOF|
|expected之前收到EOF/0结束|`SUPPLY_EARLY_EOF`|**供给硬事件且数据不完整**|若已完整expected，后续不请求EOF，正常终止|
|expected之前worker failure/cancel非计划停止|`SUPPLY_PROVIDER_FAILURE`或运行失败|**硬失败/操作失败**|worker退出、非计划cancel、pipe错误需保留因果证据；不能算通过|
|buffer足够但timeout发生在锁/内部服务，不涉及上游不足|`READ_TIMEOUT_NON_SUPPLY`|**不确定或操作错误**|不是供给证据也不能自动PASS；需定位锁/服务/时钟|
|证据无法判定是否有upstream wait与字节不足关系|`SUPPLY_INDETERMINATE`|**不确定**|缺证据不得当通过|

**原则：真正empty/partial/timeout/early EOF/阻塞等待都是供给状态，不可降级成“只是timing”；供给维度有任一硬事件即硬失败。**

### 3.3 “buffer暂时不足”的边界

- 只看低水位/低headroom，不等于这次读取实际缺供给；full立即返回可只有容量诊断。
- 若buffer实际不足并导致等待/partial/empty/timeout，就已有真实供给事件，不能因“最后补齐”或“buffer之后又满了”降级。
- buffer fullness与MLT供给相关但不替代请求级证据：不能仅从低水位推断MLT故障，也不能仅从最终总bytes正确推断每次供给都健康。

## 4. 消费实时性：与供给分离

### 4.1 测量分解

对逻辑分配k，时间拆分遵循§1.5的完整非重叠分区；这里只列credit/实时性使用量：

```text
C_k                      = sum_{j<=k} B_j（只由固定计划决定，不含实际X/Y/R/buffer）
dispatch_late_k          = call_start_k - tick_due_k
initial_try_phase_k      = try_completed_k - lock_acquired_k（仅初始锁内snapshot+nonblocking try；不是整个read服务）
upstream_wait_k          = 实际Condition.wait观测区间之和（须验证因上游数据不足进入；同时进入供给维度）
blocking_public_api_k    = blocking_end_k - blocking_start_k（粗外壳，NOT upstream_wait；含等待外的循环/拷贝/锁重取等）
whole_read_excl_wait_k   = caller_return_k - call_start_k - upstream_wait_k（若归因有效；仍含调度/锁/拷贝/finalization，不是纯buffer拷贝）
request_end_late_k       = call_return_k - last_sample_due_ns(C_k)
planned_credit(t)        = planned(t) - X(t)  （计划进度−实际累计消费，可为正/负；X只用于这里）
observer_k               = observe_end_k - observe_start_k（返回后的verifier/ring/finalization开销，不是read服务或MLT等待）
```

`planned_credit`可分解为：

- 尚未派发的到期tick量（missed tick backlog）；
- 在途/已派发但尚未读完的媒体量；
- 已读完但晚于其sample计划期限的量；
- 若消费者提前/落后造成的净credit，需按事件重建，不能只用服务总时长猜。

实际累计消费`X(t)`（可由各次实际返回`R_k`更新）只用于进度、credit、欠账和恢复；实际累计交付`Y(t)`与当前buffer `B_buf(t)`只用于供给/容量/完整性。它们都不能用于计算或重算`C_k`、`last_sample_due_ns(C_k)`。`request_end_late_k`若为正表示完成晚于该分配原始sample计划期限；该期限不因X落后而提前或后移。

`upstream_wait_k`不能由`blocking_public_api_k`、`caller_return-call_start`、`blocking_end-blocking_start`或任何长时间wall减去猜测得到。若未安装/未取证实际Condition.wait区间，或不能确认等待由buffer数据不足引起，只能记`WAIT_ATTRIBUTION_INDETERMINATE`，不得填一个猜测值。lock acquisition/contention、Python调度、observer开销都分别归自己的区间，不能冒充MLT上游等待。

正常微秒读取服务把planned(t)推进约几µs至几十µs，可能在锁release边界出现18bytes这种小credit，但这不代表buffer空或播放欠载。服务耗时应作为独立可观测成本；只有经预先验证的材料性播放期限违背才进硬实时失败。

### 4.2 实时性分类表

|状态|条件|判定|与供给关系|
|---|---|---|---|
|`REALTIME_OK`|所有到期分配在批准的调度/服务预算内，credit未超过播放可吸收slack，尾部按期完成|通过|独立；即使供给OK也可能迟到|
|`REALTIME_ADVISORY`|检测到dispatch/service微迟到或短暂credit，但full且处于预先验证的允许预算内|诊断告警，可接受的前提是政策已批准|不改变供给维度；不得写SUPPLY_SHORTFALL|
|`REALTIME_MISSED`|在预先独立验证的播放预算/期限下，实际消费超过允许slack且未在恢复期限内追平，含尾部drain逾期|**实时性硬失败**|标注`CONSUMER_REALTIME_MISSED`，不是MLT供给不足；若同时有供给硬事件两维度都失败|
|`REALTIME_INDETERMINATE`|没有经批准的播放预算/期限、时钟资格不足、证据不完整或无法区分实际等待|**不确定，不可PASS**|不得把不确定洗成advisory或供给失败|

### 4.3 关于容差/阈值

- 本设计**不**为历史S6或未来run临时选择“18bytes算正常”“几百µs算失败”这类数值阈值。任何调度/服务容差、播放slack、恢复期限必须来自独立可辩护的播放模型/设备缓冲预算，并预先登记、通过校准测试，不能为了改善历史结果修改。
- 在没有验证预算前，正常微秒服务最多是timing advisory/实时性不确定；不能自动升为硬欠载。
- 同时，不能把真实empty/partial/timeout等供给事件放进“不超过某微秒容差就advisory”的例外；它们的硬供给分类优先且不可被实时性容差吞掉。

## 5. 新验收状态机

### 5.1 输入维度与证据门

```text
E = Evidence/Clock validity: VALID | INVALID
H = Resource hygiene/cleanup: CLEAN | FAIL
I = Data integrity: PASS | FAIL | INCOMPLETE
S = Supply capability: CLEAN | FAIL | INDETERMINATE
R = Consumer realtime: OK | ADVISORY | MISSED | INDETERMINATE
```

- `E`：同一允许的事件时钟、锁/Probe完整、固定tick due/分配无缺口、计划`C_k`与`last_sample_due_ns(C_k)`未被实际X/Y/R/buffer/wake/service回写；若声称`upstream_wait_ns`，实际Condition.wait区间完整、包含于blocking API区间且归因明确，各时间区间不重叠；归因不清须INDETERMINATE而非伪造数值；ring无drop、必需events完整、schema版本匹配。
- `H`：Worker正常退出、Consumer.stop、Reader/Coordinator/pipe/lease清理。清理失败为硬操作失败，不用通过SHA掩盖。
- `I`：实际消费bytes==expected、SHA==独立Oracle、claimed/delivered/consumed一致、无丢弃/early EOF、正常完成。
- `S`：按§3，任一硬供给事件FAIL；无硬事件但缺等待/结果归因证据INDETERMINATE；全CLEAN才CLEAN。advisory低headroom不改变CLEAN。
- `R`：按§4，用固定计划`C_k`/deadline与实际累计消费`X(t)`比较来评估credit/欠账/恢复；必须有预先批准policy/预算才能OK/ADVISORY/MISSED，无预算/证据不足为INDETERMINATE。实际X只改变欠账观测，不改变原始计划期限。

### 5.2 终态判定顺序

|顺序|条件|终态|含义|
|---:|---|---|---|
|1|E=INVALID或schema不支持/ring drop|`INVALID_EVIDENCE`|无验收结论；不得PASS，不把instrumentation问题当supply|
|2|计划中止/样本不足/H=FAIL|`INCOMPLETE_OR_OPERATION_FAILED`|硬不通过当前验收；非供给结论|
|3|I=FAIL/INCOMPLETE|`REJECT_DATA_INTEGRITY`|硬失败，即使供给/实时性数字看起来正常|
|4|S=FAIL|`REJECT_SUPPLY_CAPABILITY`|硬失败；确认供给不足/等待/短返回/timeout/earlyEOF等|
|5|S=INDETERMINATE|`INDETERMINATE_SUPPLY`|不可PASS，保留待审查|
|6|R=MISSED|`REJECT_CONSUMER_REALTIME`|实时性硬失败；不称作MLT供给不足|
|7|R=INDETERMINATE|`INDETERMINATE_CONSUMER_REALTIME`|无批准预算/证据不足，不可PASS|
|8|E VALID,H CLEAN,I PASS,S CLEAN,R OK/ADVISORY且policy已批准|`ACCEPT` / `ACCEPT_WITH_TIMING_ADVISORY`|仅新schema/新policy/独立审查通过后有资格；不是本轮结果|

维度可同时失败而保留全部flags，例如S=FAIL且R=MISSED都应显示，不用一个掩盖另一个。终态顺序只决定主结论标签/首要原因，不删除诊断事件。

### 5.3 单次读取/事件转换（建议状态机）

```text
逻辑tick DUE
   |
   +-- handler晚到：dispatch_late>0；仍保留原D/原B_k/原C_k及其计划sample deadline（或逐个overdue）
   v
READ_ATTEMPTED (call_start; before counters/state snapshot)
   |
   +-- full, no upstream wait ----------> ATTEMPT_SUPPLY_OK (+service timing)
   +-- full, upstream wait>0 -----------> SUPPLY_BLOCKING_WAIT_FULL (hard S)
   +-- partial ---------------------------> SUPPLY_PARTIAL (hard S)
   +-- empty immediate ------------------> SUPPLY_EMPTY (hard S)
   +-- timeout with short data/wait -----> SUPPLY_TIMEOUT_SHORT (hard S)
   +-- EOF before expected --------------> SUPPLY_EARLY_EOF (hard S+I)
   +-- expected end EOF/no more request -> normal terminal
   +-- worker failure/cancel ------------> PROVIDER_FAILURE/INCOMPLETE (hard/ops)
   +-- lock/service timeout w/o upstream cause --> NON_SUPPLY_INDETERMINATE
   v
separately evaluate R credit/dispatch/deadline under approved policy
```

硬供给事件latch直到run结束；后续补齐不能清掉先前事件。Realtime credit可以恢复/追平，但是否MISSED按批准policy和期限判定。

## 6. 历史证据兼容性

### 6.1 历史S6

- 原`phase1847c3_s6_300s.json` SHA `9653c564…`、3003 ring events、3000 finding、最终`NOT_PASS_CONSUMER`永不修改；S6.1审计JSON与报告也不改。
- 旧finding `WAKE_OR_SERVICE_LATE`只保留为**legacy timing diagnostic**，不是新schema的`SUPPLY_SHORTFALL`；旧最终状态仍是legacy policy结论。
- 按新语义的只读解释：已有请求级证据支持**无确认供给硬事件**（all full、timeout0、blocking0、SUPPLYfinding0），但这不等于整体新验收ACCEPT：
  - 旧Probe没有不可变tick_due/nominal固定分配、缺少拆分upstream_wait/正常service字段；
  - 历史requests会随wake加入额外bytes，deadline动态；
  - 无新政策预先登记的播放预算；
  - 因此新政策下历史S6最多是`LEGACY_NOT_PASS_PRESERVED / NOT_ELIGIBLE_FOR_NEW_ACCEPTANCE`或`INDETERMINATE_FOR_NEW_POLICY`，**既不能改判PASS，也不能把它新判成确认MLT供给不足**。
- 历史CPU/RSS观测保留；不能用新语义“通过”掩盖资源增长。

### 6.2 旧Stage S P0 300s

- 旧证据`phase1847c3_s_long.json` SHA `9603c8ba…`、旧P0失败/starvation1343–1359ms仍保留，不覆盖。
- 旧P0使用不同driver/无G2 Probe高分辨率事件/full请求字段不足，旧16ms deficit不能映射成新schema的`SUPPLY_*`硬事件；它是`LEGACY_P0_DEFICIT_UNCLASSIFIED`历史事实，不等新语义确认MLT供给不足，也不自动平反。
- 不能拿新S6“0 SUPPLY”重写旧Stage S结果；新验收只面向实现并审核后的新schema新run。

### 6.3 G2/G3及验证器边界

- G2真实证据是legacy blocking adapter证据，保留原hash/分类；新schema如复用adapter需明确版本映射，不能静默重新分类旧raw。
- G2.1/G2.2/G2.3结构/终态/return量门槛继续是instrumentation硬门槛；本设计不放松它们。真实blocking wait在新供给维度应被确认而非降级。
- G3配对结果仍只作短时成本参考，不能替代新policy的实时性或资源验收。

## 7. CPU/RSS后续配对测量设计（本轮不执行）

### 7.1 先解决驱动混杂

历史S6 worker CPU与旧P0差异同时伴随驱动reads3000 vs19198，无法归因。未来所有主臂必须使用**同一新fixed-tick driver、同一项目、同一正常prebuffer、同一配置/时钟/环境/采样器**，只更换验证层。

|主臂|读取/验证层|用途|
|---|---|---|
|A plain|同一新driver直接真实`read_chunk`，无Probe/verifier|读取基线|
|B adapter-disabled|同一driver、真实G2 adapter、verifier telemetry关闭|adapter采集/尝试成本|
|C enabled|同B但telemetry/新policy/evidence开启|验证层总成本|

- 每臂fresh Handle，counterbalanced顺序（如平衡Latin/ABCCBA blocks），同采样方法和资源采样器对所有臂都运行。
- 同项目/时长/placeholder/CPU亲和性/电源计划/热状态/后台负载；若为了控制环境设置affinity，只属于测量设置，不进生产priority/scheduling。
- 记录每臂CPU/RSS/threads/handles时间曲线、worker CPU、pipe背压/可用量、GC/分配统计、dispatch/service/wait时序、ring事件数/上限。原始失败/超时样本保留，不筛选通过run。
- 先做少量配对短/中测估计方差与成本斜率，再决定重复数/时长；不能拿历史S6设定“可接受增加量”阈值。

### 7.2 归因边界

- A/B/C同driver可帮助区分adapter、observer/evidence与读取路径的成本；worker CPU若随臂变化，仍需结合pipe/backpressure/worker状态解释，不能只凭相关性断言原因。
- 若要进一步区分“fixed-tick消费节拍本身导致worker CPU变化”，需另设同telemetry关闭但消费driver固定的对照臂（如fixed nominal vs legacy adaptive），预先声明只用于归因，不计验收。不可把不同driver历史run当受控对照。
- Host RSS若要归因到ring/findings/read摘要/Python allocator，应在验证-only代码里做分项计数器/tracemalloc或受控开关，保持相同driver/时长/环境；开关run不能用于验收PASS，只用于测量。最终序列化内存与运行期采样峰值分开记录。
- 本轮不运行任何上述实验，也不猜结果。

## 8. 最小实现范围和测试矩阵

### 8.1 最小范围（未来获授权才做）

1. **验证层时间数据**：扩展`BlockingProductionReaderAdapter`/Probe（仅在验证模块，不改生产Reader/Worker）记录不可变tick_index/tick_due/计划`B_k`/计划累计目标`C_k`/`last_sample_due_ns(C_k)`/actual request，以及实际X/Y/R/B_buf分开记录；按§1.5新增/明确`initial_try_completed_ns`、实际Condition.wait逐区间及归因、after_block重取锁/snapshot边界、adapter return、caller return、observer start/end/post-observer finalization；保留legacy `try_completed_ns`旧语义只读路径，不重解释历史raw；明确结果kind；last_sample_due只从计划C_k算，实际字段不得回写。
2. **新policy纯函数/版本化状态机**：按§3-5输出三维状态/flags；旧`underrun_v2`历史分类不覆写。建议新schema版本，legacy raw永不静默重分类。
3. **独立verification-only driver**：fixed nominal tick，不按wake加extra request；missed ticks逐个保留；不接入Feeder/TimelineWindow/正式播放。
4. **证据**：ring包含紧凑attempt记录（事件固定容量、drop即INVALID）；实时credit/水线时间线从事件派生，不无限增长；CPU/RSS测量后续另设计。
5. **测试**：见§8.2；任何真实预算/容差是policy配置的独立审核输入，不硬编码成取悦历史结果的值。
6. **不做**：不改生产PCM/MLT/Worker/Reader、不调旧阈值、不优化buffer/chunk/priority、不自动集成。

### 8.2 测试矩阵

|类别|用例|预期|
|---|---|---|
|时间|正常tick；handler晚醒但未missed；missed1/多个后续tick；最终尾部余数|due始终原`t_play+kT`；nominal request不随wake增大；overdue逐tick保留；`last_sample_due_ns(C_k)`只由计划C_k算且独立；尾部完整消费|
|时间|§1.4反例：A1实际只消费9600/19200B，A2/A3原计划C=38400/57600B；以及实际落后0/过半/超前、交付/buffer不同|A2/A3 deadline仍分别200ms/300ms；不因X落后变150ms，也不因X超前/交付快后移；错误实际消费+B_2公式必须被测试拒绝|
|时间|missed若干tick后catch-up逐个子分配；前序partial、后续full、实际X不同|每个子tick保留各自原始`C_k`与原deadline/late；实际X/R/Y只更新进度/归属，不重算后续或同组子分配期限|
|字段独立|raw fixture故意令C_k、X、Y、B_buf、R_k取不同值|公式只读C_k；X/Y/R/B不得出现在deadline计算/store回写断言；供给与credit分别使用正确字段|
|字段语义|初始nonblocking try full/partial/empty/failure；初始try后走blocking continuation bytes/timeout等|`try_completed_ns`始终是初始try结束；blocking continuation存在时不等整个read完成；`try_completed-lock_acquired`只作initial_try_phase|
|不重叠等待|一条read内零个/一个/多个真实Condition.wait（含spurious wake/超时重试）；lock contention/重取after_block锁、Python调度、observer较大|每阶段仅计一次；wait union为各wrapper区间之和，不含间隔；blocking API interval=wait union+nonwait；lock/observer不得计upstream_wait|
|归因不确定|无ConditionWaitObserver、wrapper缺失/截断、等待非因buffer不足或原因不明|WAIT_ATTRIBUTION_INDETERMINATE；upstream_wait_ns不得用wall残差猜；E/供给不可误PASS|
|实际blocking算例|用固定G2真实Probe时间戳做回归fixture：初始try18.1µs但wait244.8882ms|按§1.5.4分区相加=245.0258ms read总耗时；wait只244.8882ms；若只算try会漏244ms+后续finalization|
|observer/finalization|read返回后observe=验证/ring/finding；driver后处理；run finish/cleanup|各自独立计时；不计入read服务或upstream_wait；不得把observer慢写成MLT迟供；若占实时预算其影响只归消费端开销|
|时间|call在tick前/后边界；动态clock不同相位|dispatch_late只由固定due算；正常service独立；不允许动态due覆盖|
|供给OK|buffer充足full立即；buffer低于comfort但full立即无wait|SUPPLY_OK_FULL；低headroom只BUFFER_LOW_HEADROOM advisory|
|供给硬|buffer0实际阻塞后full；buffer不足实际等待后full|SUPPLY_BLOCKING_WAIT_FULL硬，最终full不清除|
|供给硬|partial无论是否等待；empty立即；真实timeout后short/none|SUPPLY_PARTIAL/EMPTY/TIMEOUT_SHORT硬；记录缺口/wait，不能advisory|
|供给硬|expected前EOF；worker failure/非计划cancel|SUPPLY_EARLY_EOF/PROVIDER_FAILURE硬；I也不完整；正常expected结束不算|
|供给不确定|buffer充足但锁/内部timeout；无法知道wait原因/证据缺|NON_SUPPLY_INDETERMINATE或SUPPLY_INDETERMINATE；不可PASS也不可乱判supply|
|实时|正常微秒service/dispatch jitter在预声明预算内，buffer充足full|REALTIME_OK/ADVISORY，不硬失败、不生成SUPPLY|
|实时|验证预算外持续credit不恢复/尾部drain逾期/大wake队列|REALTIME_MISSED合理由consumer实时性维度，不标MLT供给|
|实时|无批准预算/policy或证据不足|REALTIME_INDETERMINATE；即使全full也不能整体ACCEPT|
|边界|S FAIL且R MISSED；I FAIL且S CLEAN；instrumentation INVALID|多维flags都保存；主结论按§5；INVALID不能PASS或误判supply|
|回归|G2.1 after_block/state/race、G2.2 return语义、G2.3 requested上界|仍INVALID边界，不因新policy放宽|
|兼容|重放旧S6 raw/旧Stage S raw hash|字节不变；legacy findings/status不变；新验收不适用/不追溯PASS|
|资源|本轮只设计；后续paired A/B/C|无性能结论直到实际批准实验完成|

## 9. 是否需要新短测/长测及先后条件

**需要新测试，但必须在新schema/policy最小实现并通过独立复审之后；本轮不运行。历史S6不能当新policy通过样本。**

建议顺序/闸门：

1. **G0设计复审**：独立审查本报告的时间模型、供给硬表、三维状态机、无追溯改判、测试矩阵；未过不实现。
2. **G1纯单元/确定性fixture/离线**：不跑MLT。覆盖§8.2全部时间/供给/实时/instrumentation/旧raw兼容；可控Probe测试阻塞wait、partial、timeout、earlyEOF、missed/catchup；验证ring/drop、无unbounded证据。阈值/预算来自独立已批准policy，不根据S6拟合。
3. **G2短真实smoke（新driver/new schema）**：在小规模S1/S2 fresh Handle上确认固定tick、正常预缓冲、真实full读取、证据/清理、timeout/无busy polling等；只证明实现连通/正确性，不做长期PASS或CPU/RSS归因。若失败保留样本、不缩短原定验收。
4. **G3式配对资源短/中测**：先完成同driver A/B/C counterbalanced测量（§7），估计variance/CPU/RSS斜率并判断是否需要组件归因；可与G2衔接但须单独预声明/审查结果。Host RSS增长可能需更长运行才估算斜率，不能以3秒短测外推长期无害。
5. **新长测资格**：只有G1-G4通过独立复审、实时性预算/政策已批准、资源风险处理决定和长测协议预声明后，才考虑新的真实300s验收。不得自动从前次KPI或“等待许久”进入长测；不得把历史S6改成PASS。
6. **新长测 ≠ 自动Stage C/正式集成**。若新长测S FAIL则硬失败；R advisory/missed按独立policy报告；CPU/RSS作为独立资源/操作维度审查，不被数据完整或0 SUPPLY掩盖。

## 10. 决定摘要

- 这是**语义设计**，不是policy生效/实现/验收PASS。
- 任何真实阻塞等待、empty、partial、timeout-short、earlyEOF必须供给维度硬；不能降advisory。
- 派发迟到、正常微秒服务分开计时；不自动叫播放欠载。实时性硬失败需预先验证预算/期限；无预算不确定。
- 固定tick due不可改；missed逐 tick保留；不能增加本次request掩盖。
- **固定sample deadline=`t_play+ceil(C_k*1e9/BPS)`，只由不可变计划累计目标`C_k=sum_{j<=k}B_j`决定；实际累计消费`X`只计算进度/credit/欠账/恢复，前序落后/返回/交付/buffer/wake/service均不能移动后续或catch-up子分配的deadline。**
- **`try_completed_ns`仅是初始nonblocking snapshot+try完成，不是整个逻辑读取完成。** 读取全程按§1.5拆成不重叠阶段；真实Condition.wait区间才可作为`upstream_wait_ns`来源，lock/调度/拷贝/after-block重取锁/observer均不能冒充上游等待；无法可靠归因→INDETERMINATE。
- 历史S6/旧Stage S/G2/G3保留legacy状态与证据hash，不追溯改判。
- **S.6.2/S.6.2.1/S.6.2.2设计交付完成，暂停等待独立复审。**

## 11. S.6.2.1修改记录与全文一致性检查

- 基线`e92c085…`上仅修改本文档和README索引；生产/验证器/测试/阈值/历史证据不改，未运行MLT、测试或300秒。
- **旧公式已清零**：除本节作为审计记录明确引用旧符号外，规范正文§0-§10中`consumed_before`、`consumed_before_k`及`ceil((consumed`均0处；旧`last_sample_due_ns = t_play+ceil((consumed_before_k+B_k)*1e9/BPS)`已删除。反例中只保留“实际消费+计划B2→150ms”的错误算式作为明确拒绝示例，不再以任何代码符号形式出现。
- `last_sample_due_ns(C_k)`在规范正文§0-§10的§1.1/§1.3/§1.4、时序图§2、观察字段§3.1、实时性/credit§4、状态机§5、最小范围/测试§8、总结§10共20次出现（17行）的`last_sample_due`语境全部复核：计划公式只读`C_k`；实际`X/R/Y/B_buf`只在观测/归属/供给/credit/恢复中使用，不回写任何计划期限。
- 规范正文§0-§10中`cumulative_target`仅2处，均为逻辑分配的计划累计目标`C_k=sum(j<=k)B_j`，不由实际进度更新。
- 规范正文§0-§10中`planned_credit`仅2处：`planned_credit(t)=planned(t)-X(t)`，明确实际累计消费X只用于credit/欠账/恢复，不用来重定义deadline；旧`actual_consumed(t)`命名的公式已删除。
- missed tick后续A(k+1)保留原`D(k+1)/B(k+1)/C(k+1)`及原sample deadline；catch-up子分配各自保存原`C_k`和期限，不受前序partial/X落后/本次返回总量/较晚子分配影响。
- §1.2字段表及§3.1/§4.1明确区分：计划目标`C_k`、名义计划`B_k`、实际本次返回`R_k`、实际累计消费`X`、实际累计交付`Y`、当前buffer `B_buf`。
- 测试矩阵新增§1.4反例（A1实际partial9600/19200→A2仍200ms、A3仍300ms；错误公式150ms必须拒绝）、missed/catch-up各子原C_k不变、C/X/Y/B/R各取不同值仅C_k进入deadline公式、状态机E/R门回写检测。仅设计测试条目，未写/运行测试。
- README顶部索引同步为S.6.2.1修正；历史文档/证据行未改。S.6.2原有三维/供给硬事件/实时性预算/历史兼容/CPU-RSS边界/后续G门均保留。

**S.6.2.1仅文档语义修正完成，暂停等待独立复审；未实现、未运行测试/MLT/300秒。**

## 12. S.6.2.2修改记录与边界核对

- 基线HEAD `37a9abecf3a0c436575490038dece05fd94a5d9e`；只修改本文档与README索引，未改任何代码/测试/验证器/阈值/生产；未运行测试、MLT、300秒或Stage C。
- §1.5按现有验证代码核实：`try_completed_ns`是初始nonblocking snapshot+try完成，不是整个逻辑read完成；对真实blocking continuation，其后的Condition.wait和后续返回工作另计。旧raw/finding不改写，新schema另名并补字段。
- 读取全程拆为互不重叠的`t0..t14`区间：dispatch→初始锁取得→初始nonblocking try/copy→初始finalize→退出→blocking public API（进一步=验证过的实际Condition.wait union F1+非wait F2）→after_block重取锁/snapshot/finalize→adapter return→caller return→pre-observer→observer→driver post-observer finalization；锁竞争/重取锁、Python调度、拷贝、finalize、observer各有独立桶。
- `upstream_wait_ns`只允许来自实际Condition.wait wrapper逐区间之和，且需绑定线程/reader并验证因buffer不足进入；不得由public API差、read wall、wait外差值或长期观察反推。wrapper缺失/不完整/等待原因不明→`WAIT_ATTRIBUTION_INDETERMINATE`、`upstream_wait_ns=null`，不能默认0或猜；可靠确认真实等待仍按供给硬事件。
- 真实G2历史Probe数值例已加入§1.5.4：初始try段18,100ns；实际Condition.wait244,888,200ns；blocking public API244,928,700ns，其中非wait40,500ns；after-block/return finalization48,600ns；caller返回额外7,400ns。逐段相加`5600+900+18100+200+16300+244888200+40500+48600+7400=245,025,800ns`与旧`read_duration_ns`完全一致。`upstream_wait_ns`只能取244,888,200ns，不能用API外壳多算40,500或read total多算137,600。旧G2无per-Probe observer时间，未知不猜0；未来schema另计observer/post-observer。
- 同步更新§1.1/§3.1/§4.1/E门、§8最小实现、§8.2测试矩阵（初始try vs blocking continuation、多wait/非wait分区、lock/observer不得冒充、归因不完整INDETERMINATE、真实G2数值回归、observer/finalization独立桶）与§10决定摘要。
- 本轮未实现上述新增时间戳/wait wrapper/新policy；历史G2/G2.1/G2.2/G2.3/S6/P0证据hash均不改。仅设计交付，等待独立复审。
