# M2 G5.1实施前只读审查：完整生产运行环境Runtime Closure

Status: **read-only implementation preflight only; no production/test/UI code
changed**. Base: `a2aabf3543b08c626ec2a862a37322c6004abcb5` (G4.2 final).

G5.1只回答：当前运行环境到底是什么、现有closure实际覆盖什么、哪些实际
加载路径未覆盖、怎样定义可验收的完整生产closure。G5.2跨账户ACL固化、
G5.3运行期间稳定性、声卡/全量/CI不在本轮。

## 1. 当前没有“正式安装包”，只有editable开发环境

本机探测：

- `pyproject.toml`与`mediastudio.__version__`是`0.33.0a0`；
- `.venv/site-packages`中只有editable安装：
  - `__editable__.mediastudio-0.4.0a0.pth`内容为仓库`src`路径；
  - `mediastudio-0.4.0a0.dist-info`的`METADATA`/`direct_url.json`显示
    Version `0.4.0a0`、`editable=true`、指向开发仓库；
- 未找到MediaStudio自身的wheel/安装包/独立部署副本（`.cache/wheels`只有
  依赖wheel）；`pyproject.toml`/`src/pyproject.toml`不在当前worker_source
  closure根`src`中；
- 因此当前不能把开发venv称为“正式安装环境”，也不能用这份环境的closure
  宣称完整安装包验收。G5.1需要先确定正式build/deployment artifact，或
  明确做一份等价的只读部署副本；不能默默继续用editable状态。

版本0.33.0a0/0.4.0a0漂移是安装元数据一致性问题，不是已发现的授权绕过，
但说明现有dist-info不能作为发布身份依据；正式产物必须统一版本/构建号。

## 2. 现有closure实现的实际覆盖

`pcm_runtime_identity.capture_runtime_closure()`默认roots：

| root | kind | 当前路径 |
|---|---|---|
| mlt_runtime | tree | 仓库 `.runtime` |
| python_home | tree | `C:\Users\liuwe\AppData\Local\Programs\Python\Python311` |
| site_packages | tree | `.venv\Lib\site-packages` |
| worker_source | tree | 仓库 `src` |
| python_executable | file | base Python `python.exe` |
| ffprobe | file | 系统FFmpeg WinGet路径下`ffprobe.exe` |
| ffplay | file | 系统FFmpeg WinGet路径下`ffplay.exe` |

实际只读capture/verify结果：

```text
cold capture: 50.33s
warm capture: 12.12s
warm verify : 11.99s
file_count  : 14,063
total_bytes : 1,743,602,496 (1,662.8 MiB)
manifest_sha256:
  b6039b25cc61dc28d4591159d2483cd5e264161e5e15cc6a3f0f7417de34993f
```

按root粗略盘点（不含本次capture去重细节）：

| root | files | MiB | dll | pyd | py |
|---|---:|---:|---:|---:|---:|
| .runtime | 596 | 317.2 | 214 | 1 | 1 |
| python_home | 7,076 | 215.0 | 16 | 60 | 3,493 |
| site_packages | 6,339 | 704.7 | 360 | 79 | 1,743 |
| worker_source(src) | 50 | 0.7 | 0 | 0 | 50 |

`python_executable`与python_home中的python.exe按解析路径去重；ffprobe/
ffplay两个外部单文件加入后与总数一致。默认closure是一个**广泛目录超集**，
不是“实际加载模块列表”；它确实覆盖了整个`.runtime`的596个文件而非只读
旧manifest的8个artifact，但尚未证明所有动态加载入口都在这些root里。

现有`.runtime/runtime-manifest.json` v2只有8个artifact hash，是health
manifest；`capture_runtime_closure()`会hash整棵runtime树（214个DLL+插件+
数据），但生产closure不能把这个旧manifest当完整身份。

`_manifest`规则（只读检查）：

- 对树root逐个文件SHA-256/大小，汇总一个aggregate manifest digest、file_count、
  total_bytes；`RuntimeClosure.verify()`重读所有文件重新hash并比较；
- 跳过`__pycache__`、`.pyc/.pyo`；跳过已解析重复路径；发现symlink/reparse
  point拒绝；文件缺失/不可读报RuntimeClosureError；
- `RuntimeClosure`对象不保存逐文件清单，to_dict只含digest/count/bytes/roots/
  路径信息；逐文件清单在内存`_manifest`中临时生成。

## 3. 调用频率与性能现状

`pcm_authorization._validate_environment()`在以下两处调用完整validation：

- `_try_authorize()`（Grant authorize）调用一次；
- `verify_epoch_verification()`（每个epoch验证）再调用一次。

