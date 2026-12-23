# M2 G5.2.4.2：只读权限语义重构与G5.2.4 Medium回归

Status: **G5.2.4.2 local verification passed.** The readonly checker now uses
an explicit path-component permission model; a fresh installed Host artifact
ran the complete strict PCM playback chain as the real Medium `pcm-runner`,
and installed QtWebEngine normal-sandbox smoke passed again. No G5.3/UI work
was started.

Code commit: `322d5cbafcd9b37cfc99498ec72c9d4387d5126c`
Evidence: `docs/evidence/m2_g52_4_2_readonly_semantics_regression.json`

## 1. 重构内容

### 1.1 独立纯逻辑

新增`src/mediastudio/engines/mlt/pcm_runtime_permissions.py`（无文件系统
或Win32调用）：

- `AccessState`: ALLOWED / DENIED / UNKNOWN；
- `RightObservation`: 一个path/right的有效权限观测；
- `DeploymentPermissionModel`:
  - `closure_files`：closure捕获的所有文件；
  - `closure_dirs`：closure树内全部目录；
  - `execution_container_dirs`：closure roots的直接父目录（部署根、bin等）；
  - `ancestor_directories`：execution containers之上的目录组件，含直接
    parent/volume-root标记；
- `evaluate_runtime_deployment(model, observations)`返回：
  - `violations`（授权阻断）；
  - `rename_replace_risks`（rename/replace组合风险记录）；
  - `notes`（drive-root delete观测等）。

### 1.2 拒绝规则

保留严格拒绝：

- closure files：所有file mutation rights（write data/append/attrs/EA、
  delete、write_dac、write_owner）；
- closure dirs + execution containers：所有dir mutation rights
  （add_file/add_subdirectory/write attrs/EA、delete_child、delete、
  write_dac、write_owner）；
- ancestor目录：`write_dac`、`write_owner`始终严格拒绝；组件自身
  `delete`拒绝；其直接父目录的`delete_child`拒绝；
- 任何授权相关right为UNKNOWN（非ACCESS_DENIED）仍fail-closed。

收窄的部分只针对execution containers之上的**远祖目录**：

- 远祖仅有`add_file` / `add_subdirectory` / write attrs/EA **不再单独**
  构成非法写runtime；
- 但delete authority（组件`delete`或父`delete_child`）与父create权限
  组合时，记录`rename_or_replace`风险；delete authority本身已经导致
  拒绝，不能据此绕过；
- 直接父目录create alone不拒绝；与delete authority组合时才是
  rename/replace能力（由G5.2.4.1 Windows操作验证支持）。

### 1.3 drive-root特殊语义

对路径链到卷根：

- `write_dac`、`write_owner`、`delete_child`严格检查；allow或unknown均
  拒绝；
- 卷根自身的`delete`不作为授权输入：普通Win32文件API不能删除/重命名
  卷根，不能把它当作grant或denial；
- collector仍记录真实观测到`notes`，例如：
  `volume_root_self_delete_not_an_authorization_input:c:\:unknown:error=32`；
- 这解决的是“祖先只可创建无关条目却让正常Windows永远无法使用PCM”的
  问题，不是删掉检查，也没有改系统ACL。

### 1.4 Windows collector接线

`check_runtime_deployment_readonly_for_current_user()`现在：

1. 枚举closure文件/closure树目录；
2. 计算execution containers（roots的直接父目录）；
3. 计算更远祖先目录组件；
4. 按角色探测所需rights并记录`RightObservation`；
5. 交给纯函数`evaluate_runtime_deployment`决策；
6. `RuntimeDeploymentCheck`新增带默认值的`notes: tuple[str,...]`，
   `to_dict`包含notes；原有4-arg构造和调用兼容。

未改`ProductionPCMAuthorizer`接口、Worker、Feeder、ffplay、MLT、UI或
PCM播放链。

### 1.5 探针断言

`scripts/probe_g52_4_1_acl_semantics.py`新增
`semantic_expectations(report)`：验证Medium token、root无关创建/删除、
warm只创建/不能替换、strong Full可替换、target DELETE-only可删不可rename、
combo/dc rename成功等。脚本只有在`all_tests_executed`且断言全true时才
exit0，不是“流程跑完就算过”。pytest也验证已保存G5.2.4.1 raw evidence
满足这些断言。

## 2. 自动化测试

新增`tests/test_pcm_runtime_permissions.py`（28 passed）覆盖：

