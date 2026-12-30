---
name: audio-separation
description: 本地离线人声/特效声(SFX)/纯背景音乐无损分轨、区间去背景音乐（保留音效）、区间去人声（保留环境声/音效/BGM，区间外原声不动）、流式混入新 BGM 及视频零重编码无损回填。自动按本机硬件选定全平台最优推理方案并严格控内存，缺失模型时先征求用户授权再断点续传下载与 SHA-256 校验。
---

# 本地音频分离与去/换背景音乐

面向任意本地音视频文件（MP4/MOV/MKV/WAV/FLAC/MP3/M4A 等，无需本机安装系统 `ffmpeg`）执行离线 UVR-MDX-NET 人声/伴奏分离、区间去背景音乐、流式换 BGM 与视频无损回填。全程保留源素材只读不动，内部使用 `float32` 流式分块计算并输出无损 WAV（默认 24-bit `PCM_24`，可选 16-bit 或 32-bit float），将峰值内存稳定控制在约 **1.4–1.5 GB 以内**。

## 核心工作流与 3 个 MCP 工具

整条流程收拢为 3 个高内聚入口，避免反复切换零碎工具：

1. **`audio_separation_status`**（只读，可放进 `read_batch` 并发查询）
   - 不传 `job_id`：一次检查本机 Python 解释器、依赖完整性、UVR 模型状态（`ready` / `missing` / `incomplete` / `checksum_mismatch`）、**真实生效的加速后端**（`cpu` / `coreml` / `dml` / `cuda` 等，绝不谎报 GPU）、推荐默认参数与下一步动作。
   - 传 `job_id`：读取后台长任务的逐块进度（已完成块数、百分比、预计剩余时间、实时/峰值内存）、成品路径与去音乐前后可核对测量值。
2. **`prepare_audio_separation_model`**（授权门禁下载）
   - 默认 `authorized=false` 时**绝不联网下载**，只返回模型文件名（`UVR-MDX-NET-Voc_FT.onnx`）、精确字节数（`66,762,795` 字节，约 63.7 MiB）、官方 SHA-256 指纹、已保存的断点字节数与多镜像来源列表。
   - 向用户说明来源、体积与用途并获得明确同意后，传 `authorized=true` 执行：自动加文件锁、按 `github_release -> hf_mirror -> huggingface` 顺序回退、支持 HTTP `Range` 断点续传、完成后做精确体积与全文件 SHA-256 校验并原子替换（校验失败立即删除损坏临时文件，不留下可用假模型）。
3. **`process_audio_bgm`**（统一音频分离 / 去音乐 / 换 BGM / 视频回填入口）
   - 通过 `mode` 串联全部常见场景，按区间时长**自动决策同步直出还是后台脱离执行**（需要 UVR 分离且区间 > 50 秒自动转后台独立进程，避免撞 120 秒 MCP 超时；也可用 `execution="sync" | "background"` 显式指定）：
     - `mode="separate"`：默认执行**四轨无损分轨**（`separate_sfx=true`）—— 一次流式推理同时拆出**人声（`vocals`）**、**独立特效声/瞬态音效（`sfx`）**、**纯背景音乐（`bgm`）**及**完整伴奏（`accompaniment`）**，满足 `vocals + sfx + bgm == 原音频`，便于剪辑时完整保留或单独精调特效声、只消掉纯 BGM；若只需要传统人声/伴奏两轨，传 `separate_sfx=false`。默认全片，也可传 `start` / `end` 仅处理目标区间。
     - `mode="remove_bgm"`：仅对 `[start, end]` 区间做分离压掉持续音乐、**保留对白与瞬态特效声**（`fast` 与 `high` 双档均默认零未经授权人声增益，边界以 `0.1s` 交叉淡化接回**区间外 100% 逐采样不动的原声**；即便未传 `start`/`end`，默认 `preserve_clean_intervals=true` 也会自动识别无 BGM 或静音子区间并直通 100% 原声，**绝不用整段分离/增强人声轨覆盖原本干净的后半段原声**）；可选同时传 `sfx_output` / `bgm_output` / `vocals_output` 留存分轨，或直接传 `output_video` 流拷贝视频轨无损回填新视频（零画面重编码）。
     - `mode="remove_vocals"`：与 `remove_bgm` 对称——仅对 `[start, end]` 秒区间分离并**剔除杂音人声/语气词/咳嗽/画外音**，完整保留该区间内的环境底噪、动作音效与背景音乐，边界平滑交叉淡化接回**区间外逐采样不动的原声**，并支持传 `output_video` 一步视频流零重编码回填（`source` 同样支持本地路径或 `https://` 附件链接）。
     - `mode="replace_bgm"`：**一条龙流式换 BGM** —— 去除旧背景音乐（可选通过 `clean_audio` 保存无损干净底轨；若 `clean_audio` 已存在则自动跳过 UVR 分离直接复用），按增益、偏移、淡入淡出与循环流式混入 `new_bgm_path`（也可直接传 Studio Vault 中的 **`new_bgm_asset_id`**，自动取用完整无损原文件并在传 `script_id` 时记入跨剧用曲记录），并可选直拷画面流回填 `output_video`。注意：本工具产出的分轨属于单次剪辑临时底轨，**与 `studio_audio` 管理的长期剪辑 SFX/BGM 素材库严格隔离**。
     - `mode="mix_bgm"`：跳过模型分离，直接把现有音轨（或上一步保存的 `clean_audio`）与 `new_bgm_path` 高速流式混音并可选回填视频；适合调整 BGM 音量或换歌时半秒重出。
     - `mode="cancel"`：传 `job_id` 在块边界协作取消正在运行的后台作业，自动清理临时文件，不留下半成品。

