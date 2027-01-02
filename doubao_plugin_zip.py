"""Build and validate a Doubao Work personal plugin ZIP package using Python stdlib only."""

from __future__ import annotations

import hashlib
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import struct
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


PLUGIN_NAME = "minimax-design"
SCHEMA_URL = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
PLUGIN_DESCRIPTION = (
    "MiniMax Design 短剧与视频全流程创作技能包：内置原生 Studio Vault 知识图谱/音效/类 Git 成片账本，"
    "覆盖角色检索与换装、剧本分镜、运镜微表情、截拳道打斗、视觉无损本地剪辑、离线音频分轨与 H3／Colab 工作流。"
)
PLUGIN_DISPLAY_NAME = {
    "zh": "MiniMax Design",
    "en": "MiniMax Design",
}
PLUGIN_DISPLAY_DESCRIPTION = {
    "zh": (
        "短剧与视频全流程创作插件包，内置 20 项技能（含总控入口、独立 Studio Vault 素材资产/关系图谱/跨剧复用、"
        "短剧剧本创作与改稿、角色换装三视图与局部微调、电影感运镜与机位设计（5 维空间路径 + 6 种空间构图 + 10 家族 19 种电影感运镜技法与模型降级替代 + 白模预演）、"
        "迪士尼动画十二原则导演、Seedance 2.5 分镜优化、分时微表情复核、分镜拆段、"
        "逐段分镜续写与垫图/声纹自动推荐、截拳道打斗编排、视觉无损本地剪辑/开放式 SFX-BGM 库/互动式短剧剪点与可选小红书分发打包、"
        "音乐/音效高级剪辑（结尾淡出与余音拖尾 / 节拍对齐延长 / 换歌衔接转场 / J-Cut·L-Cut 声画错位 / 声音设计三作用）、"
        "电影感转场技法库（要不要转场的判断层 + 四层选型 + 30 张技法卡与 8 个分屏变体）、"
        "本地人声分离与去/换 BGM、拼豆图纸、纯化 MiniMax H3 提示词规范与链接 Colab 云端 ComfyUI 工作流）"
    ),
    "en": (
        "MiniMax Design video and short-drama creation plugin bundle with 20 skills and native "
        "Studio Vault knowledge graph, short-drama scriptwriting, cinematic camera-movement technique library & GPU blockout, "
        "Disney animation director, audio-transition music/SFX advanced editing, cinematic transition technique library, open editing SFX/BGM library, Git-like deliverable ledger, "
        "continuation anchor/voice recommender, visually lossless local & interactive short-drama editing, "
        "and Colab ComfyUI compute."
    ),
}

