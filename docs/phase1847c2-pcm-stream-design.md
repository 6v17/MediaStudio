# Phase 1.8.4-7C-2 — 连续 PCM stdout 接口与生命周期设计（最终审查修订：finish/join 防死锁，尚未编码）

## 0. 状态与审查修订

本文件只修订接口/线程/进程/失败语义；**没有修改7C-1 `expected_pcm_sample_frames`、没有新增连续流生产代码/worker/测试，未改Builder/Compiler/Host/TimelineWindow/Feeder/旧WAV/UI。** 设计复审通过后才实现。

相对上一稿的修订：

1. 采样数统一为纯整数nearest-half-up仍只是**推荐候选**。在真实MLT S1/S2、非整数、恰好.5 half-up、WAV/stdout、Seek suffix证据完成前，不改7C-1，也不把公式正确当作MLT实际正确。
2. 补充Windows模块级worker入口、显式fresh interpreter/subprocess、spawn禁用对象、MLT DLL/插件/环境/工作目录及未来打包验证。
3. `PCMChunkReader`明确**单Reader单消费线程**；timeout不改状态；超出expected立即失败且绝不扩张buffer。
4. 新增强制**唯一终态协调线程**：Reader只报告事实，消费者只取数据和等待；只有协调器可按完整条件一次性提交COMPLETED。明确finish/join/read_chunk/stop/close并发/idempotence规则。
5. **最终修订：**`finish()`在STARTING/STREAMING或SOURCE_EOF仍有buffer时立即抛StateError，不等待不消费；`join()`同样禁止等待任何还需要消费者继续drain才能推进的活跃状态，只在终态、已接受取消/清理中、或SOURCE_EOF且buffer为空时允许等待。正常流程固定为read_chunk持续读到b""（仅verified COMPLETED）→finish返回frozen result。

推荐架构仍为：**每个play/seek epoch由独立MLT生产者子进程持有全新Graph + Session/Consumer，将raw s16le写到stdout；父进程专用有界reader线程、调用方消费工作线程、一个终态协调线程。** 不把MLT Consumer放进Qt主线程或持久Session。

依据：1841 raw stdout/强制stop清理与rc0不等完整；1842 55例精确长度、有界反压/取消原型；7B-3声明范围PCM exact；7C-1一次性Session与完整性缺口。

## 1. 为什么是“子进程生产者”，不是Qt进程中的Consumer线程

1. MLT native对象只能由创建它的线程/进程拥有，崩溃/堆损坏不能拖垮UI。
2. 阻塞在stdout write的MLT线程不能靠Python条件变量可靠取消；父进程终止整个worker子进程，OS回收native资源/pipe。
3. 每个epoch本应fresh Graph/Session/Consumer，独立进程天然隔离旧epoch。
4. 7C-1一次性WAV Session继续原进程内使用；不把native graph跨进程传递。

## 2. 公共接口（修订稿，待复审）

```python
config = PCMStreamConfig(
    start_frame=0,
    max_buffer_bytes=192_000,   # positive int, multiple4
    read_chunk_bytes=65_536,    # positive int, multiple4 <= capacity
    stderr_tail_bytes=16_384,
)
stream = AudioExportSession.start_pcm_stream(
    project, decode_authorization=grant, config=config,
    sequence_id=None, base_dir=None, placeholder_path=None, policy=None,
)  # classmethod launcher; spawns fresh worker, returns handle immediately
reader = stream.reader        # bounded PCMChunkReader, single-consumer
while (chunk := reader.read_chunk(timeout=...)):
    consume(chunk)            # ordinary consumer worker thread, never Qt GUI thread
result = stream.finish(timeout=...)
```

`start_pcm_stream`建议为`AudioExportSession`**classmethod launcher**，不使用已有native graph的7C-1实例；worker从不可变快照重新plan/build，得到全新Graph/Session/Consumer。旧实例仍仅一次性WAV，没有绕过子进程的捷径。

### 2.1 `PCMStreamConfig`（frozen、启动前验证）

| 字段 | 约束 |
|---|---|
| `start_frame: int=0` | `0<=start_frame<total_frames`；仅该fresh epoch一次seek |
| `max_buffer_bytes: int=192_000` | 正int、4倍数；用户字节buffer硬上限 |
| `read_chunk_bytes: int=65_536` | 正int、4倍数、`<=max_buffer_bytes`；单次请求/pipe读取额度的基准 |
| `stderr_tail_bytes: int=16_384` | 非负int；只保留诊断tail，不混入stdout |

