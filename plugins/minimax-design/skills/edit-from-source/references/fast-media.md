# 本地媒体工具

读取原片或成片的规格时，优先用 `probe_edit_media` 并传入源文件的绝对路径。宿主没有该 MCP 工具时，在技能目录用下方 `metadata` 命令。两种入口返回容器和各流的 JSON；ffprobe 不可用时由 PyAV 读取。缺失的流字段可能省略，容器时长和起点可能为 null。

其他命令在技能目录运行，源文件和时间从本版 `edit-project.json` 读取。示例中的时间为秒，画面从第 0 帧起算。

```text
python -X utf8 -B scripts/fast_media.py metadata "<素材绝对路径>"
python scripts/fast_media.py frames "source.mp4" "previews/cut-03" 306 314 319 320 321 --width 1280
python scripts/fast_media.py frames "source.mp4" "previews/late" 7200 14399 --index "cache/timestamps"
python scripts/fast_media.py screenshot "source.mp4" "stills" --time 3.5 7.25
python scripts/fast_media.py overview "source.mp4" "previews/timeline" --count 12
python scripts/fast_media.py proxy "source.mp4" "previews/working-copy.mp4"
python scripts/fast_media.py segment "source.mp4" "picture/03.mp4" --start 12 --duration 3.5 --cache "cache/picture"
python scripts/fast_media.py segment "source.mp4" "picture/03-titles.mp4" --start 12 --duration 3.5 --ass "cut-03.ass" --cues "credits.json" --fps 24000/1001
python scripts/fast_media.py assemble "assemble-plan.json" "exports/edit-E.mp4" --audio "final-mix.wav" --ass "dialogue.ass"
python scripts/fast_media.py remux-audio "picture-lock.mp4" "final-mix.wav" "exports/edit-D.mp4"
```

- **精确帧号。** 对普通 MP4 中逐行恒定帧率的 H.264（avc1）和含 10-bit 在内的 HEVC（hvc1）（含无前导编辑表、无丢帧且呈现时间戳严格连续双射的常规 B 帧 MP4），即使未传 `--index`，`frames` 也会先用内存 `packet_index()` 几毫秒核验容器样本表，再按精确整数 `eq(pts,...)` 跳至目标前最近关键帧精准取帧（与从头顺序解码逐字节一致，不牺牲精细剪辑精度）。VFR、带前导编辑表、非零起点或参数变更素材仍自动走精确顺序解码或 `decoded-index` 建表；多次审读长片时可指定 `--index` 目录复用差分压缩时间戳索引。PNG 输出统一使用 `-compression_level 1` 无损快压。对既有工程仍按零基帧号解释。
- **抽帧还原色彩。** `frames` 定位原片帧，按原尺寸套用已核验的 LUT，再缩图写 PNG。粗剪和按时间选截图的候选图用同一 LUT，默认在缩图后还原。需要按原尺寸还原后再缩图时传 `--accurate-preview`。缓存按原片和 LUT 指纹、滤镜顺序、尺寸、帧号和 FFmpeg 构建核对。返回 `capture_color`、`color_action` 和适用的 `dlog_lut`。已确认的其他 D-Log 源可用 `--dlog-lut` 提供匹配的本地绝对路径。需要原始录制色彩时用 `--no-auto-dlog`。
- **原画截图。** `screenshot --time` 按实际呈现时间返回附近候选帧、正在显示的帧以及单张编号总览 `contact_sheet`（Agent 先看 `contact_sheet` 粗筛，再按需放大看 1–2 张候选 PNG），不会自动判断表情。`--preview-width` 控制候选最大宽度；用 `--frame` 提交确定的原片帧号，以原片尺寸导出。最终默认 8-bit 无损 PNG，转换高位深画面时存在量化；仅明确需要时用 `--bit-depth 16`。候选与最终保持相同 `--dlog-lut`、`--no-auto-dlog` 和位深参数。已存在的同名截图不会被覆盖。
- **先看全片。** `overview` 将首条视频流按时长等分并 4 线程并发抽帧（最多 64 张），产生 `overview.jpg`、独立 JPEG 和 `timeline.json`；清单记录的是请求的时间，用于导航。只有一两次定位时可直接阅读此图，需确认准确剪点再按帧号提取。`proxy` 另存有声轨的小体积 SDR 观看副本；保留原音轨数量。最终裁剪及色彩判断仍指向原片。
- **图片叠层**使用如下 JSON 数组。路径相对清单，每条的时间相对待渲染区间。位置原点是画面左上角，淡入淡出时长以秒计，`--fps` 使用该画面的实际节奏。图层依数组顺序叠在 ASS 上方。变帧率片的逐帧定制动画按源 PTS 另行处理。

