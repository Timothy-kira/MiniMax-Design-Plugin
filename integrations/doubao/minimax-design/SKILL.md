---
name: minimax-design
description: 在豆包工作的本地电脑任务中，用 MiniMax Design（原生 Studio Vault + 计算引擎）查角色关系与跨剧素材、写剧本分镜、高画质与互动式短剧本地剪辑配音，或准备 MiniMax H3 提示词和 Colab 云端 ComfyUI 生成。
---

# MiniMax Design

本插件随包内置 MiniMax Design 全部 19 项专业技能（连同本总控入口共 20 项）；本地 **Studio Vault 素材/关系图谱/音频/成片账本**（`minimax-design` / `studio_server.py`）与 **计算/生成/剪辑引擎**（`minimax-design-compute` / `server.py`）均已彻底脱离外部桌面客户端，在 **PC 桌面端豆包工作「本地电脑」模式** 中以原生双 STDIO 连接器零依赖运行。

## 云主机与本机双环境防混乱纪律（开工必读）

当会话曾开启过「云主机（`vm` / `/home/user`）」或从移动端接力时，新回合可能默认落在 `vm` 环境，且每个聊天窗口的默认 `project_directory` 会变成随机的 `Doubao\chats\<日期>\new-chat-*`。为防止文件在云主机与本机之间来回搬运、散落多处或分裂出两套 Vault，必须遵守三条规则：

1. **本机唯一真源（先切本机再动手）**：若当前绑定了在线的本机电脑环境（`client:...`），**开工第一步先确认/切换至本机环境，并在切换后执行一次 `tool_search` 刷新本机 MCP 连接器目录**。严禁在云主机 `/home/user/` 下运行本插件脚本另建空 `studio.sqlite3`，或把正式提示词、素材和剪辑成片留在云主机。
2. **固定项目 `root_path` 收口（绝不散落聊天临时目录）**：先调用 `studio_project(action="resolve_workspace", name=<项目名>)`（或 `action="list"`）读取该项目在 Studio Vault 中的唯一本地 `root_path`：
   - **正式分镜/剧本（`.md` + `.assets.json`）与剪辑成片（`.mp4`）** 统一落盘到该项目的 `root_path`（或其明确子目录）；
   - **正式复用素材（角色设定、打码图、场景、道具、声纹）** 统一放在 `<root_path>/assets/`（若素材来自 `https://` 链接，直接调 `studio_asset(action="register", path="https://...", project_id=..., filename=...)` 一步幂等归档入 `<root_path>/assets/`）；
   - **切勿**把正式产出随手存进宿主的聊天默认目录（`Doubao\chats\...`）、`Downloads` 或 `.doubao\...\workspace` 临时目录。
3. **免手工重复下载 `https://` 附件**：聊天中的 `https://` 视频/音频附件链接可直接传给 `inspect_edit_audio`、`inspect_edit_media`、`extract_edit_dialogue`、`assemble_edit_video`、`probe_edit_media`、`process_audio_bgm`——插件自动在 `~/.minimax-design/cache/downloads/` 按 SHA-256 单次缓存复用，无需手写 `curl` / `Invoke-WebRequest` 往项目目录塞临时副本。
4. **声音绝不画波形图、剪辑绝不多代重编**：查人声/气口/动作声/静音切点直接调 `inspect_edit_audio`（或 `edit_cli.py audio`）读结构化 JSON，严禁手写脚本画波形图再放大；台词转写直接调零配置的 `extract_edit_dialogue(source=...)`；多轮微调剪辑与烧字幕始终从原始母片一步合片，严禁把上一版预览 MP4 反复二次重压。

## 同包技能路由

