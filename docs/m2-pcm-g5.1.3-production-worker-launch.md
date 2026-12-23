# M2 G5.1.3生产启动器落地：RuntimeClosure派生standalone launch

Status: **production launch contract implemented; affected targeted tests
passed locally; G5.1 formal acceptance / G5.2 ACL not claimed**.
Base: `5da6dd7600c7de0c32ee117b5ed5da63fa6931ed`.

Follow-up: G5.1.3.1 (factory-issued/unforgeable launch contract) is documented
in `m2-pcm-g5.1.3.1-closure-issued-launch.md`; it closes the direct construction
gap without changing this base implementation's scope.

本轮把G5.1.2原型验证过的隔离启动契约正式落到生产代码，取消了原型
monkeypatch和旧开发Python/PYTHONPATH/lease cwd启动方式。没有接入新的
TimelineHost Host-adapter UI开关，没有把PCM设为默认，没有修改两阶段
授权协调器。

## 1. 新launch contract

新增生产模块`src/mediastudio/engines/mlt/pcm_worker_launch.py`：

- `PCMWorkerLaunch`：只接受同一standalone部署根内的固定布局：

```text
<root>/python/python.exe
<root>/runtime/                      MLT runtime
<root>/bin/ffplay.exe
<root>/bin/ffprobe.exe
<root>/python/Lib/site-packages/mediastudio
```

- `PCMWorkerLaunch.from_runtime_closure(closure)`：
  - 从`RuntimeClosure`派生，不接受主机Python/venv/PATH猜测；
  - `bound_ffplay_path(closure)`必须绑定到部署根ffplay file root；
  - 要求closure恰好覆盖`python`树、`runtime`树、ffplay文件root、ffprobe文件root；
  - 拒绝closure内任何部署根之外的root、旧机器Python路径、缺失或未绑定
    ffplay/ffprobe；
  - `PCMWorkerLaunchError.code`提供稳定失败码；
- `worker_command(lease)`固定输出：

```text
<root>/python/python.exe -I -B -u -m
  mediastudio.engines.mlt.pcm_stream_worker --lease <绝对lease路径>
```

  lease必须为绝对路径，否则fail-closed；不再有`-v`（前一轮仅观测用）。
- `worker_cwd`固定`<root>`，绝不是lease；
- `worker_environment(lease)`只构造显式最小env：
  - `SystemRoot/WINDIR/SystemDrive/COMSPEC/PATHEXT`；
  - `Path=<root>/bin;<root>/runtime/mlt-7.42.0/bin;<SystemRoot>/System32`；
  - `MEDIASTUDIO_RUNTIME_DIR=<root>/runtime`；
  - `TEMP/TMP/TMPDIR=<lease>`；
  - 不继承`PYTHONPATH/PYTHONHOME/PYTHONUSERBASE/PYTHONNOUSERSITE/PYTHONSAFEPATH`，
    不继承用户PATH；
- `ffplay_environment()`同样构造显式最小env，临时目录用明确的OS临时路径；
  不继承Python环境或用户PATH。

新增`capture_standalone_runtime_closure(root)`：

```text
roots:
  python_runtime  tree  <root>/python
  mlt_runtime     tree  <root>/runtime
  ffprobe         file  <root>/bin/ffprobe.exe
  ffplay          file  <root>/bin/ffplay.exe
```

closure只覆盖这一个部署根，不再混入机器Python/venv/仓库源码分散root；
capture后立即用派生contract自检。

## 2. 生产启动路径已切换

### 2.1 PCM Worker

`pcm_stream.start_pcm_stream`：

- 新增**必需**显式`launch: PCMWorkerLaunch`参数；删除`runtime_root`
  自动选择和旧`_WORKER_PYTHON`、`_worker_environment`继承逻辑；
- `launch`缺失或类型不对在创建lease/Popen前抛`TypeError`，没有静默回退；
- Popen使用`launch.worker_cwd`、`launch.worker_environment(lease)`、
  `_worker_command(launch, lease)`（默认就是`launch.worker_command`）；
