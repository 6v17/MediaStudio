# MediaStudio Phase 1.5 — 播放控制与真实帧同步

状态：**Play/Pause、播放头连续推进、Seek（含播放中）、结束暂停/重播、编辑前自动暂停已接入真实规范 MLT 预览**。真实 Qt WebEngine 验收 **10/10**；Python 80 passed、Vitest 18 passed。没有新增实时声卡音频监听。

![Phase 1.5 playing: real MLT frames advancing with shared playhead](evidence/phase15_playing.png)

- 报告：[phase15_report.json](evidence/phase15_report.json)；脚本：[verify_phase15.py](../scripts/verify_phase15.py)
- `TimelineHost` 持有 `QTimer`（PreciseTimer, 5ms tick）+ wall-clock due time；到期按 `(now-due)/period` 整帧推进，渲染 `MltProjectSession.render(frame)` 真实 RGBA→PNG，发 `previewChanged` 与 `playbackChanged {state,frame,total_frames,fps_num,fps_den,revision}`。实际约30fps（验收在700ms内推进与30fps误差容限内）。
- React 不再维护独立播放头时间线：`onPlayback` 收到 frame → reducer `setPlayhead(frame)`；Preview/Timeline readout/Playhead 全来自该 frame；Play 按钮 `▶/⏸` 经 WebChannel `playbackCommand toggle`。Ruler 点击/拖动经 `seek(frame)` 更新 Python host 预览和状态；本地即时位置与权威预览同步。
- 状态：初始 `paused@75`；Play 从当前位置推进；Pause 冻结 frame/preview；播放中 Seek 重定位并继续；frame239（exclusive end 的前一可渲染帧）自动 `paused@239`，再 Play 从0重播。开始编辑事务（applyClipEdit/undo/redo）前 `_pause_playback()`，避免项目 revision/几何和播放 timer 各走各的。播放 tick 不增加 edit revision（不是项目命令）。
- 仍无实时音频输出/设备、音量、音画同步设备时钟、GPU呈现/独立 audio clock；预览是主线程 QTimer 拉真实 MLT 帧并 PNG 编码。帧率验收是近似墙钟，不宣称专业实时性能。下一步可接真正声卡/音频监听和 transport 性能评估。