## 模型位置规范与授权原则

- **统一共享模型目录**：插件本地模型统一归口在 `~/.minimax-design/models/`（可用环境变量 `MINIMAX_DESIGN_MODELS_DIR` 覆盖），音频分离模型规范路径为 **`~/.minimax-design/models/audio-separation/UVR-MDX-NET-Voc_FT.onnx`**，并维护共享登记表 `~/.minimax-design/models/models.json`。仍兼容 `MINIMAX_DESIGN_AUDIO_MODEL_DIR`、`MINIMAX_DESIGN_UVR_MODEL` 与旧版目录 `~/.minimax-design/audio-separation/models/`。
- **零重复下载复用**：探测模型时按「规范目录 → 共享目录根 → 旧版目录 → `models.json` 登记路径 → 工作目录及常见模型目录浅层查找」顺序自动查找，并做**精确字节数 + SHA-256 强校验**；命中有效本地模型直接返回 `status="ready"`，绝不重复下载。若本机已有文件在自定义位置，直接调用 `prepare_audio_separation_model(source_path="<已有模型绝对路径>")` 校验并默认以零额外空间硬链接纳管至规范目录（跨盘自动回退复制，或传 `adopt_mode="register"` 仅登记路径），无需联网授权。
- 调用 `process_audio_bgm` 进入需要 UVR 模型的模式时，仅当本机确实缺少有效模型（缺失、截断或指纹不符）时才返回 `status="model_required"` 与完整 `download_request`，绝不静默下载；向用户确认无本地现成模型并获授权后，再调用 `prepare_audio_separation_model(authorized=true)` 断点续传下载至规范目录。

## 关键参数与默认推荐值

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `engine` | `"auto"` | 优先使用直调 `onnxruntime`（关闭 CPU Arena 逐原生窗流式推理，与整段 `sherpa-onnx` 数值等价 `SNR > 120 dB` 且峰值内存 ≤ 1.45 GB）；未装 `onnxruntime` 时自动回退 `sherpa_onnx` 单窗非复用模式 |
| `provider` | `"auto"` | 全平台诚实探测：macOS Apple M 系列优先验 `coreml`，Windows 验 `cuda`/`dml`/`openvino`，Linux 验 `cuda`/`rocm`/`openvino`，不可用或回退时如实报告 `cpu` |
| `num_threads` | 自动按硬件 | Apple Silicon 优先取性能核（P-cores，上限 12）；Intel/AMD 取物理核至 75% 逻辑核（上限 12，避免超线程抖动） |
| `bit_depth` | `24` | 无损 WAV 输出位深，可选 `16`（`PCM_16`）、`24`（`PCM_24`）或 `32`（32-bit `FLOAT`） |
| `preserve_channels` | `true` | 单声道源保留单声道、立体声/多声道输出立体声；源采样率已是 44.1 kHz 时零冗余重采样 |
| `separate_sfx` | `true` | `mode="separate"` 下默认同时将伴奏拆为独立特效声（`sfx_output`）与纯背景音乐（`bgm_output`），避免误删特效声；设为 `false` 时仅输出人声与完整伴奏两轨 |
| `sfx_gain` | `1.2` | 去背景音乐时保留瞬态音效的叠加系数（`processed = vocals + fx * sfx_gain`） |
| `harmonic_weight` | `1.25` | 持续音乐压制权重（时间中值 97 帧、频率中值 41 频点、高斯平滑 σ=0.5，512 采样对齐分块与整段逐字节一致） |
| `crossfade_seconds` | `0.1` | 区间去音乐边界接回原声的线性交叉淡化时长（秒） |
| `bgm_gain_db` / `voice_gain_db` | `-12.0` / `0.0` | 换/混 BGM 时新配乐与原声底轨增益（dB，双档默认 `voice_gain_db=0.0` 不擅自放大或染色人声） |
| `preserve_clean_intervals` | `true` | `remove_bgm` / `remove_vocals` / `replace_bgm` 下自动对无配乐/无目标杂音或静音子区间直通 **100% 原始采样**（例如 15s 视频仅前 2s 有音乐、后 13s 无音乐/静音时，后 13s 自动保持 100% 原声，绝不混入神经网络全轨底噪或增益） |
| `bgm_start` / `bgm_fade_in` / `bgm_fade_out` / `bgm_loop` | `0.0` / `0.5` / `1.0` / `true` | 新 BGM 切入偏移、淡入/淡出时长及不足时长自动循环 |
| `video_audio_codec` | `"auto"` | 视频零重编码回填时的音轨编码：`.mp4` 默认 `aac`（256 kbps + `faststart`）、`.mov` 默认无损 `pcm_s24le`、`.mkv` 默认无损 `flac` |
| `use_stem_cache` | `true` | 开启跨任务持久化分轨缓存（`~/.minimax-design/audio-separation/stem-cache/{fast,high}`，LRU 上限防膨）：对同一源文件跑过全片或覆盖区间分轨后，后续任何子区间去音乐（如去除 `xx s` 到 `yy s`）、改增益或换 BGM 均按精确采样切片秒级复用，**零重复 ML 推理** |
| `reuse_stems_dir` | `None` | 显式指定本地已下载/已分离好的分轨目录（含 `vocals.wav`+`accompaniment.wav` 或 `speech*.wav`+`sfx*.wav`），直接复用并支持按 `[start, end]` 区间切片，无需联网或重跑推理 |