```json
[
  {"path":"lyrics/line-01.png","start":0.4,"end":2.8,"fade_in":0.12,"fade_out":0.15,"x":24,"y":12}
]
```

- **分段**输出无声 H.264 画面，以便单独更新音乐或对白。开启 `--cache` 后，会核对完整源文件和叠层内容指纹、时间、输出参数及 FFmpeg 构建。命中时校验当前适用 LUT 的 SHA-256 并复用已核验的色彩记录。仅重新编码时把 LUT 复制到渲染临时目录。依赖系统字体的 ASS 区间每次重新绘制。合并相同编码参数的画面片段时可以使用 FFmpeg concat demuxer 流复制，并以工程决定重组同期声。
- **大文件指纹与全平台共享缓存。** `frames --index` 和 `segment --cache` 默认使用 `--fingerprint strict`，每次完整计算 SHA-256；时间轴对齐（`align_edit_timeline`）与粗剪默认使用 `trusted-local`（可显式传 `--fingerprint strict` 强制全盘重算）。`trusted-local` 首次仍完整校验，后续核对文件标识、大小、最后写入时间、文件系统变更时间和三处采样，全部吻合才复用摘要（支持 Windows NTFS/ReFS、Linux 本地文件系统及 macOS / Apple M 系列本地 APFS/HFS 卷）。`probe_edit_media` 和 `align_edit_timeline` 优先进程内直读并复用共享 `~/.minimax-design/source-cache`（含原片摘要、色彩结果、媒体规格与帧表，可通过 `MINIMAX_SOURCE_CACHE` 指定同卷目录），`read_batch` 与本机只读通道默认支持最多 6 路并发，只读时间轴排布不再被后台渲染锁阻塞。旧 `source-*.json` 和旧帧表仍可读取。
- **多段原片单次组接（Smart-Cut + HEVC 默认）。** `assemble`（MCP 工具 `assemble_edit_video`）读取 JSON 剪辑清单（顶层数组或 `{"clips": [...]}`，每项写 `source`、`start_frame`、`end_frame`（左闭右开）和可选 `video_stream`）：
  - **无像素修改（无 ASS 字幕、无改帧率且未指定 `--no-smart-cut`）且同编码同规格时**：自动启用 **GOP 边界 Smart-Cut**——通过 PyAV 精准提取各段 IDR 关键帧表，未切开的完整 GOP 100% 走 `-c copy` 比特无损直拷，仅重编非关键帧切点旁 1–3 秒半个 GOP，并逐帧解码校验总帧数，异常自动无缝回退全图渲染；
  - **有字幕/滤镜或跨规格时**：在单次 FFmpeg `filter_complex` 中前置 `setparams` 防 FFmpeg 7 未标色域偏色、保持 `yuv420p`（`master` 档 10-bit 源保 `yuv420p10le`/`p010le`）完成裁切、拼接、可选透明 2× 超采样 ASS 烧录与源码率自适应 AAC 混流，默认输出 **`HEVC (hvc1)`**（支持 `--codec h264|auto`）。严禁多代接力重编，亦禁止用 Python 逐帧 RGB `rawvideo` 管道灌流。
