# MiniMax Design Plugin

面向 **Antigravity**、**Codex**、**MiniMax Code** 与 **豆包工作** 的原生本地短剧与视频全流程创作插件。支持素材资产创建，管理与检索复用，并绑定素材关系。资产类 Git 轻量管理，应对剧本，提示词，剪辑工程的高频微调改动。跨窗口与跨 agent 的状态机，从上次中断点续接。支持链接Colab云端算力ComfyUI 视频生成、离线音频分轨换 BGM 以及视觉无损高画质本地剪辑与字幕烧录。


## 更新日志（0.13.1）

- **更新 `cinematic-transitions`（电影感转场技法库）**：按作者更新版整体替换 `SKILL.md` 与 `references/techniques.md`，新版主口径改为**视频生成提示词**——每张技法卡先给可直接写进提示词的中文画面描述，同一个动作在剪辑侧对应接法与切换点；判断层三问与 30 张技法卡的结构不变，纯音乐 / 音效转场归 `audio-transition`。
- **豆包插件包展示描述的技能数修正为 18 项**（与合并 `minimax-h3-design` 后的实际技能数一致）。

## 更新日志（0.13.0）

- **合并 `minimax-h3-design` 进 `minimax-design-colab`**：H3 提示词创作与规范自检（制作简报、三段式多模态提示词、首尾帧/全能参考/局部编辑分镜、输入时长与槽位约束、`#工作方式` 五步流程）与 Colab 云端出片并入同一技能；4 份 H3 参考分册与 `agents/openai.yaml` 一并迁入，`#工作方式` 锚点保留，下游 `camera-movement`、`studio-vault`、`continue-video-prompt`、`script-writing`、`micro-expression-video-generator` 的链接全部改指新位置。
- **新增 `cinematic-transitions`（电影感转场技法库）**：按作者原包完整收录转场选型与描述技能——先用三问判断这一刀该不该用转场（过不去就用硬切），再按「无痕链接 / 速度节奏与形变 / 遮蔽与光影 / 结构与合成」四层选技法；30 张技法卡每卡给出原理、适用条件、可直接复制的中文提示词片段与幅度控制并挂真实案例，分屏类含 8 个变体。
- **新增 `audio-transition`（音乐/音效高级剪辑）**：按作者原包完整收录五条能力——音乐结尾淡出与「余音拖尾」、按节拍对齐延长配乐、两首音乐衔接转场（A 淡出 B 淡入＋重音对齐的 slow down / hit）、J-Cut / L-Cut 声画错位方法论、声音设计三作用与四层声音结构；三条可执行技巧全部在本地用 FFmpeg + NumPy 完成，区间外原声逐采样保留、视频画面零重编码回填。
- **下线 `scene-reference`、精简运镜技能内两段重复内容**：删除「剧本场景参考图」技能（目录、清单与豆包展示元数据），剧本下游衔接只保留分镜与运镜设计；`camera-movement` 内移除与技法卡重复的 `Failure handling` 与「常见翻车点」两段，逐卡「模型做不到时的等价替代」「常见误用」保留在 `references/techniques.md`。
- **纯化并零删改整合 `camera-movement`（电影感运镜与机位设计）+ 独立剥离 `script-writing`（短剧剧本创作与改稿）**：
  - 将原 `cinematic-camera-movements`（10 个技法家族、19 张电影感运镜技法卡 + 道具与动线调度 `references/techniques.md`、7 步选型、「谁在动」防误动机位判断、4 条物理校验、四块式单镜输出契约与模型降级替代写法）与原 `camera-movement`（5 维空间路径语法「起点—路径—终点」、多镜轴线连续性 `continuity.md`、6 种双人/空间构图 `shot-library.md`、动画专属镜头节奏 `animation-rhythm.md`、跨平台 GPU 白模预演引擎 `blockout_engine.py` 与 Studio Vault 提示词绑定）逐字原样合并重组为纯粹的运镜与机位设计技能（原有 5 份参考分册、2 份白模脚本及 `#描述格式` 锚点 100% 保持原样，下游 `animation-director` / `sd25-pe` / `minimax-h3-design` 零断链）；
  - 将原挂在 `camera-movement` 头部的短剧灵感讨论、人物关系拉取、从动机写表演、场尾收束、本地 Markdown 剧本成稿与最小修改及 `doc_kind="script"` 版本快照原文独立为单文件轻量技能 **`script-writing`**，并同步更新三端清单与豆包打包展示元数据。
