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

规则只有一条：**一个 MLT 对象同一时刻只能被一个线程使用**。`MltProjectSession` 的所有方法都必须在同一个线程调用；跨线程交给 `MltProjectEngine`，它自己起线程并通过回调通知。唯一的例外在编译期间：素材的解码器是几个一起打开的（见第 5 节），打开完都交给编译线程，之后不再有别的线程碰它们。

## 2. 模型

模型在 `core/project.py`，JSON 是唯一的数据真源，可读样例见 [project-model.example.json](project-model.example.json)。

| 对象 | 要点 |
|---|---|
| `Project` | `schema_version`、`settings`、`media_assets`、`sequences`、`active_sequence_id`；`to_json()` / `from_dict()` / `load()` / `save()`（原子写） |
| `Sequence` | 有理数帧率、宽高、采样率、`tracks`、`transitions`、`subtitles`（列表，列表顺序即叠放顺序，靠后的画在上层）；`duration_frames` 由轨道上最靠后的片段推出 |
| `Track` | `kind` 取 `video` 或 `audio`；`enabled`、`locked`；`clips` 按 `timeline_start` 升序且互不重叠 |
| `Clip` | `asset_id`、`timeline_start`（序列帧坐标）、`source_in` / `source_out`（素材自己的帧坐标，左闭右开）、`transform`、`audio` |
| `ClipAudio` | 片段在音频轨上的声音：`volume` 是线性增益（1 原样，0 静音，最大 2），`fade_in_frames` / `fade_out_frames` 是从片段两端量起的帧数，两者之和不超过片段长度。视频轨上的片段只能是默认值 |
| `SubtitleOverlay` | 烧录的一份字幕：`path`（SRT 或 ASS 文件，UTF-8）、`font_family`、`font_size`（字高占画面高度的百分比，0 表示用文件自己的）、`enabled`。放在 `Sequence.subtitles` 列表里，没有字幕时是空列表 |
| `MediaAsset` | 稳定 id、路径、原生帧数、原生帧率、宽高、`has_audio`、`kind`（`video` / `audio` / `image`）。`image` 是静帧：没有自己的长度和帧率，`duration_frames` 是导入时在工程网格上分配的时长（默认 5 秒，可给 `import_media(image_duration_frames=…)` 改），宽高是像素尺寸；带旋转元数据的照片按转正后的尺寸记录 |
| `ClipTransform` | 归一化的位置与缩放；默认是铺满 |
| `Transition` | 同一条轨道上两个相邻片段（`from_clip_id` 的 `timeline_end` 必须等于 `to_clip_id` 的 `timeline_start`）之间的叠化；时长以较短的片段为上限，0 表示保留不渲染。视频轨渲染为 A/B 卷叠化，音频轨渲染为交叉淡变 |

文档只有一种写法：每个字段都写出来，读的时候也都要有，缺了或多了都报错；版本号只有 `schema_version` 一个（现在是 1）。在 Python 里建对象时字段有默认值，那是给写程序用的，和文档无关。

时间语义：全部是零基的整数帧，区间一律左闭右开。不变量是每个素材都是恒定帧率，并且帧率与序列相同；只有在这个前提下“一个素材帧等于一个时间轴帧”才成立，但两套坐标始终是不同的字段。违反不变量的素材会被明确拒绝（`frame_rate_mismatch`），不会静默处理。看起来可变帧率的素材（多半是恒定帧率、零星丢了几帧）不再拒绝：探测结果带上 `variable_frame_rate` 标记，按标称帧率记在这条网格上，照常使用。MLT 按时间戳摆放这类文件：每个位置显示不早于该时刻的第一帧，缺帧之后那一帧提前出现、占满空档，其余准点，定位与播放一致（实测见第 9 节）。

## 3. 编辑命令（纯 Python）

这些函数都在原对象的深拷贝上工作并返回新对象，失败时抛异常且不改动输入。

- `core.editing.apply_clip_edit(project, sequence_id, command) -> (project, changed)`，`command["type"]` 取：
  `moveClips`（整组平移）、`addClip`、`setClipTransform`、`setClipAudio`、`deleteClip`（`lift` 或 `ripple`）、`moveClip`、`trimClipStart`、`trimClipEnd`、`splitClip`。字段名见 `core/editing.py`。
  - `setClipAudio` 整体替换片段的声音设置，`audio` 里可以只写要改的字段（例如 `{"volume": 0}` 静音）。片段在视频轨上、或两个淡变之和大过片段长度时，命令被拒绝（`audio_video_only`、`audio_fade_too_long`）。
  - 裁切会让淡变让位：被裁的那一端的淡变缩短被裁掉的帧数；缩短后两个淡变还是放不下时，另一个让出剩下的部分。拆分后每一半在自己的两端淡变。