不含授权、Project、Qt对象、placeholder生成/缓存策略；timeout是调用参数。

### 2.2 `PCMStreamState`（只由协调器提交）

- `STARTING`：租约创建、worker启动中；尚未进入数据流。
- `STREAMING`：worker已启动，reader可读/等待容量；包括被用户buffer/pipe反压等待。
- `SOURCE_EOF`：stdout pipe正常EOF且reader已退出；**不是完成**。buffer可能仍有数据。协调器可同时执行worker join/status验证，但未满足全部完成条件前保持此状态。
- `CANCELLING`：已接受取消请求，协调器正在终止/回收；尚未确认资源释放，不提前报CANCELLED。
- `FAILING`：已确定某失败事实，协调器正在终止/回收与记录结果；不提前报FAILED。
- `COMPLETED`：全部六条成功条件满足，协调器原子提交。
- `CANCELLED`：主动取消，进程/线程/句柄资源已按协议回收；绝不成功。
- `FAILED`：提前EOF/Consumer异常/协议/完整性/清理失败等；绝不成功。

`closed`是独立bool；terminal state/result保留到close后供审计。终态一旦提交不可迁移，不存在COMPLETED后再被稍后的stop改成CANCELLED。

### 2.3 `PCMStreamOutcome`

`COMPLETED`、`EARLY_EOF`、`CANCELLED_BY_CALLER`、`CONSUMER_ERROR`、`PROTOCOL_ERROR`、`INTEGRITY_MISMATCH`、`TRANSPORT_ERROR`、`CLEANUP_ERROR`。
`FAILED`可由多个outcome解释；错误对象携带不可变`PCMStreamResult`。不把任何FAILED/CANCELLED当“短一点的完整音频”。

### 2.4 `PCMStreamResult`（frozen终态快照）

- `epoch_id`、`graph_kind`、`plan_id`、`start_frame`
- expected sample frames/bytes
- `delivered_pcm_bytes`（reader读stdout并成功放入buffer的合法bytes，永不超expected）
- `consumed_pcm_bytes`（调用方read_chunk实际取走bytes）
- `discarded_buffer_bytes`、`peak_buffer_bytes`、`observed_excess_bytes`
- `pcm_format="s16le"`、channels2、sample_width2、sample_rate48000
- `worker_pid`、`worker_returncode`、`consumer_run_rc`（若status可见）
- `outcome`、terminal `state`、error code/message
- `source_eof_seen`、`worker_cleanup_verified`、`forced_terminated`、`stderr_tail`、`lease_cleanup_ok`
- authorized profiles/basis

调用方/tests可累加`consumed_sha256`；模块核对delivered/consumed/expected，不能只看rc。SHA不是安全证明。

## 3. `PCMChunkReader`：单Reader单消费线程、硬有界、失败不冒充成功

### 3.1 单消费线程所有权

- `read_chunk`/`try_read_chunk`只由**一个固定消费线程**调用。
- 首次成功进入读API时在锁内记录 `consumer_thread_id=threading.get_ident()`；所有权不转移、不因timeout/暂停释放。
- 其他线程调用read/try → `PCMStreamConsumerOwnershipError`（明确typed错误），不取buffer、不改count/state。需要换线程必须结束旧流并为新epoch新建Reader。
- `request_stop/stop/close`是控制平面，任何普通线程可调用；`finish/join`绝不消费buffer，且**只能在不会要求消费者继续drain的安全状态等待**（精确契约见4.1.1/4.1.2）。正常`finish`由消费owner在读到b""后调用；活跃流/有未消费buffer会立即被拒绝，不会替它drain或自锁。
- 所有阻塞API只能在普通工作线程，绝不在Qt主线程。

### 3.2 有界读取与4-byte对齐

- 专用pipe-reader线程阻塞OS read；单一Condition保护bytearray/counters/state，不在持锁时做OS read。
- `reader.read_chunk(max_bytes=None, timeout=None) -> bytes`：`1<=max<=read_chunk_bytes`且4倍数；默认config值。只返回**非空、长度<=max、4-byte sample-frame对齐**的bytes。buffer无足够完整frame时等待。
- `reader.try_read_chunk(max_bytes=None) -> bytes|None`：无等待；暂无可返回完整frame时None；不释放线程所有权。
- read返回`b""`**仅**表示协调器已提交COMPLETED；提前EOF/Consumer/完整性失败抛`PCMStreamFailure(result)`；主动取消抛`PCMStreamCancelled(result)`。
- `timeout`只是本次等待无数据/未终态：抛`PCMStreamTimeout`，**不改变state、buffer、counters、owner、终态**，可继续读/重试。
- 已交付给调用方的前缀不可撤回；终态FAILED/CANCELLED时它只是部分输出，不能作为成功完整音频/缓存。终态失败后模块不再成功交付数据：协调器清空未消费buffer并计入discarded，随后read抛typed错误；已取走字节保留在result.consumed计数用于审计。

