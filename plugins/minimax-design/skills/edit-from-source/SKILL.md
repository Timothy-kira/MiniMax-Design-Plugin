---
name: edit-from-source
description: 视觉无损高画质本地工程剪辑（零波形图纯结构化声音/人声VAD/气口/静音切点检视 inspect_edit_audio、VLM 原尺寸镜头与细节检视 inspect_edit_media、混合编码零损 Smart-Cut 与防多代衰减的 assemble_edit_video、零配置硬件加速 Whisper 与中英光学居中字幕）、互动式短剧剪辑、开放式音效/BGM 库（studio_audio）与类 Git 成片账本（studio_deliverable）。
---

# 本地高画质剪辑与成片账本

## Agent 1-Call 核心工具决策表（严禁手写波形图与多代重编）

| 任务意图 | 首选单次调用 MCP 工具 | 无 MCP 沙箱自举 CLI（`scripts/edit_cli.py`） |
| --- | --- | --- |
| **查人声起止、气口呼吸声、动作音效、静音下刀点** | `inspect_edit_audio(source=...)` | `python "<技能目录>/scripts/edit_cli.py" audio "<路径或https>"` |
| **查镜头硬切点、局部动作/表情停稳帧、接缝体检** | `inspect_edit_media(source=..., view="shots"\|"range"\|"seams")` | `python "<技能目录>/scripts/edit_cli.py" inspect "<路径或https>" --view shots` |
| **Whisper 台词识别、逐词时间戳、直出 ASS/SRT** | `extract_edit_dialogue(source=..., output="...ass")` | `python "<技能目录>/scripts/edit_cli.py" transcribe "<路径或https>" --output "...ass"` |
| **帧级裁剪、去气口、混排异分辨率、叠音效/BGM、定格变速、一步烧字幕** | `assemble_edit_video(output=..., clips=[...], audio_events=[...], ass=...)` | `python "<技能目录>/scripts/edit_cli.py" assemble "<成片.mp4>" --clip "a.mp4:0..92"` |
| **烧录双语 ASS 字幕（中英全角标点自动光学居中）** | `export_edit_subtitles(source=..., ass=..., output=..., user_request=...)` | `python "<技能目录>/scripts/burn_subtitles.py" "<原片>" "<字幕.ass>" "<输出.mp4>"` |
| **区间去 BGM 或抹除局部人声杂音（保留环境声）** | `process_audio_bgm(mode="remove_bgm"\|"remove_vocals", ...)` | 见 `audio-separation` 技能 |

> **三条铁律（必守）**：
> 1. **声音绝不画图**：声音是一维时间序列，**严禁**手写 `matplotlib`/`PIL`/`numpy`/`ffmpeg showwavespic` 画波形图或频谱图再放大看刻度；一律调用 `inspect_edit_audio` 直接读取毫秒与帧号对齐的 `speech_spans`、`non_speech_events`（`breath_or_mouth` 气口 / `transient_sfx` 瞬态音效）与 `silence_valleys`（含对齐过零点与帧边界的 `best_cut_frame` / `best_cut_s`）。
> 2. **零多代画质衰减**：所有迭代（去抬眼、插镜头、换配乐、加字幕）始终以**原始母片**作为 `assemble_edit_video` 的 `clips` 输入一次性导出（可同时传入 `audio_events` 与 `ass` 一步到位），绝不把上一版预览 MP4 反复二次重编，亦禁止先导无声 MP4 再二次合音。
> 3. **全入口直吃 `https://` 与固定 `root_path` 收口**：全部工具原生支持本地绝对路径、`file://`、`https://` 远程附件链接（自动按 SHA-256 单次缓存至 `~/.minimax-design/cache/downloads/`）与 Studio Vault `ast-...` ID；正式成片通过 `studio_project(action="resolve_workspace")` 落盘至项目固定 `root_path`，勿散落在聊天临时目录。

---

