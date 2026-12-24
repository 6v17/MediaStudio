# 引擎契约

这份文档说明基座对外提供什么、怎么用、边界在哪。接口以代码为准（`src/mediastudio/`），这里只讲不读代码也可以知道的部分。

## 1. 分层与依赖方向

```text
调用方（自己的界面或服务）
   │  纯 Python 的模型与命令        子进程：export_worker / monitor_worker
   ▼
core/            project.py、editing.py、project_lifecycle.py、media_library.py、media_import.py
   │             只依赖标准库；不 import MLT，也不 import 任何界面库
   ▼
engines/mlt/     runtime.py（唯一 import mlt7 的地方）→ compiler.py → project_engine.py
                 media_probe.py（ffprobe + MLT）、media_thumbnails.py（ffmpeg）
```

规则只有一条：**MLT 对象只在创建它的那个线程里使用**。`MltProjectSession` 的所有方法都必须在同一个线程调用；跨线程交给 `MltProjectEngine`，它自己起线程并通过回调通知。

## 2. 模型

模型在 `core/project.py`，JSON 是唯一的数据真源，可读样例见 [project-model.example.json](project-model.example.json)。

| 对象 | 要点 |
|---|---|
| `Project` | `settings`、`media_assets`、`sequences`、`active_sequence_id`；`to_json()` / `from_dict()` / `load()` / `save()`（原子写） |
| `Sequence` | 有理数帧率、宽高、采样率、`tracks`；`duration_frames` 由轨道上最靠后的片段推出 |
| `Track` | `kind` 取 `video` 或 `audio`；`enabled`、`locked`；`clips` 按 `timeline_start` 升序且互不重叠 |
| `Clip` | `asset_id`、`timeline_start`（序列帧坐标）、`source_in` / `source_out`（素材自己的帧坐标，左闭右开）、`transform` |
| `MediaAsset` | 稳定 id、路径、原生帧数、原生帧率、宽高、`has_audio`、`kind`（`video` / `audio`） |
| `ClipTransform` | 归一化的位置与缩放；默认是铺满 |
| `Transition` | 保留字段，**渲染时忽略** |

时间语义：全部是零基的整数帧，区间一律左闭右开。不变量是每个素材都是恒定帧率，并且帧率与序列相同；只有在这个前提下“一个素材帧等于一个时间轴帧”才成立，但两套坐标始终是不同的字段。违反不变量的素材会被明确拒绝（`unsupported_vfr`、`frame_rate_mismatch`），不会静默处理。

## 3. 编辑命令（纯 Python）

这些函数都在原对象的深拷贝上工作并返回新对象，失败时抛异常且不改动输入。

- `core.editing.apply_clip_edit(project, sequence_id, command) -> (project, changed)`，`command["type"]` 取：
  `moveClips`（整组平移）、`addClip`、`setClipTransform`、`deleteClip`（`lift` 或 `ripple`）、`moveClip`、`trimClipStart`、`trimClipEnd`。字段名见 `core/editing.py`。
- `core.project_lifecycle`：`create_blank_project`、`create_sequence`、`activate_sequence`、`add_track`、`remove_track`、`set_track_locked`、`set_track_enabled`。
- `core.media_library`：`asset_references`、`remove_media_asset`、`resolve_asset_path`、`missing_media_assets`、`relink_media_asset`。
- `core.media_import.import_media(project, paths, probe, *, base_dir=None, id_factory=None)`：逐个探测并加入支持的素材；不支持的逐个报告，不影响其它文件。它只加素材，不放片段。

撤销/重做不在基座里，由调用方自己保存历史。

## 4. 探测与缩略图

- `engines.mlt.media_probe.probe_media(path) -> MediaProbe`：先用 `ffprobe` 分类流，再用编译器将来用的同一套 MLT 配置打开一次，读出原生帧数。可变帧率、带旋转元数据、静帧图片都会返回 `supported=False` 并说明原因。
- `engines.mlt.media_thumbnails.generate_thumbnail(asset, cache_dir, *, ffmpeg=None)`：用系统 `ffmpeg` 取一帧并缓存。

## 5. 编译：工程 → MLT 图

```python
from mediastudio.engines.mlt import MltProjectCompiler

session = MltProjectCompiler(preview_width=960).compile(project, sequence_id=None, base_dir=None)
```

编译前先做带文件检查的校验；素材缺失、MLT 报告的帧数与模型不一致，都会抛 `ProjectCompileError`。生成的图：

1. **音频轨在最前**，每条用一个 `hide=1` 的播放列表（只出声）。第一条是混音总线，其余各用一个原生 `mix` 叠加上去（`sum=1`，加法混音，没有音量、没有限幅）。
2. **黑色背景轨**：长度等于序列，保证空隙处是黑的。
3. **视频轨按列表顺序自下而上**，`hide=2`（只出画面）。**视频片段自带的声音永远不会被用到**；要一个素材的原声，就把它另外放到一条音频轨上。
4. 空隙用空片段补；`transform` 不是默认值时，给片段挂 `affine` 滤镜，并在它的时间范围内叠一层 `affine` 合成。没有 `transform` 时，上层轨会整幅盖住下层。
5. **解码器按“素材 × 轨道”共用**：同一轨道上没有 `transform` 的片段共用一个解码器，播放列表为每个片段切片；带 `transform` 的片段单独打开一个。共用不跨轨道，所以同一个文件在一条轨上当画面、另一条轨上当声音时各有各的解码器，不会互相抢位置。
6. `Transition` 被忽略。