### 3.3 超出expected立即失败，buffer绝不扩张

- Reader每次OS read请求量严格限制为 `min(read_chunk_bytes, max_buffer_bytes-len(buffer), expected_pcm_bytes-delivered_pcm_bytes)`，**永不把expected之外的字节加入buffer**。
- 一旦合法delivered_bytes==expected，reader进入“tail guard”：不再为buffer读取，仅做不写入buffer的有限探测（独立于buffer容量，即使buffer满也会继续看stdout是否有多余byte或干净EOF）。
- 若tail guard读到任何额外byte：立刻记录`observed_excess_bytes`、outcome=`INTEGRITY_MISMATCH`、通知协调器失败；额外字节丢弃/不再扩张buffer，不继续正常读取。协调器终止worker并清理。
- 若EOF时delivered非4倍数 → `INTEGRITY_MISMATCH`；delivered<expected且无更高优先级协议/Consumer失败 → `EARLY_EOF`；delivered>expected不可能进入buffer，只有tail guard观测计数。
- 因而 `peak_buffer_bytes<=max_buffer_bytes`且`delivered_pcm_bytes<=expected_pcm_bytes`始终成立。

### 3.4 反压边界

1842已证用户buffer满后reader停读，OS pipe反压MLT writer；恢复drain后PCM仍完整exact。MLT仍会内部继续约1.2s到自身队列/RSS平台（约250MB），所以只声明**Python用户态buffer/reader累计硬有界**，不声明整个子进程内存立即恒定；stop不等buffer变空。

## 4. 单一终态协调器与线程所有权

| 角色 | 线程/进程 | 唯一职责/禁止 |
|---|---|---|
| 调用方owner | 普通工作线程，非GUI | start/消费read/finish；不直接操作worker/status/native |
| 任意控制线程 | 普通线程，非GUI | `request_stop`非阻塞；`stop/close`会等待但不得在GUI线程 |
| pipe-reader | 父进程专用Python线程 | 只OS read→有界buffer，报告EOF/transport事实；**不判COMPLETED、不terminate、不join worker** |
| **终态协调器** | 父进程每epoch一个专用线程 | **唯一**有资格终止/等待worker、join reader、读status、核对六条件、提交终态、释放句柄/租约 |
| MLT producer worker | 独立子进程 | 独占fresh Graph/Session/Consumer；stdout仅raw PCM；不接触Qt/Feeder |

### 4.1 协调器是唯一完成判定者

Handle、Reader、`finish()`、`join()`、`read_chunk()`不各自实现一套成功判断。它们只修改受锁保护的事实/请求并notify，由协调器线程按状态机推进：

1. `STARTING→STREAMING`：worker启动/reader开始。启动失败由协调器转FAILING→FAILED。
2. Reader正常读至OS EOF：记`source_eof_seen=True`、reader_exited=True；state `STREAMING→SOURCE_EOF`，notify。**此时不COMPLETED，也不清buffer。**
3. 消费线程继续read取走SOURCE_EOF前已缓冲的数据，每次更新consumed/buffer并notify协调器。
4. 协调器可join worker并读取status/cleanup；但只有六条件全真才 `SOURCE_EOF→COMPLETED`。任何次序的操作都不能绕过consumed==expected且buffer为空。
5. `read_chunk`在buffer空且state非终态时只Condition等待；协调器提交COMPLETED后返回b""，或提交失败/取消后抛typed错误。**Reader不会写终态，read_chunk不会自行join/判成功。**
6. `finish`/`join`只查询协调器结果，不设事实、不提交终态、不join/terminate、不判断成功；它们只在第4.1.1/4.1.2节允许的安全状态等待。活跃流不得等待；必须继续read或显式stop。
7. 若消费线程EOF后停止调用read，而buffer仍有数据：协调器不会完成；state保持SOURCE_EOF。必须继续read或stop/close（后者CANCELLED），绝不自动丢buffer并成功。