- **转场选型与描述**（这一刀该不该用转场、判断层、四层技法卡与分屏变体）走 [cinematic-transitions](../cinematic-transitions/SKILL.md)；本技能负责剪点已定之后的检视、装配与成片。

## 标准剪辑与声音检视操作流

1. **看画面 + 听声音 + 自动持久化分镜切点（并发 1 回合摸清全貌）**：
   - `inspect_edit_media(source=..., view="shots")`：返回 `<40 行` 硬切镜头表与 `≤1536×1152`（`≥22px` 粗体帧码角标、0 散装 PNG）故事板，并**按视频内容指纹将 `cut_frames` 与 `shots` 自动持久化至 `~/.minimax-design/cache/edit/shot_index/`**（后续重查、跨会话或复制改名均 `<2ms` 直接复用，绝不重复解全片帧差；若需固化人工/VLM 精修切点，传 `cut_frames=[...], save_cuts=True` 即可永久覆盖复用，且 `probe_edit_media` 会直接附带 `cached_shots`）；
   - `inspect_edit_audio(source=...)`（加 `transcribe=True` 可同步附带逐词时间戳，加 `trim_silences=True` 可直出 `suggested_keep_clips`）：`<0.15s` 返回全片人声段、气口/瞬态音效与静音下刀帧。
2. **局部精修动作与表情切点**：
   - `inspect_edit_media(source=..., view="range", start_frame=..., end_frame=..., crop=[x0, y0, x1, y1])`：局部放大脸部/手部并同时返回该窗口的 `motion_summary.settled_spans` 与 10ms `audio_summary`。
3. **单次无损/视觉无损合片（`assemble_edit_video`）**：
   - **按镜号直接复用分镜切点**：`clips` 中除 `start_frame`/`end_frame` 外，可直接写 `{"source": ..., "shot": 0}` 或 `{"source": ..., "shots": [0, 3]}`（如一键剔除中段分镜 1、2，可选配 `trim_head_frames`/`trim_tail_frames` 微修首尾），底层直接读取已缓存的分镜切点表（CLI 支持 `--clip "a.mp4:shots0,3"`）。
   - **原生单次平滑遮幅/上下黑边动画（`letterbox`）**：需要静态电影黑边或按帧平滑推入/退出黑边 + 画面零缩放上下移位时，直接在顶层或单段 `clip` 传 `letterbox={"bar_px": 138, "shift_y_px": 138, "in_s": [4.67, 5.42], "out_s": [11.42, 12.17], "easing": "cosine"}`（或静态 `letterbox=138` / `{"ratio": "2.39:1"}`）。**严禁**手搓 FFmpeg 动态高度 `crop`、按帧 `drawbox`（FFmpeg 7 中二者宽高坐标仅在初始化 `t=NAN` 求值一次）或把视频切成几十个单帧片段。
   - 默认保留同步原声（`audio_mode="source"`，接缝 `5ms` 余弦微淡变防爆音），支持单帧定格（`{"source": ..., "freeze_frame": 36, "duration_s": 1.0}`）、变速（`"speed": 0.5..4.0`）、异分辨率自动适配（`fit="auto"`）及 `audio_events` 一步混入 SFX/BGM（设 `"duck_db": -6.0` 自动在对白处平滑压低配乐）。局部区间去 BGM/杂音用 `process_audio_bgm(mode="remove_bgm"|"remove_vocals", start=..., end=...)`，**绝不用整段分离/增强人声轨替换原本无配乐或静音的原声区间**。
   - **混合编码 GOP Smart-Cut + 嵌套配方自动展平 + 单段缓存**：同画幅时间线（即使混有 H.264 与 HEVC 素材）自动按主导编码执行关键帧 GOP `-c:v copy` **零损直拷**，仅编码非关键帧切口与少数异编码片段；若误传入上一轮预览 MP4，底层自动通过配方缓存展平回原始母片防止多代压损；微调 1 处切点时未改动段自动命中单段缓存 `0` 重编复用。
   - **全设备画质优先校准（`SCHEMA = 6`）**：覆盖 NVIDIA NVENC、Apple Silicon VideoToolbox、Intel QSV、AMD AMF、Linux VAAPI 与多核 CPU `libx265`/`libx264`，在 `1.45×` 防膨胀门禁内按**画质优先（55% PSNR/SSIM）**选路，并以时间线内**最高码率母片**锚定画质档位（防止低码率插片拉低全片清晰度）。
