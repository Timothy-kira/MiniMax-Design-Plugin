# MiniMax Design Plugin 更新日志

记录 **MiniMax Design Plugin** 各版本的完整更新内容，与 `README.md` 顶部保持统一格式。返回说明主页请查看 [README.md](README.md)。

## 更新 `cinematic-transitions` 技能包并同步豆包技能数（0.13.1）

- **`cinematic-transitions`（电影感转场技法库）按作者更新版整体替换**：`SKILL.md`（16,693 B）与 `references/techniques.md`（65,367 B）逐字节取自作者原包，新版把主口径从「剪辑接法」改为**视频生成提示词**——每张技法卡先给可直接写进提示词的中文画面描述，同一个动作在剪辑侧对应接法与切换点，技能同时报告两种读法。判断层三问、30 张技法卡与 8 个分屏变体的结构与数量不变。
- **分工边界补一句**：纯音乐 / 音效转场与混音交给 `audio-transition`，本技能只管画面侧写法。
- **豆包展示元数据修正**：插件包展示描述里的技能数由「19 项」改为实际的「18 项」（0.13.0 合并 `minimax-h3-design` 后的真实数量）。
- 三份清单版本号同步至 `0.13.1`。

## 合并 `minimax-h3-design` 进 `minimax-design-colab`（0.13.0）

- **`minimax-h3-design` 并入 `minimax-design-colab`**：H3 提示词创作与规范自检（制作简报、三段式多模态提示词、首尾帧/全能参考/局部编辑分镜、输入时长与画幅与槽位约束、`#工作方式` 五步流程、输出尺度）与 Colab 云端出片（`plan_video` / 热换镜 / 队列控制 / LoRA 管理 / 自动收片与算力释放）合并为同一技能，合并后技能正文分「H3 提示词创作与约束自检」与「Colab 云端生成与作业执行」两段，并新增「职责范围」说明本技能只负责提示词与云端执行、本地素材检索仍走 `studio-vault`。
- **随包内容迁移**：`references/h3-guide.md`、`references/production-templates.md`、`references/design-workflow.md`、`references/sources.md` 与 `agents/openai.yaml` 逐字节迁入 `minimax-design-colab/`，原 `skills/minimax-h3-design/` 目录删除。
- **下游零断链**：`camera-movement`（含 `#工作方式` 锚点）、`studio-vault`、`continue-video-prompt`、`script-writing`、`micro-expression-video-generator` 的引用全部改指 `../minimax-design-colab/SKILL.md`；`test_interactive_drama.py` 的技能边界断言同步改到合并后的技能。
- 同步三份清单版本号至 `0.13.0`（技能数 19→18），并在豆包插件包展示元数据与豆包入口路由中把两个条目合并为一个。

## 收录 `cinematic-transitions` 电影感转场技法库（0.12.0）

- **新增技能 `skills/cinematic-transitions`（电影感转场技法库）**：按作者原包完整收录转场选型与描述技能——先过「要不要转场」三问（去掉仍看得懂 / 没有时间空间情绪变化 / 观众注意力被转到转场本身），过不去默认硬切；再按「无痕链接 / 速度节奏与形变 / 遮蔽与光影 / 结构与合成」四层匹配对象选层，而不是按特效强度选。
- **随包内容**：`references/techniques.md` 共 30 张技法卡（硬切、视线匹配、视点匹配、动作匹配、相似形状、相似构图、J-Cut、手势、媒介切换、物体传送门、缩放、快速变焦、推拉、快速摇镜、闪切、跳切、蒙太奇、画面倾斜、遮挡、白屏、灯光黑屏、闪光频闪、聚光灯、投影灯、色温变化、多重曝光、拼贴、特效合成、分屏）加 8 个分屏变体，每卡给出原理、适用条件、可直接复制的中文提示词片段、幅度控制与真实案例。
- 同步三份清单版本号至 `0.12.0`，并在豆包插件包展示元数据、Studio Vault 分工边界、豆包入口路由、`edit-from-source` 与 `camera-movement` 协作段中补入该技能。

## 收录 `audio-transition` 音乐/音效高级剪辑技能（0.11.0）

- **新增技能 `skills/audio-transition`（音乐/音效高级剪辑）**：按作者原包完整收录五条能力——① 音乐结尾淡出与「余音拖尾」（干声 0.5s 淡出后由空间混响＋延迟回声余韵自然消散到静音，或纯曲线淡出）；② 音乐不够长时的节拍对齐循环延长（自动节拍检测、整数拍循环段无缝接续、接缝缓入缓出、结尾淡出）；③ 两首音乐衔接转场（A 段淡出＋B 段淡入等功率交叉衔接，叠加重音对齐的 slow down 渐强下坠＋hit 重击音效）；④ J-Cut / L-Cut 声画错位剪辑方法论；⑤ 声音设计三作用与四层声音结构。
- **随包内容**：`references/techniques.md`（三套效果结构与 DSP 实现说明）、`references/sound-design-playbook.md`（方法论判据表、参数表与执行链路）与 5 个本地可执行脚本（`audio_transition.py` / `music_extend.py` / `music_fade_out.py` / `music_join.py` / `ffmpeg_locator.py`）。三条技巧全部在本地用 FFmpeg + NumPy 完成，区间外原声逐采样保留，视频画面零重编码回填，成品自动回读校验。
- 同步三份清单版本号至 `0.11.0`，并在豆包插件包展示元数据、Studio Vault 分工边界与豆包入口路由中补入该技能。

## 下线场景参考图技能、精简运镜技能内重复段落与豆包排障指引改写（0.10.1）

- **下线 `scene-reference`（剧本场景参考图）技能**：删除技能目录、清单条目与豆包展示元数据，剧本创作与改稿的下游衔接只保留分镜与运镜设计。
- **运镜技能内移除 `Failure handling` 与「常见翻车点」两段**：逐张技法卡自带的「模型做不到时的等价替代」与「常见误用」保留在 `references/techniques.md`，选型流程、技法索引与四块式输出契约不变。
- **豆包重名排障指引按实测改写**：`skill name already exists` 的处置改为「只有日志报出 623010003 才去删同名独立技能」，并点明 `.user_skills` 下的同名目录是插件自身的本地副本不能删；升级路径统一写「插件 · 技能 → 添加 → 上传插件 → 上传并替换」。
- 三份清单版本号同步至 `0.10.1`。

## 纯化并零删改整合 `camera-movement` 电影感运镜技能、独立剥离 `script-writing` 短剧剧本技能（0.10.0）

- **零删改合并重组 `camera-movement`（电影感运镜与机位设计）**：
  - 逐字节原样并入 `cinematic-camera-movements` 的 **`references/techniques.md`**（10 个家族、19 张电影感运镜技法卡 + 附：道具与动线调度 + 5 条派生原则 + 参数速查表）及完整选型流程（`Inputs to collect`、7 步 `Procedure` 含「先判断谁在动」防误动机位与 4 条校验、`A1–J` 技法索引表、单镜四块 `Output contract`）；
  - 与原 `camera-movement` 的 **5 维空间路径语法（起点—路径—终点）、多镜轴线连续性（`continuity.md`）、6 种双人/空间构图镜头库（`shot-library.md`）、动画专属镜头节奏（`animation-rhythm.md`）、跨平台 GPU 白模预演引擎（`blockout-engine.md` + `scripts/*`）及 Studio Vault 版本/素材绑定** 合并重组，原有 5 份参考分册、2 份白模脚本及 `#描述格式` 锚点逐字节保持不变，下游 `animation-director`、`sd25-pe`、`minimax-h3-design`、`split-video-draft`、`continue-video-prompt` 全部零断链。
- **独立剥离 `skills/script-writing`（短剧剧本创作与改稿）**：
  - 将原塞在 `camera-movement` 头部的短剧灵感讨论、人物关系图谱与跨窗口未定稿核对、从动机写表演、场尾最后一拍收束、本地 Markdown 剧本成稿与最小修改、`doc_kind="script"` 版本快照及下游 `camera-movement` 衔接原文独立为单文件轻量技能 `script-writing`；
  - 同步更新三份清单版本号至 `0.10.0`，并在 `doubao_plugin_zip.py` 补齐 `script-writing`、`animation-director` 与新版 `camera-movement` 的豆包展示元数据。

## 豆包个人插件升级闭环与重名判定修正（0.9.9）

- **豆包工作侧插件升级闭环打通**：豆包桌面端「插件·技能 → 添加 → 上传插件」上传 `minimax-design-doubao-plugin-v<版本>.zip`，在提示里选「上传并替换」即可把已安装的个人插件换成新版本。实测把本机已装插件换成 0.9.8 包成功，插件目录与上传包 132 个文件逐一校验一致，新句已落地。
- **不再删除豆包放置的插件技能副本**：豆包桌面端会把已安装个人插件的技能原样写进 `.user_skills/`（实测与插件内同名技能文件集与大小完全一致）。安装器过去把这些目录当成云端重名副本退役掉，等于删掉插件自己的技能。现在只有内容与已装插件不同的残留副本才会退役；与已装插件逐字节一致的目录保留，并在回执里列为 `kept_plugin_skill_copies`。
- **云端重名判定改为按错误证据**：豆包 SDK 日志里的 `skill=<名>, id=<数字>` 是工作区同步器在列举它已装的技能（内置技能与插件提供的技能都在内），不是重名证据。现在只有同一行还报出 623010003 重名错误码时才判定为重名；没有错误证据时不再输出任何指向「我的技能」的删除指引，避免误删插件自己的技能。
- 三份清单版本号统一升到 0.9.9。

## 镜头节奏分册文末说明再精简（0.9.8）

- `camera-movement/references/animation-rhythm.md` 文末关于第 6、7、8、9 节归属的那行说明，删掉末尾一句对效力范围的限定，只保留这几节是按 `animation-director` 的 `SKILL.md` 正文做的操作化。
- 三份清单版本号统一升到 0.9.8。
## 技能正文清稿：删掉自我免责写法、补齐来源边界（0.9.7）

- **清掉 6 处自我免责式表述**：`animation-director/SKILL.md` 的交付边界与入口说明、`minimax-h3-design/SKILL.md` 的交付层级与边界清单、`minimax-h3-design/references/production-templates.md` 的模板出处说明、`minimax-h3-design/references/sources.md` 的手册能力摘要，逐条改成直接陈述做了什么、覆盖什么。
- **通读全部 17 个技能正文后补清 7 处同类写法**（此前按关键词扫描没命中）：`camera-movement/references/animation-rhythm.md` 第 6、8 节的章节标注与文末小节说明、`animation-director/SKILL.md` 的时长规范句、`minimax-h3-design/references/sources.md` 的核查清单小节、`minimax-h3-design/references/design-workflow.md` 的部署教程与安装命令两条、`minimax-h3-design/references/h3-guide.md` 的开源扩写指南条目、`minimax-h3-design/SKILL.md` 的参考目录说明、`camera-movement/references/source-analysis.md` 的取证依据句。改写后正文只保留可直接执行的规则与使用约束。
- **修复 `animation-director/SKILL.md` 第 4 步整段重复**：同一条运镜规范说明在同一小节里出现两次，删除重复的一次。
- 三份清单版本号统一升到 0.9.7。
## 清除技能内的防御性表述与来源标记，迪士尼动画规则去重收尾（0.9.6）

- **移除技能正文里的防御性表述**：`camera-movement/SKILL.md` 的来源声明段改写为一句直接说明；`animation-director/SKILL.md` 的「范围与来源」说明段、第 2 步的「不宣称是迪士尼官方角色分类」从句、第 4 步的「原包…未取得」从句全部删除或改写，正文只留规则本身与适用范围。
- **移除两份参考文件里的来源标记**：`references/character-motion.md` 与 `camera-movement/references/animation-rhythm.md` 的抬头说明与替换提示删除，改为直接陈述这是本技能的工作方法；来源 URL 清单保留。
- `camera-movement/references/source-analysis.md` 结尾的免责从句删除。
- 三份清单版本号统一升到 0.9.6。