- **豆包工作个人插件升级闭环打通（0.9.9）**：豆包桌面端「插件·技能 → 添加 → 上传插件」上传 `minimax-design-doubao-plugin-v<版本>.zip`，在提示里选「上传并替换」即可替换已安装的个人插件；保留豆包写入 `.user_skills/` 的逐字节一致插件技能副本（`kept_plugin_skill_copies`），并仅在 SDK 日志报出 `623010003` 重名错误码时才判定云端重名。

- **镜头节奏分册文末说明再精简**：`camera-movement/references/animation-rhythm.md` 里关于第 6、7、8、9 节归属的那行说明，删掉末尾一句对效力范围的限定，只保留这几节是按 `animation-director` 正文做的操作化。

- **技能正文清稿**：清掉 6 处自我免责式表述，并在通读全部 17 个技能正文后补清 7 处同类写法（章节来源标注、核查清单、部署与安装命令说明、取证依据句等），改写后正文只留可直接执行的规则与使用约束。
- **修复 `animation-director/SKILL.md` 第 4 步整段重复**：同一条运镜规范说明在同一小节里出现两次，删除重复的一次。

- **修复豆包工作个人插件升级 `skill name already exists` 重名冲突、强化角色换装/建档分流隔离（`install_hosts.py` / `doubao_plugin_zip.py` / `design-character-lookup` / `partial-wardrobe`）**：`install.py --all-hosts` / `--doubao-work` 在默认 `plugin_zip` 模式下彻底停用向豆包 `.user_skills/` 的双写，自动退役残留 `doubao-skills.txt` 并清理 `.user_skills/` 中与已装插件内容不一致的残留副本（与插件逐字节一致的目录保留，100% 保留用户自建技能与自定义文件），阻断豆包桌面端自动上传独立技能抢占全局技能名及后台 30s 循环重传（`623010003`），同步收紧本地包校验至豆包官方 `≤ 16 MiB` / `≤ 1024` 条目；并严格隔离 `design-character-lookup` 中「已有角色整套换装（一次整图生成）」与「新角色从 0 建档（1:1 大头照拆分合图）」路线，补齐 `partial-wardrobe` 左右肩袖重叠时的防硬缝回贴规范。
- **多代「源片的源片」剪辑血缘全自动捕获与入库（`studio_deliverable(action="lineage")` / `studio_asset(action="lineage")`）**：剪辑、拼接、烧字幕、去/混配乐全链路自动预嵌入上游祖先链（含原始母片帧区间），定稿时自动保护未入库的原始母片并挂入 Studio Vault `lineage_edges` 血缘图；即便中间过程片被安全清理，仍可随时一键追溯到全部祖父级源片与更上游设定图。

