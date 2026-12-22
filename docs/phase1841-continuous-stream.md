# Phase 1.8.4-1 — MLT 单Session连续 PCM 流式导出可行性

## 结论

**可行，作为下一阶段首选路线推荐：每个播放/Seek epoch 新建一个 MLT Session，只调用一次连续导出；将 raw s16le PCM 通过 Windows stdout pipe 持续交给独立读取端。不要走持久 Session 重复 range export。**

本轮只做研究脚本/真实测量，未修改正式TimelineWindow、Host、Chunk Cache、Feeder、旧整段WAV路径或产品实现。以下结论仅覆盖实测环境/场景。

脚本：[experiment_1841_mlt_stream.py](../scripts/experiment_1841_mlt_stream.py)
原始数据：[phase1841_mlt_stream.json](evidence/phase1841_mlt_stream.json)

## 1. MLT Consumer / Windows 环境事实

- 使用项目既有已安装 `mlt7` SWIG bindings、`MltProjectCompiler(preview_width=240)`、真实MLT `avformat` Consumer；未改编译器/混音图。
- 单独设置 `target=pipe:1`、`format=s16le`（或`wav`）会误选MPEG audio muxer并报`Unsupported audio codec`/`Could not write header`，没有PCM输出并可能在释放时崩溃。
- **必须同时设置`f=<muxer>`与`format=<muxer>`**，另设`acodec=pcm_s16le, ar=48000, ac=2, vn=1, real_time=-1`。此组合真实工作。
- 可用的输出：**raw s16le stdout**。`format=s16le` 时stdout只有连续PCM payload；实测字节数严格等于 canonical PCM。
- WAV stdout也能工作：共1536078 bytes = **78-byte header + 1536000 exact PCM bytes**。header含`RIFF size=0xFFFFFFFF`、`data size=0xFFFFFFFF`及LIST/ISFT chunk；因为pipe不可seek，不能当作最终cache/标准WAV尺寸。**推荐raw s16le流，由读取端自己按已知总字节构造Feeder所需的streaming WAV header。**
- 正常、完整消费时用 `target=pipe:1`没有死锁；父端持续读取直到EOF，PCM在导出完成前逐步到达。
- **清理顺序是硬要求**：`consumer.run()`返回后必须先调用`consumer.stop()`，再释放Consumer/Session。直接释放不调用stop时，此环境多次native堆损坏/退码 **3221226356 = 0xc0000374**；调用stop后正常rc0并打印所有清理阶段。

## 2. 方法与正确性

每个kind都在独立子进程中fresh compile一个Session；`tractor.seek(start_frame)`（起始0）后只连接/调用一次`consumer.run()`。父进程同步读stdout pipe，记录首字节到达、每秒PCM到达时间、EOF、退出和资源。不是range export，不在同一Session重复调用。

Canonical reference仍由未修改的`export_audio_wav`生成（300s项目用Phase1.8.1同项目既有完整WAV）；对比raw PCM payload，不把WAV header当PCM。

| 场景 | Canonical | 连续stdout实际 | 结果 |
|---|---|---|---|
| phase12：3 video + 2 audio | 384000 samples / 1536000 bytes / sha `22ec5d2c…` | 1536000 bytes，同SHA | **逐byte一致**，rc0 |
| gap/clip边界：A1 30..209、A2 30..149、首尾静音 | 384000 /1536000 /sha `cf8fefdf…` | 1536000 bytes，同SHA | **逐byte一致**，rc0 |
| 真实 NTSC 30000/1001 H.264/AAC | 384384 samples /1537536 bytes / sha `9068ef6a…` | 384384 samples/1537536 bytes，同SHA | **整个8.008s逐byte一致**，rc0 |
| 300s长项目 | 14400000 samples /57600000 bytes / sha `32bc4fb2…` | 57600000 bytes，同SHA | **完整300s逐byte一致**，rc0 |

NTSC连续整段正确，说明不必用frame范围API去猜固定1秒sample边界；读取端可直接将连续byte stream按4-byte sample frame对齐后切片。

### WAV stdout

- phase12 rc0；stdout总共1536078 bytes；PCM起始offset78。
- `riff_declared_size=data_declared_size=4294967295`，不是可seek回填的真实长度。
- offset78之后payload与canonical PCM逐byte一致。

## 3. 增量到达、吞吐与资源

### 小项目

