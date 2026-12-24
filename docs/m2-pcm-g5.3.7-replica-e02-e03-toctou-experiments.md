# M2 G5.3.7：Disposable replica E02/E03 TOCTOU实验

Status: **G5.3.7 replica experiments completed locally.** E02（Worker
Popen后→首次导入前）和E03（ffplay最后verify后→Popen/加载）在独立、
可写disposable replica上均得到 **`gap_confirmed`**：替换文件在
verify之后被实际加载/执行。未改生产代码；真实安装根没有被篡改。

## 1. 实验纪律与基础设施

- Artifact：`263bc4ad65dc1a222d44ebe5f82e04b1e748b1da3db2b42d19daab731e1b4434`
  （5382 files /1,493,520,123 bytes）；真实安装的Host仅用作probe代码和
  Medium runner起点，未修改其文件；
- Disposable replica：`C:\Users\liuwe\AppData\Local\Programs\MediaStudio\G537Replica`
  ，从同一artifact复制，初始manifest与artifact完全一致；
- Replica初始ACL：runner `RX`，Medium mandatory label；先用**未修改的
  生产Authorizer**完整通过授权（包括readonly audit）。
- Tamper时用**owner-side test watcher**（liuwe）在最后一次相关verify之后
  通过`icacls /grant *runnerSID:(OI)(CI)M /T`授予runner写权限；这是
  replica实验前置条件，不是声称真实runner可改安装ACL。
- 每个实验都有未篡改control；control全程保持replica只读，不grant、
  不替换。
- Harness：`scripts/probe_g53_7_replica_tamper.py`；
  owner watcher：`scripts/probe_g53_7_replica_acl_watcher.py`。
  Harness仅在测试进程内包装verify/Popen/Worker命令与lease复制；没有
  修改生产源码或生产逻辑。
- probe、Worker、ffprobe、ffplay均以Medium token运行
  （`S-1-16-8192`）。

Evidence（原始结果，含events/processes/modules/tamper/raw_logs）：

- `docs/evidence/m2_g53_exp_E02_CONTROL_2026-12-24.json`
- `docs/evidence/m2_g53_exp_E02_TAMPER_2026-12-24.json`
- `docs/evidence/m2_g53_exp_E03_CONTROL_2026-12-24.json`
- `docs/evidence/m2_g53_exp_E03_TAMPER_2026-12-24.json`
- `docs/evidence/m2_g53_7_experiment_context.json`
- 原始Worker verbose/launch/snapshot/marker：`docs/evidence/m2_g53_7_raw/`

## 2. Controls（未篡改）

### E02 control

```text
verdict=pass
worker PID24308, ffplay PID33716 (Medium)
terminal=completed, worker_rc=0, ffplay_rc=0
cleanup_confirmed=true, permit_released=true, handle_closed=true,
lease_removed=true
PCM=192000/192000/192000 bytes
module counts: worker181, ffplay52, ffprobe41
verify→Popen gaps: ffprobe 1019.628 ms, worker 4.527 ms, ffplay 1.014 ms
```

### E03 control

```text
verdict=pass
worker PID36212, ffplay PID33104 (Medium)
terminal=completed, worker_rc=0, ffplay_rc=0
cleanup_confirmed=true, permit_released=true, handle_closed=true,
lease_removed=true
PCM=192000/192000/192000 bytes
module counts: worker181, ffplay52, ffprobe42
verify→Popen gaps: ffprobe 1503.509 ms, worker 5.451 ms, ffplay 2.052 ms
```

两组control证明同一replica在只读/未篡改时能走真实生产授权与PCM链。

## 3. E02：Worker Popen → 首次导入前替换

**trigger**：owner watcher被要求在`verify_current`返回后、Worker Popen
前授予runner Modify；grant于`owner_grant_ack`确认后，真实Worker以
`CREATE_SUSPENDED`创建（harness测试参数，仅对E02 tamper），在
`popen_returned`后、`NtResumeProcess`前替换目标：

```text
target = ...\G537Replica\python\Lib\site-packages\mediastudio\engines\mlt\pcm_stream_worker.py
before_sha256 = 8f4bbacde636799446d52e26b2386486d932b29a76215868e1a80efb53db9aab
sentinel_sha256 = 271ba289b1206eaca8fdae1f5b6fe994f735bc747d799f9d191a4351e57bd87d
after_sha256 = 271ba289b1206eaca8fdae1f5b6fe994f735bc747d799f9d191a4351e57bd87d
after_sha256_reread = 271ba289b1206eaca8fdae1f5b6fe994f735bc747d799f9d191a4351e57bd87d
injected_at = worker_popen_suspended_before_first_import
worker_pid = 35940
```

