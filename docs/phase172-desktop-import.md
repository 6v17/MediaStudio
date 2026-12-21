# MediaStudio Phase 1.7.2 — 桌面导入接入、后台探测与反馈

状态：**真实 TimelineWindow 已可点击 Import media，调用 Qt 多选文件对话框，后台线程探测，逐项反馈并权威更新素材库**。真实 WebEngine UI **9/9**，Python **88 passed**，Vitest 21 passed。仍无 React 素材库面板/拖拽入轨/缩略图。

![Phase 1.7.2 real import feedback panel: imported.mp4, duplicate, unsupported audio/image; Save ●](evidence/phase172_import_panel.png)

- 证据：[phase172_report.json](evidence/phase172_report.json)；脚本：[verify_phase172.py](../scripts/verify_phase172.py)；测试：[test_desktop_import.py](../tests/test_desktop_import.py)。
- 桌面入口：React `＋ Import media` 按钮 → bridge `chooseMediaFiles()` → `TimelineHost.chooseMediaFiles` 调用 `QFileDialog.getOpenFileNames(..., "Video files (*.mp4 *.mov *.mkv *.avi *.m4v *.webm);;All files (*.*)")`（可多选）；取消返回 `cancelled`；也可由宿主/测试调用 `importFiles(json {"paths":[...]})`。
- 后台：`MediaStudio-Import` Python daemon 线程用 `deepcopy` 的 Project 快照逐个 `import_media(... probe_media ...)`，仅探测/复制数据，绝不直接改权威 Project。主线程 40ms QTimer poll队列，`mediaImportChanged` JSON 推送 `probing completed/total/items`。慢 probe 单测：0.45s 探测期间 `chooseMediaFiles` 调用 <0.35s 返回、Qt 15ms QTimer 至少5次 tick；主线程未被阻塞。
- 并发保护：导入期间权威 `applyClipEdit/undo/redo/saveProject/recoverAutosave/discardRecovery` 返回 `import_in_progress`，避免覆盖旧 Project；play/seek 可继续，但探测完成准备提交导入时会先暂停 playback，再重编译/更新 revision。`importFiles` 最多200个非空路径、忙/非法输入结构化拒绝。
- 反馈：React 浮动 Material Import panel 显示 `Probing x/y` 进度、最终 `imported/duplicate/rejected` 计数与每项状态/原因；`source_path.split` 只显示 filename；Dismiss 清 UI 反馈但 host `getMediaImportStatus` 保留结构化报告。错误 toast 也显示非桥接错误（此前仅 status=error）。
- 权威应用：全部探测结束（done）后仅在 `working_project != authoritative` 时用 `_commit_transaction`（先重编译预览）提交；更新 revision+1、保存快照历史（导入可作为 Undo/Redo 事务，撤销会移除导入素材）、dirty 由旧保存基线比较、autosave scheduled。没有导入任何合法新素材时不增 revision/不 dirty（如 missing only）。
- 保存/自动恢复：成功导入后 dirty/canonical assets 变；1.2s autosave 写独立备份含新 library；显式 Save 原子写入 `media_assets`、删 autosave、重开 `Project.load(check_files=True)` 得到4素材。真实 UI 验收：Import → feedback → authority rev2 / 4 assets / 5 clips unchanged / SAVE ● → 点击 Save → SAVED ✓，磁盘4素材。测试还验证 undo 回3素材/redo恢复4/autosave含新素材。
- **真实验收中的一个边界**：自动验收把 Qt 文件选择对话框的返回值 stub 为确定路径（原生系统模态窗口无法由脚本稳定驱动）；但点击的是真实 React 按钮、调用的是真实 `chooseMediaFiles` slot/QFileDialog API/filter、真实文件探测/后台线程/WebChannel/真实像素/保存。生产对话框本身仍建议人工点一次确认系统主题/焦点。
- 未做：素材库列表 UI/视觉缩略图、重命名/移除/relink/缺失文件面板、拖拽入轨、不同 fps conform、音频/图片导入。导入素材后当前时间轴不会自动出现 Clip。