### 4.1.1 `finish(timeout=None)`契约（检查后的成功结果）

`finish`只在已不需要消费者继续drain时可用。调用时按state/已提交buffer判定，**不等待一个需要drain的状态**：

| 调用时状态 | 行为 |
|---|---|
| `STARTING`或`STREAMING` | **立即抛`PCMStreamStateError`**；不等待、不消费、不改变state/buffer/count/owner/result |
| `CANCELLING`或`FAILING` | 立即抛`PCMStreamStateError`；清理等待用`join()`或`stop()`，`finish`不是清理等待器 |
| `SOURCE_EOF`且buffer非空 | **立即抛`PCMStreamStateError`**；提示继续read或显式stop；不drain、不等待 |
| `SOURCE_EOF`且buffer为空 | 允许等待协调器完成worker join、status、Consumer.stop/Session/Graph cleanup与最终六条件校验；超时仅`PCMStreamTimeout`，不改变状态，协调器继续工作 |
| `COMPLETED` | 立即返回已有frozen `PCMStreamResult`，幂等 |
| `FAILED` | 抛`PCMStreamFailure`，携带已有frozen result（含outcome/bytes/诊断） |
| `CANCELLED` | 抛`PCMStreamCancelled`，携带已有frozen result |

- 在`SOURCE_EOF`且buffer为空处等待时，若协调器最终FAILED/CANCELLED，按上表抛对应typed错误；若成功则返回同一result。等待期间**不替消费者读取/清buffer**。
- `finish`从不触发/代替正常消费，也不被协调器作为完成条件；协调器独立推进，成功不依赖调用过finish。
- 任何timeout都不是终态，不改state、buffer、count、owner或result；可在安全状态重试。
- 因此正常流程固定为：

```python
while (chunk := reader.read_chunk(timeout=...)):
    consume(chunk)        # b"" only after coordinator has committed verified COMPLETED
result = stream.finish(timeout=...)  # already completed; immediately returns stored frozen result
```

该流程不会互相等待：消费owner在STREAMING时只read；读到EOF后继续drain；read返回b""时coordinator已经完成；finish不再等待drain。

### 4.1.2 `join(timeout=None)`契约（只等终态/安全收尾，不是成功API）

`join`是低层等待器，不消费、不drain、不发起正常完成、不重复协调器验证。它也**不得等待任何需要消费者继续drain才能推进的状态**：

| 调用时状态/事实 | 行为 |
|---|---|
| 已终态`COMPLETED`/`CANCELLED`/`FAILED` | 立即返回该终态已有的frozen `PCMStreamResult`（join本身不抛成功检查typed错误；调用方必须检查`outcome`，只有`finish`是checked-success API） |
| `CANCELLING`/`FAILING`，或已`cancel_requested`（即使state尚未从STREAMING切换） | 允许等待协调器完成terminate/kill/wait/reader join/status/cleanup并提交对应终态；取消/故障路径会丢弃buffer，不需消费者drain |
| `SOURCE_EOF`且buffer为空 | 允许等待协调器最终join/status/cleanup/校验，返回其终态result；与finish的安全等待条件相同 |
| `STARTING`或`STREAMING`且无已接受取消请求 | **立即抛`PCMStreamStateError`**；不等待、不消费、不改state/buffer/owner；继续read或显式stop |
| `SOURCE_EOF`且buffer非空且无已接受取消 | **立即抛`PCMStreamStateError`**；需继续drain或显式request_stop/stop，join不替消费者drain |

- `join(timeout)`超时只抛`PCMStreamTimeout`，state/buffer/result不改；流/协调器继续，之后可重试或在安全状态再join。
- `join`允许在已取消/故障清理中由控制线程等待；它不占用消费线程所有权，也不得用来绕过“正常活跃流必须消费”的规则。
- `stop(timeout)`先request_stop，因此可走允许的取消等待路径，返回终态result（成功已先提交则保留COMPLETED）；`close()`同理只走取消/已终态清理路径。普通不需要取消的完成等待使用read→b""→finish。
- JOIN_NOT_SUCCESS：`join`对FAILED/CANCELLED终态返回已有result而不抛typed异常，**绝不表示流成功**；成功必须`result.outcome is COMPLETED`，正常路径由checked-success `finish`确认。

### 4.2 严格成功转换

只有下列**全部**成立，协调器才在锁内一次性提交COMPLETED：

