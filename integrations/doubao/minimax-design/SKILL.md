---
name: minimax-design
description: 在豆包工作的本地电脑任务中，用 MiniMax Design 查短剧素材、写剧本和分镜、用原片剪辑，或准备 MiniMax H3 和 Colab 生成。
---

# MiniMax Design

在豆包工作中选择「本地电脑」。使用已登记的 `minimax-design` 和 `minimax-design-compute` 连接器，按当前工具列表中的注册名称调用。

## 读取工作流

从本机 MiniMax Design 安装目录读取适用技能的 `SKILL.md` 和它明确引用的文件。Windows 的根目录为 `%LOCALAPPDATA%/MiniMaxDesign/installer/doubao-work/skills`，其他桌面系统默认为 `~/.cache/MiniMaxDesign/installer/doubao-work/skills`。相对路径以原技能所在目录为准。用本机文件工具展开环境变量并查找文件。

- 查角色和画布素材读取 `design-character-lookup`。改已有造型的局部细节再读 `partial-wardrobe`。
- 写剧本、分镜或运镜时根据任务读取 `camera-movement`、`sd25-pe`、`scene-reference` 或 `split-video-draft`。人物表演复核读取 `micro-expression-video-generator`。
- 原片导入、粗剪、音轨和字幕读取 `edit-from-source`。
- MiniMax H3 画布工作读取 `minimax-h3-design`，H3／Colab 作业读取 `minimax-design-colab`。
- 其他任务按本机已安装技能的名称和描述选择对应工作流。

调用原生画布工具时，先调用 `list_projects` 获取目标项目 ID：若当前项目工具参数声明了 `projectId`（STDIO 连接器），在每次调用中显式传入 `projectId`；若未声明 `projectId`（直连本地 HTTP `http://127.0.0.1:18810/mcp`），先调用 `open_project(projectId=...)` 选中目标项目，再调用后续项目工具。计算连接器按各工具实际参数填写，例如 `design_asset_search` 使用 `project_id`。

## 连接排查要点

缺少 `minimax-design` 或 `minimax-design-compute` 工具时，按实际现象逐项核对并直接报告缺失的名称或路径：

- **确认运行模式**：自定义本机 MCP 连接器仅在 **PC 桌面端豆包工作「本地电脑」模式** 中挂载；从手机端远程控电脑或云端沙箱（`cloud_vm` / `multi_env`）发起的会话不会加载桌面端自定义连接器。
- **确认当前配置目录**：多账号/多配置环境下，自定义连接器与技能按配置隔离；确认当前使用的豆包配置（如 `Default`）与 `doubao-work-connectors.json` 中的 `skills_dir` 及登记连接器的配置一致。
- **确认 STDIO 表单字段**：若连接器提示启动失败，检查「命令」栏只填 Python 可执行文件路径，「参数」栏按 `args` 逐条填写（`-B` 与脚本路径分两行），不要把 `-B` 填进命令栏。

## 示例提问

- 用当前剧本和画布上两位角色的参考图写 9:16 分镜，标清机位、台词和心声。
- 用本地原片做一版粗剪，保留原声，给对白加中英双语字幕。
- 把定稿分镜和画布素材整理成 H3 生成计划，核对参考槽位、片段时长和模型卡。