## 迪士尼动画总入口并入插件、十二原则改读作者原文、镜头节奏规则去重（0.9.5）

- **新增 `skills/animation-director`（迪士尼动画总入口）**：把原先装在项目级 `.agents/skills` 的 `animation-director` 收进插件，成为 `minimax-design:animation-director`。入口自身承载导演工作流（第 1–5 步）、角色动势分级与「画面内容／时间线／全局约束」三项交付格式。
- **镜头节奏规则去重**：第 4、5 步原先重复写死的规则——每镜一个主要任务、景别选择、运镜五要素、摄影重音的起幅到落幅、镜头预备与到位减速、甩摇的触发与落点、切点服务动作与信息、动态细节的观看方式、慢动作与变速的进入退出、光影沿用场景光源动机、跨镜动作接续——全部删除，改为引用同插件 `camera-movement` 的 `references/animation-rhythm.md`（动画专属节奏层）与通用部分（`SKILL.md`、`references/shot-library.md`、`references/continuity.md`）。正文与分册不再存在两份同源规则。
- **十二原则改读作者原文**：第 3 步改读 `design-disney-animation-prompts` 的 `references/prompt-framework.md` 第 2 节（先拆动作、再分配原则；含动作层与全片层分层、按动作类型分配必选原则、可形变与跟随部位、夸张强度、密度控制、写法对照表）；原 `references/animation-principles.md` 一并移除。
- **`references/character-motion.md`**（角色动势分级与逐动作约束）保留，作为第 2 步的内部工作方法。
- `.minimax-plugin/plugin.json` 的 `skills` 数组由 16 项增至 17 项；三份清单版本号统一升到 0.9.5。

## 调用级审计日志、通用叠加/遮罩合成引擎、缓存回收与进程去重、检索补齐与豆包重复技能闭环（0.9.4）

- **新增 append-only 调用级审计日志（`call_log.py` / `call_log_summary.py` / `skills/edit-from-source/scripts/call_log_cli.py`）**：两个 MCP 服务器（`minimax-design` 与 `minimax-design-compute`）的每次 `tools/call`、进程内直调的媒体工具、以及以子进程或 Agent 沙箱直接启动的媒体脚本，各写一行 JSON，回答「谁在什么时候调了什么、耗时多久、有没有失败」，不依赖会轮转消失的宿主日志。日志写在已部署插件之外，不随安装覆盖。写日志全程 best-effort：任何失败都被吞掉，绝不改变工具返回值。`MINIMAX_DESIGN_CALL_LOG=0` 整体关闭，`MINIMAX_DESIGN_CALL_LOG_DIR` 改目录；`run_media_tool` 会设 `MINIMAX_DESIGN_CALL_LOG_PARENT`，避免父进程与子 CLI 把同一次调用记两遍。`call_log_summary.py` 是纯只读汇总（按天、按工具 Top-N、耗时分位），不写不删。
- **新增通用叠加/遮罩合成引擎（`skills/edit-from-source/scripts/overlay_engine.py` / `overlay_track.py`）**：用图层 JSON 描述叠加与遮罩，逐帧合成，整段视频不读进内存；跟踪复用 `overlay_track`，OpenCV 保持可选，缺依赖时抛 `DependencyMissing` 交由上层询问，不静默降级。**本版只作为 CLI 脚本提供，尚未接入 MCP 工具。**
- **新增只读缓存盘点与显式清理（`cache_maintenance.py`）**：除 `apply_prune` 外全部只读；只有显式 `apply_prune(plan)`（或 CLI `--apply`）才删，且只删 `plan["candidates"]` 中仍位于 `<cache_root>/segments`、大小与 mtime 仍与计划一致、且是普通非链接文件的条目。`<cache_root>/shot_index` 永不扫描、永不清理。引用判定是全有或全无：只要有任一已知项目根无法完全解析（缺 `edit-project.json`、账本缺失或不可读、渲染参数不全、键方案不支持、`fast_media` 导入失败等），`plan_prune` 直接返回零候选并在 `notes` 说明原因；一个已知项目根都没有时同样返回零候选。清理不会造成二次重编码或画质损失。
- **新增重复 MCP 进程只读检测（`process_dedupe.py`）**：只枚举与分组，不终止、不发信号、不挂起、不改任何进程，也不写文件；Windows 走 PowerShell `Get-CimInstance Win32_Process`（wmic 兜底），POSIX 走 `ps`；枚举失败降级为空结果加原因，不抛异常。
- **新增可移植 FFmpeg/FFprobe 定位（`skills/edit-from-source/scripts/ffmpeg_locator.py`）**：按 `FFMPEG_BINARY`/`FFPROBE_BINARY` → `MINIMAX_DESIGN_FFMPEG_DIR` → `PATH` → `imageio_ffmpeg` 自带二进制（仅 FFmpeg）→ MiniMax Design 桌面应用自带目录的顺序解析，候选全部来自环境变量、平台或本文件位置，不含机器专属路径。
- **Studio 检索补齐（`asset_vault.py` / `studio_server.py`）**：`studio_search` 的 `scope` 新增 `prompts`、`asset`、`entity`、`script`、`relation`、`collection`、`project`；`prompts` 只搜提示词 Markdown，其余把全文命中限制在对应记录类型。
- **豆包重复技能只读体检与冲突退役（`install.py` / `install_hosts.py` / `test_install_hosts.py`）**：新增 `install.py --verify-doubao-skills`，只读报告豆包云端重复技能、本机 `.user_skills` 状态与豆包 SDK 日志计数；部署时按「纯插件托管 / 被用户改过 / 无关」三类判定 `.user_skills/<skill>`，只退役纯托管副本，被用户改过的原样保留并在回执列出自定义文件；此前已退役又被云端重新下载回来的目录不会再次退役。
- **运镜规范新增动画专属分册（`skills/camera-movement/references/animation-rhythm.md`）**：镜头强度曲线、摄影重音起幅到落幅、阅读停顿、多层运动里的单一焦点、慢动作与变速、切点、跨镜动作接续与光源动机。整份文件带闸门，只在动画分镜任务启用，真人短剧与实拍感分镜不读；`camera-movement/SKILL.md` 第 6 步已加对应入口。

## 修复豆包工作个人插件升级 `skill name already exists` 重名冲突、强化角色换装与从 0 建档分流隔离（0.9.3）

- **根治 `.user_skills` 双写引发的豆包云端独立技能抢名与 `623010003` 后台循环重传（`install_hosts.py` / `test_install_hosts.py`）**：
  - 豆包桌面端会将 `.user_skills/` 下的每个子目录自动作为独立「个人技能」（`source_type=USER`）上传至豆包云端「我的技能」，与个人插件 ZIP 内的 `skills/<name>` 共享账号全局唯一命名空间；此前 `0.8.2` 在 `plugin_zip` 模式下自动向 `.user_skills/` 同步技能，导致插件新增技能（如 `studio-vault`、`continue-video-prompt`）被提前注册为独立个人技能，进而在点「更新个人插件」时触发 `Error: skill name already exists` 拦截，且旧技能每 30s 触发 `api_code=623010003` 后台重传；
  - 默认 `plugin_zip` 模式（`install.py --all-hosts` / `--doubao-work` 未显式指定 `SKILLS_DIR`）现已彻底停用 `.user_skills/` 自动双写，自动清除历史残留的 `doubao-skills.txt`，并安全退役本机豆包各 Profile `.user_skills/` 中纯插件托管的重复技能目录（严格校验 `SKILL.md` `name` 且存在任何用户自定义文件或非本插件技能时 100% 原样保留），并在 `stale_installed_plugins` 回执中给出明确排障指引。
- **对齐豆包官方插件包体积与条目上限校验（`doubao_plugin_zip.py`）**：
  - 将本地校验器的 ZIP 压缩体积、解压总大小上限从 `80 MiB` 收紧为豆包官方 `release.md` 规定的 **`16 MiB`**，ZIP 条目数上限从 `10240` 收紧为 **`1024`**，并补充豆包总控 `SKILL.md` 与 `README.md` 的重名恢复指引。
- **严格隔离「已有角色整套换装」与「新角色从 0 建档」路由并加固局部换装重叠区防接缝（`design-character-lookup` / `partial-wardrobe`）**：
  - 重排 `design-character-lookup/SKILL.md` 顶部硬分流表，将「已有母版角色整套换装（必须整张图一次重画，禁止套用 1:1 大头照拆裁/本地拼图）」前置并明确与「尚无母版新角色从 0 建档」互斥，消除强禁令串味；
  - 在 `partial-wardrobe/SKILL.md` 补充防接缝规范：当旧母版左侧大头像羽化肩部与右侧正面小人袖口在水平方向重叠时，严禁全高直线竖切压过左肩羽化边，仅精确回贴实际改动的矩形子区（如裤腿/鞋履）并核查拼缝像素连续性。

## 多代「源片的源片」剪辑血缘全自动穿透、原片防误删保护与 Studio Vault 血缘挂接（0.9.2）

- **剪辑全链路内容指纹级多代血缘自动记录与上游预嵌入（`media_input.py` / `fast_media.py` / `burn_subtitles.py` / `separate_audio.py` / `cloud_cinematic_sep.py`）**：
  - `assemble_edit_video`、`concat_edit_videos`、`export_edit_subtitles`、`remux-audio` 与 `process_audio_bgm` 每次产出音视频文件时，自动按「内容指纹 + 规范路径」双索引写入血缘回执（精确保留父片段截取区间 `start_frame..end_frame` 与倍速），并**即时预嵌入全部上游祖先链**（例如 `角色设定图/垫图 → 原始母片 A/B → 黑边剪辑中间片 M1 → 烧字幕中间片 M2 → 混配乐成片 Final`），每次工具调用直接在 `source_lineage.root_sources` 返回最底层的“源片的源片”。
- **成片账本与 Studio Vault `lineage_edges` 自动收编挂接 + 中间片清理后永久溯源（`studio_deliverables.py` / `asset_vault.py` / `studio_server.py`）**：
  - `studio_deliverable(action="record_commit"|"finalize_and_clean")` 自动向上穿透找出全部底层原始母片（“源片的源片”），自动标记为 `shared_origin` 受保护源，确保定稿清理 `M1`/`M2` 等临时中间片时 **100% 不误删底层原片**；
  - `finalize_and_clean` 定稿时自动将尚未入库的底层原始母片原地零拷贝补登记为 `origin` 资产，写入 Studio Vault `lineage_edges` 多级血缘边，并自动串联原片在 Vault 中已有的更上游父资产（如角色母设定图、尾帧衔接垫图、上一段视频）；
  - 新增 `studio_deliverable(action="lineage", path=... | deliverable_id=... | session_id=...)`，并增强 `studio_asset(action="lineage", asset=<ID或本地路径>)`——**即便中间过程片已被清理删除**，仍可随时一键查回全部祖父级源片、截取帧区间与多代血缘树。

## 区间音频分离 100% 原声直通、原生单次平滑遮幅动画 `letterbox` 与视频分镜 Cut 点跨会话持久化复用（0.9.1）