1. stdout正常OS EOF，reader线程已退出且无reader transport error。
2. worker已退出且returncode==0。
3. status证明Consumer.run rc0且Consumer.stop已执行。
4. status证明Session/Graph清理确认完成（native release标记完整）。
5. delivered_pcm_bytes==expected_pcm_bytes，4-byte对齐，observed_excess_bytes==0。
6. 调用方consumed_pcm_bytes==expected_pcm_bytes且buffer空、discarded=0。

任一不满足且非主动取消 → FAILING→清理→FAILED；明确主动取消且未先提交其他终态 → CANCELLING→回收→CANCELLED。空闲/超时不是终态。

### 4.3 并发调用与幂等

- 所有状态/计数/终态转换由同一把 `RLock/Condition`线性化；OS read、proc.wait、thread.join、文件IO都在锁外，由相应线程执行。
- `request_stop`任意线程、非阻塞，只设cancel flag并notify；多次幂等。若已terminal则无效果。
- `stop(timeout)`=request_stop+等协调器终态+等资源回收。多个线程同时stop只是等待同一终态，绝不重复terminate/join。若已COMPLETED，返回原COMPLETED（不能改成功为取消）；若terminal CANCELLED/FAILED返回原result。
- `close()`幂等；若尚未terminal，先request_stop并等待协调器回收；然后确认reader/coordinator线程结束、pipe/文件句柄关闭、临时租约删除。并发close只有一个实际清理，其余等待/返回；terminal state/result保留。
- `finish(timeout)`严格按4.1.1；可被多个线程在合法安全状态等待，不消费、不改变取消意图、不重复验证/join。成功返回同一frozen result；失败/取消抛携带同一result的typed错误。STARTING/STREAMING或SOURCE_EOF有未消费buffer时立即StateError；绝不等待drain。超时只抛Timeout不改状态。
- `join(timeout)`严格按4.1.2；只等终态/已取消或故障清理中/SOURCE_EOF且buffer空。活跃流无取消或EOF有未消费buffer时立即StateError，不隐式消费、不等待drain。终态返回已有result，超时只抛Timeout不改状态；join不是checked-success API。
- `read_chunk`与`stop/close`并发：stop通知后协调器转CANCELLING、终止worker；wait中的read变CANCELLED并抛；不会卡死。`read_chunk`与`finish`并发：活跃时finish立即StateError不等待；只有SOURCE_EOF且buffer空时finish可等待，此时read只可能等终态，不消费/不形成循环等待；READ仍仅owner；coordinator仍唯一定终态。
- 正常终态提交与stop竞争按锁内顺序：若COMPLETED已先提交则stop保留成功；若stop先被接受且无更高优先级已确定故障则取消胜出。已观察到的INTEGRITY/CONSUMER/PROTOCOL故障先于用户取消时FAILED，不能被CANCELLED掩盖；结果保留诊断。
- 协调器等待清理不得无限：terminate后超时kill、wait/join有界；若仍无法回收，终态最多FAILED/CLEANUP_ERROR并保留alive诊断，绝不谎称资源已释放；后续close继续安全尝试/wait，不创建新epoch共用问题资源。

## 5. Windows worker启动与环境（设计补充）

### 5.1 模块级入口、显式新解释器

建议生产worker模块 `mediastudio.engines.mlt.pcm_stream_worker`，提供模块级 `main(argv:list[str]) -> int`，底部标准 `if __name__ == "__main__": raise SystemExit(main())`。**不能用局部函数、lambda、闭包、实例方法作为进程target。**

采用显式 `subprocess.Popen` 启动fresh解释器/打包worker，只传argv中的一次性租约目录/启动manifest路径等原语；不依赖父进程内存继承，不把已创建对象pickle给子进程。若未来某个打包入口采用`multiprocessing` spawn，同样只允许纯原语/模块级函数，**绝不允许传PySide/Qt对象、QApplication/Window、MLT `mlt7`句柄、Graph/Session/Consumer、RuntimeLayout中的native对象、lambda或父进程可变状态**。Project也只通过canonical JSON快照文件传，worker重新加载。

worker顶层/入口不import PySide6、Qt、TimelineWindow、Host或Feeder；只加载标准库、core.project、planner、S1/S2 Builder、raw worker内部与runtime。可由诊断status报告`qt_imported=False`帮助测试；正常stdout只有PCM。

### 5.2 可执行文件/模块解析抽象

不能假设永远可用 `sys.executable -m module`：