- **帕累托硬件选路与无 GPU 纯 CPU 优化（`SCHEMA = 5`）。** 分段、多段组接、拼接差异段、代理和全片字幕烧录默认 `--encoder auto --codec hevc`。首次遇到该类任务时，在有 GPU 的设备上实测 CPU（`libx265`/`libx264`）与全平台硬件路线（Windows/Linux 自动覆盖 NVIDIA `hevc_nvenc`/`h264_nvenc` + CUDA、Intel `hevc_qsv`/`h264_qsv`、AMD `hevc_amf`/`h264_amf` 与 Linux VA-API；macOS 自动覆盖 `hevc_videotoolbox`/`h264_videotoolbox`），所有硬件路线须通过帧对齐无偏色 `SSIM`/`PSNR` 下限与 **`1.45×` 体积膨胀硬门禁**，再按 **50% 体积效率 + 30% 阻尼速度 + 20% 画质** 帕累托综合得分选路（彻底杜绝快而肿的核显胜出）。在无 GPU 的云端纯 CPU 容器中 0ms 直接跳过硬件探测，并按核数自动为小核容器（`≤6` 核）选用 `libx265 -preset fast` + `pools` 限流（大核/本机用 `medium` 换取更高 VMAF/PSNR）。`concat` 原生支持 HEVC 与 H.264 锚点流复制及 `hevc_mp4toannexb` / `h264_mp4toannexb` 无重编接缝拼接。
- **换轨**使用从同版工程确认的画面和从原声轨、特效、BGM 合成的完整混音。保留视频流、可封装的软字幕与章节，混音补静音或裁至画面时长，输出 AAC。修改画面剪点时先更新画面和时间线。软字幕在匹配的 MP4 中可直接添加，例如 `ffmpeg -i picture.mp4 -i dialogue.srt -map 0:v -map 0:a? -map 1:s -c copy -c:s mov_text output.mp4`。已有其他字幕需要保留时也显式映射其流索引。
- **短片与长片。** 硬编码的初始化也计入总耗时。批量导出大量很短的区间前，可在实际素材上用 `--encoder libx264` 对照 `auto`。软件编码按进程可用逻辑核数配置线程，线程数进入分段缓存键。MCP 同时处理最多两项媒体编辑。同一输出或同一确认回执串行。首次遇到同一编码环境时只有一个进程短测，其他请求可用 CPU 路线继续。精确抽多帧时，PNG 输出编码按请求帧数与可用核数取较小值。单张叠层图片只需解码一次。
- **仅本地组接的片段。** `segment --no-faststart` 将 MP4 索引留在文件尾，省去末尾移动整段数据的工作。默认分段、观看代理和最终换轨成片都把索引放在文件头，方便边下载边播放。两种分段布局分别缓存。缓存与导出各有独立文件内容，可单独修改或删除。Windows 的 Python 3.12 及以上在新片段写入缓存时调用系统文件复制接口。
- **内存与磁盘。** 解码建表时以连续的 64 位整数保存帧时间戳，大约每帧 8 字节，落盘时再进行差分压缩。批量提取的高分辨率 PNG 会增加 FFmpeg 的临时内存用量。把可重建的代理、时间戳索引和画面缓存登记在本集工程里，切集时按已确认的终版清单清理。
- **运行环境**可用 PATH 中的 FFmpeg，也可通过 `FFMPEG_BINARY` 指定可执行文件，或使用已安装的 Python 包 `imageio-ffmpeg`。读取元数据和按画面时长换轨使用 ffprobe（可设置 `FFPROBE_BINARY`，也可与 FFmpeg 同目录）或 Python 包 PyAV。纯元数据读取在两个命令都不可用时也可直接使用 PyAV。脚本只在输出目录写成品和临时文件。登记单个缓存条目时，从本集缓存目录选择实际生成的对应 MP4。

## 对白与 BGM 的时间轴

