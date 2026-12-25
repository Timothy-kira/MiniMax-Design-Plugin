---
name: design-character-lookup
description: 核对角色英文名与受保护原始母设定图，专责给角色穿一整套新造型、生成含大头像的三视图、核对版型穿法并按需本地打码归档。通用素材整理、关系图谱与跨剧本检索请使用 studio-vault；仅微调单品或配饰请使用 partial-wardrobe。
---

# 角色设定核查与整套换装三视图

本技能聚焦**角色身份原图核对 + 整套新造型换装与打码三视图**；全库的宇宙/剧本/多对关系图谱、道具/场景跨剧复用与提示词绑定请使用 [studio-vault](../studio-vault/SKILL.md)。

1. **先从 Studio Vault 锁定规范英文名与完整原始母设定图**：
   - 用户给出角色代称（如「小哈」「狼王」）时，调用 `studio_entity(action="resolve", name=用户原话)` 获取规范英文名与全部别名；
   - 调用 `studio_asset(action="origins", entity=规范英文名)` 拉取**含完整清晰左侧大头像的 `origin` 原始母设定图**（不要拿已打码或二次压缩的派生图当底稿）。若需一次核对多张候选设定图，用 `studio_asset(action="pack", assets=[...], output=...)` 生成联络表。
2. **整套换装与三视图生成**：
   - 给角色穿一整套新造型（如「这一套给他穿」）时，按 [角色换装与三视图](references/wardrobe-turnaround.md) 执行：以完整清晰的身份原图一次换好左侧大头像与右侧正面/侧面/背面三视图，保持脸部特征、毛发/兽耳、体型比例与站姿一致。
   - 核对各视角服装版型、穿法与颜色完全一致后，再按需在本地给右侧正面和侧面的整颗头打码（保留左侧清晰大头像与背面视图）。
3. **派生版本血缘归档（严禁覆盖 `origin`）**：
   - 确认新造型后，调用 `studio_asset(action="register", path=..., asset_tier="variant", kind="image", category="character_sheet", reuse_scope="universe", entity=规范英文名, parents=[母版 asset_id 或 version_id])` 登记新版本并绑定血缘，切勿覆盖受保护的 `origin` 原始母设定。
   - 分镜、提示词和素材职责一律使用已核实的英文原名，并按实际引用顺序连续编号。
4. **局部微调转交**：
   - 若只需在已确认的造型上微调裤子、鞋履、配饰等单品而不换整套，直接转入 [局部换装](../partial-wardrobe/SKILL.md)。
