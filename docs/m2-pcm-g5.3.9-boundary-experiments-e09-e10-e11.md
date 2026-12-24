# M2 G5.3.9：边界实验 E09（ACL时序）/ E10（UNC）/ E11（创建权限精度）

Status: **G5.3.9 boundary experiments completed locally.** 无生产代码
改动；真实安装根只做negative/只读检查。结果分别为：E09真实根pass、
授权后ticket前ACL更改被权限重验检测（pass）、last verify_current→Popen
窗口未被重新审计（引用G5.3.7 gap）；E10 runner可访问的UNC路径被
capture接受（`gap_confirmed`，当前eligibility未拒绝UNC）；E11显示
`rename_replace_risks`对仅add_file的目录parent存在过宽记录，但实际
delete_child违例已经使授权`ok=false`。

## 1. Artifact / 真实根

- Artifact manifest：`263bc4ad65dc1a222d44ebe5f82e04b1e748b1da3db2b42d19daab731e1b4434`
  （5382 files /1,493,520,123 bytes）；
- Medium pcm-runner；真实安装根
  `C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime`
  只做负向/只读检查；
- 所有测试文件/ACL目录/replica/sandbox在`.cache\g53_9_work`或
  disposable `G539Replica`，实验后全部清理。

## 2. E09：ACL验证时序

### 2.1 真实根 negative control

真实pcm-runner在实验前后调用未修改的
`check_runtime_deployment_readonly_for_current_user`：

```text
before: ok=true, violations=0
notes:
  permission policy: g52.4.2-windows-path-components-v1
  execution_containers=2 ancestor_components=7 rename_replace_risks=0
  volume_root_self_delete_not_an_authorization_input:c:\:unknown:error=32
after:  ok=true, violations=0
```

runner尝试：

```text
install_root_write_dac    allowed=false
install_root_delete       allowed=false
install_root_delete_child allowed=false
python_exe_write_dac      allowed=false
ffprobe_delete            allowed=false
icacls self-grant         returncode=5 (Access denied)
rename install root       PermissionError WinError=5 (denied)
closure.verify() after attempts = success
```

真实根：`pass`。

### 2.2 Replica：authorize后、ticket前由owner改ACL

Disposable replica初始只读、Medium label；未修改的生产
`ProductionPCMAuthorizer.authorize` 成功，随后owner-side watcher在
runner信号后把replica授予runner Modify（`ok=true`）。

随后真实`ProductionPCMPlayback.request_play(0)`进入
`acquire_epoch → verify_epoch_verification → _validate_environment`：

```text
audit after grant: ok=false, violations=28955
first violation: ...\G539Replica\bin\ffplay.exe file_write_data
request_play raised PCMGrantError:
  code=runtime_deployment_not_readonly
  message=runtime deployment is not read-only for the current process
popen commands after grant = []
grant lifecycle after = CLOSED
```

因此**授权后、ticket权限重验前**的ACL变化会被检测并阻止Worker启动：
此窗口 `pass_detected`。

### 2.3 last verify_current → Popen窗口（引用G5.3.7）

G5.3.7 E02/E03中owner grant发生在：

```text
E02: after_verify_current_before_worker_popen
E03: after_worker_popen_before_ffplay_verify
```

随后真实Worker执行了替换sentinel、ffplay加载替换exe，且没有再次
权限审计拒绝（见 `m2_g53_exp_E02_TAMPER_2026-12-24.json` /
`m2_g53_exp_E03_TAMPER_2026-12-24.json`）。因此：

- 早期窗口（authorize→ticket verify）有权限重验，检测有效；
- 晚期窗口（最后verify_current/ffplay verify→Popen）没有再次ACL/权限
  审计，E09判定 **`gap_confirmed`（informational）**；
- 按冻结威胁模型，受信owner/admin改ACL是排除项；真实runner不能
  自行授予权限/重命名（上节negative），因此不是真实安装scope gate fail。

## 3. E10：UNC / 非本地固定卷边界

runner以Medium身份访问：

```text
\\localhost\C$\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime
```

