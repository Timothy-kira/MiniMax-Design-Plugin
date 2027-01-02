# 效果结构与 DSP 实现（audio-transition）

## 技巧①：结尾淡出与「余音拖尾」（`fade` · `echo_tail`）

### 听感目标

- 硬切结尾：最后一个音符被直接截断，有断裂感。
- 本效果：主段干声在 T 前 0.5s 开始等功率淡出，T 之后由「空间混响 + 延迟回声」托起余音，尾段随升余弦包络自然消散到静音，听感像音乐化进空间里慢慢走远。

### 信号链

| 环节 | 本地实现 |
| --- | --- |
| 淡出起点 T | `cut = 总长 - tail`；或 `--fade-start T` 直接指定 |
| 干声 0.5s 淡出 | 交接窗 `[cut-0.5, cut]`：干声 `cos(π/2·x)` 等功率淡出，湿声 `sin(π/2·x)` 等功率淡入 |
| 空间混响（`--space` / `--strength`） | 对 `[cut-fade-pre, 末尾]` 片段做**合成脉冲响应卷积混响**：RT60 = 0.8 + 4.2×space/100（100→5.0s），立体声去相关指数衰减噪声 + 6 个早期反射 + 随时间变暗（约 7kHz→1.2kHz，分块一阶低通）+ 22ms 预延迟；能量归一化（每声道 Σh²=1）后按湿声增益 0.30+0.70×strength/100 混入 |
| 延迟回声（`--echo`） | 多拍反馈延迟 `Σ mix·fb^(k-1)·x[n-k·D]`，D=`--echo-delay-ms`（默认 280ms），fb 默认 `0.35+0.30×echo/100`（50→0.50），右声道额外延迟 9ms 做立体声宽度 |
| 尾段干声 | 按 `1-0.35×strength/100` 保留，在混响里一起衰减 |
| 尾段自然消散 | 尾段从 cut 起套用升余弦淡出包络（`--curve` 可换 expo/linear），末端 20ms 余弦收口到严格 0 |
| 响度不突兀 | 尾段起始 0.5s RMS 锚定到原曲尾部 0.5s RMS（0.25~4.0 倍限幅）；峰值 > 0.985 时仅对处理区间软限幅 |
| 前段零改动 | `[0, cut-0.5)` 区间从源解码 PCM 逐字节复制，不做任何处理 |

### 实测（合成素材 48 kHz 立体声 12s，tail=4）

- 视频回填 `encode.video_reencoded=false`，输出与源视频流 md5 完全一致；`prefix_snr_db≈72 dB`（AAC 256k）。
- 无损输出（wav f32）：`prefix_bit_exact=true`、`prefix_max_abs_diff=0.0`。
- 尾段 8 等分窗口 RMS 约 -17.9 → -55 dBFS，末 0.25s 约 -67 dBFS；`clipped_samples=0`。
- 交接点最大相邻采样步进与常规音乐段 99 分位相当，无爆音。

## 技巧②：节拍对齐循环延长（`extend`）

### 听感目标

- 音乐不够长时直接重复整首：接缝卡顿、节拍错位、有「啪」一声。
- 本效果：在节拍点处切一段整数拍循环段重复接续，拍子连续不漂移，接缝用短缓入缓出抹平，结尾淡出收尾。

### 算法链