| 场景 | 首PCM到达 | 首1s PCM完成 | 全流EOF | 首1s后持续速度 | 子进程抽样RSS峰值 | 子进程CPU%单核（末采样窗口） |
|---|---:|---:|---:|---:|---:|---:|
| phase12 | **244.795ms** | 397.450ms | 1.549s（8s音频） | 6.08×实时 | 170.39MB | 311.3% |
| gap/多轨 | **235.291ms** | 363.946ms | 1.500s | 6.16×实时 | 169.94MB | 282.6% |
| NTSC | **280.283ms** | 399.996ms | 1.299s | 7.79×实时 | 76.97MB | 276.3% |

子进程抽样RSS不包括父读取端；CPU只测MLT子进程，父端读取/SHA工作未计入。短项目CPU%包含启动/预热。

phase12每秒PCM完成时间（相对启动）：397.45,590.56,758.72,915.38,1069.26,1248.29,1379.55,1505.73ms；PCM持续增长，无等整段结束才出数据。

### 300s长项目

| 指标 | 实测 |
|---|---:|
| 首raw PCM到达 | **657.956ms** |
| 首1s（192000 bytes）可消费 | **927.579ms** |
| 首2s可消费 | **1195.045ms** |
| 30s / 60s / 120s / 240s / 300s PCM 完成 | 8.855s /17.242s /33.482s /66.237s /82.726s |
| 全流EOF / 进程退出 | **82.803s /82.812s**（EOF→退出9.2ms） |
| 持续生成速度 | 首1s后3.652×实时；完整300s/EOF=**3.623×实时** |
| 每秒PCM到达间隔 | min257.3ms / mean273.57ms / max338.0ms（300个second边界） |
| 子进程RSS | 首样本120.38MB → 末样本290.78MB；抽样WorkingSet峰值297.04MB；OS记录Peak WS 302.95MB |
| 子进程CPU | 177.234 CPU秒 / 约82.06s采样窗口 = **216.3%单核**；父读取/SHA不计 |

结论：**首批PCM在约0.66s可见，1s PCM约0.93s，2s PCM约1.20s；之后约3.62×实时连续产出。** 没有等待82.8s整段完成才启动。MLT导出会并发占用超过两个CPU核心，且子进程RSS增长到约300MB；这是下一阶段集成必须量化的成本，本轮没有接视频预览并发运行。

## 4. Seek 与生命周期

### Fresh Session seek 后单次连续流

每个目标是新建Session，`tractor.seek(start_frame)`后**只run一次**，读至EOF/受控提前stop；不是range export。

- phase12 fresh Session：
  - seek frame30 → rc0，首PCM251.413ms，1,344,000 bytes，与完整WAV从30帧开始的全部剩余后缀**逐byte一致**。
  - seek frame90 → rc0，首PCM252.570ms，960,000 bytes，剩余后缀一致。
  - seek frame210 → rc0，首PCM301.242ms，192,000 bytes，剩余后缀一致。
- 300s项目 fresh Session seek：
  - seek frame2520（84s）→首PCM677.558ms；受控停止前收到1,798,400 bytes=9.3667s PCM，**全部与canonical对应suffix前缀逐byte一致**，rc0。
  - seek frame7200（240s）→首PCM630.735ms；受控停止前收到1,132,800bytes=5.9s PCM，前缀一致，rc0。
  - 长项目只验证了上述前缀，未把剩余整段全部跑完比较；NTSC的seek后续也尚未单独验证，不能宣称覆盖所有seek/fps。

### 生命周期结果

| 场景 | 结果 |
|---|---|
| 正常完成 | 所有正常流rc0；stderr markers包含stream_begin→run_returned rc0→post_run_consumer_stop→consumer_released→session_closed |
| 不调用consumer.stop直接释放 | **rc0xC0000374**（native heap corruption），即使已收到全部PCM也不能算正常完成；stop清理不可省略 |
| 中途`consumer.stop()`（独立timer约450ms） | run约468.6ms返回rc0；收到537600bytes=2.8s PCM（完整流为8s），全为canonical精确前缀；timer stop rc0、post-run stop、session关闭；进程rc0约0.729s退出；timer线程join后无并发释放 |
| 读端提前关闭（读首6400bytes后close） | 子进程stderr `[consumer avformat] error writing audio frame`，但`consumer.run()`/进程仍**rc0**；约231ms收到首批，close后42.4ms退出，无挂死；只收到6400/1536000bytes |
| 父进程强制kill Consumer | kill前alive，首6400bytes前缀正确；rc1，wait后已死，无残留 |
| 残留检查 | 最终6个正常/受控实验child PID均不存在；无ffplay参与本轮 |

**rc0不代表完整**：提前关读端只收到6400 bytes却rc0。Host将来必须核对声明的expected bytes、实际接收数、EOF/reason和所有chunk完成状态；`error writing audio frame`日志也须可见。Native错误路径要求MLT始终在独立进程而非Qt主进程；泄漏/崩溃不能拖垮UI。

