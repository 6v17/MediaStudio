# M2 G5.3.8：E05路径身份实验（junction/reparse/ancestor/file ID/volume）

Status: **G5.3.8 E05 completed locally.** 真实安装根路径为local fixed
NTFS、root/ancestors无reparse/UNC，真实runner ACL negative通过；但在
disposable writable replica中，root junction、tree-root junction、
ancestor junction都被capture/verify/from_runtime_closure接受，同内容
rename/swap和hardlink也未被内容哈希verify区分。E05 overall verdict为
`gap_confirmed`（replica路径身份实验事实），没有修改生产代码。

## 1. 真实安装根的路径身份与ACL negative

Artifact manifest：`263bc4ad65dc1a222d44ebe5f82e04b1e748b1da3db2b42d19daab731e1b4434`
（5382 files /1,493,520,123 bytes）。真实安装根为
`C:\Users\liuwe\AppData\Local\Programs\MediaStudio\HostRuntime`，
Medium pcm-runner运行probe。

runner通过Win32 handle读取真实安装根和可访问祖先的：

- `GetFinalPathNameByHandleW`最终规范路径与`Path.resolve()`比较；
- `BY_HANDLE_FILE_INFORMATION`：file attributes、volume serial、
  file index、nlink；
- `FILE_ID_INFO`：128-bit file ID + volume serial；
- `FILE_ATTRIBUTE_TAG_INFO`：reparse attributes/tag；
- `GetDriveTypeW`/`GetVolumeInformationW`：drive type/文件系统/NTFS。

runner可检查的组件：HostRuntime、`C:\Users`、`C:\`：均非reparse，
`final_path == resolved path`，local fixed NTFS，volume serial
`0xf04e9fa54e9f6360`。

runner对`...\AppData\Local\Programs\MediaStudio`、`...\Programs`、
`...\Local`、`...\AppData`、`C:\Users\liuwe`这5个父目录的
`CreateFileW(FILE_READ_ATTRIBUTES)`返回5（Access denied）；因此这些
组件由**owner侧只读补充检查**（单独的owner metadata evidence）：
8/8组件全部 opened、无reparse、无UNC、local fixed NTFS、无file-ID异常。

真实runner ACL negative（无修改）：

```text
write probes: HostRuntime, HostRuntime\bin, HostRuntime\python,
              HostRuntime\runtime, python\python.exe, bin\ffprobe.exe
              allowed = false for all 6
create attempt in install root = 1, create_success = 0
```

真实安装根capture：accepted，closure manifest
`4447b458ea5e96c29c6f2cfd0b0e70f19a525c16f53786364b888c122d267eb5`。
**真实安装路径判定：`pass`**（本地固定NTFS、无reparse/UNC；ACL negative）。

## 2. Replica上的junction/reparse实验

Disposable replica由同一artifact复制，初始manifest与artifact一致；
Medium label；实验结束后baseline manifest恢复一致
（`replica_restored_to_baseline=true`、worker文件sha恢复）。
所有junction均通过`mklink /J`创建，probe通过
`FILE_FLAG_OPEN_REPARSE_POINT`和`lstat`确认：

```text
reparse_point = true
link_handle_attributes = 0x410   (DIRECTORY|REPARSE_POINT)
reparse_tag = 0xA0000003         (IO_REPARSE_TAG_MOUNT_POINT)
Path.resolve() follows to target path
```

### 2.1 Root junction

`links\root_junction`为junction指向`replica_full`。真实probe以Medium
runner调用`capture_standalone_runtime_closure(root_junction)`：

- accepted；closure roots被静默canonicalize为
  `...\G538Sandbox\replica_full\...`，而不是传入的junction路径；
- 同内容manifest `1010a01145eaacaed4f7edcfbe0b5891ff68d2030f672608d03fca84bd02a49c`
  与baseline相同；`PCMWorkerLaunch.from_runtime_closure` accepted；
- 修改target一个Worker Python文件后，通过同一个root junction再次
  capture仍accepted，manifest变为
  `75dd9d277392da38d84ea32c050d70a4d7237cca928346b8c821056cc848539e`；
  没有eligibility拒绝。

**verdict: `gap_confirmed`**（root reparse未被拒绝，capture/launch contract
静默解析到target）。

### 2.2 Tree-root junction（runtime）

将`replica\runtime`重命名为`runtime_real`，建立
`replica\runtime` → `runtime_real`的junction：

- `capture_standalone_runtime_closure(replica)` accepted；
- 同内容manifest仍为`1010a011...`；
- `from_runtime_closure` accepted，且其`runtime_root`解析为
  `replica_full\runtime_real`（绕过junction显示为真实目录名）；
- 修改runtime_real内一个文件后再次capture仍accepted，manifest变为
  `cf3fc9a772a28ef81c7f893b08c8bca898388bd7b8ba29efbbd12cfb4539ba95`。

**verdict: `gap_confirmed`**（树根自身reparse没有在`_manifest`的
file/dir逐项lstat检查中被检查）。

### 2.3 Ancestor junction

`links\ancestor_link`为junction指向sandbox；通过
`links\ancestor_link\replica_full`调用capture：

- accepted；
- closure roots静默变为`...\G538Sandbox\replica_full\...`；
- `from_runtime_closure` accepted。

**verdict: `gap_confirmed`**（祖先junction未拒绝）。

### 2.4 Directory rename + same-content swap

以pristine replica capture得到closure（manifest`1010a011...`）后：

1. rename `replica_full` → `replica_moved`；
2. 在旧路径`replica_full`建立junction指向同内容artifact `stage`；
3. `RuntimeClosure.verify()` **accepted**；
4. `PCMWorkerLaunch.from_runtime_closure()` **accepted**，其
   `deployment_root`解析为`.cache\g53_8_work\stage`。

随后修改`replica_moved`中一个Worker文件，把旧路径junction指向它：
`RuntimeClosure.verify()`拒绝，code=`runtime_identity_changed`。

**结论**：verify按内容哈希拒绝“不同内容”的swap（检测有效），但对
“同内容、不同路径/对象/File ID”的ancestor/root swap不能区分
（same-content swap= **`gap_confirmed`**；different-content= **`pass`**）。
manifest没有持久化file ID/volume/root reparse身份。

### 2.5 Hardlink替换/file ID/nlink

对目标closure文件创建**同内容不同File ID**的hardlink sentinel，然后
删除目标文件并把sentinel hardlink到目标路径：

```text
file_id_info_128: 0bf01d00000007000000000000000000
               -> 3cf31600000023000000000000000000