该函数先做环境检查，再`closure.verify()`完整重hash，再做只读部署权限检查。
当前真实closure在OS缓存热时verify约12秒，冷capture约50秒；13,000+文件每次
epoch完整重hash的代价会成为实际播放启动延迟/超时/并发风险。G5.1不能为了
性能把覆盖缩小回8个artifact；应先把“完整manifest内容/可验证性”确认准确，
再在G5.3/G5.1后续设计可证明的缓存/只读部署/增量验证方案。

## 4. 实际Worker导入路径中的未封印位置

只读模拟Worker的base interpreter环境（真实`_WORKER_PYTHON`实际解析到base
Python；Worker env设置真实source_root、venv site_packages；cwd为临时lease
等价的临时目录），`-m site`的`sys.path`为：

```text
0  <lease cwd>                         # 不在closure
1  <repo>/src                         # closure root worker_source
2  <repo>/.venv/Lib/site-packages      # closure root site_packages
3  <python_home>/python311.zip
4  <python_home>/DLLs
5  <python_home>/Lib
6  <python_home>
7  <python_home>/Lib/site-packages
```

其中1–7都落在closure的src/python_home/site_packages树中；0不是。

### 4.1 高优先级实际缺口：lease cwd是sys.path[0]

- `pcm_stream.start_pcm_stream()`用`tempfile.mkdtemp(prefix="mediastudio-pcm-")`
  建真实lease；本机会话`tempfile.gettempdir()`返回仓库根（临时目录TEMP
  设置与Python实际选择见探测），lease实际位于可写、未封印目录；
- Worker命令`[python, "-u", "-m", "mediastudio.engines.mlt.pcm_stream_worker",
  "--lease", ...]`，没有`-P`/`-I`/`PYTHONSAFEPATH`；`-m`把cwd（lease）放到
  `sys.path[0]`；
- lease需要Worker写入launch/status/stderr文件，属于可写运行目录，不能简单
  加入只读closure；需先使Worker导入路径忽略cwd/lease，或证明lease内不存在
  可影响imports的内容，且防止竞争写入；
- 该位置同时也可能进入Windows原生DLL搜索/loader（cwd），应纳入真实加载
  模块审计，不能只看Python import。

这属于当前已实现路径的真实覆盖缺口，不是仅未来风险。

### 4.2 高优先级：`__pycache__`被排除但仍可能被CPython加载

- `_manifest`显式跳过`__pycache__`及`.pyc/.pyo`；
- `check_runtime_deployment_readonly_for_current_user()`的目录/文件审计也
  跳过`__pycache__`和pyc；
- 当前开发`src`存在8个`__pycache__`目录、50个pyc文件；Python默认
  `dont_write_bytecode=False`，现有pyc可在source timestamp/size匹配时被
  加载；
- 因此“只hash .py源码并跳过pyc”并不等于“所有可被执行的代码都已封印”：
  pyc仍可能影响实际执行字节码，且ACL审计不覆盖这些目录。

G5.1需决定：部署时保证Worker不会从closure外/未审计pyc加载（并证明）；或
把实际可加载的pyc纳入身份；或在受控启动下排除pycache加载。单纯保持现在
的排除规则不足以宣称完整执行闭包。

### 4.3 ambient Python环境/user site

当前进程探测：`PYTHONPATH`、`PYTHONHOME`、`PYTHONUSERBASE`、
`PYTHONNOUSERSITE`、`PYTHONSAFEPATH`均未设置；`sys.flags.safe_path=False`、
`ENABLE_USER_SITE=True`、user site路径`C:\Users\liuwe\AppData\Roaming\Python\
Python311\site-packages`当前不存在。

当前相关实现：

- `_validate_environment()`拒绝ambient `PYTHONPATH`/`PYTHONHOME`，但未检查
  `PYTHONUSERBASE`/`PYTHONNOUSERSITE`等可能改变user site的变量；没有拒绝
  `PYTHONUSERBASE`等；
- `_worker_environment()`复制全部`os.environ`，设置
  `PYTHONPATH=source_root+venv site_packages+(old PYTHONPATH)`，只清
  `QT_*`/`QTWEBENGINE*`；保留ambient `PYTHONHOME`/`PYTHONUSERBASE`/PATH等；
- authorizer拒ambient PYTHONPATH/HOME发生在verify时；Worker以后才重新构造
  env，之间环境变化/TOCTOU属G5.3；G5.1只需记录当前env为空并不等于部署已
  固化。

`.pth`检查：venv site当前有`distutils-precedence.pth`（在site tree内）与
editable `.pth`（指向被覆盖的`src`）；base Python site-packages里是
site tree内文件；未发现指向closure外的第三方`.pth`。但site/user-site
可用时，`.pth`是可执行入口，正式部署需把有效site roots和.pth纳管。

## 5. FFmpeg / ffplay / ffprobe依赖边界