- `core.project_lifecycle`：`create_blank_project`、`create_sequence`、`activate_sequence`、`add_track`、`remove_track`、`set_track_locked`、`set_track_enabled`。
- `core.media_library`：`asset_references`、`remove_media_asset`、`resolve_asset_path`、`missing_media_assets`、`relink_media_asset`。
- `core.media_import.import_media(project, paths, probe, *, base_dir=None, id_factory=None, image_duration_frames=None)`：逐个探测并加入支持的素材；不支持的逐个报告，不影响其它文件。它只加素材，不放片段。静帧图片得到 `image_duration_frames`（工程网格上的帧数，默认 5 秒）；探测是并行的（最多 8 个一起），结果按传入顺序落地，id 和重复判定与顺序探测完全一致。

撤销/重做不在基座里，由调用方自己保存历史。

## 4. 探测与缩略图

- `engines.mlt.media_probe.probe_media(path) -> MediaProbe`：先用 `ffprobe` 分类流，视频再用编译器将来用的同一套 MLT 配置打开一次，读出原生帧数。看起来可变帧率的视频（`avg_frame_rate` 与 `r_frame_rate` 不等）不拒绝：`supported=True`，带 `variable_frame_rate=True`；没有可用帧率或画面尺寸的才返回 `supported=False` 并说明原因。带旋转元数据的视频（手机竖拍）是支持的：MLT 渲染时自动转正，不同比例时加黑边；探测结果的 `width` / `height` 就是转正以后的尺寸，`rotation` 是转了多少度。静帧图片返回 `kind="image"`、`supported=True`：没有时长和帧率（`duration_frames=None`），时长由导入分配。
- `engines.mlt.media_probe.length_on_grid(path, frame_rate) -> int`：MLT 在指定帧网格上数出来的帧数。查完文件就关掉。
- `core.media_import.asset_on_grid(path, *, frame_rate, duration_frames, width, height, has_audio)`：给“帧率和序列不一样”的视频建素材。MLT 渲染时会换帧率，所以 25 fps 和 29.97 fps 的镜头可以放在同一条 30 fps 时间轴上；这样的素材按序列的帧网格数帧，它的片段的 `source_in` / `source_out` 也是。`duration_frames` 要等于 `length_on_grid` 的结果（`frames_on_grid(duration_seconds, frame_rate)` 按同样的方式取整），编译器不接受对不上的长度。只适用于恒定帧率的文件：实测 MLT 播可变帧率文件时，片段头尾各约 0.3 秒是定格的。
- `engines.mlt.media_thumbnails.generate_thumbnail(asset, cache_dir, *, ffmpeg=None)`：用系统 `ffmpeg` 取一帧并缓存。
- `engines.mlt.media_peaks.audio_peaks(path, *, buckets=1000, sample_rate=8000, start=0.0, end=None) -> list[float]`：给时间轴波形用。流式解码第一条音频流（单声道 8 kHz），返回 `buckets` 个分桶的线性峰值，1.0 = 满幅；静音段是 0.0，界面要归一化波形可自行除以最大桶。`start` / `end` 给定时只解码这一段（从长片里剪出的小片段也有自己的分辨率，不再查文件时长；超出文件的部分是 0）；不给时是整个文件。需要 ffprobe（整个文件时）和 ffmpeg。
- `engines.mlt.hw_encode.probe_hardware_encoders(*, candidates=…, cache=True) -> frozenset[str]`：安全探测硬件编码器。每个候选在子进程里试编码一小段（`python -m mediastudio.encode_probe`），干净的退出 + 产出文件才算可用——不存在的编码器会**把子进程搞崩**（实测 qsv/amf 段错误），父进程只看作"不可用"。结果按 MLT 运行时版本缓存在临时目录，导出 worker 每次复用。探测到的名字经 `ExportSettings(hw_codecs=…)` 或 `ExportSettings.load(…, hw_codecs=…)` 成为合法的 `video_codec`；`preset`/`crf` 是 libx264/libx265 的私有选项，用硬件编码器时必须保持默认（编码器用自己的默认画质），`export_worker` 已集成探测，`--export-settings` 直接写 `"video_codec": "h264_nvenc"` 即可。

