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

## 视觉无损高画质本地剪辑与导出（HEVC 默认 + Smart-Cut + 防偏色防膨胀）

- **严禁多代接力重编（单一原片清单原则）**：多段剪辑迭代（如段1+2 → +段3 → +段4 → +夜洞 → +水母）绝不把上一次导出的 MP4 当输入再压一遍；始终在 `edit-project.json` / `assemble_edit_video` 中维护原片精确区间清单，每版均从**原始原片一次性导出**。
- **默认 `codec="hevc"`（`hvc1`）+ 源码率自适应 `quality_mode="high"`**：
  - 全部本地渲染与字幕烧录管线（`assemble_edit_video` / `render_edit_segment` / `concat_edit_videos` / `export_edit_subtitles` / `burn_approved_subtitles` / `trim_segment_to_edit_frames` / `concat_segments`）均默认输出全端兼容 **`HEVC (hvc1)`**（显式可切 `codec="h264"` 或 `codec="auto"` 跟随原片编码）；
  - `quality_mode="high"` 采用源码率自适应（按 `bpp` 分档）：低码率 AI / 网源（`≤ 3 Mbps` @ 720p）自动收敛至 `hevc_nvenc CQ 23` / `libx265 CRF 20`（实测 VMAF `99.1–99.5` 肉眼零差，彻底消除 5×–9× 伪细节体积膨胀）；高码率相机实拍源（`> 15 Mbps`）保持 `CQ 17` / `CRF 16` 绝不压损；`quality_mode="master"` 保留无上限归档级与 10-bit 透传。
- **关键帧边界 Smart-Cut + HEVC/H.264 通用流复制（零损十倍速）**：
  - 纯裁剪、删中段（如去低头/去残影）与多段拼接（无字幕/滤镜修改像素）优先走 `assemble_edit_video`（自动启用 GOP 边界 Smart-Cut：未切开的完整 GOP 100% `-c copy` 比特无损直拷，仅重编切点旁 1–3 秒半个 GOP，并逐帧解码校验总帧数）或 `concat_edit_videos`（原生支持 `hevc_mp4toannexb` 与 `h264_mp4toannexb` 零重编拼接）；无论本机 GPU 还是云端纯 CPU 沙箱，均能 2–4 秒出片且体积 ≈ `1.0–1.15×` 原片。
- **帕累托多目标校准 + 云端纯 CPU 一等优化（`SCHEMA = 5`）**：
  - 废除唯速度排名：硬件路线必须同时通过帧对齐无偏色 `SSIM` / `PSNR` 门禁与 **`1.45×` 体积膨胀硬门禁**（自动淘汰 AMD 核显等快而肿 7×–16× 的路线），并按 **50% 体积效率 + 30% 阻尼速度 + 20% 画质** 帕累托综合选路；
  - 云端无 GPU 纯 CPU 容器 0ms 跳过无效硬编探测，并按核数自适应 `libx265`（`no-sao + aq-mode=3 + pools`；大核 `medium` / 受限 `≤6` 核容器 `fast`）。
- **FFmpeg 7 未标色域防偏色 + 透明 2× 超采样字幕层 + 音频防膨胀**：
  - 全链路前置 `setparams=...` 元数据透传（杜绝未标色域 AI 原片触发错误的 BT.601→BT.709 亮度/色偏转换）；烧录 ASS 字幕保持字幕区外像素 100% 比特无损（PSNR = ∞）与原音轨 `-c:a copy`；需重编音频时按源码率智能定档（不把 128k 源盲升 320k）；每次导出返回 `quality_report`（含 `codec`、`environment`、`smart_cut_copied_ratio` 与双向码率异常预警）。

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