## 验收与可核对指标

- 去背景音乐完成后，检查返回结果中的 `metrics`：核对区间内及对白间隙（`dialogue_gap_*`）的处理前后响度差（`dialogue_gap_rms_delta_db`）与频谱平坦度变化（`dialogue_gap_spectral_flatness_before` → `after`），确认背景乐显著压低且无削波（`clipped_samples`）。
- 回填视频后，检查 `video_remux`：`video_reencoded` 必须为 `false`，确认视频编码、分辨率、拷贝包数与时长与原片一致。

## 命令行回退用法

宿主未挂载 MCP 工具时，可在技能目录直接运行同一套流式实现：

```text
python -X utf8 -B scripts/separate_audio.py probe-runtime
python -X utf8 -B scripts/separate_audio.py probe-media "<源音视频绝对路径>"
python -X utf8 -B scripts/separate_audio.py process --spec "<任务JSON路径>"
```

## 快速模式 vs 高质量影视三轨模式（全平台通用 · 严格即刻释放）

通过统一 MCP 工具 **`process_audio_bgm`**（或命令行 `scripts/cloud_cinematic_sep.py`）提供**两档通用分离质量**，自动适配 **Windows / macOS (Apple Silicon MPS & Intel) / Linux (CUDA / ROCm / CPU)** 全平台，且无需本机预装系统 `ffmpeg`：

| 档位（`quality`） | 模型与架构 | 计算位置（`compute_target`） | 适用场景 |
| --- | --- | --- | --- |
| **`fast`（默认）** | `UVR-MDX-NET-Voc_FT.onnx`（64 MB）+ 频谱中值掩码 | `local`（CPU / CoreML / DirectML / CUDA / ROCm） | 日常快速去音乐、轻量换 BGM、秒级直出 |
| **`high`（影视三轨精分）** | **`Bandit-v2 Multilingual (DnR v3, 48 kHz)` + `BS-RoFormer` (`SDR 12.98`)** | `local`（本机 CUDA / ROCm / Apple Silicon MPS / CPU）或 `kaggle`（免费 GPU，免本地下载） | 任意音视频的对白 + 复杂音效 + 背景音乐原生三轨分离，追求最高保真 |