## 5. 编译：工程 → MLT 图

```python
from mediastudio.engines.mlt import MltProjectCompiler

session = MltProjectCompiler(preview_width=960).compile(project, sequence_id=None, base_dir=None)
```

编译前先做带文件检查的校验；素材缺失、MLT 报告的帧数与模型不一致，都会抛 `ProjectCompileError`。生成的图：

1. **音频轨在最前**，每条用一个 `hide=1` 的播放列表（只出声）。第一条是混音总线，其余各用一个原生 `mix` 叠加上去（`sum=1`，加法混音；混音这一级没有音量也没有限幅，音量和淡变在各个片段上）。
2. **黑色背景轨**：长度等于序列，保证空隙处是黑的。
3. **视频轨按列表顺序自下而上**，`hide=2`（只出画面）。**视频片段自带的声音永远不会被用到**；要一个素材的原声，就把它另外放到一条音频轨上。
4. 空隙用空片段补。`transform` 不是默认值时，给片段挂 `affine` 滤镜，画面缩进它的矩形、其余部分透明。没有 `transform` 时视频轨只是叠放，上层轨整幅盖住下层；一旦有任何片段带 `transform`，每条视频卷（叠化拆出的 A/B 卷各算一条）都往黑色背景那一帧上挂一条常开的 `affine` 过渡，按从下到上的顺序挂，所以上层轨的画面压在更早的过渡之上。上层是空白的过渡 MLT 不会动，叠化已经接管的那一卷（被 `luma` 过渡隐藏）也会跳过，所以画中画下面的叠化照常。同一时刻可以有任意多个带 `transform` 的片段；校验只剩一条：音频片段不能带 `transform`（`transform_video_only`）。
5. **解码器按“素材 × 轨道”共用**：同一轨道上既没有 `transform` 也没有声音设置的片段共用一个解码器，播放列表为每个片段切片；带 `transform` 或带 `ClipAudio` 的片段单独打开一个。共用不跨轨道，所以同一个文件在一条轨上当画面、另一条轨上当声音时各有各的解码器，不会互相抢位置。搭图之前先算出一共需要哪些解码器，然后几个一起打开（`MltProjectCompiler(open_threads=…)`，默认 8；给 1 就是一个一个开）。**跨编译复用**：给编译器一个 `DecoderPool`（`MltProjectEngine` 自带一个），普通共用解码器在会话关闭后留在池里，下次编译直接复用，不再重新打开文件；池的键包含轨道 × 素材、解析后的路径、素材帧数、序列 profile，文件被替换、元数据变化、序列参数变化都不会误用旧解码器，带滤镜的每片段解码器永远重新打开。池可以被几个线程同时请求（编译时解码器是一起打开的，开文件不在锁里），但取帧只能在会话的线程里；文件一直占用到 `release_all()`，引擎关闭时自动释放，所以要在没有编译进行时调。**静帧图片走缓存视频**（`engines.mlt.still_cache`）：编译时发现图片没有对应的 CFR 短视频，就用 `ffmpeg -loop 1` 按素材的帧率和分配时长转一份，缓存在 `<base_dir>/.mediastudio-cache/stills/`（`MltProjectCompiler(still_cache_dir=…)` 可改），键是路径 + 大小/mtime + 帧率 + 时长 + 配方版本；之后编译直接命中缓存。这样静帧的每一帧解码结果一致（MLT 直接挂图片的两条转换路径会让片段首帧闪烁），且共用解码器、transform、导出对静帧和视频一视同仁。需要本机有 ffmpeg。
6. **片段的声音**：音频轨上带 `ClipAudio` 的片段挂 ffmpeg 的 `volume` 和 `afade`（MLT 的 `avfilter.*`）。淡变的时间按片段在轨道上的位置换算，所以直接跳到淡变中间读到的电平和顺序播到那里一样。
7. **字幕**：`Sequence.subtitles` 里每个启用的 `SubtitleOverlay` 在 tractor 上挂一个 `avfilter.subtitles`（SRT）或 `avfilter.ass`（ASS）滤镜，按列表顺序叠放，靠后的画在上层。tractor 在所有轨道和转场之上，所以预览、`read_next` 和导出读到的画面都带字幕；没有台词的时间段画面逐字节不变。`font_size` 按字幕脚本的行数换算成 libass 的字号（SRT 和没写 `PlayResY` 的 ASS 按 288 行），同一个工程导出成多大自然而然是同一个比例。字体取自系统，运行时不带字体，找不到指定的字体时用默认字体。
8. `Transition` 渲染：时长 > 0 的 `dissolve` 把所在轨道拆成 A/B 两条播放列表——片段按轨道顺序交替上卷，带入场转场的片段在自己的卷上提前 `duration_frames` 开始，与非重叠区另一卷的空隙正好互补，程序总时长不变。重叠区 `[T-d, T)` 上，视频挂 `luma` 转场（无 luma 图即直交叉叠化），音频给两个片段各挂一段互补的 `afade` 并都汇入混音总线。时长为 0 的转场保留不渲染（进 `ignored_transition_ids`），其余 kind 编译时报错；禁用/空轨道上的转场不渲染。渲染了的转场列在 `CompiledProjectInfo.rendered_transition_ids`，拆卷后的第二条 MLT 轨道下标在 `CompiledTrack.mlt_track_index_b`。