- **零波形图结构化声音感知 `inspect_edit_audio`、零配置加速 Whisper、VLM 画面检视与分镜切点持久化复用**：新增 `inspect_edit_audio`（内置 Silero VAD ONNX + 10ms 多频段分析，`<0.15s` 直出人声起止、`breath_or_mouth` 气口、`transient_sfx` 动作声及对齐过零点与帧边界的静音下刀帧 `best_cut_frame`，0 张波形图）；`extract_edit_dialogue` 免传 `model`/`cache` 路径，自动启用 VAD 防静音幻觉、跨平台自适应 CUDA `float16` / Apple Silicon / 多物理核 CPU `int8` 与温热模型缓存，支持直出 `.srt`/`.ass`；`inspect_edit_media` 输出固定 `≤1536×1152` 大字号 `.jpg` 故事板并按视频内容指纹自动持久化 `cut_frames` 与 `shots`（支持 `save_cuts=True` 固化精修切点、`probe_edit_media` 直读 `cached_shots`、`assemble_edit_video` 直接按 `shot`/`shots` 镜号剪辑复用）。
- **全平台防画质衰减合片（`SCHEMA = 6`）、原生平滑动态黑边 `letterbox` 与双语字幕光学居中**：`assemble_edit_video` 默认保留同步原声（含 `freeze_frame` 定格、`audio_events` 混音、`duck_db` 自动压低与 `letterbox` 单次平滑推入退出上下黑边+零缩放画面移位）与异分辨率 `fit="auto"`，支持混合编码 GOP Smart-Cut 零损直拷、最高码率母片画质保护、嵌套预览配方自动展平与单段缓存秒级复用；全平台校准改为 55% 画质优先选路；烧录双语 ASS 字幕自动对句末全角标点做透明光学居中补偿，上下中英墨迹中心对齐 `< 1–2px`。
- **区间分离与无配乐段 100% 原声直通保护、区间去人声 `remove_vocals`、沙箱独立自举 `edit_cli.py` 与统一工作区守卫**：`process_audio_bgm` 双档默认零未经授权人声增益，支持 `[start, end]` 回拼与无配乐/静音区间 100% 原声直通（`preserve_clean_intervals=true`），新增 `mode="remove_vocals"`；`edit_cli.py` 在豆包 ZIP `<技能目录>` / 沙箱内免插件根目录即可独立执行 `probe`/`audio`/`transcribe`/`inspect`/`assemble`；核心工具配备中英双语检索词并支持常驻热重载、`https://` 单次缓存与项目固定 `root_path` 守卫。

> 查看 0.9.9～0.9.0、0.8.4～0.8.1、0.7.0、0.6.0 及完整历史版本更新日志，请点击 **[完整更新日志（CHANGELOG.md）](CHANGELOG.md)**。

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
- 用 `studio_audio` 管理开放可扩展的剪辑用 SFX 音效（动耳朵、眨眼、亲嘴、键盘、心跳及任意新导入分类）、无损/多版本 BGM、环境底噪与角色声纹（旧 `upsert_audio_assets` / `find_audio_assets` 仍兼容并自动镜像入库）。
- 用 `studio_deliverable` 管理无缝兼容 `edit-project.json` 的类 Git 轻量剪辑账本、单/多成片绑定、跨窗口无限次挂起（`defer`）与四重防误删安全清理。
- 本地加字幕时，`export_edit_subtitles` 读取已编校的 ASS，生成带字幕的新文件。需要记录用户对确切字幕字节的审核时，使用 `approve_subtitle_export` 和 `burn_approved_subtitles`。
- 分镜修改可用 `sync_markdown_storyboard` 核对母稿和现行分段的对应镜头，预览指定镜头的修改并同步写回。各段沿用自己的时间码和素材编号。

## 安装

需要 **Antigravity / Codex / MiniMax Code**（任一）、Python 3.11+ 和 uv。剧本、分镜、素材资产库和本地剪辑可以直接使用。Relax Agent 是 Colab 生成与会话通知的配套插件。

