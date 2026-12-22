---
name: design-character-lookup
description: 从 Studio Vault 查找角色档案、多语别名、人物关系图谱、原始母设定图与跨剧本复用素材。用户要给角色穿一整套新造型、制作打码三视图或归档造型时使用；整套换装用含大头像的完整原图生成，再打码。
---

# 查找角色、关系图谱与素材（Studio Vault 原生流程）

1. **优先查询原生 Studio Vault（零桌面端、毫秒命中）**：
   - 用户使用了尚未确认英文名的角色代称（如「小哈」「狼王」）时，先调用 `studio_entity(action="resolve", name=用户原话)` 或 `studio_entity(action="profile", entity=...)` 直接拿到规范英文名、全部别名（如 `小哈 ↔ Kaelen ↔ Kaelan`）、受保护原始母设定 `origins`、参演剧本与关系网。
   - 需要查多对人物关系、双视角态度、信息差或共同参演场景时，调用 `studio_relation(action="between", entities=[...], script_id=...)`、`network` 或 `timeline`。
   - 跨剧本检索角色造型、空景、道具或可复用资产时，调用 `studio_search(query=..., scope="reusable"|"universe"|"current_script", entity=..., asset_tier=..., exclude_script_id=...)`；拉取角色全部原始母设定直调 `studio_asset(action="origins", entity=...)`。
   - 需要批量并发读取多个实体、剧本和资产时，合并进 `studio_read_batch` 一次返回。
   - 尚有未登记的历史本地目录时，用 `studio_project(action="scan", root_path=...)` 自动吸收目录内的剧集索引、剪辑工程、音频库与提示词绑定；有旧版 MiniMax Design 本地 `store/` 目录需离线迁移时，用 `studio_project(action="import_design_folder", folder_path=...)`（无需安装或打开旧版桌面端）。查找未入库的磁盘文件仍可用 `find_local_assets(root=指定目录, prefix=文件名前缀)`。
2. **版本、归档与原始母资产保护**：
   - 新生成或新导入的角色原图（含大头像完整母版）用 `studio_asset(action="register", path=..., asset_tier="origin", kind="image", category="character_sheet", reuse_scope="universe", entity=...)` 登记（默认原地零拷贝 `reference`，不搬动文件；重要母版需快照留底时传 `storage="snapshot"` 走跨平台 CoW/硬链接）。
   - 换装或打码派生图用 `asset_tier="variant"` 并填 `parents=[母版 asset_id/version_id]` 记录完整血缘（`lineage`），切勿覆盖 `origin` 母版。删除或丢弃前先查 `studio_asset(action="usage", asset=...)`，防止误动跨剧本资产。
   - 一次肉眼核对多张候选图时，调用 `studio_asset(action="pack", assets=[...], output=...)` 一步生成联络表。
3. **统一英文名与连续编号**：
   - 分镜、提示词和素材职责统一使用已核实的英文名。按实际引用顺序给素材连续编号，每张图注明负责哪个角色或场景、参考哪些特征。沿用用户已明确指定的角色或素材版本。
4. **跨 Agent 提示词素材绑定、版本标记与场次顺序（`<提示词>.assets.json` / `prompt-sequence.json`）**：
   - 查某份已有分镜提示词的素材顺序、当前有效版本或前后场/分段关系时，先调用 `prompt_asset_bindings(action="get", prompt_path=...)`（会自动检查 Studio Vault 是否有新版本并在 `outdated_assets` 提醒）、`action="list"` 或 `action="sequence"`。
   - 写完或修改带 `@图片N`/`@视频N`/`@音频N` 的提示词 `.md` 后，立即调用 `prompt_asset_bindings(action="bind", prompt_path=..., assets=[...], summary=...)` 持久化有序素材并双向同步入 Studio Vault；废弃旧版用 `action="mark", lifecycle="discarded"`（或 `superseded`），对比两版用 `action="diff"`。
5. **换装与局部微调**：
   - 给角色穿一整套新造型（如「这一套给他穿」）时，走[角色换装与三视图](references/wardrobe-turnaround.md)。用 `studio_asset(action="origins", entity=...)` 查出的完整原始设定图一次换好大头像与三视图，核对各视角后再给右侧正面和侧面的整颗头打码。
   - 在已确认的造型上微调单品或装饰时，走[局部换装](../partial-wardrobe/SKILL.md)。根据改动是否影响大头像取景内的外观决定编辑范围；用户明确指定的区域和打码范围优先。
