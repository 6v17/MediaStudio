# M2 G5.3.2：真实安装版 Scope-limited实验 E01/E04/E08

Status: **G5.3.2 real installed-runtime experiments E01/E04/E08 passed their
scope-limited gate checks locally.** No replica tamper was performed; no
production source, tests, ACL, artifact or UI was changed. G5.3.2 is not a
CI result and does not claim E02/E03/E05–E11 were executed.

Baseline commits:
`38c4aa513e0e7cd7e51c8afedcc9854e64247398` +
instrumentation script/evidence in this working change.

Evidence:

- `docs/evidence/m2_g53_2_real_scope_experiments.json`（raw probe result）
- `docs/evidence/m2_g53_2_worker_import_verbose.log`（Worker `-v` raw log）
- `docs/evidence/m2_g53_2_experiment_context.json`（build/install/first-run context）

Harness:
`scripts/probe_g53_2_real_runtime_scope.py`

## 1. 实验设置

- Host artifact由当前clean source tree（lock source tree hash匹配，
  git HEAD=`38c4aa5`）构建：文件数5381、1,493,515,612 bytes、
  manifest `32d859639e6c322dfd2d328bcbb08d26ec253e1d3d7155c553fc9d3facffd85c`，
  builder all checks true；
- 用正式非提权安装器安装到
  `C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime`，
  install checks 6/6 true；首次运行4/4 true；
- 真实`pcm-runner`以Medium token运行
  （integrity SID `S-1-16-8192`）；install/worker/ffprobe/ffplay均以
  该受限token启动；
- probe使用真实`ProductionPCMAuthorizer`、真实`ProductionPCMPlayback`、
  真实Worker→Feeder→ffplay；worker启动前使用生产closure-issued launch；
- harness只在probe进程内做观测包装（`RuntimeClosure.verify`时间、
  `PCMWorkerLaunch`verify/from_runtime_closure、`subprocess.Popen`、
  Worker `-v`及stderr log复制），**没有修改生产文件或生产行为逻辑**；
- ffprobe的Popen记录继承的Host env/cwd；测试环境故意让probe cwd和PATH
  包含runner可写目录，以测试最坏的环境继承情况；
- 可写数据区（data root/temp/out/LocalAppData/webengine profile/cache、
  runner_writable cwd）共seed 48个benign sentinel文件；在Worker lease
  目录中再注入8个lease sentinel；sentinel只含标记文本，不含可执行代码；
- 没有在真实安装根执行删除/rename/替换；真实根只做权限probe和唯一
  临时文件创建尝试（均被ACL拒绝）；没有做任何replica篡改实验。

## 2. E01：真实安装根negative control与启动时间线

### 2.1 权限负向证据

```text
production readonly audit before: ok=true violations=[]
production readonly audit after : ok=true violations=[]
  notes:
    permission policy: g52.4.2-windows-path-components-v1
    execution_containers=2 ancestor_components=7 rename_replace_risks=0
    volume_root_self_delete_not_an_authorization_input:c:\:unknown:error=32

manual closure-tree audit before/after:
  all file/dir write/delete/writeDAC denied = true

continuous permission monitor (during whole flow):
  samples = 744
  create_attempts = 744 (unique temp file in install root)
  create_success = 0
  allowed_rights = []
  monitor_errors = []

closure manifest before == after:
  ff9f60c0f1f363663f2beafb04f098c94cd348c35b1214d8b9fff9f27393090e
  files=5381 bytes=1,493,515,612 (capture_s=14.222)
```

真实pcm-runner在实验全程没有获得对安装根/容器/祖先的任何写入、删除、
替换或写ACL权限；生产readonly audit与full manual audit均保持通过/拒绝。

### 2.2 真实启动时间线（harness观测，非生产修改）

事件共26个；`closure_verify`调用6次（含authorize、ticket/playback路径），
每次hash验证实测约6.93–7.18s（本轮带监控/instrumentation）：

```text
closure_verify durations_ms:
  7182.031, 7108.182, 6928.645, 6928.188, 7098.786, 6952.868

from_runtime_closure calls = 3
verify_current calls = 1

last closure_verify_end -> next Popen begin:
  ffprobe: 1060.485 ms
  worker :    8.612 ms
  ffplay :    1.013 ms
```

这些是实际测量的verify→Popen窗口，不是估算；没有在其中注入篡改。
它们给后续E02/E03/E05等可写replica实验提供了基准时间线。

真实完整Host播放链：

```text
authorize.allowed = true
worker_pid = 35076, ffplay_pid = 24184
worker_returncode = 0, ffplay_returncode = 0
terminal kind = completed, cleanup_confirmed = true
permit_released = true, active_epochs = 0
expected/delivered/consumed = 192000/192000/192000
handle_closed = true, lease_removed = true
```

