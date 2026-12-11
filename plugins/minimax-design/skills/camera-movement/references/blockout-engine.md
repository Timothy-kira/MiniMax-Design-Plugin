# 高速白模预演引擎与全流程指南

本插件在 `scripts/` 下内置了跨平台（Windows / macOS Apple M 系列 / Linux）高速白模预演库：

- `scripts/blockout_primitives.py`：3D 数学与缓动插值（`vec`、`blend`、`phase`、`ease`、`ramp`、`track`、`scalar_track`、`hermite`、`look_yaw`、`basis_of`、`mkpose`、`mixpose`、`posetrack`）、GPU 实例化构建器 `SceneBuilder`（`box`、`unlit_box`、`ball`、`cyl`、`taper`、`link`、`boxes_batch`、`poly`、`hoop`、`actor`）。
- `scripts/blockout_engine.py`：OpenGL 3.3 Core 双通道渲染器 `FastBlockoutRenderer`（静态 VBO 一次上传 + 4 基元 GPU 实例化 + GPU 屏幕空间多点辉光 + GPU 翻转 Y 轴 + 可选 GPU 景深 + 3D→2D 构图与深度遮挡诊断）、缓存式 HUD/字幕/小地图（`CachedHUD`、`CachedMinimap`）、一步直出联络表（`render_contact_sheet`）、异步多线程视频编码与按镜头增量缓存无损拼接（`render_video`）、并行参考图联络表打包（`pack-images`）以及中间产物自动清理（`clean`）。

## 核心原则

1. **直接复用内置引擎，不再从历史项目拷贝基座或重写渲染/拼图样板。** 新白模脚本只写场景布局、角色站位、机位函数与镜头表，导入相对同技能目录下的 `scripts/blockout_primitives.py` 与 `scripts/blockout_engine.py`。
2. **检查帧一步直出单张 `≤ 1800px` JPEG 联络表，不再落盘一堆 PNG 或手写 `montage.py`。** 调用 `render_contact_sheet(..., out_path=".blockout_check.jpg", max_side=1800)`，单次读图即可看清全部关键拍，同时获取 `framing` 构图与深度遮挡 JSON 诊断（`in_frame`、`margin_pct`、`occluded`），首轮就定位遮挡与出画问题。
3. **成片导出启用按镜头增量缓存与边渲边取验证图。** 调用 `render_video(..., shots=SHOTS, check_times=CHECKS, contact_path=..., shot_signature_fn=...)`：
   - 渲染帧的同时在内存中抓取验证联络表（不再渲染完再用 OpenCV 反解 MP4）。
   - 局部修改某个镜头时，自动对比每镜签名，仅重渲变更镜头，其余未改镜头经参数核验后以 FFmpeg `-f concat -c copy` 毫秒级无损拼接；无法安全拼接时自动回退整段重渲。
4. **验证通过后自动清理白模中间产物。** `render_video(..., auto_clean_intermediates=True)` 默认自动清理过程草稿联络表、临时渲染文件与旧版 `检查帧/`；确认成片交付后，执行 `blockout_engine.py clean <白模目录>`（或 `finalize=True`）清理 `.blockout_cache/` 与核对用联络表，仅保留成片 `*.mp4`、白模脚本 `*.py` 与提示词/素材绑定文件。

## 最小接入示例

```python
from pathlib import Path
import hashlib
import numpy as np
import blockout_primitives as bp
import blockout_engine as be

ren = be.FastBlockoutRenderer(1280, 720)
hud = be.CachedHUD(1280, 720)
mm = be.CachedMinimap(224, 252, scale=22.0)

# 1. 静态布景只建一次并上传 GPU（之后每帧 0 ms 开销）
static_sb = bp.SceneBuilder(ren.groups)
static_sb.box((0, 0, -0.1), (4.0, 4.0, 0.1), (0.28, 0.26, 0.24))
ren.set_static(static_sb)

# 2. 动态物件（角色/粒子/烛火）复用同一个 SceneBuilder（GPU 实例化）
dyn_sb = bp.SceneBuilder(ren.groups)

def render_frame(t: float, *, with_telemetry: bool = False):
    dyn_sb.clear()
    bp.actor(dyn_sb, (-1.8, 0.6, 0.0), 0.0, POSE, PALETTE, name="lead")
    eye, tgt, fov = camera_at(t)
    glows = (be.GlowSpec((-1.4, 0.6, 1.1), strength=0.5),)
    frame = ren.render(dyn_sb, eye, tgt, fov, light_state={"room": (0.7, 0.6, 0.5), "flame": 1.0}, glows=glows)
    tele = ren.inspect_landmarks(dyn_sb.landmarks) if with_telemetry else None
    hud.composite(frame, "第一场", t, 30.0, shot_label_at(t), subtitle_at(t))
    mm.composite(frame, eye, tgt, fov, [("L", (-1.8, 0.6), (220, 90, 90))])
    return (frame, tele) if with_telemetry else frame

# 3. 试看构图：单张 <= 1800px 联络表 + 构图遮挡 JSON（不落盘零散 PNG）
be.render_contact_sheet(lambda t: render_frame(t, with_telemetry=True), [0.5, 4.0, 8.0], out_dir / ".blockout_check.jpg")

# 4. 正式出片：按镜头增量缓存 + 边渲边出验证图 + 自动清草稿
be.render_video(
    render_frame,
    out_dir / "第一场_白模预演.mp4",
    width=1280, height=720, fps=24, duration=30.0,
    shots=SHOTS,
    check_times=[0.5, 4.0, 8.0, 15.0, 22.0, 28.0],
    contact_path=out_dir / "第一场_白模镜头检查.jpg",
    shot_signature_fn=shot_sig,
)
```

## 常用命令行工具

```powershell
# 核对本机 OpenGL 3.3 Core、中文字体、FFmpeg 与最优编码器
python -X utf8 -B "<skill_dir>/scripts/blockout_engine.py" probe-env

# 多线程将多张参考图打包为 1 张 <= 1800px 带标签联络表（1 次读图看完，免手写拼图脚本）
python -X utf8 -B "<skill_dir>/scripts/blockout_engine.py" pack-images --out ".asset_check.jpg" --cols 3 "角色A|/path/a.jpg" "场景|/path/b.png"

# 成片核对完毕后自动清理白模中间产物（保留 *.mp4 / *.py / *.md / *.assets.json）
python -X utf8 -B "<skill_dir>/scripts/blockout_engine.py" clean "<白模目录或剧集目录>"
```
