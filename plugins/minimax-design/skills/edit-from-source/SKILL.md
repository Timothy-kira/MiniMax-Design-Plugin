---
name: edit-from-source
description: 视觉无损高画质本地工程剪辑、互动式短剧剪辑（无字幕母带、门禁切点、HTML 对白时码及可选小红书分发适配）、双语字幕烧录、音乐标识、开放式剪辑音效（SFX）/BGM 库（studio_audio）、剧集索引与类 Git 轻量成片账本及可重复挂起定稿清理（studio_deliverable）。
---

# 本地高画质剪辑与成片账本

每个剪辑工程沿用统一入口 `edit-project.json`（HEAD），完整提交历史自动收口至同目录 `.edit-ledger/ledger.json` 与共享 Studio Vault SQLite（不再平铺一堆 `edit-project-A..O.json`）。`edit-project.json` 保持 100% 兼容 `align_edit_timeline` 与既有工程。

## 跨窗口成片定稿与挂起协议（必查）

新开剧本、切换集数或开始新剪辑前，先调用 `studio_deliverable(action="pending", window_id=<当前会话ID>)`（也可直接从 `studio_script` / `studio_project(stats)` / `colab_overview` 附带的 `pending_final_sessions` 读取）：
- 若存在待定稿会话，温和列出候选成片、所占体积与已挂起次数（`deferred_count`），询问用户：
  1. **选定 1 个或多个终版成片并执行安全清理**（`preview_finalize` → 用户确认 `preview_id` 与原话 → `finalize_and_clean`，默认推荐 `policy="final_and_ledger_only"` 保留成片 + 轻量可还原账本 + 100% 共享母资产/SFX/BGM，回收废稿、中间文件与本轮独享一次性原片；也可选 `policy="keep_sources"`）；
  2. **这次先挂起（可无限次继续挂起）**：调用 `studio_deliverable(action="defer", session_id=..., window_id=..., note=...)`，**当前窗口后续不再重复打扰**，下次换新窗口/换 Agent 时再次提醒；
  3. **整轮作废清理**：`abandon_and_clean`。
- 已有历史目录（含 `edit-project-A..O.json` 与 `edit-project.json`）用 `studio_deliverable(action="import_edit_project", project_path=...)` 一步无损导入为连续 Git 提交链；每轮修改剪辑调用 `studio_deliverable(action="record_commit", session_id=..., message=..., output_path=..., quality_report=...)` 更新 HEAD 与轻量账本，随时 `log` / `diff` / `export_recipe`。

## 视觉无损高画质本地剪辑与导出（防暗中降质）

- **默认 `quality_mode="high"`（视觉无损档）**：所有本地渲染管线（`render_edit_segment` / `fast_media.py segment` / `assemble` / `concat_edit_videos` / `export_edit_subtitles` / `burn_approved_subtitles` / `trim_segment_to_edit_frames` / `concat_segments`）均默认走 `high` 视觉无损参数（`libx264 -preset medium -crf 14`、宽松防爆安全顶 + 2.0× VBV 缓冲、NVENC 满血 AQ/Lookahead/Multipass、macOS VideoToolbox `-q:v 88` 无冲突码率封顶、单声道 192k / 立体声 320k AAC），按需可显式切 `quality_mode="master"`（`crf 11` 无上限、10-bit 源保留 `yuv420p10le` High10）或 `quality_mode="balanced"`（体积友好档）。
- **内置 SSIM/PSNR 画质门禁（`SCHEMA = 4`）**：自动硬件编码校准不再只看速度——硬件路由必须同时通过相对 `libx264` 的 SSIM / PSNR / 码率防塌陷门禁，否则自动标为 `quality_rejected` 淘汰，杜绝核显等低质硬件编码器暗中胜出。
- **透明 2× 超采样字幕层叠加**：烧录 ASS 字幕时仅对透明 2× RGBA 字幕层做超采样反走样与 `unpremultiply` 后以 `overlay=0:0:format=yuv420:alpha=straight` 合成，**字幕区域以外的原视频像素 100% 逐比特无损（PSNR = ∞）**，且全链路 `setparams` 透传 BT.709 / 源色彩标签。
- **验收 `quality_report`**：每次导出自动返回 `quality_report`（`quality_mode`、`encoder`、`route`、`source_bitrate_bps`、`output_bitrate_bps`、`bitrate_ratio`、`pix_fmt`、`color_tags` 与告警），并将其随提交写入类 Git 剪辑账本。
- **原生 YUV420P 管线与精确探针**：找剪点或核对规格先用 `probe_edit_media` 读取真实 `fps`、`nb_frames`、`is_vfr` 与 `bit_rate`；常规裁剪拼接优先用 `fast_media.py assemble` 或 `concat_edit_videos`（参数兼容时零重编码流复制，不兼容时仅重编码差异段），绝不在常规剪辑中用 Python 逐帧转 RGB 管道灌流。只改声音时用 `remux-audio` 流复制画面。

## 导出原画截图

- 用 `export_video_screenshots` 传入原片与输出目录绝对路径。用户已给准确帧号用 `frames`（从 0 起算）；给出约某秒时先传 `times` 获取 ±0.2 秒候选与单张编号总览图 `contact_sheet`，确认后再用 `frames` 导出原尺寸无损 PNG（默认 8 位，需 16 位时传 `bit_depth=16`）。