- lease协议/父进程PCMStreamHandle/协调状态机保持原样，只接收绝对lease
  数据路径；测试仍可用私有`_worker_command(launch, lease)`显式注入fake
  protocol double，但默认生产路径不可绕过。

`AudioExportSession.start_pcm_stream` wrapper：

- 移除`runtime_root`，显式转发`launch=`；
- 无效decode authorization仍在启动前被拒。

### 2.2 ProductionPCMPlayback

`ProductionPCMPlayback`：

- `_open_epoch`从`authorizer.runtime_closure`派生
  `PCMWorkerLaunch.from_runtime_closure(...)`并传给`start_pcm_stream(launch=...)`；
- 不再向Worker传runtime_root，不读取主机Python；
- ffplay factory不再直接调用无约束默认工厂；每次从同一closure派生launch，
  把`str(launch.ffplay_path)`、`cwd=launch.deployment_root`、
  `env=launch.ffplay_environment()`传给`default_ffplay_factory`；
- 若closure不是完整standalone布局，旧式/部分closure会在派生launch时
  fail-closed，不会退回宿主环境；
- 仍没有自定义`ffplay_factory`生产seam；凭据/两阶段协调器逻辑未改。

`default_ffplay_factory(executable, *, cwd=None, env=None)`：

- `executable`变为必需位置参数，且必须是绝对路径；删除`shutil.which("ffplay")`
  PATH静默回退；
- 新cwd/env显式传给Popen。

### 2.3 旧直接PCM入口

`TimelineHost`旧的直接`pcm_decode_authorization` opener（不是新的
Host-adapter实验开关）也必须fail-closed：

- 若调用方传`pcm_decode_authorization`且没有自定义`pcm_stream_opener`，
  必须同时显式传`pcm_worker_launch: PCMWorkerLaunch`；
- 旧opener用launch调用`AudioExportSession.start_pcm_stream(launch=launch)`；
- 若没有自定义ffplay factory，则用同一launch绑定部署根ffplay+cwd/env；
- `TimelineWindow.create_timeline_host`仅透传这个必需legacy参数；
- 没有创建新的Host Adapter UI开关，没有启用PCM默认播放。

### 2.4 RuntimeClosure / Authorizer最小调整

- `pcm_runtime_identity.bound_ffprobe_path(closure)`新增：ffprobe与ffplay
  一样必须绑定为closure file root；
- `pcm_authorization._validate_environment`不再比较`shutil.which("ffprobe")`
  （PATH），改为`bound_ffprobe_path(closure)`；实际`_probe_audio`本来就
  使用`closure.ffprobe_path`；
- 原有active-runtime pin（RuntimeLayout.default vs closure.runtime_root）保留；
  部署端通过既有`MEDIASTUDIO_RUNTIME_DIR`选择standalone runtime（测试helper
  如此选择），没有绕过identity校验；
- 未改`pcm_authorization_coordinator`、authorizer grant/permit/ticket
  lifecycle/状态机；仅修正ffprobe路径来源这一处环境验真。

## 3. 测试迁移与新增正式测试

新增/调整：

### 3.1 `tests/test_pcm_g51_3_worker_launch.py`（7 tests）

- canonical closure→launch路径/命令/cwd/env/ffplay env断言；
- 拒绝旧/部分/unbound closure：
  - 缺python tree；
  - ffplay未绑定；
  - python_executable指向系统Python；
  - closure root在部署根外；
  - runtime_root不匹配；
- lease相对路径、默认ffplay无PATH回退断言；
- `start_pcm_stream`缺launch、错误类型、旧`runtime_root`关键字均被拒，
  并断言`Popen`完全没被调用；
- 真实S1 Worker通过生产`AudioExportSession.start_pcm_stream`启动（无
  monkeypatch启动参数），录制实际Popen:
  - command等于`launch.worker_command(lease)`；
  - `-I -B`包含且python为部署根python.exe；
  - cwd为部署根不是lease；
  - env等于显式最小env、无PYTHONPATH、TEMP/TMP/TMPDIR=lease；
  - PCM字节与源WAV raw逐字节相等，completed/cleanup/lease回收全过；