`session.info` 是一份可序列化的图说明（`CompiledProjectInfo`）：宽高、帧率、总帧数、每条轨对应的 MLT 下标、是否有声音、实际打开了多少个解码器（`decoders_opened`）。

## 6. 会话：取帧、出声、出片

`MltProjectSession` 的方法都只能在创建它的线程里调用：

| 方法 | 作用 |
|---|---|
| `render(position, width=None, height=None) -> FramePacket` | 取一帧合成画面，RGBA 字节，默认 `preview_width` 等比 |
| `seek(position)` | 把流定位到这一帧，接着 `read_next()` 从这里读 |
| `read_next(width=None, height=None, image=True, audio=True) -> FramePacket` | 按播放顺序取下一帧，不跳转。画面和这一刻的混音出自同一个 MLT 帧，所以是同一瞬间 |
| `samples_for_frame(position) -> int` | 这一帧带多少个采样点（有理数帧率下各帧不完全相同，取声音前要按它来要） |
| `export(path) -> int` | 导出 MP4：libx264（veryfast，crf 20）+ 有声音时 AAC 192k；先写 `.partial.mp4` 再改名 |
| `export_audio_wav(path) -> int` | 把整条序列的混音写成一个 16 位立体声 WAV；只解码声音，不解码画面 |
| `close()` | 按依赖的逆序释放 MLT 对象 |

`read_next` 返回的 `FramePacket` 里，`pcm` 是 16 位小端、双声道交织的采样，`sample_rate`、`channels`、`samples` 说明它的格式；只要画面或只要声音时，另一项是 `None`。没有音轨的序列读出来是静音，不报错。播放到最后一帧后 MLT 会自己停住，一直返回那一帧，要继续读得先 `seek`。节奏由调用方掌握。

实时播放因此可以这样搭：调用方在自己的线程里循环 `read_next()`，把 `pcm` 交给音频设备，同时显示这一帧的画面，用音频设备的时钟决定什么时候读下一帧。首次出声的延迟只是定位后取一帧的时间，不再和片长有关。

## 7. 自带线程的播放引擎

`MltProjectEngine(preview_width=960, sequence_id=None, with_audio=False)` 实现了 `core.media_engine.MediaEngine`。所有方法立即返回，工作在它自己的线程里做，结果通过 `EngineListener` 回调：`on_frame(FramePacket)`、`on_state_changed(state, position)`、`on_export_finished(ExportResult)`、`on_engine_error(message)`。接口有 `start(project, base_dir=...)`、`play()`、`pause()`、`stop()`、`seek(frame)`、`export_video(path)`、`close()`。

它按墙上的时钟每帧发一个画面包，来不及时会跳帧。`with_audio=True` 时每个包还带着同一帧的混音；怎么把声音送到设备是调用方的事。回调可能在非调用线程上执行，实现方要自己保证线程安全。

## 8. 子进程

两个入口都可以在任何工作目录下运行，通过原子替换的状态文件汇报进度，调用方轮询即可；要取消就结束进程。

```text
python -m mediastudio.export_worker   --snapshot P --base-dir D --sequence-id S --output out.mp4 --status st.json
    st.json: compiling → rendering → done | failed

python -m mediastudio.monitor_worker  --snapshot P --base-dir D --sequence-id S --output out.wav --status st.json
    st.json: preparing → rendering → done | silent | failed
```

这是给另一个进程（比如别的应用）出片的最稳办法：不共享内存，调用方用哪个 Python、带不带界面都无所谓，只要它起得了这个虚拟环境里的解释器。

## 9. 实测

2026-12-24，一台 16 线程的 Windows 11 机器，`samples/` 的合成素材（8 秒一段，30 fps，1280×720），`preview_width=960`：

| 项 | 结果 |
|---|---|
| 编译耗时 | 400 个片段（视频、音频各 200）0.045 秒，打开 2 个解码器。此前每个片段各开一次文件时是 2.0 秒 |
| 随机跳转后 `render` 一帧（960×540） | 中位 46 毫秒，最差 83 毫秒（30 次） |
| 连续 `render`（每帧都跳转） | 480×270：81 帧/秒；960×540：73 帧/秒 |
| 连续 `read_next`，画面和声音一起 | 480×270：81 帧/秒；960×540：73 帧/秒 |
| `seek` 后到出第一帧（带声音） | 中位 30 毫秒，最差 81 毫秒（30 次，480×270） |
| `seek` 后到出第一段声音（不取画面） | 4–30 毫秒（示例工程，5 次） |
| 导出 720p 单层 | 约 6 倍速 |
| 整条混音 `export_audio_wav` | 200 秒音频 6.3–6.5 秒（三次）。此前会顺带解码画面，是 24.9 秒。整条写完才出文件 |

真实片源（长 GOP、高码率）上的数字没有测。

## 10. 限制与下一步

现在的限制：

- **视频片段的原声不会自动带上**，需要在音频轨上再放一份。
- **没有片段级的音量、淡入淡出、静音，没有字幕。**
- **只接受与序列帧率相同的恒定帧率素材。**
- **导出参数写死。**
- **`MltProjectEngine` 按墙上的时钟发帧**，不按音频设备的时钟；长时间播放时两边会慢慢漂移，要精确同步的调用方应该自己用 `seek` + `read_next` 搭。

`monitor_worker`（整条混音写成 WAV）还留着，给只要一个声音文件的场合用；实时播放不需要它了。

计划中：片段级的音量、淡入淡出、静音；字幕烧录；开放导出参数。