E01 scope-limited gate：**pass**。

## 3. E04：真实ffprobe的进程/环境/模块来源

Authorizer验证后真实执行了一次ffprobe（PID28484）：

```text
ffprobe_invocations = 1
token integrity = S-1-16-8192 (Medium)
inherits_env = true
inherits_cwd = true
cwd = ...\MediaStudio\.cache\g53_2_work\runner_writable
PATH = C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime\python\Lib\site-packages\PySide6;
       C:\Users\liuwe\Desktop\python_work_place\MediaStudio\.cache\g53_2_work\runner_writable;
       C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime\bin;
       C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime\runtime\mlt-7.42.0\bin;
       C:\Windows\System32
TEMP/TMP/TMPDIR = <data root>\temp
PYTHONPATH = None, PYTHONHOME = None
loaded module count = 40
module classes = install_closure: 1, os_trusted: 39
runner_writable modules = []
other modules = []
```

结论：虽然ffprobe当前**继承Host环境/cwd**（PATH还含runner可写目录，
cwd就是runner可写目录），本次真实ffprobe的40个已加载模块全部来自
安装根或受信Windows组件，没有从runner可写PATH/TEMP/cwd/profile加载
DLL/模块。E04 scope-limited gate：**pass（有hygiene备注）**。

hygiene备注：当前ffprobe没有像Worker/ffplay那样的显式最小env/cwd契约；
它在本次静态构建中未被PATH/cwd污染，但这依赖ffprobe自身/其依赖的加载
行为。后续若让ffprobe动态加载更多插件/组件，需要重新验证或改为显式
环境；这不是本轮gate失败项，但应作为G5.3实施时优先加固的候选项。

## 4. E08：真实Worker/ffprobe/ffplay是否从可写目录加载代码/插件

三个真实子进程均为Medium token：

```text
ffprobe PID28484: 40 observed modules = install_closure 1 + os_trusted 39
worker  PID35076: 181 observed modules = install_closure 136 + os_trusted 45
ffplay  PID24184: 52 observed modules = install_closure 1 + os_trusted 51
all observed modules = 273
runner_writable modules = []
other modules = []
```

Worker import trace（仅harness添加了Python `-v`，生产源码未改）：

```text
raw log bytes = 38511, sha256 = cd0af8fe7fde85e882eef53e6c4b654b8776aa056df68878c0c1718f5c006dd2
import file paths observed = 103
  install_closure = 103
  os_trusted = 0
  runner_writable = 0
  other = 0
```

可写目录/lease sentinel：

```text
data-root/writable-cwd sentinels seeded = 48
worker lease sentinels injected = 8
loaded/imported sentinel paths = 0
verbose sentinel-path/tag hits = 0
```

结论：在本轮真实Medium runner、真实Host/Worker/ffprobe/ffplay流程中，
没有观察到从runner可写数据根、TEMP、lease、profile/cache或可写cwd/PATH
加载任何代码、DLL、模块或插件；Worker的103个Python import路径全部是
安装根closure。E08 scope-limited gate：**pass**。

## 5. 结论与局限

G5.3.2本轮E01/E04/E08真实安装版实验均通过scope-limited gate：

- 真实Medium runner全程对只读安装根没有可用的写/删除/替换/ACL修改能力
  （744次持续采样+前后全树/生产审计）；
- 实际Worker/ffprobe/ffplay的已观测native modules与Worker import路径
  未从runner可写位置加载；
- 真实完整PCM播放链与清理完成；
- 未做replica篡改，因此TOCTOU理论缺口仍未被本轮实验触发/证伪；
  `gap_confirmed`项未测试，不能宣称已修复或已证明不存在。

局限：Toolhelp32模块枚举是周期性采样，不是完整ETW loader事件流；
过程中有退出竞争导致的少量snapshot error（样本仍为9/148/329次，
分别观察到40/181/52个模块），极短命的load/unload可能未被捕获。Python
import trace是Worker子进程的实际`-v`输出，覆盖Python模块路径；native
插件仍以模块采样为准。ffprobe环境继承是已记录的hygiene备注。实验使用
dummy audio，只证明PCM数据链/生命周期，不证明声卡输出。没有全量pytest
或CI结果。

## 6. 下一步

按G5.3.1实验顺序，本轮只完成了真实安装根的E01/E04/E08 negative/
inventory基线；E02/E03（Worker/ffplay篡改窗口）、E05路径身份、E07/E09等
可写replica/路径实验尚未执行。后续应先处理E04的ffprobe环境继承备注，
再决定E02/E03/E05等实验的优先级；不要因为本轮通过就进入G5.3生产实现
或claim完整TOCTOU修复。
