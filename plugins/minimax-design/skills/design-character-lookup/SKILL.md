---
name: design-character-lookup
description: Resolve character aliases and original character sheets for storyboards and asset assignments. Use also when fitting a new outfit to an established character, preparing a masked turnaround, or saving the finished look to the Design canvas.
---

# 查找画布角色与素材

1. 用户使用了尚未确认英文名的角色代称时，先用 `ensure_design` 核对连接。在 Design 工具会话中用 `list_projects` 取得项目 ID，`open_project` 打开对应项目。同一会话中继续查询该项目即可，切换项目或新建会话时重新确认。用 `composition_search(text=用户原话)` 匹配角色标注中的「外号」「别名」和名称。完整代称无结果时，再用有辨识度的共同词干搜索。
通过插件计算服务检索时，调用 `design_asset_search(project_id=…, text=…)`，翻页沿用查询条件并传回 `nextCursor`。查找本地参考图、工作目录或任务输出可用 `find_local_assets(root=指定目录, prefix=文件名前缀)`。首次按目录建立文件清单，查看 `scanned_at` 判断快照时间。新增、重命名、删除素材，或需要最新结果且 `refresh_recommended=true` 时，从首页以 `refresh=true` 重新扫描。首次扫描默认最多访问 20 万个目录项、60 秒；可以指定较小的目录或调整 `max_entries` 和 `scan_timeout_seconds`。刷新超出预算时，仍可使用上次完整索引和已有游标继续翻页。清理缓存时，使用 `clear_local_asset_index(root=指定根目录)` 回收该目录的索引。命中的本地路径只说明文件存在，角色归属仍核对画布记录。

2. 搜索命中的属性足够确认英文名时直接采用。需要多个角色或场景的成员时，用 `composition_get(compositionIds=[…])` 每批至多读 20 个，按 ID 核对结果。对 `membersOmitted` 的条目缩小批次或单独分页；逐项保留错误，按需处理。成员快照可提供当前资源与版本，仅在需要额外版本详情时用 `resource_get(versionIds=[…])` 分批读取。多个同名结果用项目、来源和角色关系核对。画布仍无法消歧时，只询问尚未确定的对应关系。
3. 分镜、提示词和素材职责统一使用已核实的英文名。按实际引用顺序给素材连续编号，每张图注明负责哪个角色或场景、参考哪些特征。沿用用户已明确指定的角色或素材版本。

用户要求把多张已选素材放进同一张画布时，可用一次 `deliver`，给每份来源、资源及对应位置填写相同的 key。已有版本直接引用 versionId。替换已有位置时按资源 ID 和基准版本提交 `new_version`。不同项目分别处理。

在已确认的造型上换鞋、换单品或只改右侧三视图，使用[局部换装](../partial-wardrobe/SKILL.md)，从用户指定的当前造型取原像素。

衣物参考、整套角色换装或三视图头像打码，按[角色换装与三视图](references/wardrobe-turnaround.md)处理。角色姓名相符之后，还要核对所用图片确实是该角色的原始设定图。

用户说「按规则换到角色身上」时，将清晰、未打码的原始角色设定图与本次确认的衣物图交给生成工具，沿用原图脸型、发型发色、耳形、身形和三视图排版。先在清晰的换装结果中核对五官、耳形和服装，再用本地像素工具另存交付副本，只给右侧正面和侧面全身像的整颗头打满马赛克，保留独立大头像与背面视图。若用户另行指定打码范围，则按当次要求执行。