- 本地素材资产创建、不可变版本血缘、多对人物/场景关系图谱、跨剧复用检索与类 Git 提示词绑定：`studio-vault`（调用 `studio_entity` / `studio_relation` / `studio_asset` / `studio_search` / `prompt_asset_bindings`）。
- 角色从 0 新建资产（可用照片直接作 1:1 左侧大头照、确需清理仅最小改动 → 全身三视图 → 本地无损合图）与已有角色英文名核查、整套换装和打码三视图：`design-character-lookup`；仅微调局部单品或配饰：`partial-wardrobe`。
- 短剧灵感讨论、写剧本与改剧本（含人物关系拉取与 Markdown 版本快照）：`script-writing`。
- 电影感运镜、机位构图、10 家族 19 种运镜技法与模型降级替代、多镜连续性及白模预演：`camera-movement`；主角或重要角色亮相：`star-entrance`；迪士尼动画十二原则表演与镜头节奏导演：`animation-director`。
- 撰写或优化 Seedance 2.5 / 通用视频分镜提示词：`sd25-pe`；已有完整母稿拆段与同步修订：`split-video-draft`；逐段续写下一段分镜、自动推荐垫图与已有声纹/音色：`continue-video-prompt`。
- 人物表演微表情复核：`micro-expression-video-generator`；截拳道近身格斗编排：`higgsfield-fight-scene`。
- 本地高画质剪辑（VLM 原尺寸直读镜头/声音/局部放大检视 `inspect_edit_media`、自带同步原声与异分辨率适配及单段缓存的 `assemble_edit_video`、无 MCP 时自举 `edit_cli.py`）、互动式短剧无字幕门禁剪点与 HTML 对白时码（含可选小红书小工具分发适配）、开放式 SFX/BGM 音效库、双语字幕与类 Git 成片账本：`edit-from-source`。
- 转场选型与描述（要不要转场的判断层 + 无痕链接 / 速度节奏形变 / 遮蔽光影 / 结构合成四层技法卡与 8 个分屏变体）：`cinematic-transitions`。
- 音乐结尾淡出与余音拖尾、按节拍对齐延长配乐、两首音乐衔接转场，以及 J-Cut / L-Cut 声画错位与声音设计方法论：`audio-transition`。
- 本地离线人声/特效声/纯音乐无损分轨、区间去 BGM、区间去杂音人声（`remove_vocals`）、流式换 BGM 与视频零重编码回填：`audio-separation`。
- MiniMax H3 提示词规范与输入约束自检：`minimax-h3-design`；链接 Google Colab 云端算力运行 ComfyUI（含 `vault_references` / `from_prompt_binding` 接参）：`minimax-design-colab`。
- 拼豆图纸生成：`fuse-bead-pattern`。

## 跨窗口成片定稿与挂起协议

在新建剧本、切换集数或开始新剪辑前，先调用 `studio_deliverable(action="pending", window_id=...)`（或读取 `studio_script` / `colab_overview` 附带的 `pending_final_sessions`）：
- 若存在待定稿会话，温和列出候选成片与已挂起次数，询问用户「选定 1 个或多个成片并清理 / 这次先挂起（可无限次继续挂起）/ 整轮作废」；
- 用户选择挂起时调用 `studio_deliverable(action="defer", session_id=..., window_id=...)`，**当前窗口后续不再重复打扰**；
- 仅在用户明确确认后，才执行 `preview_finalize` → `finalize_and_clean`（永久保留成片、轻量类 Git 账本及全部共享母资产/SFX/BGM）。

## 运行态与连接排查

- **确认运行模式**：本地自定义 STDIO 连接器仅在 **PC 桌面端豆包工作「本地电脑」模式** 挂载；手机远程或云端沙箱会话不会挂载桌面端连接器。
- **确认 STDIO 表单字段**：「命令」栏只填 Python 可执行文件路径，「参数」栏按行分别填写 `-B` 与对应脚本路径（`studio_server.py` 与 `server.py`）。
- **个人插件升级与 `skill name already exists` 重名排障**：使用个人插件 ZIP（`minimax-design-doubao-plugin-v<版本>.zip`）时，**不要**再把同包技能放进 `.user_skills`（豆包客户端会自动把 `.user_skills/*` 上传成账号下的独立「个人技能」，与插件内技能重名冲突）。若更新插件时报 `skill name already exists`：① 先运行 `python install.py --doubao-work` 自动清理本机 `.user_skills` 重复副本以停止客户端后台重传；② 只有 SDK 日志确实报出 `623010003` 重名错误码时，才说明云端真存在同名独立个人技能，此时到「插件 · 技能 · 伙伴 → 技能 → 我的技能」删除那个**独立技能**；`.user_skills` 下的同名目录是豆包给已装个人插件放置的本地副本，删它等于删插件自己的技能，不要动；查不到同名独立技能就直接做 ③；③ 到「插件 · 技能 → 添加 → 上传插件」上传该 ZIP，在提示里选「上传并替换」（切勿点「新建个人插件」或到「技能」页上传插件整包）。
