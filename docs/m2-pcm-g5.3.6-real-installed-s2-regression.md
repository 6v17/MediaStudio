# M2 G5.3.6：真实安装版S2/Worker placeholder回归

Status: **G5.3.6 real installed S2 regression passed locally.** 真实
Medium pcm-runner下完成phase12 S2授权、真实Worker placeholder
ffprobe、真实PCM播放与清理；Worker内部生成的ffprobe被Win32进程树
监控捕获并确认使用部署根`bin/ffprobe.exe`和显式最小env/cwd。

Code baseline: `9c24216d88b5d6e11459e9231cf67d93b2a42d1d`

Evidence:

- `docs/evidence/m2_g53_6_s2_real_installed.json`
- `docs/evidence/m2_g53_6_worker_import_verbose.log`
- `docs/evidence/m2_g53_6_experiment_context.json`

Harness: `scripts/probe_g53_2_real_runtime_scope.py --scenario s2`
（harness-only；加入Win32进程树/PEB观测，没有修改生产源码）

## 1. 构建与安装

clean source tree（HEAD `9c24216`）构建：

```text
files=5382 bytes=1,493,520,123
manifest_sha256=263bc4ad65dc1a222d44ebe5f82e04b1e748b1da3db2b42d19daab731e1b4434
stage closure digest=3abb8785afd9dc4c6ed41047f037e4b94ec2573c04a128e2a2bdb29f01ec3381
MediaStudio wheel sha=8e788173dc71225968e9cfb89328943bdb7c61a3237744fd0c977af4dde9c4ec
builder checks=all true
```

正式per-user安装器6/6通过；首次运行4/4通过；真实安装路径closure：

```text
manifest_sha256=4447b458ea5e96c29c6f2cfd0b0e70f19a525c16f53786364b888c122d267eb5
5382 files / 1,493,520,123 bytes
before == after (changed=false)
```

## 2. 真实S2项目与Worker占位ffprobe

使用真实phase12项目资产（`phase12_demo.project.json`、`a1_blue_440.mp4`、
`a2_green_660.mp4`）和真实placeholder `v1_base.mp4`；复制到
data root temp下的runner可读目录，未修改生产源码/样本内容。

真实Authorizer：

```text
authorize.allowed = true
direct parent-spawned ffprobe = 3
  PID27764, PID18652, PID25644 (all Medium S-1-16-8192)
  each: inherits_env=false, inherits_cwd=false
        cwd=...\HostRuntime\bin
        env keys={SystemRoot,WINDIR,SystemDrive,Path}; Path=C:\Windows\System32
  observed modules: 42 / 41 / 42 (install_closure 1 each; rest os_trusted)
  runner_writable/other modules = none
```

Worker placeholder validation的ffprobe（由Worker进程内部生成，不是父
probe的Popen直接子进程；harness通过Toolhelp进程树+PEB捕获）：

```text
PID 20640, parent Worker PID 33444
token integrity S-1-16-8192 (Medium)
image_path = ...\HostRuntime\bin\ffprobe.exe
commandline = "...\HostRuntime\bin\ffprobe.exe -v error -show_streams
               -show_format -of json ...\temp\s2_samples\v1_base.mp4"
cwd = ...\HostRuntime\bin
environment = {
  Path: C:\Windows\System32,
  SystemRoot: C:\Windows, WINDIR: C:\Windows, SystemDrive: C:
}
observed modules = 41  (install_closure 1 + os_trusted 40)
runner_writable/unexpected modules = none
```

这确认了G5.3.3接通的Worker S2 placeholder路径在真实安装版中不是只靠
单测：它确实由Worker调用了部署根内绑定的ffprobe，且进程实测env/cwd
是显式最小契约。

## 3. 真实S2 PCM播放、清理与模块来源

同次运行：

```text
worker PID33444: 207 observed modules (install_closure136 + os_trusted71)
ffplay PID28108: 52 observed modules (install_closure1 + os_trusted51)
direct ffprobes: 42/41/42 modules (install_closure1 each)
worker-spawned ffprobe: 41 modules (install_closure1 + os_trusted40)
all runner_writable/other/unexpected modules = none

Worker Python verbose imports observed = 104 paths (all install_closure)
  log bytes=38922, sha256=0a3db61e57fbe0fe0ea833bd1c7465ced37097c551fa20c407199cd2e555d906

authorize.allowed = true
worker return code = 0, ffplay return code = 0
terminal=completed, cleanup_confirmed=true, permit_released=true,
active_epochs=0, handle_closed=true, lease_removed=true
S2 PCM bytes = 1,536,000 expected / delivered / consumed
```

权限负向：production readonly audit before/after ok、violations=[]；
manual tree audit before/after all_write_denied=true；连续monitor
**942 samples / 942 create attempts / 0 create success / allowed []**；
真实安装closure manifest前后不变。harness **21 checks all true**
（包含Worker-spawned ffprobe exactly-once、explicit bound contract、
no writable/unexpected modules和expected S2 PCM bytes）。

时间线（harness观测）：direct ffprobe最后verify→Popen约
1037.374/1114.604/1153.838 ms；Worker 16.386 ms；ffplay 1.374 ms。
这些仍是可用replica实验的baseline，不是TOCTOU已被修复的证据。

## 4. 局限

- 真实安装版S2播放/清理已通过；仍未做replica篡改E02/E03/E05等实验。
- Toolhelp模块采样是周期性的，不是完整ETW loader事件流；PEB读取为
  观测时采样。Worker `-v`只证明Python import路径（104条均安装根）。
- PEB读取成功1次是实际进程观测，不宣称对任意未来进程形状都成功。
- dummy SDL/offline audio，不证明物理声卡输出。
- 没有CI或全量pytest通过声明。
- G5.3.5不可变env与G5.3.6真实S2均没有修复TOCTOU；仍按计划在
  G5.3.7进入replica E02/E03/E05。
