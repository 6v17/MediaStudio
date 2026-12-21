# MediaStudio Phase 1.7.3 — 素材库面板、真实缩略图与引用保护移除

状态：**真实 React 素材库面板已完成并通过 Qt WebEngine UI 16/16 验收**。Python **92 passed**，Vitest 21。仍不做拖拽入轨/素材预览播放器/代理。

![Phase 1.7.3 media library: four real FFmpeg thumbnails, grid view, selected Blue 440 detail IN USE 2 clips, Reveal/Remove](evidence/phase173_library.png)

- 真实报告：[phase173_report.json](evidence/phase173_report.json)；脚本：[verify_phase173.py](../scripts/verify_phase173.py)；测试：[test_media_library.py](../tests/test_media_library.py)。
- 面板：[AssetLibrary.tsx](../frontend/src/AssetLibrary.tsx)，由顶栏 `MEDIA n` 开关；数据永远来自 `snapshot.project.media_assets`，React 不拥有素材库真源。导入成功自动打开面板。
- **缩略图视图 / 列表视图**：网格卡显示真实 JPEG 缩略图、名称、时长秒、分辨率/fps、AUDIO 标记；列表压缩为行 + 使用次数。选中查看详情（duration/frames、canvas/fps CFR、audio、路径、IN USE/UNUSED），视图切换只影响展示。
- **真实缩略图**：[media_thumbnails.py](../src/mediastudio/engines/mlt/media_thumbnails.py) 用系统 FFmpeg 在时长25%处（≤1s）提取代表帧，320×180 保持比例 letterbox，JPEG；`MediaStudio-Thumbnails` 后台线程生成，结果经 `thumbnailChanged` data URL 到 React。缓存位置 `项目目录/.mediastudio-cache/thumbnails/<hash(path,size,mtime_ns)>.jpg`，临时文件后原子替换；命中缓存直接读取、重开项目立即复用缓存（`cached:true`）。缓存不随项目删除/撤销自动清理，以后可做 GC。
- **素材移除**：Python `remove_media_asset` 只删除 `Project.media_assets` 条目，**绝不删磁盘文件**。若被任意 Sequence/Track/Clip 引用 → `MediaLibraryError("asset_in_use", 引用 clip IDs)`，Host `removeMediaAsset` 不改 project/revision；UI 禁用 Remove 并提示需先移除/重新分配引用 Clip。未引用素材可移除，经权威 `_commit_transaction` → revision+1、MLT 预览重编译、Undo/Redo 快照、dirty/autosave、Save 写回；Undo/Redo 后 React 列表随 canonical snapshot 更新。过期 base_revision 拒绝。
- **定位原文件**：`revealMediaAsset` 验证资产存在、文件存在，再 Windows `explorer /select, <path>`（其他平台打开所在文件夹）；缺失文件返回 `missing_file`。自动验收仅 monkeypatch Popen 捕获参数，未真的弹出资源管理器窗口。
- 保存/重开：真实 UI 移除未引用素材 → 3 assets、5 clips 不变、磁盘原文件仍存在 → Save 写 3-asset project → 重开加载素材列表一致，缩略图缓存复用。
- 自动测试：四素材真实缩略图生成 QImage 320×180/缓存命中不重跑 FFmpeg/缺文件拒绝；Host 后台信号/缓存/重新打开复用；引用保护/找不到资产/输入不 mutate/不删磁盘；remove UI 保护、过期 revision、Undo 恢复、Save 重开、reveal 命令与 missing guard。
- 未做：拖拽入轨、重命名素材、素材预览播放器、缺失文件 relink面板、缩略图并发限流/GC、图片/音频/VFR 导入。素材库删除/重命名不是文件管理器操作；磁盘文件始终由用户管理。