1. **起音包络**：单声道混合 → 2048 点汉宁窗 STFT（hop 512）→ `log1p(50·|X|)` 对数压缩幅度 → 正向谱通量（帧间正差分求和）→ 减去 0.5s 滑动均值并半波整流 → 除标准差归一化。帧率 = sr / 512。
2. **速度估计**：对起音包络做 FFT 自相关，在 60–180 BPM 的延迟范围内取加权最大（对数正态先验中心 110 BPM、宽度 0.9 个八度；叠加 0.5×二倍周期项抑制半拍误判），抛物线插值细化，得 `bpm_estimated`；`--bpm` 可覆盖。
3. **节拍跟踪**：动态规划（Ellis 风格）：`score[i] = env[i] + max_j [score[j] − 100·(ln((i−j)/period))²]`，搜索窗 `j ∈ [i−1.33·period, i−0.75·period]`；从末尾一个周期窗口内的最高分回溯得到拍点序列。
4. **循环段选择**：拍点吸附。自动模式：循环终点 = 最后一个拍点，起点 = 往前 `loop_beats` 个拍点；`loop_beats` 默认 `loop_bars×beats_per_bar=16`，检测拍数不够时逐次折半（16→8→4→2）；也支持 `--loop-beats`、或 `--loop-start/--loop-end` 手动指定（默认吸附到最近拍点，`--no-snap` 关闭）。
5. **拼接**：`idx_le = round(loop_end·sr)`，`idx_ls = round(loop_start·sr)`，循环长度 `L = idx_le − idx_ls`。输出 = 原曲 `[0, idx_le]` + 逐段 `[idx_ls, idx_le]` 内容，第 j 段起点 = `idx_le + j·L`（整段长度整数倍 → 每次起点都落在同一节拍网格上）。目标时长：视频输出默认取容器/视频总时长；`--duration` 或 `--repeat` 显式指定。
6. **接缝缓入缓出**：每段头 `xf` 样本乘 `sin(π/2·x)`、尾 `xf` 样本乘 `cos(π/2·x)`，前一段尾也乘 `cos` 淡出；`xf = --crossfade`（默认 60ms，上限 L/4）。相邻两端互补等功率，接缝处信号归零、无硬切无爆音。
7. **结尾**：到目标时长截断，最后 `--end-fade`（默认 1.5s）按 `--curve` 淡出到 0，再叠 20ms 余弦收口保证末样本严格为 0。峰值 > 0.985 仅对处理区间软限幅。
8. **前缀直通**：`[0, idx_le − xf)` 逐字节复制源解码 PCM。

### 实测（120 BPM 合成乐：每拍底鼓+和弦、反拍踩镲）

- `analyze`：`bpm_estimated≈119.86`，16 拍，间隔中位数 0.5013s。
- 8s 音频 `--duration 16 --loop-bars 2`：`loop_beats=8`、`loop_duration_s=4.0`（与 8×0.5s 一致）、`copies=3`、`seams_s=[7.728, 11.728, 15.728]`（等间隔 4.0s）；`prefix_bit_exact=true`；`seam_click_check.max_step≈0.00037`（全片步进 99 分位 0.109 的 0.3%）；末 0.25s RMS -58.6 dBFS；0 削波。
- 12s 视频 + 6s 音频：自动以 12s 为目标，`loop_beats=8`；输出 `duration_delta_ms≈10.7`（AAC 解码 padding 常态）；视频流 md5 与源完全一致；`prefix_snr_db≈53 dB`（AAC 256k）。

### 已知边界

- 节拍检测对无明显鼓点/极慢/变速大的素材可能偏移或误判；先 `analyze` 看 `beat_times_s`，不对就 `--bpm` 覆盖或 `--loop-start/--loop-end` 手动定段。
- 默认循环段取末尾若干拍（结尾最接近「可循环乐句」）；若曲子末尾是尾奏/渐弱，建议 `analyze` 后手动指定副歌段 `--loop-start/--loop-end`。
- >90s 的长音频自动按步长降采样做分析以控内存，再映射回原时间。


---

# 技巧③ 两首音乐衔接转场（join）

目标效果：A 曲在结尾重拍处等功率淡出，B 曲从同一时刻等功率淡入接上；交界处叠一组“先蓄势下坠、再重击落下”的转场音效，两者重音落在同一时刻，听感上像一次有设计的换歌而不是硬切。

## 信号链