## 开放式剪辑用音效（SFX）、BGM、环境底噪与声纹库（`studio_audio`）

> 严格针对**剪辑用音效与音乐素材**（如动耳朵、眨眼、亲嘴、键盘、心跳、烟花、无损 BGM、环境底噪、角色声纹），**绝不与 `audio-separation` 临时分离分轨混杂**。入库默认受保护（`asset_tier="origin"`），定稿清理 100% 防误删。

- **开放可扩展 SFX 分类与触发动作检索**：调用 `studio_audio(action="register", audio_role="sfx", path=..., sfx_category=..., trigger_actions=["动耳朵", "弹耳朵", ...])` 或 `studio_audio(action="import_folder", folder_path=..., audio_role="sfx")` 随时导入任意新音效包（绝无封闭分类限制，自动读取旁侧 `音效来源.txt` 提取作者/URL/CC0 或 CC-BY 协议，并自动探针补全精确时长、采样率与无损规格）。剪辑找音直接用 `studio_audio(action="search", audio_role="sfx", trigger_action="动耳朵"|"亲嘴"|"键盘"|"心跳", max_duration_s=...)`。
- **BGM 多版本聚合、试听防呆与高潮标点**：同一首歌的试听版、完整版与无损 FLAC 登记为 `audio_role="bgm"` 后自动聚合在同一 `asset_id` 下，自动把 **完整无损版** 设为当前版本，误选 `preview_clip` 时主动预警；用 `add_cue` 记录前奏/副歌/高潮/进拍秒点，用 `check_reuse` 跨剧本防撞歌，用 `bind_theme` 绑定角色主题曲或场景默认环境底噪。
- **兼容既有 `edit-audio-library.json`**：用 `studio_audio(action="import_legacy", index_path=...)` 一键导入既有目录库；旧 `upsert_audio_assets` / `find_audio_assets` 仍完整可用并自动双向镜像入 Vault。

## 原片对白、配乐与双语字幕对齐

- 新建 ASS 复制[默认字幕模板](assets/default-subtitles.ass)（横屏 1920×1080 基准：中文 Microsoft YaHei 45、英文 Segoe UI 33、顶部歌词 Segoe UI 39，描边 1.25px），角色人名一律保留原文不音译。
- 已有核准字幕或旧工程时，用 `align_edit_timeline` 重新计算字幕与 BGM 落点；缺少时间时调用 `extract_edit_dialogue` → `review_dialogue_draft` → `approve_dialogue_draft`。独立原速片段定位用 `match_edit_clip`。
- 直接加字幕用 `export_edit_subtitles`（带用户原话），逐项审阅后用 `approve_subtitle_export` + `burn_approved_subtitles`（均流复制原声音轨，支持 `music_icon` 白色圆描边小音符，并用 `subtitle_review.py` 在成片尺寸验收）。

## 互动式短剧剪辑（无字幕母带、门禁切点与可选平台分发）

互动式短剧的核心在**帧精确剪辑点与无字幕时间轴**（详细规范见 [互动式短剧指南](references/interactive-drama.md)），统一通过 `interactive_drama_edit` 工具驱动：

- **通用互动剧核心（默认 `distribution="general"`，无平台体积硬限）**：
  - **跳过字幕烧录**：保持成片画面 100% 干净无字，字幕改由 HTML/CSS 浮层渲染；用 `interactive_drama_edit(action="export_cues", captions=..., source=...)` 从核准对白导出 `LINES` JSON（自动 `-0.05s` 提前入画、`+0.35s` 尾留白、严格钳制在下一镜头硬切点前、保留英文人名与 `心声` 标记）。
  - **门禁切点与声尾核查**：用 `action="analyze_cuts"` 提取真实 PTS 硬切点与推荐门禁对 `(gate_at = cut-1, jump_to = cut)`，审计定帧后 `TAIL_SEC`（默认 `0.5s`）音频包络避免撞入下一句人声，并可导出门禁帧原画 PNG 标定画面内可点热点包围盒。
  - **闭 GOP 门禁关键帧锁准**：用 `action="encode_media", gate_jump_frames=[...]` 强制将全部 `jump_to` 帧锁定为闭 GOP IDR 关键帧，消除点击继续后的回溯解码卡顿，同时延续高画质标准（不套用 10 MB 压缩上限）。
- **仅小红书小工具分发时启用 `distribution="xiaohongshu_minitool"`**：
  - 仅在明确发布至小红书小工具时才传入 `distribution="xiaohongshu_minitool"`，使用 `action="optimize_package"` 与 `action="audit_package"` 执行 `< 10 MB` 严控压缩（支持 HEVC `hvc1` Main 8-bit 闭 GOP 与 H.264 High，含真实 VMAF/SSIM/PSNR 验收）、按 CSS 字重精确字体子集化、灯箱图 WebP 优化、安全去注释精简、`ZIP_STORED`/`DEFLATE-9` 打包，以及小红书离线零网络 + Chrome 61 CSS 合规体检。

## 剧集索引与旧清理工具兼容

- 在剧集目录维护 `edit-series.json`（`upsert_series_episode` / `series_index`），可用 `studio_project(action="scan", root_path=...)` 同步入 Studio Vault 的 `scripts` 层级。
- 新项目优先使用 `studio_deliverable` 类 Git 账本与可重复挂起清理；既有单集/剧集清理工具 `episode_cleanup` / `series_cleanup` 仍保留兼容。
