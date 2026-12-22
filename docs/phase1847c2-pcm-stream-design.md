# Phase 1.8.4-7C-2 — 连续 PCM stdout 接口与生命周期设计（待审查，尚未编码）

## 0. 状态

本文件只提交接口/线程/进程/失败语义设计，供确认后再编码。没有新增连续流生产代码，没有修改现有7C-1 Session、Builder、Compiler、Host、TimelineWindow、Feeder、旧WAV、UI。

推荐方案：**每个play/seek epoch由独立MLT生产者子进程持有全新Graph + AudioExportSession/Consumer，将raw s16le写到stdout；父进程专用有界reader线程只负责读pipe与容量限制，调用方工作线程只负责消费chunk。** 不把MLT Consumer放到Qt主线程或长期持久Session。

结论依据：
- 1841：raw `target=pipe:1`逐增到达；正常Consumer.run后必须Consumer.stop再释放，否则native heap可能崩；提前关读端时run/进程仍可能rc0，必须核验实际bytes；每个seek新建Session的suffix可精确。
- 1842：独立子进程+专用reader线程+用户byte上限，反压/恢复/取消原型通过；取消阻塞写不能只等buffer满，因为MLT内部还继续约1.2s后RSS可到约250MB平台；直接终止MLT子进程+wait+join约15–30ms回收。并发性能曾失败，因此本轮仍不接预览/Feeder。
- 7B-3：已声明范围的S1/S2 PCM exact，不等于7C-2流生命周期已经通过。

## 1. 为什么是“子进程生产者”，而不是在Qt进程里开线程跑Consumer

1. MLT Consumer/Graph native对象必须只由创建它的线程/进程拥有。崩溃/堆损坏不能拖垮UI。
2. 阻塞在stdout write的MLT线程不能靠Python条件变量可靠取消；需要父进程终止整个生产者子进程，OS回收其native handle/pipe。
3. 每个epoch全新Graph/Session/Consumer本来就需要重新建图。独立进程天然隔离旧epoch残余状态。
4. 现有7C-1一次性WAV Session继续在原进程内使用；不会把它的native graph跨进程传递或偷偷改成子进程。

## 2. 建议公共接口（待确认）

```python
config = PCMStreamConfig(
    start_frame=0,
    max_buffer_bytes=192_000,   # default ~1s stereo s16le, must multiple of4
    read_chunk_bytes=65_536,    # default requested chunk bound, multiple of4 <= capacity
    stderr_tail_bytes=16_384,
)
stream = AudioExportSession.start_pcm_stream(
    project,                         # parent snapshots canonical JSON; never shares mutable Project
    decode_authorization=grant,      # same AudioDecodeAuthorization; no default
    config=config,
    sequence_id=None,
    base_dir=None,
    placeholder_path=None,           # required only for S2; caller-provided, never generated/cached here
    policy=None,
)                                   # spawns dedicated producer process; returns handle immediately
reader = stream.reader              # PCMChunkReader bounded buffer
while (chunk := reader.read_chunk(timeout=...)):
    consume(chunk)                  # BOUNDED chunk, max_chunk_bytes and multiple4; caller worker thread
result = stream.finish(timeout=...) # PCMStreamResult; b"" only returned after verified normal COMPLETED
```

`start_pcm_stream`建议是`AudioExportSession`上的**classmethod launcher**。它不使用一个已经物化native graph的7C-1实例；它从Project快照启动新worker，worker内部重新plan/build/Session。这样每次调用都是全新Graph/Session/Consumer，旧实例继续只支持一次性WAV。不要提供绕过子进程的“用现有graph起stdout”捷径。

### 2.1 `PCMStreamConfig`（frozen、启动时验证）

| 字段 | 语义/约束 |
|---|---|
| `start_frame: int = 0` | sequence frame，`0 <= start < total_frames`，仅该新epoch使用一次 |
| `max_buffer_bytes: int = 192_000` | 父进程用户buffer硬上限；正int、4的倍数 |
| `read_chunk_bytes: int = 65_536` | 单次请求上限；正int、4的倍数、`<= max_buffer_bytes` |
| `stderr_tail_bytes: int = 16_384` | 最终诊断最多保留字节，非负int；不把stderr混入PCM |

