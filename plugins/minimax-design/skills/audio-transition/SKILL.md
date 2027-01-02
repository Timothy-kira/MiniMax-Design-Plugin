---
name: audio-transition
description: "音乐/音效高级剪辑技能（五项能力）：三条本地可执行技巧——① 结尾淡出与「余音拖尾」（干声 0.5s 淡出后由空间混响＋延迟回声余韵自然消散到静音，或纯曲线淡出）；② 音乐不够长时的节拍对齐循环延长（自动节拍检测、整数拍循环段无缝接续、接缝缓入缓出、结尾淡出）；③ 两首音乐衔接转场（A 段淡出＋B 段淡入等功率交叉衔接，叠加重音对齐的 slow down 渐强下坠＋hit 重击音效）；外加两条声音剪辑方法论——④ J-Cut / L-Cut 声画错位（声音提前 0.5~2.0s 进入、延后 1.0~5.0s 延续）与 ⑤ 声音设计三作用（建立真实感 / 强化信息 / 打开想象空间）。区间外逐采样保留原声、视频画面零重编码回填、成品自动回读校验。"
metadata:
  display_name: "音乐/音效高级剪辑技能"
  display_description: "五项能力合一：① 音乐结尾平滑淡出（混响＋延迟回声余音拖尾或纯曲线）；② 音乐比画面短时按节拍对齐循环延长；③ 两首音乐衔接（A 淡出 B 淡入＋重音对齐的 slow down / hit 转场音效）；④ J-Cut / L-Cut 声画错位剪辑方法论；⑤ 声音设计三作用与四层声音结构（真实感 / 强化信息 / 想象空间）。区间外原声逐字节保留，视频画质零损失。"
---
# 音乐/音效高级剪辑技能（audio-transition）

本技能包含**三条本地可执行技巧**（结尾淡出 / 节拍延长 / 换歌衔接）与**两条声音剪辑方法论**（J-Cut / L-Cut 声画错位、声音设计三作用）。三条技巧全部在本地用 FFmpeg + NumPy 完成，不画波形图、不重编码画面；两条方法论给出判据、参数与执行链路（见 `references/sound-design-playbook.md`）。

| 场景 | 技巧 | 子命令 | 输出 |
| --- | --- | --- | --- |
| 结尾一刀切断太生硬，想要平滑淡出 / 带混响余韵慢慢散掉 | ① 结尾淡出与「余音拖尾」 | `fade` | 音频或视频（画面零重编码回填） |
| 视频比配乐长（音乐不够用），想不露痕迹地把音乐延长 | ② 节拍对齐循环延长 | `extend` | 音频或视频（画面零重编码回填） |
| 一首歌要换成另一首歌，不要硬切尬停，要带重拍过渡的换歌衔接 | ③ 两首音乐衔接转场 | `join` | 音频（可再交给合片/回填） |

统一入口 `scripts/audio_transition.py`，全部子命令把结构化 JSON 打到 stdout；失败时退出码 2 并在 stderr 打印 `{"ok": false, "error": "..."}`。输入支持本地路径与 `https://` 附件链接；音频输出支持 `.wav/.flac/.m4a/.mp3`，视频输出支持 `.mp4/.mov/.mkv`（`-c:v copy` 零重编码，只替换音轨）。

```text
# 环境自检 / 探测源文件 / 节拍分析预览
python -X utf8 -B scripts/audio_transition.py runtime
python -X utf8 -B scripts/audio_transition.py probe "<源音视频>"
python -X utf8 -B scripts/audio_transition.py analyze "<源音视频>" [--bpm 120]
```

## 技巧① 结尾淡出与「余音拖尾」（`fade`）

主段原样播放到淡出起点 T，干声在 T 前 0.5s 等功率淡出，交给「空间混响 + 延迟回声」生成的余音拖尾按曲线缓缓散到静音——结尾不再是硬切；也可切到 `smooth_fade` 只做纯曲线淡出。