现有closure只把`ffplay.exe`、`ffprobe.exe`分别按单文件hash，不包含其
同目录的任意DLL。实际环境核对：

- FFmpeg bin目录只有`ffmpeg.exe`、`ffplay.exe`、`ffprobe.exe`，没有同目录
  DLL；没有`ffmpeg.exe`在PCM Worker路径被调用（本路径只见play/probe）；
- 对实际ffplay的PE import表只依赖Windows系统DLL（39个imports，无非系统）；
  ffprobe PE imports 36个，无非系统；
- 已有`m2_ffplay_trust_boundary.json`记录真实播放时51个modules：49个
  Windows OS组件、1个pinned ffplay exe、1个WHCP签名Vulkan runtime
  (`C:\Windows\SYSTEM32\vulkan-1.dll`)；所有模块有sha/签名分类；
- 既有`m2_ffplay_dependencies.json`也记录ffplay只加载Windows系统模块。

因此对**当前**FFmpeg build，把ffplay/ffprobe exe单文件绑定可能足够（系统
OS/驱动程序不在in-process closure边界）；但这不是可永久假设的结论：更换
FFmpeg build可能变成动态DLL依赖，G5.1正式验收必须按实际产物重新做PE+
loaded-module盘点。ffprobe没有本轮新做live loaded-module扫描，仅有PE
import检查；应补齐同样的真实加载证据。系统/WHCP模块的信任边界需在文档中
明确，不计入用户可写closure。

## 6. 其他已确认的边界/差异

- `.runtime`完整树由closure覆盖，旧8-artifact manifest不是完整身份；
- capture默认`RuntimeLayout.default()`会受`MEDIASTUDIO_RUNTIME_DIR`覆盖，
  ffprobe/ffplay默认从`PATH`解析；生产capture应使用部署固定的显式路径，
  不能依赖调用者环境（G5.1设计需明确）；
- symlink/reparse point在树内被拒绝；根本身解析后按绝对路径绑定；硬链接
  无单独处理但内容变化会被hash发现；
- closure digest是整组文件聚合；没有保存逐文件manifest artifact供独立
  审计。G5.1若要求“manifest覆盖真实依赖闭包”，建议产出可审查的逐文件
  清单/来源分类，而不只记录aggregate digest；
- 全部14,063文件中相当部分是未加载的可选包/依赖（PySide/Qt等），故这是
  安全超集而非最小loaded closure；在G5.1实施里应区分“安装完整性树”与
  “实际加载闭包”，两者都要证明覆盖，不要假称当前数量就是最小依赖。

## 7. G5.1建议的实施前决策/后续工作

1. 先确定正式部署artifact与发布身份：构建/打包稳定的MediaStudio部署
   副本（固定Python base/runtime/site/source/ffmpeg路径），统一版本；
   把editable dist-info漂移清掉。G5.1验收应在这份副本上做。
2. 关闭实际路径逃逸：Worker导入路径移除cwd/lease、禁user site、不继承或
   追加ambient Python env/DLL search路径；需要明确采用解释器flag和/或
   Worker启动前清理`sys.path`，验证lease内同名模块/DLL不被加载。
3. 处理pycache：部署不留可加载pyc或使Worker不读未封印pyc；ACL审计也要
   覆盖任何仍可加载缓存，不能继续“identity/ACL都跳过”而未证明不可加载。
4. 做真实加载盘点：至少真实S1/S2 Worker启动+播放/取消路径的Python模块、
   `.pyd`、MLT插件、FFmpeg工具依赖；记录每个实际加载路径并分类为
   closure内或被明确允许的Windows系统模块。补齐ffprobe live模块证据；
   验证`sys.path`/module origin和loaded DLL中没有lease cwd或closure外文件。
5. manifest格式：保留完整逐文件/根分类和总digest，支持跨账户部署副本
   重验；明确是否存储逐文件manifest、build metadata、文件mtime变化策略。
6. 在完整覆盖确定后再评估性能：当前1.66GiB全量hash每次epoch约热12s
   （冷capture50s），必须先量清每次verify/ACL成本，再设计只读部署下可证明
   的缓存/验证策略，不能以缩小覆盖换速度。
7. 最后才进入G5.2跨账户只读ACL固化（当前开发树可写，旧ACL证据是
   597文件/332MiB副本的原型，不等于14,063文件完整部署审计）；G5.3再
   处理验证→Worker启动→播放期间的TOCTOU/身份稳定性。

G5.1本轮没有生产代码/测试改动，没有新建最终部署/manifest，也没有声称
跨账户ACL、完整安装包、声卡输出、全量或CI已验收。Legacy WAV仍默认，
PCM仍实验性，TimelineWindow实验开关仍未接。
