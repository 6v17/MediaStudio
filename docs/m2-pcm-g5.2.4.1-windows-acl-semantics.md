# M2 G5.2.4.1：Windows写权限与运行时路径完整性语义探针

Status: **independent Windows ACL semantics probe completed. No production
authorizer/readonly-check code and no C:\ ACL was changed. G5.2.4 remains
blocked until a policy decision and regression-tested implementation.**
Base: `ff8f6a670220a1e388e1fea0bfc2d0517c77d467`.

目标：先证明`C:\`的“可写”到底允许什么，以及真正保护runtime path需要
哪些权限。不是放宽检查，不是修改系统ACL。

证据：`docs/evidence/m2_g52_4_1_windows_acl_semantics.json`
探针：`scripts/probe_g52_4_1_acl_semantics.py`

## 1. 探针环境

- Medium pcm-runner：把base Python复制到ProgramData临时目录，token
  integrity实测`S-1-16-8192`（Medium），account为`liuv17\pcm-runner`。
- 真实`C:\`上只创建/删除probe自己的唯一临时文件/目录，未修改现有受保护
  路径。
- 真实现有祖先只用`CreateFileW`查询effective access，不做任何变动。
- 在ProgramData下创建临时same-effective-rights/Medium标签replica：
  - `warm_parent`：pcm-runner与`C:\`相同的effective rights类别
    （add_file/add_subdirectory/write EA/write attrs；无DELETE/DC；
    write_dac/owner拒绝）；
  - `warm_parent/protected_component`、`protected_empty`：runner仅RX，
    Medium标签；
  - `strong_parent`：runner Full this-folder-only（受控正例）；
  - `target_delete_parent/protected_child`：runner DELETE on child，
    父目录没有create；
  - `combo_parent`：runner仅create/W on parent + DELETE on child；
  - `dc_parent`：runner create/W + DELETE_CHILD on parent，child仅RX。

replica不是直接复制真实`C:\`的DACL；它复现相同effective-right类别/标签，
用于验证Windows操作语义。没有对真实`C:\Users`等路径尝试rename/delete。

## 2. 实测结果

### 2.1 C:\真实操作

Medium pcm-runner在`C:\`：

```text
创建唯一无关文件: 成功；直接删除: 成功
创建唯一无关目录: 成功；在目录内建/删子文件: 成功；删除目录: 成功
probe结束后C:\残留: false
```

有效权限（CreateFileW probes）：

```text
C:\:
  add_file=allowed
  add_subdirectory=allowed
  write_extended_attributes=allowed
  write_attributes=allowed
  delete_child=denied
  delete=unknown:error=32 (ERROR_SHARING_VIOLATION)
  write_dac=denied
  write_owner=denied
C:\Users: 所有这些变动权限均denied
C:\ProgramData: add_file/add_subdirectory/writeEA/writeattrs allowed
               (同样只是create/write属性类，不是delete_child)
```

之前的“祖先writable”主要来自这种**创建无关条目/写属性**的权限。

### 2.2 warm ancestor（只可创建，不可删除/替换受保护child）

`warm_parent` rights与`C:\`对应的非拒绝权限类别相同（create/write attrs）。
Medium pcm-runner实际：

```text
在warm_parent创建无关文件/目录: 成功
rename warm_parent\protected_component -> ...moved: PermissionError WinError5
rmdir warm_parent\protected_empty:               PermissionError WinError5
在protected_component同名位置创建目录:           FileExistsError WinError183
protected_component\marker.txt仍可读；原目录仍在；moved不存在
```

结论：能在远端祖先创建无关文件/目录，不等于能重命名/删除/替换其下
受保护的runtime path组件；同名覆盖也被现有受保护目录阻止。

### 2.3 真正危险的组合

受控正例/组合实测：

```text
strong_parent (parent Full = create + DELETE + DELETE_CHILD + write_dac...):
  rename protected_child: 成功
  replacement dir at old name: 成功
  remove replacement + restore original: 成功
  delete protected_empty: 成功

target_delete_parent (child DELETE allowed, parent仅RX/create不可):
  rmdir protected_empty: 成功   # DELETE on target已足够删除
  rename protected_child: PermissionError WinError5
  # rename还需要parent的create/rename-entry权限