```text
# 视频回填：余音拖尾结尾（最常用，画面零重编码）
python -X utf8 -B scripts/audio_transition.py fade "<源视频.mp4>" "<成片.mp4>" --tail 4 --fade 0.5 --space 100 --strength 100 --echo 50

# 纯音频普通淡出（3 秒 S 曲线到静音；pcm_f32le 输出前缀逐字节相等）
python -X utf8 -B scripts/audio_transition.py fade "<配乐.wav>" "<配乐_淡出.wav>" --mode smooth_fade --tail 3 --curve cosine --wav-codec pcm_f32le

# 直接指定从第 26.5 秒开始收尾；只看方案不写文件加 --dry-run
python -X utf8 -B scripts/audio_transition.py fade "<成片.mp4>" "<成片_收尾.mp4>" --fade-start 26.5
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--mode` | `echo_tail` | `echo_tail`＝干声淡出＋混响＋延迟回声余音拖尾；`smooth_fade`＝纯曲线淡出 |
| `--tail` | `4.0`（短素材按总时长 90% 自动收窄） | 结尾淡出/余音总长度（秒）；必须 `< 音频总时长` |
| `--fade-start` | 无 | 直接给淡出起点（秒，从片头计），优先于 `--tail`；需在 `0.05 ~ 总时长-0.25` |
| `--fade` | `0.5` | `echo_tail` 下干声淡出交接窗长度（秒） |
| `--curve` | `cosine` | 尾段衰减曲线：`cosine`（升余弦 S 曲线/等功率）、`expo`（二次幂）、`linear` |
| `--space` | `100` | 混响空间大小 0~100 → RT60 0.8~5.0 秒 |
| `--strength` | `100` | 混响强度 0~100 → 湿声增益 0.30~1.00 |
| `--echo` | `50` | 延迟回声强度 0~100 |
| `--echo-delay-ms` | `280` | 单拍延迟（毫秒） |
| `--echo-feedback` | 自动 | 反馈系数 0~0.9；默认 `0.35 + 0.30 × echo/100` |
| `--pre` | `1.5` | 混响激励预卷（秒）：让混响在切点前就建立起来 |
| `--wav-codec` | `pcm_s24le` | `.wav` 位深：`pcm_s16le`/`pcm_s24le`/`pcm_f32le` |

处理链：`cut = 总长 - tail`（或 `--fade-start`）；`[0, cut - fade)` 逐字节复制不动；`[cut-fade-pre, 结尾)` 送入合成混响（指数衰减 IR、随时间变暗、含早期反射与 22ms 预延迟，能量归一化）＋反馈延迟回声（`Σ mix·fb^(k-1)·x[n-k·D]`）＋按 `1-0.35×strength/100` 保留的尾段干声；交接窗干声等功率淡出、湿声等功率淡入；尾段按 `--curve` 衰减并做响度锚定（尾段前 0.5s RMS 对齐原曲尾部 0.5s RMS，0.25~4.0 倍限幅）；峰值 > 0.985 仅处理区间软限幅；末端 20ms 收口到严格 0。

## 技巧② 节拍对齐循环延长（`extend`）

音乐比画面短时：自动检测节拍 → 取一个「整数拍」循环段 → 从循环终点起按循环段长度逐段接续（每段起点都在同一节拍网格上，拍相位不漂移）→ 每个接缝做等功率互补「缓出/缓入」→ 到目标时长截断 + 结尾淡出。视频输出默认以视频总时长为目标。

```text
# 视频比配乐长：直接延长到视频总时长并回填（默认 4 小节循环段，自动按可用拍数收缩）
python -X utf8 -B scripts/audio_transition.py extend "<成片.mp4>" "<成片_延长.mp4>"

# 纯音频延长到指定时长（16s），用末尾 8 拍（2 小节）循环，接缝 60ms，结尾淡出 1.5s
python -X utf8 -B scripts/audio_transition.py extend "<配乐.wav>" "<配乐_16s.wav>" --duration 16 --loop-beats 8 --crossfade 0.06 --end-fade 1.5

# 手动指定循环段（会吸附到最近节拍点）；或先看节拍分析再定参数
python -X utf8 -B scripts/audio_transition.py extend "<配乐.wav>" "<配乐_延长.wav>" --duration 30 --loop-start 12.3 --loop-end 20.3
python -X utf8 -B scripts/audio_transition.py analyze "<配乐.wav>"
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--duration` | 视频输出=视频总时长 | 目标总时长（秒）；纯音频输出必须给 `--duration` 或 `--repeat` |
| `--repeat` | 无 | 循环段重复次数；目标时长 = 循环终点 + repeat × 循环段长 |
| `--loop-start` / `--loop-end` | 无 | 手动指定循环段（秒）；默认吸附到最近节拍点（`--no-snap` 关闭吸附） |
| `--loop-beats` | 无 | 自动取末尾 N 拍作为循环段（优先于 `--loop-bars`） |
| `--loop-bars` | `4` | 自动循环段小节数，默认 4；`--beats-per-bar` 默认 4 → 默认 16 拍 |
| `--beats-per-bar` | `4` | 每小节拍数（3/4 拍传 3） |
| `--bpm` | 自动 | 手动指定速度覆盖自动检测 |
| `--crossfade` | `0.06` | 每个接缝的缓出/缓入时长（秒，等功率互补） |
| `--end-fade` | `1.5` | 延长后结尾淡出时长（秒）；0=不做结尾淡出（仍有 20ms 收口） |
| `--curve` | `cosine` | 结尾淡出曲线 |
| `--wav-codec` | `pcm_s24le` | `.wav` 输出位深 |

