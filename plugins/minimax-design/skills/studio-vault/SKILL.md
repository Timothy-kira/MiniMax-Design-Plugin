---
name: studio-vault
description: "原生本地 Studio Vault 素材资产、多对人物/场景关系图谱、跨剧本检索复用、类 Git 提示词/剧本版本绑定与跨窗口状态机管理。用于创建、归档、检索与复用角色/道具/场景母版、查询人物关系网、维护提示词素材绑定及扫描迁移历史素材目录；不负责具体视频模型提示词规范、换装出图或 Colab 算力执行。"
---

# Studio Vault：本地素材资产、关系图谱与跨剧复用

本技能只负责**与具体模型无关的本地资产与创作状态治理**（由独立零端口 STDIO 服务 `studio_server.py` 驱动，跨宿主共享 `~/.minimax-design/vault/studio.sqlite3`）。不介入 H3 / Seedance 提示词写法、不执行换装出图、不启动 Colab 算力。

## 1. 宇宙 / 剧本层级、唯一本地根目录收口与跨窗口状态机（开工必查）

- **本机唯一真源与固定 `root_path` 收口（防云地双库分裂与多目录散落）**：
  - 在具备「云端临时容器（如 `/home/user`）+ 用户本机环境」的混合宿主中，**所有 Studio Vault 读写与正式文件落盘必须切到用户本机环境执行**（切换环境后先刷新一次 MCP 工具检索目录；若响应中出现 `runtime_host.is_ephemeral_container == true` 警告，说明仍在云端沙箱，立即切回本机，切勿在云端另建空库）。
  - 落盘任何正式提示词（`.md` + `.assets.json`）、素材或剪辑成片前，先调用 `studio_project(action="resolve_workspace", name=<项目名>, filename=<文件名>, target_kind="prompt"|"asset"|"deliverable")` 锁定该项目在 Vault 中登记的唯一 **`root_path`**：正式稿件与成片统一写入 `root_path`，复用素材统一归入 `<root_path>/assets/`（`studio_asset(action="register", path="https://...", project_id=..., filename=...)` 原生支持将云端 URL 素材一步幂等归档进 `<root_path>/assets/`），**严禁随手丢在每次新建聊天的临时目录、`Downloads` 或隐藏 `workspace` 临时文件夹**。

- **跨窗口未定稿感知**：新开剧本、切换集数或切窗口开工前，先调用 `studio_deliverable(action="pending", window_id=<当前会话ID>)`（或直接读取 `studio_project(action="stats")` / `studio_script(action="overview")` 返回的 `pending_final_sessions`）：
  - 如有未定稿剪辑会话，温和告知候选成片、体积与已挂起次数，询问用户「选定成片并安全清理 / 本次先挂起（`action="defer"`，支持无限次挂起且当前窗口不再打扰）/ 整轮作废」；仅收到用户确认 `preview_id` 与原话后才执行 `finalize_and_clean`。
- **空间与剧本管理**：用 `studio_project` 管理共享宇宙 / 工作区 / 公共资产池，用 `studio_script` 管理剧集、季、特别篇与 AU，通过 `bind_entity` / `bind_asset` 实现**多对多零拷贝绑定**；一呼拉全本信息用 `studio_script(action="overview", script_id=...)`。
- **历史目录自动吸收与旧版离线迁移**：
  - 已有本地工作目录（含 `edit-series.json`、`edit-project.json`、`edit-audio-library.json`、`.assets.json`）用 `studio_project(action="scan", root_path=...)` 自动索引，不搬动原文件；
  - 历史旧版 MiniMax Design 本地 `store/` 目录用 `studio_project(action="import_design_folder", folder_path=...)` 纯静态离线迁移，无需安装或启动旧版桌面客户端；
  - 查找未入库磁盘文件仍可用 `find_local_assets(root=..., prefix=...)`。

## 2. 正交资产分类、不可变版本与原始母版保护

所有图片、视频、音频与参考文档按四维正交属性登记（`studio_asset(action="register", ...)`）：

- **`asset_tier`（资产层级）**：
  - `origin`：受保护原始母设定 / 空景母版 / 无损原音（**默认只读保护，严禁覆盖，定稿清理 100% 保留**）；
  - `variant`：换装、打码、重光、局部微调等派生版本，登记时必须填 `parents=[母版 asset_id/version_id]` 保留完整血缘（`lineage`）；
  - `working`：过程稿、白模、临时分镜参考；
  - `output`：已验收的阶段产出或成片（通过本地剪辑管线与 `studio_deliverable` 定稿时，底层自动跨多代中间片向上穿透追溯全部「源片的源片」原始母片与上游设定图，自动补齐 `origin` 保护与 `lineage_edges` 血缘边；随时调用 `studio_asset(action="lineage", asset=<ID或本地路径>)` 或 `studio_deliverable(action="lineage", ...)` 即可获取完整多代血缘树）。