SKILL_META: dict[str, dict[str, object]] = {
    "minimax-design": {
        "display_name": "MiniMax Design 总控",
        "display_description": "短剧与视频创作总入口：串联 Studio Vault 素材与关系检索、剧本分镜、运镜微表情、原片与互动式短剧剪辑及 Colab 云端 ComfyUI 生成。",
    },
    "studio-vault": {
        "display_name": "Studio Vault 素材与关系图谱",
        "display_description": "模型无关的本地素材资产创建、不可变版本血缘、多对人物/场景关系图谱、跨剧本毫秒检索复用、类 Git 提示词绑定与跨窗口状态机。",
    },
    "cinematic-transitions": {
        "display_name": "电影感转场技法库",
        "display_description": "转场选型与描述：先判断这一刀该不该用转场（三问过不去就用硬切），再按「无痕链接 / 速度节奏与形变 / 遮蔽与光影 / 结构与合成」四层选技法。30 张技法卡，每卡给出原理、适用条件、可直接复制的中文提示词片段与幅度控制，并挂真实案例；分屏类含 8 个变体。",
    },
    "audio-transition": {
        "display_name": "音乐/音效高级剪辑技能",
        "display_description": "五项能力合一：① 音乐结尾平滑淡出（混响＋延迟回声余音拖尾或纯曲线）；② 音乐比画面短时按节拍对齐循环延长；③ 两首音乐衔接（A 淡出 B 淡入＋重音对齐的 slow down / hit 转场音效）；④ J-Cut / L-Cut 声画错位剪辑方法论；⑤ 声音设计三作用与四层声音结构（真实感 / 强化信息 / 想象空间）。区间外原声逐字节保留，视频画质零损失。",
    },
    "audio-separation": {
        "display_name": "本地人声/特效声分离与去人声/去换 BGM",
        "display_description": "本地离线执行人声、独立特效声（SFX）与纯背景音乐无损分轨，区间去背景音乐（保留音效）、区间去人声（保留环境音/BGM）、流式混入新 BGM 与视频零重编码无损回填。",
    },
    "script-writing": {
        "display_name": "短剧剧本创作与改稿",
        "display_description": "用于短剧灵感讨论、写剧本与改剧本，结合 Studio Vault 人物关系图谱与跨窗口成片核对，衔接 Markdown 剧本成稿、最小修订、版本快照与下游场景/分镜设计。",
    },
    "animation-director": {
        "display_name": "迪士尼动画导演",
        "display_description": "收集场景图、角色图与情节描述，分析角色动势与弹性，以经典动画十二原则设计表演并匹配电影分镜运镜节奏，输出 4–30 秒完整提示词单元。",
    },
    "camera-movement": {
        "display_name": "电影感运镜与机位设计",
        "display_description": "整合 5 维空间路径语法、多镜轴线连续性、6 种双人/空间构图、10 家族 19 种电影感运镜技法（焦段感/帧率感/谁在动/模型降级写法）、跨平台白模预演与 Studio Vault 版本绑定。",
    },
    "design-character-lookup": {
        "display_name": "角色换装与从 0 建档",
        "display_description": "严格分流两类角色资产任务：① 已有角色母版核查、整套换装三视图（整图一次生成不拆裁旧大头照）与本地打码归档；② 无母版新角色从 0 建档（1:1 人脸原图直用/最小改动 → 三视图 → 本地 Pillow 无损合图）。",
    },
    "edit-from-source": {
        "display_name": "本地高画质与互动短剧剪辑",
        "display_description": "视觉无损高画质本地剪辑（含 VLM 分页直读检视 inspect_edit_media、默认同步原声与异分辨率适配及单段缓存的 assemble_edit_video）、互动式短剧无字幕门禁剪点与 HTML 对白时码、开放式 SFX/BGM 音效库、双语字幕与类 Git 成片账本。",
    },
    "fuse-bead-pattern": {
        "description": (
            "Turn photos, character art, sprites, or reference images into buildable fuse-bead "
            "patterns (拼豆、拼豆图纸、熔珠、Perler/Hama charts). Simplify realistic subjects to "
            "chibi cutouts when needed, then generate grids, palette counts, and previews locally."
        ),
        "display_name": "拼豆图纸生成",
        "display_description": "把照片、角色立绘或参考图转成可实际拼搭的拼豆网格图纸、色号清单和成品预览图。",
    },
    "higgsfield-fight-scene": {
        "description": (
            "Jeet Kune Do (JKD) fight choreographer for video/image prompts "
            "(截拳道／李小龙风格打斗、近身搏击、截击编排). Breaks combat into timed beats: "
            "bai-jong stance, straight lead, stop-hit, low-line kicks, trapping, and broken rhythm; "
            "also supports JKD material ingest."
        ),
        "display_name": "截拳道打斗编排",
        "display_description": "为视频与分镜提示词编排截拳道风格近身格斗，拆解节奏、招式目标与受击反馈，并支持武打资料收录。",
    },
    "micro-expression-video-generator": {
        "display_name": "分时微表情与表演复核",
        "display_description": "根据角色图、分镜或情绪线索设计分时微表情，并在分镜提示词成稿后进行人物表演复核与最小改动建议。",
    },
    "minimax-design-colab": {
        "display_name": "链接 Colab 云端算力 ComfyUI",
        "display_description": "链接 Google Colab 云端算力运行 ComfyUI（原生 MiniMax H3 与模块化自定义模型卡）视频工作流，承接 Studio Vault 引用与绑定清单并自动回收算力。",
    },
    "minimax-h3-design": {
        "display_name": "MiniMax H3 提示词规范",
        "display_description": "依据 MiniMax H3 官方手册编写制作简报、三段式多模态提示词与分镜，核对时长/画幅/参考槽位限制与微表情自检（不含本地资产库或 Colab 调度）。",
    },
    "partial-wardrobe": {
        "display_name": "局部造型微调",
        "display_description": "在已确认的角色造型上微调裤装、鞋履或局部配饰，按大头像实际取景界定改动范围。",
    },
    "sd25-pe": {
        "display_name": "Seedance 2.5 分镜提示词优化",
        "display_description": "面向 Seedance 2.5 及通用视频模型的文生视频、多图参考、关键帧、分镜与音视频编辑提示词优化。",
        "extra_metadata": {"skill_version": "0.1.1", "owner": "seedance"},
    },
    "split-video-draft": {
        "display_name": "分镜拆段与同步修订",
        "display_description": "把完整分镜按目标时长拆成独立可生成段落，并根据试拍反馈同步最小修改母稿与分段稿。",
    },
    "continue-video-prompt": {
        "display_name": "分镜续写与垫图推荐",
        "display_description": "逐段续写下一段视频分镜时，自动推荐衔接垫图、当前造型图、延续道具/场景与已有声纹/音色参考（含文字声线描述），并以无跨段记忆视角保持正文干净。",
    },
    "star-entrance": {
        "display_name": "人物出场运镜设计",
        "display_description": "设计主角或重要角色亮相时的揭示时机、旁观者反应镜头与人物行进动线衔接。",
    },
}

