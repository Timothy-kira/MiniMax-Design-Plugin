# MiniMax Design Plugin

面向 **Antigravity**、**Codex**、**MiniMax Code** 与 **豆包工作** 的本地视频创作插件。创作和修改短剧剧本，准备角色与场景参考，编写包含运镜和人物表演的分镜提示词，按时长拆分试拍。可在 Colab 上用 MiniMax H3 或 ComfyUI 生成视频、管理模型卡和 LoRA，也可在本地剪辑原片、调整音轨和字幕，并在确认成片后自动清除中间产物。

本地素材支持按设备和日期扫描、去重导入，并绑定原片逐帧选剪点。混剪时，插件对已验证的 Pocket 4 原片自动判断 D-Log，并在拼接前逐段还原到 Rec.709。


## 更新日志（0.3.0）

- **ComfyUI 完整原生能力深度释放（缓存复用、实时预览、全节点参数与高速下载）**：
  - **稳定语义节点 ID 与跨轮 DAG 缓存保留**：`native_graph` 改用稳定语义 ID（`unet` / `clip` / `video_vae` / `audio_vae` / `lora_<hash>` / `ref_img_<i>` / `sampler` 等），热机复用默认保留 ComfyUI 节点执行缓存（不再误清未变动的参考图与文本编码，仅跨底模切换时按需 `/free unload_models=true`）；同时本地自动落盘每轮完整 ComfyUI API 图 `workflow-round-N.json`，方便随时复现或拖入本地 ComfyUI。
  - **采样实时预览、RFC 6455 完整 WebSocket 与系统遥测**：支持 `comfy_options.preview_method`（`latent2rgb` / `taesd` / `auto` / `none`），完整支持分片帧与 `ping/pong` 心跳、二进制预览帧实时落盘至 `preview-latest.jpg`（保留最近 8 帧快照），并持续向 `video_status` 汇报当前执行节点（`executing_node`）、缓存命中数与 `/system_stats` 显存/内存占用。
  - **显存与加速参数全开放 + 逐段独立全参数覆盖**：`comfy_options` 开放 `vram_mode`、`reserve_vram_gib`、`async_offload`、`cache_lru`、`fast`、`attention`、`weight_dtype`、`clip_device`、`vae_decode_tiled` 等启动与节点参数；支持最多 12 个 `takes`、`sweep` 参数网格扫描（2–16 组独立变体一次跑完）、13 种采样器与 8 种调度器、以及单段独立的 `audio_mode` / `loras` / `steps` / `sampler` / `scheduler` / `resolution` / `denoise` / `continue_from`（A/B 分支续拍）/ `guide_video`（外接视频续拍）/ `priority="front"`。
  - **12 路并发流式下载与流水线哈希**：远端权重拉取优先使用 `aria2c`，回退 12 路并行 Range 分片下载并边下边按顺序后台计算 SHA-256（跨主机跳转自动剥离 `HF_TOKEN` 防泄露，Token 仅走子进程环境变量绝不落盘）；`register_lora` 支持自动推断本地 LoRA 兼容变体及直接 HTTPS 链接注册。
- **模块化可自由组装的模型卡体系（支持 MAGI-2、自定义 ComfyUI 分叉与 GGUF 权重）**：
  - 新增 `register_component` / `list_components` / `unregister_component` / `compose_card` 与 `unregister_card` / `unregister_lora`：将模型卡拆分为可自由复用的 **权重（`weight`，支持 `.safetensors`/`.gguf`/`.pt`/`.ckpt`/`.bin`）**、**自定义节点包（`custom_node`，40 位 SHA 锁定白名单）**、**工作流图（`workflow`）** 与 **引擎（`engine`，支持自定义 ComfyUI fork `comfy_repository` 与启动参数）** 四类组件，一键拼装并运行第三方视频模型。
- **Colab 交互极致提效与稳定性全链路修复**：
  - **一步改参热换镜与实时队列控制**：新增 **`patch_video`**（一步克隆并局部改提示词/LoRA/分段参数或 480p→1080p 升格，原 VM 存活时自动热换镜复用）与 **`control_video_queue`**（运行中实时跳过当前段 `skip_segment`、删未跑段 `delete_segments` 或追加新段 `append_segments`）；支持跨卡/跨变体热换镜（`h3-r2v ↔ h3-r2v-1080` 零卸载复用）、`resume_video(allow_modified_plan=true)` 从 `review_pending` 改计划原地抢救、`review_timeout_seconds`（默认 1800s）失败兜底自动释放防过夜烧 CU、`attach_session` 挂接已有 Colab 会话及 `fallback_accounts` + `check_cu_before_start` 多账号容灾。
  - **彻底修复 3 项高频线上故障**：① 修复 Windows 下 `colab_accounts(action="verify")` 因 `uvw` 与嵌套 `CREATE_NO_WINDOW` 丢失管道输出导致 `whoami` 误报失败（实测直通）；② `cancel_video` 默认自动停掉绑定该作业的 Relax `stage_watch` 监听（`stop_watches=true`），不再因旧取消事件打断会话；③ `finish()` 增加本地资源池释放重试，`_auto_reconcile_stale_claims` 对已释放/终态租约立即零延迟校平，杜绝 VM 已释放但本地仍报 2/2 满槽阻塞新任务。