`session.info` 是一份可序列化的图说明（`CompiledProjectInfo`）：宽高、帧率、总帧数、每条轨对应的 MLT 下标、是否有声音、是否烧了字幕（`has_subtitles`）、实际打开了多少个解码器（`decoders_opened`）。

**FFmpeg 的日志不经过 Python**（12 月 26 日改）。MLT 在进程里第一次打开文件时把 FFmpeg 的日志级别降到 warning，古怪片源（认不出的 metadata atom、乱序的时间戳）的警告就会在每次打开时打到 stderr；MLT 没有开关，所以 `runtime._silence_ffmpeg_logs` 在 avutil 上装一个什么都不留的回调。麻烦在于 FFmpeg 的 `av_log` 不看级别，每条消息都交给回调，而 MP4 的解复用每条索引打一行 TRACE：打开一个 24 分钟的 MP4 要调约 66 万次（同样的包存成 Matroska 约 1100 次），MLT 打开一个可定位的音视频文件还要连开三次（视频、基本信息、音频各一次）。回调是 Python 函数时，每一条都经 ctypes 进 Python、抢 GIL：一个文件 200–400 毫秒，几个解码器一起打开时慢 10–40 倍（4 个这样的文件并行 7.5 秒）。所以 64 位 Windows 上回调是一个操作系统自带、无参数、无副作用的函数（`kernel32!GetCurrentProcessId`：x64 只有一种调用约定，多出来的参数在寄存器里被忽略，栈由调用方清理）；32 位 Windows 和其它平台上仍是 Python 函数（32 位上 stdcall 的被调方自己弹栈，不能这么顶替）。`runtime.ffmpeg_log_hook()` 返回装的是哪一种。

## 6. 会话：取帧、出声、出片

`MltProjectSession` 的方法都只能在创建它的线程里调用：

| 方法 | 作用 |
|---|---|
| `render(position, width=None, height=None) -> FramePacket` | 取一帧合成画面，RGBA 字节，默认 `preview_width` 等比 |
| `seek(position)` | 把流定位到这一帧，接着 `read_next()` 从这里读 |
| `read_next(width=None, height=None, image=True, audio=True) -> FramePacket` | 按播放顺序取下一帧，不跳转。画面和这一刻的混音出自同一个 MLT 帧，所以是同一瞬间 |
| `samples_for_frame(position) -> int` | 这一帧带多少个采样点（有理数帧率下各帧不完全相同，取声音前要按它来要；MLT 交回的实际数量可能差一个采样，见下） |
| `export(path, settings=None, progress=None) -> int` | 导出 MP4，编码、画质、尺寸、音频码率、导出范围由 `settings` 决定（见下面“导出参数”），默认 H.264（veryfast，crf 20）+ 有声音时 AAC 192k；先写 `.partial.mp4` 再改名。给了 `progress` 后编码不阻塞，回调收到 `(已渲染帧数, 总帧数)`，返回 `False` 即取消（抛 `ProjectCompileError`，临时文件不留） |
| `export_audio_wav(path) -> int` | 把整条序列的混音写成一个 16 位立体声 WAV；只解码声音，不解码画面 |
| `close()` | 按依赖的逆序释放 MLT 对象。取过帧以后，素材文件一直被这个会话占着（Windows 上不能移动、删除、覆盖），`close()` 之后才放开；只打开还没取过帧的不占文件 |

