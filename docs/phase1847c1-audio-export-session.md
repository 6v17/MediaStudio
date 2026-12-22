# Phase 1.8.4-7C-1 — 独立 AudioExportSession

## 状态

**7C-1完成：新增独立生产`AudioExportSession`，接管S1/S2 Builder产出的图及一次性WAV渲染的MLT Consumer生命周期。** 7C-2连续PCM stdout/背压/Seek epoch、7C-3生命周期验收、Feeder/TimelineWindow/旧WAV/UI/占位缓存均未实现或修改。

- 模块：[audio_export_session.py](../src/mediastudio/engines/mlt/audio_export_session.py)
- 测试：[test_audio_export_session.py](../tests/test_audio_export_session.py)
- 从`mediastudio.engines.mlt`导出Session、状态/错误类型、授权/结果类型。
- 版本：`0.30.1a0`（审查后补WAV完整性校验）
- Session真实MLT/单元测试共22项；全量 **Python 204 passed in88.05s**。

## 1. 职责边界：Builder只出图，Session持生命周期

```python
graph = build_s1_audio_graph(project, ...)       # 或 build_s2_audio_graph(... placeholder_path=...)
with AudioExportSession(graph) as session:       # 所有权交给Session
    result = session.render_wav(
        output_path,
        decode_authorization=AudioDecodeAuthorization(plan_id=session.plan.plan_id, ...),
    )
```

- `AudioExportSession(graph)`只接受未关闭的生产`S1AudioGraph|S2AudioGraph`；不接受任意对象/已关闭图。
- 构造后Session拥有图生命周期，调用方不得另用/close graph。Session完成后仍持图直到`close()`；`close()`调用graph.close释放native对象。
- Builder未改；没有把Consumer/Session/Worker加进Builder。
- Session只实现**一次性完整WAV渲染**，用于建立Consumer生命周期边界。`render_wav`明确只接受`.wav`；它不是continuous stdout，不提供字节流/管道/尾随EOF接口。

## 2. 状态机与多次/关闭规则

`AudioExportSessionState`：

- `READY`：持有图，尚未渲染。
- `RUNNING`：Consumer设置/连接/执行期间；阻止并发close。
- `COMPLETED`：一次WAV成功校验并原子发布，Consumer已脱附；Graph仍待close。
- `CANCELLED`：运行期间收到stop信号；不发布目标，不留partial。
- `FAILED`：设置/渲染/发布失败；不发布错误结果，Session不能重试。
- `CLOSED`：图和Consumer native引用已释放，幂等。

特性：

- **single-use**：一个Session只允许一次`render_wav`；再次调用（包括COMPLETED/FAILED/CLOSED）由`AudioExportSessionStateError`拒绝。7C-2每个新epoch必须创建新Session/Graph。
- `consumer_attached`只在运行期true；成功/取消/失败/关闭后必须false。
- `close()`幂等；若RUNNING则拒绝并发close，要求先stop并等待阻塞owner进入终态，再由owner close。
- `stop()`仅RUNNING有效：设置取消信号并调用当前Consumer.stop；非运行状态返回False。阻塞Consumer owner最终观察并清理。**7C-1没有新增管道线程/背压/Seek队列；真正连续stdout的停止与EOF验收属于7C-2。**
- context manager退出自动close。

## 3. 一次性WAV渲染与原子发布

`render_wav(output_path, *, decode_authorization=None) -> AudioExportResult`：

1. 在创建任何Consumer/触碰输出前检查状态、显式授权和授权`plan_id`完全匹配；用精确有理数计算预期PCM sample frames，无法整除则进入FAILED且不创建Consumer。
2. 仅接受`.wav`输出；在目标目录创建唯一隐藏partial WAV路径。
3. 创建`mlt.Consumer(graph._profile, "avformat")`，校验valid；Session保存当前Consumer引用。
4. 配置`format=wav,acodec=pcm_s16le,ar=图采样率,ac=2,vn=1,real_time=-1`；tractor speed1/seek0/connect/run。
5. 检查stop标志和返回码；读取WAV头验证2ch/16-bit/图采样率，**精确比较`getnframes()`与预期sample frames**，并实际读完PCM payload验证字节数恰为`expected_frames*channels*width`。
6. **只有完整成功后才`os.replace(partial, output)`**。
7. `finally`调用Consumer.stop并脱附native引用；无论成功/失败/取消，partial若仍在即删除。目标已有文件不会在失败时被partial覆盖。

`AudioExportResult`冻结，含：

- `plan_id`、`graph_kind`、`output_path`
- `sample_rate`、`channels`、`sample_width_bytes`、`sample_frames`、`pcm_bytes`
- 实际采用的授权profiles与basis，便于日志解释

`AudioExportRenderError`覆盖Consumer不存在/property/connect/run失败、空输出、WAV契约不符、原子发布失败等；底层异常保留cause。取消使用`AudioExportCancelled`。

### 3.1 完整性修正：不能用`sample_frames > 0`代替完整时长

审查指出提前EOF/截断WAV可能头合法、Consumer返回0、但只有半段PCM；仅检查正帧数不足。现`expected_pcm_sample_frames(total_frames,fps_num,fps_den,sample_rate)`只用正整数运算：

```text
numerator = total_frames * sample_rate * fps_den
expected_frames, remainder = divmod(numerator, fps_num)
```