- **Antigravity**：将 `plugins/minimax-design` 安装或同步到 `~/.gemini/config/plugins/minimax-design`（使用 `plugin.json` 与 `mcp_config.json`）。Windows 下可将 `mcp_config.json` 中本地服务的 `command` 设为无控制台 `uvw.exe`；后台监听与工作进程支持自动通过 WMI 脱离受限作业对象。插件可复用 Antigravity 安装的 Relax Agent。[Antigravity 本地插件](https://antigravity.google/docs/ide/plugins/)
- **Codex / 全宿主开箱即用安装**：macOS（含无图形界面 / 未安装 Xcode Command Line Tools / 无系统 `python3` / 无 `git` / 无 `uv`）或 Linux 直接执行 `sh install.sh`（或 `sh install.sh --all-hosts`）；Windows 直接执行 `.\install.ps1`（或 `.\install.ps1 --all-hosts`），也可在已有 Python 环境中执行 `python install.py`。引导脚本自动安装静态 `uv` 并拉取受管独立 Python 3.12（`--python-preference only-managed`），在无 `codex` CLI 时 `--all-hosts` 会优雅跳过 Codex 注册并正常安装 Antigravity 与 MiniMax Code。
- **MiniMax Code**：将 `plugins/minimax-design` 安装或同步到 `~/.minimax/plugins/minimax-design`（使用 `.minimax-plugin/plugin.json`、`servers.mcp.json` 与内置 `skills/`）。

一台机器上使用多个宿主时，在解压后的发布包根目录执行 `python install.py --all-hosts`。三种标准宿主共用一份版本化发布包，更新器只写各安装目录发生变化的文件，保留本机的启动配置，并复用现有 Codex 市场来源。重跑同一版时可直接跳过安装；用 `--dry-run` 查看计划。首次更新现有独立并行宿主时，用 `--parallel-launcher` 指向该宿主自己的 `.cmd` 启动器，后续更新会沿用已登记的路径并重新核对包指纹。升级已有旧版时，如果本机还没有对应的发布基线，可以用 `--previous` 指定解压后的上一版包根目录。

### 豆包工作

在豆包工作选择「本地电脑」。推荐采用 **个人私有插件 ZIP（插件卡片 + 全部 16 项专业技能与总控入口）+ 2 个本机 STDIO 连接器（Studio Vault 素材账本与本地计算）** 的方式接入，不再需要手动查找 `.user_skills` 目录：

#### 1. 部署本机运行时并生成豆包插件包

在仓库或解压后的发布包根目录运行：

```powershell
python install.py --doubao-work
```

安装器会在 `%LOCALAPPDATA%\MiniMaxDesign\installer\`（macOS / Linux 为 `~/.cache/MiniMaxDesign/installer/`）完成三件事：

1. 将固定路径的本地运行脚本同步到 `doubao-work\`；
2. 自动生成并校验符合豆包官方插件协议的个人插件包 **`minimax-design-doubao-plugin-v<版本>.zip`**（内含 `plugin.json`、`512×512` 图标与全部 17 项技能含总控入口）；
3. 输出连接器配置回执 `doubao-work-connectors.json`（含 `plugin_zip` 路径、SHA-256 及两个 STDIO 连接器参数）。

> 如只需单独生成豆包插件包，可运行 `python install.py --doubao-plugin-zip [输出路径]`；也可直接从 [GitHub Releases](https://github.com/Timothy-kira/MiniMax-Design-Plugin/releases/latest) 下载对应版本的 `minimax-design-doubao-plugin-v<版本>.zip`。

#### 2. 上传个人私有插件 ZIP

打开「插件 · 技能 · 伙伴 → 插件 → 上传插件」，拖入生成的 **`minimax-design-doubao-plugin-v<版本>.zip`**。上传成功后，「插件」列表中会直接出现带图标的 **MiniMax Design** 私有插件卡片（仅自己可见），并随包启用全部创作与剪辑技能，无需在「我的技能」中逐个维护目录。

#### 3. 添加 2 个本机 STDIO 连接器

豆包 ZIP 插件协议中的 `mcp.json` 仅允许公网 HTTPS 远程服务、不支持本地 `stdio` 或 `127.0.0.1`，因此 Studio Vault 素材/关系/音频/账本服务与本地视频计算服务通过自定义 STDIO 连接器接入（固定路径，只需填写一次）：

打开「插件 · 技能 · 伙伴 → 插件 → 添加 → 新建自定义连接器」，选择 **STDIO**，对照 `doubao-work-connectors.json` 分别添加 `minimax-design`（原生 Studio Vault：素材资产、关系图谱、开放音效/BGM 库与类 Git 成片账本，零外部桌面客户端依赖）和 `minimax-design-compute`（Colab 云端算力 ComfyUI、本地高画质剪辑与音频分离）。填写表单时请严格区分字段：

| 表单栏位 | `minimax-design` | `minimax-design-compute` |
| --- | --- | --- |
| 服务器名称 | `minimax-design` | `minimax-design-compute` |
| 传输类型 | `STDIO` | `STDIO` |
| 命令（只填 Python 路径，勿填连接器名或 `-B`） | 回执中的 `command`（如 `...\python.exe`） | 回执中的 `command`（如 `...\python.exe`） |
| 参数（分 **2 条** 逐条添加） | 第 1 条 `-B`，第 2 条 `...\doubao-work\studio_server.py` | 第 1 条 `-B`，第 2 条 `...\doubao-work\server.py` |
| 环境变量 | `PYTHONIOENCODING=utf-8` | `PYTHONIOENCODING=utf-8`、`MINIMAX_DESIGN_LOCAL_NOTIFICATIONS=1` |

#### 4. 验收与后续升级

- **连接器状态**：保存并启用后，两个连接器会进入正常启用区（不再停留在「运行失败」）。自定义本机 MCP 连接器仅在 **PC 桌面端豆包工作「本地电脑」模式** 中挂载（手机端远程控电脑或云端沙箱 `cloud_vm` 不会加载桌面端自定义连接器），且当前登录的豆包配置（如 `Default`）需与登记连接器的配置一致。
- **验收**：在桌面端「本地电脑」任务中试用 `studio_project(action="stats")` 与 `list_cards`。[豆包工作连接器](https://www.doubao.com/work/docs/zh-cn/articles/705018132598-plugins) · [豆包工作技能帮助](https://www.doubao.com/work/docs/zh-cn/articles/081010973544)
- **升级**：以后用新发布包运行 `python install.py --all-hosts` 或 `python install.py --doubao-work`，会自动更新 `doubao-work\` 本机脚本、清理本地 `.user_skills` 重复托管副本（防止客户端后台将其同步为独立个人技能）并生成新版 `minimax-design-doubao-plugin-v<版本>.zip`。连接器指向固定路径，重启连接器即可加载新版代码；如新版本新增或更新了技能，在「插件」中对已有 **MiniMax Design** 点「更新个人插件」上传新版 ZIP 即可（不要点「新建个人插件」，也不要在「技能」页上传插件整包 ZIP）。若历史上同步过 `.user_skills` 导致更新时报 `skill name already exists`，先到「插件 · 技能 · 伙伴 → 技能 → 我的技能」删除冲突的同名独立个人技能（如 `studio-vault`、`continue-video-prompt` 等），再点「更新个人插件」。
- **旧版纯单技能目录兼容（仅在未使用个人插件 ZIP 时）**：仅在未安装 `MiniMax Design` 个人插件且确需单独同步 `.user_skills` 时，才显式传入路径 `python install.py --doubao-work "<.user_skills 目录>"`；两者切勿混用。

豆包工作中的 H3 作业使用本机 Relax Agent、持久日志和系统通知。用 `video_status` 或 `job_report` 查看进度和交付证据。豆包原对话的自动唤醒仍待验证。

### Colab 配套插件

`install.py` 在安装或升级 MiniMax Design 时检查本机 Relax Agent。直接通过宿主安装的用户，首次使用 Colab 时也会运行相同的检查。结果包含本机版本和本版 Design 要求的最低版本。

- 本机版本符合要求时直接复用。既有版本低于要求时自动升级到本版 Design 指定的配套版本。`python install.py --all-hosts` 会检查各宿主，`--dry-run` 只报告计划。
- 本机缺少 Relax Agent 时，助手使用当前宿主的问卷请求安装授权，收到同意后由脚本下载并安装。也可在命令行明确加 `--authorize-relax` 授权首次安装。暂不安装时仍可使用 Design 的本地功能。
- 配套版本来自独立的 Relax Agent GitHub 发布。安装或升级保留已有 Colab 账号与作业记录。在 Colab 生成前，仍需用自己的账号完成 Google 登录。[Relax Agent 配套发布](https://github.com/Timothy-kira/relax-agent/releases)

## 配套 Skill 与适用场景

查找、登记、复用素材与管理跨窗口剪辑状态走原生 `minimax-design`（`studio_server.py`）工具。撰写或优化视频分镜提示词，包括初稿、试稿和只改现有分镜运镜的请求，均使用官方 `sd25-pe`。完成分镜自检后，对有人物情绪表演的镜头调用微表情技能做只读复核；有建议时先提问，经用户确认才最小化修改表演措辞。已有定稿要求直接生成时沿用用户原文。

- **`studio-vault`**：模型无关的本地素材资产创建、不可变版本血缘、多对人物/场景关系图谱、跨剧本毫秒检索复用、类 Git 提示词素材绑定与跨窗口状态机管理。
- **`sd25-pe`**：撰写与优化 **Seedance 2.5（SD 2.5）** 文生视频、多参考生成、关键帧、分镜与音视频编辑提示词。平时直接使用随包版本，仅在用户明确要求升级时更新。
- **`higgsfield-fight-scene`** 收录作者原版 Higgsfield Fight Scene v2.4，用于影视打戏的动作编排、分拍设计与镜头提示词。完整保留原包 56 个文件，随插件安装，可离线读取。提供截拳道与咏春的动作、表演反应及摄影参考。[技能入口](plugins/minimax-design/skills/higgsfield-fight-scene/SKILL.md)
- **`micro-expression-video-generator`**：分镜成稿自检后复核人物表演，先展示逐镜建议并询问，用户同意后只改选中的措辞。
- **`script-writing`**：用于短剧灵感讨论、写剧本与改剧本，结合 Studio Vault 人物关系图谱与跨窗口未定稿核对，衔接本地 Markdown 剧本成稿、最小修订、版本快照与下游场景/分镜设计。
- **`camera-movement`**：纯化后的电影感运镜与机位构图技能，整合 5 维空间路径语法（起点—路径—终点）、多镜轴线连续性、`shot-library.md`（6 种双人/空间构图）与 `techniques.md`（10 家族 19 种电影感运镜技法、焦段感/帧率感、「谁在动」判断与模型降级替代写法）、`animation-rhythm.md` 动画镜头节奏以及按需跨平台 GPU 白模预演与 Studio Vault 提示词绑定。
- **`split-video-draft`** 按试拍时长把分镜拆成可独立使用的提示词，保留跨段动作和台词的衔接。收到试拍反馈后，同步修订母稿与对应片段。
- **`continue-video-prompt`** 面向逐段续写下一段分镜，先调用 `prompt_asset_bindings(action="recommend")` 自动聚合衔接垫图、当前造型图、延续道具/场景与已有声音参考（声纹图优先、音频兜底、兼容文字声线描述），再以无跨段记忆视角组织干净正文，减少无关负面词带来的注意力漂移。
- **`edit-from-source`** 视觉无损高画质本地工程剪辑（默认 `quality_mode="high"`、`SCHEMA = 4` SSIM/PSNR 硬件画质门禁、透明 2× 超采样字幕层叠加与 `quality_report`）、**互动式短剧剪辑**（无烧录字幕母带、帧精确门禁切点与闭 GOP 关键帧锁定、HTML 对白 `LINES` JSON、定帧声尾冲突核查，及可选的小红书小工具 `< 10 MB` HEVC/H.264 分发优化与合规审计）、原生 YUV420P 多段帧级组接、开放式剪辑 SFX/BGM 库（`studio_audio`）与类 Git 轻量成片账本（`studio_deliverable`）。
- **`audio-separation`** 本地离线执行人声、独立特效声（SFX）与纯背景音乐无损分轨、区间去背景音乐（保留对白与瞬态音效、区间外原声不动）、流式混入新 BGM（支持直传 `new_bgm_asset_id`）与视频零重编码无损回填，支持快/高质量双档分轨持久化缓存、授权断点续传模型、全平台硬件自适应与长音频独立后台作业。
- **`audio-transition`**：音乐/音效高级剪辑技能，含结尾淡出与余音拖尾、按节拍对齐延长配乐、两首音乐衔接转场三条本地可执行技巧，外加 J-Cut / L-Cut 声画错位与声音设计三作用两条方法论；[技能入口](plugins/minimax-design/skills/audio-transition/SKILL.md)
- **`cinematic-transitions`**：电影感转场技法库，先判断要不要转场再按四层选型，30 张技法卡含可直接复制的中文提示词片段与幅度控制；[技能入口](plugins/minimax-design/skills/cinematic-transitions/SKILL.md)
- **`star-entrance`** 用于明星或重要角色出场的分镜设计。按场面需要选用局部亮相、目击者反应、跟拍或环绕，把剪点落在人物动作和视线变化上。
- **`design-character-lookup`**：覆盖新角色从 0 建档（1:1 正面头肩人脸 → 正/侧/背全身三视图 → 本地 Pillow `compose_character_sheet.py` 无损合图，合图不调用生图），以及已有角色英文名与受保护 `origin` 原始母设定图核查、整套新造型换装三视图与按需本地打码归档（通用素材与关系图谱检索归属 `studio-vault`）。
- **`partial-wardrobe`**：微调已确认造型的单品或装饰。改动在大头像取景之外时只编辑右侧并无损拼回；进入头像画面时同步修改对应可见区域，并作为派生版本归档至 Studio Vault。
- **`fuse-bead-pattern`**：先逐张判断是否要转 Q 版。写实照片用宿主的图片生成工具做 Q 版底稿，已有插画直接处理。再用本地代码生成带坐标、色号和用量的拼豆图纸及透明预览，支持批次共用色号。此 Skill 不启动 Colab。
- **`minimax-design-colab`**（H3 提示词创作与 Colab 云端出片一体）：链接 Google Colab 云端算力运行 ComfyUI（原生 H3 T2V / I2V / Ref2VA 与模块化自定义模型卡）视频工作流，承接 `vault_references` / `from_prompt_binding` 接参，支持采样中途热换镜、实时队列控制、LoRA、增量素材传输、断连恢复与算力自动释放；同时依据 MiniMax H3 官方手册编写制作简报、三段式多模态提示词与分镜并核对时长/画幅/参考槽位限制（本地素材整理仍走 `studio-vault`）。

Windows、macOS 和 Linux 使用同一包。插件优先在宿主系统运行经过账号验证的官方 Colab CLI，兼容当前 Windows 上的 WSL 账户配置。首次打开插件和每次新任务启动都会检查 PyPI 官方版本，按版本隔离安装，用当前账户的官方 `whoami` 验证。升级失败时尝试已验证的 0.8.0 或已有传输。正运行的任务固定其 CLI 与账户。若 Relax Agent 安装在非标准目录，通过 `H3_COLAB_RELAX_MCP` 指定其 `mcp` 目录。

本地资产、人物/场景关系图谱、开放音效/BGM 库与跨窗口剪辑状态机由独立原生 STDIO 服务 `studio_server.py` 驱动，与 `server.py` 共享同一份 SQLite WAL 数据库（`~/.minimax-design/vault/studio.sqlite3`），**零端口、零 Electron、彻底脱离外部 MiniMax Design 桌面客户端**；如需导入历史旧版 Design 本地目录，调用 `studio_project(action="import_design_folder", folder_path=...)` 即可纯静态离线迁移。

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
6. 生成结果保存在本机并通过 `studio_asset` / `studio_deliverable` 登记版本血缘、绑定至对应剧本并纳入跨窗口定稿清理流程。

生成计划可通过 `vault_references` 按槽位直接引用 Studio Vault 资产或精确版本 ID，或通过 `from_prompt_binding` 自动加载 `<提示词>.assets.json` 中已绑定的有序素材。

运行、阶段、错误和清理回执分别写到同一个任务目录的 `status.json`、`run.log`、`events.jsonl` 和 `lease.json`。桌面通知在系统通知可用时发送。后台进程独立于宿主对话。若电脑休眠、断网、关机或 Colab 服务长期不可用，本地监控不能保证立即释放 VM。远端进程有截止时间，VM 释放仍以 Colab 回执为准。

可恢复的上传瞬断自动重试一次，分段下载按文件大小动态放宽超时并最多重试 3 次；`previous_tail` 接点参考视频采用无损 `crf=0` 22 帧音画重叠锚定（`MiniMaxH3AddGuide`），长任务自动在远端脱离后台运行并由本地短 `exec` 增量轮询（支持实时 `/ws` 采样步数与瞬断续接）。终止失败或释放仍未确认时，监控器在 `events.jsonl` 写入 `diagnostic_required`，供后续修复读取。以已有的文件、下载或租约恢复路径处理故障，保留已验证的分段及原任务回执。

### 同一任务分段生成

如果要并行跑两个作品，分别用各自的计划调用 `start_video`。同一 Colab 账号最多同时运行两个独立作业，实际是否分到两台取决于 Colab。插件按作业名称分配、监控、收片和释放，另一台实例可继续运行。

原生 H3 默认每个片段生成三个不同 seed 的候选，使用同一台 GPU。用 `takes: 1` 或 `takes: 2` 可覆盖本次。设置 `continuation: "previous_tail"` 时，每个候选只接自己的上一段。状态里的 `segments` 按 `id` 与下载结果匹配，并记录原 `segment_id` 和候选 `take`。

完整 30 秒横屏 H3 参考生视频默认提交一项 Colab 作业，包含两个各 15 秒的独立提示词。此时省略 `continuation` 会使用 `previous_tail`，也可以显式选 `independent`。接续计划用 `concat_segments` 合并同一 take 的两个原片，按每段 360 帧导出，共 720 帧、30 秒（24 fps）。单段模型卡的时长限制仍适用。

在一次 `plan_video` 调用里用 `segments` 提交 2–16 段。各段支持独立提示词、秒数、种子、参考素材与单段 `continuation`（`previous_tail` / `independent`）覆盖，共享同一台 Colab VM 与 ComfyUI 显存底模缓存。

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

第三方模型可通过 `register_component` / `compose_card` 自由组合权重（支持 `.safetensors`/`.gguf`/`.pt`/`.ckpt`）、SHA 锁定自定义节点包、ComfyUI API 工作流图与自定义引擎分叉（`comfy_repository`）；UI 格式工作流请先在 ComfyUI 中导出为 API 格式后再注册。

可通过 `cache_dir` 复用当前 VM **已经挂载**的可持久化目录。预置权重放置于该目录的 `preseeded/<资产路径>`，固定 ComfyUI checkout 放置于 `comfy/<Git SHA>`，`wheelhouse` 可指向环境对应的离线 wheel 仓。固定版本环境复用已验证的 Python/CUDA 依赖与模型；没挂载缓存的新 VM 会冷启动，完整 BF16 组件约 124 GB，首次的读盘和传输耗时需实测。所有下载受启动时限控制。关闭 Colab VM 后其本地缓存随实例回收。

普通 Colab 也可以通过受管 CLI 配置 `drive_cache_relative`，例如 `H3-Colab/models`。插件先核验 GPU 和可用空间，再挂载 Drive。该目录用于权重和 LoRA，ComfyUI 环境安装在 VM 本地。用 `wheelhouse` 指定与 Python、Torch 和 ComfyUI 版本匹配的预建 wheel 仓。带 SHA-256 的权重在下载时同步校验。

调试时，可用 `plan_video(hold_for_generation=true)` 和 `start_video` 先准备并保留实例。状态变为 `awaiting_generation` 后，`resume_video` 接收原计划或同底模的更新计划，支持更换 LoRA、修改提示词以及按 `sha256` 增量更新发生变化的参考素材。计划仍以作业 ID 和 SHA-256 标识。

作业报错且实例状态待确认时，状态进入 `review_pending`。用 `review_runtime` 的 `inspect`（可选 `probe_exec=True` 实测内核 `exec` 可达性，区分真可用与挂死僵尸会话）核对原会话。确认需要保留实例时记录 `keep`，确认可释放或内核不可达时用 `release` 写明原因，插件再核对提供商的释放回执。

用 `configure_runtime(queue_hook="events")` 设置排队 hook，或在单次计划覆盖。默认把排队、分配、重试和结果写入 `queue-hook.json` 及 `events.jsonl`。选择 `notify` 时，排队阶段结束另发本地通知。

开发资料 [MiniMax 官方 ComfyUI 工作流](https://design.minimax.io/tools/minimax-h3-comfyui) · [原生节点模板](https://docs.comfy.org/tutorials/video/minimax/minimax-h3-native) · [Google 官方 Colab CLI](https://github.com/googlecolab/google-colab-cli)
