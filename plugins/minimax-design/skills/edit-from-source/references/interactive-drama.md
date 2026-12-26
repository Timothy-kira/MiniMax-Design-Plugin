# 互动式短剧剪辑与可选平台分发指南

互动式短剧的核心工程能力落在**剪辑时间轴、无字幕母带与帧精确门禁点**上，因此原生归属 `edit-from-source`。

> **架构铁律：严格隔离「通用互动剧剪辑核心」与「小红书小工具分发适配」**
> - 默认模式 `distribution="general"` **绝不施加** `< 10 MB` 体积硬限、离线零网络禁令或 Chrome 61 CSS 约束；
> - 仅当明确发布到小红书小工具时，才显式传入 `distribution="xiaohongshu_minitool"` 启用对应的轻量压缩与合规审计。

---

## 一、通用互动式短剧剪辑核心（`distribution="general"`，平台无关）

### 1. 无烧录字幕高画质母带

- **严禁将台词烧录进视频画面**：互动短剧的对白（含角色英文原名、`心声` 标签、中英双语排版与装饰纹样）由 HTML/CSS 浮层随 `video.currentTime` 动态驱动。
- 剪辑拼接阶段沿用 `edit-from-source` 默认 `quality_mode="high"` / `"master"` 导出干净无字幕母带，并保留独立无损混音 WAV（如有 BGM/音效混音需求）。

### 2. 帧精确切点与交互门禁对（`action="analyze_cuts"`）

每个交互节点都绑定在**一对相邻精确帧**上：
- **`arm_at`**：交互按钮渐显入场时刻（避开台词显示窗）；
- **`gate_at`（`gate_frame = cut - 1`）**：出镜镜头的**精确最后一帧**——用户未点时由 `<canvas>` 抓取该帧定格画面；
- **`jump_to`（`jump_frame = cut`）**：交互完成后切入的目标镜头**精确首帧**（既可用于线性续播，也可用于多分支跳转）。

调用 `interactive_drama_edit(action="analyze_cuts", source=<无字幕母带>, tail_sec=0.5, export_gate_frames_dir=...)` 可一次性拿到：
1. 全片真实 PTS 硬切点与候选门禁对；
2. 每个 `gate_at` 后 `TAIL_SEC`（默认 `0.5s`）的音频包络检测——`<canvas>` 定格期间视频本身会再播 `TAIL_SEC` 并由 WebAudio `linearRampToValueAtTime(0)` 平滑淡出，若该窗口内能量陡增（如误带入下一镜开头人声），工具会自动发出预警；
3. 门禁帧原画 PNG 截图，便于直接量出画面内可点击热点（如告示纸、道具）的精确百分比包围盒。

### 3. HTML 对白时码 JSON 导出（`action="export_cues"`）

复用 `extract_edit_dialogue` / `approve_dialogue_draft` / `align_edit_timeline` 产出的核准对白，调用 `interactive_drama_edit(action="export_cues", captions=..., source=<母带>)`：
- 自动按实测听感偏移：入场提前 `lead_s=0.05s`、收尾留白 `hold_s=0.35s`；
- **严格钳制在下一个镜头硬切点前 `0.02s`**，绝不让上一镜台词残留在下一镜画面里；
- 角色人名保留英文原文不音译，保留 `心声` 标记，同时返回结构化 JSON 与可直接粘贴的 `var LINES = [...]`。

### 4. 门禁关键帧锁准编码（`action="encode_media", distribution="general"`）

浏览器执行 `video.currentTime = jump_to` 时，若 `jump_to` 不是闭 GOP IDR 关键帧，移动端必须从几十帧前重解码，造成明显卡顿或闪帧。
- `encode_media` 默认将帧 `0` 与全部 `gate_jump_frames` 写入 `-force_key_frames expr:eq(n,0)+...`，HEVC 显式加 `open-gop=0` 与 `-tag:v hvc1`，H.264 显式加 BT.709 与 `+faststart`，并自动逐帧复核 `gate_keyframes_verified: true`。
- 通用 Web / PWA / App 分发不受 10 MB 限制，可保持高码率或分段流式加载。

---

## 二、可选分发适配：小红书小工具（`distribution="xiaohongshu_minitool"`）

> **仅在明确面向小红书小工具分发时启用**，通过显式传 `distribution="xiaohongshu_minitool"` 触发，绝不影响其他平台的互动剧输出。

### 1. 四层画质优先的 `< 10 MB` 压缩体系（`action="optimize_package"`）

1. **优先从干净母带 + 无损 WAV 一次直出（杜绝二次重压代际损耗与 SAO 糊化）**：
   - **移动端低延迟画质优先 2-pass HEVC 路线（`codec="hevc", two_pass=True, quality_first=True`，默认推荐）**：原生分辨率 `yuv420p` 8-bit **`-profile:v main -tag:v hvc1`** + **`open-gop=0:keyint=72:min-keyint=10:bframes=2:b-adapt=2:b-pyramid=0:ref=3:rc-lookahead=32:sao=0:strong-intra-smoothing=0:deblock=-1,-1:aq-strength=0.9:psy-rd=2.0:psy-rdoq=1.5:rdoq-level=2:qcomp=0.65:colorprim=bt709:transfer=bt709:colormatrix=bt709:range=limited`**，并锁定全部门禁跳转帧为闭 GOP IDR 关键帧；将解码缓存 DPB 压至 `4`、重排帧压至 `1`、GOP 控在 `3s` 内且在 SPS VUI 显式写入 BT.709，消除移动端硬解冲刷卡死与重排音画滞后，同时保留 `>99.8%` VMAF（较默认 `sao=1` + 二次重压提升 **VMAF +2.4 ~ +3.2**）；
   - **H.264 全端兜底路线（`codec="h264"`）**：原生分辨率 `libx264 -preset veryslow -crf 26 -x264-params aq-mode=1:...`（100% 兼容老旧 Android Chrome 61 WebView）；
   - **音频默认不降质压缩**：已有高质量立体声音轨支持 `audio_copy=True` 零重编码流复制；多段母带拼接时先拼无损 WAV 再单次输出 48 kHz 立体声 `AAC-LC 128–160 kbps`（消除多段 AAC 拼接累积音画漂移）；
   - **避免反效果手段**：不要降分辨率、不要对压过的成品做二次重压、不要在移动端 HEVC 中盲目拉高 `bframes=8:ref=5:keyint=240`、不要开启默认 `sao=1`（中低码率下会涂抹毛发与皮肤细节）、不要用 `hqdn3d`。