- **音频分离持久化分轨缓存（零重复推理）与视频导出画质修复**：
  - **快/高质量双档分轨持久化缓存**：`process_audio_bgm` 新增 `use_stem_cache=true`（默认开启，LRU 上限防膨）与 `reuse_stems_dir`；无论快速（UVR-MDX-NET）还是高质量三轨（Bandit-v2 + BS-RoFormer），同一源文件跑过全片或覆盖区间分轨后，后续任何子区间去音乐（如只去 `10s–25s`）、改增益或换 BGM 任务均直接按精确采样切片复用缓存分轨，**0 次重复 ML 推理、亚秒级完成**。
  - **彻底修复视频导出暗中降质**：升级硬件校准架构至 `SCHEMA = 3`，移除 AMD `h264_amf` 导致严重马赛克的 `-rc qvbr` 改用高质量 CQP（`qp_i 14/15, qp_p 15/16`），提升 `libx264`（CRF 14/16）、Apple `h264_videotoolbox`（`q:v 82/85`）、NVENC/QSV/VAAPI 画质档位与码率裕度，并统一 H3 裁剪/拼接导出为 256 kbps AAC 与显式 `yuv420p` + `bt709` 色彩标签。
- **macOS 零 Xcode CLT / 无头环境与 Windows 真正开箱即用安装器**：
  - `install.sh` 强制 `--python-preference only-managed` 并新增 `uv` GitHub Release 二进制压缩包回退；`install_hosts.py` 新增 `_git_usable()` 守卫，在未装 Xcode Command Line Tools 的 macOS 上永不触碰 `/usr/bin/git` 或 `/usr/bin/python3` 存根弹窗；macOS `.mcp.json` 自动写入绝对 `uv` 路径与 `--python-preference only-managed`；`--all-hosts` 遇到未装 `codex` CLI 时优雅跳过并正常安装 Antigravity / MiniMax Code；新增 Windows 一键引导脚本 **`install.ps1`**。

> 查看完整历史版本更新日志，请点击 **[完整更新日志（CHANGELOG.md）](CHANGELOG.md)**。

## 本地媒体原生 YUV420P 管线、全平台硬件加速与时间轴对齐

- 多段按精确帧区间裁剪、中段删帧、跨片拼接并一次合入音频或两倍超采样 ASS 字幕时，默认使用原生 YUV420P 滤镜管线 `fast_media.py assemble`（单次 FFmpeg `filter_complex` 保持 `yuv420p` 完成 `trim/concat/ass` 并校验成片总帧数与分辨率，避免常规剪辑走 Python 逐帧 RGB `rawvideo` 管道带来的色彩往返损耗与管道死锁）。
- 分段（`segment`）、多段组接（`assemble`）、代理（`proxy`）和字幕烧录（`burn_subtitles`）默认 `--encoder auto`：首次执行一类任务时，用本机 FFmpeg 实测所有可用路线并缓存最快结果（长片段 `>10s` 使用 240 帧 / 10 秒稳态样本，避免双显卡冷启动误判），硬件拒载时按实测顺序自动回退至次优路线或 CPU `libx264`。全平台自动覆盖：
  - **NVIDIA（Windows / Linux）**：`h264_nvenc`、`h264_nvenc -hwaccel cuda`
  - **Intel（Windows / Linux 核显与 Arc）**：`h264_qsv`（原生 `nv12` 输入面）、`h264_qsv -hwaccel qsv`、`h264_qsv -hwaccel d3d11va`（Windows）及 `h264_vaapi`（Linux）
  - **AMD（Windows / Linux）**：`h264_amf`、`h264_amf -hwaccel d3d11va`（Windows）及 `h264_vaapi`（Linux）
  - **Apple M 系列（macOS）**：`h264_videotoolbox`、`h264_videotoolbox -hwaccel videotoolbox`
  - **CPU 兜底**：`libx264`（按可用逻辑核数自动设线程）