- 输入必须正int（拒绝bool/float/≤0）；
- `remainder != 0`即有理数不能精确落在整数sample边界时，抛`AudioExportCompletenessError`并进入FAILED，不用float猜测四舍五入；
- 已有验证的30/25/24/60/30000:1001/24000:1001/27000:1001帧率边界全部保持精确；
- WAV头`getnframes()`必须精确等于expected（少了/多了都拒绝）；
- 同时完整流式读完PCM，实际字节必须精确等于`expected_frames * channels * sample_width`，保护“头声明完整但物理数据被截断”的情况。

只有三项同时成立才`os.replace`。完整性失败统一`AudioExportCompletenessError`（`AudioExportRenderError`子类）、状态FAILED；旧目标不覆盖、partial删、Consumer脱附、Session仍可close。

## 4. decode_profile_authorized仍是显式运行时门槛

新增冻结值`AudioDecodeAuthorization(plan_id, profiles, basis)`：

- `plan_id`必须非空str，并**必须等于Session图的实际`plan.plan_id`**；
- `profiles`规范化为非空字符串tuple，`basis`非空；
- 没有默认授权、没有全局AAC/任意编码自动授权、没有根据7B-3通过结果自动mint。

`render_wav`不传授权、传非授权对象或绑定其他plan，都在Consumer创建/输出触碰前拒绝。`None`不会默认放行。

**这个值对象是调用方显式声明，不是密码学证明或安全沙箱。** 7C-1不实现生产profile verifier/registry；测试用fixture-scoped授权，明确记录其basis。未来正式集成必须由验证过实际media/decoder profile的授权者产生授权，AAC未锁定profile仍不得因测试样例或矩阵通过而放宽。

测试`phase12`含AAC音频：无授权时直接拒绝；只有测试明确给出仅该fixture的scope后才渲染成功，并记录该scope，不写生产AAC allowlist。

## 5. 真实MLT测试

### 5.1 S1完整授权与成功生命周期

- 已知30帧WAV源，S1 Session初始READY，无Consumer，不自动授权。
- 不传授权→`AudioExportAuthorizationError`；状态仍READY、无输出/partial。
- 错绑plan_id→同样拒绝；非法授权对象→拒绝；均无Consumer。
- 正确fixture授权→COMPLETED、Consumer脱附、结果48000/2ch/2bytes/48000frames/192000bytes；WAV raw逐byte等于已知源。
- partial清空；完成后`stop()`返回False；第二次render被StateError拒绝且不新建Consumer。
- 完成后Graph仍由Session持有；close后Session CLOSED、graph.closed/`_tractor=None`/owned清空，重复close幂等。

### 5.2 S2含AAC真实phase12与成功生命周期

- 真实phase12（3视频/2 AAC音频轨）+真实无音频H264占位，由S2 Builder建图，Session接管。
- 不传授权即拒绝，无Consumer/输出；测试fixture-scoped授权后才渲染。
- 输出384000frames/1,536,000bytes，SHA-256：`22ec5d2c3e2a5a3774db018a533c22ae84f25dfd9f364e8ae1f88e0d8aa75653`，与canonical/7B-3矩阵一致。
- COMPLETED后Consumer脱附；close后S2 graph.closed/`_tractor=None`/owned清空；无partial。
- Plan policy仍仅48kHz；fixture授权不改变Policy。

### 5.3 发布失败清理与可关闭性

- 把目标路径设为已存在的同名目录，Consumer完整run后最终`os.replace`失败。
- Session在FAILED、Consumer脱附、partial删除、目标目录保持不动；没有把partial当失败结果发布。
- FAILED session不能第二次render；Graph仍由Session持有，close后仍可完整释放native引用。

### 5.4 授权值验证

- profiles可规范化为tuple且可hash；空profiles/空plan_id/空basis拒绝。
- `AudioExportSession`拒绝任意非S1/S2图对象。

### 5.5 完整性/截断修正测试（18项新增参数化/场景）

- 7种已验证fps帧数的精确预期sample frames全部通过（30→48000、25→57600、24→60000、60帧@60→48000、NTSC三种→48048）。
- 不可精确表示例：31帧@30000/1001预期49649.6，必须拒绝，不float-round成49650；bool/float/零/负/非正fps等无效输入同样拒绝。
- 非整数预期路径通过真实S1 Session触发：状态FAILED、无Consumer/输出、既有目标sentinel保持不变、partial无、Graph close正常释放。
- `payload_short`真实把partial WAV物理数据截半：头仍声明的48000帧，但实际payload不足，拒绝发布。
- `header_short`/`header_long`：头分别少1/多1帧，均精确拒绝。
- 三种故障均确认：状态FAILED、Consumer脱附、旧目标sentinel完全未覆盖、无partial残留、Graph仍可close并释放native引用。

## 6. 未实现 / 未修改

- **未实现continuous PCM stdout**、每epoch Session创建策略、管道读线程、阻塞/背压、EOF、提前停止管道、Seek后缀流。
- 未实现7C-3完整SHA/尾部后缀/pause/cancel/异常退出/重复创建销毁连续流验收；仅有当前一次性WAV生命周期测试。
- 未实现生产decode profile verifier/registry；只落实了显式运行时授权门槛与默认拒绝。
- 未接Feeder、未改TimelineWindow/旧WAV播放路径。
- 未实现占位素材缓存Provider。
- 无UI改动，无正式播放接入，无正式音频优化集成声明。

**7C-1到此停止，等待审查后再决定是否进入7C-2。**