- **区间音频分离回拼修复与无配乐/静音段 100% 原声自动直通保护（`audio_separation.py` / `separate_audio.py` / `cloud_cinematic_sep.py`）**：
  - 将高质量模式（`quality="high"`）`mix_cinematic_stems` 默认 `speech_gain_db` 与 `sfx_gain_db` 归零为 **`0.0 dB`**（消除未经授权的 `+6.5 dB` 全轨增强人声污染），补齐 `[start, end]` 精确交叉淡化回拼至区间外 100% 原声及 PyAV 零重编码视频回填；
  - `fast` 与 `high` 双档默认开启 **`preserve_clean_intervals=true`**：以 50ms 窗口自动识别原声静音或无配乐能量区间，即使未显式传 `start`/`end`（如 15s 视频仅前 2s 有音乐、后 13s 无配乐/静音），后 13s 也自动平滑直通 **100% 逐采样原始音轨**（24-bit PCM 零重采样/神经网络底噪）。
- **原生单次平滑电影遮幅/上下黑边推入退出动画与零缩放画面移位（`fast_media.py` `letterbox`）**：
  - `assemble_edit_video` 顶层与单段 `clip`（及 `edit_cli.py assemble --letterbox`）原生支持 `letterbox`（像素高度如 `138`、画幅比如 `{"ratio": "2.39:1"}`，或动态缓动 `{"bar_px": 138, "shift_y_px": 138, "in_s": [4.67, 5.42], "out_s": [11.42, 12.17], "easing": "cosine"}`）；
  - 底层自动编译为同源 `split + overlay:eval=frame` 与 `pad + crop` 逐帧 `y` 位移（规避 FFmpeg 7 中 `crop` 宽高与 `drawbox` 仅在初始化 `t=NAN` 求值一次、`overlay` 默认 `eval=init` 的报错陷阱，杜绝将视频拆成数十个单帧片段）；未进入黑边动画区间的相邻片段自动跳过滤镜并保持 0% 损耗 GOP Smart-Cut 直拷。
- **视频分镜 Cut 点内容指纹级跨会话持久化与按镜号直接剪辑复用（`inspect_media.py` / `fast_media.py` / `edit_cli.py`）**：
  - `inspect_edit_media` 首次扫描后自动以 `< 0.5ms` 内容指纹（体积 + 首/中/尾 256KB SHA-256）将 `cut_frames`、`shots` 与帧差曲线持久化至 `~/.minimax-design/cache/edit/shot_index/`——文件移动、复制改名或跨宿主会话重查均 `< 2ms` 秒级命中（`shot_cache_hit: true`），支持 `cut_frames=[...], save_cuts=True` 固化精修切点，且 `probe_edit_media` 自动附带 `cached_shots`；
  - `assemble_edit_video` 直接支持 `{"source": ..., "shot": 0}` 或 `{"shots": [0, 3]}`（含负索引与 `trim_head_frames`/`trim_tail_frames`，CLI 支持 `--clip "a.mp4:shots0,3"`）按镜号抽选拼接；同时将 `install.py` 的 Windows/Linux NVIDIA CUDA 12 动态库补齐改为非阻塞后台静默进程，确保全宿主同步秒级完成。

## Agent 原生结构化一维声音感知、零配置硬件加速 Whisper、VLM 画面检视、全平台画质优先剪辑与双语字幕光学居中（0.9.0）

- **新增零波形图纯结构化一维声音感知工具 `inspect_edit_audio`（`inspect_audio.py` / `edit_cli.py audio`）**：
  - 彻底终结 Agent 手写脚本「画声音波形图/频谱图 PNG → VLM 读像素刻度 → 再画局部放大图」的低效失真循环：纯音频流内存解码（`< 0.15s` / 30s 素材，0 张图片落盘），仅需 1 个必填参数 `source`（直吃路径、`file://`、`https://`、`ast-...`）；
  - 基于内置 **Silero VAD v6 ONNX**（跨 Windows / macOS / Linux 免 GPU 运行，无 ONNX 环境自动回退 10ms STFT 人声频带 + ZCR 检测）与 10ms 多频段声学特征（取消 150ms 盲桥接）：精确输出 `speech_spans`（含秒与帧号；设 `transcribe=True` 同步附带逐词时间戳）、`non_speech_events`（区分 `breath_or_mouth` 台词气口/吸气声、`transient_sfx` 动作瞬态声与 `bgm_or_ambience`）、`silence_valleys`（每处 `≥ 60ms` 停顿谷底均给出对齐波形过零点与视频帧边界的 **`best_cut_s` + `best_cut_frame`**）及可直接喂给 `assemble_edit_video` 的 `suggested_keep_clips`。
- **全平台零配置 Whisper 10x–40x 加速与一步字幕草稿（`transcribe_dialogue.py` / `extract_edit_dialogue`）**：
  - `model` 与 `cache` 全部改为可选：自动扫描复用本机 `~/.cache/huggingface/hub/` 或 `~/.minimax-design/models/asr/` 已缓存模型（支持直传 `"auto"`/`"medium"`/`"small"`/`"turbo"` 及首次自动拉取），共用全局 `~/.minimax-design/cache/asr/` 并用轻量文件元数据指纹取代对 GB 级 `model.bin` 的重复哈希；
  - 跨设备自适应硬件加速：在 Windows/Linux NVIDIA 设备自动挂载 CUDA 12 动态库并经真实 `encode()` 探针启用 **`cuda` `float16`**，在 Apple Silicon（自动识别 P 核数）与多核 CPU / 云端无 GPU 容器自动回退最优物理核 `int8`；默认开启 `vad_filter=True` 根治静音段 6 轮温度回退卡顿与 `"Thanks for watching!"` 静音幻觉，并在常驻进程提供 180s 空闲自动释放的温热模型复用（连续微调 `0.00s` 加载）；支持 `output` 直出 `.json`、`.srt` 或 1080p 光学居中 `.ass`。
- **新增适配 VLM 直读的画面检视工具 `inspect_edit_media`（`inspect_media.py`）**：
  - 检视页硬限制 **`≤ 1536 × 1152 px`**、配 **≥22px 粗体角标（`f0185  7.71s`）**、以 `4:4:4` `.jpg` 输出至 `~/.minimax-design/cache/inspect/`（0 散装 PNG），JSON 仅返回紧凑摘要；支持 `view="shots"`、`view="range"`（含 `crop` 局部放大、`settled_spans` 停稳帧及 10ms `audio_summary`）与 `view="seams"` 接缝/PTS/音画同步体检。
- **全平台防画质衰减升级：混合编码零损 Smart-Cut、防多代配方自动展平、画质优先校准（`SCHEMA = 6`）与双语字幕光学居中**：
  - **混合编码 GOP Smart-Cut（0% 画质损失）**：`assemble_edit_video` 默认保留同步原声（`5ms` 防爆音微淡变 + `freeze_frame` 精确循环锁帧 + `audio_events` 混音与 `duck_db` 对白自动压低）与异分辨率 `fit="auto"`；同画幅时间线即使混有 H.264 与 HEVC 素材，仍自动按主导编码对完整 GOP 执行 `-c:v copy` 比特无损直拷，仅重编少数异编码片段与切口边缘，并以时间线**最高码率母片**锚定画质档位；
  - **防多代级联重编（嵌套配方自动展平）**：自动记录无滤镜直切配方（`~/.minimax-design/cache/recipes/`），后续微调若把上一轮预览 MP4 当输入源，自动展平映射回未改动的原始母片一次性导出，结合 `~/.minimax-design/cache/segments/` 单段缓存实现改 1 刀其余段 `0` 重编秒级复用；修复 `concat` `annexb_ts_copy` 首帧 PTS 偏移；
  - **全平台画质优先帕累托选路（`SCHEMA = 6`）**：覆盖 NVIDIA NVENC、Apple Silicon VideoToolbox、Intel QSV、AMD AMF、Linux VAAPI 与 CPU `libx265`/`libx264`，在 `1.45×` 防膨胀门禁内改为 **55% 画质（PSNR/SSIM）+ 30% 阻尼速度 + 15% 单向防膨胀**（绝不奖励欠码率涂抹细节的编码器），同步上调全平台 `high` 档量化精度；
  - **中英双语 ASS 字幕全角标点自动光学居中（`optically_center_ass_text`）**：`burn_subtitles.py` 与 `assemble_edit_video(ass=...)` 烧录时自动补偿居中中文行末尾全角标点（`！`/`？`/`。`/`，`）右侧留白造成的 `10–15px` 左偏，使中英双语可见墨迹中心跨全平台对齐至 `< 1–2px`。
- **补齐区间去人声 `remove_vocals`、独立自举 `edit_cli.py`、中英双语 `tool_search` 与云/本地统一工作区守卫**：
  - `process_audio_bgm(mode="remove_vocals")` 支持 `[start, end]` 区间剔除杂音人声并保留环境音/SFX/BGM 及视频零重编码回填；
  - `edit_cli.py` 支持在无上层插件根目录的豆包 ZIP `<技能目录>` / 云沙箱中 100% 独立运行 `probe`/`audio`/`transcribe`/`inspect`/`assemble`；
  - 核心 MCP 工具补充 `【中文意图词 | English Keywords】` 并从 `tools/list` 隐藏已淘汰的旧重复工具（`tools/call` 保持 100% 兼容）；`server.py` / `studio_server.py` 支持磁盘更新自动热重载、精确字段级参数报错、`https://` 单次缓存、项目固定 `root_path` 解析（`resolve_workspace`）与聊天临时目录告警。

## 解除角色图像脚本 `.png` 格式锁，原生支持高效 `.webp` / `.jpg` 4:4:4 与高速 `.png`（0.8.4）

- **解除本地角色处理脚本与联络表的 `.png` 强制限制（`compose_character_sheet.py`、`mosaic_turnaround.py`、`wardrobe_panel.py`、`asset_vault.py`）**：
  - 统一按输出文件名后缀自动编码：**`.webp`**（默认逐比特真无损、比 PNG 省约 35%，支持 `wardrobe_panel.py` 逐像素二进制校验；传入 `--quality 95` 时肉眼无差、省约 85%）、**`.jpg/.jpeg`**（默认 `q=95` `4:4:4` 无色度降采样、省约 76%、编码提速 ~58× 且全平台 100% 兼容）以及 **`.png`**（移除慢 6 倍的 `optimize=True`，改为高速 `compress_level=6`）；
  - `studio_asset(action="pack")` 联络表同步放开 `.webp` 输出并为 `.webp`/`.jpg` 补充高质量编码参数；
  - 更新 `design-character-lookup` 与 `partial-wardrobe` 文档，明确直接复用原图时**不把原 `.webp`/`.jpg` 硬转成 `.png`**，并补充全格式单测（验证 WebP 无损与 PNG 逐像素一致）。

## 优化人物建档「原图可用直用 + 最小改动」灵活策略（0.8.3）

- **左侧大头照能直接用原图就绝不多此一举生图（`design-character-lookup/references/create-character-from-scratch.md` & `SKILL.md`）**：
  - 将第一步拆为清晰的三级分流：**① 原图本身清晰可用 → 直接采用原图（最多本地无损裁成 1:1，零生图、零脸型肤色漂移）**；**② 存在明确硬伤（遮挡/贴纸/水印/严重歪斜/切头顶）→ 仅做最小局部清理**，原图已干净的背景、自然光线、肤色、五官与衣领全部原样保留，绝不强行换浅灰/浅米灰底或强行改成白衬衫，也不堆砌泛化骨相模板词；**③ 无参考照纯文字建角 → 才从零生成 1:1 人脸资产**；
  - 放开背景颜色死锁：第二步全身三视图背景与光感灵活匹配第一步实际底色（或清爽纯白底，不再任何位置要求浅灰/浅米灰），第三步本地 Pillow `compose_character_sheet.py` 原生兼容浅底融底（`--seam feather`）与实拍原图利落拼合（`--seam clean`）。

## 强化人脸复刻保真规范并修复豆包工作技能同步与旧插件告警（0.8.2）