所有阻塞pipe IO都在独立实验读取循环；正常持续drain无死锁。正式接入时必须把reader放独立线程/worker，绝不能在Qt主线程同步读；反压/限速及与Feeder联调属于下一阶段。

## 5. 与 fresh Session per range 的客观对比

Fresh range数据来自Phase1.8.4-0同环境真实测量；连续流数据为本轮最终证据。

| 维度 | Fresh Session per range | 单Session连续raw stdout stream |
|---|---|---|
| 整数30fps PCM正确性 | frame-aligned范围精确 | 完整流精确；可在读取端任意4-byte对齐slice |
| NTSC 30000/1001 | 固定1s sample网格不成立；frame-aligned范围也未全部匹配 | **完整384384 samples与canonical逐byte一致** |
| 会不会重复调用已知不安全API | 每次新Session，只range一次，安全 | 每Session只run一次，从不重复range |
| 300s首1s PCM | 0/84/240s单块总耗时616.6/680.1/610.9ms，**整块完成才返回** | 从0：首raw657.956ms，首1s **927.579ms**，首2s1195.045ms；raw更早一点点开始增长 |
| 300s持续生成 | 实测3个独立块各约0.61–0.68s；若每块都fresh compile，300块粗估183–204s（外推，未做持续300块测量；CPU/RSS也未测） | 实测完整300s **82.803s /3.623×实时**，一个Session一次连续导出 |
| seek后首批 | fresh range直接目标块完成616.6–680.1ms；不生成后续 | 新Session seek后首raw约630.7–677.6ms，随后持续生成剩余；phase12多个seek整个剩余suffix精确 |
| CPU/内存成本 | range短样例很低但每块compile重复；长时持续数据未知 | 300s实测子进程CPU177.234s、抽样RSS峰约297MB；高成本但吞吐更高且连续 |
| 生命周期 | 已验证fresh编译/关闭清理；NTSC/固定网格问题未解决 | 必须`stop()`收尾；读端错误/rc0歧义；独立进程隔离可控制 |

**判断：连续单次流在正确性覆盖（尤其NTSC）与持续吞吐上明显更优，且避免重复range导出。** Fresh per range仅作为原路线的备选，不再推荐作为主方案；其300s持续CPU/多块连续生成数值尚未测全，未来仅当连续流正式整合失败时才值得补测。

## 6. 推荐下一阶段与尚未解决风险

**推荐：采用“每次Play/Seek epoch新建MLT Session + 单次raw s16le stdout连续流”，作为后续渐进PCM Worker的数据源。** 由独立读取端持续drain，将连续PCM按4-byte对齐切成固定chunk或直接按需供给；Feeder仍是Phase1.8.4-0已通过的单ffplay streaming WAV方案。先进入架构/契约设计，不在本轮直接实现。

尚未解决、需要下一阶段验证：

1. **Native安全收尾**：正常/受控停止必须stop后释放；父端意外切断仍可能rc0且日志错误。以独立子进程隔离，不可让MLT native对象进Qt主线程。
2. **完整byte计数来源**：streaming WAV header需预先声明总PCM bytes；任意帧数/rational fps的最终sample数舍入、短项目/尾部样本，要与MLT实际EOF交叉校验，不能只靠rc0。
3. **Reader隔离与反压**：本轮父循环同步drain且读得足够快；正式需reader线程/Worker非阻塞缓冲。若下游延迟消费，MLT会阻塞pipe写；未测长期反压下的内存/CPU、是否停止/取消能及时退出。
4. **与视频预览并发成本**：300s连续生成约216%单核CPU、RSS峰约297MB。若一边播放一边生成，需确保正式预览的29fps/GUI心跳不被拖累；可能需要优先级/限速/按需背压策略。
5. **Seek覆盖边界**：fresh Session seek在phase12整段后缀和long84/240s前缀已精确；未验证NTSC seek、所有非整数fps、更复杂素材/轨道边界；总剩余长度、尾部不足一chunk需另测。
6. **Feeder联调**：是否每1s落盘chunk缓存还是仅内存ring、慢盘/断电/进程崩溃、暂停时是否停止MLT、seek旧epoch取消与ffplay生命周期都还未实现验证。
7. **资源高位**：长流RSS从120MB涨到约300MB，进程退出后未在本实验继续采样父/OS释放；不能据此宣称长期服务零增长。仍需后续真实窗口soak。

本轮交付不修改产品路径，研究到此停止，等待架构决策。