- `capture_standalone_runtime_closure`只在单root内产生绑定路径；
- legacy TimelineHost直接PCM没有显式launch时构造即ValueError。

### 3.2 现有正式真实测试迁移

- `test_pcm_stream.py`所有`_start`显式传
  `get_standalone_launch()`；fake-worker补丁改为`(launch, lease)`并用部署根
  Python；原有真实S1/S2/cancel/cleanup/fake protocol faults全部保留；
- `_make_real_closure`/authorization `real_runtime_closure`改为缓存的
  standalone closure（由当前源码wheel构建的真实测试artifact捕获），
  `small_closure`授权器单测保持不动；
- `test_pcm_authorization.py`真实ProductionPCMPlayback测试额外断言：
  - ffplay factory收到closure绑定的绝对路径、cwd=部署根、PATH首项根/bin、
    env无PYTHON*；
  - 真实Worker Popen args首项是部署根python.exe且含`-I -B`；
- phase1847c3三个real/fault测试迁移到新launch/两参数fake命令；
- 其他测试的旧调用全部显式传launch；未保留默认旧启动方式。

测试辅助`tests/standalone_runtime_support.py`：

- 用当前源码构建测试standalone artifact到ignored
  `.cache/g5_1_standalone_test_runtime`（现有原型builder，按源码指纹缓存）；
- 提供`get_standalone_launch/get_standalone_closure`；
- 通过既有`MEDIASTUDIO_RUNTIME_DIR`选择standalone runtime用于authorizer
  active-runtime pin；不改PATH，不影响其他测试closure。

## 4. 本地回归结果

最终affected targeted组合：

```text
pytest tests/test_pcm_stream.py tests/test_pcm_g51_3_worker_launch.py
  tests/test_pcm_authorization.py tests/test_pcm_host_adapter_integration.py
  tests/test_pcm_timeline_host_real_pipeline.py
  tests/test_pcm_timeline_host_real_operations.py
  tests/test_pcm_timeline_host_integration.py
  tests/test_pcm_timeline_host_adapter_lifecycle.py
  tests/test_phase1847c3_p0_real.py
  tests/test_phase1847c3_s5_g1_real_handle.py
  tests/test_phase1847c3_s5_g2_blocking.py
  tests/test_pcm_production_e2_controller.py
  tests/test_pcm_production_handoff.py
  tests/test_pcm_pending_bridge_integration.py
  tests/test_pcm_authorization_coordinator.py -q

163 passed in 228.04s
```

包含真实S1/S2 Worker、真实ffplay、Stage F Adapter、G4 Host pipeline/
operations、真实生产ProductionPCMPlayback、cancel/cleanup/lease、
Authorizer与协调器/Bridge等；均为本地结果，不是全量测试或CI结果。

## 5. 明确未做/边界

- 未接新的TimelineHost Host-adapter UI开关；未把PCM设为默认/启用；
  未改授权两阶段协调器状态机；
- 没有完成G5.2跨账户只读ACL；测试artifact位于ignored `.cache`可写，
  真实测试仍沿用既有permission-check monkeypatch来模拟只读（未新增或
  宣称ACL已验收）；
- 测试artifact builder仍是G5.1原型工具（在当前工作机按当前源码构建），
  不是正式安装器/签名发布产物；正式部署仍需要installer选择/固化root；
- 未新增实际应用启动入口把`capture_standalone_runtime_closure`接入UI；
  当前正式Authorizer/ProductionPCMPlayback已使用新contract，但部署组合根
  如何构建artifact/选择runtime仍是后续正式发布工作；
- 没有验证声卡听音、设备输出质量、全部媒体/时长/profile；
- 旧的一次性`scripts/verify_*`历史探针未重跑/全部迁移，它们不再拥有
  默认开发启动回退；未迁移脚本会因缺显式launch fail-closed，不会静默使用
  旧环境；
- 没有全量pytest、没有GitHub Actions push运行，不宣称CI通过。

G5.1.3完成的是**生产启动器契约落地及本地受影响测试通过**，仍不是
G5.1最终验收，也不能据此宣称G5.2或生产授权整体通过。

Legacy WAV仍默认，PCM仍实验性、不接UI新开关。
