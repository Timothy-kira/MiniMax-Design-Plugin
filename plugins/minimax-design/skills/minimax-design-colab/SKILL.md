---
name: minimax-design-colab
description: "依据 MiniMax H3 官方使用手册编写 H3 视频制作简报、三段式多模态提示词与分镜，核对 H3 输入时长、画幅、槽位与素材约束，并把定稿提示词送上 Google Colab 云端算力运行 ComfyUI 出片（热换镜、队列控制、LoRA 管理、自动收片与算力释放）。本地素材/关系检索请使用 studio-vault。"
---

# MiniMax H3 提示词与 Colab 云端生成

## 职责范围
- 本技能覆盖两段：**H3 提示词创作与手册约束自检**（上半部分），以及**把定稿提示词送上 Colab 出片与多段接续**（下半部分）。
- **不包含本地资产库管理**：角色/场景/道具检索、多对人物关系图谱、跨剧复用与提示词绑定请使用 [studio-vault](../studio-vault/SKILL.md)。

## H3 提示词创作与约束自检


本技能覆盖 **MiniMax H3 的提示词创作、分镜写法与输入约束自检**，以及 **把定稿提示词送上 Google Colab GPU 运行 ComfyUI 生成与多段接续**，默认用中文沟通（台词、字幕与画面文字保留用户要求的语言）。