配置不包含授权、Project、placeholder生成策略或Qt对象。read/write timeout是调用参数，不用全局/主线程轮询。

### 2.2 `PCMStreamState`（生命周期）

- `STARTING`：快照/租约已建立，子进程正在启动/preflight，尚未确认进入流。
- `STREAMING`：stdout producer/reader活动；可能正常产出、被pipe/用户buffer反压或在等待。
- `SOURCE_EOF`：stdout pipe已达EOF且reader退出；可能还有buffer未消费，**不等于完成**。
- `COMPLETED`：正常EOF、实际received/consumed均严格等于expected、worker rc/status/cleanup均验证通过。
- `CANCELLED`：调用方stop/close主动取消；丢弃未消费buffer，绝不标成功。
- `FAILED`：提前EOF、Consumer/worker异常、协议/完整性/清理失败。
- `closed`是独立bool；`close()`后可保留terminal state/result供审计，不把取消伪装成COMPLETED。

### 2.3 `PCMStreamOutcome`（终态原因，与state分开）

建议至少：

- `COMPLETED`
- `EARLY_EOF`：pipe EOF时实际received<expected bytes（即使worker rc0）
- `CANCELLED_BY_CALLER`
- `CONSUMER_ERROR`：启动前/运行/退出失败、worker非0、必要cleanup标记缺失
- `PROTOCOL_ERROR`：status缺失/损坏、握手/阶段非法、stdout被诊断文本污染等
- `INTEGRITY_MISMATCH`：bytes超过expected、非4-byte frame对齐、consumed!=expected却试图成功finish
- `TRANSPORT_ERROR`：父端OS pipe读异常/无法join等
- `CLEANUP_ERROR`：无法终止/wait/join进程、reader线程未退出、临时租约删除失败等

`state=FAILED`可由多个outcome解释，调用方不能把任何FAILED/CANCELLED当作“短一点的PCM成功”。错误对象携带不可变`PCMStreamResult`，便于精确分类/回归。

### 2.4 `PCMStreamResult`（frozen终态快照）

至少记录：

- `epoch_id`、`graph_kind`、`plan_id`、`start_frame`
- `expected_sample_frames`、`expected_pcm_bytes`
- `delivered_pcm_bytes`（reader实际从stdout读到并计入buffer的总数）
- `consumed_pcm_bytes`（调用方实际取走的总数）
- `discarded_buffer_bytes`、`peak_buffer_bytes`
- `pcm_format="s16le"`、`channels=2`、`sample_width_bytes=2`、`sample_rate=48000`
- `worker_pid`、`worker_returncode`、`consumer_run_rc`（protocol可见时）
- `outcome`、`state`、`error_code/message`（不替代结构化字段）
- `source_eof_seen`、`worker_cleanup_verified`、`forced_terminated`
- `stderr_tail`、`lease_cleanup_ok`、`authorized_profiles/basis`（不泄漏二进制PCM）

SHA不是防篡改证明；调用方/tests可对chunks自行累加`consumed_sha256`。Reader也统计实际delivered bytes；两者与expected同时核对，不能只看rc。

## 3. 有界 `PCMChunkReader` 契约

- 父进程**专用pipe-reader线程**阻塞在OS read，不持锁做read。
- 单一`Condition`保护：`bytearray`、counters、state。`bytearray`绝不超`max_buffer_bytes`；每次read size=min(config.read_chunk_bytes, capacity剩余, aligned可用空间)。
- `reader.read_chunk(max_bytes=None, timeout=None) -> bytes`：
  - 只由消费工作线程调用；`1<=max<=read_chunk_bytes`且为4倍数（默认config值）。
  - buffer为空且STREAMING时在Condition上等待，可超时`PCMStreamTimeout`（非终态，可重试）。
  - 返回非空、长度<=max、按4字节sample-frame对齐的bytes。
  - **仅当正常COMPLETED验证完成才返回`b""`**；提前EOF/Consumer/完整性失败抛`PCMStreamFailure(PCMStreamResult)`；主动取消抛`PCMStreamCancelled(PCMStreamResult)`。这样`while chunk := read`自然退出就代表成功，不靠调用方记住rc。
