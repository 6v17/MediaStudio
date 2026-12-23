# M2 G5.1.2原型：Standalone Runtime真实PCM Worker全链路

Status: **prototype/evidence passed locally; no production launcher,
Authorizer or UI code changed**. Base: `bc97cfaa7db7419c33e4899a524d4b3f42891f79`.

本轮验证的是：

```text
独立部署根 python.exe -I -B
  -> 真实 pcm_stream_worker.py
  -> 真实 lease / PCMStreamHandle
  -> 真实 MLT S1/S2 graph
  -> raw PCM s16le stdout
  -> 字节级比对
  -> 真实部署根 ffplay / PCMPlaybackFeeder
  -> 自然结束或取消清理 + lease回收
```

这是G5.1.2原型通过，不是G5.1正式生产验收，也没有进入G5.2 ACL。

## 1. 使用对象与不改生产代码的方式

使用上一轮已生成的独立部署根：

```text
.cache/g5_1_standalone_runtime/
  python/   独立CPython 3.11.9 + 非editable MediaStudio 0.33.0a0
  runtime/  MLT runtime
  bin/      绑定ffprobe/ffplay
  tools/    加载探针
```

原型脚本：

- `scripts/g51_full_worker_prototype.py`（宿主编排）
- `scripts/g51_standalone_load_probe.py`（复用S1/S2项目构造）
- `scripts/g51_standalone_prototype.py`（复用manifest/canonical环境）

宿主脚本调用真实的`pcm_stream.start_pcm_stream`、真实lease协议、
`PCMStreamHandle`、`PCMPlaybackFeeder`和真实MLT graph/Worker进程；
只在**该原型宿主进程内**、启动调用期间临时替换：

- `pcm_stream._worker_command`：指向部署根`python/python.exe`，参数
  `-I -B -u -v -m mediastudio.engines.mlt.pcm_stream_worker --lease <绝对路径>`；
- `pcm_stream._worker_environment`：显式最小env，不继承ambient PYTHON*/PATH；
- `pcm_stream.subprocess`：把生产调用传入的`cwd=lease`覆盖为部署根cwd；
  启动返回后立即恢复原函数/模块对象。

没有写入生产`pcm_stream.py`、Authorizer或测试文件。
`-v`只是观测CPython import origin的额外instrumentation，写入Worker stderr；
stdout仍为raw PCM（本轮字节级结果同时验证了这一点）。
最终正式launcher不应盲目保留`-v`（仅用于本轮证据）。

授权说明：本轮没有调用生产Authorizer。使用按plan_id的
`AudioDecodeAuthorization`（profiles=`pcm_s16le_fixture`，basis明确标注
prototype/test-only），仅用于启动原型Worker和canonical WAV oracle；
不是ProductionPCMGrant，也不代表真实解码profile的生产授权。

## 2. 独立artifact前后复验

证据：`docs/evidence/m2_g5_1_full_worker_prototype.json`

```text
部署根manifest before:
  files=1,401
  bytes=812,509,385
  manifest_sha256=62b17d4cbddf9aa7dd2679e6b23cb9fe338fd31a3687e55490e0b421d45b72c9
部署根manifest after:
  同上，完全一致
remaining lease entries: []
pycache in artifact manifest: none
```

六个真实Worker case后artifact仍保持逐文件manifest digest一致，无pycache、
无残留lease。Worker启动使用部署根`python.exe`，全部case记录：

- effective cwd = 部署根；
- 生产传参原lease cwd是另一个绝对lease路径，被原型launcher覆盖；
- 命令首项是部署根python.exe，包含`-I`与`-B`；
- lease通过`--lease <绝对路径>`传入，不作Worker cwd；
- 最小env keys：`COMSPEC/MEDIASTUDIO_RUNTIME_DIR/PATHEXT/Path/SystemDrive/
  SystemRoot/TEMP/TMP/WINDIR`，没有PYTHONPATH/PYTHONHOME等。

## 3. Canonical WAV oracle与S1/S2

Oracle通过真实`AudioExportSession.render_wav`生成，不使用手写WAV作为唯一
真相；S1还核对canonical data与源WAV raw完全一致。

| mode | graph_kind | canonical data bytes | SHA-256 of raw PCM data |
|---|---|---:|---|
| S1 | s1_audio_only | 192,000 | `6692f900f5d8cb2cc40252940045b776add931a8f468e874f89ebed8d2782a4d` |
| S2 | s2_video_placeholder | 192,000 | `6692f900f5d8cb2cc40252940045b776add931a8f468e874f89ebed8d2782a4d` |