nlink: 1 -> 2
同内容: RuntimeClosure.verify() accepted
通过alias修改内容: RuntimeClosure.verify() rejected
                  code=runtime_identity_changed
```

**结论**：文件路径/内容相同但File ID改变时，verify仍通过；一旦alias
修改内容，下一次verify会检测到hash变化。当前manifest只有
root/path/size/sha256，没有file ID/volume/nlink持久化字段。
same-content hardlink= **`gap_confirmed`**；alias changed-content=
**`pass`**（verify检测）。

## 3. 支持/拒绝范围建议（仅结论，未在本轮实现修复）

当前证据只支持对**local fixed NTFS、root及所有祖先无reparse/UNC**的
真实安装路径给出scope-limited结论。E05发现当前eligibility并未显式
拒绝root/ancestor/tree-root junction；若未来部署路径出现这些类型，
必须拒绝或明确单独验证。具体建议：

- **应拒绝**：UNC/非local fixed filesystem、root自身reparse、任何
  祖先reparse、closure tree root自身reparse（以及junction/symlink）。
  这些不能由当前capture/verify的逐项内容检查替代。
- **需明确决策后支持或拒绝**：hardlink/nlink>1。当前同内容hardlink
  被接受但File ID/nlink不固定；若要求“同一个文件对象”保证，需要
  持久化检查file ID/volume/nlink或拒绝nlink>1；若只做内容hash绑定，
  应明确文档边界。
- **可支持**：正常本地NTFS、无reparse/UNC的root/ancestors（真实
  安装根实测pass）；不同内容在verify时会被`runtime_identity_changed`
  拒绝，但verify与load之间的内容替换窗口已在E02/E03复现。
- UNC/其他文件系统没有在E05实际联网验证（E10范围内）；不要从本实验
  推断支持它们。

## 4. 证据与局限

- `docs/evidence/m2_g53_exp_E05_2026-12-24.json`
- `docs/evidence/m2_g53_exp_E05_owner_ancestor_metadata.json`
- `docs/evidence/m2_g53_8_experiment_context.json`

本轮没有重跑实际Worker/ffplay加载；验证的是capture/verify/
from_runtime_closure对路径身份的接受/拒绝以及实际Win32 File ID/
volume/reparse元数据。E02/E03已证明verify后内容替换可被加载。
真实runner因ACL不能打开5个父目录属性，已由owner侧只读元数据补全；
没有进行UNC/其他FS/跨卷junction实验；没有CI或全量pytest；没有
生产修复或TOCTOU修复。
