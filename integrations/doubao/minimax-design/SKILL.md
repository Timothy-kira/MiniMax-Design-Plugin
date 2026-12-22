---
name: minimax-design
description: 在豆包工作的本地电脑任务中，用 MiniMax Design（原生 Studio Vault + 计算引擎）查角色关系与跨剧素材、写剧本分镜、高画质本地剪辑配音、或准备 MiniMax H3 和 Colab 生成。
---

# MiniMax Design

本插件随包内置 MiniMax Design 全部 14 项创作与剪辑技能；本地 **Studio Vault 知识图谱/资产/音频/成片账本**（`minimax-design` / `studio_server.py`）与 **计算/生成/剪辑引擎**（`minimax-design-compute` / `server.py`）均已彻底脱离外部桌面客户端，在 **PC 桌面端豆包工作「本地电脑」模式** 中以原生双 STDIO 连接器零依赖运行。

## 同包技能路由

- 查角色档案、多语别名、原始母设定、跨剧复用与人物关系图谱：`design-character-lookup`（调用 `studio_entity` / `studio_relation` / `studio_asset` / `studio_search`）；仅微调局部造型：`partial-wardrobe`。
- 写剧本、改剧本、运镜与调度：`camera-movement`；主角或重要角色亮相：`star-entrance`。
- 撰写或优化视频分镜提示词：`sd25-pe`；场景参考图与跨剧空景静帧：`scene-reference`；分镜拆段与同步修订：`split-video-draft`。
- 人物表演微表情复核：`micro-expression-video-generator`；截拳道近身格斗编排：`higgsfield-fight-scene`。
- 本地高画质剪辑、开放式 SFX/BGM 音效库、双语字幕、类 Git 剪辑账本与可重复挂起定稿清理：`edit-from-source`。
- 本地离线人声/特效声/纯音乐无损分轨、区间去 BGM、流式换 BGM 与视频零重编码回填：`audio-separation`。
- MiniMax H3 制作手册与资产工作流：`minimax-h3-design`；Colab GPU H3／ComfyUI 作业：`minimax-design-colab`。
- 拼豆图纸生成：`fuse-bead-pattern`。

## 跨窗口成片定稿与挂起协议

在新建剧本、切换集数或开始新剪辑前，先调用 `studio_deliverable(action="pending", window_id=...)`（或读取 `studio_script` / `colab_overview` 附带的 `pending_final_sessions`）：
- 若存在待定稿会话，温和列出候选成片与已挂起次数，询问用户「选定 1 个或多个成片并清理 / 这次先挂起（可无限次继续挂起）/ 整轮作废」；
- 用户选择挂起时调用 `studio_deliverable(action="defer", session_id=..., window_id=...)`，**当前窗口后续不再重复打扰**；
- 仅在用户明确确认后，才执行 `preview_finalize` → `finalize_and_clean`（永久保留成片、轻量类 Git 账本及全部共享母资产/SFX/BGM）。

## 运行态与连接排查

- **确认运行模式**：本地自定义 STDIO 连接器仅在 **PC 桌面端豆包工作「本地电脑」模式** 挂载；手机远程或云端沙箱会话不会挂载桌面端连接器。
- **确认 STDIO 表单字段**：「命令」栏只填 Python 可执行文件路径，「参数」栏按行分别填写 `-B` 与对应脚本路径（`studio_server.py` 与 `server.py`）。