- `reader.try_read_chunk(max_bytes=None) -> bytes | None`：无等待；有数据返回chunk，暂时无数据返回None；终态规则同上。不会返回半sample-frame。
- `reader.buffered_bytes / capacity_bytes / peak_buffered_bytes`只读快照；不暴露可变buffer。
- `readframes`/pipe读不发生在Qt主线程。Python消费线程调用`read_chunk`可等待，但生产者writer/reader在独立进程/线程；UI绝不能调用阻塞接口。本轮不创建Qt线程或Timer。

### 反压是“用户buffer硬有界”，不是“MLT总内存立刻停止”

1842已证：用户buffer满后reader停止读取，OS pipe使MLT writer阻塞；不再读时`total_received`不再增长，恢复消费后输出仍完整exact。但MLT内部会先继续约1.2s到自身队列/SW/RSS平台（实测约250MB），C++内存不等式地受Python buffer限制。

因此接口/文档不得声称“不消费时整个子进程内存立即恒定”。验收只声明：**用户态buffer/reader累计永不超cap、无无限Python累积；恢复drain exact；取消不能等buffer自行腾空，stop直接终止子进程。**

## 4. 生命周期、线程与所有权

| 角色 | 线程/进程 | 拥有/禁止 |
|---|---|---|
| 调用方owner线程 | 普通工作线程；不是Qt主线程 | 调用start；消费`read_chunk`；正常`finish`；`stop/close`不可在GUI线程阻塞等待 |
| 任意控制线程 | 可另一普通线程 | 可调用`request_stop()`（非阻塞）唤醒阻塞read/write；`stop(timeout)`会join/wait，仍不是GUI调用 |
| reader线程 | 父进程，专用Python线程 | 只阻塞OS read、条件等待容量、append有界buffer、EOF统计；不碰MLT native |
| producer worker | 独立Python/MLT子进程 | 独占全新Graph、AudioExportSession/Consumer、tractor；stdout只写raw PCM；不接触UI/旧WAV Feeder |

`PCMStreamHandle`方法建议：

- `request_stop() -> None`：线程安全、非阻塞设取消flag、notify reader等待；不假装资源已释放。
- `read_chunk/try_read_chunk`：经`handle.reader`。
- `finish(timeout=None) -> PCMStreamResult`：需source EOF且buffer已被调用方取空；触发/等待正常收尾（join worker、验证status/bytes/cleanup）并返回。若仍有未消费buffer，拒绝宣称成功（抛StateError，提示继续读或显式stop）；绝不自动把未交付数据当已消耗。
- `join(timeout=None) -> PCMStreamResult`：等待terminal；不消费buffer、不触发隐式drain。正常流在buffer满时join可能超时不是成功；用于stop后/已完成后的等待。
- `stop(timeout=None) -> PCMStreamResult`：阻塞取消并回收；terminal后幂等返回已有result（若已COMPLETED，不能再变成CANCELLED）；可被另一控制线程调用以打断阻塞read。
- `close() -> None`：幂等；非terminal则先stop，join reader/worker、关父端pipe句柄、删epoch临时租约；可重复close。context manager `__exit__`确保未完成流被显式取消（结果CANCELLED而非成功）。
- `state/result/closed`只读。无隐式fallback旧WAV；失败由上层决定以后做什么，本模块绝不静默换源。

## 5. Producer worker与控制协议

父进程不把JSON快照发给子进程stdin后立即关闭（stdin保留DEVNULL给MLT/pipe简单），而使用**一次性epoch临时租约目录**（系统临时区，非缓存）：

- `snapshot.json`：owner线程对Project做一次canonical `to_json()`不可变快照；父planner以该快照求plan_id/mode，worker加载同一文件，不再读可变Project。
- `launch.json`：sequence_id/base_dir/placeholder path/policy/start_frame/config/plan_id/授权profiles+basis。只装必要数据。
- `status.json`：worker单写者阶段结果；`worker.stderr.log`：独立文件持续写，不与stdout混流，避免管道stderr阻塞。读端只保留tail。

worker流程：

