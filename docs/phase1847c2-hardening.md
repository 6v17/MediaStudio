# Phase 1.8.4-7C-2 — 生命周期与 Worker 协议加固

## 0. 结论

在`8b97ebc`连续PCM实现之上，仅加固PCM模块生命周期/协议；未接正式播放，未改TimelineWindow/Feeder/旧WAV/预览/Compiler默认/UI，未改`expected_pcm_sample_frames()`。

- 版本：`0.32.2a0`（顶部摘要已同步最终严格rc类型加固；下述追加节为同版内容）
- PCM模块：**36 passed in18.18s**（原17 + 加固14 + 严格rc类型5）
- 全量：**Python 240 passed in101.06s**
- 最终无残留pcm_stream worker/fake进程、无`mediastudio-pcm-*`租约。

## 1. 修改文件清单

|文件|修改|
|---|---|
|`src/mediastudio/engines/mlt/pcm_stream.py`|明确进程退出/reader/pipe/lease清理结果；terminate→有界wait→必要时kill→再次有界wait；无法确认退出保留租约并CLEANUP_ERROR；最外层协调器异常改为锁外阻塞清理；worker status PID/runtime根/版本/binding/授权绑定校验；使用真实worker解释器使Popen PID与status PID一致。|
|`src/mediastudio/engines/mlt/pcm_stream_worker.py`|重新plan后验证launch授权profiles/basis/plan_id绑定；Builder后核验runtime根/版本/binding；done status回报授权与runtime字段。|
|`tests/pcm_stream_fake_worker.py`|仅测试替身补合法runtime/auth字段与错误status注入模式。|
|`tests/test_pcm_stream.py`|保留原17测试，新增14项异常/协议/并发加固测试。|
|README/version/docs|文档版本摘要。|

## 2. Worker退出确认与清理结果

`PCMStreamResult`新增/明确的审计字段：

- `worker_exited`：仅当真实进程poll/returncode非None为true。
- `worker_returncode`、`forced_terminated`、`cleanup_error`。
- `reader_exited`、`pipe_closed`、`lease_cleanup_ok`。
- `worker_cleanup_verified`只在worker协议/资源全部核验通过时为true；协议不匹配或资源失败不得为true。

`_terminate_worker`顺序：

1. 若poll显示仍alive：forced=True，调用terminate。
2. 以`_TERMINATE_TIMEOUT`有界wait；未确认退出则poll后进入kill。
3. 调用kill并以`_KILL_TIMEOUT`再次有界wait。
4. 最终`poll()/returncode`仍None → `worker_exited=False`、`cleanup_error`明确记录，`worker_returncode=None`。

`_release_resources`：

- worker未确认退出：不rmtree工作租约、不关闭可能仍被reader使用的pipe、不报告lease_cleanup_ok；保留诊断，资源释放结果false。
- worker退出但reader未退出：不宣称pipe/lease清理成功。
- worker与reader均退出：关闭pipe；确认closed后才继续；有界重试删除租约（Windows短暂句柄延迟）。
- 仅`worker_exited && reader_exited && pipe_closed && lease removed`时`lease_cleanup_ok=True`。
- 正常EOF资源失败→FAILED/CLEANUP_ERROR；取消清理失败→FAILED/CLEANUP_ERROR（不再CANCELLED伪装干净）；已有故障后清理失败也以CLEANUP_ERROR报告，诊断保留原故障文本。
- `_WORKER_PYTHON`使用真实基础解释器并在worker环境加入venv site-packages；避免Windows venv redirector使Popen PID指向launcher而与实际worker PID不一致。

## 3. 协调器异常路径的锁修复

外层异常兜底不再持有`_cv`执行阻塞操作。新顺序：

1. 短暂取得Condition：确认未terminal、设置FAILING/stop_reading、notify所有等待者，立即释放锁。
2. 锁外执行进程terminate/kill/wait、join reader、关闭句柄、删除租约等所有阻塞I/O。
3. 清理完成后重新取得Condition：唯一提交FAILED终态、result/outcome并notify。
4. 如果清理成功，outcome=`COORDINATOR_ERROR`；如果资源仍无法确认，outcome=`CLEANUP_ERROR`并保留诊断。两者都不是成功。

因此pipe-reader线程在退出finally中仍可取得`_cv`，不会被协调器异常路径持有的锁饿死/死锁；并发read/stop/close等待者都被唤醒并得到同一result。

测试注入真实长流反压、buffer满、reader等待容量时协调器第一轮release抛RuntimeError；同时启动read线程、stop线程、close线程。全部在时限内结束：

- read最终抛`PCMStreamFailure`且result为同一frozen对象；
- stop返回同一FAILED result；
- close返回且句柄/线程/租约清理；
- outcome=COORDINATOR_ERROR，错误信息含注入文本，未COMPLETED。

## 4. Worker状态协议核验

父协调器正常EOF后除Consumer/cleanup外还要求：

