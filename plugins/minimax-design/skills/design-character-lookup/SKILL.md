---
name: design-character-lookup
description: 查找画布角色、英文名和原始设定图。用户要给角色穿一整套新造型、制作打码三视图或归档造型时使用；整套换装用含大头像的完整原图生成，再打码。
---

# 查找画布角色与素材

1. 用户使用了尚未确认英文名的角色代称时，查实际项目中的「外号」「别名」和名称。用 `design_asset_search` 查询已知项目，首次调用会自动连接 Design；未确认项目时先列出项目。直接使用原生 Design 工具时，按宿主要求用 `list_projects`、`open_project` 后再调用 `composition_search(text=用户原话)`。完整代称无结果时，再用有辨识度的共同词干搜索。

   在豆包工作中，从 `list_projects` 确认项目 ID。调用原生 Design 连接器时，按工具参数在每次项目操作中传入 `projectId`，例如 `composition_search(projectId=…, text=…)`。计算连接器的 `design_asset_search` 则使用 `project_id`。

   通过插件计算服务检索时，调用 `design_asset_search(project_id=…, text=…)`，翻页沿用查询条件并传回 `nextCursor`。查找本地参考图、工作目录或任务输出可用 `find_local_assets(root=指定目录, prefix=文件名前缀)`。首次按目录建立文件清单，查看 `scanned_at` 判断快照时间。新增、重命名、删除素材，或需要最新结果且 `refresh_recommended=true` 时，从首页以 `refresh=true` 重新扫描。首次扫描默认最多访问 20 万个目录项、60 秒；可以指定较小的目录或调整 `max_entries` 和 `scan_timeout_seconds`。刷新超出预算时，仍可使用上次完整索引和已有游标继续翻页。清理缓存时，使用 `clear_local_asset_index(root=指定根目录)` 回收该目录的索引。命中的本地路径只说明文件存在，角色归属仍核对画布记录。

2. 搜索命中的属性足够确认英文名时直接采用。需要多个角色或场景的成员时，用 `design_asset_members`（或原生 `composition_get(compositionIds=[…])`）每批至多读 20 个，按 ID 核对结果。`design_asset_members` 会在本地项目 `store/` 存在对应版本文件时直接附带 `local_path`，无需再逐个手工拼接路径。对 `membersOmitted` 的条目缩小批次或单独分页；逐项保留错误，按需处理。成员快照可提供当前资源与版本，仅在需要额外版本详情时用 `resource_get(versionIds=[…])` 分批读取。多个同名结果用项目、来源和角色关系核对。画布仍无法消歧时，只询问尚未确定的对应关系。
3. 分镜、提示词和素材职责统一使用已核实的英文名。按实际引用顺序给素材连续编号，每张图注明负责哪个角色或场景、参考哪些特征。沿用用户已明确指定的角色或素材版本。
4. **跨 Agent 提示词素材绑定、版本标记与场次顺序（`<提示词>.assets.json` / `prompt-sequence.json`）**：
   - 查某份已有分镜提示词的素材顺序、当前有效版本或前后场/分段关系时，**先调用 `prompt_asset_bindings(action="get", prompt_path=...)`**、`action="list"`（默认自动隐藏 `discarded`/`superseded` 废弃版本并按场次/段序输出）或 `action="sequence"`，直接读取已绑定的有序本地路径、校验指纹与 Design ID，避免反复扫描工作区、跨多个项目盲查或误选旧废弃稿。需要一次肉眼核对多张已绑定图片时，用 `prompt_asset_bindings(action="pack", prompt_path=...)` 一步生成单张 `≤ 1800px` 带编号标签的联络表，看图后随手清理该临时联络表。
   - 写完或修改带 `@图片N`/`@视频N`/`@音频N` 的提示词 `.md` 后，立即调用 `prompt_asset_bindings(action="bind", prompt_path=..., assets=[...], summary=...)` 持久化有序素材与本次版本快照；废弃不再使用的旧版提示词时用 `action="mark", lifecycle="discarded"`（或 `superseded`）打标，对比两版差异用 `action="diff"`。

用户要求把已有画布素材放进同一项目的另一张画布时，先核对选中的 `versionId` 仍是该资源的当前版本。可用 `place_design_asset(project_id, composition_id, version_id, role)` 按引用放置；直接调用 Design 时，用 `deliver` 的 `versionId` 来源和 `mode: "reuse"`，给来源、资源及位置填写相同的 key。可一次交付多个素材。替换已有位置时按资源 ID 和基准版本提交 `new_version`。不同项目分别处理。

要把本地图片、音频或视频直接导入目标 Design 项目和画布时，直接调用 `deliver_asset_to_design(project_id, paths, composition_id=...|composition_name=..., role="参考图")`。该工具会自动唤醒客户端并打开即使在界面上未打开的目标项目（不再因 `PROJECT_NOT_OPEN` 需要用户手动点开），按文件魔数修正误命名后缀（如 JPEG 被存为 `.png`），并在验证落库后自动清理暂存副本。需要提前切换或打开指定项目时，也可调用 `ensure_design(project_id=...)` 或 `ensure_design(project_name="项目名")`。

本地参考图在项目索引中记录原文件路径。已有画布版本时记下 Design 项目和版本 ID，可继续引用同一份画布文件。文件名相同只提供线索，确认具体素材后再复用。画布位置跟随资源的当前版本，遇到历史版本时先核对用户要用的画面。

给角色穿一整套新造型（如「这一套给他穿」）时，走[角色换装与三视图](references/wardrobe-turnaround.md)。用清晰的完整原始设定图一次换好大头像与三视图，核对各视角后再给右侧正面和侧面的整颗头打码。衣物提取与独立打码也见该流程。

在已确认的造型上微调单品或装饰时，走[局部换装](../partial-wardrobe/SKILL.md)。根据改动是否影响大头像取景内的外观决定编辑范围；用户明确指定的区域和打码范围优先。