4. **交付前接缝验收**：
   - `inspect_edit_media(source=成片路径, view="seams", expected_frames=...)` 一次核验总帧数、`first_pts == 0`、恒定帧步长、音画同步与 `[cut-2..cut+1]` 接缝图。

---

## 零配置加速 Whisper 与双语字幕光学居中规范

- **零配置极速转写**：直接调用 `extract_edit_dialogue(source=...)`（`model` 与 `cache` 均无需手传：自动发现本机缓存的 `faster-whisper-medium`/`small`/`turbo` 或按需拉取，自动启用内置 `silero_vad_v6.onnx` 杜绝静音幻觉，自动选用 CUDA `float16` 或 Apple Silicon / 多物理核 CPU `int8` 并在常驻进程温热复用）。传入 `output=".../sub.ass"` 可直出标准双语底稿；需严格比对分镜台词时再走 `script=...` → `review_dialogue_draft` → `approve_dialogue_draft`。
- **双语 ASS 视觉居中与字号铁律**：
  - 新建 ASS 统一沿用 [默认字幕模板](assets/default-subtitles.ass) 的 **`PlayResX: 1920`、`PlayResY: 1080`** 坐标基准（切勿改成 `1280×720` 却照搬 1080p 的 `Fontsize: 45`，否则字号会放大 1.5 倍！），角色英文名保留原文不音译。
  - 中文字幕句末常规陈述句建议省略句号 `。` 与逗号 `，`；保留感叹号 `！`、问号 `？` 等全角标点时，`burn_subtitles.py` 与 `assemble_edit_video(ass=...)` 底层会自动注入透明全角光学补偿，彻底消除全角标点右侧空白将中文行向左推偏 `10–15px` 的视觉错位，确保上下中英双语墨迹中心严格对齐（`< 1px`）。

---

## 音效/BGM 库（`studio_audio`）、互动短剧（`interactive_drama_edit`）与成片账本（`studio_deliverable`）

- **开放剪辑音频库**：用 `studio_audio(action="search"|"register"|"import_folder", audio_role="sfx"|"bgm"|"ambience"|"voiceprint", ...)` 检索与归档音效、完整无损 BGM 与声纹（默认 `origin` 保护，绝不与 `audio-separation` 临时分轨混放）。
- **互动式短剧**：默认 `distribution="general"`（无字幕母带、`analyze_cuts` 门禁切点与声尾核查、`export_cues` HTML `LINES` JSON、`encode_media` 闭 GOP 门禁关键帧锁准）；仅发布小红书小工具时传 `distribution="xiaohongshu_minitool"` 启用 `< 10 MB` 优化与审计（详见 [互动式短剧指南](references/interactive-drama.md)）。
- **跨窗口成片账本、多代「源片的源片」全自动血缘挂接与定稿清理**：`assemble_edit_video`、`concat_edit_videos`、`export_edit_subtitles` 与 `process_audio_bgm` 每步自动持久化内容指纹级上游血缘（预嵌入上游祖先链）；工程切换或收尾时用 `studio_deliverable(action="pending"|"record_commit"|"lineage"|"defer"|"preview_finalize"|"finalize_and_clean")` 管理版本链——定稿时自动把跨多轮中间片追溯到的**最底层原始母片（“源片的源片”及精确帧区间）**补登记为受保护 `origin` 并写入 Studio Vault `lineage_edges`（即便中间过程片被安全清理，随时调 `studio_deliverable(action="lineage", ...)` 或 `studio_asset(action="lineage", asset=...)` 仍可完整查回全部祖父级源片与更上游设定图血缘）。