- 插件可从剧本或分镜读取对白和预估时间窗，再以原声确定字幕落点。原片的识别与已核准的字幕时间独立保存，换字幕文案、摘取片段或重剪时直接复用。
- 用 `align_edit_timeline` 将已确认的对白与 BGM 时间对齐到新版剪点（`tracks="both"` 进程内共享文件指纹一次完成）。同一首歌连续拼接时移除接缝处的分段淡化。字幕可一次烧录并直拷原音轨（`export_edit_subtitles` / `burn_approved_subtitles` 均支持 600 秒长渲染超时），再批量抽取字幕边界供验收。[本地媒体工具用法](plugins/minimax-design/skills/edit-from-source/references/fast-media.md)
- 按日期导入原片时，用 `scan_device_media` 查看已挂载的相机、读卡器或素材目录各天的素材，再用 `import_device_media` 导入已选日期。指定设备名称时，按「设备/原片/日期」归档，并在「设备/剪辑」保存后续剪辑。重复内容复用已有文件，同名的不同片段分别保存。
- 粗剪时用 `preview_rough_cut` 给出大致入点和出点，每个点默认前后各取 0.2 秒的所有呈现帧。用户选定帧号后，用 `confirm_rough_cut` 输出本地 MP4 和绑定原片的剪辑工程，并清理本次选帧图片。已确认的 D-Log 原片可在预览时指定匹配的本地 LUT，导出自动沿用同一份 LUT。
- 用 `probe_edit_color` 核对已验证的 Pocket 4 录制模式。识别到指定固件的 D-Log 且本地官方 LUT 可用时，粗剪和 `render_edit_segment` 会自动还原至 Rec.709。混剪时先逐段渲染，再拼接并合入音轨。其他模式保持原色；已确认的其他对数录制模式可手动指定匹配 LUT。
- 用 `upsert_audio_assets` 和 `find_audio_assets` 管理共用的本地 BGM 与音效。按类别、作品名、作者或用途标签找到素材，核对源文件后放入本集工程。素材库只保存引用和来源记录。
- 本地加字幕时，`export_edit_subtitles` 读取已编校的 ASS，生成带字幕的新文件。需要记录用户对确切字幕字节的审核时，使用 `approve_subtitle_export` 和 `burn_approved_subtitles`。
- 分镜修改可用 `sync_markdown_storyboard` 核对母稿和现行分段的对应镜头，预览指定镜头的修改并同步写回。各段沿用自己的时间码和素材编号。

## 安装

需要 **Antigravity / Codex / MiniMax Code**（任一）、Python 3.11+ 和 uv。剧本、分镜、画布和本地剪辑可以直接使用。Relax Agent 是 Colab 生成与会话通知的配套插件。

