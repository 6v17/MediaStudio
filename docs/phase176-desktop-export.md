# MediaStudio Phase 1.7.6 — 桌面导出真实 MP4

状态：**真实桌面 Export MP4 按钮、Qt 保存路径、隔离后台 MLT 导出进程、阶段/用时反馈、可取消且保护已有目标文件**。真实 Qt WebEngine UI **11/11**，Python **97 passed**，Vitest **24 passed**。不包含转场、波形、代理；实时声卡监听和音频/图片导入仍未做。

![Phase 1.7.6: real Export complete panel, DesktopExport.mp4 0.60 MB, 240 frames, 2.1s, demo timeline unchanged](evidence/phase176_export_done.png)

- 真实报告：[phase176_report.json](evidence/phase176_report.json)；真实导出样片：[mediastudio_phase176_desktop_export.mp4](../exports/mediastudio_phase176_desktop_export.mp4)（633,836 bytes，1280×720，H.264 + AAC，8.0s，由桌面按钮导出）；脚本：[verify_phase176.py](../scripts/verify_phase176.py)；测试：[test_desktop_export.py](../tests/test_desktop_export.py)。
- 顶栏 `⇩ Export MP4` → bridge `exportMp4Dialog()` → Qt `QFileDialog.getSaveFileName(..., "MPEG-4 video (*.mp4)")` → `TimelineHost.exportMp4At`。输出必须 `.mp4`；禁止覆盖任何已导入源文件（`output_is_source`）；空时间线 `empty_timeline`；项目存在缺失资产/编译错误明确失败，不会把空文件当成功。
- **后台隔离**：Host 将当前 canonical `Project.to_json()`（含尚未保存的权威编辑）写临时 snapshot，启动独立 `python -m mediastudio.export_worker` 进程；worker `Project.load → MltProjectCompiler.compile → MltProjectSession.export`，通过原子状态文件回报 `compiling → rendering → done/failed`。GUI 主线程只做 100ms QTimer poll，因此可继续播放/编辑/预览；正在导出时不能开启第二个导出，New/Open/Save As 也返回 `export_in_progress`。
- **进度口径**：MLT `consumer.run()` 不提供可靠逐帧回调；UI 诚实显示准备/编译/渲染阶段、已用时间、总帧数、视频/音频信息与不确定进度条，不编造百分比。完成时显示实际文件字节数、帧数、用时与 `progress:100`；`getExportStatus` 可重新读取最近状态。
- **取消与失败安全**：`cancelExport` terminate 独立 worker，最终 `cancelled`；Host 清理 `.<stem>.<pid>.partial.mp4` 临时文件。MLT 只在完整成功后才 `os.replace(partial, target)`，所以取消/失败不破坏原有目标文件（验收预置目标字节保持完全一致）。导出进程退出后 session/preview/撤销历史/revision 不变；窗口关闭会终止仍运行的 worker 并清理临时目录。
- 真实验收：点击 UI → 实际保存 `exports/mediastudio_phase176_desktop_export.mp4`；ffprobe 确认 video=h264/audio=aac、1280×720、时长约8s、大小633,836；不修改项目 revision1/dirty/真实预览 frame75。第二次导出用预置目标触发 UI Cancel → 面板 Export cancelled，目标原字节保留，无 partial 残留。对话框返回值由自动验收 stub，但 React 按钮、Qt API 调用、Host、独立 worker、实际 MP4 编码与 ffprobe 都是真实执行。
- 自动测试（2 项）：短项目真实导出 H.264/AAC、ffprobe 时长1s/320×180、进度/结果、阻止并发导出、权威工程/预览不污染；非法后缀、覆盖源文件、空时间线结构化拒绝；长项目真实取消，已有目标保留、partial 清理、取消后无活动导出且可重新打开工程。
- **仍未补的日常基础**：实时声卡监听（当前预览仍静音）；纯音频/图片/VFR 导入及不同 fps conform；缺素材 relink；序列/轨道重命名、序列删除；缩略图缓存 GC。下一步继续这些基础，而不是转场。