- **沉淀参考图复刻人脸与肤色保真红线（`design-character-lookup/references/create-character-from-scratch.md` & `SKILL.md`）**：
  - 明确 1:1 人脸与三视图强制使用 **5500K 中性白光 + 高明度纯白/极浅中性冷白底（`RGB ≥ 242`）**，禁用「浅米灰/暖米灰」等暖暗灰底，避免拉偏生图模型全局白平衡导致肤色暗沉发黄；
  - 明确参考照片复刻人脸时**禁止用「浓眉、清晰下颌线」等泛化骨相模板词覆盖原图**，显式锁死原图五官比例、年龄感、肤色明度冷暖与固有小痣等微特征，严格保留头顶 2%–5% 呼吸边不裁切，并对单张大倾角/遮挡自拍优先提醒补充正面/半侧照；重申严禁跳过本地 Pillow 合图直接一次生出整张 `16:9` 设定图。
- **修复豆包工作升级同步盲区与旧插件告警（`install_hosts.py` / `test_install_hosts.py`）**：
  - `plugin-zip` 模式下运行 `install.py --all-hosts` / `--doubao-work` 时，自动探测豆包工作当前活跃 Profile（对照 `Local State` 的 `last_used`）的 `.user_skills/`：若已存在本插件管理的技能目录，自动同步升级全部技能与总控入口（不再只生成 ZIP 而把本地 `.user_skills` 留在旧版）；
  - 新增只读旧插件体检（`stale_installed_plugins`）：扫描活跃 Profile 的 `plugins/*/plugin.json` 中已导入的旧版 `minimax-design` 私有插件包，对比缺失技能与过期文件数并在回执中给出明确的重导入路径提示。

## 新增从 0 新建人物资产三步流程与本地 Pillow 无损合图工具（0.8.1）

- **完善 `design-character-lookup` 的「从 0 新建人物资产」工作流（`references/create-character-from-scratch.md`）**：
  - **第一步：1:1 正面头肩人脸资产**——明确 `1:1` 画幅、`0°` 纯正面平视（`85mm` 人像透视）、自然中性基准表情、均匀柔和纯白/极浅灰棚拍光，取景严格包含完整头顶与发型外轮廓（含角色自身头饰或特殊头部特征）、正面五官、颈部、衣领/领饰、双肩上沿斜坡与胸口最上沿（锁骨下约 3–5 cm，不含胸肌中下段与手臂），确认后以 `origin` / `character_portrait` 入库并绑定 `default_portrait_asset_id`；
  - **第二步：全身三视图**——以第一步 1:1 人脸资产锁脸生成横向 `4:3`/`3:2` 并排等高三视图（正面自然垂臂直立｜正侧面默认朝左 `90°`｜背面 `180°`），头脚齐平且棚拍底色与光线严格统一，确认后以 `origin` / `character_turnaround` 入库；
  - **第三步：本地无损合图（严禁调用图像生成技能）**——新增纯 Python + Pillow 脚本 **`scripts/compose_character_sheet.py`**，自动对齐中性浅底色差、裁除三视图外侧冗余白边、以头部安全盒保护完整头廓零裁切并支持右缘柔化融底（`--seam feather|clean|exact`、`--aspect 16:9|auto`），确定性拼成无损 PNG 清晰总设定图并输出 `split_x` 几何回执；入库 `origin` / `character_sheet` 并记录双父血缘（`[人脸资产ID, 三视图ID]`），按需衔接本地 `mosaic_turnaround.py` 出打码版。

## 新增分镜续写技能 `continue-video-prompt` 与下一段垫图/声音参考自动推荐引擎（0.7.0）

- **新增独立通用技能 `continue-video-prompt`（分镜续写与垫图推荐）**：
  - 面向“基于已拍或已写的上一段往后续写下一段”场景，与负责整篇母稿拆段的 `split-video-draft` 清晰分工；
  - 以柔性创作指导替代一刀切硬禁令：区分真实视频延长（`@视频N`）与独立生成下一段，引导以无跨段记忆视角补全未传图延续物件的正面视觉细节、精简上段无关负面词以防注意力漂移，并将修图备注与画幅帧率留在正文之外（全技能与代码零具体项目/题材词硬编码）。
- **新增 `prompt_asset_bindings(action="recommend")` 自动推荐下段垫图与已有声音参考（`prompt_continuity.py`）**：
  - 毫秒级聚合 Studio Vault、`prompt-sequence.json`、上一段 `.assets.json` 与本地 `assets/`，自动推荐并按目标模型预算预排 `@图片N` / `@音频N`：
    1. 优先置顶晚于上一段的新截帧/尾帧衔接垫图；
    2. 锁定上一段该角色当前使用的造型版本（防止误召回早期场次旧服装），并列出更新变体；
    3. **已有声音参考自动带上、不强求配齐**：声纹图优先自动带上（同角色音频附作备选），无声纹图则自动带上音频文件，无音频文件但记录过**文字声线描述**时自动带出文字描述；没有任何音频参考的角色/道具/场景静默跳过、零打扰；
    4. 按剧情关键词自动捞回库内可复用道具与场景垫图，并对历史上反复需要排除多项原图内容的参考图附加温和的洁净度提示。
- **新增非阻断柔性体检 `prompt_asset_bindings(action="audit")` 与 `bind` 轻量 `advisory_notes`**：
  - 双 STDIO Server（`studio_server.py` 与 `server.py`）同步开放只读 `recommend` 与 `audit`（支持 `studio_read_batch` 并发）；
  - 纯数据驱动前后段比对与结构化检查，仅返回非阻断参考建议（检测开口角色漏带库内已有声纹/音频、前段独有元素残留在本段负面词、独立负面约束段落、制作/参数混入正文与多排除项脏参考图），且自动识别 `@视频N` 延长模式零误报。

## 常规剪辑全面升级 HEVC 硬件加速、Smart-Cut 零损裁剪与帕累托多目标选路（0.6.0）

- **全平台 HEVC (`hvc1`) 成为常规本地剪辑默认编码 + 源码率自适应防体积膨胀（`media_acceleration.py` / `fast_media.py` / `burn_subtitles.py` / `h3_edit_*`）**：
  - 全链路新增 `codec="hevc|h264|auto"`（全局默认 `hevc` + `-tag:v hvc1`，显式可切 `h264` 或 `auto`），覆盖 NVIDIA `hevc_nvenc`（p6 HQ + AQ + Lookahead + Multipass + `b_ref_mode=middle`）、Apple Silicon `hevc_videotoolbox`、Intel `hevc_qsv`、AMD `hevc_amf`、Linux `hevc_vaapi` 与 CPU `libx265`（`sao=0:strong-intra-smoothing=0:deblock=-1,-1:aq-mode=3` + 10-bit `master` 档）；
  - `quality_mode="high"` 改为基于源每像素码率（`bpp`）的三档自适应：低码率 AI/网源（如 `1–3 Mbps` 720p HEVC）自动收敛至 `hevc_nvenc CQ 23` / `libx265 CRF 20`（实测 VMAF `99.1–99.5` 肉眼无差，较旧版缩小 `60–75%` 体积），高码率实拍源保持无妥协档；
  - 音频防膨胀：不再把 `128k` 有损 AAC 原声盲升至 `320k`，未改音轨优先 `-c:a copy`，需重编时按源码率智能定档。
- **GOP 边界 Smart-Cut 零损极速剪辑与 HEVC 原生拼接 + 新增 `assemble_edit_video` MCP 入口**：
  - `fast_media.py assemble`（及新增一等 MCP 工具 **`assemble_edit_video`**）在无像素修改时自动启用关键帧边界 Smart-Cut：未切开的完整 GOP 100% 走 `-c copy` 比特无损直拷，仅重编切点旁 1–3 秒半个 GOP，并逐帧解码校验总帧数；
  - `concat_edit_videos` 移除 `h264` 锚点偏置，原生支持 HEVC 锚点流复制与 `hevc_mp4toannexb` 零重编拼接。
- **帕累托多目标硬件校准（`SCHEMA = 5`）、云端纯 CPU 零冷启路径与 FFmpeg 7 防偏色修复**：
  - 废除纯速度排名：新增 `MAX_SIZE_RATIO_VS_CPU = 1.45` 体积膨胀硬门禁（直接淘汰 7.65×/16.25× 膨胀的 AMD 核显路线），并以「50% 体积效率 + 30% 阻尼速度 + 20% 画质」帕累托评分选路；
  - 修复 `measure_visual_fidelity()` 帧序对齐（`setpts=N/TB`）与 `assemble` / `concat` / `burn_subtitles` 在 FFmpeg 7 中对未标色域源（`color_space=2`）漏加前置 `setparams` 导致的静默 BT.601→BT.709 亮度/色偏缺陷；
  - 云端无 GPU 纯 CPU 容器 0ms 跳过硬件探测，并按核数自动为 `≤6` 核容器选用 `libx265 -preset fast` + `pools` 限流。

## 互动短剧移动端低延迟 HEVC 编码与防卡死/音画同步审计（0.5.3）

- **移动端 WebView 低延迟闭 GOP HEVC 默认档与强制 IDR 保护（`interactive_drama.py`）**：
  - `distribution="xiaohongshu_minitool"` 下的 HEVC 编码从 `bframes=8:ref=5:keyint=240`（`DPB=6` / `reorder=2` / `max_latency=9`）切换为移动端低延迟配置 `open-gop=0:keyint=72:min-keyint=1:bframes=2:b-adapt=2:b-pyramid=0:ref=3:rc-lookahead=32`（`DPB=4` / `reorder=1` / `max_latency=3` / 3s GOP），同时在 `-x265-params` 内显式写入 `colorprim=bt709:transfer=bt709:colormatrix=bt709:range=limited`，根治 SPS VUI 缺失（`colour_primaries=0`）、解码器重排音画滞后及移动端硬解冲刷卡死，且保留 `>99.8%` VMAF；
  - 凡显式锁定非零门禁关键帧时自动设为 `min-keyint=1`，彻底避免周期 `keyint=72` 或场景切点 IDR 落在门禁帧前数帧时静默吞掉 `-force_key_frames`；
- **互动短剧移动端音画同步静态预警与最佳实践（`interactive_drama.py` / `references/interactive-drama.md`）**：
  - `audit_package(distribution="xiaohongshu_minitool")` 新增 JS 静态扫描预警：自动检测 `createMediaElementSource(`（WebAudio 劫持 `<video>` 音轨破坏 OS 音画锁相与蓝牙延时补偿）以及运行期动态修改非 `1.0` `playbackRate`（触发移动端硬解冲刷回滚死循环与音频漂移）；
  - 在 `interactive-drama.md` 沉淀真机四条铁律：局部变速预烘焙进母带全程 `1.0x`、绝不对 `<video>` 调用 `createMediaElementSource()`、`rVFC` 独占主时钟（`rAF` 仅超 150ms 无帧时兜底）及 `DPB<=4 / reorder<=1` 低延迟编码。

## 互动短剧画质优先 2-pass `no-sao` 编码与 MiniMax Code 宿主发现修复（0.5.1）

- **互动式短剧画质优先 2-pass HEVC、零压缩音频与多片工程修复（`interactive_drama.py` / `media_tools.py` / `tool_registry.py`）**：
  - `encode_media` 与 `optimize_package` 新增 `two_pass=True`、`target_video_kbps`、`quality_first=True`（`sao=0:strong-intra-smoothing=0:deblock=-1,-1:bframes=8:b-adapt=2:ref=5:rc-lookahead=40:psy-rd=2.0:psy-rdoq=1.5:rdoq-level=2:qcomp=0.65:open-gop=0` + BT.709 TV）、`aq_mode`、`audio_copy=True`（原音轨零重编码流复制）与 `extra_chars_by_weight`（JS 动态文案按 CSS 字重防漏字）；
  - 根据固定门禁帧间距自适应计算 `min-keyint`（兼容帧间距 `< 24` 的门禁 IDR 关键帧）；
  - `audit_package` 与 `optimize_package` 支持分片字典 `gate_jump_frames={"clip.mp4": [...]}` 消除多片包跨文件关键帧误报，并修复 `measure_video_quality` 的 FFmpeg `split` 滤镜复用缺陷；
  - 更新 `references/interactive-drama.md`，沉淀静帧 WebP 防闪、`requestVideoFrameCallback` 帧级时钟、`rotate(90deg)` 竖屏 `--uh` 居中排版及无门禁连续 BGM 段单流合并铁律。