自动循环段规则：循环终点 = 最后一个检测到的节拍点；循环起点 = 往前数 `loop_beats` 个拍点（两者都落在拍点上）；`--loop-beats` 未给时取 `loop_bars × beats_per_bar`（默认 16 拍），若检测到的拍数不够则逐次折半（16→8→4→2）直到可用；拍点太少（<4）会报错并提示用 `--bpm` 或手动指定循环段。

## 技巧③ 两首音乐衔接转场（`join`）

把曲目 A 换成曲目 B：A 段播放到结束点（默认 A 全曲），最后 `xf` 秒等功率淡出；B 段在 `结束点 - xf` 处等功率淡入接入（默认重叠 0.5s 交叉淡化），继续播完或到 `--duration`。同时在交界处叠一组转场音效：**slow down**（下行扫频＋渐强噪声，重音在结束处）与 **hit**（低频下潜冲击＋瞬态噪声＋金属泛音尾，重音在起始冲击处），两个音效的**重音对齐**到同一落点 `hit_at`（默认 = A 段结束点）；B 段起点可用 `--b-snap-beat` 吸附到自身节拍点，再用 `--b-start` 微调。内置音效为本地合成，也可用 `--slowdown-file` / `--hit-file` 传自己的素材（自动检测其能量峰作为重音并落到同一点）。

```text
# 最简：A 全曲 → B 全曲，默认 0.5s 交叉淡化 + 内置 slow down(2s) + hit 落点在 A 结束处
python -X utf8 -B scripts/audio_transition.py join "曲目A.wav" "曲目B.wav" "衔接.wav"

# 指定 A 到 7.5s 结束、B 吸附到自身节拍起点、重击落在 7.2s、输出 12s
python -X utf8 -B scripts/audio_transition.py join "曲目A.wav" "曲目B.wav" "衔接.wav" --cut-a 7.5 --hit-at 7.2 --b-snap-beat --duration 12

# 只做 A/B 交叉衔接不加音效；或换用自己的音效素材（重音自动对齐）
python -X utf8 -B scripts/audio_transition.py join "曲目A.wav" "曲目B.wav" "衔接.wav" --no-sfx
python -X utf8 -B scripts/audio_transition.py join "曲目A.wav" "曲目B.wav" "衔接.wav" --slowdown-file "slowdown.wav" --hit-file "hit.wav"
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--cut-a` | A 全曲 | A 段结束点（秒） |
| `--xf` | `0.5` | A 淡出 / B 淡入的等功率交叉淡化时长（秒） |
| `--b-start` | `0.0` | B 段在 B 内的起点（秒） |
| `--b-snap-beat` | 关 | 把 `--b-start` 吸附到 B 最近的节拍点（自动节拍检测） |
| `--b-length` | B 全长 | B 段取用时长（秒） |
| `--duration` | A + B − 交叠 | 输出总时长（秒），超出可用素材会报错 |
| `--hit-at` | = `--cut-a` | 重击落点（输出时间，秒）；两个音效的重音都对齐到此刻 |
| `--no-sfx` | 关 | 不叠加转场音效，只做 A→B 交叉衔接 |
| `--slowdown-len` | `2.0` | 内置 slow down 音效时长（秒） |
| `--slowdown-file` / `--hit-file` | 内置合成 | 自定义音效文件（自动取能量峰为重音并对齐到 `hit_at`） |
| `--slowdown-gain-db` / `--hit-gain-db` | `-3.0` / `0.0` | 两个音效的增益（dB） |
| `--end-fade` | `1.5` | 输出结尾淡出时长（秒） |
| `--curve` | `cosine` | 结尾淡出曲线 |
| `--wav-codec` | `pcm_s24le` | `.wav` 输出位深 |

