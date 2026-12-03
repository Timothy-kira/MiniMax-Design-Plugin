# 本地媒体工具

在技能目录运行，源文件和时间从本版 `edit-project.json` 读取。示例中的时间为秒，画面从第 0 帧起算。

```text
python scripts/fast_media.py metadata "source.mp4"
python scripts/fast_media.py frames "source.mp4" "previews/cut-03" 306 314 319 320 321 --width 1280
python scripts/fast_media.py frames "source.mp4" "previews/late" 7200 14399 --index "cache/timestamps"
python scripts/fast_media.py overview "source.mp4" "previews/timeline" --count 12
python scripts/fast_media.py proxy "source.mp4" "previews/working-copy.mp4"
python scripts/fast_media.py segment "source.mp4" "picture/03.mp4" --start 12 --duration 3.5 --cache "cache/picture"
python scripts/fast_media.py segment "source.mp4" "picture/03-titles.mp4" --start 12 --duration 3.5 --ass "cut-03.ass" --cues "credits.json" --fps 24000/1001
python scripts/fast_media.py remux-audio "picture-lock.mp4" "final-mix.wav" "exports/edit-D.mp4"
```

- **精确帧号。** 短片和单次检查默认按呈现顺序从头解码，输出缩略图默认宽 640 像素。多次审读长片时，可指定同一项目的 `--index` 目录。首轮先检查普通 MP4 中的逐行 H.264：零起点、每个 AVC 样本一幅图、无重排、丢弃、参数变更，且全程 PTS、DTS、时长和样本计数吻合时，直接从样本时间建立索引。需要 PyAV 支持包元数据。其他时间线（包括 B 帧、变帧率、预卷编辑和非零起点）仍逐帧解码建表。再次使用时按源指纹与 FFmpeg 构建复用差分压缩的时间戳索引，临近帧合并读取。索引不支持、时间戳重叠或 seek 找不到指定 PTS 时回退到顺序解码。启动时间、首次建表、读取完整源文件和存储速度均影响总耗时。对既有工程仍按零基帧号解释。
- **先看全片。** `overview` 将首条视频流按时长等分，每段中点取一张缩略图（最多 64 张），产生 `overview.jpg`、独立 JPEG 和 `timeline.json`；清单记录的是请求的时间，用于导航。只有一两次定位时可直接阅读此图，需确认准确剪点再按帧号提取。`proxy` 另存有声轨的小体积 SDR 观看副本；保留原音轨数量。最终裁剪及色彩判断仍指向原片。
- **图片叠层**使用如下 JSON 数组。路径相对清单，每条的时间相对待渲染区间。位置原点是画面左上角，淡入淡出时长以秒计，`--fps` 使用该画面的实际节奏。图层依数组顺序叠在 ASS 上方。变帧率片的逐帧定制动画按源 PTS 另行处理。

```json
[
  {"path":"lyrics/line-01.png","start":0.4,"end":2.8,"fade_in":0.12,"fade_out":0.15,"x":24,"y":12}
]
```

- **分段**输出无声 H.264 画面，以便单独更新音乐或对白。开启 `--cache` 后，会核对完整源文件和叠层内容指纹、时间、输出参数及 FFmpeg 构建。命中时直接取用文件。依赖系统字体的 ASS 区间每次重新绘制。合并相同编码参数的画面片段时可以使用 FFmpeg concat demuxer 流复制，并以工程决定重组同期声。
- **大文件指纹。** `frames --index` 和 `segment --cache` 默认使用 `--fingerprint strict`，每次完整计算 SHA-256。只在可控本地磁盘的普通改稿中，可显式选择 `--fingerprint trusted-local`。首次仍完整校验；后续核对文件标识、大小、最后写入时间、文件系统变更时间和三处采样，全部吻合才复用上次完整摘要。Windows 读取打开文件的 ChangeTime。普通编辑即使还原 mtime 也会触发重新计算。缺少文件标识或变更时间时仍完整读取；网络盘、可伪造元数据的环境及最终严格复核使用 strict。临时预览索引和 `source-*.json` 可按工程清理。
- **编码器**默认 `--encoder auto`。Windows/Linux 尝试 NVENC、QSV、AMF，再用 libx264。macOS 尝试 VideoToolbox，再用 libx264。首次实际渲染同时验证该编码器是否支持源画面、滤镜和尺寸，失败会尝试下一候选，省去每段独立的试编码进程。输出 JSON 包含所用编码器及此前失败的原因。需要固定软件输出时指定 `--encoder libx264`。判断提速时在同一原片区间对比总耗时、文件大小、画质及同步。
- **换轨**使用从同版工程确认的画面和从原声轨、特效、BGM 合成的完整混音。保留视频流、可封装的软字幕与章节，混音补静音或裁至画面时长，输出 AAC。修改画面剪点时先更新画面和时间线。软字幕在匹配的 MP4 中可直接添加，例如 `ffmpeg -i picture.mp4 -i dialogue.srt -map 0:v -map 0:a? -map 1:s -c copy -c:s mov_text output.mp4`。已有其他字幕需要保留时也显式映射其流索引。
- **短片与长片。** 硬编码的初始化也计入总耗时。批量导出大量很短的区间前，可在实际素材上用 `--encoder libx264` 对照 `auto`。软件编码按进程可用逻辑核数配置线程；线程数进入分段缓存键。精确抽多帧时，PNG 输出编码按请求帧数与可用核数取较小值。单张叠层图片只需解码一次。
- **仅本地组接的片段。** `segment --no-faststart` 将 MP4 索引留在文件尾，省去末尾移动整段数据的工作。默认分段、观看代理和最终换轨成片都把索引放在文件头，方便边下载边播放。两种分段布局分别缓存。缓存与导出各有独立文件内容，可单独修改或删除。Windows 的 Python 3.12 及以上在新片段写入缓存时调用系统文件复制接口。
- **内存与磁盘。** 解码建表时以连续的 64 位整数保存帧时间戳，大约每帧 8 字节，落盘时再进行差分压缩。批量提取的高分辨率 PNG 会增加 FFmpeg 的临时内存用量。把可重建的代理、时间戳索引和画面缓存登记在本集工程里，切集时按已确认的终版清单清理。
- **运行环境**可用 PATH 中的 FFmpeg，也可通过 `FFMPEG_BINARY` 指定可执行文件，或使用已安装的 Python 包 `imageio-ffmpeg`。读取元数据和按画面时长换轨使用 ffprobe（可设置 `FFPROBE_BINARY`，也可与 FFmpeg 同目录）或 Python 包 PyAV。脚本只在输出目录写成品和临时文件。登记单个缓存条目时，从本集缓存目录选择实际生成的对应 MP4。