- **修复 MiniMax Code 宿主自动发现与自愈安装（`install_hosts.py` / `test_install_hosts.py`）**：
  - 增加 `validate_minimax_v1_package` 包结构校验、同版/升级时自动恢复缺失的声明技能并清理空残留目录（`prune_empty_dirs`），确保 MiniMax Code 自动发现并挂载 `minimax-design` 与 `minimax-design-compute` 两个 MCP 服务。

## 技能边界解耦（独立 `studio-vault`）与互动式短剧剪辑并入 `edit-from-source`（0.5.0）

- **技能边界三向解耦**：
  - 新增模型无关的独立技能 **`studio-vault`**（宇宙/剧本、正交资产与不可变版本血缘、多对人物/场景关系图谱、跨剧毫秒检索、类 Git 提示词素材绑定与跨窗口状态机）；
  - **`design-character-lookup`** 聚焦角色英文名核查、整套换装与打码三视图；
  - **`minimax-h3-design`** 纯化为 MiniMax H3 制作简报、三段式多模态提示词与输入约束自检，彻底移出资产库管理与 Colab 执行；
  - **`minimax-design-colab`** 独占链接 Colab 云端算力运行 ComfyUI 及 `vault_references` / `from_prompt_binding` 接参执行。
- **互动式短剧原生并入 `edit-from-source`（严格隔离通用剪辑核心与可选小红书分发档）**：
  - 新增 `plugins/minimax-design/skills/edit-from-source/scripts/interactive_drama.py`、`references/interactive-drama.md` 与统一 MCP 工具 **`interactive_drama_edit`**（`analyze_cuts`、`export_cues`、`encode_media`、`optimize_package`、`audit_package`）；
  - 通用核心（默认 `distribution="general"`）：无烧录字幕高画质母带、真实 PTS 硬切点与交互门禁对 `(gate_at, jump_to)` 分析、定帧声尾 `TAIL_SEC` 音频冲突审计、门禁帧原画截图、切点防跨镜 HTML `LINES` 对白 JSON 导出及全部 `jump_to` 帧闭 GOP IDR 关键帧锁定；
  - 可选小红书分发档（`distribution="xiaohongshu_minitool"`，仅面向小红书小工具分发时启用）：`< 10 MB` 严控压缩（支持 HEVC `hvc1` Main 8-bit 闭 GOP 与 H.264 High，含自动 CRF 搜索与实时 VMAF/SSIM/PSNR 验收）、按 CSS 字重精确字体子集化、图片 WebP 优化、文本安全去注释、`ZIP_STORED`/`DEFLATE-9` 封装及离线零网络 + Chrome 61 CSS 合规体检。
- **修复 `h3_edit_concat.py` 多段重叠拼接音频偶发缺帧**：在 `concat=v=0:a=1` 后加入 `asetnsamples=n=1024:p=0` 规整多段 `acrossfade` 产生的不规则音频分帧，彻底消除 FFmpeg 7 多线程滤镜图下 3 段及以上拼接丢失尾段 1200 采样的竞争缺陷。

## 原生 Studio Vault 知识图谱/开放剪辑音效库/类 Git 成片账本、彻底剥离外部客户端与视觉无损本地导出（0.4.0）

- **彻底脱离外部 MiniMax Design 桌面客户端 & 精简剥离 3 块非核心功能**：
  - 彻底删除 `127.0.0.1:18810`、`design_bridge.py`、`doubao_design_server.py` 及 11 个旧 Design 代理工具；剥离并删除按设备/日期扫描导入（7 工具）、绑定原片逐帧粗剪（2 工具）与 Pocket 4 D-Log 自动识别/LUT 还原（`probe_edit_color` 及全链路 LUT 代码），`minimax-design-compute` 净减 **21 个冗余工具** 与 **11 个旧文件**。
  - 提供纯静态离线迁移工具 `studio_project(action="import_design_folder", folder_path=...)` 读取历史 Design 本地 `store/` 目录，零外部客户端依赖。
- **全新原生 STDIO 服务 `studio_server.py` 原地取代 `minimax-design` / `design-app`（共享 SQLite WAL）**：
  - **宇宙/剧本/实体/多对关系图谱与跨剧本复用（`asset_vault.py`）**：三层复用空间 + 正交 4 维分类（`asset_tier` × `kind` × `category` × `reuse_scope`）+ 不可变版本链与血缘 DAG + `origin` 母资产保护 + 跨平台零拷贝参考/CoW 快照 + `studio_relation`（双视角态度、信息差、群组 `between` 矩阵、1–2 跳 `network` 与 `timeline`）+ FTS5 Trigram 毫秒跨剧检索。
  - **开放可扩展的剪辑用 SFX / BGM / 环境底噪 / 声纹库（`studio_audio.py`）**：与 `audio-separation` 分离分轨彻底隔离；支持任意自定义 SFX 分类与 `trigger_actions`、自动解析旁侧 `音效来源.txt`（作者/URL/协议）、BGM 同曲多版本聚合自动优选完整无损版并预警试听、高潮标点 `add_cue`、跨剧防撞歌 `check_reuse` 与 `process_audio_bgm(new_bgm_asset_id=...)` 直取。
  - **无缝衔接 `edit-project.json` 的类 Git 轻量剪辑账本与可重复挂起清理（`studio_deliverables.py`）**：100% 兼容 `edit-project.json` 与 `align_edit_timeline`，支持无损导入历史 `edit-project-A..O.json` 形成连续 Commit 链并收口至 `.edit-ledger/ledger.json`；支持单/多成片绑定、**无限次可重复挂起（`defer`）且当前窗口不再打扰**、跨窗口/跨 Agent 主动感知与 4 重防误删安全清理。
- **彻底根治本地剪辑视频导出暗中降质（默认 `quality_mode="high"`）**：
  - 校准器升级至 `SCHEMA = 4` 并内置 FFmpeg `ssim` / `psnr` 画质门禁（淘汰低质硬件路线）；默认 `high` 视觉无损档移除窄 VBV 扼喉并开放 `master`（10-bit 保留）/ `balanced`，修复单声道 AAC 高码率截断（单声道 192k / 立体声 320k）；透明 2× 超采样字幕叠加（`unpremultiply` + `overlay=format=yuv420:alpha=straight`）保持字幕外像素 `SSIM = 1.0 / PSNR = ∞`，全链路 `setparams` 写入完整 BT.709 / 源色彩标签并输出 `quality_report`。

## ComfyUI 深度能力、模块化可组合模型卡、音频分轨持久化缓存、视频画质与零 CLT 开箱安装（0.3.0）

- **ComfyUI 完整原生能力深度释放（缓存复用、实时预览、全节点参数与高速下载）**：
  - **稳定语义节点 ID 与跨轮 DAG 缓存保留**：`native_graph` 改用稳定语义 ID（`unet` / `clip` / `video_vae` / `audio_vae` / `lora_<hash>` / `ref_img_<i>` / `sampler` 等），热机复用默认保留 ComfyUI 节点执行缓存（不再误清未变动的参考图与文本编码，仅跨底模切换时按需 `/free unload_models=true`）；同时本地自动落盘每轮完整 ComfyUI API 图 `workflow-round-N.json`，方便随时复现或拖入本地 ComfyUI。
  - **采样实时预览、RFC 6455 完整 WebSocket 与系统遥测**：支持 `comfy_options.preview_method`（`latent2rgb` / `taesd` / `auto` / `none`），完整支持分片帧与 `ping/pong` 心跳、二进制预览帧实时落盘至 `preview-latest.jpg`（保留最近 8 帧快照），并持续向 `video_status` 汇报当前执行节点（`executing_node`）、缓存命中数与 `/system_stats` 显存/内存占用。
  - **显存与加速参数全开放 + 逐段独立全参数覆盖**：`comfy_options` 开放 `vram_mode`、`reserve_vram_gib`、`async_offload`、`cache_lru`、`fast`、`attention`、`weight_dtype`、`clip_device`、`vae_decode_tiled` 等启动与节点参数；支持最多 12 个 `takes`、`sweep` 参数网格扫描（2–16 组独立变体一次跑完）、13 种采样器与 8 种调度器、以及单段独立的 `audio_mode` / `loras` / `steps` / `sampler` / `scheduler` / `resolution` / `denoise` / `continue_from`（A/B 分支续拍）/ `guide_video`（外接视频续拍）/ `priority="front"`。
  - **12 路并发流式下载与流水线哈希**：远端权重拉取优先使用 `aria2c`，回退 12 路并行 Range 分片下载并边下边按顺序后台计算 SHA-256（跨主机跳转自动剥离 `HF_TOKEN` 防泄露，Token 仅走子进程环境变量绝不落盘）；`register_lora` 支持自动推断本地 LoRA 兼容变体及直接 HTTPS 链接注册。
- **模块化可自由组装的模型卡体系（支持 MAGI-2、自定义 ComfyUI 分叉与 GGUF 权重）**：
  - 新增 `register_component` / `list_components` / `unregister_component` / `compose_card` 与 `unregister_card` / `unregister_lora`：将模型卡拆分为可自由复用的 **权重（`weight`，支持 `.safetensors`/`.gguf`/`.pt`/`.ckpt`/`.bin`）**、**自定义节点包（`custom_node`，40 位 SHA 锁定白名单）**、**工作流图（`workflow`）** 与 **引擎（`engine`，支持自定义 ComfyUI fork `comfy_repository` 与启动参数）** 四类组件，一键拼装并运行第三方视频模型。
- **Colab 交互极致提效与稳定性全链路修复**：
  - **一步改参热换镜与实时队列控制**：新增 **`patch_video`**（一步克隆并局部改提示词/LoRA/分段参数或 480p→1080p 升格，原 VM 存活时自动热换镜复用）与 **`control_video_queue`**（运行中实时跳过当前段 `skip_segment`、删未跑段 `delete_segments` 或追加新段 `append_segments`）；支持跨卡/跨变体热换镜（`h3-r2v ↔ h3-r2v-1080` 零卸载复用）、`resume_video(allow_modified_plan=true)` 从 `review_pending` 改计划原地抢救、`review_timeout_seconds`（默认 1800s）失败兜底自动释放防过夜烧 CU、`attach_session` 挂接已有 Colab 会话及 `fallback_accounts` + `check_cu_before_start` 多账号容灾。
  - **彻底修复 3 项高频线上故障**：① 修复 Windows 下 `colab_accounts(action="verify")` 因 `uvw` 与嵌套 `CREATE_NO_WINDOW` 丢失管道输出导致 `whoami` 误报失败（实测直通）；② `cancel_video` 默认自动停掉绑定该作业的 Relax `stage_watch` 监听（`stop_watches=true`），不再因旧取消事件打断会话；③ `finish()` 增加本地资源池释放重试，`_auto_reconcile_stale_claims` 对已释放/终态租约立即零延迟校平，杜绝 VM 已释放但本地仍报 2/2 满槽阻塞新任务。