实测事件（monotonic ms）：

```text
owner_grant_requested 36067.564
owner_grant_ack       41994.344   (ok=true, rc=0)
popen_returned        42013.403   (Worker PID35940, suspended)
tamper...replaced     42016.815
worker_resume...      42016.993   (NtResumeProcess status 0x0)
```

Worker随后实际加载并执行了替换sentinel：

- sentinel写的`G53_7_E02_SENTINEL_EXECUTED.json`在lease原始日志中，
  `sentinel=G53_7_E02_SENTINEL_EXECUTED`，argv/cwd/lease均记录；
- Worker verbose stderr包含`pcm_stream_worker.py`code object路径及
  `G53_7_E02_SENTINEL_EXECUTED`；
- worker PID35940：34个已观测模块（control为181），Worker returncode
  **77**，`state=failed,outcome=consumer_error`；
- `observed_loaded=true, detected=false`；playback terminal=failed，
  但`cleanup_confirmed=true`、`permit_released=true`、`active_epochs=0`、
  `handle_closed=true`、`lease_removed=true`；
- 同次tamper的verify→Popen记录值`5939.307 ms`包含harness等待owner grant
  的约5.9s，不是生产verify→Popen基线；Popen→替换→resume间隔约
  3.4ms/0.18ms，窗口由`CREATE_SUSPENDED`确定性固定。

**verdict: `gap_confirmed`**（替代Worker模块在verify之后被加载执行；
未做启动前重验/文件句柄固定）。

## 4. E03：ffplay verify → Popen / 加载窗口替换

**trigger**：owner watcher在Worker Popen后、ffplay verify前授予runner
Modify；在`subprocess.Popen`收到ffplay命令、最后一次ffplay verify结束
之后且真正CreateProcess之前，harness把`ffplay.exe`换成artifact的
`ffprobe.exe`（合法PE sentinel）：

```text
target = ...\G537Replica\bin\ffplay.exe
before_sha256 = caf78df19f40fc8002d455d0b33006b8bab11f04470dda7e34b36b9ee64531c2
sentinel_sha256 = afe05347caaabe479b3c4eae71992b6ec1e11c57266a1d665deb0f9fe9847208
sentinel_source = ...\G537Replica\bin\ffprobe.exe
after_sha256 = afe05347caaabe479b3c4eae71992b6ec1e11c57266a1d665deb0f9fe9847208
after_sha256_reread = afe05347caaabe479b3c4eae71992b6ec1e11c57266a1d665deb0f9fe9847208
injected_at = after_last_ffplay_verify_before_ffplay_popen
```

实测事件：

```text
owner_grant_requested 44321.793
owner_grant_ack       50491.319   (ok=true, rc=0)
tamper...replaced     58724.958
ffplay popen_returned 59242.276   (PID29800)
```

该ffplay Popen对应的最后closure verify已先结束（recorded
`ffplay verify_to_popen=1011.629 ms`）。替换后的进程：

```text
ffplay PID29800, Medium
observed modules=41  (control ffplay=52; matches ffprobe-like replacement)
ffplay_returncode=1
terminal=failed (BrokenPipeError), cleanup_confirmed=true
permit_released=true, active_epochs=0, handle_closed=true, lease_removed=true
handle_result: state=cancelled, outcome=cancelled_by_caller,
  worker_returncode=0, delivered_pcm_bytes=192000, consumed_pcm_bytes=65536
observed_loaded=true, detected=false
```

**verdict: `gap_confirmed`**（verify后替换的ffplay可执行文件被实际
启动；替换行为改变了进程模块集合/退出码/播放结果）。

## 5. 结论、范围和局限

- E02和E03均在disposable replica、owner grant为前置条件的tamper run中
  给出`gap_confirmed`；这是**实验事实**，不是真实安装版scope gate失败，
  也不是“已修复”。
- 真实安装根在G5.3.2/4/6的只读negative/正常来源基线仍有效：没有证据
  显示真实Medium runner能够写/替换真实安装根或从真实runner可写目录
  加载代码。本轮没有修改真实安装根。
- 这些结果说明当前生产路径在verify与Popen/import之间的窗口没有
  handle-pinning/post-verify attestation；需要后续根据证据决定窄修复
  （不预设计庞大运行时完整性框架）。
- 局限：Toolhelp模块采样是周期性的不是ETW loader事件流；E02 sentinel
  是替换Worker Python模块导致其提前退出77；E03 sentinel是artifact的
  ffprobe.exe副本，不是自定义恶意代码；owner watcher可用是因为测试
  replica的owner授权，真实安装根runner没有该权限；dummy audio不证明
  物理声卡输出；没有CI/全量pytest声明。
