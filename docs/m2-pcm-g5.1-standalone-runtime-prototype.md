# M2 G5.1部署方案决策与最小原型：独立随附Python runtime

Status: **architecture decision + minimal prototype/evidence passed; no
production launcher, Authorizer or UI code changed**. Base:
`37d6e554c8cf68117608011d43163bb4aecc1d62`.

本轮只验证G5.1部署方案是否值得采用；它不等于G5.1生产验收完成。

## 1. 决定：采用每个部署根内的独立Python runtime

选择**随软件部署的独立Python runtime + 内部非editable安装**，不再让
Worker依赖用户机器上的Python/venv/editable环境。

推荐部署形状：

```text
<install-root>/
  python/       独立CPython runtime（解释器、DLL、stdlib、自持site-packages）
  runtime/      MLT/FFmpeg原生库、MLT模块、binding、数据（来自.runtime）
  bin/          ffprobe/ffplay（以及最终按实际依赖确认的FFmpeg工具）
  tools/        （原型探针；正式部署可移除）
  deployment-manifest.json
```

正式Worker启动方案（原型已验证方向，**尚未改生产启动器**）：

- 执行`<root>/python/python.exe`；
- 使用`-I -B`：
  - 不把cwd/脚本目录放在`sys.path`前面；
  - 忽略ambient `PYTHON*`环境变量；
  - 禁用user site；
  - `-B`禁止写pycache；
- MediaStudio以**非editable wheel**安装到`<root>/python/Lib/site-packages`；
  不靠PYTHONPATH把仓库源码塞回导入路径；
- `cwd`固定为受信部署目录（原型用部署根），**不能是lease/临时可写目录**；
- 使用最小显式环境，不复制ambient PATH/PYTHON*：
  - `PATH=<root>/bin;<root>/runtime/mlt-7.42.0/bin;<Windows System32>`；
  - `TEMP/TMP/TMPDIR`指向单独可写teardown目录；
  - `MEDIASTUDIO_RUNTIME_DIR=<root>/runtime`；
  - 明确传入`--lease <绝对路径>`，lease只作数据/状态目录，不作cwd/导入路径；
- Python import隔离和Windows native DLL搜索必须分开验证；
  `-I`只解决前者，不能替代可信cwd/受控PATH和DLL目录验证。

这个方案让解释器、stdlib、site-packages、MLT runtime、Worker包和FFmpeg工具
都落在一个可盘点、逐文件hash、后续G5.2可做原账户只读ACL的部署根内。
如继续依赖用户机器Python，`python_home`/site-packages/用户site/环境变量会
持续把不可控机器状态带入身份边界。

## 2. 原型构建

脚本：

- 构建/探针编排：`scripts/g51_standalone_prototype.py`
- 在被测独立runtime内运行的加载探针：`scripts/g51_standalone_load_probe.py`

原型产物位于ignored的`.cache/g5_1_standalone_runtime`，不提交大二进制；
复现命令：

```text
.venv\Scripts\python.exe scripts\g51_standalone_prototype.py
```

构建实际步骤：

1. 从当前base CPython 3.11.9复制独立`python/`：
   - python.exe、python3.dll/python311.dll/vcruntime DLL、DLLs；
   - stdlib（不含base site-packages、测试/Doc/Tools/UI无关部分、pycache）；
2. 从仓库build MediaStudio wheel并无deps/no-compile安装进
   `<root>/python/Lib/site-packages`：
   - source版本、pyproject版本、installed dist-info版本均为`0.33.0a0`；
   - 不再使用editable `.pth`或旧0.4.0a0 dist-info；
3. 复制真实`.runtime`（596文件，214 DLL+MLT模块/binding/data）；
4. 复制真实ffplay/ffprobe到部署根`bin/`；
5. 复制探针脚本与S2 fixture（仅原型验证用）；
6. 生成逐文件manifest；
7. 用独立runtime的`python.exe -I -B`执行真实S1/S2构建探针与隔离干扰探针。

原型artifact规模（逐文件manifest统计）：