- 源码/venv：由可信应用配置给出venv Python可执行文件、已安装/工作区源码模块路径；不依赖父进程偶然PYTHONPATH或当前shell。
- 未来打包：需要独立worker exe或打包入口在任何Qt初始化之前识别worker标记并分派到同一模块级main；不能把Qt主程序随便 `-m` 当worker。具体打包技术本轮不选/不实现，但接口应允许 `PCMStreamWorkerCommand`/launcher由部署层提供，manifest记其路径/版本/hash。
- 父进程只传绝对lease/manifest/RuntimeLayout根等plain strings；worker working directory用应用管理的中性目录或租约绝对目录，不依赖GUI进程CWD，不把repo源码目录隐式加进打包运行时依赖。

### 5.3 MLT runtime初始化（worker自己完成，不继承已初始化状态）

父进程用既有`RuntimeLayout.default()`/显式受控 `MEDIASTUDIO_RUNTIME_DIR`解析runtime根，把**纯路径**传给worker；worker必须调用 `prepare_environment(layout)`/`initialize_mlt(layout)`（或封装相同语义），不能因为父进程已导入MLT就假设DLL已在该子进程加载。现有机制需覆盖并验证：

- `os.add_dll_directory(layout.bin_dir)`并保持cookie引用直到worker退出；PATH前置bin（Windows DLL解析）。
- `MLT_DATA`、`MLT_PROFILES_PATH`、`MLT_PRESETS_PATH`、`MLT_REPOSITORY`指向该runtime的data/profiles/presets/modules；worker调用`Factory.init(layout.modules_dir)`加载core/avformat/plus。
- `sys.path`加入runtime python binding目录并导入对应CPython版本`mlt7`；不混入Qt MLT插件/另一份Qt runtime。
- 从父环境复制必要OS变量，但构造受控worker环境：清除/不传递 `QT_QPA_PLATFORM`、`QTWEBENGINE_*`等GUI专用项；Python模块搜索采用部署层明确值；MLT路径由runtime显式覆盖，`MLT_LOG_LEVEL`受控（建议warning）；日志写租约stderr文件，不写stdout。
- status回报实际runtime root/version/binding version/所需service可用性；父协调器验证与启动manifest预期一致，不匹配→FAILED，不试运行未知DLL。

### 5.4 未来打包启动验收（本轮不实现）

设计批准/编码后的启动验收既跑源码venv，也跑实际打包产物：

- 从项目外的不同CWD启动worker，打包环境没有源码树sys.path也能import模块入口/main。
- worker无Qt模块导入、不创建QApplication、不靠父进程MLT状态；独立加载锁定runtime，service core/avformat/plus可见。
- runtime根/插件缺失、版本/hash不匹配、DLL目录不可用、打包入口不支持worker时明确启动FAILED/诊断，不产生看似正常空流，不崩溃GUI。
- `MEDIASTUDIO_RUNTIME_DIR`显式覆盖与默认安装路径都验证；构建产物manifest包含worker入口/helper完整性校验。
- 这些是编码后验收；当前只写入设计，不创建Worker或修改打包。

## 6. Producer控制协议与raw stdout

父端创建一次性epoch临时租约（系统临时区、非cache）：`snapshot.json` canonically冻结Project、`launch.json` primitive参数、`status.json` worker单写者原子更新、`worker.stderr.log`独立日志文件。owner先冻结snapshot，再以同一个snapshot导出的plan_id绑定授权；worker加载同一snapshot重新plan并验证，不读可变Project；S2 placeholder仍由caller提供并重新验证，不生成/缓存。

worker流程：加载→重新plan/校验授权→fresh S1/S2 Builder图→fresh Session/Consumer→设置属性→tractor speed1/seek(start)一次→connect/run一次→返回后**无论rc先Consumer.stop**再释放Consumer/Session/Graph→写cleanup status。状态缺失/损坏/阶段不符→PROTOCOL_ERROR，不成功。

stdout属性逐项set并检查0：

```text
target=pipe:1; f=s16le; format=s16le; acodec=pcm_s16le;
ar=48000; ac=2; vn=1; real_time=-1
```

raw payload only，无WAV头/日志/status。只设format/target会误选MPEG muxer（1841），保留已验证组合。正常EOF后父协调器按第4.2节核status/rc/cleanup/实际bytes。

## 7. 精确长度：统一规则须先完成真实MLT证据门，不改7C-1

### 7.1 候选规则