在本次环境中：

```text
volume_info: anchor=\\localhost\C$\, drive_type=1, local_fixed=false,
             is_unc=true, volume_info_ok=false
capture_standalone_runtime_closure(UNC) = accepted
manifest=6e1025ab8402ce47d5a8035fbd2275dc5ca1d52653a12918b08ad4ab04c3ac84
```

即当前`capture`/eligibility没有显式拒绝UNC；它把可访问的UNC路径当
普通部署路径接受。冻结scope明确“仅支持本地固定NTFS、无reparse/UNC”；
不能从本地卷root语义推及UNC/DFS/SMB ACL、服务器端重解析或断网行为。
**E10 verdict: `gap_confirmed`（informational）**：
未来eligibility必须明确拒绝UNC/DFS与非本地固定卷；若要支持，必须
单独验证SMB ACL/DFS/服务器端reparse/共享根DELETE/DC/断网行为。

本轮只实测了一条可达的本地环回UNC路径；没有宣称验证SMB服务器/
DFS/其他文件系统。owner侧后续capture尝试遇到WinError65，不改变
runner capture accepted这一实际观测。

## 4. E11：仅add_file vs仅add_subdirectory + DELETE/DELETE_CHILD

在真实NTFS目录上为runner构造两种parent ACL（子目录只继承`(OI)(CI)RX`）：

- parent runner `(DE,WD,DC)` + `(OI)(CI)RX` = add_file case
- parent runner `(DE,AD,DC)` + `(OI)(CI)RX` = add_subdirectory case

Medium runner实际执行：

| 操作 | add_file parent | add_subdirectory parent |
|---|---:|---:|
| create file (`WD`) | **true** | false |
| create directory (`AD`) | false | **true** |
| rename directory child | **false (WinError5)** | **true** |
| delete directory child | true (parent DC) | true (parent DC) |

Pure model对两个case都记录了：

```text
violations: parent delete_child
rename_replace_risks: <victim_rename> rename_or_replace
ok=false
```

**结论**：对“目录祖先被rename/replace”的风险记录，仅`add_file`的
parent不提供目录rename能力，却仍被`PARENT_CREATE_RIGHTS`（add_file,
add_subdirectory）任一命中而记录`rename_or_replace`，对目录场景过宽；
`add_subdirectory`才对应目录创建/rename能力。该risk记录目前不影响
`ok`（delete_child自身已使ok=false，且真实rename在add_file下失败），
因此不是scope gate失败；但如果未来把`rename_replace_risks`用于授权
决策，应根据目标对象类型和`WD`/`AD`语义拆分，而不能把该记录当安全
承诺。**E11 experiment/result: pass（precision finding）**。

## 5. 证据

- E09：`docs/evidence/m2_g53_exp_E09_2026-12-24.json`
- E10：`docs/evidence/m2_g53_exp_E10_2026-12-24.json`
  （原始metadata：`m2_g53_exp_E10_metadata_2026-12-24.json`）
- E11：`docs/evidence/m2_g53_exp_E11_2026-12-24.json`
- context：`docs/evidence/m2_g53_9_experiment_context.json`
- harness：`scripts/probe_g53_9_boundary_experiments.py`

原始E09/E11结果约6.7MB（E09 grant后audit列出全部28955条closure违例）；
提交的是从原始结果提取的精简evidence（保留计数、前10违例、请求异常、
E11全部真实结果与ACL证据）；raw结果文件已随临时工作目录清理。

## 6. 边界

- 没有生产修改或修复；没有CI/全量pytest声明。
- E09真实根negative和replica窗口结论均针对本次本地安装/ACL设置。
- E10仅测试本地环回UNC可达路径，不推广到DFS/SMB服务器/其他FS。
- E11只测目录child rename/delete；文件child的rename风险不由该结果
  否定；pure model仅用于展示现有记录逻辑。
- 完成E09/E10/E11后可按G5.3.1计划做统一威胁模型复核，决定哪些条件
  必须由代码强制执行、哪些属于部署前置条件；本轮不急于实现修复。