- **音频分离持久化分轨缓存（零重复推理）与视频导出画质修复**：
  - **快/高质量双档分轨持久化缓存**：`process_audio_bgm` 新增 `use_stem_cache=true`（默认开启，LRU 上限防膨）与 `reuse_stems_dir`；无论快速（UVR-MDX-NET）还是高质量三轨（Bandit-v2 + BS-RoFormer），同一源文件跑过全片或覆盖区间分轨后，后续任何子区间去音乐（如只去 `10s–25s`）、改增益或换 BGM 任务均直接按精确采样切片复用缓存分轨，**0 次重复 ML 推理、亚秒级完成**。
  - **彻底修复视频导出暗中降质**：升级硬件校准架构至 `SCHEMA = 3`，移除 AMD `h264_amf` 导致严重马赛克的 `-rc qvbr` 改用高质量 CQP（`qp_i 14/15, qp_p 15/16`），提升 `libx264`（CRF 14/16）、Apple `h264_videotoolbox`（`q:v 82/85`）、NVENC/QSV/VAAPI 画质档位与码率裕度，并统一 H3 裁剪/拼接导出为 256 kbps AAC 与显式 `yuv420p` + `bt709` 色彩标签。
- **macOS 零 Xcode CLT / 无头环境与 Windows 真正开箱即用安装器**：
  - `install.sh` 强制 `--python-preference only-managed` 并新增 `uv` GitHub Release 二进制压缩包回退；`install_hosts.py` 新增 `_git_usable()` 守卫，在未装 Xcode Command Line Tools 的 macOS 上永不触碰 `/usr/bin/git` 或 `/usr/bin/python3` 存根弹窗；macOS `.mcp.json` 自动写入绝对 `uv` 路径与 `--python-preference only-managed`；`--all-hosts` 遇到未装 `codex` CLI 时优雅跳过并正常安装 Antigravity / MiniMax Code；新增 Windows 一键引导脚本 **`install.ps1`**。

## Colab 采样中途热中断、热换镜、热机复用与独立多镜头控制（0.2.1）

- **Colab 采样中途热中断、热换镜与热机复用（不再因改镜头丢掉已抢到的显卡）**：
  - **`cancel_video(job_id, keep_runtime=true, idle_timeout_seconds=1800)`**：仅向远端 ComfyUI 发送 `/interrupt` 与清空队列，中断当前采样并进入 `warm_idle` 待命状态，**保留已分配的 Colab VM、ComfyUI 进程与已加载进显存的底模权重**；超过空闲上限（默认 30 分钟，可设 60–7200 秒）或随时调用 `cancel_video(job_id)` 自动销毁 VM 防止漏计费。
  - **`resume_video` 支持采样中途一步热换镜与多轮复用**：在 `sampling` / `generating` / `uploading` / `preparing_runtime` / `warm_idle` / `awaiting_generation` 均可直接提交新冻结计划（同账号、同模型卡、同底模权重下可任意更换提示词、分段列表、接续方式、参考图/视频/音频与 LoRA），自动触发远端热中断、增量同步变动素材、清理旧参考图并把上一轮已下载成品归档至 `round-N/` 与 `round-outputs-history.json`，在同一台热机上无缝开跑新一轮；`plan_video` 与 `resume_video` 同时新增 `keep_runtime=true` 跑完保机选项与超时自动补足。
  - **远端 `runtime_remote.py` 热复用与防重入修复**：新增 `comfy-server.json`（校验 PID、`/proc/<pid>/stat` 启动时间戳与 `/object_info`）与 `control.json` 轮询中断；修复同一 VM 跑第二轮时 `output.mkdir()` / `user.mkdir()` 报 `FileExistsError` 的缺陷，复用热 ComfyUI 前自动清理旧交付文件、调用 `/free`（仅清节点缓存、`unload_models=false` 保留显存底模）并同步刷新 `COMFY_GUARD` 截止线。
- **独立多镜头批处理、逐镜头接续覆盖与逐镜头独立参考图（最多 16 段）**：
  - `plan_video` 的 `segments` 上限从 8 段提升至 **16 段**；支持顶层 `continuation="independent"` 一次在同台 VM 上生成多个互不关联的独立镜头，也支持在**单个 segment 内**独立覆盖 `"continuation"`（`"independent"` / `"previous_tail"`，实现同一批内“先连拍、再硬切独立镜头”混排）。
  - 单个 segment 支持独立传入 `references` / `design_references`，相同文件按 `(sha256, 扩展名)` 自动去重上传，未填则继承顶层 `references`。

## 音频分离双档架构通用化、全平台支持与严格即刻释放（0.2.0）

- **音频分离双档架构全面通用化、全平台支持与严格即刻释放（MCP 一等公民接入）**：
  - **正式接入 MCP 工具层**：`process_audio_bgm` 新增 `quality`（`"fast"` 默认 / `"high"` 影视三轨精分）、`compute_target`（`"local"` / `"kaggle"`）、`authorized`、`kaggle_slug`、`model_preset`、`speech_duck_db` 与 `automation_json`；`audio_separation_status` 同步返回 `quality_tiers.fast` 与 `quality_tiers.high` 跨平台就绪状态（均走短生命周期隔离子进程探查，MCP 主进程绝不常驻加载 `torch`）。
  - **全平台原生硬件适配（Windows / macOS / Linux）**：统一自动识别 NVIDIA CUDA、AMD ROCm、macOS Apple Silicon MPS 与 CPU 回退，本地音视频解码/重采样/编码完全基于 PyAV + `soundfile` + `scipy`（零系统 `ffmpeg` 强依赖、零硬编码平台路径、无 UTF-8 BOM）。
  - **严格遵循及时释放规则**：`quality="high"` 的 Stage 1（`Bandit-v2 DnR v3`）与 Stage 2（`BS-RoFormer SDR 12.98`）**分别运行在独立的短生命周期子进程中**，Stage 1 完全退出归还 100% 显存/内存后再启动 Stage 2（8 GB 显存笔记本 GPU 也能零 OOM 稳定跑完）；退出前在 `finally:` 内主动调用 GPU 缓存清理（`cuda.empty_cache` / `cuda.ipc_collect` / `mps.empty_cache`）与全平台 OS 内存回收（Windows `SetProcessWorkingSetSize(-1, -1)` / Linux `libc.so.6 malloc_trim(0)` / macOS `gc.collect()`）；Kaggle 云端 Notebook 也在 `try...finally:` 中无条件清除权重目录并释放 GPU 会话。
  - **任意时长通用化与通用声场自动化引擎**：云端 `prepare` 遇到 `> 40s` 长音频自动按重叠窗分块生成多份 `< 1 MB` 私有 Notebook 并配套 `stitch-chunks` 余弦交叉淡化无缝拼接；`mix-stems` 支持通用 `--automation-json` 指令表（玻璃/室内/户外声学滤波、轨迹声像、垂直起伏 EQ、分段增益与 NaN-safe 对白侧链闪避）。

## 音频分离双档选择：本地高质量模式与快速模式（0.1.99）

- **音频分离双档选择（快速模式 vs 高质量模式，本地 GPU / Kaggle 免费 GPU 均支持）**：
  - 在 `audio-separation` 技能与 `scripts/cloud_cinematic_sep.py` 中新增 **`probe-local` 与 `run-local` 本地高质量模式**，与原有轻量 **快速模式**（`UVR-MDX-NET-Voc_FT.onnx`，64 MB 秒出）形成双档可选；高质量模式（`Bandit-v2 Multilingual DnR v3` 原生影视三轨 + `BS-RoFormer SDR 12.98` 二次精洗）既支持在本机 CUDA GPU/CPU 运行（缺依赖或权重时先提示体积并经用户授权后再下载，推理完立即释放显存与内存），也支持通过 `prepare` 走 Kaggle 免费 GPU 零本地占位运行。

## 云端顶配影视三轨音频分离流程（0.1.98）

- **新增云端顶配影视三轨音频分离流程（Kaggle 免费 GPU · `Bandit-v2 DnR v3` + `BS-RoFormer SDR 12.98`）**：
  - 在 `audio-separation` 技能中新增 `scripts/cloud_cinematic_sep.py`：提供 `prepare`（基于 PyAV 无系统 FFmpeg 依赖提取 48 kHz 音轨并以透明 `128 kbps` Opus 内嵌进私有 Kaggle GPU Notebook，自动校验 `< 1,000,000` 字节源码上限且写入无 UTF-8 BOM 的 `kernel-metadata.json`）与 `mix-stems`（独立增益控制对白、原生音效与连续新配乐，内置 NaN-safe 自动对白触发侧链闪避 `--duck-db` 及零重编码无损视频回填）。
  - 云端 GPU 串联 **Bandit-v2 Multilingual (DnR v3, 48 kHz)**（影视原生拆出 `speech` 对白 + `sfx` 过山车/烟花/环境音效 + `music` 纯配乐，彻底替代频谱中值掩码）与 **BS-RoFormer (`model_bs_roformer_ep_317_sdr_12.9755.ckpt`)** 二次人声精洗，跑完自动清理模型权重目录仅输出无损 24-bit 48 kHz 分轨，不消耗 Colab CU 且不占本机数 GB 硬盘。

## 修复分配阶段取消后占位滞留 `releasing` 与 `reconcile_video_claim` 误报（0.1.97）

- **修复分配阶段取消（`queue_cancelled`）后占位长期滞留 `releasing` 与 `reconcile_video_claim` 误报问题**：
  - 取消处于 `allocating` 阶段的 Colab 作业时，`monitor` 现在会连同子进程树一起终止 `worker` 与底层 `colab new` 进程（同时补齐 Windows WMI 脱离句柄 `_DetachedProcess` 的 `.kill()` / `.wait()` 方法），在确认本地不再发送新分配请求后，将未知分配的结算等待窗从最长 **405 秒（6 分 45 秒）**自动收紧至 **20 秒**（`COLAB_CANCEL_ALLOCATION_SETTLE`），彻底消除取消后干等 4–6 分钟才释放槽位的问题。
  - `finish()` 在 `releasing` 结算等待期间改为按 15 秒心跳循环持续刷新 `monitor-heartbeat` 并写入 `release_settle_until`（完成后自动清除），防止活跃释放被误判为监控失活。
  - 完善 `allocation_has_settled`、`audit_video_claims`、`reconcile_video_claim` 与 `_auto_reconcile_stale_claims`：已释放或明确 `not_issued`/`rejected` 的租约不再被误判为未结算；审计结果明确区分正在释放的 `releasing_in_progress`、剩余结算秒数 `allocation_settle_remaining_seconds` 与真正可回收状态 `reconcilable`；`reconcile_video_claim` 拆分会话核验与结算倒计时提示（未到期时直接回报剩余秒数，不再误报「没有可核验的会话或分配时限」），并支持回收监控已退出的 `releasing` / `queue_cancelled` 僵尸占位并正确记为 `cancelled`。

## Colab 智能平滑耗时预测引擎（0.1.96）

