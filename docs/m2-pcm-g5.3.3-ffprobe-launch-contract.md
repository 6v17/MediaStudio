# M2 G5.3.3：PCM ffprobe显式最小启动契约

Status: **G5.3.3 implemented and locally tested.** ffprobe in the PCM
Authorizer path no longer depends on Host PATH/cwd/profile/TEMP/Python/Qt
ambient environment. No UI or TOCTOU-monitor code was added.

Code commit: `860cc0d3c45adf3be0b40418c28fe73bd87d2036`

## 1. 只读调用链审查

在修改前，PCM授权路径里有两条ffprobe链：

1. S1/WAV音频资产：
   `ProductionPCMAuthorizer._try_authorize`
   → `_validate_environment(self._runtime)`（closure verify + readonly audit）
   → `_probe_audio(self._runtime.ffprobe_path, path)`
   → `_ffprobe_json`
   → `subprocess.run([bound_ffprobe, ...])`
   该调用没有传`env`/`cwd`，继承Host的环境和当前目录。
2. S2占位文件：
   `_try_authorize`
   → `_validate_placeholder(...)`
   → `audio_export_s2._validate_placeholder`
   → `media_probe.probe_media`
   → `shutil.which("ffprobe")`
   → `subprocess.run`（无env/cwd）。
   这一步甚至不是closure绑定的`ffprobe_path`；它依赖Host PATH解析，
   并继承Host环境/cwd。G5.3.2的E04 S1探针只观察到第1条，未覆盖S2
   占位路径，本轮审查补上了这一调用点。

Worker的S2占位`build_s2_audio_graph → _validate_placeholder → probe_media`
也走PATH解析，不过它已经在Worker显式最小env/cwd内；本轮给该链也传入
同一显式ffprobe契约（由Worker launch的`runtime_root`推导
`<deployment_root>/bin/ffprobe.exe`，不新增lease字段）。

其他`media_probe.probe_media`调用（非PCM media import等）保持原默认
行为；PCM路径才使用显式契约。

## 2. ffprobe实际需要什么

ffprobe是单个静态元数据探测console可执行文件，不需要Python、MLT
runtime、安装`bin` PATH、TEMP、用户profile、Qt或PYTHON*环境。

在本机真实Gyan 9.0.1 ffprobe上用WAV实测：

```text
完整Host env: rc0, JSON json streams nonempty
仅 SystemRoot/WINDIR/SystemDrive: rc0, JSON ok
+ Path=C:\Windows\System32: rc0, JSON ok
仅 SystemRoot: rc0, JSON ok
空env: rc0, JSON ok (该静态构建的实际行为)
```

最终契约选择**显式、安全、跨Windows一致的最小集**，而不是空env或照搬
Worker环境：

```text
executable = closure bound ffprobe（bound_ffprobe_path校验）
cwd        = executable 所在目录（部署根 bin；execution container，只读）
env keys  = SystemRoot, WINDIR, SystemDrive, Path
Path      = <SystemRoot>\System32 only
```

刻意不传：TEMP/TMP/TMPDIR、PYTHONPATH/PYTHONHOME、USERPROFILE/
LOCALAPPDATA/APPDATA、PATHEXT/COMSPEC、MEDIASTUDIO_RUNTIME_DIR、
QT_QPA_PLATFORM/QT_QPA_FONTDIR、Host PATH中的PySide/部署bin/runner_writable。

`SystemRoot`/`WINDIR`来自OS标准变量；SystemDrive由SystemRoot派生。
Host的PATH/TEMP/PROFILE/PYTHON*/QT等全部不影响契约。

## 3. 实现

新增`src/mediastudio/engines/mlt/pcm_ffprobe_contract.py`：

- `FFProbeLaunch.from_closure(closure)`：调用`bound_ffprobe_path`，拒绝
  unbound路径；
- `FFProbeLaunch.from_executable(path)`：要求文件存在；构造 minimal env；
  `cwd=ffprobe parent`；
- `command(media)`：精确的
  `[ffprobe, "-v","error","-show_streams","-show_format","-of","json", media]`；
- `run(media, timeout=30, check=False)`：显式`env`、`cwd`、`stdin=DEVNULL`，
  不继承Host环境/当前目录。

接线：

- `pcm_authorization._try_authorize`：
  - 在`_validate_environment(self._runtime)`之后构造
    `FFProbeLaunch.from_closure(self._runtime)`；失败映射为
    `MEDIA_PROBE_FAILED` authorization denial；
  - `_probe_audio(ffprobe_launch, path)` / `_ffprobe_json(ffprobe_launch, path)`
    使用该契约；
  - S2 `_validate_placeholder(..., ffprobe_launch=ffprobe_launch)`。
- `media_probe.probe_media(path, *, layout=None, ffprobe_launch=None)`：
  传入`FFProbeLaunch`时走`ffprobe_launch.run(...)`；不传时保留现有
  `shutil.which`默认行为，兼容非PCM媒体导入。
- `audio_export_s2._validate_placeholder`/`build_s2_audio_graph`新增可选
  `ffprobe_launch=None`并传至`probe_media`。
- `pcm_stream_worker`的S2占位路径：
  由`Path(layout.root).parent / "bin" / "ffprobe.exe"`构造
  `FFProbeLaunch`并传入`build_s2_audio_graph`；不信任/不新增lease中的
  ffprobe路径字段。

没有改Worker/Feeder/MLT/PCM播放语义；没有改UI或PCM默认。

## 4. 测试与兼容性

新增`tests/test_pcm_ffprobe_contract.py`：5 passed

- 契约只含4个允许env键、cwd为ffprobe目录；Host PATH/TEMP/PYTHON*/
  profile/Qt污染不进入契约；
- `run()`把精确command/env/cwd/stdin传给subprocess；
- closure中未绑定的ffprobe路径被`ffprobe_not_bound`拒绝；
- 真实`ProductionPCMAuthorizer.authorize`在Host PATH/TEMP/profile/Qt
  被污染的情况下仍能通过真实ffprobe完成WAV授权（PYTHONPATH/HOME由既有
  `_validate_environment`先行拒绝，故该集成测试单独移除它们）；
- `PATH`被指向空目录时，`probe_media(wav, ffprobe_launch=...)`仍能走
  显式契约成功；证明该路径不依赖Host PATH。

现有回归（本地targeted）：

- `test_pcm_authorization.py -k "s2_authorization or runtime_tamper or
  runtime_deployment or ambient"`：5 passed（含真实phase12 S2授权与
  占位probe路径）；
- `test_media_import.py`、`test_audio_media.py`、`test_media_relink.py`：
  8 passed（默认非PCM media probe兼容）；
- 未跑全量pytest/CI；G5.3.4 real-installed复测见
  `docs/m2-pcm-g5.3.4-explicit-ffprobe-installed-regression.md`。

## 5. 边界

- 这是ffprobe授权路径的启动契约收紧；不改变ffprobe本身的解析安全/
  恶意媒体零日风险模型。
- S2 placeholder和Worker S2路径已接入同一契约；通用非PCM
  `probe_media`默认行为未强制改变。
- 未把Worker环境照搬到ffprobe；契约只包含ffprobe实际需要的OS最小集。
- 没有修复G5.3.2遗留的TOCTOU理论缺口，也不把它写成已修复。
- 无CI通过声明。
