# MediaStudio Phase 1.7.7 — 缺素材可打开、标记与 Relink 恢复

状态：**项目引用的源文件被移动/缺失时工程仍可打开，时间线 Clip 与素材引用保留；React 明示警示，素材库标出 MISSING，用户可重新定位兼容文件，Python 权威校验后恢复真实 MLT 预览并可保存重开**。真实 Qt WebEngine UI **12/12**，Python **99 passed**，Vitest **24 passed**。

![Phase 1.7.7: missing a1 media warning banner, library MISSING badge/thumbnail failure, selected detail Relink file, timeline still loaded with 5 clips](evidence/phase177_missing_media.png)

- 真实报告：[phase177_report.json](evidence/phase177_report.json)；脚本：[verify_phase177.py](../scripts/verify_phase177.py)；测试：[test_media_relink.py](../tests/test_media_relink.py)；核心：[media_library.py](../src/mediastudio/core/media_library.py)。
- **打开**：`openProjectAt` 用 `Project.load(check_files=False)`，只验证语义完整性，不因为文件缺失拒绝加载。若 preview 编译失败，Host 仍切换权威工程，清空 session、预览发 null、记录 `preview_error`，但时间线/素材/Clip 仍完整可读。首次启动或 Open 缺素材工程同样走此路径。
- **media_health**：Host 快照追加 `media_health = {count, missing_assets:[{asset_id,name,path,references}]}`；按有效 base_dir 解析相对/绝对资产路径。React 解析这一额外字段并：
  - 在序列/轨道控制条上方显示橙色横幅：缺失数量、说明 timeline/clip references 仍在、preview/export 等待 relink；按钮直接打开素材库并选第一项缺失素材。
  - 素材库卡/行显示 `MISSING`；没有缩略图，不产生假帧。详情显示 `MISSING FILE`、缺失原路径和说明，并出现 `Relink file…`；缺失时 Reveal 禁用。
- **Relink 校验（Python 权威）**：`relink_media_asset(project, asset_id, new_path, probe)` 用真实 `probe_media`；目标必须存在、支持 CFR 视频，帧率必须等于原素材（也是引用 Clip 的 grid），新时长必须覆盖所有现有引用 Clip 的最大 `source_out`，若现有 Clip 在音频轨则替换文件必须有音频流。更新 canonical 的 path/duration/width/height/has_audio/frame_rate，保留 asset id/name 与所有 Clip 引用；候选 validate 后才返回。错误 code：`asset_not_found`、`relink_missing_file`、`probe_failed`、`relink_incompatible`。
- **多缺文件**：Host `relinkMediaAssetAt` 允许在仍有其他缺失素材时提交本次修复（session 暂空、preview error 保留、media_health 数减一）；最后一个兼容素材恢复后重新编译成功、错误清空并发布真实预览。真实 UI 验收：缺 a1（被 V2 视频与 A1 音频两处引用）→ 打不开不是选项，工程载入5 Clip → 先用 video-only 文件重定位，被 `relink_incompatible` 拒绝且 revision/session 不变 → 再用真实兼容 relocated a1 → revision2、media_health0、session 恢复、frame75真实绿色 V3 预览 → Save → `Project.load(check_files=True)` 无缺失。
- **保存**：relink 后 dirty、autosave scheduled；Save 写入新绝对路径，重开无缺文件。修复操作是 repair：清空创意 undo/redo 栈，避免 Undo 回缺文件快照导致不可用。不会移动/删除原磁盘文件。
- **真实对话框**：`relinkMediaAssetDialog` 调 Qt `getOpenFileName` 视频过滤；自动验收仅 stub 返回路径（先错后对），真实 React 组件、Host、真实 probe/MLT、文件保存与 ffprobe 证据链路均真实。
- 仍未补：实时声卡监听；纯音频/图片/VFR 导入与不同 fps conform；缺失素材的按目录批量 relink/自动搜索；缩略图 GC；序列/轨道重命名。转场继续冻结。
