---
name: design-character-lookup
description: 覆盖角色从 0 新建资产（先定左侧 1:1 人脸资产——可用原图直接复用免生图、确需清理则最小改动不强改背景与衣领，再生成三视图，最后本地无损合图入库，合图不调用图像生成技能），以及已有角色的英文名与受保护原始母设定图核对、整套换装三视图与按需本地打码归档。通用素材整理、关系图谱与跨剧本检索请使用 studio-vault；仅微调单品或配饰请使用 partial-wardrobe。
---

# 角色从 0 建档、设定核查与整套换装三视图

本技能覆盖两类核心角色资产工作流：**① 从 0 新建人物资产（1:1 人脸 → 三视图 → 本地无损合图）**，以及 **② 已有角色身份原图核对 + 整套新造型换装与打码三视图**；全库的宇宙/剧本/多对关系图谱、道具/场景跨剧复用与提示词绑定请使用 [studio-vault](../studio-vault/SKILL.md)。

## 路线 A：从 0 新建人物资产（尚无母设定图的新角色）

当需要新建一个库里尚无原始母设定图的角色时，按 [从 0 新建人物资产指南](references/create-character-from-scratch.md) 严格分三步执行：

1. **先确定左侧 1:1 人脸资产（能直接用原图就绝不生图，尽量减少修改）**：
   - **可用原图直用**：用户给的照片本身正面清晰、无明显遮挡/水印时，**直接采用原图（最多本地无损裁成 1:1）作为人脸资产**，不必多此一举过一遍生图模型，100% 保住原始五官与肤色；
   - **确有硬伤才做最小改动**：仅去遮挡/贴纸/水印、轻微转正或补齐被切头顶，**原图已干净的背景色、光线、肤色与衣领一律原样保留**——严禁为了套模板强行改成浅灰/浅米灰底或白衬衫，也严禁堆砌「浓眉、清晰下颌线」等泛化骨相词覆盖原图；
   - **无参考照才纯新建**：按 `1:1` 正面头肩平视、头顶留 2%–5% 呼吸边、清爽素色底（默认明亮纯白或贴合肤色的自然浅底，不强求浅灰）生成。确认后以 `asset_tier="origin"`、`category="character_portrait"` 入库并绑定 `default_portrait_asset_id`。
2. **以第一步人脸资产锁脸生成全身三视图**：推荐 `4:3` 或 `3:2` 横版，从左到右严格并排等高的「正面全身（自然垂臂直立）｜正侧面全身（默认朝左 `90°`）｜背面全身（`180°`）」，头脚齐平；背景与光感灵活贴合第一步实际底色（或清爽纯白底，不强行指定浅灰/浅米灰）。**严禁跳过本步和第三步直接让生图模型一次重画整张「左大头像 + 右三视图」**。确认后以 `asset_tier="origin"`、`category="character_turnaround"`、`parents=[人脸资产ID]` 入库。
3. **本地 Pillow 无损合图（严禁调用图像生成技能）**：运行随包脚本 `python scripts/compose_character_sheet.py <1:1人脸> <三视图> <清晰总设定.webp|.jpg|.png>`，纯本地像素合成左大头像 + 右三视图的完整清晰角色母设定图（不二次重绘、零脸型肤色漂移；不强制转 `.png`，推荐 `.webp` 默认真无损或 `--quality 95`、也支持 `.jpg` `4:4:4` 与 `.png`；左侧为实拍自然底原图时可选 `--seam clean` 或 `--seam feather`）。核对后以 `asset_tier="origin"`、`category="character_sheet"`、`parents=[人脸资产ID, 三视图ID]` 入库并绑定 `default_turnaround_asset_id`；如需正侧面打码交付版，再用本地 `scripts/mosaic_turnaround.py` 打码（同样支持 `.webp`/`.jpg`/`.png`）并另存 `variant`。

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
