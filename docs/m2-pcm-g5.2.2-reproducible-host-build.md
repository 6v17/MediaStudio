# M2 G5.2.2：可复现 Host Build Artifact、manifest与fresh-artifact预检

Status: **reproducible Host build prototype and fresh-artifact cross-account
preflight passed locally; not a formal installer/release/CI or G5.3 claim**.
Base: `34e926fe51fde41ddd20981a9ba5dc4d99594bb8`.

本轮冻结的是Host runtime的可重复构建与验证对象：不再手工复制旧`.cache`
artifact，不再把未锁定wheel cache当作隐式输入。没有扩大UI/G5.3范围。

## 1. 锁定输入

新增`packaging/host-build-lock.json`（SHA-256记录在build evidence），内容：

### 1.1 CPython runtime输入

CPython 3.11.9安装prefix的选择树（与G5.1 builder的过滤规则一致）：

```text
files=741 bytes=32,390,256
tree_sha256=14cae38c6344d87640d36787fb051ef890df66fbefb1fdd09c249c3710450976
```

选择规则排除Doc/Tools/include/libs/Scripts/tcl、Lib/site-packages/test/
idlelib/tkinter/ensurepip/venv等、所有`__pycache__`/`.pyc`/`.pyo`。
构建时必须显式传`--python-home`；内容不符合该tree hash即失败。

### 1.2 PySide6 / shiboken6 wheels

四个wheel均固定版本、filename、size、SHA-256和PyPI文件URL：

| wheel | version | size | SHA-256 |
|---|---|---:|---|
| pyside6_essentials-6.12.1-cp310-abi3-win_amd64.whl | 6.12.1 | 81,906,382 | `b5b31abb...d369a9ea` |
| pyside6_addons-6.12.1-cp310-abi3-win_amd64.whl | 6.12.1 | 40,544,147 | `14c52645...e9ca2bb7` |
| pyside6_webengine-6.12.1.140-cp310-abi3-win_amd64.whl | 6.12.1.140 | 131,976,157 | `53e48784...caea65b6` |
| shiboken6-6.12.1-cp310-abi3-win_amd64.whl | 6.12.1 | 1,284,082 | `2f194652...dd9b50b8ff` |

完整64位hash和URL在lock中。

### 1.3 MLT runtime / FFmpeg工具

```text
MLT 7.42.0 runtime tree:
  files=596 bytes=332,632,250
  tree_sha256=6e5153a007f980c2735100cc7804258a5b7eac75e8cfc9be2afc8b3d3f197fd9
ffplay.exe  size=223,755,776 sha=caf78df19f40fc8002d455d0b33006b8bab11f04470dda7e34b36b9ee64531c2
ffprobe.exe size=222,026,240 sha=afe05347caaabe479b3c4eae71992b6ec1e11c57266a1d665deb0f9fe9847208
```

MLT和FFmpeg是当前工作区真实runtime/工具的字节快照pin；不是从上游
网络重新验证的发行包（正式发布构建仍需补上游来源/签名验证）。

### 1.4 MediaStudio源码wheel

lock固定项目版本`0.33.0a0`；构建时由当前仓库源码生成非editable wheel，
`SOURCE_DATE_EPOCH=1735689600`。两次构建wheel SHA相同：

```text
mediastudio-0.33.0a0-py3-none-any.whl
sha256=f8d2066e26105144006214cf0f319bbb67fa5b3263164ebdeb5455fce97a0620
size=226046
```

## 2. 可重复构建脚本

新增`scripts/build_g52_2_host_artifact.py`：

必需显式参数：

```text
--lock packaging/host-build-lock.json
--out <new output root>
--python-home <CPython 3.11.9 base prefix>
--mlt-runtime <real MLT runtime tree>
--ffmpeg-bin <dir with pinned ffplay/ffprobe>
--wheel-dir <verified wheel cache or empty dir>
--manifest-out / --report-out
```

行为：

1. 输出root必须不存在，构建从空root开始；
2. 按lock复制/校验CPython选中树并验证`tree_sha256`；
3. 按lock复制/校验MLT runtime树；按lock复制/校验ffplay/ffprobe；
4. 检查四个wheel的size/SHA-256；
   - 若wheel不在`--wheel-dir`，按lock中的pinned PyPI URL下载到该目录并再次校验；
   - 本轮测试使用已预取且hash校验通过的wheel（未实际触发网络下载路径）；
5. 每个wheel先安装到独立staging target，再按相对路径移动合并到
   `python/Lib/site-packages`：
   - 避免`pip --target`在已有`bin/`时跳过入口exe；
   - 保留PySide6的23个`pyside6-*.exe`和MediaStudio的
     `mediastudio*.exe`；
   - 同相对路径不同hash即失败（不静默覆盖）；
6. 安装后规范化MediaStudio dist-info：
   - pip为本地wheel安装写入随机temp路径的`direct_url.json`，且`RECORD`
     会hash该文件，导致两次构建出现两个不同文件；
   - builder移除该临时`direct_url.json`并删掉`RECORD`中对应行（等价
     index wheel安装的元数据），wheel SHA仍记录在build report；
7. 拒绝任何`__pycache__`、`.pyc`、`.pyo`，拒绝editable/pth/direct_url
   editable；源MediaStudio console exe必须存在；
8. 通过构建出的`python.exe -I -B`检查已安装版本：
   - media `0.33.0a0`、source version `0.33.0a0`、Python `3.11.9`、
     PySide6-Essentials/Addons `6.12.1`、WebEngine `6.12.1.140`、
     shiboken6 `6.12.1`；
