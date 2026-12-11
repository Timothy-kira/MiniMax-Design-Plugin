---
name: minimax-design
description: 在豆包工作的本地电脑任务中，用 MiniMax Design 查短剧素材、写剧本和分镜、用原片剪辑，或准备 MiniMax H3 和 Colab 生成。
---

# MiniMax Design

本插件随包内置 MiniMax Design 全部 14 项创作与剪辑技能；本地画布读写与视频计算能力在 **PC 桌面端豆包工作「本地电脑」模式** 中配合已登记的 `minimax-design` 和 `minimax-design-compute` 自定义 STDIO 连接器使用，按当前工具列表中的实际注册名称调用。

## 同包技能路由

根据当前任务优先读取并执行同包对应的业务技能（若采用本机目录同步方式，也可从 `%LOCALAPPDATA%/MiniMaxDesign/installer/doubao-work/skills` 或 `~/.cache/MiniMaxDesign/installer/doubao-work/skills` 读取对应技能文件）：

- 查角色和画布素材、整套换装或打码三视图：`design-character-lookup`；仅微调已有造型局部细节：`partial-wardrobe`。
- 写剧本、改剧本、运镜与调度：`camera-movement`；主角或重要角色亮相：`star-entrance`。
- 撰写或优化视频分镜提示词：`sd25-pe`；场景参考图与空景静帧：`scene-reference`；分镜按时长拆段与同步修订：`split-video-draft`。
- 人物表演微表情复核：`micro-expression-video-generator`；截拳道近身格斗编排：`higgsfield-fight-scene`。
- 原片导入、粗剪、音轨、双语字幕与剧集索引：`edit-from-source`。
- 本地离线人声/伴奏无损分离、区间去背景音乐、流式换 BGM 与视频零重编码回填：`audio-separation`。
- MiniMax H3 制作手册与画布工作流：`minimax-h3-design`；Colab GPU H3／ComfyUI 作业：`minimax-design-colab`。
- 拼豆图纸生成：`fuse-bead-pattern`。

调用原生画布工具时，先调用 `list_projects` 获取目标项目 ID：若当前项目工具参数声明了 `projectId`（STDIO 连接器），在每次调用中显式传入 `projectId`；若未声明 `projectId`（直连本地 HTTP 服务），先调用 `open_project(projectId=...)` 选中目标项目，再调用后续项目工具。计算连接器按各工具实际 `inputSchema` 传参（例如 `design_asset_search` 使用 `project_id`）。

## 运行态与连接排查

若缺少必填参数、目标项目未选中，或当前会话中未挂载 `minimax-design`／`minimax-design-compute` 工具，先向用户明确说明缺项并引导处理，不得编造画布数据或调用结果：

- **确认运行模式**：本地自定义 MCP 连接器仅在 **PC 桌面端豆包工作「本地电脑」模式** 中挂载；手机远程控制或云端沙箱会话（`cloud_vm` / `multi_env`）不会挂载桌面端自定义连接器。
- **确认当前配置目录**：多配置环境下，自定义连接器按豆包配置隔离；确认当前使用的豆包配置（如 `Default`）已登记并启用 `minimax-design` 与 `minimax-design-compute`。
- **确认 STDIO 表单字段**：若连接器提示启动失败，检查「命令」栏只填 Python 可执行文件路径，「参数」栏按行分别填写 `-B` 与对应脚本路径，不要把 `-B` 或连接器名填进命令栏。

## 示例提问

- 用当前剧本和画布上两位角色的参考图写 9:16 分镜，标清机位、台词和心声。
- 用本地原片做一版粗剪，保留原声，给对白加中英双语字幕。
- 把定稿分镜和画布素材整理成 H3 生成计划，核对参考槽位、片段时长和模型卡。
