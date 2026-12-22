# Phase 1.8.3 资源稳定性专项验收

结论：**通过本轮资源稳定性尾部验收。** 同一Python进程连续6轮 production formal窗口显式Open→真实播放到自然结束→关闭；关闭后RSS在第2轮达391.14MB后逐轮下降至337.76MB，没有持续上涨；每轮Worker/Session/ffplay均无残留，CPU首轮后稳定、无持续异常，FPS/GUI心跳保持。**不改功能、不改预览架构。**

## 验收对象与方法

- 脚本：[verify_phase183_resource_stability.py](../scripts/verify_phase183_resource_stability.py)
- 证据：[phase183_resource_stability.json](evidence/phase183_resource_stability.json)
- 同一个Python宿主进程/PID；每轮生产`TimelineWindow`默认 formal+fast_zlib、production React bundle、真实QWebEngine/Qt WebChannel、真实QThread/MLT Worker。
- 每轮用 **blank Project创建正式窗口→显式`openProjectAt`打开bench_30s.project.json**（因此每轮还会关闭初始blank Worker），播放到自然结束/最后帧有React rAF回执→`window.close()`→`deleteLater`+事件循环释放→RSS采样。
- 项目：bench_30s.project.json，每轮900帧/30秒，640×360预览，warm PCM cache first round built约8.56s，后续warm音频等待约0.028–0.029s。
- RSS是宿主Python进程Working Set；CPU是宿主进程`time.process_time`/wall，不含独立QtWebEngine renderer/GPU/ffplay子进程。关闭后RSS在窗口关闭/deleteLater和1.2s settle+gc后采样。

## 每轮结果

| 轮 | 关闭前RSS MB | 关闭后settled RSS MB | 相对上轮变化 | CPU单核% | React显示fps | 心跳p95/max ms | Acks |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 591.91 | **386.38** | — | 199.2 | 29.987 | 20.752 / 37.214 | 900 |
| 2 | 595.56 | **391.14** | +4.76 | 172.3 | 29.985 | 20.692 / 25.001 | 900 |
| 3 | 602.82 | **374.68** | −16.46 | 176.3 | 29.988 | 20.702 / 26.760 | 900 |
| 4 | 573.78 | **369.83** | −4.85 | 162.3 | 29.952 | 20.763 / 21.955 | 899 |
| 5 | 580.01 | **349.05** | −20.78 | 175.6 | 29.985 | 20.698 / 26.364 | 900 |
| 6 | 573.08 | **337.76** | −11.29 | 169.2 | 29.979 | 20.714 / 25.781 | 900 |

### RSS趋势

- 关闭后序列：**386.38 → 391.14 → 374.68 → 369.83 → 349.05 → 337.76MB**。
- 第2轮后连续4轮下降；最后3轮均值352.21MB、范围32.07MB，非单调上涨。末轮比首轮低48.62MB、比关闭后峰值低53.38MB。
- 本轮判定为**趋于平台/向下回归，不是持续上涨**。进程启动baseline62.96MB不含已加载Qt/WebEngine等，对比只作为背景；关闭后仍高于原始空进程是native allocator/WebEngine等保留，不宣称所有native缓存立即归还。
- 首轮关闭前591.9MB→关闭后386.4MB释放约205.5MB；每轮都回收主要播放期增长。

### CPU / 播放质量

- CPU单核利用率：199.2,172.3,176.3,162.3,175.6,169.2%；首轮含首轮PCM准备/初始化偏高，后5轮均值171.14%、范围162.3–176.3%，**无逐轮持续上涨**。仍属于较高CPU成本，这是已知fastPNG/React/WebEngine宿主成本，不是资源泄漏。
- 每轮React rAF显示fps 29.952–29.988，均≥29；心跳p95 20.692–20.763ms，max21.955–37.214ms（首轮最高），未出现随轮次恶化。每轮900帧左右有显示回执、自然结束。

### Worker / Session / 进程清理

每轮都满足：

- **项目Worker**：`thread_finished=true`、`thread_running_after_wait=false`、`sessions_created=1`、`sessions_closed=1`、`live_sessions=0`、`max_live_sessions=1`、`same_thread_as_create=true`、`close_errors=0`、`thread_violations=0`。
- **打开前blank Worker**（每轮Open时替换）：`thread_finished=true`、`sessions_created=0`、`sessions_closed=0`、`live_sessions=0`、`same_thread_as_create=true`。
- **ffplay**：每轮确实有独立PID；自然结束最后回执后约350ms及窗口关闭后均确认进程已退出，无残留。所有轮`cleanup.current_project_worker_session_clean`, `blank_worker_closed_clean`, `ffplay_exited`均true。

## 判定与限制

- 资源稳定性判定：**6/6轮生命周期清理通过；关闭后RSS无持续上涨且后4轮下降；CPU/FPS/心跳未随轮次恶化。可以结束1.8.3的资源尾部。**
- 这是同进程、同production正式窗口类/配置的6轮×30秒连续验收；不是同一个已关闭QWidget对象复用（关闭的Qt窗口对象必须销毁），也不是多轮5分钟或数小时soak。
- 使用warm PCM/30秒项目，不能替代冷首播83秒问题或长时间native drift结论；30秒足以检验每轮完整Worker/Session/ffplay生命周期及主要RSS平台。
- 只新增验证脚本/证据/文档和版本，不改正式功能、架构、Project JSON、音频策略或MLT引擎；前一轮production 5分钟性能/正确性证据继续有效。

测试状态：本专项没有修改产品代码；此前最终 **Python146 passed in 70.57s / Vitest25**继续有效，真实多轮窗口验收数据见上。
