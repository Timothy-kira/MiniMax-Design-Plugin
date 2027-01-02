---
name: script-writing
description: 用于短剧灵感讨论、写剧本与改剧本，结合 Studio Vault 人物关系图谱与跨窗口成片状态核对，衔接本地 Markdown 剧本成稿、当前稿最小修订、版本快照留痕及后续分镜与运镜设计。
---

# 短剧剧本创作与改稿

讨论灵感、寻找方向、积累参考时只推进当下的探索；询问技能怎么用、仅提到技能名称时只回答问题。用户单独指定交付物时，按其指定范围执行。

## 工作流程

### 剧本创作与改稿

- **剧本、人物关系与跨窗口成片核对。** 开写新剧本、切换集数或新开窗口前，先查 `studio_deliverable(action="pending", window_id=...)`（或读取 `studio_script(action="list")` 附带的 `pending_final_sessions`）：若有未定稿剪辑会话，先温和询问用户定稿清理还是本次挂起（`action="defer"` 支持无限次挂起且当前窗口不再打扰）。同时用 `studio_script(action="overview", script_id=...)` 和 `studio_relation(action="between", entities=[...])` 拉取已记录的多对人物关系、双视角态度、信息差与可跨剧复用的场景/角色母版。写新场时，在剧本备注里标出「人物关系」「本场走向」，保留已定的暧昧、误会或悬念。局部改稿只复核受影响的场次。
- **从动机写表演。** 先问角色此刻想得到、掩饰或弄明白什么，再选能让观众看懂的动作、表情和台词语气。比如角色原想让对方讨厌自己，却发现自己总在想对方，他问出口时可以带着连自己都吓一跳的怀疑。编剧备注留在剧本层；拆分镜时只写可见的反应、可听的语气和已确定的对白或心声。
- **让最后一拍承担收尾。** 根据本场的情绪落点和下一场的开头选择最后一个画面或声音。比如角色犹豫后发出一句难以启齿的问题，消息气泡出现就能收住。交稿前连看相邻场的结尾，避免习惯性追加「切黑」。用户指定切黑，或黑场本身有明确的叙事作用时使用。

### Markdown 成稿、最小修改与下游衔接

灵感讨论转入「写剧本」时，用当前确认的内容写完整剧本，按场景交代地点、时段、人物动作、旁白和台词。剧本成稿保存为本地 Markdown 草稿并给出文件链接；每次修改剧本，以当前稿或用户点名的版本为底，只改点名内容及必要衔接。同步更新本地 Markdown；已有下游场景提示词时，仅同步受影响的部分。转入分镜与运镜设计时，将这份草稿及已确定的图片、创作意图衔接 [camera-movement](../camera-movement/SKILL.md) 与 [sd25-pe](../sd25-pe/SKILL.md)（或 [minimax-design-colab](../minimax-design-colab/SKILL.md)）。

- **剧本版本记录。** 写完或修订剧本 `.md` 后调用 `prompt_asset_bindings(action="snapshot", doc_kind="script", summary=...)` 留痕；不再使用的旧版用 `action="mark", lifecycle="discarded"` 打标，防止跨 Agent 误选；查版本史与改动用 `history` / `diff`。