1. 加载snapshot，重新走`plan_audio_export(check_files=True)`，校验mode S1/S2及plan_id等于授权绑定值；拒绝非结构支持/非法授权。
2. 用正式S1或S2 Builder创建**全新Graph**；S2必须有caller提供的真实占位路径，原Builder验证保持；不生成/缓存占位。
3. 创建独立的AudioExportSession/Consumer，在worker进程内独占native；graph/session/consumer IDs不跨epoch复用。
4. 设置raw stdout属性（下面第6节），tractor speed1、只`seek(start_frame)`一次、connect、单次`run`。
5. `run`返回后，**无论rc值先调用Consumer.stop**，然后脱附Consumer、关闭Session/Graph并写cleanup标记；捕获异常写failed status。worker exit0仅当run rc0且清理步骤完成；否则非0使父端拒绝成功。
6. worker只写stdout PCM；所有日志到stderr文件，status原子写（temp+os.replace）。worker不写持久cache、不修改Project。

父端正常完成验证必须同时满足：

- stdout pipe正常EOF，reader线程退出，未发生提前截断；
- worker已退出且returncode==0；
- status最终阶段done：`consumer_run_rc==0`且Consumer.stop已调用、session/graph cleanup完成；
- `delivered_pcm_bytes == expected_pcm_bytes`、mod4==0、无overflow；
-调用方实际`consumed_pcm_bytes == expected_pcm_bytes`、buffer空；
- temp租约成功清理。

**rc0、EOF、expected bytes任一单独都不够。**

## 6. Raw stdout精确属性

worker必须逐项设置并验证set返回0：

```text
target   = pipe:1
f        = s16le
format   = s16le
acodec   = pcm_s16le
ar       = 48000             # 来自已授权plan，仍仅48k policy
ac       = 2
vn       = 1
real_time= -1
```

- `s16le` raw PCM，仅连续payload，无RIFF/WAV header、无text markers、无status混入stdout；父端若检测到非整4byte尾/超长按完整性失败。
- 1841已证只设format/target会误选MPEG muxer，必须保留上述已验证组合；是否还需显式`an=0`等不改动已验证属性集，除非原型重新验证。
- 本轮只stdout，不实现Feeder需要的streaming WAV封装、不写WAV cache；以后消费端自行用expected bytes建头是另一层。

## 7. 精确长度：需在编码前确认与7C-1规则的统一

1842的55例真实MLT raw/canonical证据给出统一规则：

```text
exact = remaining_frames * sample_rate * fps_den / fps_num
expected_sample_frames = nearest_integer_half_up(exact)  # nonnegative，纯整数有理数
expected_pcm_bytes = expected_sample_frames * 4
```

例子：30000/1001的1帧=1601.6→1602 samples；30帧=48048 exact。不得用float累计或逐帧舍入。Seek后的suffix建议对`remaining_frames=total_frames-start_frame`按同一规则求，不能简单用round(total)-round(prefix)（可能产生边界差）。

**需确认的现有不一致：**上一提交`3a742cc`的7C-1完整性补丁为稳妥把非整数预期直接拒绝（31帧@30000/1001=49649.6会FAILED），当时只保留“可整除”的7个样本边界。1842实际证明了更广的最近整数规则；7C-2验收要求完整帧率边界，建议编码时把共享`expected_pcm_sample_frames`统一为纯整数nearest-half-up，并让7C-1 WAV与7C-2 stream使用同一长度函数/同一证据。对半整数x.5在1842尚无专门实测；规则明确为0.5向上，并增加真实MLT回归确认绑定。此项不是放宽codec授权，也不是容差放行。若负责人希望WAV保持严格整除而stream允许最近整数，则两者同一工程预期长度会不同，不推荐。

## 8. 终态判定优先级（避免rc0误报）

1. 调用方显式confirmed cancel且尚未COMPLETED → `CANCELLED_BY_CALLER`（rc什么值都不当成功）。
2. worker启动/图/Consumer异常、status明确failed或正常EOF后非0 → `CONSUMER_ERROR`/`PROTOCOL_ERROR`。
3. bytes非4倍数或received>expected → `INTEGRITY_MISMATCH`。
4. stdout EOF时received<expected（即使rc0）→ `EARLY_EOF`。
5. received==expected、消费者未取完/主动close丢buffer → 不得COMPLETED；取消/未完成。
6. rc0/status正常/cleanup正常但consumed<expected → 不成功。
7. 只有第5节全部条件成立 → `COMPLETED`。

提前EOF/Consumer失败后，已经取走的前缀仍可能被下游看见，无法撤回；模块只能保证**绝不把该epoch标成功/不发布success result/不静默回退**。上层不得把失败前缀拼接到旧WAV视为完成。

