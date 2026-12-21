# MediaStudio Phase 1.4 — 项目持久化、脏状态与自动保存

状态：**权威 Project 可原子保存、自动保存独立备份、显式恢复、保存失败不误报、关闭未保存保护已实现**。真实 UI 验收 **8/8**，Python **80 passed**，Vitest 18 passed；Phase 1.3.3 闭环回归 13/13。

![Phase 1.4 real UI after Save: SAVED ✓, frame90 blue preview from authoritative project](evidence/phase14_saved.png)

- [phase14_report.json](evidence/phase14_report.json) · [验收脚本](../scripts/verify_phase14.py) · [持久化测试](../tests/test_project_persistence.py)
- 核心：`Project.save` 同目录临时文件写入+flush+fsync+`os.replace`，异常清理临时文件，旧文件不截断；`TimelineHost` 内存权威 Project 与 `saved_json` 比较得出 dirty；snapshot root 增加 `persistence {dirty,save_available,file_name,autosave_status,autosave_file,recovery_available,error}`。
- 自动保存：权威编辑/undo/redo 后 dirty 时 1.2s debounce 写独立 `原文件.json.autosave.json`（同样原子）；**自动保存不修改磁盘项目、不把 dirty 变 false**。显式保存成功才切换 `saved_json`、删除 autosave、dirty=false。
- 保存：`TimelineHost.saveProject` WebChannel RPC；保存前 `Project.validate(check_files=True)`；失败返回 `{ok:false,code:"save_failed",message}`，snapshot 仍 dirty、错误显示 SAVE ! / Save failed，磁盘旧文件保持。UI `SAVE ●/SAVED ✓/SAVE !` 按钮与 Ctrl+S；只有 Python 成功响应才显示已保存。
- 恢复：启动时若有合法且不同于磁盘的 autosave，snapshot `recovery_available=true`；UI 出现 Recover autosave / Discard backup。恢复经事务重编译预览、revision+1、可撤销；保存后删除备份。损坏备份记录错误不自动加载。
- 关闭保护：产品入口 `timeline_app` 设 `TimelineWindow(prompt_on_close=True)`；dirty 时 closeEvent 弹 Save / Discard / Cancel，默认 Cancel；Save 失败显示错误并阻止关闭；Cancel 保持窗口。验证脚本默认不弹模态，自动测试覆盖 host 保存失败与原子替换失败。
- 边界：无 silent auto-overwrite/自动保存到主文件；主文件保存是显式动作。无跨会话撤销、版本历史、保存冲突合并、删除/分割等功能。播放控制 transport 仍未接入。