`read_next` 返回的 `FramePacket` 里，`pcm` 是 16 位小端、双声道交织的采样，`sample_rate`、`channels`、`samples` 说明它的格式；只要画面或只要声音时，另一项是 `None`。没有音轨的序列读出来是静音，不报错。播放到最后一帧后 MLT 会自己停住，一直返回那一帧，要继续读得先 `seek`。节奏由调用方掌握。

`samples_for_frame` 按时间轴位置向下取整累计；MLT 计算一个片段的帧是按片段自己的源片位置四舍五入累计的。30 帧/秒、23.976 帧/秒这类每帧采样数不是整数的帧率下（29.97 帧/秒是 1601.6 个采样），片段第一帧可能和 `samples_for_frame` 差一个采样（例如第 927 帧要 1601 个，MLT 给 1602 个），之后每帧最多也只差这一个。`read_next` 接受与预期相差不超过一个采样的结果，`FramePacket.samples` 以 `pcm` 的实际长度为准。

实时播放因此可以这样搭：调用方在自己的线程里循环 `read_next()`，把 `pcm` 交给音频设备，同时显示这一帧的画面，用音频设备的时钟决定什么时候读下一帧。首次出声的延迟只是定位后取一帧的时间，不再和片长有关。

取帧时会话替消费者在每一帧上写 `consumer.rescale = bilinear`。直接从引擎取帧没有消费者，而 MLT 的过渡在帧上找不到这个指示时会退回最近邻缩放，缩小的预览就有锯齿。没有 `transform` 的工程不过渡，画面和以前逐位相同。

### 导出参数

`ExportSettings`（`core/export_settings.py`）不属于工程文档，是导出时随请求交给引擎的：

| 字段 | 默认 | 含义 |
|---|---|---|
| `video_codec` | `libx264` | `libx264`（H.264）或 `libx265`（H.265），只这两个；或经 `hw_codecs` 传入的、本机探测可用的硬件编码器（如 `h264_nvenc`） |
| `preset` | `veryfast` | x264 / x265 的预设名，从 ultrafast 到 placebo |
| `crf` | `20` | 画质，0 最好，51 最差 |
| `audio_bitrate_kbps` | `192` | AAC 码率，16–1024；没有音轨时不用 |
| `width` / `height` | `0` | 输出尺寸，0 表示跟序列相同。只给一边时另一边按序列的宽高比推出；两边都给时必须和序列同一个比例。都是偶数 |
| `start_frame` / `end_frame` | `0` | 只导出这个左闭右开区间（序列自己的帧坐标）；`0/0` 表示整条序列。越界在导出时被拒绝 |

```python
from mediastudio.core.export_settings import ExportSettings

session.export("out.mp4", ExportSettings(video_codec="libx265", height=1080))
engine.export_video("out.mp4", settings=ExportSettings(crf=18))
```

参数在建对象时就校验，不合法抛 `ExportSettingsError`，MLT 根本不会见到它。这不是为了整洁：实测这版 MLT 的编码器遇到奇数的输出尺寸、不认识的预设名、或机器上没有的编码器（qsv、amf）会**让整个进程崩溃**，编码器名写错时更是返回成功却不产出文件。所以编码器和预设名都是白名单，尺寸在这里就凑成偶数。

用法：`ExportSettings.from_dict(dict)` / `.load(path)` 读 JSON（字段都可以省略），`to_dict()` 写回去。

## 7. 自带线程的播放引擎

`MltProjectEngine(preview_width=960, sequence_id=None, with_audio=False)` 自带工作线程。所有方法立即返回，工作在它自己的线程里做，结果通过 `EngineListener` 回调（定义在 `engines.mlt.project_engine`）：`on_frame(FramePacket)`、`on_state_changed(state, position)`、`on_export_finished(ExportResult)`、`on_engine_error(message)`；导出进行中还会收到可选的 `on_export_progress(rendered, total)`（默认忽略）。接口有 `start(project, base_dir=...)`、`play()`、`pause()`、`stop()`、`seek(frame)`、`export_video(path, settings=None)`、`close()`；再次调用 `start(...)` 会重新编译并替换当前工程。多个 `seek` 连着排在同一次绘制后面时只画最新的那个：过时的定位被合并掉，命令顺序（中间夹着的 pause/play/导出等）不变。

它按墙上的时钟每帧发一个画面包，来不及时会跳帧。`with_audio=True` 时每个包还带着同一帧的混音；怎么把声音送到设备是调用方的事。跳过的画面帧的声音不丢：引擎先发一个 `rgba=None` 的纯声音包（`pcm` 是被跳过帧的混音），再发目标帧的带画面包，调用方按 `FramePacket.samples` 播声音即可；纯声音包没有画面。回调可能在非调用线程上执行，实现方要自己保证线程安全。