撰写或优化 H3 分镜提示词时，先读取官方 [sd25-pe](../sd25-pe/SKILL.md) 组织镜头、动作、对白和衔接；完成 H3 自检后，按 [共用微表情复核流程](../micro-expression-video-generator/SKILL.md#sd25-review) 做只读人物表演复核。已有用户定稿要求直接生成时，跳过改写直接沿用原文。

### 按任务读取参考

- 写 H3 提示词、参考素材上限、首尾帧、声音或视频编辑：[h3-guide.md](references/h3-guide.md)。
- 电商、KOC、教育、出海、动画或 AR 的创意结构与模板：[production-templates.md](references/production-templates.md)。
- 外部网页版 MiniMax Design 画布历史参考快照（非本插件本地执行入口）：[design-workflow.md](references/design-workflow.md)。
- 核对原始手册来源与时效：[sources.md](references/sources.md)。

参考内容为 2026-10-16 提炼的手册快照，具体计费、网页入口与模型上限以执行时的官方资料为准。

### 工作方式

1. **确定交付层级。** 明确用户要的是「制作简报」「纯可复制 H3 提示词」「多镜头分镜表」还是「局部修改既有 H3 提示词」。本技能只产出可执行文案与规范核对，也不擅自更换目标模型。
2. **形成简报。** 提取用途、受众、渠道、核心卖点/情节、总时长、画幅、风格、目标语言、参考素材、必须保留的特征和声音需求。只询问会改变结果的缺项；低影响项给出合理假设。
3. **选择 H3 模式并核对硬约束。**
   - **文生视频**：无参考图，写清可见主体、空间、动作与光影。
   - **首/尾帧**：0–2 张图固定起止画面，聚焦中间连续演变（不默认自动多镜蒙太奇）。
   - **全能参考 / 局部编辑**：遵守 H3 单次 4–15 秒、24 FPS、图片 ≤ 9、视频 ≤ 3（总长 ≤ 15 秒）、音频 ≤ 3（总长 ≤ 15 秒且须配视觉参考）、混合合计 ≤ 12 个文件的硬约束；区分目标入口标签语法（网页端 `@图片1` vs 开源/ComfyUI `<Picture 1>`、`<Video 1>`、`<Audio 1>`，绝不混用）。
   - 长片超过单次时长上限时，先拆成可独立拍的片段再安排衔接；导演白模及其截帧绝不写入提示词或参考清单。
4. **写出能看见、能听见的三段式提示词。** 按「素材用途 → 核心创意 → 画面过程」组织：
   - 引用编号与实际上传顺序一致；未提供的素材绝不虚构引用；
   - 每个镜头写清景别、主体、动作、运镜（按 [运镜描述格式](../camera-movement/SKILL.md#描述格式)）、台词与声场；台词长度匹配镜头秒数，跨镜头对白写明延续关系；
   - 明确声音需求：无背景音乐时写清无配乐，无台词画面写清纯环境音（防止 H3 `CFG=1.0` 联合音画生成时脑补含糊人声）；
   - 一镜到底用连续过程描述，不混入硬切指令。
5. **局部修改守则。** 收到修改意见时，默认以用户指定版（或当前版）为底稿，只改点名的镜头与必要衔接，保留已确认的对白、时长、机位与素材编号。

### H3 分镜自检与微表情复核

交付前检查：引用是否真实且未超限、时长与台词是否自洽、画幅与模式无矛盾（如一镜到底里夹硬切、要求锁脸却无人物参考、无对白却未交代声场）。对有人物情绪表演的镜头，按 [共用微表情复核流程](../micro-expression-video-generator/SKILL.md#sd25-review) 做一次只读复核；有建议时在正文外逐处列出最小改动，经用户确认才写入正文。

### 输出尺度

简单请求只交付可直接复制的 H3 提示词正文与必要约束说明；多镜头项目按需附：

- 简报与关键假设；
- 素材映射表（编号、用途、必保特征）；
- 分镜时间表与纯净可复制的 H3 提示词正文（不把过程解释混入正文）。

---

## Colab 云端生成与作业执行

在豆包工作中，从当前连接器的工具列表选取本文所用的工具。若客户端展示带命名空间的工具名，按末尾的工具名匹配，例如 `list_cards`、`plan_video` 或 `video_status`。

首次配置 Colab 或使用新版 Design 时先调用 `setup_relax_dependency`，由脚本检查本机并按需升级。仅当结果要求首次安装授权时，用当前宿主的问卷工具给出「同意安装」和「暂不安装」。MiniMax Code 有 `AskUserQuestion` 时使用它。当前宿主缺少问卷时，在聊天中等待明确答复。收到同意后再调用 `setup_relax_dependency(authorized=true)`，看安装回执后继续 Colab 任务。

开工先用 `colab_overview` 一次读取本地账号验证状态、模型卡（含官方清晰度档位表）、LoRA、缓存设置、历史运行统计 `history`（各卡型成功率、A100 实测 40G/80G 分布、历史步速与每段预估分钟数）和近期交接。要实测提供商连接时用 `doctor(live=true)`。账号由 `colab_accounts` 管理。用 `plan_video` 冻结候选显卡、时长和素材（同时返回匹配的 `history_hints` 与超时预警），生成任务排除导演白模及其截帧。除非用户指定，不要把 `variant` 写死，让规划器结合历史表现与动态适配自动选优。

同时查询模型卡、LoRA 或近期交接记录时，用 `read_batch` 把独立读取合成一次宿主调用，按输入顺序取回结果。下一项依赖前一项返回值时，分开调用。

原生 H3 的 LoRA 用 `register_lora` 独立登记，明确选择底模卡和兼容变体。用 `list_loras` 核对可用绑定。用 `plan_video` 分别选择模型卡 `card` 和 `loras` 名称与强度，使用纯底模时传空的 `loras`。卡中的底模权重变化后，旧绑定会从对应变体停用。`list_loras` 会返回 `gpu_load_verified` 和相关作业、变体及输出哈希。证据绑定实际生成所用 LoRA 和底模的 SHA-256；预检或登记完成时仍显示未验证。

用 `preflight_only: true` 核对实际 GPU、内存与磁盘空间。生成任务在同一台 VM 上完成这些检查后再加载模型。模型精度、剪枝和编码器量化从卡里读取。

已存进 Studio Vault 的参考素材可在 `plan_video` 中通过 `vault_references` 按槽位直接传资产 ID 或精确版本 ID（例如 `{"image_1": "ast-…", "audio_1": "ver-…"}`），或直接传 `from_prompt_binding="<提示词>.md"` 自动从已绑定的 `.assets.json` 载入有序多模态素材。其他槽位仍可用 `references` 填本地原路径，每个槽位只填一种来源。

同一个作品因单次时长限制拆成多段，且模型卡、LoRA、参考素材和画幅相同时，用一个 `plan_video` 的 `segments` 提交。按播放顺序填写各段的 `id`、`prompt`、`seconds` 和可选 `seed`。所有段共享一台 Colab VM 和一个 ComfyUI 进程，模型缓存可跨段复用。每段生成后立即下载并校验，在 `segment_outputs` 查看路径。全批交付完成后释放 VM，已校验的分段继续可用。失败时进入审核流程。

**多段接续与独立镜头控制（支持整批独立、整批接续、逐镜头混排与独立参考图，最多 16 段）。**
- 在原生 H3 参考生视频卡（`h3-r2v` / `h3-r2v-1080`）上用 `segments` 提交 2–16 段时，整批默认启用 `continuation="previous_tail"`（原生 22 帧音画重叠接续，适合同一场景的 30 秒双 15 秒 / 60 秒四 15 秒连续成片）。
- **不需要镜头互相关联时（例如一次在同台 A100 上生成 5 个互不相关的独立镜头）**：在 `plan_video` 顶层传 **`continuation="independent"`**，所有镜头互不参考前一段、不额外生成 22 帧重叠预算。
- **需要混排接续与硬切时**：直接在 `segments` 的单个镜头条目里覆盖 **`"continuation": "independent"`** 或 **`"previous_tail"`**（例如镜头 1–2 连拍，镜头 3 独立新场景，镜头 4–5 独立镜头）。
- **每个镜头使用不同参考素材**：支持在 `segments` 的单个条目内直接传 **`references`**（与顶层槽位校验规则一致，相同内容按 `sha256` 自动去重上传；未填则继承顶层 `references` / `vault_references`）。

**采样中途热中断、热换镜与热机复用（不丢已抢到的显卡、不重下底模、不重载显存）：**
- **采样中途直接热换镜（一步到位）**：作业处于 `sampling` / `generating` / `uploading` / `preparing_runtime` 时，直接用新提示词、新分段列表、新参考图或新 LoRA 调用 `plan_video` 生成新计划，再调用 **`resume_video(job_id, plan_job_id, plan_sha256, authorize_cloud=true)`**（要求同账号、同模型卡、同底模权重与当前已分配的 GPU/变体）。插件会立即向远端 ComfyUI 发送 `/interrupt` + 清空队列，**保留当前 Colab VM、ComfyUI 进程与已加载进显存的底模权重**，自动增量同步变动后的参考图/新 LoRA、归档上一轮已下载成品到 `round-N/` 与 `round-outputs-history.json`，并马上在同一台热机上开跑新一轮（必要时自动延长超时截止线）。
- **只停生成、先保住显卡（暂停待命）**：调用 **`cancel_video(job_id, keep_runtime=true, idle_timeout_seconds=1800)`**（默认 30 分钟空闲上限，范围 60–7200 秒）。只中断当前 ComfyUI 采样并进入 **`warm_idle`** 状态（不会销毁 VM）；改完提示词后随时用 `resume_video` 续跑。
- **跑完后继续保机复用**：在 `plan_video` 或 `resume_video` 中传 **`keep_runtime=true`**，本轮出片并校验下载后自动停留在 `warm_idle`，可继续用 `resume_video` 推下一批镜头。
- **防漏计费自动释放**：无论因保机取消还是跑完保机进入 `warm_idle`，只要超过 `idle_timeout_seconds` 仍未收到新计划，或随时调用 **`cancel_video(job_id)`**（`keep_runtime=false`，默认同时自动停止绑定该作业的 Relax `stage_watch` 监听防止旧取消事件打扰会话），插件都会立刻销毁 VM 并释放槽位（已完成轮次的 `artifact.json` 与 `round-N/` 成品完整保留）。出错进入 `review_pending` 时默认按 `review_timeout_seconds=1800`（30 分钟，可设 `0`–`14400`）超时自动释放防止过夜烧 CU，也可直接用 `resume_video(..., allow_modified_plan=true)` 在原 VM 上改计划抢救。
- **一步改参热换镜、实时队列控制与跨卡复用**：
  - **`patch_video(job_id, ...)`**：一键基于历史计划克隆并局部改写（提示词、LoRA、`segment_patches`、480p→1080p 升格、`comfy_options`）；传入 `authorize_cloud=true` 且原 VM 仍在线时直接热换镜推给同一台机器（支持 `h3-r2v ↔ h3-r2v-1080` 零卸载跨卡复用，跨底模切换则自动 `/free unload_models=true`）。
  - **`control_video_queue(job_id, action=...)`**：运行中直接跳过当前段（`skip_segment`）、删未跑段（`delete_segments`）或增量追加新镜头（`append_segments`），不重跑已完成段。
  - **高级 ComfyUI 能力与模块化模型卡**：`plan_video` 支持 `comfy_options`（`preview_method="latent2rgb"|"taesd"` 实时采样预览落盘 `preview-latest.jpg`、`vram_mode`、`reserve_vram_gib`、`async_offload`、`fast`、`attention`、`weight_dtype`、`vae_decode_tiled`）、`sweep` 参数扫描、`takes` 最多 12、`continue_from` 分支续拍、`guide_video` 外接视频续拍、`attach_session` 挂接已有 Colab 会话及 `fallback_accounts` + `check_cu_before_start` 多账号容灾；通过 **`register_component` / `list_components` / `compose_card`** 可将权重（含 `.gguf`/`.pt`/`.ckpt`）、SHA 锁定自定义节点包、工作流图与自定义 ComfyUI fork 自由拼装成模型卡（如 MAGI-2）。

原生 H3 默认每个片段生成三个候选，同一作业复用一台 VM。需要减少候选时，在 `plan_video` 设置 `takes: 1` 或 `takes: 2`。候选使用不同 seed。连续分段按候选分别生成完整顺序，上一段的尾帧仅用于同一候选的下一段。状态里的 `segments` 以 `id` 对应下载结果，并用 `segment_id` 和 `take` 标明原分段和候选编号。

**原生 H3 官方清晰度档位与参考素材规范：**
- **官方清晰度预设**（32 像素对齐，推荐用 `resolution` + `aspect_ratio` 传参，用户未指定清晰度时主动请其选择，避免手填非标准像素；注：`720` 不能被 32 整除，原生中高清档是 **768p** 而非 720p；官方 1440p/2K 为云端二阶段放大服务）：
  - **`480p`（快速试拍/低显存）**：`16:9` `864×480`、`9:16` `480×864`、`1:1` `640×640`、`4:3` `640×480`、`3:4` `480×640`、`21:9` `1024×448`
  - **`768p`（原生训练锚点，正式出片首选，约 1M 像素）**：`16:9` `1344×768`、`9:16` `768×1344`、`1:1` `1024×1024`、`4:3` `1024×768`、`3:4` `768×1024`、`21:9` `1536×672`
  - **`1080p`（实验性高分直出，`h3-r2v-1080` 按 32px 画布采样后无损裁 4px）**：`16:9` `1920×1080`（`1920×1088` 画布，上下各裁 4px）、`9:16` `1080×1920`（`1088×1920` 画布，左右各裁 4px）
- **多模态参考素材与 LoRA 共用**：`h3-r2v` 与 `h3-r2v-1080` 共享同一套官方 Ref2VA 多模态参考规范，均支持 `image_1..9`、`video_1..3`（接续改走 `MiniMaxH3AddGuide` 时间轴锚定，不再占用任何 `video_N` 槽位）与 `audio_1..3`，总数不超过 12 个且至少包含 1 个视觉参考（图或视频），提示词用 `<Picture N>`、`<Video N>`、`<Audio N>`。登记在 `h3-r2v` 且兼容相同底模权重 SHA-256 的 LoRA 会自动同步到 `h3-r2v-1080`，`audio_mode="mute"` 时仍可编码音频参考而交付无音轨 MP4。
- **GPU 与显存自动适配**：所有原生 H3 卡（`h3-t2v`、`h3-i2v`、`h3-r2v`、`h3-r2v-1080`）均将 `A100` 纳入 `full-bf16` 规划（默认仍优先保证 80 GiB 的 `H100`/`G4`）。若 Colab 实际分配到 `A100-40GB` 而非 `A100-80GB`，预检识别到真实可用显存后，会在**同一台已分配 VM 上原地降级**至最高兼容变体（如 `pruned-bf16` / `full-int8`）并记录 `variant_adapted_to_hardware` 事件，不浪费排队与算力。

连续接续机制（`continuation="previous_tail"`，支持全部原生 H3 卡）：上一段出片后，远端按无损 `libx264 crf=0` 提取剪辑终点前 **22 帧**（0.92 秒，严格对齐 H3 `17k+5` 时间网格）画面，并在开启声音时同步提取消除 AAC 延迟的无损 PCM WAV 尾声；下一段直接通过 `MiniMaxH3AddGuide(frame_idx=0)` 将这 22 帧音画整体锁锚在目标时间轴起点（保留完整运动速度、运镜惯性与声场连贯度，不再塞入 `ref_videos` 浪费算力或注入伪 `<Video N>` 文本），同时自动在计划中为后段预留 `+22` 帧重叠预算（如双 15 秒计划生成 `362 + 396` 帧，拼接裁掉前 22 帧重叠后精确交付 `360 + 360 = 720` 帧 / 30.0 秒，零重复帧）。H3 官方单段为 4–15 秒，超出训练区间的本地渲染按实验处理。

`audio_mode="generated"` 保留源工作流音频。`audio_mode="mute"` 输出无音轨 MP4，原生 H3 跳过音频解码，自定义工作流在出片前去掉音轨并复核。若需要纯指定音效，从无音轨底片另配，按最终时间线逐段听审，检查多余的人声、音乐和音效。

**H3 生成画质、意外乱说话与 LoRA 细节失真防错清单：**
- **参考标签语法**：原生 H3 只认 `<Picture 1>`、`<Video 1>`、`<Audio 1>`，**绝不可**把 Seedance 的 `@图片1` 直接塞给 H3；`plan_video` 检测到 `@图片N` 或 Markdown 分镜标题噪声（`【...】`/`**...**`）时会返回 `warnings`。
- **防止无故乱说听不懂的话**：H3 在 `audio_mode="generated"` 下以 `CFG=1.0` 联合生成音画（无负面词），正文里没交代声场时极易脑补含糊人声。无台词片段直接设 `audio_mode="mute"`，或在正文里用正面英文/中文写清无对白环境声（例如 `No dialogue, no speech; quiet ambient room tone only`），并删掉中文分镜表头与多余引号。
- **LoRA 底模匹配与音频头检查**：H3 存在两套不同底模权重——`fl2va`（对应 `h3-t2v` / `h3-i2v`）和 `ref2va`（对应 `h3-r2v` / `h3-r2v-1080`）。把 `fl2va` 上训练的 NSFW/写实 LoRA 挂到 `ref2va` 或 `pruned-*`（裁掉了 `adaln_proj`）上会导致器官和人体结构严重变形。`register_lora` 对本地 `.safetensors` 会自动检查是否包含 `audio_patch_proj`/`audio_out` 音频头补丁及 `adaln` 权重；若 LoRA 修改了音频头且不需要人声，应降低强度或配合 `audio_mode="mute"`。远端采样结束后会自动扫描 `comfy.log` 中的 `lora key not loaded` 并在 `output_ready` 事件报告 `lora_diagnostics`。
- **采样器与参考图分辨率**：`plan_video` 支持显式设置 `sampler`（`res_multistep`/`euler`/`euler_ancestral`/`uni_pc`）、`scheduler`（参考生视频默认 `beta`，也可选 `normal`/`simple`/`sgm_uniform`）、`ref_image_size`（`match` 或保留高分辨率参考细节的 `max`）以及 `shift_video`/`shift_audio`（注入 `MiniMaxH3SigmaShift`，例如部分写实 LoRA 作者推荐 `sampler="euler", scheduler="beta", shift_video=12`）。

同一 Colab 账号可并行启动两个独立作业，各自持有任务 ID、实例名称、进度、产物和释放回执，实际分配取决于 Colab。一个作业内的分段和候选仍共享该作业的同一台 VM。用各自的 `job_id` 查看进度或取消。

分段下载后，用 `trim_segment_to_edit_frames` 精确导出单段；整条则直接调用 `concat_segments`，从同一 take 的已校验原片出发。工具输出新的 MP4 和 `.edit.json` 回执，保留原片。对原生音画重叠接续计划，`concat_segments` 自动裁去后段前 22 帧锚定重叠区，并在时间对齐的重叠尾声上默认执行 **25 ms** 无损音频微淡化（无论对白、呼吸还是环境音均零爆音、零回声、保持精确采样总时长；显式传 `crossfade_ms=0` 可关闭）。旧版或独立镜头计划保留原有接缝判重与静音淡化逻辑。回执记录画面差异、音轨位置及跳变。发现误裁时从原片生成新版本。

提交后给用户任务 ID 和状态查看方法。读取进度调用 `video_status` 时，对运行中的任务会自动附带平滑实时预测 **`eta`**（`colab_eta.py`）：按四阶段物理模型（初始化/编码 + 精确步速采样 + VAE 解码 + 传输）与分层贝叶斯先验（同任务已完成段 > 本地历史记录 > 实测显卡基线）实时推算当前段剩余时间（`segment_remaining_text` / `segment_remaining_seconds` / `segment_eta_at`）、整批总剩余时间（`job_remaining_text` / `job_eta_at`）、置信度与误差区间，并内置 20 秒冻结窗、3%/15 秒死区、Huber 异常步限幅、单次最大 ±12% 阻尼速率限幅与分档取整（杜绝每秒乱跳与大幅震荡）。当 `eta.will_exceed_timeout` 为真时，可直接按 `eta.suggested_extend_seconds` 调用 `update_video_timeout` 延长时限。`plan_video` 的 `timeout_seconds` 上限已提升至 **86400 秒（24 小时）**，默认按清晰度与段数自动估算（768p/1080p：`1800 + 3600×段数`；480p：`1800 + 1800×段数`），并结合本地历史步速在超时不足时主动告警。作业运行中可随时调用 **`update_video_timeout(job_id, extend_seconds=… 或 timeout_seconds=…, reason=…)`** 实时延时或重设时限，不修改冻结的 `plan_sha256`，本地监控会在下一次轮询时把新截止时间同步写入远端 `deadline-override.json` 与 `COMFY_GUARD`。独立监控负责日志、超时、下载和释放。用 `job_report` 汇报实际下载和提供商释放回执；只有 `release.verified` 为真才报告已释放。验收原件时可传入 `verify_outputs=true` 复算 SHA-256。需要终止时使用 `cancel_video`，它只停止该作业的运行时。

本地容量已满时，`start_video` 会先自动核查明显过期的僵尸占位（如陈旧的终态、`cleanup_pending`、超期 `review_pending` 或无心跳孤儿任务）：仅当向原绑定账号实时查证远端实例确已不存在时才自动释放并记入 `auto_reconciled_claims`（绝不触碰活跃会话）。若仍满额，用 `audit_video_claims(job_id)` 查看占用作业、状态、`stale_claim` 与 `reconcilable` 标记，核对后用 `reconcile_video_claim(job_id, claim_id, confirm=true)` 手动校平。无法查实、活跃或未命名的分配继续占位。

排队 hook 用 `configure_runtime(queue_hook="events")` 设置全局默认值，或在 `plan_video` 覆盖本次。提交前写入 `queue-hook.json`，记录开始分配、候选变化、重试、拿到实例或分配失败。最新状态从 `video_status` 的 `queue_hook` 和 `queue_hook_path` 读取，完整历史在 `events.jsonl`。`notify` 同样记录并在排队阶段结束时发本地通知，`off` 关闭排队 hook。实例分配成功后另看硬件和环境事件。

排查连接时，分别核对 `Session READY`、远端 `gpu_verified` 和 `environment_ready`。`doctor(live=true)` 报告实际选路。若返回 `wsl_localhost_proxy_not_mirrored`，说明 WSL 报告 localhost 代理未镜像。这个告警本身无法证明 Jupyter 连接中断的原因。`check_colab_cli_update` 和 `colab_accounts(action="usage")` 也支持显式 `cli_transport`。

配置为 WSL、指向 venv 的 `bin/colab` 且未设置显式网络路由时，插件检查子进程里的官方 CLI 版本。仅 `google-colab-cli 0.8.0` 与 `jupyter-kernel-client 0.9.0` 组合启用握手兼容。若 `doctor(live=true)` 显示 `kernel_websocket_policy=child_compat_if_jupyter_0.9.0`，表示此路径符合条件，Jupyter 依赖版本在每次启动时检查。握手等到打开、监听结束或总时限内的最多 60 秒。运行时 REST 请求沿用原有超时。WebSocket 发出 ping 后最多等待 20 秒的 pong。切换工作目录的前导断连时关闭本地 Jupyter 通道，保留原 VM 和内核供作业恢复。

`H3_COLAB_RELAX_MCP` 可以指向本机另一个兼容的 Relax Agent `mcp` 目录，复用 Colab 传输和本地账号库。用当前宿主的 `doctor(live=true)` 核对实际账户和路线。

远端在生成完成后限时回收 ComfyUI 进程组和守护进程。超时的回收诊断留在日志里。核对所有分段的下载校验、作业终态和 Colab 释放回执，再确认是否完成。已冻结计划绑定原远端 runner 哈希，升级后按完整性校验决定能否续跑。重试开始后，上一笔分配请求的失败留在事件历史。当前状态显示本次尝试。会话等待问卷或权限确认时，后台事件可能被宿主拒收。看监视器的投递回执，并以作业及产物校验回执确认完成。

同一台机器上的多个宿主可从同一发布包运行 `python install.py --all-hosts`。更新器按发布版本复用基线，保留已有宿主的 MCP 启动配置。独立 MiniMax Parallel 可在首次更新时用 `--parallel-launcher` 注册现有启动器。用 `--dry-run` 核对变化，需要旧发布基线时用 `--previous` 指向已解压的旧版。

排查慢握手时，用同一已绑定路线和独立 CPU 会话跑短 `exec`，分别记录内核 REST、WebSocket 握手、实际运行回执和清理回执。`Starting the kernel client…` 在冷内核上可能早于 REST 创建，不能直接当作握手起点。若回执为 `H3_COLAB_EXEC_BEFORE_SCRIPT: websocket_unavailable` 且退出码为 75，正式脚本尚未提交，作业可以走原会话的有界重连。提交后的断线按最后一条有效远端回执处理。

`events.jsonl` 中的 `preflight_started`、`gpu_verified`、`preflight_ready`、`environment_setup_started`、`environment_ready`、`assets_ready` 与 `setup_failed` 可供后台流程订阅。环境与权重各自完成时立即发事件。用 `setup_failed.stage` 区分环境安装与权重准备，再从任务运行日志定位具体报错。

需要调试 LoRA、提示词或局部更换参考素材时，让 `plan_video` 带 `hold_for_generation: true`，用 `start_video` 开始准备。进入 `awaiting_generation` 后，可用 `resume_video` 提交原计划，或提交同账号、同底模的新计划（支持增补 LoRA、修改分镜或只替换部分参考图/参考视频）。两次调用共用同一台 Colab VM，继续使用已准备的动态权重和 Python 环境，按 `sha256` 增量对比仅上传发生变化的参考素材并清理已移除的旧参考文件，未改动的参考素材直接复用远端副本。生成后的取回、校验和释放仍由同一个作业负责。

官方 CLI 先查询分配，再请求分配。HTTP 请求超时后，CLI 先按原请求标识核对服务端状态。插件为这条路径保留最多 390 秒，受总任务时限约束。外层超时后先尝试接回原会话，只有确认前一笔已清理且剩余预算足够才再提交一次。正式生成任务在分配阶段遇到 `HTTP 502/503/504`（`backend_unavailable`）时，若服务端列表无本作业的旧会话、会话均可识别且剩余预算充足，先按退避 15s / 30s / 30s 重分 3 次；此后只要剩余预算仍够「本次分配 + 环境准备与逐段渲染的预留时间」，就继续探测（最多 30 次，`allocation_retry` 事件带 `patient: true`），且不因先前的 `transport_lost` 耗尽 503 退避机会。明确收到 HTTP 429 时记为限流。确认上一尝试没有创建会话且预算足够后，等待 60 秒再试。预检内核瞬断时在同一会话有限重试。

若生成命令的原生 CLI 在切换 `/content` 的前导 cell 中失去 WebSocket 且尚无正式脚本的事件，按 5、15、30、60、120 秒退避，在原任务时限内最多重连五次。每次都先核实原命名会话仍为空闲。模型准备或生成期间遇到 Jupyter WebSocket 瞬断（`RuntimeError: Connection was lost.`）时，不直接进入 `review_pending`：若远端仍处于 `BUSY`，先等待其执行完成回到 `IDLE`，再探测 `/content/<job_id>/` 下已产出的 `video.mp4`（或分段视频）并计算校验和直接拉回本地完成任务；若尚未开始渲染，则在原实例续传一次，沿用已下载的模型文件和缓存。重试耗尽或远端结果需要人工核实时，进入 `review_pending` 保留审核。若前导阶段明确没有发出正式脚本，核对 `review_runtime(action="inspect")` 返回的 `resume_plan`。用户授权后，把其中的计划 ID 和哈希填入 `resume_video`。插件只在原时限内、原命名会话再次确认空闲后恢复该冻结计划。提交结果不明或已经进入采样时，先找回远端进度或产物。

日常运行中，遇到需要接续动作或审核的真实阶段，在负责该阶段的插件里补 Hook。以持久回执验证触发和下游消费。队列结果触发硬件准备，环境就绪后可继续生成，片段校验后收片，故障进入审核。重连以首条有效远端回执为准，记录 `generation_transport_recovered`。监听掉线时记录 `generation_transport_failed` 及最后确认的远端阶段，先查原会话再决定是否续接。

每次开始新的分配请求时，插件清除上一次的分配错误摘要。作业生成成功后，当前状态省去已恢复的分配错误，历史事件继续保留。`video_status` 读取旧版作业时也按同样规则显示，原始状态文件保留。

分配请求收到终态 HTTP 502、503 或 504 时，`video_status.allocation_failure` 会记录 `backend_unavailable` 和 HTTP 状态码。CLI 明确拒绝所请求的卡型时，`gpu_unavailable` 记录具体卡型及 HTTP 400。是否属于该卡型的额度或账号权限，须另有证据。等待服务端确认释放后，再判断是否需要按原任务授权有限退避重试。CLI 在发出分配请求之前就失败（如 `No valid default credentials found.` 或 `_get_assignment` 阶段报错）时，作业记录 `allocation_not_issued`，租约按未发出请求直接释放，并在预算内退避重试，不会进入 `review_pending`。503 重试耗尽且服务端列表确认没有本作业会话时，租约按该证据释放，作业直接进入 `failed`，同样不需要人工复核。保持账号与模型方案的绑定，并检查已验证的分段是否可以复用。

ComfyUI 启动时，基础 pip 支持 `--python` 则直接创建不带 pip 的虚拟环境，再向该环境安装依赖（Colab 上若 `uv` 可用且无本地 `wheelhouse`/离线模式，优先使用 `uv pip install` 加速冷装，失败时自动回退标准 `pip`）。Colab 实测 `ensurepip` 曾退出 1，而此路径成功。已配 `wheelhouse` 时从匹配当前 Python、Torch 和固定 ComfyUI 提交的 wheel 仓安装。排查仍区分虚拟环境创建、依赖安装和依赖导入。

`plan_video(cli_transport="configured")` 使用账号保存的传输。`auto` 沿用已配置的 WSL 或明确的网络路由。本机受管 CLI 作为显式选项时，先用 `doctor(live=true, cli_transport="native")` 核对版本与账号，通过后才用 `native` 规划新作业。Windows 下，该只读检查确认身份和 CLI 可达性，GPU 分配和生成需要另行验证。配置了明确网络路由的账号继续使用该路由。计划回执显示首选路径，启动后保存实际绑定并记录 `cli_route_bound`，恢复核查和释放走绑定路径并实时复核账号。原生模式优先使用 uv 工具目录中版本匹配的官方 CLI，入口缺失或版本不同则由 uv 启动绑定版本。

历史本地作业交接记录可用 `list_task_handoffs` 查询；成品归档、版本血缘与成片定稿统一通过原生 Studio Vault（`studio_asset` / `studio_deliverable`）管理，无需依赖外部 MiniMax Design 桌面客户端。生成提示词按官方 `sd25-pe` 或用户已给定的原文。

下载传输失败时插件自动重试一次。作业遇错且租约仍待处理时进入 `review_pending`，事件日志记录 `diagnostic_required`。先用 `review_runtime(action="inspect", probe_exec=True)`（或 `probe_session`）核对实际实例与内核 `exec` 可达性，再查出错阶段、插件调用链和可复用资产。若 `status` 显示 `IDLE` 但 `exec` 探测超时（exit 124 / `exec_reachable: false`），按该作业的命名会话核对是否能继续使用，释放时检查该会话的回执。`wsl.exe` 产生的 UTF-16LE 空字节警告会由 `clean_cli_text` 剥离，避免干扰日志与错误判读。可修复且 `exec_reachable: true` 时用 `keep` 记录继续使用的依据。确认无需保留时用 `release` 记录原因并清理。修复已复现的插件缺陷后验证并更新相关 skill。

分配 POST 或此后的同一请求复核遇到 `ProxyError` 或 `RemoteDisconnected` 时，分别记录 `allocation_failure.kind="proxy_error"` 或 `"transport_lost"`。先查询任务原会话。在 `allocation_reconciling` 记录的期限内若查到原会话已空闲，同一次分配立即进入硬件预检。只有原租约等待期限已到、原命名会话与服务端列表均确认不存在且预算充足，才允许一次有界重试。CLI 错误链中出现的 HTTP 响应单独写入 `allocation_http_response`，最终失败仍写入 `allocation_failed`。同一条 CLI 错误链可能先有 HTTP 503，再出现连接中断。HTTP 响应和最终失败按会话名称关联，响应事件只统计 CLI 实际输出的错误链记录。

分配问题需要对照时，可以在 `plan_video` 冻结 `runtime_shape="standard"` 来省略 `--high-mem`，或指定 `high_mem`。默认 `auto` 沿用模型卡自动选择。三种模式都校验模型卡要求的实际显存和系统内存，完成核验才上传素材与准备模型。

权重按缓存回执复用。冷启动下载大文件（≥ 512 MiB）时优先走 4 路并发 HTTP Range 流（自动核对总大小与 SHA-256，源不支持 Range 时自动回退单流并支持断点续传）。将本地上传的权重或 LoRA 从 VM 暂存盘复制到另一块缓存盘时，边复制边核对 SHA-256，匹配后才写入缓存回执。性能对照分别看缓存命中、首段模型初始化和稳定采样耗时。Drive 缓存由受管 CLI 挂载，`cache_dir` 用于已挂载的持久目录。

后台生成按字节位置接收新增日志（同时关闭 Colab CLI 每次一次性调用的冗余 PyPI 更新联网检查）。远端首次最多等待 24 秒，一次空读后最多等待 48 秒，空读轮询间隔 18 秒；新日志或退出标记会提前唤醒读取，并在检测到动态超时更新时顺带同步 `deadline-override.json`。收到当前查询的完整一页后才前移字节位置，即使 CLI 收尾超时也可处理这页已经返回的产物。若回执不完整，在同一实例、同一位置按指数退避（5→10→20→30 秒，支持取消即时响应）重查，连续失败上限为 **16 次**。`events.jsonl` 的 `generation_poll_retry` 记录退出码、失败类别、退避秒数、最后确认的查询阶段和耗时。区分等待连接、等待远端日志和 CLI 收尾时，结合已记录的阶段时间及最近的采样进度。单次查询超时无法判定远端生成是否已停止。

积压的完整日志行按批读完再交付退出状态。状态页显示本批同一段的最新采样步数，阶段变化和成片回执仍单独记录。每个任务的 `run.log` 与 `run.log.1` 各保留最近约 8 MiB。Windows 外部程序锁住文件时会推迟轮转，历史任务事件和交付回执单独保存。用 `video_status` 查看当前日志及存在时的上一份日志路径。

需要立即复查 CLI 版本时调用 `check_colab_cli_update`，自动启动检查会复用最近 24 小时的成功回执。连接中断后，恢复检查先核对计划中的分段是否出齐，出齐后再读取视频计算 SHA-256。

豆包工作中的 Colab 作业由本机独立监控负责。提交后给出作业 ID，用 `video_status` 查进度、日志路径和本地状态，用 `job_report` 核对交付与释放。需要排队结束的系统通知时可为本次计划设置 `queue_hook="notify"`。作业终态及待审核事件也会写入持久日志，并由监控尝试发送系统通知。向原豆包对话投递事件和唤醒模型仍待验证。

宿主支持原生会话通知时，用户明确授权当前会话接收视频作业事件后，调用 `authorize_video_watch`，传入原话、授权来源（`user_message` 或 `questionnaire`）、同一宿主的确切会话 ID、作业 ID、监控 ID 和所选阶段。MiniMax Code 还需要原工作区。工具生成并冻结授权回执；已有正式回执仍可用 `prepare_video_watch`。工具仅准备配置，启用监控继续用宿主的 Relax Agent。

核对返回的 `delivery_host`、`watch_id` 和冻结配置哈希，通过同一宿主的 Relax Agent `kaggle_stage_watch` 执行 `start`、`status` 或 `stop`。Codex 使用 App 当前对话，Antigravity 使用该会话授权的 Sidecar，MiniMax Code 使用绑定的原生会话。按 Relax Agent 的 `log-monitor` 用独立 canary 核对该会话的实际投递回执。失败或结果不明时保留事件和回执供排查。

投递结果以事件回执为准。`status: accepted` 且 `delivery_verified: true` 表示已送达。MCode 明确因交互待处理而拒收时， 短间隔重试用完后每 5 分钟重试同一事件，直到原监控截止。`no_matching_native_receipt` 表示缺少可确认的原生回执。Windows 上先查 `mcode` 启动器：适配器用 `powershell … -ExecutionPolicy Bypass -File mcode.ps1` 启动（`LocalMachine` 为 `Restricted` 时不加进程级 `Bypass` 会被直接拦下），并把 stdin 源写成 `--input=-`（PowerShell 启动器无法转发裸 `-` 参数）；没有 `.ps1` 时回退到 `mcode.cmd`。会话空闲时先用 `minimax_watch_event.dispatch_event` 对一个一次性会话自检，拿到 `accepted` 再开始正式通知。

在启用了 PTC 的 MiniMax Code 会话里，从当前 `run_code` 工具清单选择已注册的插件工具名。可以把 `list_cards` 和 `list_loras` 放在同一段程序并行查询，检查各子调用的 `isError`，再从成功结果中返回需要的字段。支持 MCP 结构化结果的宿主将模型卡列表放在 `r.data.items`，文本结果保留原 JSON 数组，供 `JSON.parse(r.output)` 读取。启动、恢复、取消和交付按实际任务顺序执行。