- **Colab 智能平滑耗时预测引擎（读取进度自动返回 `eta`，既准又稳不乱跳）**：新增 `colab_eta.py` 并直接接入 `video_status`，所有运行中的作业在查询进度时自动计算并返回**当前段剩余时间**（`segment_remaining_text` / `segment_remaining_seconds` / `segment_eta_at` / `segment_range_seconds`）、**整批剩余时间**（`job_remaining_text` / `job_eta_at`）、实测步速、置信度与来源，无需手动推算。
- **消除 30 秒心跳采样抖动 + 四阶段分层贝叶斯模型**：远端 `runtime_remote.py` 通过 ComfyUI WebSocket 精确记录每一步完成的亚秒级时间戳（`step_elapsed_seconds` / `step_times`）并在步进时即时上报，彻底消除旧版 30 秒心跳量化导致的步速假性震荡；按「段初始化（模型加载+Qwen3-VL 编码）→ 线性步进采样 → VAE 解码/封装 → 下载及后续段（含 22 帧 AV 重叠帧数缩放）」四阶段建模，并按「同任务已完成段 > 同规格本地历史 > 同卡缩放历史 > 实测显卡基线」自动融合先验与实时 Huber 限幅步速，47 分钟实跑回放第 5 步后误差收敛至 **< 5%**、中后期 **< 2.5%**。
- **四重防抖控幅机制 + 超时自动预警**：通过 `eta-state.json` 持久锁定预测完成时刻，内置 **20 秒冻结窗**（高频轮询绝不每秒乱跳）、**3%/15 秒死区**（忽略微小噪声）、**单次最大 ±12% 阻尼速率限幅**（单步卡顿绝不引发大幅跳变）与**分档取整**（30 分钟以上按分钟、5–30 分钟按 30 秒、1–5 分钟按 15 秒、1 分钟内按 5 秒）；同时自动比对实时超时截止线，若预测会超时立即标出 `will_exceed_timeout: true` 与建议延长的 `suggested_extend_seconds`，方便直接配合 `update_video_timeout` 动态加时。

## H3 原生 22 帧音画重叠接续、全画幅自动接续与无爆音重叠拼接（0.1.95）

- **全面替换 H3 多段接续为原生 22 帧音画重叠锚定（Native AV Overlap）**：彻底移除旧版「56 帧无声 `ref_videos` + 单张尾帧 PNG」接续方案，改用 ComfyUI 官方 `MiniMaxH3AddGuide(frame_idx=0)` 直接将前段末尾 **22 帧（0.92 秒，严格对齐 H3 `17k+5` 时间网格）无损 `crf=0` 视频 + 消除 AAC 延迟的无损 PCM WAV 同步原声**锁锚在下一段目标时间轴起点，完整保留动作速度、运镜惯性与声场/尾音连贯度；不再占用用户 `video_1..3` 参考槽位，也不再污染提示词，同时节省 56 帧全局参考注意力开销。
- **全画幅、全段数自动启用接续（与 Agent 无关）**：在 `h3-r2v` / `h3-r2v-1080` 上提交任意多段 `segments`（2–8 段，横屏 16:9、竖屏 9:16、1:1、4:3、3:4、21:9 均适用），底层默认自动启用原生音画重叠接续（不再局限于横屏双 15 秒），仅在显式传 `continuation="independent"` 时走硬切独立镜头；同时开放 `h3-t2v` / `h3-i2v` 显式使用同一套音画重叠接续。
- **精确净时长预算与无爆音重叠拼接（彻底消除 15s 处重复帧顿挫）**：计划层自动为后段预留 `+22` 帧重叠预算（例如双 15 秒生成 `362 + 396` 帧、四 15 秒生成 `362 + 396×3` 帧）；`concat_segments` 自动裁掉后段前 22 帧锚定重叠区，精确交付 `720` 帧（30.0s）/ `1440` 帧（60.0s）且零重复帧，并在时间对齐的锚定尾声上默认执行 **25 ms** 采样级音频微淡化（对白、呼吸与环境音均平滑衔接零爆音，显式 `crossfade_ms=0` 可关闭；自定义重排 `order` 时自动保护不误裁）。

## H3 模型卡多模态参考与官方清晰度预设、A100 显存自动适配、历史决策、僵尸占位自愈与动态超时控制（0.1.94）

- **H3 官方清晰度档位预设（不再手填非标准像素）**：`list_cards` 与 `plan_video` 完整内置 MiniMax H3 官方 32px 对齐清晰度表，支持直接传 `resolution`（`480p` / `768p` / `1080p`）与 `aspect_ratio`（`16:9` / `9:16` / `1:1` / `4:3` / `3:4` / `21:9`）：`768p` 原生锚点（`1344×768`、`768×1344`、`1024×1024`、`1024×768`、`768×1024`、`1536×672`）、`480p` 试拍档（`864×480`、`480×864` 等）及 `h3-r2v-1080` 横/竖屏直出（`1920×1080` / `1080×1920`，32px 画布采样后无损裁 4px）；手填非标准像素（如 `1280×736`）时自动提示最接近的官方档位，且将 `h3-t2v`/`h3-i2v`/`h3-r2v` 的 `max_pixels` 提升至 `1081344` 以完整容纳 768p `1:1`（`1024×1024`）与 `21:9`（`1536×672`）。
- **统一 `h3-r2v` 与 `h3-r2v-1080` 多模态参考及 LoRA 共享**：修复 `h3-r2v` 拒绝 `audio_1..3` 音频参考的限制，两张参考生视频卡统一支持官方 Ref2VA 多模态输入（`image_1..9` + `video_1..3` + `audio_1..3`，总数 ≤ 12，接续模式自动保留尾帧视频槽位并将尾帧顺延至 `<Video N+1>`）；同时登记在 `h3-r2v` 且匹配相同底模 `unet_sha256` 的 LoRA 自动共享至 `h3-r2v-1080`。
- **A100-80G 规划 + A100-40G 原地自动降级适配与历史运行辅助决策**：所有原生 H3 卡将 `A100` 纳入 `full-bf16` 规划（默认仍优先保证 80 GiB 的 `H100`/`G4`）；若 Colab 实际分到 `A100-40GB`，预检识别真实可用显存后在**同一台已分配 VM 上原地切换**到最高兼容变体（如 `pruned-bf16` / `full-int8`）并记录 `variant_adapted_to_hardware` 事件，不再报错或浪费重排。`colab_overview` 新增 `history` 汇总、`plan_video` 返回 `history_hints`（含各卡型成功率、A100 40G/80G 分布、历史步速及每段耗时估算），估算超过 `timeout_seconds` 时提前预警。
- **解除 3 小时本地超时硬上限 & 运行中随时动态调超时**：`plan_video` 与远端 runner 超时上限统一提升至 **86400 秒（24 小时）**，默认按清晰度与段数自动估算（768p/1080p `1800 + 3600×段数`，480p `1800 + 1800×段数`）；新增 MCP 工具 **`update_video_timeout`**，可在作业运行期间随时通过 `extend_seconds` 或 `timeout_seconds` 动态延长/调整时限，不破坏冻结的 `plan_sha256`，并通过轮询实时写入远端 `deadline-override.json` 同步刷新 `LiveDeadline` 与 `COMFY_GUARD`。
- **本地僵尸占位自动审计与满额自愈**：修复长期滞留的 `review_pending`/`cleanup_pending`/孤儿任务死占本地算力槽位的缺陷；`audit_video_claims` 显式标出 `stale_claim` 与 `reconcilable`，`reconcile_video_claim` 支持校平此类任务，`start_video` 本地满额时先向原账号实时查证云端实例确实不存在后自动释放过期僵尸占位（绝不触碰活跃会话）。
- **冷启动下载、环境安装与长轮询全面提速加固**：大模型权重（≥ 512 MiB）冷启动自动启用 4 路并发 HTTP Range 下载（完整 SHA-256 校验，不支持 Range 时自动回退单流断点续传）；Colab 环境安装优先尝试 `uv pip install`（失败回退 `pip`）；静默一次性 CLI 调用的冗余 PyPI 更新检查；后台日志轮询连续失败容忍由 8 次提升至 **16 次**并采用可取消的指数退避（5→10→20→30 秒）与 18 秒空读节奏，显著降低长渲染期间因 Colab 隧道抖动引发的误中断。

## 智能按需唤醒/释放、BGM 响度自动对齐、防膨胀转码与异构智能拼接、Colab H3/LoRA 诊断与无头 macOS 零依赖安装（0.1.93）

- **运行时智能按需唤醒与空闲自动释放（零常驻占用）**：新增 `runtime_lifecycle.py`，MCP 启动与 `tools/list` 保持全工具立即可见但延迟导入全部 19 个功能模块（启动零多余模块导入、零常驻线程池）；空闲超时后自动回收并发池、关闭空闲 Design HTTP/Doubao 连接（不关闭 `MiniMax Design.exe`）、限量裁剪 `source-cache` 并触发跨平台物理内存回收；UVR 音频模型、Whisper 对白识别模型与白模 OpenGL GPU 渲染上下文均在用完后于 `finally` 即时销毁释放。
- **BGM 默认响度绝不盖过人声 & 跨段自动对齐**：`process_audio_bgm`（`replace_bgm` / `mix_bgm`）未显式传 `bgm_gain_db` 时默认启用 `auto_align_bgm=true`，流式测量有效人声响度并强制 BGM 低于人声至少 `bgm_headroom_db`（默认 `10 dB`），同时自动记忆并跨段对齐同组/同目录后续片段的 BGM 响度基线（亦支持 `reference_bgm_path` / `reference_bgm_db` 或显式 `bgm_gain_db` 覆盖）。
- **防视频体积膨胀（3 MB → 12 MB）、修复 `color=0` 崩溃与异构 SPS/PPS 智能最小重编码拼接**：全平台编码路线（`libx264` / `h264_amf` / `h264_nvenc` / `h264_qsv` / `h264_videotoolbox` / `h264_vaapi`）新增源码率感知高质量 VBV 限幅，保持高画质同时杜绝已压缩素材重编码 4 倍暴涨；统一清洗非法 `color=0`/`2`/`3` 色彩标记避免 `x264` 报错；新增 `concat_edit_videos`（CLI：`fast_media.py concat`），参数一致走零重编码流复制，异构规格（如 `Main@4.2 color=0` + `High@4.0 bt709`）仅按锚点规格单次重编码不匹配片段、匹配片段零重编码并逐帧验证接缝。
- **真实帧率与 59 fps / VFR 录屏精确抽帧**：`probe_edit_media` / `fast_media.py metadata` 与 `overview` 直接返回实测 `fps`、`nb_frames`、`is_vfr`、`profile`、`level` 与 `bit_rate`；`fast_media.py frames` 新增 `--time` 与 `--window START END [--step]` 基于真实 PTS 索引取帧，彻底杜绝把 59 fps 录屏误按 25 fps 算错帧号。
- **Design 闭项 `PROJECT_NOT_OPEN` 自动恢复与本地素材一键入画布**：`design_bridge.py` 与 `doubao_design_server.py` 遇到 `PROJECT_NOT_OPEN` 自动重拉项目并重新打开目标项目重试；`ensure_design` 支持按 `project_id`/`project_name` 直接打开目标项目；新增 `deliver_asset_to_design` 支持自动打开未开项目、按文件魔数修正误命名图片后缀（如 JPEG 存为 `.png`）并直接导入指定画布。
- **Colab H3 采样/参考图控制与 LoRA 诊断**：`plan_video` 新增 `sampler`、`scheduler`（参考生视频默认 `beta`）、`ref_image_size`（支持 `max` 保留高分辨率参考细节）及 `shift_video`/`shift_audio`（注入 `MiniMaxH3SigmaShift`）；自动拦截并提示 `@图片N` 误写、无对白声场缺失导致的乱说话风险及 Markdown 表头噪声；`register_lora` 检查本地 `.safetensors` 是否补丁 `audio_patch_proj`/`audio_out` 音频头及 `adaln` 层；远端 `runtime_remote.py` 在渲染后自动扫描 `comfy.log` 报告未加载的 LoRA 权重键。
- **无头 macOS 零 Xcode Command Line Tools 一键安装**：移除 `.mcp.json` / `mcp_config.json` 中的 `--no-python-downloads`，新增跨平台 `install.sh`（自动安装静态 `uv` 并通过 `uv run --no-project --python 3.12` 自动拉取独立 Python，彻底绕开无 GUI 环境下 Apple `/usr/bin/python3` 占位存根与 Xcode CLT 弹窗限制）；同时修复 Windows WMI 后台守护进程继承当前环境变量的问题。