```text
file_count      : 1,401
total_bytes     : 812,509,385 (约774.9 MiB)
manifest_sha256 : 62b17d4cbddf9aa7dd2679e6b23cb9fe338fd31a3687e55490e0b421d45b72c9
manifest文件sha : 646a77e4994c095bed94fbedc4a760feebf7608c2435eb528df8abfe9e4925dc
root counts:
  python          801
  runtime         596
  bin               2
  tools             1
  probe_fixtures    1
```

生成的新版wheel大小222,221字节，sha256：
`09b98ada9e1b5b78fa45ee6a9a517515f509cbd001bfbfaef86d6a300904d67a`。
大产物留在ignored cache；逐文件manifest已复制到
`docs/evidence/m2_g5_1_standalone_manifest.json`供独立审查。

原型manifest每个文件包含root相对path、root类别、size、SHA-256；顶层含
总文件数/总字节/聚合digest，不包含任何editable引用或pyc/pycache。
探针运行后重新hash整个artifact，digest保持一致（根未被探针修改）。

## 3. 真实加载隔离探针证据

证据：`docs/evidence/m2_g5_1_standalone_prototype.json`。
探针使用独立Python直接导入已安装MediaStudio，并调用真实
`build_s1_audio_graph` / `build_s2_audio_graph`构建完整图；不是只import
模块名。两个图均达到runtime/binding 7.42.0。

### 3.1 安全启动：干净env + 部署根cwd

`python.exe -I -B`、cwd=部署根、显式最小env：

```text
ok=true
flags: isolated=1, ignore_environment=1, safe_path=1,
       no_user_site=1, dont_write_bytecode=1
enable_user_site=false
sys.path: 只有部署根python/...路径
outside_sys_path: []

S1 built: graph_kind=s1_audio_only
         runtime=7.42.0 binding=7.42.0 native_modules=181
S2 built: graph_kind=s2_video_placeholder
         runtime=7.42.0 binding=7.42.0 native_modules=183

Python模块（带origin清单）: 118，全部位于部署根
最终native加载模块: 183，全部位于部署根或Windows目录
outside_python_modules: []
outside_native_modules: []
```

证据JSON保存全部118个Python模块名/绝对路径/origin归属，以及183个真实
进程native模块路径清单；`outside_*`为空。

### 3.2 安全cwd + hostile Python环境

cwd仍是部署根，但显式注入：

```text
PYTHONPATH   -> poison目录（含sitecustomize.py/恶意mediastudio包）
PYTHONHOME   -> poison/userbase（非真实runtime）
PYTHONUSERBASE -> poison/userbase（含usercustomize.py）
```

结果：**通过**。

- Python仍以`-I`忽略所有Python环境重定向；
- poison marker均未出现；
- 没有恶意mediastudio/sitecustomize/usercustomize载入；
- S1/S2真实图构建成功，模块origins仍全部在部署根/Windows。

### 3.3 Hostile cwd + Python poison（无native DLL poison）

把cwd换到可写poison目录（含恶意mediastudio包、sitecustomize、
usercustomize、PYTHONPATH/PYTHONHOME/PYTHONUSERBASE），但不放native DLL
poison：

结果：**通过**。

- `-I`/`-P`保证cwd不在sys.path，Python marker未出现；
- 已安装的部署根mediastudio未被poison包覆盖；
- S1/S2真实构建成功，模块origins仍全部在部署根/Windows。

### 3.4 Hostile cwd + native同名DLL poison

再在可写cwd放无效PE文件，文件名采用真实native依赖名：

- `libmlt-7.dll`
- `avcodec-63.dll`

Python仍由`-I`隔离（poison markers仍为空），但结果：**失败**。

```text
rc=1
S1AudioGraphError: MLT cannot open audio asset 'audio_s1_probe': ...s1_probe.wav
```

与3.3的对照说明：失败不是Python import，而是Windows native loader从
可写cwd选中了同名DLL，导致真实MLT初始化失败。

因此部署决策明确要求：

1. launcher必须把Worker cwd固定为部署根/其他受信只读目录，不能是lease或
   其他用户可写目录；