- baseline全DENIED通过；
- far-ancestor create-only permissions不阻断；
- root delete unknown/allow记录note但不作授权输入；
- root delete_child/write_dac/write_owner允许或unknown仍拒绝；
- closure文件/目录、execution container（部署根/bin）写入/删除拒绝；
- component delete、parent delete_child拒绝；
- delete + parent create、parent delete_child + parent create的
  `rename_or_replace`风险；
- write_dac/write_owner在所有层严格；
- unknown相关权限fail-closed；不相关create unknown本身不阻断；
- Windows collector实际返回新policy notes/execution containers/ancestors及
  volume-root delete note；
- G5.2.4.1 raw evidence满足语义断言。

回归：`tests/test_pcm_authorization.py` 42 passed。
（本地targeted pytest；没有CI通过声明。）

## 3. 真实Medium installed Host回归

### 3.1 构建与安装

source tree更新为54 files/870,663 bytes，
sha `6541a1fe51ffc6d716eeb966299dbbbf331ad09608bfead1756381744001652c`；
lock source git commit更新为`322d5cb...`。

clean构建（git_head=322d5cb、source_inputs_dirty=false）：

```text
files=5381 bytes=1,493,515,612
manifest_sha256=32d859639e6c322dfd2d328bcbb08d26ec253e1d3d7155c553fc9d3facffd85c
MediaStudio wheel sha=0229976a07599e0863a5eceb6135d92ad2254527ea3ed28fbc506640ec25fee4
builder checks=11 all true
```

per-user安装到：
`C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime`
，安装checks 6/6 true；干净manifest一致；Medium标签；runner RX；

首次运行仍由真实pcm-runner创建10个数据/profile/cache/temp目录，4/4 true，
install root写入被拒。

说明：第一次安装的`install_result.json`在准备work/out时被重建out目录
误删；原始安装stdout已确认6/6。随后用同一安装器/artifact再装到临时校验
根并保留真实结果JSON（6/6），再删除临时根。主测试链使用的原始安装根
从未重装；证据中已记录该note。

### 3.2 新readonly audit与严格生产授权

真实pcm-runner从installed Medium python启动（QApp前后whoami均为Medium）。
新生产`check_runtime_deployment_readonly_for_current_user`：

```text
ok=true checked_files=5381 checked_dirs=416 violations=[]
notes:
  permission policy: g52.4.2-windows-path-components-v1
  execution_containers=2 ancestor_components=7 rename_replace_risks=0
  volume_root_self_delete_not_an_authorization_input:c:\:unknown:error=32
```

授权后/Worker后再次audit仍ok=true、violations=[]。
手工closure子树审计仍全部write/delete/writeDAC denied。

`ProductionPCMAuthorizer.authorize` allowed=true；不再
`RUNTIME_DEPLOYMENT_NOT_READONLY`。完整播放自然完成：

```text
worker_pid=33532 ffplay_pid=27344 ffplay_returncode=0
terminal kind=completed cleanup_confirmed=true
permit_released=true active_epochs=0
worker_cleanup_verified=true lease_removed=true handle_closed=true
expected/delivered/consumed=192000/192000/192000
revoke lifecycle=CLOSED locks=0
```

Host child checks：23/23 true（headless ffplay仍使用dummy audio）。

### 3.3 installed WebEngine回归

同一installed root/Medium runner重新运行normal-sandbox smoke：

```text
all 11 checks true
QWebEnginePage loadFinished ok; JS answer=42; toHtml正确
renderer count=1; native modules=98; enumeration failures=0
no --no-sandbox / --disable-web-security / disable-sandbox env
resources and locales paths under installed Host root
```

owner最终验证：installed manifest仍`32d859...`，recaptured closure
`ff9f60c0f1f363663f2beafb04f098c94cd348c35b1214d8b9fff9f27393090e`
与Host结果一致，无pycache。

回归evidence checks 21/21 true。

## 4. 当前结论与边界

- G5.2.4 installed Host PCM的Medium runner阻断已由G5.2.4.2审计语义重构
  解决：strict production audit/authorizer/real playback均通过。
- 本轮未修改C:\ ACL，未修改Authorizer策略调用接口，未削弱closure/
  execution container的安全检查。
- 语义证据基于本轮真实Medium token、实际Windows目录操作和same-effective
  right/Medium replica；不是对所有Windows重解析点、SMB/DFS、其他FS或
  任意ACL继承的普遍证明。`WRITE_DAC`/`WRITE_OWNER`仍严格保留。
- drive-root delete观测仍为unknown error32并记录；它不是授权或拒绝的
  证明，而是明确不在路径替换授权输入中。
- 没有全量pytest/CI；没有G5.3运行中TOCTOU/UI工作。

下一步可以进入G5.3前置评审；本轮未启动G5.3。
