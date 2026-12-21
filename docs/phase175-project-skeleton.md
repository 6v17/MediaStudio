# MediaStudio Phase 1.7.5 — 项目生命周期、空序列与轨道骨架

状态：**用户可以从桌面新建/打开/另存为项目，新建并切换空序列，添加/删除空轨道，再从真实素材导入开始剪**。真实 Qt WebEngine UI **18/18**，Python **95 passed**，Vitest **24 passed**。这一轮是补基础，不包含转场/波形/代理/导出 UI/实时声卡。

![Phase 1.7.5: fresh MyFirstCut.project, project menu, Sequence/Track controls, imported v1_base on new V1, real preview at frame0](evidence/phase175_skeleton.png)

- 真实报告：[phase175_report.json](evidence/phase175_report.json)；脚本：[verify_phase175.py](../scripts/verify_phase175.py)；测试：[test_project_lifecycle.py](../tests/test_project_lifecycle.py)；核心：[project_lifecycle.py](../src/mediastudio/core/project_lifecycle.py)。
- **Project ▾ 菜单**：`New project…` / `Open project…` / `Save project as…` → 真实 Qt `QFileDialog.getSaveFileName/getOpenFileName`。New 生成真正 canonical blank Project（默认 Settings 1280×720、30/1、空 MediaAsset、一个空白 `Sequence 01`、默认空 V1/A1）并原子写入所选路径；Open 读取规范 JSON 作为新权威、base_dir 指向新文件目录、revision=1/history 清空/playhead=0；Save As 写副本、当前 path/base_dir 切换、dirty 清、旧 autosave 清理，并把相对素材路径规范为绝对路径保证换目录重开仍可用。未保存的 canonical 更改时 New/Open 菜单项禁用，必须先保存，避免静默丢工程。对话框自动验收只 stub 返回值，实际 API/文件/项目加载保存均真实执行。
- **空项目的合法空预览**：`TimelineHost` 对 duration0 的新项目不尝试编译空 tractor，`session=None`、null preview、`EMPTY TIMELINE`，不会伪造 preview error；新建文件初始 `SAVED ✓`。导入/拖入真实 v1_base 到新 V1 后重新编译，真实预览 frame0 可用。
- **Sequence 控制条**：`#sequence-select` 列出 canonical Sequences；`＋ Sequence` 按项目 Settings 新建空 Sequence（默认 V1/A1）并激活。切换/新建会清空跨序列不安全的 undo 栈，放弃未提交编辑状态由 UI pending/dirty 保护。未做序列重命名/删除/复制/设置面板或不同尺寸模板。
- **Track 控制**：`#track-select` 选当前 sequence 的轨道；`＋ Video track`/`＋ Audio track` 自动命名 V2/A2 等并追加，经 `addTrack` 权威事务，可 Undo/Redo；`Remove track` 只允许空轨道，`removeTrack` Python 再验，非空 → `track_not_empty` / 不改 revision，UI 禁用并提示先删 Clip。未做轨道重命名/重排/锁定开关（模型已有 enabled/locked 字段，暂未接 UI）。
- 新项目继续使用现有导入/库/拖入回路：真实验收在新项目后台导入 `samples/v1_base.mp4`，库更新1项，再权威 `addClip` 到新 V1 → 240帧/真实 MLT预览 → Save As 写2序列+1素材+1 Clip → Open 回样例工程 → Open 重开新工程，素材/两序列/Clip/预览均恢复。
- 命令：Host `newProjectAt/openProjectAt/saveProjectAsAt` 及 Dialog slots、`createSequence/selectSequence/addTrack/removeTrack`；bridge 同名 Promise。错误/取消/不存在/过期 revision 均有 code，失败不切换当前工程。
- 仍未补的日常基础：纯音频/图片/VFR 导入、不同 fps conform、缺素材 relink、实时声卡监听、导出 UI、缩略图 GC、项目关闭前 Save/Discard/Cancel 仅覆盖原窗口流程。下一轮应继续这些基础，而不是转场。
