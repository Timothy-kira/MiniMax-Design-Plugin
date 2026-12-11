# MiniMax Design Plugin

面向 **Antigravity**、**Codex**、**MiniMax Code** 与 **豆包工作** 的本地视频创作插件。创作和修改短剧剧本，准备角色与场景参考，编写包含运镜和人物表演的分镜提示词，按时长拆分试拍。可在 Colab 上用 MiniMax H3 或 ComfyUI 生成视频、管理模型卡和 LoRA，也可在本地剪辑原片、调整音轨和字幕，并在确认成片后自动清除中间产物。

本地素材支持按设备和日期扫描、去重导入，并绑定原片逐帧选剪点。混剪时，插件对已验证的 Pocket 4 原片自动判断 D-Log，并在拼接前逐段还原到 Rec.709。


## 本地模型统一规范目录与零重复下载复用（0.1.92）

- 统一本地模型存放规范至共享目录 **`~/.minimax-design/models/`**（可用 `MINIMAX_DESIGN_MODELS_DIR` 覆盖；UVR 音频分离模型规范路径为 `~/.minimax-design/models/audio-separation/UVR-MDX-NET-Voc_FT.onnx`），并维护共享模型登记表 `~/.minimax-design/models/models.json`。
- 修复本机已有已校验模型时仍误提示重新下载的问题：`audio_separation_status`、`prepare_audio_separation_model` 与 `process_audio_bgm` 按「规范目录 → 共享根目录 → 旧版目录 `~/.minimax-design/audio-separation/models/` → `models.json` 登记路径 → 工作目录及常见模型目录浅层扫描」自动发现并做精确字节数与 SHA-256 校验，命中即直接复用并记入登记表；另支持 `prepare_audio_separation_model(source_path=...)` 零联网纳管已有本地模型（同盘默认零额外空间硬链接，跨盘自动回退复制，或 `adopt_mode="register"` 仅登记路径）。


## 本地高速白模预演、中间产物自动清理与跨 Agent 剧本/提示词版本管理（0.1.91）

- **`camera-movement` 内置跨平台高速白模引擎**：新增 `scripts/blockout_primitives.py` 与 `scripts/blockout_engine.py`（支持 Windows / macOS Apple M 系列 / Linux 的 OpenGL 3.3 Core）。静态场景一次上传 GPU、动态角色/粒子走 GPU 实例化、多点烛火/辉光与 Y 轴翻转迁入 GPU 着色器（与原 CPU 渲染等价 `PSNR > 50 dB`），HUD、字幕与小地图底图缓存复用，配合异步多线程编码器，30 秒 720 帧带辉光白模渲染耗时从约 180 秒降至 **~7 秒**。
- **按镜头增量缓存、一步联络表与自动清理中间产物**：检查帧一步内存直出单张 `≤ 1800px` JPEG 联络表并输出 3D→2D 构图及 GPU 深度遮挡诊断（免写零散 PNG 与手写拼图脚本，也不触发宿主缩图重编码）；正式出片边渲边取验证联络表（零渲染后解码），局部改镜头仅重渲变更镜并以 FFmpeg `-f concat -c copy` 毫秒级无损拼接（单镜修改约 **1.8 秒**）。出片及核对后自动清理 `.blockout_cache/`、`检查帧/`、草稿/核对联络表与临时渲染文件，保留成片 `*.mp4`、脚本 `*.py`、`.assets.json` 与 `.doc-revisions/`。另提供多线程 `pack-images` 命令行，一次打包多张参考图。
- **跨 Agent 素材绑定、版本维护记录、快速 Diff 与场次/分段顺序绑定**：新增统一 MCP 工具 `prompt_asset_bindings`（`bind` / `snapshot` / `mark` / `history` / `diff` / `sequence` / `get` / `list` / `pack`，其中全部只读动作走并发本地读通道）：
  - 在每份剧本或分镜提示词旁维护 `<名称>.assets.json` 与 `.doc-revisions/` 不可变快照，精确记录 `@图片N`/`@视频N`/`@音频N` 顺序、本地路径、SHA-256、图像尺寸及 Design 项目/版本 ID，支持实时缺图与漂移检测；
  - 支持 `active` / `draft` / `superseded` / `discarded` 生命周期打标（`list` 默认过滤已丢弃/被取代旧版，`get` 主动告警并指向替代新版，杜绝跨 Agent 误选旧稿）；
  - 支持剧本与提示词的版本留痕（`snapshot` / `history`）与一键差异对比（`diff` 支持同文件任意 `v1..vN`/`live` 或跨文件 `compare_path`，直接列出变更镜头/章节与素材槽位差异）；
  - 支持用 `sequence` 在 `prompt-sequence.json` 中绑定同集多场及每场拆出的多段 15s/30s 提示词前后顺序、母稿与累计时间偏移，自动回写各段的 `prev_path`/`next_path` 并在存在废弃/缺文件段落时告警；同时 `design_asset_members` 在本地项目 `store/` 命中版本文件时直接附带 `local_path`。