2. **按 CSS 字重精确字体子集化（含 JS 动态文案零漏字，100% 像素一致）**：
   - 用词法解析剔除 JS/CSS 注释，采集 HTML DOM 真实渲染文本并支持通过 `extra_chars_by_weight` 补全全部 JS 运行期动态注入字符，按 CSS `font-weight`（`400 / 500 / 600`）与 `unicode-range` 分别子集化，自动删除零使用字重字体及其 `@font-face` 声明，校验 0 缺字。
3. **防真机卡死、杜绝音画不同步与旋转容器排版铁律**：
   - **绝不对 `<video>` 调用 `AudioContext.createMediaElementSource()`**：WebAudio 接管视频音轨会绕开移动端 OS 原生 MediaCodec/AudioTrack/AVPlayer 的音画锁相与蓝牙延时补偿（造成 150–450 ms 音画漂移及异步 `resume()` 跳顿）；WebAudio 仅用于合成按钮点击音效，门禁音量渐隐/渐入在 `video.volume` 可写端（Android/桌面）用原生 `rAF` 坡度驱动，iOS 只读端直接用静态定帧图 + 原生 `pause()` 零漂移停住；
   - **绝不在移动端运行期动态切换 `video.playbackRate`**：需要局部慢放（如特写 `0.85x`、台词 `0.9x`）时，必须在出片阶段通过整数帧映射 + 带缓冲 WSOLA `atempo` 与 `5ms` 余弦交叉淡入淡出**预烘焙进母带**，运行期全程恒定 `1.0x`，从根源杜绝移动端硬解冲刷回滚至上一个 IDR 关键帧卡死与音频变速漂移；
   - **单一权威播放时钟（严禁 `rVFC` 与 `rAF` 双时钟并跑）**：`requestVideoFrameCallback(metadata.mediaTime)` 活跃时（最近回调 `<= 150ms`）由其独占驱动门禁与台词，`rAF` `tick()` 仅在无该 API 或超 `150ms` 无回调时兜底，绝不让两套时钟并发写同一状态机；
   - **门禁定格零黑屏/零闪烁**：优先随包预载各门禁静态定帧 WebP 图，定格画布 `#hold` 启动时固定分辨率并常驻 GPU 层（用 `opacity/visibility` 切换而非 `display:none/block`，运行中绝不改 `width/height`）；恢复播放时先取消未到点的 `holdTimer` 并在 `seeked` 后等 1 帧真实呈现（`requestVideoFrameCallback` / 双 `rAF`）再撤定格层；不在播放一段 HEVC 时后台并发 `play()` 另一段 HEVC 争抢硬解；
   - **无门禁连续段必须合为单流**：相邻两段之间若**没有交互门禁、也没有黑场/特效转场且 BGM 连续**，务必从无损 WAV 与母带合并为**单条 MP4** 并在硬切帧锁定闭 GOP IDR 关键帧，绝不在手机端 WebView 通过切换两个 `<video>` 硬切（跨 `<video>` 会引入 AAC priming 静音垫片与解码管线冷启动停顿，导致音乐与画面同时断一下）；
   - **旋转竖屏容器（`rotate(90deg)`）严禁原生 `overflow-y: auto` + `-webkit-overflow-scrolling: touch`**：手机端 WebView 会将旋转滚动层裁成半边黑屏且触控轴错乱成左右滑动。片尾「故事设定 / 版权信息」等子页应改以短边高度变量 `--uh` 做一屏完整居中排版，极端矮屏由旋转感知纵向拖拽（`X` 轴恒锁 `0`）兜底，`applyLayout()` 对旋转类名与 CSS 变量做幂等缓存避免 `resize` 抖动闪烁。
4. **静态图优化、文本精简与智能 ZIP 封装**：
   - 灯箱/道具高清大图按移动端横屏 `@3x` Retina 上限（`paper_max_height=1200, paper_quality=82`）直出 `method=6` WebP；HTML/CSS/JS/JSON 安全去注释精简；
   - `.mp4` / `.woff2` / `.webp` / `.jpg` / `.png` 走 **`ZIP_STORED`**，`.html` / `.js` / `.css` / `.json` 走 **`ZIP_DEFLATED level=9`**。

### 2. 发布前小红书合规体检（`action="audit_package", distribution="xiaohongshu_minitool"`）

一次核验 5 项红线：
1. 整包严格 `< 10 MB`；
2. 100% 离线零禁用 API（无 `fetch`/`XMLHttpRequest`/`WebSocket`/`Worker`/`eval`/`requestFullscreen`/`serviceWorker`/`http(s)://`）；
3. Chrome 61 CSS 兼容（无独立 `inset:` 属性与 flex `gap:` 属性）；
4. 视频 `yuv420p`、HEVC 带 `hvc1`、`+faststart` 且全部 `jump_to` 门禁点均为关键帧；
5. 全部渲染文字在随包 `.woff2` 字体中 0 缺字。
