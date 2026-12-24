# Monitor Worker 原生崩溃定位与修复：Consumer 析构前显式 `stop()`

状态：**原生崩溃已定位到 MLT avformat Consumer 的 SWIG 析构边界并修复。**
修复后实际 Monitor Worker 独立运行 500 次（identity 300、transformed 200）
全部 `done`、无崩溃；全基线146 passed。G6.4d.4 仍未开始。
日期：2026-12-24

实现提交：**`b83ce461623bcef6d4eb4bd5e15e0b5647b81ced`**
（`fix(monitor): stop MLT consumer before SWIG destruction after successful export`）

证据：

- [m2_monitor_worker_reliability_evidence.json](evidence/m2_monitor_worker_reliability_evidence.json)
- [m2_monitor_worker_crash_before_fix.json](evidence/m2_monitor_worker_crash_before_fix.json)
- [完整 identity 输入快照](evidence/m2_monitor_identity_snapshot.json)
- [完整 transformed 输入快照](evidence/m2_monitor_transformed_snapshot.json)
- [修复后基线 evidence](evidence/m2_monitor_worker_fix_baseline_acceptance.json)

## 1. 固定最小复现与崩溃点

使用无 transform 的 identity 紧凑项目（60帧、320x180、30fps，V1/V2/V3
视频轨 + A1/A2 音频轨），通过独立子进程运行：

```text
python -X faulthandler -m mediastudio.monitor_worker
  --snapshot <m2_monitor_identity_snapshot.json>
  --base-dir samples/phase12
  --sequence-id seq_phase12_demo
  --output <out.wav> --status <status.json>
```

固定快照循环到第 **32** 次时：

- 子进程 returncode **3221226356 = 0xC0000374**（heap corruption）；
- `status.json` 仍为 `{"stage": "rendering"}`；
- `faulthandler` 栈：

```text
Windows fatal exception: code 0xc0000374
  File ".../src/mediastudio/engines/mlt/compiler.py", line 282 in export_audio_wav
  File ".../src/mediastudio/monitor_worker.py", line 38 in main
```

崩溃时的 line 282 是 `export_audio_wav` `finally` 中的：

```python
consumer = None
```

不是 `consumer.run()`。并且：

- 该次 `out.wav` 已完整写入（384,078 bytes）；
- WAV 参数为 2ch/16-bit/48000Hz/96000 samples；
- PCM SHA-256 =
  `f087b11a3af6d974b17cefec0d584b135a26391261be284a75874fa98bcbc4b2`
  （与成功 identity/transformed 输出一致）。

因此已终止于 **SWIG Consumer wrapper 的原生析构**（`delete_Consumer` /
consumer teardown），不是音频内容错误，也不是 render call 正在返回错误。

先前还记录过 `0xC0000005` access violation；服务进程级异常本身不是可由
结果断言/重试吸收的错误。

## 2. 对照与缩小范围

`current` 零延迟 probe（与 monitor_worker 时序一致，consumer=None 前不打印）
60次中在第50次出现同一个 `0xC0000374`；调用栈指向同样 `consumer=None`。

候选 teardown 对照（独立子进程、identity 固定快照，除非注明）：

| variant | runs | crashes |
|---|---:|---:|
| current（consumer=None 前无额外等待） | 60 | 1 (`0xC0000374`) |
| **显式 `consumer.stop()` 后再 None** | **360**（identity 260 + transformed 100） | **0** |
| `consumer.thisown=False`（跳过 SWIG delete） | 60 | 0 |
| 在析构前 `time.sleep(5ms)` | 60 | 0 |

解释：

- `thisown=False` 能避免析构但是泄漏 native handle，不是可接受的生产修复；
- sleep5ms 只是额外的时序掩码，不能作为确定性同步；
- 公开 API `consumer.stop()` 的文档语义是 “Stop the rendering thread and wait
  for it to finish”，在 `consumer=None` 之前调用它是正确的原生生命周期同步。
- 不能把“transform 不是必要条件”说成“transform 与 baseline 概率相同”。
  这里的证据只说明：identity 自己也能触发，所以不是 transform 回归；
  修复需同时覆盖 identity 与 transformed。

## 3. 修复

`MltProjectSession.export_audio_wav` 与同一模式的 `export` 的 `finally` 改为：

```python
if consumer is not None:
    try:
        consumer.stop()
    except Exception:
        pass
consumer = None
```

即在 SWIG wrapper 删除 native consumer 前显式等待 consumer teardown。
这适用于成功导出、run 返回错误、以及异常路径。

只修原生 Consumer 生命周期；**没有**通过 retry、吞退出码、`os._exit`、
忽略异常或降低测试断言处理问题。输出格式/内容路径没有更改。

## 4. 确定性回归测试

新增 `tests/test_mlt_consumer_lifecycle.py`（3项，已纳入基线）使用 fake Consumer
记录引用顺序，锁定：

- WAV export：`speed/seek/connect/run/stop/del`；
- MP4 export：同样在 SWIG `del` 前 `stop`；
- `run()` 返回非0的错误路径：仍 `stop` 后再 `del`。

这是对生命周期约定的确定性回归保护；压力测试负责验证原生崩溃是否消失。

## 5. 修复后验证

clean 提交 `b83ce46`：

```text
聚焦测试：18 passed in 8.39s
  (compiler + validator + worker acceptance + consumer lifecycle)
```

实际 `monitor_worker` 独立子进程（带 faulthandler，全部 `stage=done`）：

| batch | identity | transformed | crashed |
|---|---:|---:|---:|
| 1 | 150 | 100 | 0 |
| 2 | 150 | 100 | 0 |
| **合计** | **300** | **200** | **0** |

`scripts/verify_g6_0_baseline.py` clean 运行：

```text
all_checks_ok = true
frontend_build = true
frontend_build_dist_matches_tracked = true
frontend_vitest = true        (35 passed)
python_baseline_pytest = true (146 passed in 50.62s)
git_status_after = []
```

说明：修复前同一 issue 的失败率并非精确估计；修复后 500 次零崩溃是强证据，
但不是数学上证明崩溃概率为零。仍保留独立 identity/transformed 快照、
复现命令、退出码、faulthandler、阶段和输出 hash 供复核。

## 6. 范围与剩余

- 本次修复在 `compiler.py` 的 Consumer 生命周期；`monitor_worker.py` 未改，
  G6.4d.4 UI 未开始；没有新的 Compiler 图/transform semantic 变化。
- MP4 `export()` 也加了同样的 consumer lifecycle guard（共用相同 SWIG
  `Consumer` 析构模式）。修复前对 MP4 直接导出 probe 30次没有观察到崩溃，
  所以这里不宣称已有 MP4 崩溃事故，只把它作为共用的生命周期加固。
- 没有全仓 suite/CI 通过声明；这些均为本地可重复 evidence。
- 建议：以该修复和 500-run 证据结束 Monitor reliability 任务，随后恢复
  G6.4d.4 的数值变换 UI。