combo_parent (parent仅create/W, no DC; child DELETE allowed):
  rename protected_child: 成功; restore: 成功
  # parent create + target DELETE ⇒ rename可行

dc_parent (parent create + DELETE_CHILD; child仅RX/DELETE denied):
  rename protected_child: 成功; restore: 成功
  # parent DELETE_CHILD + create ⇒ rename可行，不需要child DELETE
```

因此本探针支持的Windows操作语义（Medium token，普通NTFS目录）：

| 操作 | 关键权限 |
|---|---|
| 改runtime文件内容/在runtime目录内建文件 | 目标runtime文件/目录自身的写/创建权限 |
| 删除路径组件D | D自己的DELETE，或直接父目录的DELETE_CHILD |
| 重命名/以rename方式替换组件D | 上一条的删除/DC权限 **加上** 直接父目录的create-entry权限（FILE_ADD_FILE/FILE_ADD_SUBDIRECTORY）；仅target DELETE没有parent create时rename失败；仅parent create没有delete权限时也失败 |
| 在远端祖先生成无关文件/改其时间属性 | 该远祖的create/write attrs，不足以动受保护的后代组件 |

当前实际install path相关的关键阻断是`C:\`的create权限；
`C:\`没有`DELETE_CHILD`，且下一层`C:\Users`没有DELETE/DC等
危险权限。探针replica表明这种组合不能rename/delete/replace受保护组件。

## 3. 对生产readonly审计器的含义（尚未改代码）

现行`check_runtime_deployment_readonly_for_current_user()`把closure root
所有ancestors的任意写/创建属性都视为violation；本轮证据说明这一等号
过宽：

1. 必须继续检查closure树自身文件和目录没有可改/可删/可写DAC/owner权限；
2. 需要对**路径组件**检查真实删除/替换能力，而不是只要远祖能创建
   无关文件就拒绝：
   - 组件本身有DELETE；
   - 或直接父目录有DELETE_CHILD；
   - rename/replace还需看直接父目录的create-entry权限组合；
   - 只有远端祖先生成无关条目/写属性，不应单独等同于runtime path
     可被替换。
3. `C:\`的`delete`探测返回`ERROR_SHARING_VIOLATION 32`（unknown），
   不是“允许delete”的证据。当前fail-closed把它视作violation；需要
   单独设计drive-root `cannot_confirm`处理，不能把它当作已获grant，
   也不能未经验证就忽略。
4. `write_dac`/`write_owner`在本轮未做实际提权/ACL修改实验；它们能改
   path组件安全属性的风险不能因本探针而排除，建议保留为独立的高风险
   检查并在后续实验验证。

候选决策方向（本轮未实现、未宣称已验证）：

- 不把`C:\`/远祖仅有create/write attrs直接判为runtime可替换；
- 继续拒绝closure树/任何路径组件的DELETE、其直接父目录的DELETE_CHILD、
  以及可能导致替换的rename能力组合；
- drive-root的delete unknown需要显式、可测试的特殊规则（例如先证明
  drive root不可被重命名/删除，再用单独语义处理），而不是把它与普通
  文件共享冲突混在一起。

## 4. 尚未做与下一步

- 未修改生产`pcm_runtime_identity.py`、Authorizer或任何系统ACL。
- 未对真实`C:\Users`/`C:\`运行破坏性rename/delete实验；危险性测试都在
  ProgramData临时replica上完成。
- 没有把replicaDACL宣称为逐ACE复制真实`C:\`；只证明same effective
  rights category（并且Medium标签）下的Windows操作结果。
- `write_dac`/`write_owner`实际利用路径、ACL继承传播等未做攻击实验。
- 还没有实现新的审计规则，因此没有声称回归通过；一旦决定调整生产
  auditor，需要补：
  - Medium runner的C:\create-only + protected descendant回归；
  - DELETE on target（delete成功/rename条件）、DELETE_CHILD parent、
    parent create组合的正反例测试；
  - 原有closure文件/目录可写、直接父可写、runtime root可替换的拒绝测试；
  - G5.2.1/G5.2.2/G5.2.4 installed Host Medium场景回归（现有production
    代码本轮未改，G5.2.4仍被阻断）。
- 没有CI、没有G5.3/UI工作。

探针结束后ProgramData临时runner Python/replica、work目录、任务会清理。