两mode都是48,000Hz/2ch/s16le/48,000 sample frames/192,000 raw字节。
S2使用部署根内`probe_fixtures/v1_base.mp4`作为真实placeholder并走
`s2_video_placeholder` graph。两个mode的音频fixture是同一个1秒tone，所以
audio SHA相同不影响mode/graph_kind不同的证据。

## 4. 字节保真与自然结束：S1、S2各一次真实Worker

每mode各启动一个新真实Worker，使用真实`PCMStreamConfig`/lease/handle；
主线程从`handle.reader.read_chunk`读取全部stdout，再`finish`、`close`。
结果：

| check | S1 | S2 |
|---|---|---|
| received bytes | 192,000 | 192,000 |
| received SHA | `6692f900...d2782a4d` | 同左 |
| equals canonical raw bytes | true | true |
| expected=delivered=consumed | 192,000 | 192,000 |
| discarded bytes | 0 | 0 |
| outcome/state | completed/completed | completed/completed |
| worker return code | 0 | 0 |
| consumer_run_rc | 0 | 0 |
| worker_cleanup_verified | true | true |
| worker_exited/reader_exited/pipe_closed | all true | all true |
| lease_cleanup_ok / cleanup_error None | true / true | true / true |
| handle closed / lease removed | true / true | true / true |
| residual PCMReader-/PCMCoord- threads | none | none |

说明：`worker_cleanup_verified=true`来自生产`PCMStreamHandle._normal_finalize`
读取Worker的`done`状态核验（consumer_run_rc=0、consumer_stop_called、
graph_closed、cleanup_verified）；这是自然完成路径。

## 5. 真实部署根ffplay播放路径

每mode再启动一个真实Worker，并使用真实`PCMPlaybackFeeder`：

- opener返回该Worker的`PCMOpenedStream(handle, expected_bytes)`；
- `ffplay_factory`不使用PATH查找，显式`Popen([<部署根>/bin/ffplay.exe, ...])`；
- ffplay cwd固定部署根，env为同一显式最小env；
- feeder消费全部PCM，写标准WAV头并发送给ffplay；自然EOF后关闭stdin；
- feeder等待ffplay退出并要求returncode==0，然后finish/close handle。

S1/S2结果：

| check | S1 playback | S2 playback |
|---|---|---|
| feeder terminal | completed | completed |
| cleanup_confirmed | true | true |
| opener called | 1 | 1 |
| command[0] = root/bin/ffplay.exe | true | true |
| ffplay cwd = deployment root | true | true |
| ffplay ready observed | true | true |
| ffplay exit return code | 0 | 0 |
| expected=delivered=consumed bytes | 192,000 | 192,000 |
| worker completed / rc0 | true / 0 | true / 0 |
| worker cleanup verified | true | true |
| handle closed / lease removed | true / true | true / true |
| residual PCM threads | none | none |

这验证的是ffplay真实进程接收PCM、退出0、路径绑定与cleanup；**没有做声卡
听音/物理音频输出验收**，不把returncode0写成“听到声音”。

## 6. Worker与ffplay实际加载路径

### 6.1 Worker

每个case在Worker已运行、PCM开始产生时：

- 用Windows进程模块API（PowerShell `Get-Process .Modules`）枚举真实
  Worker进程的native加载模块；
- 从Worker stderr的CPython `-v`日志解析实际源码/包import origins
  （`# code object from <绝对路径>`，包含stdlib与包源码）；
- `_mlt7.pyd`等extension在native模块清单中出现，不作为Python `.py`
  code-object origin重复计算。

全部六个case：

- Worker native模块 **181**个；
- 全部位于独立部署根或Windows目录，`outside_native_modules=[]`；
- Worker Python文件import origins **93**个；
- 全部位于部署根，`outside_python_origins=[]`；
- 其中20个在部署根`python/Lib/site-packages/mediastudio/`；
- 含部署根`runtime/python/mlt7.py`，并含stdlib；
- native清单含部署根`runtime/python/_mlt7.pyd`及MLT/FFmpeg/runtime DLL；
- 没有从仓库`src`、开发`.venv`、系统Python或lease导入的来源。

证据JSON保存每case的完整native路径数组与93个import origins数组。

### 6.2 ffplay