```text
exact = F * R * D / Q          # F frames, R sample_rate, fps=D/Q
N = floor((2*F*R*D + Q) / (2*Q))   # pure integer nearest-half-up, no float
expected_pcm_bytes = N * channels2 * sample_width2
```

对suffix取`F=total_frames-start_frame`直接求；不能先round整段再减round前缀（已有反例，见7.3）。进位/divmod全部整数。**公式只是候选，不是实际MLT证据，更未批准改共享函数。**

### 7.2 现有7帧率覆盖不到恰好.5，需专门非生产probe grid

R=48000时：30/25/24/60/24000:1001每帧samples为整数；30000/1001=8008/5（五分之一小数）；27000/1001=16016/9（九分之一小数）。现有7帧率没有恰好.5边界。因此验证half-up tie必须另建有证据的测试专用rational网格，不能只测1/2/3/31帧算术。

候选probe grid：fps=256/1，48000/256=375/2；F=1 exact187.5→188，F=2=375，F=3=562.5→563，F=7=1312.5→1313。它是分辨率极端的验证网格，**不等于扩展正式支持fps列表**。若真实MLT S1/S2无法稳定生成/输出该网格，则half-up tie证据不成立，不能凭公式/浮点替代放行。

已有非整数向量（实际MLT必须核对）：30000/1001 F1=1601.6→1602、F2=3203.2→3203、F3=4804.8→4805、F5=8008 exact、F29=46446.4→46446、F30=48048 exact、F31=49649.6→49650；27000/1001 F1=1779.555…→1780、F2=3559.111…→3559、F3=5338.666…→5339、F5=8897.777…→8898、F31=55165.111…→55166。

### 7.3 真实MLT验证计划（先证据后改代码）

用验证脚本/研究harness，不改7C-1实现、不把研究图接正式路径：

1. **S1纯音频**与**S2真实H.264占位**分别构建fresh Graph/Session/Consumer，不用一项推断另一项。S2 probe grid需真实匹配fps的全时轴无音频H.264占位；若不可得则该项未验证。
2. 每个向量：一次完整WAV Consumer的实际PCM payload frames/bytes、raw stdout实际收到bytes，都必须等于N*4；不仅比算术，还比WAV payload与stdout累计bytes/SHA逐byte一致，stdout正常EOF、Consumer正常清理；记录CRC/SHA/样本数/rc异常（rc0但短仍失败）。
3. **Seek suffix单独新建Graph/Session/Consumer、从指定start seek一次后单次run**，同时测WAV/stdout suffix实际payload长度/SHA与直接公式N(F-start)一致。特别选择naive相减错误的向量：30000/1001总31帧start2余29帧，direct46446 vs `round31-round2`=46447；27000/1001总30 start4余26 direct46268 vs相减46269；27000/1001总31 start1余30 direct53387 vs相减53386；256/1总30 start1余29 direct5438 vs相减5437（正是.5边界）。
4. 覆盖七种已声明fps非整数/整数向量、S1/S2、WAV+stdout+suffix；额外256/1 tie probe仅验证舍入证据，不直接加入支持声明。
5. 证据完成并复审通过后，才在单独修改中把共享`expected_pcm_sample_frames`统一为nearest-half-up，并更新7C-1完整性测试/7C-2使用同一实现；若MLT实际不符，停止统一并保持7C-1严格行为，不静默宽松。
6. 此证据门完成前，7C-1 `3a742cc`代码原样保留。

## 8. 失败与终态优先级（协调器单一判定）

1. 协调器已先观察/接受的完整性/协议/Consumer故障→FAILED，对应用outcome；不能由稍后cancel掩盖。
2. 无已确定故障时，明确cancel在COMPLETED提交前被接受→CANCELLING→CANCELLED；COMPLETED提交后不被改。
3. bytes非4倍数或tail guard观测extra→INTEGRITY_MISMATCH；不把extra装入buffer。
4. stdout EOF而delivered<expected（even rc0）→EARLY_EOF/FAILED。
5. worker/Consumer/status/cleanup任何一项失败→CONSUMER_ERROR/PROTOCOL_ERROR/CLEANUP_ERROR。
6. 只有第4.2节全部六条真且无cancel/fault→COMPLETED。

## 9. stop/close重点顺序（由协调器执行）