- **`kind` × `category` × `reuse_scope`**：自由区分 `image`/`video`/`audio`/`document`、角色设定/场景空景/道具/风格包等分类，以及 `global` / `universe` / `script_only` 复用范围。
- **存储策略**：默认原地零拷贝 `storage="reference"`（仅记路径与哈希）；重要母版需要留底快照时传 `storage="snapshot"` 自动走跨平台 CoW / 硬链接（APFS `clonefile` / Linux `FICLONE` / NTFS `os.link`）。
- **防误删与批量看图**：废弃或删除前必须先调 `studio_asset(action="usage", asset=...)` 核对跨剧本引用；一次肉眼核对多张图直接用 `studio_asset(action="pack", assets=[...], output=...)` 生成单张编号联络表。

## 3. 角色档案、多语别名与多对人物关系图谱

- **代称秒解英文名**：遇到「小哈」「狼王」等代称，调 `studio_entity(action="resolve", name=...)` 或 `profile` 获取规范英文名、全部别名、受保护 `origins` 母版与参演剧本。分镜、台词与字幕中的人名一律沿用已核实的英文原名，不音译。
- **多对人物 / 场景关系图谱**：用 `studio_relation` 记录与查询双视角态度、信息差/误会与剧情演进：
  - 查多人两两关系矩阵：`action="between", entities=[...], script_id=...`；
  - 查 1–2 跳关系网：`action="network", entity=..., depth=1|2`；
  - 查关系随场次/集数的演变轴：`action="timeline", entity_a=..., entity_b=...`。

## 4. 毫秒级跨剧本检索与批量读取

- 跨剧本查找角色造型、空景、道具或可复用资产：调用 `studio_search(query=..., scope="reusable"|"universe"|"current_script", entity=..., asset_tier=..., category=..., exclude_script_id=..., co_appears_with=...)`（基于 SQLite FTS5 Trigram 毫秒命中中英文子串与别名）。
- 一次需要查询多个实体、剧本、关系或资产时，合并进 `studio_read_batch` 并发一次返回，避免多轮往返。
- 剪辑用开放式 SFX / BGM / 环境底噪 / 声纹检索与登记走 `studio_audio`（归口于剪辑与声音流程，与 `audio-separation` 临时分离轨严格隔离）。

## 5. 类 Git 剧本 / 提示词版本快照与有序素材绑定

- **剧本留痕**：写完或修订剧本 `.md` 后调用 `prompt_asset_bindings(action="snapshot", doc_kind="script", prompt_path=..., summary=...)` 记录轻量修订快照。
- **分镜提示词有序绑定**：写完或修改带参考槽位的分镜 `.md` 后，立即调用 `prompt_asset_bindings(action="bind", prompt_path=..., assets=[...], summary=...)` 生成同目录 `<提示词>.assets.json` 并双向同步入 Studio Vault。
- **跨 Agent 续接、下段推荐与柔性体检**：接手已有稿件前先调 `action="get"`（自动提示 `outdated_assets` 版本漂移或废弃警告）；续写下一段前调 `action="recommend"` 自动聚合衔接垫图、当前造型图、延续道具/场景与已有声纹/音色参考（含文字声线描述）；落盘前可按需调只读 `action="audit"` 获取非阻断的连续性与注意力卫生建议；不再使用的旧稿及时标 `action="mark", lifecycle="discarded"`（或 `superseded`）；对比两版改动用 `action="diff"`；同集多场或多段 15s/30s 串联用 `action="sequence"` 维护 `prompt-sequence.json`。

## 与下游技能的分工边界

- **从 0 新建人物资产（1:1 人脸 → 三视图 → 本地无损合图）或整套换装 / 打码三视图** → 交由 [design-character-lookup](../design-character-lookup/SKILL.md)；局部单品微调 → [partial-wardrobe](../partial-wardrobe/SKILL.md)。
- **写 H3 提示词规范与约束自检，并把定稿提示词送上 Colab 出片** → [minimax-design-colab](../minimax-design-colab/SKILL.md)；写 Seedance 2.5 / 通用分镜 → [sd25-pe](../sd25-pe/SKILL.md)；逐段续写下一段并自动推荐垫图与声音参考 → [continue-video-prompt](../continue-video-prompt/SKILL.md)。
- **把已绑定资产送入 Colab 云端 ComfyUI 生成**（`vault_references` / `from_prompt_binding`）→ [minimax-design-colab](../minimax-design-colab/SKILL.md)。
- **本地高画质剪辑、互动短剧剪点、音效混音与成片定稿清理** → [edit-from-source](../edit-from-source/SKILL.md)。
- **转场选型与描述**（要不要转场的判断层、无痕链接 / 速度节奏形变 / 遮蔽光影 / 结构合成四层技法卡与分屏变体） → [cinematic-transitions](../cinematic-transitions/SKILL.md)。
- **音乐结尾淡出与余音拖尾、按节拍对齐延长配乐、两首音乐衔接转场，以及 J-Cut / L-Cut 声画错位与声音设计方法论** → [audio-transition](../audio-transition/SKILL.md)。