- **Antigravity**：将 `plugins/minimax-design` 安装或同步到 `~/.gemini/config/plugins/minimax-design`（使用 `plugin.json` 与 `mcp_config.json`）。Windows 下可将 `mcp_config.json` 中本地服务的 `command` 设为无控制台 `uvw.exe`；后台监听与工作进程支持自动通过 WMI 脱离受限作业对象。插件可复用 Antigravity 安装的 Relax Agent。[Antigravity 本地插件](https://antigravity.google/docs/ide/plugins/)
- **Codex / 全宿主开箱即用安装**：macOS（含无图形界面 / 未安装 Xcode Command Line Tools / 无系统 `python3` / 无 `git` / 无 `uv`）或 Linux 直接执行 `sh install.sh`（或 `sh install.sh --all-hosts`）；Windows 直接执行 `.\install.ps1`（或 `.\install.ps1 --all-hosts`），也可在已有 Python 环境中执行 `python install.py`。引导脚本自动安装静态 `uv` 并拉取受管独立 Python 3.12（`--python-preference only-managed`），在无 `codex` CLI 时 `--all-hosts` 会优雅跳过 Codex 注册并正常安装 Antigravity 与 MiniMax Code。
- **MiniMax Code**：将 `plugins/minimax-design` 安装或同步到 `~/.minimax/plugins/minimax-design`（使用 `.minimax-plugin/plugin.json`、`servers.mcp.json` 与内置 `skills/`）。

一台机器上使用多个宿主时，在解压后的发布包根目录执行 `python install.py --all-hosts`。三种标准宿主共用一份版本化发布包，更新器只写各安装目录发生变化的文件，保留本机的启动配置，并复用现有 Codex 市场来源。重跑同一版时可直接跳过安装；用 `--dry-run` 查看计划。首次更新现有独立并行宿主时，用 `--parallel-launcher` 指向该宿主自己的 `.cmd` 启动器，后续更新会沿用已登记的路径并重新核对包指纹。升级已有旧版时，如果本机还没有对应的发布基线，可以用 `--previous` 指定解压后的上一版包根目录。

### 豆包工作

在豆包工作选择「本地电脑」。推荐采用 **个人私有插件 ZIP（插件卡片 + 全部 14 项技能）+ 2 个本机 STDIO 连接器（画布与本地计算）** 的方式接入，不再需要手动查找 `.user_skills` 目录：

#### 1. 部署本机运行时并生成豆包插件包

在仓库或解压后的发布包根目录运行：

```powershell
python install.py --doubao-work
```

安装器会在 `%LOCALAPPDATA%\MiniMaxDesign\installer\`（macOS / Linux 为 `~/.cache/MiniMaxDesign/installer/`）完成三件事：

1. 将固定路径的本地运行脚本同步到 `doubao-work\`；
2. 自动生成并校验符合豆包官方插件协议的个人插件包 **`minimax-design-doubao-plugin-v<版本>.zip`**（内含 `plugin.json`、`512×512` 图标与全部 14 项技能）；
3. 输出连接器配置回执 `doubao-work-connectors.json`（含 `plugin_zip` 路径、SHA-256 及两个 STDIO 连接器参数）。

> 如只需单独生成豆包插件包，可运行 `python install.py --doubao-plugin-zip [输出路径]`；也可直接从 [GitHub Releases](https://github.com/Timothy-kira/MiniMax-Design-Plugin/releases/latest) 下载对应版本的 `minimax-design-doubao-plugin-v<版本>.zip`。

#### 2. 上传个人私有插件 ZIP

打开「插件 · 技能 · 伙伴 → 插件 → 上传插件」，拖入生成的 **`minimax-design-doubao-plugin-v<版本>.zip`**。上传成功后，「插件」列表中会直接出现带图标的 **MiniMax Design** 私有插件卡片（仅自己可见），并随包启用全部 14 项创作与剪辑技能，无需在「我的技能」中逐个维护目录。

#### 3. 添加 2 个本机 STDIO 连接器

豆包 ZIP 插件协议中的 `mcp.json` 仅允许公网 HTTPS 远程服务、不支持本地 `stdio` 或 `127.0.0.1`，因此画布读写与本地视频计算通过自定义 STDIO 连接器接入（固定路径，只需填写一次）：

打开「插件 · 技能 · 伙伴 → 插件 → 添加 → 新建自定义连接器」，选择 **STDIO**，对照 `doubao-work-connectors.json` 分别添加 `minimax-design`（画布、原生生成和资产；重启 MiniMax Design 后只读发现会自动重连）和 `minimax-design-compute`（H3/Colab、本地剪辑和素材）。填写表单时请严格区分字段：

| 表单栏位 | `minimax-design` | `minimax-design-compute` |
| --- | --- | --- |
| 服务器名称 | `minimax-design` | `minimax-design-compute` |
| 传输类型 | `STDIO` | `STDIO` |
| 命令（只填 Python 路径，勿填连接器名或 `-B`） | 回执中的 `command`（如 `...\python.exe`） | 回执中的 `command`（如 `...\python.exe`） |
| 参数（分 **2 条** 逐条添加） | 第 1 条 `-B`，第 2 条 `...\doubao-work\doubao_design_server.py` | 第 1 条 `-B`，第 2 条 `...\doubao-work\server.py` |
| 环境变量 | `PYTHONIOENCODING=utf-8` | `PYTHONIOENCODING=utf-8`、`MINIMAX_DESIGN_LOCAL_NOTIFICATIONS=1` |

#### 4. 验收与后续升级

- **连接器状态**：保存并启用后，两个连接器会进入正常启用区（不再停留在「运行失败」）。自定义本机 MCP 连接器仅在 **PC 桌面端豆包工作「本地电脑」模式** 中挂载（手机端远程控电脑或云端沙箱 `cloud_vm` 不会加载桌面端自定义连接器），且当前登录的豆包配置（如 `Default`）需与登记连接器的配置一致。
- **验收**：在桌面端「本地电脑」任务中试用 `list_projects` 与 `list_cards`。使用 STDIO `doubao_design_server.py` 时，落在具体项目上的画布操作需显式带 `projectId`（支持多任务并发访问不同项目）；若改用直连本地 HTTP `http://127.0.0.1:18810/mcp`，则先调用 `open_project` 选定项目。[豆包工作连接器](https://www.doubao.com/work/docs/zh-cn/articles/705018132598-plugins) · [豆包工作技能帮助](https://www.doubao.com/work/docs/zh-cn/articles/081010973544)
- **升级**：以后用新发布包运行 `python install.py --all-hosts` 或 `python install.py --doubao-work`，会自动更新 `doubao-work\` 本机脚本并生成新版 `minimax-design-doubao-plugin-v<版本>.zip`。连接器指向固定路径，重启连接器即可加载新版代码；如新版本更新了技能内容，将新版 ZIP 重新拖入「上传插件」更新即可。
- **旧版目录同步兼容**：如需继续同步本地 `.user_skills` 目录，仍兼容运行 `python install.py --doubao-work "<当前豆包用户的 .user_skills 目录>"`（多配置环境会对照 `User Data\Local State` 校验当前配置并在不一致时给出 `active_profile_warning`）。

豆包工作中的 H3 作业使用本机 Relax Agent、持久日志和系统通知。用 `video_status` 或 `job_report` 查看进度和交付证据。豆包原对话的自动唤醒仍待验证。

### Colab 配套插件

`install.py` 在安装或升级 MiniMax Design 时检查本机 Relax Agent。直接通过宿主安装的用户，首次使用 Colab 时也会运行相同的检查。结果包含本机版本和本版 Design 要求的最低版本。

- 本机版本符合要求时直接复用。既有版本低于要求时自动升级到本版 Design 指定的配套版本。`python install.py --all-hosts` 会检查各宿主，`--dry-run` 只报告计划。
- 本机缺少 Relax Agent 时，助手使用当前宿主的问卷请求安装授权，收到同意后由脚本下载并安装。也可在命令行明确加 `--authorize-relax` 授权首次安装。暂不安装时仍可使用 Design 的本地功能。
- 配套版本来自独立的 Relax Agent GitHub 发布。安装或升级保留已有 Colab 账号与作业记录。在 Colab 生成前，仍需用自己的账号完成 Google 登录。[Relax Agent 配套发布](https://github.com/Timothy-kira/relax-agent/releases)

## 配套 Skill 与适用场景

查找、保存、替换画布素材等直接项目操作走 Design 工具。撰写或优化视频分镜提示词，包括初稿、试稿和只改现有分镜运镜的请求，均使用官方 `sd25-pe`。完成分镜自检后，对有人物情绪表演的镜头调用微表情技能做只读复核；有建议时先提问，经用户确认才最小化修改表演措辞。已有定稿要求直接生成时沿用用户原文。

- **`minimax-h3-design`**：配合本地 **MiniMax Design 画布** 整理角色/道具/场景素材、复用画布资产、撰写 H3 分镜提示词，并通过 `read_design_workflow` / `deliver_video_to_design` 与 Design 客户端双向联动。
- **`sd25-pe`**：撰写与优化 **Seedance 2.5（SD 2.5）** 文生视频、多参考生成、关键帧、分镜与音视频编辑提示词。平时直接使用随包版本，仅在用户明确要求升级时更新。
- **`higgsfield-fight-scene`** 收录作者原版 Higgsfield Fight Scene v2.4，用于影视打戏的动作编排、分拍设计与镜头提示词。完整保留原包 56 个文件，随插件安装，可离线读取。提供截拳道与咏春的动作、表演反应及摄影参考。[技能入口](plugins/minimax-design/skills/higgsfield-fight-scene/SKILL.md)
- **`micro-expression-video-generator`**：分镜成稿自检后复核人物表演，先展示逐镜建议并询问，用户同意后只改选中的措辞。
- **`camera-movement`** 支持短剧构思、写剧本和改稿，并把场景中的动作转成具体的机位、构图和运镜提示词。可以只调整指定镜头，按需制作白模预演。
- **`split-video-draft`** 按试拍时长把分镜拆成可独立使用的提示词，保留跨段动作和台词的衔接。收到试拍反馈后，同步修订母稿与对应片段。
- **`edit-from-source`** 用本地工程从原片剪辑，支持按设备与日期去重导入、原生 YUV420P 多段帧级组接与全平台硬件加速、共享缓存快速探针与时间轴对齐、分轨调音和双语字幕烧录。后续改稿可按工程记录从源素材重新渲染；开始剪下一集时会询问上一集保留哪个终版，确认后清理已登记的中间产物并报告释放的空间。
- **`audio-separation`** 本地离线执行人声、独立特效声（SFX）与纯背景音乐无损分轨、区间去背景音乐（保留对白与瞬态音效、区间外原声不动）、流式混入新 BGM 与视频零重编码无损回填，支持授权断点续传模型、全平台硬件自适应与长音频独立后台作业。
- **`scene-reference`**：承接灵感讨论后写好的 Markdown 剧本，根据参考图片设计或复刻场景；先逐场交付可复制的静帧提示词，再按选择生成或交用户在其他 App 使用。
- **`star-entrance`** 用于明星或重要角色出场的分镜设计。按场面需要选用局部亮相、目击者反应、跟拍或环绕，把剪点落在人物动作和视线变化上。
- **`design-character-lookup`**：在写分镜或分配 `<Picture N>` 前，从 MiniMax Design 画布资产中解析角色昵称、别名与固定外观设定。角色换整套造型时，以完整清晰的身份原图一次换好左侧大头像和右侧三视图，核对穿法、版型后再按需本地打码。
- **`partial-wardrobe`**：微调已确认造型的单品或装饰。改动在大头像取景之外时只编辑右侧并无损拼回；进入头像画面时同步修改对应可见区域。
- **`fuse-bead-pattern`**：先逐张判断是否要转 Q 版。写实照片用宿主的图片生成工具做 Q 版底稿，已有插画直接处理。再用本地代码生成带坐标、色号和用量的拼豆图纸及透明预览，支持批次共用色号。此 Skill 不启动 Design 或 Colab。
- **`minimax-design-colab`**：在 Google Colab GPU 上执行原生 H3（T2V / I2V / Ref2VA）与自定义 ComfyUI 工作流，管理模型卡、LoRA、增量素材传输、断连恢复与算力释放。

Windows、macOS 和 Linux 使用同一包。插件优先在宿主系统运行经过账号验证的官方 Colab CLI，兼容当前 Windows 上的 WSL 账户配置。首次打开插件和每次新任务启动都会检查 PyPI 官方版本，按版本隔离安装，用当前账户的官方 `whoami` 验证。升级失败时尝试已验证的 0.8.0 或已有传输。正运行的任务固定其 CLI 与账户。若 Relax Agent 安装在非标准目录，通过 `H3_COLAB_RELAX_MCP` 指定其 `mcp` 目录。

首次 Design 查询会探测 18810 并在需要时启动客户端。`ensure_design` 可用于诊断连接。Windows 与 macOS 使用标准安装位置。Linux 在有可运行的 Design 客户端时从 PATH 启动，也可通过 `configure_runtime(design_executable=…)` 指定绝对路径。已有运行中的本地 Design MCP 可以直接连接。无需运行 Design 即可用 Colab 生成。

## 可核对的短剧工作流

- 用 `colab_overview` 汇总本地开工数据，用 `job_report` 核对下载与算力释放证据。旧版作业仍可查询，验收时可重新核验下载哈希。
- 原生 H3 多段出片后，用 `trim_segment_to_edit_frames` 精确切出分段，或用 `concat_segments` 直接从同一 take 的原片拼接。导出时生成接点回执，保留下载原件。
- `split_storyboard`、`verify_split` 统一母稿和段内的时间换算。微表情改稿、对白定稿、成片字幕烧录和切集清理都有相应的审批或预览入口。

## 剧集索引与延迟清理

`edit-series.json` 把剧本、分镜、工程和季集关系登记在一起。用 `series_index` 按集名、文件路径、季、前后范围或分类查找，用 `upsert_series_episode` 更新条目。旧索引可直接读取。

`series_cleanup` 默认在三个已确认的后续正片之后到期。使用者先确认终版和中间产物预览，再登记延迟清理。实际开工新集时推进进度，只处理到期且获批的原清单。完成的成片继续保留。

## 后台事件与 MiniMax Code PTC

在原会话取得用户明确授权后，用 `authorize_video_watch` 写入授权回执并绑定作业、目标会话和所选阶段。已有授权回执可继续用 `prepare_video_watch`。核对返回的宿主与配置哈希后，用 Relax Agent 的 `kaggle_stage_watch` 启动或查看监控。后台事件使用 Codex App、Antigravity Sidecar 或 MiniMax Code 对应的原生通道。作业状态、发送回执和会话实际收件分别核对。[作业监控与调用说明](plugins/minimax-design/skills/minimax-design-colab/SKILL.md)

启用 PTC 的 MiniMax Code 会话可以在原生 `run_code` 中直接组合插件工具。例如，使用当前工具清单给出的名称读取模型卡，只把可用 ID 返回给模型。

```javascript
const cards = await tools["mcp__minimax-design-compute__list_cards"]({})
if (cards.isError) return cards.error
return (cards.data?.items ?? JSON.parse(cards.output)).map(card => card.id)
```

## 一个生成任务

1. 通过 `colab_accounts` 查看、添加、登录、验证、选择、改名、移除账户并查看余额。登录使用官方 Google ADC 交互。只输入凭证文件路径。每个任务可单独指定 `account`，任务运行中绑定相同身份和会话版本。通过 `cli_transport` 可选择自动（`auto`）、本机受管 CLI（`native`），或账号已保存的连接（`configured`，例如 WSL）。
2. 用 `configure_runtime` 设置 GPU 顺序、缓存路径和离线环境。
3. `list_cards` 查看 `h3-t2v`、`h3-i2v` 或 `h3-r2v`。I2V 传 `first_frame` 与可选 `last_frame`。R2V 使用 `image_1` 到 `image_9` 连续编号，提示词用 `<Picture 1>` 等标记。默认 480×864、5 秒，对齐到 H3 的 24 fps 与 17k+5 帧格。卡内时长和显存只是规划值，实际 GPU 和内存由 Colab 启动后核验。
4. `plan_video` 返回精度从高到低的候选项、模型体积和待上传素材。用获授权的 `job_id` 和 `plan_sha256` 调用 `start_video`。可用候选按精度排序。只有明确分配被拒，或显存、内存检查失败且 VM 已确认释放时，才尝试下一候选。只想检查显卡和磁盘空间时，选择 `preflight_only: true`。这种计划在启动后短暂分配 GPU，生成检查回执并释放会话，期间无需上传项目素材、下载权重或挂载 Drive。开启 Drive 缓存时，单独预检不核验缓存容量。
5. Colab 工作进程在每个视频可下载时发出 `output_ready`。插件钩子下载 MP4 并校验 SHA-256 和大小，独立监控进程在整个任务结束后释放该 Colab 会话。用 `video_status` 查看文件路径与 `runtime_released`。失败、超时或取消也走有上限的清理。若连接中断致使释放未获确认，状态显示 `cleanup_pending` 并保留租约，可用 `retry_cleanup` 做一次额外恢复。
6. 成片需要进入 Design 时，指定项目与现有 Composition，将本地文件通过 `deliver_video_to_design` 写入对应资源。批次指定 `segment_id` 导入单段。Design MCP 对单个工作区文件的交付上限为 50 MiB。任务视频原件保存在本机。插件确认画布已保存一份内容一致的独立成片后，会回收本次建立的中转文件。

画布素材可用 `place_design_asset` 按当前版本引用。生成计划的 `design_references` 接收项目 ID 与版本 ID，用于复用画布保管的同一份素材。

运行、阶段、错误和清理回执分别写到同一个任务目录的 `status.json`、`run.log`、`events.jsonl` 和 `lease.json`。桌面通知在系统通知可用时发送。后台进程独立于 Codex 对话。若电脑休眠、断网、关机或 Colab 服务长期不可用，本地监控不能保证立即释放 VM。远端进程有截止时间，VM 释放仍以 Colab 回执为准。

可恢复的上传瞬断自动重试一次，分段下载按文件大小动态放宽超时并最多重试 3 次；`previous_tail` 接点参考视频采用 `crf=8` 近无损编码，长任务自动在远端脱离后台运行并由本地短 `exec` 增量轮询（支持实时 `/ws` 采样步数与瞬断续接）。终止失败或释放仍未确认时，监控器在 `events.jsonl` 写入 `diagnostic_required`，供后续修复读取。以已有的文件、下载或租约恢复路径处理故障，保留已验证的分段及原任务回执。

### 同一任务分段生成

如果要并行跑两个作品，分别用各自的计划调用 `start_video`。同一 Colab 账号最多同时运行两个独立作业，实际是否分到两台取决于 Colab。插件按作业名称分配、监控、收片和释放，另一台实例可继续运行。

原生 H3 默认每个片段生成三个不同 seed 的候选，使用同一台 GPU。用 `takes: 1` 或 `takes: 2` 可覆盖本次。设置 `continuation: "previous_tail"` 时，每个候选只接自己的上一段。状态里的 `segments` 按 `id` 与下载结果匹配，并记录原 `segment_id` 和候选 `take`。

完整 30 秒横屏 H3 参考生视频默认提交一项 Colab 作业，包含两个各 15 秒的独立提示词。此时省略 `continuation` 会使用 `previous_tail`，也可以显式选 `independent`。接续计划用 `concat_segments` 合并同一 take 的两个原片，按每段 360 帧导出，共 720 帧、30 秒（24 fps）。单段模型卡的时长限制仍适用。

在一次 `plan_video` 调用里用 `segments` 提交 2–8 段。各段独立设置提示词、秒数和可选种子，共享模型卡、LoRA、参考素材、画幅和采样设置。

```json
{
  "card": "h3-t2v",
  "gpus": ["A100"],
  "segments": [
    {"id": "opening", "prompt": "第一段提示词", "seconds": 11},
    {"id": "ending", "prompt": "第二段提示词", "seconds": 9}
  ]
}
```

一次 `start_video` 启动整个批次，顺序使用同一 Colab 会话和同一 ComfyUI 进程。每段生成后自动下载，`video_status.segment_outputs` 会列出已验证的文件。后段失败时可保留前段成片。整批结束时统一释放算力。批次输出是独立 MP4，可按需要剪辑拼接。

## 自定义模型卡与缓存

用 `register_card` 导入本地 JSON。可从插件的 `default_cards.json` 复制一张原生卡再改，或提供其他已验证内置节点的 ComfyUI API 图。自定义 API 卡设置 `native_h3: false`、`graph` 和 `output_node`，输出节点为原生 `SaveVideo`。如需自定义版本，填写 40 位 `comfy_revision`。

原生 H3 的模型卡和 LoRA 可以分别替换。用 `list_cards` 查看底模与可选精度，用 `register_lora` 登记独立适配器，给定 `card_id`、`lora_id`、明确兼容的 `variants`，再提供 `local_path` 或公开仓库的 `hf_repo`、`hf_revision` 和精确的 `hf_file`。插件绑定底模权重 SHA-256。换底模后使用 `list_loras` 检查哪些登记仍可用。重新确认兼容后，用 `replace: true` 按原 ID 更新登记。登记时检查文件身份，实际兼容性还需 GPU 加载验证。

每次用 `plan_video` 分别选择 `card` 和 `loras`，例如 `card: "h3-t2v"`、`loras: {"my-style": 0.65}`。切换适配器只需选择其他 ID，也可传空对象使用纯底模。旧计划固定原来的组件和 SHA-256。卡片内已有的 LoRA 声明继续可用，自定义 ComfyUI API 卡由原图绑定决定配套 LoRA。

| 字段 | 用法 |
| --- | --- |
| `variants` | 每个条目给定 `id`、`precision`、`min_vram_gib`、`min_ram_gib`、`assets`，以及可选 `gpus`、`quality_rank`、`steps` |
| `assets` | 组件按名称保存模型路径、文件 SHA-256、`size_bytes`。可选 HTTPS `url`、本地 `local_path`，或者提前放入该运行时缓存 |
| `loras` | 按名字定义 `asset`、支持的 `variants`，加速 LoRA 可指定 `steps`。任务中按名称选择并给定强度 |
| `graph` | API 图内可用 `{"$bind":"prompt"}`、`{"$bind":"asset.unet"}`、`{"$bind":"ref.first_frame"}` 或 `{"$bind":"strength.my_lora"}` 绑定 |
| `bindings` | 调用 `plan_video` 时传入图中声明的自定义字段 |

Design 节点可通过 `read_design_workflow` 读取草稿与模型依赖。UI 格式工作流先在 ComfyUI 导出 API 格式，工作流结构核实为 API 图之后再注册卡片。插件运行固定版本的 ComfyUI 内置节点。

可通过 `cache_dir` 复用当前 VM **已经挂载**的可持久化目录。预置权重放置于该目录的 `preseeded/<资产路径>`，固定 ComfyUI checkout 放置于 `comfy/<Git SHA>`，`wheelhouse` 可指向环境对应的离线 wheel 仓。固定版本环境复用已验证的 Python/CUDA 依赖与模型；没挂载缓存的新 VM 会冷启动，完整 BF16 组件约 124 GB，首次的读盘和传输耗时需实测。所有下载受启动时限控制。关闭 Colab VM 后其本地缓存随实例回收。

普通 Colab 也可以通过受管 CLI 配置 `drive_cache_relative`，例如 `H3-Colab/models`。插件先核验 GPU 和可用空间，再挂载 Drive。该目录用于权重和 LoRA，ComfyUI 环境安装在 VM 本地。用 `wheelhouse` 指定与 Python、Torch 和 ComfyUI 版本匹配的预建 wheel 仓。带 SHA-256 的权重在下载时同步校验。

调试时，可用 `plan_video(hold_for_generation=true)` 和 `start_video` 先准备并保留实例。状态变为 `awaiting_generation` 后，`resume_video` 接收原计划或同底模的更新计划，支持更换 LoRA、修改提示词以及按 `sha256` 增量更新发生变化的参考素材。计划仍以作业 ID 和 SHA-256 标识。

作业报错且实例状态待确认时，状态进入 `review_pending`。用 `review_runtime` 的 `inspect`（可选 `probe_exec=True` 实测内核 `exec` 可达性，区分真可用与挂死僵尸会话）核对原会话。确认需要保留实例时记录 `keep`，确认可释放或内核不可达时用 `release` 写明原因，插件再核对提供商的释放回执。

用 `configure_runtime(queue_hook="events")` 设置排队 hook，或在单次计划覆盖。默认把排队、分配、重试和结果写入 `queue-hook.json` 及 `events.jsonl`。选择 `notify` 时，排队阶段结束另发本地通知。

开发资料 [MiniMax 官方 ComfyUI 工作流](https://design.minimax.io/tools/minimax-h3-comfyui) · [原生节点模板](https://docs.comfy.org/tutorials/video/minimax/minimax-h3-native) · [Google 官方 Colab CLI](https://github.com/googlecolab/google-colab-cli)