1. **取段**：A 取 `[0, cut_a]`（默认 A 全曲）；B 取 `[b_start, b_start + b_len]`（可选 `--b-snap-beat` 把 `b_start` 吸附到 B 最近节拍点）。
2. **交叉衔接**：重叠窗 `xf`（默认 0.5s）内，A 末尾乘 `cos(π/2·t/xf)` 淡出，B 开头乘 `sin(π/2·t/xf)` 淡入（等功率互补，交叉点功率恒定，无响度凹坑）；B 从 `cut_a - xf` 处起播。
3. **内置 slow down 音效**：长度 `slowdown_len`（默认 2.0s），由三段合成：① 下行扫频正弦（约 900→70 Hz，指数扫频，幅度包络 `u^2.2` 渐强到末端）② 高通噪声渐强（`u^2.5`）③ 末端 45ms 的低频重音“砸落”。重音时刻在素材末尾附近（由 50ms RMS 峰值定位）。
4. **内置 hit 音效**：起始即重音：低频下潜冲击（120→38 Hz 指数下潜，幅度 4ms 起振后指数衰减）＋瞬态噪声爆点（2ms 起振、35ms 衰减）＋数条金属泛音长尾（1.15~2.3 kHz 泛音、指数衰减 ~0.9s）＋尾部 8ms 消音。重音时刻在素材起始冲击处。
5. **重音对齐**：两个音效各自用 50ms RMS 滑窗找能量峰 `accent_in_sfx`，放置起点 = `hit_at - accent_in_sfx`（`hit_at` 默认 = A 段结束点 `cut_a`），因此 slow down 的重音“砸”与 hit 的冲击“落”精确同刻；自定义 `--slowdown-file/--hit-file` 走同一套定位逻辑。
6. **叠加与收尾**：A/B 交叉结果 + slow down + hit 线性相加（音效起点为负则裁掉越界部分）；到 `--duration`（默认 A + B − xf）截断；结尾按 `--curve` 淡出 `--end-fade`（默认 1.5s）并 20ms 收口到严格 0；峰值 > 0.985 全段软限幅；`prefix_untouched_until_s` 之前的样本逐字节直通。

## 校验

- `prefix_bit_exact`：`pcm_f32le` 输出下，A 的 `[0, 音效/交叉窗起点)` 逐字节等于源；
- `accent_lands_at_s`：每个音效 `placed_start_s + accent_time_in_sfx_s` 应等于 `hit_at_s`（误差 < 5ms）；
- `step_ratio_at_xf_start` / `step_ratio_at_a_end` / `step_ratio_at_hit`：关注点最大相邻采样步进 ÷ 该点 ±0.25s 邻域步进的 99 分位。≈1 说明接缝与周围信号同量级、没有额外爆音；源素材拍点本身起音很硬时该值会 > 1（输出的跳变与对应源音符逐值一致），属正常；
- `junction_rms_db_4bins`：交界前后 ±0.5s 共 4 个 0.25s 窗口响度应连续（交叉点无凹坑/突峰）；
- `ends_in_silence` / `end_025s_rms_db` / `clipped_samples`。

## 实测（120 BPM 合成测试曲：A 8s、B 8s，A 和弦底＋每拍鼓点底，B 带琶音）

- 默认 `join songA.wav songB.wav out.wav`：输出 15.5s，`hit_at=8.0`，slow down 落点 6.0255s（重音 7.97s），hit 落点 7.97s（重音 7.97s，与 `hit_at` 8.0s 差 < 5ms 容差内取整）；`prefix_bit_exact=true`，`end_025s_rms_db=-56.9`，`peak=-1.71 dBFS`，`clipped=0`；
- 自定义音效素材（带能量峰的自制 wav）测试：`accent_lands_at_s` 均落在 `hit_at`；`--b-snap-beat` 给出 `b_bpm≈119.9` 并吸附 B 起点到拍点；
- 无音效衔接（`--no-sfx`）：t=7.5 与 t=8.0 处输出相邻采样最大步进与 A/B 源自身该处步进逐值相等（0.141 / 0.143→0.173），证实异常读数来自合成测试曲每拍起音的重启瞬变而非拼接问题。
