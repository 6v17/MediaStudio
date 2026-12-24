# M2 G5.2.3：Host Build输入闭合与QtWebEngine Runtime Smoke

Status: **source/toolchain input closure and real normal-sandbox QtWebEngine
runtime smoke passed locally; not formal installer/UI/G5.3/CI claim**.
Base: `238a49dc74b867e0edcd223847c416b6f0a18f1f`.

本轮只做两件事：

1. 把MediaStudio源码身份与wheel构建工具链纳入lock/evidence；
2. 真正启动QtWebEngine页面、加载本地HTML、执行JavaScript，验证
   QtWebEngineProcess、资源/locales和正常sandbox路径在真实pcm-runner下工作。

没有接TimelineWindow UI，没有进入G5.3。

## 1. MediaStudio源码身份与构建工具链

`packaging/host-build-lock.json`新增：

```text
mediastudio.source_git_commit = 238a49dc74b867e0edcd223847c416b6f0a18f1f

source_tree（wheel/metadata输入）:
  selection: pyproject.toml, README.md if present,
             src/mediastudio/** (exclude __pycache__/*.pyc/*.pyo)
  files=53
  bytes=861,446
  tree_sha256=eb142491c23e922f8f3c9deafec2dc3005bad0ca1cc1f186ceab5caddaa0b4ec

build_toolchain:
  build_backend=setuptools.build_meta
  pip=24.0
  setuptools=65.5.0
  wheel=0.48.0
```

`scripts/build_g52_2_host_artifact.py`现在在构建前：

- 计算并校验上述source_tree hash（不是只看git HEAD文本）；
- 检查当前builder的pip/setuptools/wheel版本与lock一致；
- 记录构建时git HEAD、source inputs dirty状态和工具链版本；
- 将source/toolchain checks纳入`all_checks_ok`。

本轮重新构建的host artifact：

- `source_inputs_dirty=false`；
- `git_head_at_build=238a49d...`；
- source_tree/toolchain checks均通过；
- manifest仍为
  `54116ace1da7b93617b0e8e6972d16e3ecf988b5df50220dcc3f170309179fcd`
  （5380 files/1,493,506,288 bytes）；
- MediaStudio wheel SHA仍为
  `f8d2066e26105144006214cf0f319bbb67fa5b3263164ebdeb5455fce97a0620`。

说明：之后提交的packaging/build文档文件不在wheel源码树选择内；只要
`pyproject.toml/README.md/src/mediastudio`树hash与工具链不变，构建输入仍
匹配lock。Git HEAD在build evidence里是实际构建时记录，不把后续纯文档/
packaging提交误判为源码变更。

## 2. QtWebEngine真实运行smoke

新增`scripts/probe_g52_3_webengine_smoke.py`。它不使用`--no-sandbox`、
不设置`QTWEBENGINE_DISABLE_SANDBOX`/`QTWEBENGINE_SANDBOX`，使用正常
`QTWEBENGINE_CHROMIUM_FLAGS=--user-data-dir=<runner_userdata>/...`
（Set BEFORE importing PySide6/QtWebEngine）、`QT_QPA_PLATFORM=offscreen`、
`QT_QPA_FONTDIR`.

### 2.1 Medium标签部署根：正常sandbox路径通过

同一新构建artifact复制到
`C:\Users\Public\Documents\MediaStudioG523Preflight\install`
（该根没有Low Mandatory Label；owner liuwe，runner pcm-runner RX；
`runner_userdata`在根外，runner Modify）。复制后重新计算manifest仍为
`54116a...`，无pycache。

真实pcm-runner（不是Administrator；result文件owner为pcm-runner）运行：

```text
<Public Host root>\python\python.exe -I -B
  <probe>\g52_3_webengine_smoke.py --user-data-root <runner_userdata>\webengine
```

实际结果：

```text
QWebEnginePage local HTML loadFinished(ok=True)
document.title = "G52.3 WebEngine"
document '#out' text = "js-answered-42"
window.g52Value = 42
toHtml contains "js-answered-42"

QtWebEngineProcess.exe:
  count = 1 (renderer, --type=renderer)
  executable under Public Host root:
    ...\install\python\Lib\site-packages\PySide6\QtWebEngineProcess.exe
  loaded native modules = 98
  outside root/Windows = []
  command line resources path:
    --webengine-resources-path=".../install/python/Lib/site-packages/PySide6\resources"
  command line locales path:
    --webengine-locales-path=".../install/python/Lib/site-packages/PySide6/translations\qtwebengine_locales"

QTWEBENGINE_DISABLE_SANDBOX = null
QTWEBENGINE_SANDBOX = null
QTWEBENGINE_CHROMIUM_FLAGS = "--user-data-dir=<runner_userdata>\webengine\webengine_profile"
any --no-sandbox in children = false
any --disable-web-security = false
```