`join` 输出为纯音频（`.wav/.flac/.m4a/.mp3`）；需要视频成片时把结果作为配乐交给 `edit-from-source` 合片或回填。`plan.sfx.events` 会给出每个音效的 `accent_time_in_sfx_s`（素材内重音时刻）、`placed_start_s`（落点）与 `accent_lands_at_s`（应等于 `hit_at_s`）。

## 方法论④ J-Cut / L-Cut：让声音与画面错位

画面与声音在同一点一起切，是最基础的剪法；专业声音剪辑会**故意让声画错开**——「画面负责切换，声音负责链接」。

| 手法 | 一句话 | 作用 | 常用量级 |
| --- | --- | --- | --- |
| **J-Cut**（声音先于画面进入） | 画面还停在上一场，下一场的声音已经淡入 | 提前建立空间 / 制造期待 / 柔化场景转换 | 提前 **0.5~2.0 s** |
| **L-Cut**（画面先切、声音后走） | 画面已经切走，上一场的声音继续延续 | 延续情绪 / 保留人物反应 / 一句话跨越两个空间 | 延后 **1.0~5.0 s** |

落地方式：在时间线上把**音轨**相对画面切点前移（J）或后移（L）；画面侧仍按帧号合片（`edit-from-source` 的 `assemble_edit_video`，`audio_mode="source"` 自带 5 ms 防爆音微淡变）。错位造成的音轨接缝用本技能 `join --xf` 或 `fade --fade-start` 收口，**画面始终零重编码**。

## 方法论⑤ 声音设计三作用（真实感 / 强化信息 / 想象空间）

声音不是画面的附属品，它本身是**环境**：可以创造空间、塑造情绪、甚至推动故事。交付前三问自检：**① 这个声音有没有增强信息？② 有没有帮助观众进入环境？③ 有没有推动情绪？**（而不是单纯让视频更热闹；声音平会让整条片子「像隔着一层玻璃」。）

四层声音结构（做声音剪辑前先分层）：

| 层 | 作用 | 素材 | 工具 |
| --- | --- | --- | --- |
| 对白 / 旁白 | 信息主体，居中，比背景高 6~8 dB | 同期声、旁白 | `inspect_edit_audio` |
| 音乐 BGM | 情绪底色，对旁白侧链闪避 3~5 dB | 配乐 | 本技能 `fade`/`extend`/`join` |
| 环境 Ambience | 空间体积（Room Tone + 中层 + 前景点状偶发音） | 街道、房间、风雨、海浪 | `studio_audio` |
| 音效 SFX / Foley | 物理质感与重量（40-80 Hz 低频给「份量」） | 脚步、门铃、撞击、拟音 | `studio_audio` → `audio_events` |

完整的判据表、参数表、决策链路与常见误区见 **`references/sound-design-playbook.md`**。

## 验收指标（看 `verify` 字段）

| 字段 | 期望 | 适用 |
| --- | --- | --- |
| `prefix_bit_exact` / `prefix_max_abs_diff` | 无损输出（wav f32 / flac 24bit）为 `true` / `0.0` | 三个子命令 |
| `prefix_snr_db` | 有损输出（AAC/MP3）≥ 50 dB | 三个子命令 |
| `tail_ends_in_silence` / `ends_in_silence` / `end_025s_rms_db` | `true` / ≤ -50 dBFS | fade / extend / join |
| `clipped_samples` | `0` | 三个子命令 |
| `encode.video_reencoded` | `false`（画面码流逐包不变） | fade / extend 视频输出 |
| `tail_rms_db_8bins` | 8 个等分窗口整体递减 | fade |
| `duration_delta_ms` | ≈ 0 | 三个子命令 |
| `seam_click_check[].ratio_to_p99` | 接缝步进与邻近信号同量级 | extend |
| `loop_beats` / `loop_duration_s` / `seams_s` | 循环段拍数为整数、接缝等间隔 = 循环段长 | extend |
| `step_ratio_at_xf_start` / `_at_a_end` / `_at_hit` | 与邻域步进同量级（源素材拍点本身起音会 >1，属正常） | join |
| `junction_rms_db_4bins(-0.5~+0.5s)` | 4 个 0.25s 窗口响度连续 | join |

