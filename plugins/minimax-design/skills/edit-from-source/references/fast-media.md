# 本地媒体工具

在技能目录运行，源文件和时间从本版 `edit-project.json` 读取。示例中的时间为秒，画面从第 0 帧起算。

```text
python scripts/fast_media.py metadata "source.mp4"
python scripts/fast_media.py frames "source.mp4" "previews/cut-03" 306 314 319 320 321 --width 1280
python scripts/fast_media.py segment "source.mp4" "picture/03.mp4" --start 12 --duration 3.5 --cache "cache/picture"
python scripts/fast_media.py segment "source.mp4" "picture/03-titles.mp4" --start 12 --duration 3.5 --ass "cut-03.ass" --cues "credits.json" --fps 24000/1001
python scripts/fast_media.py remux-audio "picture-lock.mp4" "final-mix.wav" "exports/edit-D.mp4"
```

- **预览**使用原片解码顺序的帧号。一次请求会排序和去重。在较长素材中分别审阅几个相距很远的时间段，可先按源时间就近定位，再将局部连续候选帧放在一次解码中。判断变帧率剪点时核对 PTS。
- **图片叠层**使用如下 JSON 数组。路径相对清单，每条的时间相对待渲染区间。位置原点是画面左上角，淡入淡出时长以秒计，`--fps` 使用该画面的实际节奏。图层依数组顺序叠在 ASS 上方。变帧率片的逐帧定制动画按源 PTS 另行处理。

```json
[
  {"path":"lyrics/line-01.png","start":0.4,"end":2.8,"fade_in":0.12,"fade_out":0.15,"x":24,"y":12}
]
```

- **分段**输出无声 H.264 画面，以便单独更新音乐或对白。开启 `--cache` 后，会核对完整源文件和叠层内容指纹、时间、输出参数及 FFmpeg 构建。命中时直接取用文件。依赖系统字体的 ASS 区间每次重新绘制。合并相同编码参数的画面片段时可以使用 FFmpeg concat demuxer 流复制，并以工程决定重组同期声。
- **编码器**默认 `--encoder auto`。Windows/Linux 尝试 NVENC、QSV、AMF，再用 libx264。macOS 尝试 VideoToolbox，再用 libx264。小样试编码成功后才执行该段渲染，实际尺寸渲染失败后也可回退。输出 JSON 包含所用编码器及此前失败的原因。需要固定软件输出时指定 `--encoder libx264`。判断提速时在同一原片区间对比总耗时、文件大小、画质及同步。
- **换轨**使用从同版工程确认的画面和从原声轨、特效、BGM 合成的完整混音。保留视频流、可封装的软字幕与章节，混音补静音或裁至画面时长，输出 AAC。修改画面剪点时先更新画面和时间线。软字幕在匹配的 MP4 中可直接添加，例如 `ffmpeg -i picture.mp4 -i dialogue.srt -map 0:v -map 0:a? -map 1:s -c copy -c:s mov_text output.mp4`。已有其他字幕需要保留时也显式映射其流索引。
- **运行环境**可用 PATH 中的 FFmpeg，也可通过 `FFMPEG_BINARY` 指定可执行文件，或使用已安装的 Python 包 `imageio-ffmpeg`。读取元数据和按画面时长换轨使用 ffprobe（可设置 `FFPROBE_BINARY`，也可与 FFmpeg 同目录）或 Python 包 PyAV。脚本只在输出目录写成品和临时文件。登记单个缓存条目时，从本集缓存目录选择实际生成的对应 MP4。