2. PATH使用显式最小列表（部署bin/runtime bin/System32），不继承用户PATH；
3. native DLL目录仍由runtime的既有`os.add_dll_directory`/PATH初始化及
   真实loaded-module盘点验证；
4. `-I`不是native隔离的替代品。

## 4. 当前原型解决的G5.1缺口

- **正式artifact形态**：独立部署根、版本0.33.0a0一致、非editable、
  dist-info与源码一致；不修改生产项目版本/pyproject。
- **Worker导入来源**：包直接安装到独立runtime的site-packages；`-I -B`
  下sys.path没有cwd/script dir/PYTHONPATH/user site；不依赖PYTHONPATH。
- **pycache**：artifact构建时无`.pyc/__pycache__`，要求从零干净构建；
  `-B`禁止新写；探针后artifact hash不变，manifest没有pycache条目。
- **ambient Python环境/user site**：`-I`忽略PYTHON*，安全cwd下注入
  hostile env仍不能载入poison；user site被禁用。
- **S1/S2真实加载**：真实S1/S2图在独立安装环境完成，实际Python/native
  模块路径均有清单且无closure外非系统路径。
- **逐文件manifest**：原型已生成可审查的逐文件path/size/SHA256与root分类、
  聚合digest、复验结果；不是仅aggregate digest。
- **artifact复验**：探针前后重新hash一致，无残留pycache/写入。

## 5. 尚未做、因此还不能宣称G5.1验收通过的事项

本次是部署方案决策+最小原型，**没有改生产pcm_stream启动器、Authorizer或
_worker_environment**；以下仍必须后续实施并验证：

1. 把独立部署artifact做成正式可重复build/installer，而不是当前从开发base
   Python复制+开发wheel脚本；对应锁定Python/依赖版本与构建来源。
2. 在正式启动器采用并实现本原型的安全launch contract；`-I -B`之外需要
   清理cwd/env/PATH等，不改变Authorizer协议；
3. 原型探针只直接调S1/S2 graph builders，并经已安装包真实加载MLT；尚未
   用新独立runtime跑完整`pcm_stream_worker`进程/`start_pcm_stream` lease
   协议与ffplay播放，也未将全部真实播放路径的Python/native模块逐项清单化
   （G4用的是原editable环境）。
4. 完整install artifact的只读ACL、祖先目录和pycache目录必须由G5.2覆盖；
   现有`check_runtime_deployment_readonly...`仍跳过pycache/pyc，原型未改它。
5. `-I`之外若采用更多DLL隔离（例如强制只从runtime/system目录加载）还需
   实测；原型已证明不能用hostile cwd运行Worker，必须由launcher拒绝。
6. 正式部署manifest/签名/provenance storage；当前manifest在ignored cache及
   docs/evidence里用于原型，不是安装器签名产物。
7. 完整closure的验证耗时、逐epoch重hash性能策略仍未决定（G5.1前预检的
   ~12s热verify属于原editable环境，不是新独立根的最终性能结论）。
8. 系统DLL/驱动信任边界仍需按既有ffplay trust-boundary证据分类，不把
   Windows系统模块混入用户可写closure。

## 6. 结论

- **方向决定**：采用独立随附Python runtime的部署模型，而不是依赖机器
  Python。
- **最小原型结果**：安全launch候选（私有Python + 安装wheel + `-I -B` +
  部署根cwd + 干净env/PATH + 根内ffprobe/ffplay）已通过真实S1/S2加载探针；
  未授权Python来源为空、未授权native来源为空，逐文件manifest可复验。
- **关键否定结果**：仅加`-I`不能保护Windows native loader；必须同时控制
  cwd/PATH/DLL目录，并用真实loaded modules验证。
- 尚未改生产代码；G5.1尚未完成正式生产验收。下一步应先固化正式deployment
  artifact/launcher，再按原型证据接G5.2只读ACL/G5.3运行期间稳定性。

Legacy WAV仍默认；PCM不接UI、仍实验性。本轮无生产代码改动，无全量/CI结论。