- status存在且合法JSON、`stage=done`。
- status `pid`是int且精确等于本次`Popen`启动的worker PID。
- `plan_id`等于父端冻结snapshot计算的plan_id；mode一致。
- worker `runtime_root`规范化后等于父端显式RuntimeLayout根。
- `runtime_version`等于runtime manifest `mlt_version`（并等于代码锁定RUNTIME_VERSION）。
- `binding_version`等于manifest `binding_header_version`。
- status `authorization_plan_id == plan_id`。
- status `authorized_profiles == 父授权profiles`、`authorization_basis == 父授权basis`。
- `consumer_run_rc/consumer_stop_called/graph_closed/cleanup_verified`全部正确。

父端启动前从runtime manifest取得预期版本并写入launch；不因status自报而相信。

worker端：

- 加载同一snapshot重新plan；验证`launch.plan_id`、重算plan_id与`authorization_plan_id`三者一致。
- 验证authorized_profiles为非空合法字符串列表且basis非空；无任何默认/自动AAC授权。
- Builder完成后验证实际runtime根/MLT runtime version/binding与launch预期一致，否则失败非0。
- done status回报pid/plan/mode/runtime根/版本/binding/授权绑定供父端再次核验。

缺失、损坏或任一不匹配→FAILED/PROTOCOL_ERROR（worker自身授权/运行期失败为FAILED/CONSUMER_ERROR携带明确原因），绝不COMPLETED。

## 5. 新增14项故障/并发测试

1. **terminate超时但kill成功**：真实worker忽略terminate；确认terminate调用1次、kill调用1次、最终returncode非None、worker_exited/reader_exited/pipe_closed/lease_cleanup真实true并干净取消。
2. **kill后仍无法确认退出**：真实阻塞worker的terminate/kill/wait均被测试包装为不退出；结果必须FAILED/CLEANUP_ERROR、worker_exited=False、worker_returncode=None、reader_exited=False、pipe_closed=False、lease_cleanup_ok=False、worker_cleanup_verified=False，租约保留；不产生COMPLETED或虚假清理成功。测试收尾另行强制杀死真实进程，原result审计仍保持CLEANUP_ERROR。
3-11. **9种status协议故障**（参数化）：
   - PID不匹配
   - runtime version不匹配
   - binding version不匹配
   - runtime root不匹配
   - authorization plan_id不匹配
   - authorized_profiles缺失
   - authorization basis不匹配
   - status.json缺失
   - status.json损坏非JSON
   全部FAILED/PROTOCOL_ERROR，实际交付/消耗等于expected也不能完成；资源已真实清理时worker_cleanup_verified仍必须false。
12-13. **worker端授权绑定篡改**（参数化）：测试在spawn前改lease launch的authorization_plan_id或删authorized_profiles；真实worker重新plan后拒绝，异常退出，结果为CONSUMER_ERROR，消息含authorization，delivered=0、Consumer未启动、资源清理完成。
14. **协调器异常与锁**：上述真实反压协调器注入异常测试，验证reader可取得Condition锁、并发read/stop/close全部结束、唯一终态COORDINATOR_ERROR、资源释放真实。

保留原17项：真实S1/S2 SHA、phase12 Seek suffix、S1/S2七fps、反压有界恢复、真实阻塞取消、SOURCE_EOF未读拒绝、单owner/timeout、早EOF/额外bytes/异常退出等协议失败、多epoch与取消压力。

## 6. 测试结果与限制

- 定向PCM模块：**31 passed**
- 全量：**235 passed in101.27s**
- 最终无残留worker/fake/lease目录。
- 未改采样规则/nearest-half-up证据工作，未接Feeder/TimelineWindow/旧WAV/UI/Compiler/预览，未宣称正式播放完成。
- 源码venv Windows worker已验证；正式打包worker入口仍未验证。
- 仅修复/验证PCM独立模块，未做正式播放并发/性能验收。

## 7. 追加加固：`consumer_run_rc`严格JSON整数类型

审查发现`isinstance(value,int)`会把JSON `false/true`当int，且`False==0`可能误过清理成功条件。现：

- `_normal_finalize`：仅`type(raw_consumer_rc) is int`时保存`consumer_run_rc`；bool/float/str/缺失时result字段为`None`，不强制转换。
- `cleanup_ok`要求`type(raw_consumer_rc) is int and raw_consumer_rc == 0`；bool不能因等于0通过。
- `_status_protocol_problems`独立检查`type(consumer_run_rc) is not int` →问题；是int但非0也失败。类型问题优先归`PROTOCOL_ERROR`，不进入`COMPLETED`。
- worker正常JSON整数0路径不变；worker端真实Consumer rc是int。

新增5参数化协议故障：`consumer_run_rc`分别为JSON `false`、`true`、字符串`"0"`、浮点`0.0`、字段缺失。替身只写合法PCM全部192000bytes并正常退出0、status其他字段合法；每种结果：

- delivered==consumed==expected192000、worker rc0
- `state=FAILED`、`outcome=PROTOCOL_ERROR`
- result `consumer_run_rc=None`、worker_cleanup_verified=False
- reader/pipe/lease清理真实完成，但绝不COMPLETED
- finish/join同一result，无残留。

本轮未改expected采样函数或任何播放/UI/Feeder/Compiler路径。
