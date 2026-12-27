---
name: minimax-design
description: 在豆包工作的本地电脑任务中，用 MiniMax Design（原生 Studio Vault + 计算引擎）查角色关系与跨剧素材、写剧本分镜、高画质与互动式短剧本地剪辑配音，或准备 MiniMax H3 提示词和 Colab 云端 ComfyUI 生成。
---

# MiniMax Design

本插件随包内置 MiniMax Design 全部 16 项专业技能（连同本总控入口共 17 项）；本地 **Studio Vault 素材/关系图谱/音频/成片账本**（`minimax-design` / `studio_server.py`）与 **计算/生成/剪辑引擎**（`minimax-design-compute` / `server.py`）均已彻底脱离外部桌面客户端，在 **PC 桌面端豆包工作「本地电脑」模式** 中以原生双 STDIO 连接器零依赖运行。

## 同包技能路由

- 本地素材资产创建、不可变版本血缘、多对人物/场景关系图谱、跨剧复用检索与类 Git 提示词绑定：`studio-vault`（调用 `studio_entity` / `studio_relation` / `studio_asset` / `studio_search` / `prompt_asset_bindings`）。
- 角色从 0 新建资产（可用照片直接作 1:1 左侧大头照、确需清理仅最小改动 → 全身三视图 → 本地无损合图）与已有角色英文名核查、整套换装和打码三视图：`design-character-lookup`；仅微调局部单品或配饰：`partial-wardrobe`。
- 写剧本、改剧本、运镜与调度：`camera-movement`；主角或重要角色亮相：`star-entrance`。
- 撰写或优化 Seedance 2.5 / 通用视频分镜提示词：`sd25-pe`；场景参考图与跨剧空景静帧：`scene-reference`；已有完整母稿拆段与同步修订：`split-video-draft`；逐段续写下一段分镜、自动推荐垫图与已有声纹/音色：`continue-video-prompt`。
- 人物表演微表情复核：`micro-expression-video-generator`；截拳道近身格斗编排：`higgsfield-fight-scene`。
- 本地高画质剪辑、互动式短剧无字幕门禁剪点与 HTML 对白时码（含可选小红书小工具分发适配）、开放式 SFX/BGM 音效库、双语字幕与类 Git 成片账本：`edit-from-source`。
- 本地离线人声/特效声/纯音乐无损分轨、区间去 BGM、流式换 BGM 与视频零重编码回填：`audio-separation`。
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