资源文件确认都在Host安装根内并记录size/SHA-256：

```text
PySide6/QtWebEngineProcess.exe
PySide6/resources/icudtl.dat
PySide6/resources/qtwebengine_resources.pak
PySide6/resources/v8_context_snapshot.bin
PySide6/translations/qtwebengine_locales/en-US.pak
```

child smoke checks共10项全部true；其中明确包括：

- `ran_real_qtwebengine_page`
- `load_finished_ok`
- `javascript_executed_expected_values`
- `tohtml_contains_javascript_result`
- `qtwebengineprocess_under_install`
- `loaded_modules_only_install_or_windows`
- `no_no_sandbox_flag_observed`
- `no_disable_web_security_flag_observed`
- `no_sandbox_disable_env`
- `all_resources_present_under_install`

### 2.2 Low Mandatory Label对照：sandbox启动失败（部署环境要求）

同一份manifest完全相同的artifact最初位于repo `.cache`测试根；该根继承
`Mandatory Label\Low Mandatory Level:(I)(OI)(CI)(NW)`（DSH开发cache）。

在同样的pcm-runner、同样无`--no-sandbox`配置下：

```text
loadFinished(ok=False)
RuntimeError: local HTML did not load
```

owner侧/runner侧verbose Chromium日志均出现`Process.Sandbox.Launch.Error`，
renderer消失（`ProcessGone: 7 (18)`）。

仅为诊断，在Low标签根下给`QTWEBENGINE_CHROMIUM_FLAGS`加`--no-sandbox`后：

```text
loadFinished=True, JS/toHtml正确
QtWebEngineProcess renderer command line contains --no-sandbox
smoke checks: no_no_sandbox_flag_observed=False
all_checks_ok=False  # 该诊断结果明确不算通过
```

将**同一manifest**artifact复制到无Low标签的Public根后，正常sandbox路径
（无`--no-sandbox`）成功。结论：

- 正常sandbox路径已在真实pcm-runner+Medium标签部署根下通过；
- 部署artifact不能位于继承Low Mandatory Label的DSH开发cache路径；
  正式installer必须选择Medium/正常完整性安装位置（如Program Files/
  per-machine install），并验证该标签不是Low；
- `--no-sandbox`诊断结果已保留但不计入通过。

## 3. 证据

- merged evidence：`docs/evidence/m2_g52_3_host_input_and_webengine.json`
- 更新后的build evidence：`docs/evidence/m2_g52_2_host_build_evidence.json`
- lock：`packaging/host-build-lock.json`
- builder：`scripts/build_g52_2_host_artifact.py`
- smoke脚本：`scripts/probe_g52_3_webengine_smoke.py`

合并evidence checks共17项全true（build source/toolchain、重建manifest、
Public root manifest一致/无pycache/无Low标签、正常sandbox全部smoke checks、
Low标签失败对照、no-sandbox诊断明确不计通过、result owner pcm-runner、
非管理员）。本轮预检测试任务/launcher、`.cache` work、Public测试Host副本
及ignored辅助文件均已清理；证据不含密码。

## 4. 仍未完成边界

- 没有接UI/TimelineWindow，没有启动正式应用窗口；QtWebEngine smoke只测
  `QWebEnginePage`本地HTML/JS/toHtml/Chromium进程/资源与正常sandbox路径；
  未测外部网站、网络TLS、媒体播放、WebChannel/QWebChannel桥接或长期稳定性。
- 未做正式installer；Public Documents根只是可用的Medium标签预检位置，
  不是最终安装目录决策。正式安装器仍需选择正确安装目录、验证标签、
  创建per-runner用户数据目录。
- CPython仍是本机安装prefix的hash pin，MLT/FFmpeg仍是本地真实快照pin；
  没有pin官方独立Python分发/上游软件包签名。
- builder的pinned URL自动下载路径仍使用预取校验wheels，未实际走网络。
- `__pycache__/.pyc/.pyo`仍由build gate硬性拒绝；artifact运行后无pycache。
- 没有全量pytest/CI；没有G5.3运行中TOCTOU；没有物理声卡验证（WebEngine
  smoke本身无音频）。

下一步：正式installer/安装目录完整性标签检查、per-runner数据目录provision，
以及正式Host打包接入；之后再进入G5.3。