request_stop只flag+notify。协调器CANCELLING：不等待消费者drain；若worker alive则terminate→有界wait→超时kill→wait确认退出；子进程退出使pipe EOF/failed，reader退出并join；此时才关闭父pipe/日志句柄；清buffer计discarded、删租约；提交CANCELLED并notify。wait/kill/join失败不谎称回收成功，CLEANUP_ERROR并保留诊断。正常收尾也由协调器join worker/status/cleanup与终态提交，Reader/Handle不自行清理竞争。stop/close不写success cache、不静默切旧WAV、不接Qt main。

## 10. 授权门槛

`start_pcm_stream`必须显式传plan-bound `AudioDecodeAuthorization`，父端从冻结snapshot算plan_id，worker重算后必须一致；无授权/错绑/非法对象在spawn前拒绝，worker再次校验。无自动AAC授权、无默认grant；7C-1 fixture attestation不是生产verifier/registry，本轮不放宽。授权不改Policy：48k、≤3音轨/视频轨默认。

## 11. 验收矩阵更新（编码后）

### 采样证据门（先于共享函数修改）
- S1/S2真实MLT逐项：七帧率整数/非整数向量、整数向下/向上舍入；256/1候选tie half-up F1/3/5/7；完整WAV实际frames/bytes=stdout实际bytes=N*4，payload SHA一致。
- Seek suffix单独fresh图/Session/Consumer；start2/4/1等direct-vs-naive反例；WAV与stdout均exact；256/1总30帧start1的tie suffix为5438案例。
- WAV或stdout任一不符/提前EOF/rc异常即证据失败，不修改7C-1、不放宽。

### Reader/协调器
- 单消费线程：owner线程可读；另一线程read/try拒绝且不改buffer/count/state；timeout后owner保留、state不变、可重试。
- SOURCE_EOF时buffer未空仍可读；不读不COMPLETED；finish buffer非空立即StateError；join buffer非空且无取消也立即StateError；stop可从其他线程打断阻塞read并CANCELLED。
- finish状态表逐项：STARTING/STREAMING立即StateError且不等待/不消费/不改state/buffer/count/owner；CANCELLING/FAILING立即StateError；SOURCE_EOF空buffer允许等待最终验证；COMPLETED返回已有result；FAILED/CANCELLED抛携带已有result的typed错误；timeout不改状态。
- join状态表逐项：STARTING/STREAMING无取消立即StateError（不得等待正常完成）；SOURCE_EOF有未消费buffer无取消立即StateError；SOURCE_EOF空buffer可等收尾；request_stop后的CANCELLING可等清理；终态返回已有result且不表示成功；timeout不改状态。特别构造“buffer已满、producer反压、消费owner暂不read”的场景调用finish/join，必须立即StateError而不是挂起。
- 正常序列固定read_chunk→b""（仅COMPLETED）→finish立即返回同一result；finish从未调用也不阻塞协调器完成；EOF后仍有buffer不读永不COMPLETED。
- 不消费：peak<=cap、delivered<=expected、reader阻塞/worker pipe阻塞；恢复drain exact；额外byte在buffer满或不消费时也立即辨识失败、不扩张buffer。
- 成功六条缺一不可：提前EOF rc0→EARLY_EOF；额外bytes→INTEGRITY；rc非0/cleanup标志缺失→CONSUMER/CLEANUP；worker正常但consumed不足→SOURCE_EOF不完成；只有全真→COMPLETED。
- finish/read/join并发：活跃时finish/join立即StateError；合法SOURCE_EOF空buffer时多个等待者返回/抛出同一终态result，不drain；stop并发只一次terminate/join；close幂等；正常提交后stop不改终态；故障先于取消保持FAILED。
- 多epoch顺序创建/消费/finish/close，新PID；旧epoch cancel后新epoch exact；故障后同进程fresh Session恢复；无worker/reader/coordinator残留、无pipe/句柄/temp租约残留。

### Windows启动/打包（未来环境验收，不要求本轮实现）
- 模块级入口`python -m`源码venv和打包worker；CWD项目外；无Qt import；独立runtime init与Service验证；MLT_REPOSITORY/DATA/Profiles/PATH/DLL正确；runtime缺失/版本不匹配→typed start failure无假流；打包产物实际启动通过后才对外放行。

## 12. 设计状态

全部审查意见已落实：采样规则仍是证据候选且不改代码；Windows启动契约；单消费线程/超时/overflow/失败前缀；单一协调器终态与并发幂等；最终修订明确`finish()`/`join()`的合法等待状态，绝不等待需要消费者继续drain的活跃流，正常流程为read到b""→finish返回结果。**本轮只提交修订设计，等复审；不开始7C-2编码。**