## 8. 子进程

两个入口都可以在任何工作目录下运行，通过原子替换的状态文件汇报进度，调用方轮询即可；要取消就结束进程。

```text
python -m mediastudio.export_worker   --snapshot P --base-dir D --sequence-id S --output out.mp4 --status st.json
                                      [--export-settings settings.json]
    st.json: compiling → rendering → done | failed
             rendering 阶段带 rendered_frames / total_frames，约 4 次/秒刷新
             failed 的 code 是 export_settings_invalid（参数文件有问题，还没开始渲染）、
             hw_encoder_unavailable（点名了一个在这台机器上用不了的硬件编码器）或 export_failed

python -m mediastudio.monitor_worker  --snapshot P --base-dir D --sequence-id S --output out.wav --status st.json
    st.json: preparing → rendering → done | silent | failed

python -m mediastudio.timeline_worker --request timeline.json --output out.mp4 --status st.json
                                      [--export-settings settings.json]
    st.json: probing → compiling → rendering → done | failed
             failed 的 code 是 timeline_request_invalid（请求文件读不了）、timeline_failed
             （素材缺失或不支持、范围超出文件、同一轨上重叠、声音落在画面之后）、
             export_settings_invalid、hw_encoder_unavailable 或 export_failed
```

`--export-settings` 是一个 JSON 文件，字段同 `ExportSettings`，都可以省略，例如 `{"video_codec": "libx265", "height": 1080}`；不给就是默认值。

只有参数里点名了硬件编码器（`h264_nvenc` 这一类），导出子进程才会去找这台机器上能用的硬件编码器；软件编码（默认，或 `libx264` / `libx265`）不多花这一步。硬件编码器能不能用，是挨个放到子进程里试出来的，结果缓存在 `%TEMP%\mediastudio-hw-encoders.json`，只按 MLT 版本记：换过显卡驱动以后把它删掉。

子进程崩溃时，状态文件停在当时的阶段，不会写 `failed`。调用方除了轮询状态文件，还要看子进程的退出码。

这是给另一个进程（比如别的应用）出片的最稳办法：不共享内存，调用方用哪个 Python、带不带界面都无所谓，只要它起得了这个虚拟环境里的解释器。

### 按时间轴请求出片

自己有时间轴的应用不必先学工程模型：把时间轴按秒写成一份请求交给 `timeline_worker`，它自己探测素材、在帧网格上建工程、导出，所有碰 MLT 的步骤都在这一个进程里。请求只有一种写法（`request_version: 2`，`1` 的写法照读，只是镜头不能带 `track` / `rect`；每个字段都要给，路径都是绝对路径），定义在 `core/timeline_request.py`：

```json
{
  "request_version": 2,
  "shots": [{"path": "D:/a.mp4", "source_in": 1.0, "source_out": 2.5, "at": 0.0},
            {"path": "D:/cam.mp4", "source_in": 0.0, "source_out": 30.0, "at": 5.0, "track": 1,
             "rect": {"x": 0.5, "y": 0.0, "width": 0.5, "height": 0.5}}],
  "own_sound": true,
  "sounds": [{"path": "D:/music.wav", "at": 0.5, "source_in": 0.0, "source_out": 0.0,
              "track": 0, "volume": 0.5, "fade_in": 0.3, "fade_out": 0.5}],
  "cues": [{"start": 0.2, "end": 1.4, "text": "字幕"}],
  "font_family": "Microsoft YaHei", "font_size": 5.0,
  "frame_rate": null, "width": 0, "height": 0
}
```