MAX_ZIP_BYTES = 16 * 1024 * 1024
MAX_ZIP_ENTRIES = 1024
MAX_ICON_BYTES = 500 * 1024
TEXT_SUFFIXES = {".md", ".py", ".txt", ".json", ".yaml", ".yml", ".csv", ".sh"}
STANDARD_SKILL_SUBDIRS = {"references", "scripts", "assets"}
EXCLUDED_SKILL_FILES = {"agents/openai.yaml", "meta.yaml"}
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
SKILL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
PLUGIN_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


def _unquote_yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            return value[1:-1]
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def parse_skill_markdown(text: str, *, fallback_name: str = "") -> tuple[dict[str, str], str]:
    """Parse top-level name/description from SKILL.md YAML frontmatter using stdlib only."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.startswith("\ufeff"):
        normalized = normalized[1:]
    if not normalized.startswith("---\n"):
        body = normalized.lstrip("\n")
        first_line = next((line.strip("# ").strip() for line in body.splitlines() if line.strip()), "")
        return {"name": fallback_name, "description": first_line or fallback_name}, body
    parts = normalized.split("\n---\n", 1)
    if len(parts) != 2:
        raise ValueError(f"Malformed YAML frontmatter in skill '{fallback_name}'")
    fm_lines = parts[0][4:].splitlines()
    body = parts[1].lstrip("\n")
    fields: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        if not line or line.startswith((" ", "\t", "#")):
            i += 1
            continue
        match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not match:
            i += 1
            continue
        key, rest = match.group(1), match.group(2).strip()
        if rest in {"|", "|-", "|+", ">", ">-", ">+"}:
            block: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if nxt == "" or nxt.startswith((" ", "\t")):
                    block.append(nxt.strip())
                    i += 1
                else:
                    break
            fields[key] = " ".join(part for part in block if part).strip()
            continue
        fields[key] = _unquote_yaml_scalar(rest)
        i += 1
    if fallback_name and not fields.get("name"):
        fields["name"] = fallback_name
    return fields, body


def _truncate_description(text: str, limit: int = 300) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def render_doubao_skill_md(skill_name: str, raw_text: str) -> bytes:
    fields, body = parse_skill_markdown(raw_text, fallback_name=skill_name)
    cfg = SKILL_META.get(skill_name, {})
    raw_desc = str(cfg.get("description") or fields.get("description") or skill_name)
    description = _truncate_description(raw_desc, 300)
    display_name = str(cfg.get("display_name") or skill_name).strip()[:128]
    display_description = str(cfg.get("display_description") or description).strip()[:1024]

    metadata: dict[str, str] = {
        "display_name": display_name,
        "display_description": display_description,
    }
    extra = cfg.get("extra_metadata")
    if isinstance(extra, dict):
        for k, v in extra.items():
            metadata[str(k)] = str(v)

    lines = [
        "---",
        f"name: {skill_name}",
        f"description: {json.dumps(description, ensure_ascii=False)}",
        "metadata:",
    ]
    for k, v in metadata.items():
        lines.append(f"  {k}: {json.dumps(v, ensure_ascii=False)}")
    lines.append("---")
    lines.append("")
    normalized_body = body.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"
    return ("\n".join(lines) + normalized_body).encode("utf-8")


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def _load_icon_512(root: Path, release_files: dict[str, bytes] | None = None) -> bytes | None:
    prebuilt = root / "integrations/doubao/icon-512.png"
    if prebuilt.is_file():
        data = prebuilt.read_bytes()
        dims = _png_dimensions(data)
        if dims != (512, 512) or len(data) > MAX_ICON_BYTES:
            raise ValueError(f"Invalid Doubao icon {prebuilt}: dims={dims}, bytes={len(data)}")
        return data
    raw_icon = None
    if release_files and "design-icon.png" in release_files:
        raw_icon = release_files["design-icon.png"]
    else:
        fallback = root / "plugins/minimax-design/design-icon.png"
        if fallback.is_file():
            raw_icon = fallback.read_bytes()
    if raw_icon is None:
        return None
    dims = _png_dimensions(raw_icon)
    if dims == (512, 512) and len(raw_icon) <= MAX_ICON_BYTES:
        return raw_icon
    try:
        from PIL import Image
    except ImportError:
        return None
    with Image.open(BytesIO(raw_icon)) as image:
        resized = image.convert("RGBA").resize((512, 512), Image.Resampling.LANCZOS)
        buf = BytesIO()
        resized.save(buf, format="PNG", optimize=True)
        return buf.getvalue()


def _normalize_text_bytes(rel_posix: str, data: bytes) -> bytes:
    suffix = PurePosixPath(rel_posix).suffix.lower()
    if suffix not in TEXT_SUFFIXES:
        return data
    text = data.decode("utf-8")
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def build_doubao_plugin_zip_bytes(
    root: Path,
    release_files: dict[str, bytes] | None = None,
    *,
    require_icon: bool = False,
) -> bytes:
    """Build a Doubao Work personal plugin ZIP archive as deterministic bytes."""
    if release_files is None:
        from install_hosts import PLUGIN, read_package

        release_files = read_package(root / PLUGIN)

    icon_bytes = _load_icon_512(root, release_files)
    if require_icon and icon_bytes is None:
        raise ValueError("Missing 512x512 Doubao plugin icon (integrations/doubao/icon-512.png)")

    doubao_ext: dict[str, object] = {
        "displayName": PLUGIN_DISPLAY_NAME,
        "displayDescription": PLUGIN_DISPLAY_DESCRIPTION,
    }
    entries: dict[str, bytes] = {}
    if icon_bytes is not None:
        doubao_ext["icon"] = "./com.doubao/assets/icon.png"
        doubao_ext["chatIcon"] = "./com.doubao/assets/icon.png"
        entries["com.doubao/assets/icon.png"] = icon_bytes

    plugin_manifest = {
        "$schema": SCHEMA_URL,
        "name": PLUGIN_NAME,
        "description": PLUGIN_DESCRIPTION,
        "extensions": {
            "com.doubao": doubao_ext,
        },
    }
    entries["plugin.json"] = (json.dumps(plugin_manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    # Entry skill (integrations/doubao/minimax-design/SKILL.md)
    entry_skill_path = root / "integrations/doubao/minimax-design/SKILL.md"
    if entry_skill_path.is_file():
        entries["skills/minimax-design/SKILL.md"] = render_doubao_skill_md(
            "minimax-design",
            entry_skill_path.read_text(encoding="utf-8"),
        )

    # All workflow skills from plugins/minimax-design/skills/<name>/
    skill_files = {
        name.removeprefix("skills/"): data
        for name, data in release_files.items()
        if name.startswith("skills/")
    }
    skill_names = sorted({PurePosixPath(rel).parts[0] for rel in skill_files})
    for skill_name in skill_names:
        skill_md_key = f"{skill_name}/SKILL.md"
        if skill_md_key not in skill_files:
            continue
        entries[f"skills/{skill_name}/SKILL.md"] = render_doubao_skill_md(
            skill_name,
            skill_files[skill_md_key].decode("utf-8"),
        )
        prefix = f"{skill_name}/"
        for rel in sorted(skill_files):
            if not rel.startswith(prefix) or rel == skill_md_key:
                continue
            subrel = rel.removeprefix(prefix)
            parts = PurePosixPath(subrel).parts
            if "__pycache__" in parts or ".DS_Store" in parts or subrel.endswith((".pyc", ".pyo")):
                continue
            if subrel in EXCLUDED_SKILL_FILES:
                continue
            if parts[0] not in STANDARD_SKILL_SUBDIRS:
                continue
            entries[f"skills/{skill_name}/{subrel}"] = _normalize_text_bytes(subrel, skill_files[rel])

    buf = BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED, compresslevel=9) as zf:
        for arcname in sorted(entries):
            info = ZipInfo(arcname, date_time=FIXED_ZIP_TIME)
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, entries[arcname])
    payload = buf.getvalue()
    validate_doubao_plugin_zip_bytes(payload)
    return payload


def validate_doubao_plugin_zip_bytes(data: bytes) -> dict[str, object]:
    """Validate Doubao Work personal plugin ZIP against official package rules."""
    if len(data) > MAX_ZIP_BYTES:
        raise ValueError(f"Doubao plugin ZIP exceeds 16 MiB: {len(data)}")
    with ZipFile(BytesIO(data), "r") as zf:
        corrupt = zf.testzip()
        if corrupt is not None:
            raise ValueError(f"Corrupt ZIP entry: {corrupt}")
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(f"Too many ZIP entries (max 1024): {len(infos)}")
        uncompressed = sum(item.file_size for item in infos)
        if uncompressed > MAX_ZIP_BYTES:
            raise ValueError(f"Uncompressed size exceeds 16 MiB: {uncompressed}")
        names = [item.filename for item in infos]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate ZIP entries")
        for name in names:
            if "\\" in name or name.startswith("/") or ".." in name.split("/"):
                raise ValueError(f"Unsafe ZIP entry path: {name}")
            if name in {"project.json", "mcp.json"} or name.startswith((".git/", ".agents/", ".dbx/")):
                raise ValueError(f"Disallowed ZIP entry: {name}")
        if "plugin.json" not in names:
            raise ValueError("Missing root plugin.json")
        pj = json.loads(zf.read("plugin.json").decode("utf-8"))
        pname = pj.get("name", "")
        if not isinstance(pname, str) or not (1 <= len(pname) <= 64) or not PLUGIN_NAME_RE.fullmatch(pname):
            raise ValueError(f"Invalid plugin name: {pname!r}")
        if "--" in pname or ".." in pname:
            raise ValueError(f"Invalid plugin name punctuation: {pname!r}")
        pdesc = pj.get("description", "")
        if not isinstance(pdesc, str) or not (0 < len(pdesc.strip()) <= 300):
            raise ValueError(f"Invalid plugin description length: {len(str(pdesc))}")
        ext = pj.get("extensions", {}).get("com.doubao", {})
        for icon_field in ("icon", "chatIcon"):
            rel_icon = ext.get(icon_field)
            if rel_icon is not None:
                if not isinstance(rel_icon, str) or not rel_icon.startswith("./"):
                    raise ValueError(f"Invalid {icon_field}: {rel_icon!r}")
                arc = rel_icon[2:]
                if arc not in names:
                    raise ValueError(f"Missing icon entry: {arc}")
                icon_bytes = zf.read(arc)
                if len(icon_bytes) > MAX_ICON_BYTES:
                    raise ValueError(f"Icon exceeds 500 KB: {len(icon_bytes)}")
                dims = _png_dimensions(icon_bytes)
                if dims != (512, 512):
                    raise ValueError(f"Icon must be 512x512 PNG, got {dims}")

        skill_mds = sorted(n for n in names if re.fullmatch(r"skills/[^/]+/SKILL\.md", n))
        if not skill_mds:
            raise ValueError("Doubao plugin ZIP must contain at least one skill")
        for smd in skill_mds:
            dirname = smd.split("/")[1]
            if not (1 <= len(dirname) <= 64) or not SKILL_NAME_RE.fullmatch(dirname) or "--" in dirname:
                raise ValueError(f"Invalid skill directory name: {dirname!r}")
            raw = zf.read(smd).decode("utf-8")
            if raw.startswith("\ufeff"):
                raise ValueError(f"UTF-8 BOM not allowed in {smd}")
            fields, body = parse_skill_markdown(raw, fallback_name="")
            if fields.get("name") != dirname:
                raise ValueError(f"Skill name mismatch in {smd}: {fields.get('name')!r}")
            desc = fields.get("description", "")
            if not (0 < len(desc.strip()) <= 300):
                raise ValueError(f"Invalid skill description length in {smd}: {len(desc)}")
            if "display_name:" not in raw or "display_description:" not in raw:
                raise ValueError(f"Missing display metadata in {smd}")
            if not body.strip():
                raise ValueError(f"Empty skill body in {smd}")

    return {
        "entries": len(infos),
        "skills": [n.split("/")[1] for n in skill_mds],
        "zip_bytes": len(data),
        "uncompressed_bytes": uncompressed,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def write_doubao_plugin_zip(
    root: Path,
    output_path: Path,
    release_files: dict[str, bytes] | None = None,
    *,
    require_icon: bool = False,
) -> dict[str, object]:
    payload = build_doubao_plugin_zip_bytes(root, release_files, require_icon=require_icon)
    summary = validate_doubao_plugin_zip_bytes(payload)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(payload)
    return {"path": str(output_path.resolve()), **summary}
