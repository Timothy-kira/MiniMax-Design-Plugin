---
name: design-character-lookup
description: 覆盖角色从 0 新建资产（先生成 1:1 正面头肩人脸资产，再生成三视图，最后本地无损合图入库，合图不调用图像生成技能），以及已有角色的英文名与受保护原始母设定图核对、整套换装三视图与按需本地打码归档。通用素材整理、关系图谱与跨剧本检索请使用 studio-vault；仅微调单品或配饰请使用 partial-wardrobe。
---

# 角色从 0 建档、设定核查与整套换装三视图

本技能覆盖两类核心角色资产工作流：**① 从 0 新建人物资产（1:1 人脸 → 三视图 → 本地无损合图）**，以及 **② 已有角色身份原图核对 + 整套新造型换装与打码三视图**；全库的宇宙/剧本/多对关系图谱、道具/场景跨剧复用与提示词绑定请使用 [studio-vault](../studio-vault/SKILL.md)。

## 路线 A：从 0 新建人物资产（尚无母设定图的新角色）

当需要新建一个库里尚无原始母设定图的角色时，按 [从 0 新建人物资产指南](references/create-character-from-scratch.md) 严格分三步执行：

1. **先生成 1:1 正面头肩人脸资产**：`1:1` 正方形、`0°` 纯正面平视（`85mm` 人像透视）、自然中性表情、5500K 中性白棚拍光与高明度纯白/极浅中性冷白底（`RGB ≥ 242`，**严禁使用浅米灰/暖灰背景把肤色拖暗发黄**）；取景严格包含完整头顶与发型外轮廓（头顶留 2%–5% 呼吸边绝不裁切，含任何头饰或特殊头部特征）、正面五官、完整颈部、衣领/领饰、双肩上沿斜坡与胸口最上沿（锁骨下约 3–5 cm，不含胸肌中下段与手臂）。有参考照复刻人脸时，**严禁用「浓眉、清晰下颌线」等泛化词覆盖原图骨相**，需显式锁死原图骨相比例、年龄感、肤色明度冷暖与小痣等固有细节（单张大倾角/遮挡自拍优先提醒补充正面/半侧照）。确认后先以 `asset_tier="origin"`、`category="character_portrait"` 入库并绑定 `default_portrait_asset_id`。
2. **以 1:1 人脸资产锁脸生成全身三视图**：推荐 `4:3` 或 `3:2` 横版，从左到右严格并排等高的「正面全身（自然垂臂直立）｜正侧面全身（默认朝左 `90°`）｜背面全身（`180°`）」，头脚齐平且与第一步保持一致的高明度纯白/中性冷白棚拍光与背景。**严禁跳过本步直接让生图模型一次画出整张「左大头像 + 右三视图」**。确认后以 `asset_tier="origin"`、`category="character_turnaround"`、`parents=[人脸资产ID]` 入库。
3. **本地 Pillow 无损合图（严禁调用图像生成技能）**：运行随包脚本 `python scripts/compose_character_sheet.py <1:1人脸.png> <三视图.png> <清晰总设定.png>`，纯本地像素合成左大头像 + 右三视图的完整清晰角色母设定图（不二次重绘、零脸型漂移）。核对后以 `asset_tier="origin"`、`category="character_sheet"`、`parents=[人脸资产ID, 三视图ID]` 入库并绑定 `default_turnaround_asset_id`；如需正侧面打码交付版，再用本地 `scripts/mosaic_turnaround.py` 打码并另存 `variant`。

## 路线 B：已有角色的设定核查与整套换装三视图

1. **先从 Studio Vault 锁定规范英文名与完整原始母设定图**：
   - 用户给出角色代称时，调用 `studio_entity(action="resolve", name=用户原话)` 获取规范英文名与全部别名；
   - 调用 `studio_asset(action="origins", entity=规范英文名)` 拉取**含完整清晰左侧大头像的 `origin` 原始母设定图**（不要拿已打码或二次压缩的派生图当底稿）。若需一次核对多张候选设定图，用 `studio_asset(action="pack", assets=[...], output=...)` 生成联络表。
2. **整套换装与三视图生成**：
   - 给角色穿一整套新造型（如「这一套给他穿」）时，按 [角色换装与三视图](references/wardrobe-turnaround.md) 执行：以完整清晰的身份原图一次换好左侧大头像与右侧正面/侧面/背面三视图，保持脸部特征、发型与头部固有特征、体型比例与站姿一致。
   - 核对各视角服装版型、穿法与颜色完全一致后，再按需在本地用 `scripts/mosaic_turnaround.py` 给右侧正面和侧面的整颗头打码（保留左侧清晰大头像与背面视图）。
3. **派生版本血缘归档（严禁覆盖 `origin`）**：
   - 确认新造型后，调用 `studio_asset(action="register", path=..., asset_tier="variant", kind="image", category="character_sheet", reuse_scope="universe", entity=规范英文名, parents=[母版 asset_id 或 version_id])` 登记新版本并绑定血缘，切勿覆盖受保护的 `origin` 原始母设定。
   - 分镜、提示词和素材职责一律使用已核实的英文原名，并按实际引用顺序连续编号。
4. **局部微调转交**：
   - 若只需在已确认的造型上微调裤子、鞋履、配饰等单品而不换整套，直接转入 [局部换装](../partial-wardrobe/SKILL.md)。