- 时间都是秒。镜头的 `source_in` / `source_out` 是文件里的范围，`at` 是它在时间轴上的位置；镜头之间留空就是黑场。
- 帧率和画面尺寸取第一个镜头自己的，也可以给 `frame_rate`（`{"num": 30000, "den": 1001}`）、`width`、`height`。其它帧率的恒定帧率文件自动落到这条网格上；看起来可变帧率的文件也照常收，表现见第 2 节“时间语义”。
- 每个镜头的原声放在一条自己的音频轨上（`own_sound: false` 关掉），`sounds` 从它后面起按 `track` 排。声音的 `source_out` 为 0 表示到文件尾；音量和淡变在这里换算成帧。
- 镜头的 `track` 是 0（不给就是 0）时在画面轨上；`track` 大于 0 的镜头叠在画面上面，每个轨号一条视频轨，数字大的在上；请求版本 3 起这种镜头可以带 `sound: true`，它自己的原声（文件有声音时）会放到一条单独的音频轨 `overNown` 上，和画面的原声、其它声音一起混音（文件没有声音就当没有，不报错）。它只出画面不出声，按 `at` 放，同一条轨上不能重叠；给了 `rect`（`x`、`y`、`width`、`height`，都是画面宽高的比例，不能超出画面）就缩进那个矩形，不给就铺满、盖住下面的画面。它可以伸到画面结束之后（那里底下是黑底），也可以从画面结束之后开始；叠加轨道之间同一时刻不能重叠。音频文件不能当叠加镜头（`overlay_not_video`）。
- 首尾相接的镜头共用边界那一帧，四舍五入不会在它们中间留出一帧黑场。
- 时间轴的长度由所有轨决定：画面、叠加镜头、声音里最晚结束的那个。声音可以伸到画面结束之后，也可以从画面之后开始（不再截断、不再拒绝）；第一个画面镜头仍决定帧率和画面尺寸，画面轨至少要有镜头（`no_shots`）。
- 字幕写成请求旁边的 `subtitles.srt`，烧进画面。

渲染不了的时候状态文件写 `failed`，`message` 里说清楚是哪一条：哪个文件不在、哪个文件读不出可用的帧率或画面尺寸、哪一段超出了文件、哪两段在同一轨上重叠、哪个叠加镜头已经落在画面结束之后。

## 9. 实测

2026-12-24，一台 16 线程的 Windows 11 机器，`samples/` 的合成素材（8 秒一段，30 fps，1280×720），`preview_width=960`：

| 项 | 结果 |
|---|---|
| 编译耗时 | 400 个片段（视频、音频各 200）0.045 秒，打开 2 个解码器。此前每个片段各开一次文件时是 2.0 秒 |
| 编译耗时，60 个片段各用一个文件 | 0.20 秒，打开 120 个解码器；解码器一个一个开时是 0.73 秒。30 个片段 0.11 秒（此前 0.40 秒） |
| 编译耗时，带解码器池（`MltProjectEngine` 的方式） | 同样 60 个文件，各放一个片段：首次编译 0.11 秒，池热了以后再编译 0.02 秒（12 月 25 日量）。池在持锁时开文件的那一版，首次是 0.38 秒 |
| 随机跳转后 `render` 一帧（960×540） | 中位 46 毫秒，最差 83 毫秒（30 次） |
| 连续 `render`（每帧都跳转） | 480×270：81 帧/秒；960×540：73 帧/秒 |
| 连续 `read_next`，画面和声音一起 | 480×270：81 帧/秒；960×540：73 帧/秒 |
| `seek` 后到出第一帧（带声音） | 中位 30 毫秒，最差 81 毫秒（30 次，480×270） |
| `seek` 后到出第一段声音（不取画面） | 4–30 毫秒（示例工程，5 次） |
| 导出 720p 单层 | 约 6 倍速 |
| 导出 H.265（libx265，crf 20） | 8 秒的示例工程 2.13 秒，文件 350 KB；同一工程 H.264 是 1.67 秒、634 KB。合成素材画面平坦，真实片源的比例会不同 |
| `timeline_worker`，两个 2 秒的镜头 + 一段声音 + 一条字幕（1280×720） | 120 帧，子进程从启动到写完约 3 秒（12 月 25 日量） |
| 带字幕的预览帧（960×540，全程有台词） | `render` 85 帧/秒，`read_next` 83 帧/秒；不带字幕是 88 和 91。慢 4–8% |
| 整条混音 `export_audio_wav` | 200 秒音频 6.3–6.5 秒（三次）。此前会顺带解码画面，是 24.9 秒。整条写完才出文件 |

手边没有真实片源，另用贴近真实编码负载的合成素材量了一轮（同一台机器）：1080p H.264、10 秒一个关键帧、带颗粒的 4 分钟片子；VS 式的代理（960 宽、1 秒关键帧）；4K 10 位 HEVC。解码和跳转的开销取决于编码参数，不取决于画面内容。

