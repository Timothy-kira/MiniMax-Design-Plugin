---
name: audio-separation
description: 本地离线人声/特效声(SFX)/纯背景音乐无损分轨、区间去背景音乐（保留音效、区间外原声不动）、流式混入新 BGM 及视频零重编码无损回填。自动按本机硬件选定全平台最优推理方案并严格控内存，缺失模型时先征求用户授权再断点续传下载与 SHA-256 校验。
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
     - `mode="remove_bgm"`：仅对 `[start, end]` 区间做 UVR 分离 + 频谱中值掩码压掉持续音乐、**保留对白与瞬态特效声**，边界以 `0.1s` 线性交叉淡化接回**区间外逐采样不动的原声**；可选同时传 `sfx_output` / `bgm_output` / `vocals_output` 顺带留存独立特效声与分轨，或直接传 `output_video` 流拷贝视频轨无损回填新视频（零画面重编码）。
     - `mode="replace_bgm"`：**一条龙流式换 BGM** —— 去除旧背景音乐（可选通过 `clean_audio` 保存无损干净底轨；若 `clean_audio` 已存在则自动跳过 UVR 分离直接复用），按增益、偏移、淡入淡出与循环流式混入 `new_bgm_path`，并可选直拷画面流回填 `output_video`。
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
| `bgm_gain_db` / `voice_gain_db` | `-12.0` / `0.0` | 换/混 BGM 时新配乐与原声底轨增益（dB） |
| `bgm_start` / `bgm_fade_in` / `bgm_fade_out` / `bgm_loop` | `0.0` / `0.5` / `1.0` / `true` | 新 BGM 切入偏移、淡入/淡出时长及不足时长自动循环 |
| `video_audio_codec` | `"auto"` | 视频零重编码回填时的音轨编码：`.mp4` 默认 `aac`（256 kbps + `faststart`）、`.mov` 默认无损 `pcm_s24le`、`.mkv` 默认无损 `flac` |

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

## 快速模式 vs 高质量影视三轨模式（本地 GPU / Kaggle 免费 GPU 双路线）

插件提供**两档分离质量**供用户按场景选择：

| 档位 | 引擎与模型 | 适用场景 | 依赖与耗时 |
| --- | --- | --- | --- |
| **快速模式（默认）** | 本地 `UVR-MDX-NET-Voc_FT.onnx` + 频谱中值掩码（`process_audio_bgm`） | 日常快速去音乐、轻量换 BGM、无独立显卡或追求秒出 | 仅 64 MB ONNX，CPU 约 10–20 秒 |
| **高质量模式（影视三轨精分）** | **`Bandit-v2 Multilingual (DnR v3, 48 kHz)` + `BS-RoFormer` (`SDR 12.98`)**（`scripts/cloud_cinematic_sep.py`） | 短剧/影视复杂混音（对白 + 过山车/烟花/脚步等密集音效 + 配乐），追求原生三轨无闷糊 | **本地 GPU（`run-local`）** 或 **Kaggle 免费 GPU（`prepare`）** |

- **本地高质量模式（`run-local`）**：先用 `probe-local` 只读检查本机 PyTorch/CUDA 与 `~/.minimax-design/models/audio-separation/` 权重；缺失时先向用户说明体积（PyTorch CUDA 约 2.5 GB + 权重约 1.1 GB）并获授权后传 `--authorized` 执行，推理结束在 `finally:` 内立即释放显存与内存。
- **云端高质量模式（`prepare` → Kaggle 免费 GPU）**：无需本机装 PyTorch/下载权重，不消耗 Colab CU；Notebook 结束前自动清理 `/kaggle/working/models` 与中间目录，仅拉回无损 24-bit 48 kHz 分轨与 `report.json`。

### 标准执行步骤

```text
# 路线 1：Kaggle 免费 GPU（免本地下载，≤ 42 秒单场直跑）
python -X utf8 -B scripts/cloud_cinematic_sep.py prepare "<源音视频绝对路径>" "<kernel输出目录>" --slug "<kaggle用户名>/minimax-cinematic-sep"
# 随后用 relax-agent 的 kaggle_kernels_push 推送私有 GPU 任务，完成后用 kaggle_kernels_output 拉回 final_stems/

# 路线 2：本地 GPU / CPU 高质量模式（先探查再经授权运行）
python -X utf8 -B scripts/cloud_cinematic_sep.py probe-local
python -X utf8 -B scripts/cloud_cinematic_sep.py run-local "<源音视频绝对路径>" "<输出目录>" --authorized

# 3) 三轨影视级混音（支持对白自动侧链闪避 --duck-db 与零重编码回填）
python -X utf8 -B scripts/cloud_cinematic_sep.py mix-stems \
  --speech "<分轨目录>/final_stems/speech_roformer.wav" \
  --sfx "<分轨目录>/final_stems/sfx_bandit.wav" \
  --bgm "<新配乐绝对路径>" --bgm-start 0.5 --bgm-fade-in 0.3 --bgm-fade-out 1.5 \
  --speech-gain-db 7.5 --sfx-gain-db 1.5 --bgm-gain-db -9.5 --duck-db -3.5 \
  --output-wav "<混音输出.wav>" --source-video "<底片.mp4>" --output-video "<成片.mp4>"
```

- **单次时长上限（云端内嵌）**：Kaggle Notebook 源码硬上限为 `1,000,000` 字节；默认 `128 kbps` Opus 内嵌可直跑 **≤ 42 秒**短剧整场，超过时拆分为 ≤ 42 秒分段、改用本地 `run-local` 或私有 Kaggle Dataset。

## 常见失败与处理

- **BGM 默认响度不盖过人声 & 跨段自动对齐（工作流默认生效）**：在 `replace_bgm` 和 `mix_bgm` 模式下，只要未显式传入 `bgm_gain_db`，工具默认开启 `auto_align_bgm=true`：自动流式测量源片/人声有效门限响度，强制把新 BGM 压在人声之下至少 `bgm_headroom_db`（默认 `10.0 dB`），并把本目录/同 `bgm_loudness_group` 的首段 BGM 有效响度记入基线；后续同一集/同一组的第 2、3… 段音频会自动向首段 BGM 响度对齐（也可显式传 `reference_bgm_path` 或 `reference_bgm_db` 锚定），且始终保持 BGM 绝不大于人声。仅当用户明确要求自定义音量时才传 `bgm_gain_db` 覆盖。
- **推理模型即时释放**：UVR 推理与硬件探针在 `try...finally` 内立即销毁会话并触发跨平台内存回收（Windows `EmptyWorkingSet` / Linux `malloc_trim`），不在后台常驻占内存。
- **缺少依赖（`missing_dependencies`）**：MCP 进程本身不强依赖音频库，工作进程会自动扫描本机 Python 或 `MINIMAX_MEDIA_PYTHON`；若仍缺失，按 `dependency_guidance.install_command` 在对应解释器安装 `onnxruntime av numpy scipy soundfile`（或设置 `MINIMAX_MEDIA_PYTHON` 指向已有环境）。
- **无音轨视频**：明确提示源文件不包含可用音频流，不会产生空文件。
- **网络中断或下载损坏**：断点已保存在 `.part` 中，网络恢复后再次调用 `prepare_audio_separation_model(authorized=true)` 会自动从断点续传并切换备用镜像；若 SHA-256 校验不通过会自动删除损坏文件，绝不覆盖或留存假模型。
- **长音频超过同步时限**：无需手动重切，传 `execution="background"`（或默认 `auto` 自动触发）即可在独立后台进程运行，断开 MCP 连接也不会中断。