## 9. stop/close重点顺序

主动stop（reader可能阻塞等待容量、writer可能阻塞stdout）：

1. 原子设cancel并notify Condition；阻塞read_chunk唤醒；不等待buffer被消费空。
2. 若worker仍alive，父端terminate（Windows TerminateProcess）；等待有界；超时kill；再wait。
3. 子进程死亡→OS关闭其stdout写端→阻塞reader read返回/失败；join reader线程，确认已退出；此时才safe关父端pipe/日志句柄。
4. 丢弃有界buffer并记discarded_bytes；清理epoch租约目录；result=CANCELLED（若wait/kill/join失败则FAILED/CLEANUP_ERROR，并保留诊断，不谎称回收成功）。
5. 不调用Qt main、不调用旧WAV回退、不写success cache。

正常完成：等stdout EOF→join worker→读status/核rc/bytes/cleanup→consumed验证→COMPLETED→close清除句柄/租约。
不能用“用户buffer满”推断CPU/RSS已降；cancel直接终止子进程。

## 10. 授权门槛

`start_pcm_stream`必须显式传`AudioDecodeAuthorization`，绑定**父端从不可变快照导出的plan_id**；worker重新plan后再核对同一ID。无授权/错plan/非法对象都在spawn前后明确拒绝，不自动mint。7C-1的fixture-scoped声明仍不是生产verifier/registry；7C-2不做AAC宽白名单。授权不因stream正常而改变policy（仍默认48k、≤3音轨/视频轨）。

## 11. 计划测试/验收（编码后；本轮未运行）

### 正确性
- S1/S2 raw stdout对7B-3 canonical/已知WAV PCM payload SHA-256/bytes exact；7fps、3音轨/3视频、trim/gap/overlap/尾静音、AV位置。
- 非整除最近整数边界（如30000/1001 1/2/3/31帧）raw bytes、WAV payload、expected一致；tie规则专项。
- start_frame suffix各档对canonical后缀SHA/bytes exact；不完整后缀不成功。
- 正常EOF状态/结果COMPLETED；rc0但短流→EARLY_EOF，rc0长流/non-aligned→INTEGRITY，worker异常→CONSUMER_ERROR；不静默fallback。

### 反压/并发接口（非UI接入）
- 不调用read直到buffer满：peak<=cap，received plateau，reader线程仍alive，worker被pipe阻塞；恢复drain后全bytes/SHA exact。
- 长/短/已满/空/启动阶段stop：终止阻塞read/write，reader线程/子进程/句柄已释放且结果CANCELLED；时限断言；失败不成功。
- 不消费调用finish不得成功；EOF后仍有buffer时状态SOURCE_EOF；最终b""仅正常COMPLETED。
- 连续多epoch创建→完整消费→finish→close，每epoch新PID，无残留worker/reader线程/handles/temp租约；旧epoch stop后新epoch成功。
- 故障epoch（截断/异常退出）后同进程重新创建正常epoch并完整exact，无残留状态。
- 不接Qt/Feeder测线程归属；所有阻塞API只在测试专用工作线程调用，记录证明生产者/reader不在调用线程。

## 12. 待确认的接口决策

1. **进程边界**：接受每epoch独立MLT子进程；`AudioExportSession.start_pcm_stream`作为classmethod launcher返回supervisor handle，不使用已有graph-owning Session实例。这样牺牲一点启动开销换取可靠强制停止/崩溃隔离。
2. **长度规则统一**：将7C-1严格整数预期升级为已由1842验证的纯整数nearest-half-up共享规则，7C2/7C1共用；确认x.5 half-up。
3. **读取失败语义**：`read_chunk`正常b""只代表verified COMPLETED；提前EOF/异常/取消用typed exception携带result；finish不自动丢buffer冒充成功。
4. **有界范围**：只硬保证Python用户buffer有限；不承诺不消费时MLT子进程CPU/RSS立即停止（1842已证内部继续约1.2s）。取消直接终止子进程。
5. **生产授权器仍未实现**：继续显式fixture/调用方attestation，不放宽AAC。

以上确认后再开始编码；此轮只设计，不提前加入stdout、无新worker、无测试代码。