| 素材 | 操作 | 结果 |
|---|---|---|
| 1080p，10 秒关键帧 | 跳转后 `render`（960×540） | 中位 0.20–0.27 秒，95 分位 0.49 秒：每次都要从关键帧解起，离关键帧越远越慢 |
| | 连续 `read_next`，声画一起（960×540） | 47 帧/秒，够实时 |
| | 导出 | 约 3 倍速 |
| 代理（960 宽，1 秒关键帧） | 跳转后 `render` / 到第一帧声画 | 中位 22 / 21 毫秒，95 分位 30 毫秒 |
| | 连续 `read_next`，声画一起 | 198 帧/秒 |
| 4K HEVC 10 位 | 跳转后 `render` | 中位 0.13–0.16 秒，95 分位约 0.9 秒 |
| | 连续 `read_next` | 17 帧/秒，不够实时，要代理 |
| 24–60 fps 的七种素材放进一条 30 fps 时间轴 | 跳转、连续播放、导出 | 画面偏差不超过 1 个源帧，声音没有断音 |
| 丢了帧 / 可变帧率的文件（12 月 26 日量） | 跳转、连续播放、裁成片段 | 按时间戳摆放，定位与播放、整段与片段一致。1080p 正片（23.976 fps，1420 秒，丢 2 帧）：两处缺帧各是后一帧提前一格、停两格，其余准点，片尾定 2 帧（83 毫秒，声音比画面长）；时间戳不规则的人造样本（118 个位置、78 帧）：重复的位置恰好等于空档数；画面比声音晚 0.2 秒开始的样本：声画都从首帧起算，片尾定 6 帧（声音按源码读的，没单独量） |
| 打开文件本身（12 月 26 日量，VideoSeek 的代理：960 / 480 宽、1420 秒的 MP4） | `mlt.Producer` | 日志回调是 Python 函数时：一个文件 190–200 毫秒，4 个一起开 7.5 秒；换成原生空回调：一个 27–38 毫秒，4 个一起开 50 毫秒。同样的包存成 Matroska：12 毫秒，4 个一起开 16 毫秒 |

所以长片源上的预览还是要走短关键帧的代理。

## 10. 限制与下一步

现在的限制：

- **视频片段的原声不会自动带上**，需要在音频轨上再放一份。
- **可变帧率素材能收，只是不够整齐**：多半是恒定帧率零星丢了几帧的文件，MLT 按时间戳摆放，只在缺帧处差一帧（见第 9 节）；要剪得整齐，先转成恒定帧率的副本。此前记的“片段头尾各有约 0.3 秒定格”这一轮没有复现，但真实录屏还没量过。帧率和序列不同的恒定帧率素材可以用 `asset_on_grid` 放上来（见第 4 节）。
- **没有硬件解码。** 运行时里编译进了 D3D11VA / CUDA / NVDEC / QSV，但给解码器设了 `hwdec` 之后并不生效，速度和软件解码一样。4K HEVC 只能软件解码（预览约 17 帧/秒），要代理。**硬件编码可以用**：`engines.mlt.hw_encode.probe_hardware_encoders` 在子进程里挨个试，崩掉的自动排除，试得通的（这台机器上是 NVENC）可以当 `video_codec` 用；结果只按 MLT 版本缓存，换显卡驱动后要删（见第 8 节）。
- **导出只有 MP4：软件的 H.264 / H.265，或试得通的硬件编码器，加 AAC。** H.265 在 MP4 里的标签是 `hev1`（这版 MLT 不接受改标签的设置），Apple 自带的播放器要的是 `hvc1`。硬件编码器不给设画质和预设，用的是编码器自己的默认值。
- **字幕按 `Sequence.subtitles` 列表整组烧录**，每条可单独启停，但样式仍只开放字体和字号，颜色、描边、位置写在 ASS 文件里；只认 UTF-8 的 SRT / ASS，GBK 编码的字幕不会自动转码。字体取自系统，换一台机器没有这个字体就回落到默认字体。
- **淡变是线性的**，按帧数给；两个淡变之和不能超过片段长度，裁切时它们会让位（见第 3 节）。
- **`MltProjectEngine` 按墙上的时钟发帧**，不按音频设备的时钟；长时间播放时两边会慢慢漂移，要精确同步的调用方应该自己用 `seek` + `read_next` 搭。

`monitor_worker`（整条混音写成 WAV）还留着，给只要一个声音文件的场合用；实时播放不需要它了。

计划中：更多转场种类（wipe、slide 等，目前只有 dissolve）；硬件编码器的画质参数映射（目前用编码器默认画质）；逐条字幕的样式与时间轴移动。