## 本地离线音频分离、去/换背景音乐与无损回填（0.1.90）

- 新增 **`audio-separation`** 技能与 3 个精简 MCP 工具（`audio_separation_status`、`prepare_audio_separation_model`、`process_audio_bgm`），基于 PyAV 与本地 `UVR-MDX-NET-Voc_FT.onnx` 实现离线无损分轨（默认 24-bit WAV；`separate` 模式默认在同一次流式推理中同时拆出**人声 `vocals`、独立特效声 `sfx`、纯背景音乐 `bgm` 与完整伴奏 `accompaniment`**，满足 `vocals + sfx + bgm == 原音频`，避免误去特效声）、区间去背景音乐（保留音效、区间外原声逐采样不动，边界 0.1 秒交叉淡化，也可同时导出独立 `sfx` / `bgm` 轨）、一条龙流式混入新 BGM 及视频零重编码无损回填（PyAV 视频流直拷，无需系统 `ffmpeg`）。
- 全平台自动适配 **Windows / macOS（Apple M 系列）/ Linux**（Intel / AMD / Apple Silicon）：默认采用关闭 CPU Arena 的直调 `onnxruntime` 单原生窗流式推理（与整段 `sherpa-onnx` 数值等价 `SNR > 120 dB`，并将峰值内存稳定控制在 **≤ 1.45 GB**，支持 10 分钟以上长音频不 OOM；无 `onnxruntime` 时自动回退 `sherpa-onnx` 单窗非复用模式），去音乐 STFT + 2D 中值掩码采用 512 采样对齐分块与多线程并行（与整段逐字节一致），线程数按物理核 / Apple 性能核自动选优，加速后端经实测诚实上报（绝不谎报 GPU）。
- 模型按需下载且严守授权门禁：模型缺失或指纹不符时绝不静默下载，返回精确字节数、SHA-256 与多镜像源请求授权，获批后支持 HTTP `Range` 断点续传、全文件 SHA-256 校验与原子落盘；超长区间（> 50 秒）自动脱离 MCP 连接在独立后台进程运行，随时通过 `audio_separation_status(job_id=...)`（已接入 `read_batch`）查询逐块进度，或通过 `process_audio_bgm(mode="cancel", job_id=...)` 安全取消。

## 本地读取、抽帧与并发交互（0.1.85）

- 同时列模型卡、LoRA、探针媒体规格或查询多个作业状态时，用一次 `read_batch` 提交独立查询。最多 20 项、**6 路并行**（本机只读通道 `local_reads` 同样支持最高 6 路并发），按输入顺序返回结果；需要遇错即停时设 `stop_on_error`。
- `probe_edit_media` 与 `align_edit_timeline` 优先在 MCP 进程内直读直算（免反复拉起子进程），并复用跨会话共享的 `~/.minimax-design/source-cache`（缓存已核验的媒体规格、色彩识别、帧表与文件指纹；支持 Windows NTFS/ReFS、Linux 本地文件系统及 **macOS / Apple M 系列本地 APFS/HFS**，文件任意修改即自动失效）。只读时间轴排布不再被渲染或烧录字幕锁阻塞。
- 对规范逐行恒定帧率 H.264（`avc1`）与含 10-bit 在内的 HEVC（`hvc1`）（含无前导编辑表、无丢帧且 PTS 严格双射的常规 B 帧 MP4），`frames` 即使不传 `--index` 也默认启用内存 `packet_index()` + 精确整数 PTS 关键帧跳转（与从第 0 帧顺序解码逐字节一致，不损失精细剪辑精度；VFR 或带前导编辑表自动回退精确解码表）。无损 PNG 统一使用 `-compression_level 1` 快压；`overview` 与粗剪联络表 4 线程并发生成；`export_video_screenshots(..., times=...)` 在候选模式下额外生成单张编号 `contact_sheet`，便于 Agent 一次读图初筛后再按需放大终选帧。
- 全文件强校验在 `frames --index` 与 `segment --cache` 仍为默认；时间轴对齐与粗剪在受信本地盘默认使用 `trusted-local`（含 `ChangeTime` 与三段采样校验，可显式切回 `strict`）。仅在导出本地中间片时，可用 `--no-faststart` 跳过 MP4 索引搬移。计划计算期间可以独立查询或取消已有作业；完成画布交付后继续以全文件 SHA-256 校验收据。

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
- **Codex**：在仓库根目录执行 `python install.py`（macOS / Linux 用 `python3 install.py`）。安装器在 Windows 选择无控制台 `uvw.exe`，其他平台选择 `uv`。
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