### 通用性与及时释放硬规则
- **严格子进程隔离与即刻释放**：`audio_separation_status` 探测与 `quality="high"` 的两个推理阶段（Stage 1 `Bandit-v2` 与 Stage 2 `BS-RoFormer`）**各自运行在独立的短生命周期子进程中**，绝不把 `torch` / `audio_separator` / 模型权重常驻加载进 MCP 主进程；每个子进程退出前在 `finally:` 内释放 GPU 缓存（`cuda.empty_cache` / `cuda.ipc_collect` / `mps.empty_cache`）并触发全平台内存回收（Windows `SetProcessWorkingSetSize(-1, -1)` / Linux `libc.so.6 malloc_trim(0)` / macOS `gc.collect()`），且 Stage 1 彻底退出回收全部显存后才启动 Stage 2（8 GB 显存笔记本 GPU 也能零 OOM 稳定跑完）。
- **云端及时清理与占位释放**：Kaggle 私有 GPU Notebook 在 `try...finally:` 中无条件清理 `/kaggle/working/models`、`/kaggle/working/MSST` 与临时输入目录后再退出；收到终态后须立刻释放 Kaggle 资源池占位。
- **任意时长通用处理**：支持任意音视频格式与单/双/多声道；`compute_target="kaggle"` 遇到 **> 40 秒** 长音频时自动按 `40s / 2s 重叠` 切成多个 `< 1 MB` 的私有 Notebook 并生成 `chunks-manifest.json`，拉回后执行 `stitch-chunks` 余弦交叉淡化无缝拼接为逐采样对齐的全长 48 kHz 无损分轨。
- **通用电影级声场自动化（`automation_json`）**：`mix-stems` 与 `process_audio_bgm(quality="high")` 均支持传入通用 JSON 声场指令表（`bgm_gain_segments`、`sfx_gain_segments`、`speech_gain_segments`、`acoustic_filters` 玻璃/室内/户外滤波、`spatial_pan` 轨迹声像与近景增益、`vertical_eq` 低频下潜/高频拉升），叠加 NaN-safe 自动对白侧链闪避（`speech_duck_db`）与零重编码视频回填。

### MCP 与命令行用法

```text
# 1) MCP 统一调用（先查双档就绪状态，零下载、零常驻）
audio_separation_status()
# 本地高质量（首次缺权重返回 setup_required，经用户授权后传 authorized=true）
process_audio_bgm(mode="replace_bgm", quality="high", compute_target="local", authorized=true, source="...", new_bgm_path="...", output_video="...")
# Kaggle 免费 GPU 高质量（自动按时长单包或分块生成私有 Notebook）
process_audio_bgm(mode="separate", quality="high", compute_target="kaggle", kaggle_slug="<owner>/minimax-cinematic-sep", source="...")

# 2) 命令行回退（全平台通用）
python -X utf8 -B scripts/cloud_cinematic_sep.py probe-local
python -X utf8 -B scripts/cloud_cinematic_sep.py run-local "<源音视频>" "<输出目录>" --authorized
python -X utf8 -B scripts/cloud_cinematic_sep.py prepare "<源音视频>" "<kernel目录>" --slug "<owner>/minimax-cinematic-sep"
python -X utf8 -B scripts/cloud_cinematic_sep.py stitch-chunks "<chunks-manifest.json>" --chunk-dirs "<c0_out>" "<c1_out>" --output-dir "<拼接输出>"
python -X utf8 -B scripts/cloud_cinematic_sep.py mix-stems --speech "<speech.wav>" --sfx "<sfx.wav>" --bgm "<新配乐>" --automation-json "<automation.json>" --output-wav "<混音.wav>" --source-video "<底片.mp4>" --output-video "<成片.mp4>"
```

## 常见失败与处理

- **BGM 默认响度不盖过人声 & 跨段自动对齐（工作流默认生效）**：在 `replace_bgm` 和 `mix_bgm` 模式下，只要未显式传入 `bgm_gain_db`，工具默认开启 `auto_align_bgm=true`：自动流式测量源片/人声有效门限响度，强制把新 BGM 压在人声之下至少 `bgm_headroom_db`（默认 `10.0 dB`），并把本目录/同 `bgm_loudness_group` 的首段 BGM 有效响度记入基线；后续同一集/同一组的第 2、3… 段音频会自动向首段 BGM 响度对齐（也可显式传 `reference_bgm_path` 或 `reference_bgm_db` 锚定），且始终保持 BGM 绝不大于人声。仅当用户明确要求自定义音量时才传 `bgm_gain_db` 覆盖。
- **推理模型即时释放**：UVR 推理与硬件探针在 `try...finally` 内立即销毁会话并触发跨平台内存回收（Windows `EmptyWorkingSet` / Linux `malloc_trim`），不在后台常驻占内存。
- **缺少依赖（`missing_dependencies`）**：MCP 进程本身不强依赖音频库，工作进程会自动扫描本机 Python 或 `MINIMAX_MEDIA_PYTHON`；若仍缺失，按 `dependency_guidance.install_command` 在对应解释器安装 `onnxruntime av numpy scipy soundfile`（或设置 `MINIMAX_MEDIA_PYTHON` 指向已有环境）。
- **无音轨视频**：明确提示源文件不包含可用音频流，不会产生空文件。
- **网络中断或下载损坏**：断点已保存在 `.part` 中，网络恢复后再次调用 `prepare_audio_separation_model(authorized=true)` 会自动从断点续传并切换备用镜像；若 SHA-256 校验不通过会自动删除损坏文件，绝不覆盖或留存假模型。
- **长音频超过同步时限**：无需手动重切，传 `execution="background"`（或默认 `auto` 自动触发）即可在独立后台进程运行，断开 MCP 连接也不会中断。