## 本地模型统一规范目录与零重复下载复用（0.1.92）

- 统一本地模型存放规范至共享目录 **`~/.minimax-design/models/`**（可用 `MINIMAX_DESIGN_MODELS_DIR` 覆盖；UVR 音频分离模型规范路径为 `~/.minimax-design/models/audio-separation/UVR-MDX-NET-Voc_FT.onnx`），并维护共享模型登记表 `~/.minimax-design/models/models.json`。
- 修复本机已有已校验模型时仍误提示重新下载的问题：`audio_separation_status`、`prepare_audio_separation_model` 与 `process_audio_bgm` 按「规范目录 → 共享根目录 → 旧版目录 `~/.minimax-design/audio-separation/models/` → `models.json` 登记路径 → 工作目录及常见模型目录浅层扫描」自动发现并做精确字节数与 SHA-256 校验，命中即直接复用并记入登记表；另支持 `prepare_audio_separation_model(source_path=...)` 零联网纳管已有本地模型（同盘默认零额外空间硬链接，跨盘自动回退复制，或 `adopt_mode="register"` 仅登记路径）。

## 本地高速白模预演、中间产物自动清理与跨 Agent 剧本/提示词版本管理（0.1.91）

- **`camera-movement` 内置跨平台高速白模引擎**：新增 `scripts/blockout_primitives.py` 与 `scripts/blockout_engine.py`（支持 Windows / macOS Apple M 系列 / Linux 的 OpenGL 3.3 Core）。静态场景一次上传 GPU、动态角色/粒子走 GPU 实例化、多点烛火/辉光与 Y 轴翻转迁入 GPU 着色器（与原 CPU 渲染等价 `PSNR > 50 dB`），HUD、字幕与小地图底图缓存复用，配合异步多线程编码器，30 秒 720 帧带辉光白模渲染耗时从约 180 秒降至 **~7 秒**。
- **按镜头增量缓存、一步联络表与自动清理中间产物**：检查帧一步内存直出单张 `≤ 1800px` JPEG 联络表并输出 3D→2D 构图及 GPU 深度遮挡诊断（免写零散 PNG 与手写拼图脚本，也不触发宿主缩图重编码）；正式出片边渲边取验证联络表（零渲染后解码），局部改镜头仅重渲变更镜并以 FFmpeg `-f concat -c copy` 毫秒级无损拼接（单镜修改约 **1.8 秒**）。出片及核对后自动清理 `.blockout_cache/`、`检查帧/`、草稿/核对联络表与临时渲染文件，保留成片 `*.mp4`、脚本 `*.py`、`.assets.json` 与 `.doc-revisions/`。另提供多线程 `pack-images` 命令行，一次打包多张参考图。
- **跨 Agent 素材绑定、版本维护记录、快速 Diff 与场次/分段顺序绑定**：新增统一 MCP 工具 `prompt_asset_bindings`（`bind` / `snapshot` / `mark` / `history` / `diff` / `sequence` / `get` / `list` / `pack`，其中全部只读动作走并发本地读通道）：
  - 在每份剧本或分镜提示词旁维护 `<名称>.assets.json` 与 `.doc-revisions/` 不可变快照，精确记录 `@图片N`/`@视频N`/`@音频N` 顺序、本地路径、SHA-256、图像尺寸及 Design 项目/版本 ID，支持实时缺图与漂移检测；
  - 支持 `active` / `draft` / `superseded` / `discarded` 生命周期打标（`list` 默认过滤已丢弃/被取代旧版，`get` 主动告警并指向替代新版，杜绝跨 Agent 误选旧稿）；
  - 支持剧本与提示词的版本留痕（`snapshot` / `history`）与一键差异对比（`diff` 支持同文件任意 `v1..vN`/`live` 或跨文件 `compare_path`，直接列出变更镜头/章节与素材槽位差异）；
  - 支持用 `sequence` 在 `prompt-sequence.json` 中绑定同集多场及每场拆出的多段 15s/30s 提示词前后顺序、母稿与累计时间偏移，自动回写各段的 `prev_path`/`next_path` 并在存在废弃/缺文件段落时告警；同时 `design_asset_members` 在本地项目 `store/` 命中版本文件时直接附带 `local_path`。

## 独立特效声与纯背景音乐默认四轨分离及状态竞态修复（0.1.90）

- `process_audio_bgm(mode="separate")` 默认四轨无损分离（`separate_sfx=true`）：同一次流式推理中同时拆出**人声 `vocals`、独立特效声 `sfx`、纯背景音乐 `bgm` 与完整伴奏 `accompaniment`**，满足 `vocals + sfx + bgm == 原音频` 零能量损耗，便于剪辑保留或精调特效声、只去除纯 BGM；`remove_bgm` / `replace_bgm` 模式也支持同步留存独立特效声轨。
- 修复后台任务状态查询在工作进程刚落盘解锁瞬间的竞态误报问题。

## 本地离线音频分离、去/换背景音乐与无损回填（0.1.89）

- 新增 **`audio-separation`** 技能与 3 个精简 MCP 工具（`audio_separation_status`、`prepare_audio_separation_model`、`process_audio_bgm`），基于 PyAV 与本地 `UVR-MDX-NET-Voc_FT.onnx` 实现离线无损分轨（默认 24-bit WAV）、区间去背景音乐（保留音效、区间外原声逐采样不动，边界 0.1 秒交叉淡化）、一条龙流式混入新 BGM 及视频零重编码无损回填（PyAV 视频流直拷，无需系统 `ffmpeg`）。
- 全平台自动适配 **Windows / macOS（Apple M 系列）/ Linux**（Intel / AMD / Apple Silicon）：默认采用关闭 CPU Arena 的直调 `onnxruntime` 单原生窗流式推理（与整段 `sherpa-onnx` 数值等价 `SNR > 120 dB`，并将峰值内存稳定控制在 **≤ 1.45 GB**，支持 10 分钟以上长音频不 OOM；无 `onnxruntime` 时自动回退 `sherpa-onnx` 单窗非复用模式），去音乐 STFT + 2D 中值掩码采用 512 采样对齐分块与多线程并行，线程数按物理核 / Apple 性能核自动选优，加速后端经实测诚实上报。
- 模型按需下载且严守授权门禁：模型缺失或指纹不符时绝不静默下载，返回精确字节数、SHA-256 与多镜像源请求授权，获批后支持 HTTP `Range` 断点续传、全文件 SHA-256 校验与原子落盘；超长区间自动脱离 MCP 连接在独立后台进程运行，支持 `audio_separation_status(job_id=...)`（已接入 `read_batch`）查进度及安全取消。

## 豆包工作个人插件 ZIP 打包与安装方式升级（0.1.88）

- **个人插件 ZIP 一键打包**：新增纯标准库打包与校验模块 `doubao_plugin_zip.py` 及 `512×512` 规范图标 `integrations/doubao/icon-512.png`，生成符合豆包官方插件协议的个人私有插件包 `minimax-design-doubao-plugin-v<版本>.zip`（含插件卡片元数据、图标与全部内置技能）。
- **安装器零路径直装**：`python install.py --doubao-work` 首次安装不再强制传入 `.user_skills` 路径，自动部署固定路径的本机运行时脚本、生成个人插件 ZIP 并写出 `doubao-work-connectors.json` 回执；另提供 `--doubao-plugin-zip` 单独生成个人插件包，同时兼容旧版 `.user_skills` 同步与多配置核对。

## 本地读取、抽帧与并发交互全面加速（0.1.85）

- 同时列模型卡、LoRA、探针媒体规格或查询多个作业状态时，用一次 `read_batch` 提交独立查询（最多 20 项、**6 路并行**，本机只读通道 `local_reads` 同样支持 6 路并发），按输入顺序返回结果。
- `probe_edit_media` 与 `align_edit_timeline` 优先在 MCP 进程内直读直算，并复用跨会话共享的 `~/.minimax-design/source-cache`（支持 Windows NTFS/ReFS、Linux 本地文件系统及 **macOS / Apple M 系列本地 APFS/HFS**，文件任意修改即自动失效）；只读时间轴排布不再被渲染或烧录字幕锁阻塞。
- 对规范逐行恒定帧率 H.264（`avc1`）与 HEVC（`hvc1`）（含常规 B 帧 MP4），`frames` 默认启用内存 `packet_index()` + 精确整数 PTS 关键帧跳转；无损 PNG 使用 `-compression_level 1` 快压；`overview` 与粗剪联络表 4 线程并发生成；`export_video_screenshots(..., times=...)` 在候选模式下额外生成单张编号 `contact_sheet`。

## 原生 YUV420P 滤镜管线、全平台硬件加速校准与打戏技能（0.1.82 – 0.1.84）

- **全平台硬件加速校准与原生选优（0.1.84）**：完善 NVIDIA（`h264_nvenc`）、Intel（`h264_qsv` 原生 `nv12` / `d3d11va` / `vaapi`）、AMD（`h264_amf` / `vaapi`）、Apple M 系列（`h264_videotoolbox`）与 CPU `libx264` 自动实测选优与失败回退。
- **原生 YUV420P 多段组接与长超时字幕导出（0.1.83）**：新增 `fast_media.py assemble` 单次 `filter_complex` 原生 `yuv420p` 帧级裁剪拼接与两倍超采样 ASS 字幕烧录；`export_edit_subtitles` / `burn_approved_subtitles` 支持 600 秒长渲染超时。
- **完整音源核验与打戏技能集成（0.1.82）**：完善指定配乐完整音源核验流程；完整收录原版 `higgsfield-fight-scene` v2.4 影视打戏技能包（56 个参考文件离线可读）。

## 30 秒横屏接续生成、D-Log 预览加速与原画截图（0.1.71 – 0.1.72）

- **H3 30 秒横屏默认接续生成（0.1.72）**：原生 H3 参考生视频横屏双 15 秒片段默认启用 `continuation="previous_tail"`，并用 `concat_segments` 保留完整 720 帧（24 fps，30 秒）。
- **D-Log 候选预览加速与原画截图（0.1.71）**：新增 `export_video_screenshots` 候选审核与原尺寸无损 PNG 导出；D-Log 候选图支持先缩图后套 LUT 加速预览，并支持 `accurate_preview=true` 精确原尺寸还原。

## 分镜同步、剧集索引、H3 后期、Relax 配套安装与换装体系（0.1.44 – 0.1.58）

- **分镜与字幕及本地媒体兼容（0.1.58）**：新增 `sync_markdown_storyboard` 母稿与分段同步、`export_edit_subtitles` 原音直拷字幕导出；Windows 非 Intel 显卡自动跳过 QSV 测速，缺 `ffprobe` 时回退 PyAV 读取媒体规格。
- **剧集索引与延迟清理（0.1.57）**：新增 `series_index`、`upsert_series_episode` 与 `series_cleanup`（默认隔三个已确认后续正片自动到期清理已获批中间文件）。
- **H3 后期与短剧工具链（0.1.56）**：新增 `trim_segment_to_edit_frames`、`concat_segments`、`authorize_video_watch`、`colab_overview`、`job_report`、LoRA GPU 加载证据绑定与 `episode_cleanup`。
- **Relax Agent 配套安装与 Colab 稳定性（0.1.51 – 0.1.55）**：新增 `setup_relax_dependency` 授权门禁安装、HTTP 429 限流退避与 503 恢复、远端进程限时回收与 LF 换行统一、对白提取/时间轴对齐/字幕一次烧录与本地硬件路线测速缓存。
- **角色整套换装与局部微调（0.1.44）**：规范 `design-character-lookup` 完整身份原图一次换装加三视图局部打码流程，以及 `partial-wardrobe` 按大头像取景范围无损拼回的局部换装流程。