9. 生成独立Host closure（`python_runtime` tree、`mlt_runtime` tree、
   ffplay/ffprobe file root）并`closure.verify()`；
10. 生成**逐文件相对manifest**（path/root/size/SHA-256及聚合digest）。

## 3. 独立构建A/B可重复性结果

用完全相同lock和输入，从空root独立构建两次：

```text
build A: files=5380 bytes=1,493,506,288
build B: files=5380 bytes=1,493,506,288
manifest_sha256 (A) = manifest_sha256 (B)
  =54116ace1da7b93617b0e8e6972d16e3ecf988b5df50220dcc3f170309179fcd
all per-file entries equal (path/root/size/sha256)
MediaStudio wheel SHA equal:
  f8d2066e26105144006214cf0f319bbb67fa5b3263164ebdeb5455fce97a0620
all build A/B checks true
```

首次A/B构建曾只差`mediastudio-0.33.0a0.dist-info/direct_url.json`与
`RECORD`两文件——两者内容包含随机pip temp路径，不是wheel内容差异；
按第2节规范化后重建A/B，manifest完全一致。最终再运行带pinned-URL
缺失取回选项的builder重建一次，manifest仍为该相同SHA。

注意：`capture_standalone_runtime_closure`的digest包含绝对root路径，
所以两个不同输出目录的closure digest自然不同；可重复构建身份使用
**相对路径完整manifest**。Host closure仍按部署根路径pin（用于运行时
身份验证）。

交付：

- lock：`packaging/host-build-lock.json`
- builder：`scripts/build_g52_2_host_artifact.py`
- build evidence：`docs/evidence/m2_g52_2_host_build_evidence.json`
- 完整逐文件manifest：`docs/evidence/m2_g52_2_host_build_manifest.json`

## 4. fresh-artifact受限runner预检

构建产物A不再手工copy/使用G5.2.1的旧artifact，而是在正式只读部署预检中
直接使用：

```text
closure files=5380 bytes=1,493,506,288
closure digest (this deployment root path):
  5aa9a60f41c3bab01377d8577d82ba95db5f6e8858b29a7a9fe24a9c4bea8633
capture=10.671s verify_before_authorize=5.285s
verify_after_host_playback=5.277s
```

与G5.2.1相同的真实权限形态：owner `LIUV17\liuwe`，runner
`LIUV17\pcm-runner`非管理员；安装根只读RX，根外`runner_out/runner_tmp/
runner_userdata`为runner Modify。ACL样本/任务均一次性并清理。

结果：

```text
runner whoami = pcm-runner
sys.executable = <root>\python\python.exe
flags = isolated/safe_path/dont_write_bytecode true
PySide6/QtWebEngine/QtWebChannel/MediaStudio modules all under install root
QApplication created offscreen; no window created
authorize.allowed=true

production readonly audit before/after:
  ok=true checked_files=5380 checked_dirs=417 violations=[]
manual Win32 audit before/after:
  files=5380 dirs=409; no file/dir write/delete/writeDAC allowed

ProductionPCMPlayback -> Feeder -> Worker -> bound ffplay:
  worker_pid=24184 ffplay_pid=20376
  ffplay_returncode=0
  terminal kind=completed cleanup_confirmed=true
  permit_released=true active_epochs=0 activity=IDLE
  worker cleanup verified; lease cleanup ok; lease removed; handle closed
  expected/delivered/consumed=192000/192000/192000
  revoke lifecycle=CLOSED active_epochs=0 lock_count=0

runner_out/runner_tmp/runner_userdata writable; tempfile temp=runner_tmp
owner recapture closure unchanged; no __pycache__ after run
```

child checks 23项、owner checks 6项全部true；合并：
`docs/evidence/m2_g52_2_host_preflight.json`。
`runner_userdata`为显式provision的根外目录（G5.2.1已发现测试runner的
`%LOCALAPPDATA%\MediaStudio`不能默认假设可写）；正式首次运行仍须负责
创建等效用户数据目录。

ffplay仍只在headless预检里通过探针包装加入`SDL_AUDIODRIVER=dummy`；
不证明物理声卡输出。

## 5. 当前边界

- 这是可重复构建脚本/artifact+manifest的预检，不是完整installer：
  未做安装、卸载、升级、签名、系统级安装目录、GUI安装器；
- CPython输入仍是本机安装prefix的精确hash快照，由`--python-home`提供；
  尚未固定/下载官方独立Python runtime分发包；
- MLT/FFmpeg是工作区真实runtime/工具的字节pin，未验证上游发行签名；
- wheel缺失时的pinned URL下载逻辑已实现但本轮未触发（使用预取已校验
  wheels）；正式构建应验证联网/离线rebuild两条路径；
- QtWebEngine仍未真正启动页面/Chromium子进程（只验证导入、QApplication
  和Host播放链）；WebEngine runtime smoke留待正式构建验收；
- 未接UI/TimelineWindow，未做G5.3运行中TOCTOU监控；
- pycache：build gate现在在产物阶段硬性拒绝`__pycache__`/`.pyc`/`.pyo`；
  fresh artifact运行后也无pycache；closure/ACL检查仍排除这些缓存，
  所以正式发布必须继续强制执行build gate（或后续把pycache规则纳入身份）；
- 没有全量pytest/CI；本次为本地真实验证结果。

下一步：将本builder/ lock接入正式build系统，确定独立Python分发包和
QtWebEngine runtime smoke，并完成安装器/首次运行数据目录provision；
稳定后再进入G5.3。