## 常见失败与处理

- **`fade`：`--tail` 超过音频时长** → 报错并提示改小（建议 2~6 秒）；未指定 `--tail` 时短素材按总时长 90% 自动收窄。
- **`extend`：源音频已不短于目标时长** → 报错「无需延长」，检查 `--duration` 或源视频时长；纯音频输出未给 `--duration`/`--repeat` 也会报错。
- **`extend`：检测到的节拍太少 / 拍数不够取循环段** → 用 `analyze` 看节拍结果；可传 `--bpm` 指定速度、减小 `--loop-bars/--loop-beats`，或直接 `--loop-start/--loop-end` 手动定段。
- **`join`：输出给了 `.mp4` 等视频扩展名** → 报错；`join` 只输出音频，视频成片交给 `edit-from-source` 合片/回填。
- **`join`：`--duration` 超出 A + B − 交叠** → 报错并给出可用素材时长；`--duration ≤ --cut-a` 也会报错。
- **`join`：`--hit-at` 超出输出时长范围 / `--b-start` 超过 B 时长 / 可用 B 段不足 0.2s** → 报错提示范围。
- **`join`：`--b-snap-beat` 检测失败** → 不阻断主流程，`plan` 里会带 `b_snap_error`，回退用原 `--b-start`。
- **输出扩展名需要视频但源只有音频（fade/extend）** → 报错提示改用 `.wav/.flac/.m4a/.mp3`；输出与源同路径 → 报错拒绝（源只读）。
- **无音轨视频** → `probe`/子命令都会直接说明源文件不含音频流。
- **找不到 ffmpeg/ffprobe** → 设置 `FFMPEG_BINARY` / `FFPROBE_BINARY` 或 `MINIMAX_DESIGN_FFMPEG_DIR`（与 `edit-from-source` 共用同一套 `ffmpeg_locator.py`，含 `imageio-ffmpeg` 兜底）。
- **只想改某一小段、其余原样** → 三个技巧都满足：`prefix_untouched_until_s` 之前的样本逐字节直通（fade 是 `cut-fade` 之前；extend 是首个接缝缓出窗之前；join 是 A 的交叉淡化/音效起点之前）。

## 与同包技能配合

- **先诊断再动手**：用 `edit-from-source` 的 `inspect_edit_media(view="shots")` 拿镜头硬切点、`inspect_edit_audio(transcribe=true, trim_silences=true)` 拿人声区间 / 气口 / 瞬态音效 / 静音下刀点（带 `best_cut_frame`），再决定 J-Cut 提前量与 L-Cut 延后量。
- 合片/剪辑用 `edit-from-source`（`assemble_edit_video` / `edit_cli.py assemble`）：配乐结尾收尾用 `fade`；配乐比时间线短用 `extend` 先延长到所需时长；需要换歌衔接用 `join` 生成过渡段，再作为 `audio_events` 的 BGM/音效传入（或直接对成片重跑 `fade`/`extend`，画面零重编码可安全重复）。
- 需要从对白里分离 BGM：`audio-separation`（`process_audio_bgm`），分离出的 `bgm_output` 再交给本技能处理；需要现成音效素材可用 `studio_audio`（`edit-from-source`）检索后通过 `--slowdown-file/--hit-file` 传入。
- 长视频重复迭代始终对**原始母片**或本技能的无损输出操作，避免多代有损重编。

## 文件清单

- `scripts/audio_transition.py`：统一 CLI（`runtime` / `probe` / `analyze` / `fade` / `extend` / `join`）。
- `scripts/music_fade_out.py`：技巧① 引擎（淡出曲线、混响 IR、延迟回声、响度锚定、回读校验）。
- `scripts/music_extend.py`：技巧② 引擎（起音包络、速度估计、动态规划节拍跟踪、循环段拼接、接缝检查）。
- `scripts/music_join.py`：技巧③ 引擎（交叉衔接、内置 slow down / hit 音效合成、重音检测与对齐、接缝检查）。
- `scripts/ffmpeg_locator.py`：与 `edit-from-source` 一致的便携 FFmpeg/FFprobe 定位模块。
- `references/techniques.md`：三套效果结构与 DSP 实现说明。
- `references/sound-design-playbook.md`：方法论④ J-Cut / L-Cut 与⑤ 声音设计三作用——四层声音结构、两条实战案例的逐帧画面与声音证据、决策参数表与执行链路。