- `extract_edit_dialogue` 需要本地 faster-whisper 模型目录和机器转写缓存目录。传 `script` 读取分镜或剧本 Markdown 里的已写对白。分镜的秒点给匹配限定优先范围，对不上时查看差异，成片时间使用实际录音中的词时间。已识别的原声草稿与稿件比对分别保存，改稿不触发同一份音频重新识别。
- `align_edit_timeline` 可直接读取本工程已有字幕。传 `reference_project` 可从核准的旧版时间回到原片时间，再对齐新版的入点、出点和落点。只有一条独立导出的原速片段时，用 `match_edit_clip` 定位一段唯一、可验证的原声；它的 `receipt` 可作为 `matched_receipt` 使用，同时传原片的 `matched_source` ID。若声音重混或原片对不上，改用可靠的工程剪点。
- 对齐 BGM 时，`tracks` 选择 `bgm` 或 `both`。用 `follow-picture` 将各音乐位置随留用画面平移，用 `continuous` 让同一音乐铺轨贯穿拼接。相同歌曲、音轨和增益的连续区间可合并，删除只属于两个预览片段边缘的淡变。手工标注的实际淡变及跨曲重叠继续保留。输出中的 `fades_before_trim` 用音乐原文件的秒数，先在音乐源应用这些淡变，再按该条目的 `in`、`out` 裁剪，避免在半截淡变处重新从静音起步。结果另存为 JSON，审阅后作为新版工程的剪辑决定。
- `burn_subtitles.py` 一次完成整段 ASS 烧录和原音轨流复制，使用当前媒体的色彩标签。整段及分段 ASS 烧录都会在两倍像素网格排字，按面积缩回原尺寸，再直接编码。高质量编码参数随实际选用的 CPU 或 GPU 路线应用。双语行各自居中时，使用居中对齐和相同的中心横坐标。用 `subtitle_review.py` 批量抽边界帧和核对输出画面及音频包。需要 PyAV 和 Pillow。取片段原声定位时需要 NumPy。宿主自己的 Python 缺少可选媒体库时，插件会检查 PATH 里的 Python，也可用 `MINIMAX_MEDIA_PYTHON` 指定。纯时间轴重排使用现有项目与字幕，不调用识别模型。

```text
python scripts/transcribe_dialogue.py "original.mp4" --model "local-model" --cache "cache/dialogue" --script "storyboard.md"
python scripts/dialogue_timeline.py "edit-project.json" --from-project "approved/edit-project.json"
python scripts/locate_source_clip.py "original.mp4" "selected clip.mp4" --receipt "clip-match.json"
python scripts/music_timeline.py "edit-project.json" --from-project "approved/edit-project.json" --mode continuous
python scripts/burn_subtitles.py "original.mp4" "dialogue.ass" "exports/subtitled.mp4"
python scripts/subtitle_review.py "original.mp4" "review.png" --export "exports/subtitled.mp4" --ass "dialogue.ass"
```

### 独立音乐音符

给 `export_edit_subtitles` 或 `approve_subtitle_export` 传入 `music_icon`。例如，下面的音符显示两次，不添加曲名。默认使用插件内置的白色圆描边音符。可通过 `path` 改用项目确定的透明 PNG（绝对路径）。同一张图只解码一次。

```json
{"intervals":[[1.5,3.2],[4.0,6.1]],"x":28,"lyric_center_y":45}
```

时间相对成片的播放起点，每个时段包含开始时刻，在结束时刻消失。坐标从成片左上角起算，以最终画面像素计。缺省 `width` 时，整个 PNG 图框按 1080p 画高以 32 像素为基准等比缩放。使用 `lyric_center_y` 时，图框对齐歌词中心后，再按 1080p 画高以 4 像素为基准上移。透明留边会随图缩放。绝对定位用 `y` 代替 `lyric_center_y`，可指定 `width` 保持旧工程尺寸。将配乐、音符各自的源和时间登记在工程内。审批回执会记录音符图和时段，烧录前复核图片哈希。命令行可用 `--music-icon` 传上面的 JSON。