S1/S2播放case分别采样到 **50 / 52** 个ffplay进程native模块（采样时刻的
实际集合；数量可随loader时序略有变化，以完整数组为准）。

- `command[0]`是部署根`bin/ffplay.exe`；
- 加载列表首项为部署根`bin/ffplay.exe`；
- 其余均为Windows系统DLL（含音频相关系统组件）；
- `outside_ffplay_modules=[]`，无部署根/Windows之外的模块来源。

## 7. 取消、强制清理与lease回收

S1/S2各在Worker处于`running`后、未消费完PCM时调用`request_stop`并`join`：

```text
state=cancelled
outcome=cancelled_by_caller
forced_terminated=true
worker_returncode=1
worker_cleanup_verified=false   # 强制取消不声称优雅清理
worker_exited/reader_exited/pipe_closed/lease_cleanup_ok = true
cleanup_error=null
lease_exists_after=false
handle.closed=true
residual PCM threads=none
delivered=16384 bytes
discarded_buffer_bytes=16384
consumed_pcm_bytes=0
```

两mode一致。强制取消路径不把`worker_cleanup_verified`误报为true，但仍确认
Worker退出、reader/pipe关闭、线程退出和lease回收。

## 8. 原型过程中被证据检查捕获/修正的问题

这些是原型harness的问题，不是已确认的生产缺陷；写明避免把过程伪装成
一次无波折运行：

1. **宿主canonical oracle写了artifact pycache**：
   早先宿主venv进程直接运行`build_s1_audio_graph`/`build_s2_audio_graph`时，
   导入部署根`runtime/python/mlt7.py`生成了
   `runtime/python/__pycache__/mlt7...pyc`。artifact manifest检查立即发现
   pycache并阻止证据通过。删除本轮新增pycache后digest恢复
   `62b17...`；最终脚本在宿主进程顶部设置`sys.dont_write_bytecode=True`
   并同时以宿主`-B`运行。最终证据前后manifest一致、无pycache。
   这同时说明：canonical oracle不是一个“只读旁观者”，最终正式部署编排
   也必须避免任何非隔离进程导入部署根源码。
2. **探针高频读取status.json导致竞争**：
   探针曾每5ms读取`status.json`，与Worker的`status.tmp -> status.json`
   原子replace在Windows上发生共享冲突，Worker在planning阶段WinError5。
   生产`_read_status`只在`proc.wait()`后调用，不做这种运行中高频轮询；
   探针改为等待真实PCM缓冲出现后只读取一次running状态。该竞争不归为
   当前生产缺陷。
3. **CPython 3.11 verbose格式**：
   Worker `-v`用独立`# code object from <path>`行，不是旧式
   `import x # from path`；修正parser后Worker Python origins从0变为93，
   并新增自动检查要求每个case的Python origins非空、native清单非空。

## 9. 本轮通过的含义与仍未完成

本轮通过：

- 真实`pcm_stream_worker`在独立部署根`python -I -B`下启动并产出raw PCM；
- S1/S2各自与真实canonical WAV raw数据逐字节相等；
- 实际绑定部署根ffplay并完成完整feeder→ffplay→退出0路径；
- Worker/ffplay实际native路径在允许边界内，Worker Python imports非空且
  在部署根内；
- 自然完成与强制取消均确认清理和lease回收；
- 六case后artifact逐文件manifest digest未变。

仍未完成：

1. 没有修改生产`pcm_stream`启动器/环境构建器；本轮launcher替换只存在于
   原型宿主进程内并在启动后恢复。
2. 没有调用生产Authorizer/ProductionPCMGrant；本轮用fixture-scoped
   `AudioDecodeAuthorization`测试凭据。
3. 没有把独立runtime接入生产`ProductionPCMPlayback`/Host/UI路径，也没有
   正式安装器/发布签名。
4. 没有做G5.2跨账户只读ACL；当前部署根仍在ignored `.cache`可写，权限边界
   仍待固化。
5. 没有全量测试/CI或GitHub Actions push记录；本轮是本地原型证据。
6. 没有声卡听音/物理输出质量验收；只验证真实ffplay进程接收/退出/路径。
7. `-v`仅用于本轮import origin观测；正式启动器不应默认带大量verbose日志。

通过G5.1.2原型后，才有依据进入正式启动器改造：把本原型的隔离launch
contract做成生产代码、补正式测试，再评估G5.1正式验收。G5.2 ACL不在本轮。

Legacy WAV仍默认，PCM仍实验性、不接UI。本轮无生产代码/测试改动。
