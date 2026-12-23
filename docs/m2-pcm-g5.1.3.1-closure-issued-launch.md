# M2 G5.1.3.1：PCMWorkerLaunch来源收紧为closure签发

Status: **G5.1.3.1 closure-issued launch fix implemented; affected targeted tests passed
locally; no G5.2/ACL/installer/UI work claimed**.
Base: `cc6c96efe6d3b35b70b5a6075167ae364160295b`.

## 1. 已修复的缺口

G5.1.3引入的`PCMWorkerLaunch`是公开dataclass，`__post_init__`只检查canonical
布局和文件存在；`start_pcm_stream`只做`isinstance(launch, PCMWorkerLaunch)`。
调用者可以绕过`PCMWorkerLaunch.from_runtime_closure()`直接构造一个路径正确
但未由`RuntimeClosure`签发/校验的launch。

这对正常`ProductionPCMPlayback`路径没有触发（它调用了factory），但旧直接
PCM入口等显式传launch的调用点没有类型约束之外的来源保证，不符合
“launch必须closure-bound”的正式契约。

## 2. 修正实现

### 2.1 不存在公开的直接构造

`PCMWorkerLaunch`改为`dataclass(frozen=True, init=False)`：

- 公开的`PCMWorkerLaunch(...)`构造永远抛`TypeError`，明确提示只能通过
  `PCMWorkerLaunch.from_runtime_closure(closure)`签发；
- 只有factory内部通过`object.__new__`创建实例并设置模块私有issuer对象
  `_LAUNCH_ISSUER`和`_source_closure`；
- `worker_command/worker_environment/ffplay_environment/verify_current`及
  两个closure identity property、以及`worker_cwd`属性都先`_assert_issued()`；
- `object.__new__`出来但没有issuer/closure字段的伪对象统一被拒绝为
  `PCMWorkerLaunchError(code="launch_not_issued")`，不再漏成AttributeError；
- 这是Python in-process构造门禁，不是对恶意同进程任意Python代码的
  密码学不可伪造保证（同进程恶意代码本就可monkeypatch Authorizer）。
  它关闭的是正常公开API/旧入口误传非closure launch的缺口。

### 2.2 Factory必须真正验证closure

`PCMWorkerLaunch.from_runtime_closure(closure)`现在：

1. 先做原来的结构/绑定校验：
   - Python必须部署根`python/python.exe`；
   - runtime/ffprobe/ffplay必须是同一部署根canonical路径；
   - ffplay必须是closure file root；
   - closure roots必须全部位于部署根；
   - 必须有完整python tree/runtime tree/ffplay file root/ffprobe file root；
   - packaged mediastudio目录存在；
2. 然后调用`closure.verify()`重算完整manifest digest；失败转换为
   `PCMWorkerLaunchError(code=原RuntimeClosureError.code)`；
3. 成功才签发launch，保存原始`_source_closure`；
   `closure_manifest_sha256`暴露绑定的digest。

因此篡改closure的`manifest_sha256`（或用`replace`改roots/字段）都在
factory被拒绝；旧/部分closure的结构失败码仍保留，不会被前面的verify
改写成泛化的identity_changed。

### 2.3 launch创建后runtime变化：start前拒绝

- `PCMWorkerLaunch.verify_current()`重新调用其`_source_closure.verify()`；
  文件变化抛`PCMWorkerLaunchError(code="runtime_identity_changed")`；
- `pcm_stream.start_pcm_stream()`在验证`isinstance(launch, PCMWorkerLaunch)`
  之后、**创建lease或调用Popen之前**调用`launch.verify_current()`；
- 所以拿旧launch时runtime文件（包括未加载文件）被改动、删除或新增，
  启动在产生任何lease/Popen之前失败；没有静默回退；
- `verify_current()`只负责“启动这一刻”的身份；Worker/ffplay运行期间
  文件被改动/替换的TOCTOU仍是G5.3问题，不是本轮已解决。

验证责任层次：

| 层 | 责任 |
|---|---|
| `capture_standalone_runtime_closure` | 从实际部署根计算完整closure digest/绑定字段 |
| `PCMWorkerLaunch.from_runtime_closure` | 验证closure结构与绑定，重新`closure.verify()`，仅factory签发launch |
| `ProductionPCMAuthorizer` | 原有的授权前/epoch environment+closure identity核验，未改两阶段协调器 |
| `start_pcm_stream` | 启动前重验`launch.verify_current()`；失败不建lease、不Popen |
| G5.3 | 启动后/执行中TOCTOU、文件只在当前用户只读ACL（G5.2先做） |

## 3. 新增/更新测试

`tests/test_pcm_g51_3_worker_launch.py`从7项扩展到10项，新增：

1. `test_public_constructor_and_forged_launch_object_are_rejected`
   - 直接`PCMWorkerLaunch(...)`抛TypeError；
   - `object.__new__(PCMWorkerLaunch)`伪对象调用worker_command/env/
     verify_current均被拒为`launch_not_issued`；
2. `test_tampered_closure_manifest_is_rejected_at_factory_issuance`
   - 篡改closure.manifest_sha256后factory抛
     `PCMWorkerLaunchError(code="runtime_identity_changed")`；
3. `test_runtime_change_after_launch_issuance_is_rejected_before_lease_or_popen`
   - 构造tiny standalone布局并真实`capture_standalone_runtime_closure`；
   - 由closure签发launch后修改部署根runtime sentinel文件；
   - `launch.verify_current()`抛`runtime_identity_changed`；
   - 用该stale launch调用`AudioExportSession.start_pcm_stream`同样抛
     `runtime_identity_changed`；
   - monkeypatch记录`tempfile.mkdtemp`与`Popen`，断言两者调用列表为空。

后补一致性修补（G5.1.3.1边界）：`worker_cwd`原先漏调`_assert_issued()`；
现已补上，并在`test_public_constructor_and_forged_launch_object_are_rejected`
中增加伪造对象访问`worker_cwd`也被拒为`launch_not_issued`的断言。

原有结构拒绝/无launch默认/ffplay无PATH/真实Worker Popen契约/真实S1字节保真
等测试保留。`tests/standalone_runtime_support.get_standalone_launch()`也不再
直接构造launch，而是从缓存的standalone closure经factory签发。

## 4. 本地回归

最终完整affected targeted set（在G5.1.3的同一命令基础上包含新的10项
contract测试）：

```text
166 passed in 531.23s
```

该集合包含真实S1/S2 Worker、真实ffplay、Stage F Adapter、G4真实Host
pipeline/operations、ProductionPCMPlayback、Authorizer/协调器/Bridge、
legacy TimelineHost生命周期等。

注意：此轮比G5.1.3的163项/228.04s更慢，因为factory签发时和start前现在
都会完整rehash closure，真实/fake Worker启动测试很多。没有为降低测试
时间而放松身份重验；后续G5.3/性能阶段再评估可证明的缓存/增量策略。
没有全量pytest或GitHub Actions运行。

## 5. 本轮未做边界

- 未改Worker协议、PCMStreamHandle状态机、Authorizer协调器；
- 未进入G5.2跨账户只读ACL；测试artifact仍在ignored `.cache`可写，
  测试permission-check monkeypatch仍在；
- 未完成正式安装器/应用启动组合根捕获并选择standalone runtime；
- 未接新UI开关、未把PCM设为默认、未更改Legacy WAV默认；
- 未验证启动之后运行中TOCTOU/跨账户/全量/声卡；不宣称G5.1最终验收或CI。

本提交只收紧launch来源契约。下一步按序进入G5.2，不在本轮扩大范围。
