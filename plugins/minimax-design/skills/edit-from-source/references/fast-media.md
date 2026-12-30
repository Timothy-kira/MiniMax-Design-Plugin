# 本地媒体与自举 CLI 参考

## 1. 首选 MCP 与全环境自举 `edit_cli.py`

检视画面用 **`inspect_edit_media`**，检视声音/人声/气口/静音切点用 **`inspect_edit_audio`**，台词识别用 **`extract_edit_dialogue`**，帧精确裁剪与原声同步合片用 **`assemble_edit_video`**。所有入口均原生支持**本地绝对路径、`file://`、`https://` 远程链接（SHA-256 单次缓存于 `~/.minimax-design/cache/downloads/`）与 Studio Vault `ast-...` ID**。

在未挂载 MCP 连接器、或处于豆包工作独立技能目录 / 沙箱环境中时，直接运行自包含的 `scripts/edit_cli.py`（无需依赖上层插件根目录即可独立执行 `probe`、`audio`、`transcribe`、`inspect`、`assemble`）：

```text
python -X utf8 -B "<技能目录>/scripts/edit_cli.py" audio "<路径或https链接>" [--transcribe] [--trim-silences]
python -X utf8 -B "<技能目录>/scripts/edit_cli.py" transcribe "<路径或https链接>" --output "C:/out/subtitles.ass"
python -X utf8 -B "<技能目录>/scripts/edit_cli.py" inspect "<路径或https链接>" --view shots
python -X utf8 -B "<技能目录>/scripts/edit_cli.py" inspect "<路径或https链接>" --view range --start-frame 168 --end-frame 222 --crop 0.45,0.02,0.95,0.50
python -X utf8 -B "<技能目录>/scripts/edit_cli.py" assemble "C:/out/final.mp4" --clip "a.mp4:0..92" --clip "b.mp4:41..309"
python -X utf8 -B "<技能目录>/scripts/edit_cli.py" assemble "C:/out/final.mp4" --clips @assemble-plan.json
python -X utf8 -B "<技能目录>/scripts/edit_cli.py" inspect "C:/out/final.mp4" --view seams
```

## 2. 零压损与画质优先管线要点

- **混合编码 GOP Smart-Cut（0% 画质损失）**：`assemble_edit_video` 在无全片像素变形或烧字时，自动按主导编码对未切开的完整 GOP（`≥ 24` 帧）执行 `-c:v copy` 比特无损直拷（即使时间线混有 H.264 与 HEVC 素材，多数派母片仍 0% 损失直拷，仅重编异编码插片与非关键帧切口）。
- **防多代级联重编（自动配方展平）**：始终从原始母片一步合片（可同时传 `audio_events` 混配乐与 `ass` 烧双语字幕）；即便传入了上一版由 `assemble_edit_video` 导出的预览 MP4，底层也会自动查 `~/.minimax-design/cache/recipes/` 展平回原始母片，杜绝二代/三代重压画质劣化。
- **全平台画质优先硬件校准（`SCHEMA = 6`）**：覆盖 NVIDIA `hevc_nvenc`/`h264_nvenc`、Apple Silicon `hevc_videotoolbox`/`h264_videotoolbox`、Intel QSV、AMD AMF、Linux VAAPI 与 CPU `libx265`/`libx264`；以时间线内**最高码率片段**设定质量基准，并在 `1.45×` 防膨胀门禁内按 **55% 画质（PSNR/SSIM）+ 30% 阻尼速度 + 15% 单向防膨胀** 选路（绝不奖励压低码率抹细节的编码器）。
- **双语 ASS 光学居中与 2× 超采样透明合成**：新建 ASS 固定使用 `PlayResX: 1920, PlayResY: 1080`；烧录时自动对字幕区外像素保持 100% 原值，并对句末含全角标点（`！`/`？`/`。`/`，`）的居中中文行注入透明全角光学补偿，保证中英双语行视觉中心严格对齐。
- **原画截图与时间轴复用**：精确抽原尺寸无损截图用 `export_video_screenshots`；旧工程重剪后平移已核准字幕与连续 BGM 用 `align_edit_timeline`（及 `match_edit_clip`）。
