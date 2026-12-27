# -*- coding: utf-8 -*-
"""Automatic next-segment anchor/voice recommender and flexible advisory continuity check.

Pure Python standard library (zero external dependencies, zero project- or genre-specific
wordlists). Works across all hosts via ``prompt_asset_bindings(action="recommend" | "audit")``
and attaches lightweight, non-blocking ``advisory_notes`` when binding prompt Markdown files.
"""

from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path
import re
import unicodedata
from typing import Any

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".avif"}
AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"}

# Generic structural metadata / filename cues (never project- or genre-specific).
VOICEPRINT_IMAGE_CATEGORIES = frozenset({"voiceprint", "voice", "声纹", "声纹图", "音色"})
VOICE_AUDIO_CATEGORIES = frozenset({"voiceprint", "voice", "声纹", "音色", "声音参考"})
ANCHOR_CATEGORIES = frozenset({"垫图", "anchor", "continuity", "keyframe", "frame", "衔接垫图"})
CHARACTER_CATEGORIES = frozenset({
    "character", "character_sheet", "character_group", "角色", "角色设定", "角色群像参考", "造型", "人物",
})
SCENE_PROP_CATEGORIES = frozenset({
    "scene", "prop", "reference", "场景", "道具", "环境", "空景", "垫图", "角色群像参考",
})
NON_VOICE_AUDIO_ROLES = frozenset({"sfx", "bgm", "ambience"})

VOICEPRINT_IMAGE_NAME_RE = re.compile(r"(声纹|voiceprint)", re.I)
VOICE_AUDIO_NAME_RE = re.compile(r"(声纹|声音参考|音色|配音参考|voiceprint|voice_ref|voice)", re.I)
ANCHOR_NAME_RE = re.compile(r"(最后一帧|尾帧|首帧|垫图|截取|截帧|last[_ -]?frame|keyframe|anchor)", re.I)
CHARACTER_SHEET_NAME_RE = re.compile(r"(角色参考|设定图|三视图|正面打码|正背双视图|双视图|头像|定妆|造型|服装|穿搭|立绘|turnaround|portrait|character)", re.I)

VOICE_TEXT_ATTR_KEYS = (
    "voice_description", "voice_notes", "voice_profile", "voice_style", "timbre", "voice",
    "声线", "声线描述", "音色", "音色描述", "声音描述",
)

# Generic prompt-structure patterns (project-agnostic).
PROMPT_BODY_MARKERS = (
    re.compile(r"(?m)^#{1,6}\s*(?:完整\s*Prompt|Prompt\s*正文|可复制提示词|完整提示词)[^\n]*\n"),
)
EXTENSION_MODE_RE = re.compile(r"@视频\d+[^\n。]{0,24}(?:延长|续写|extend)|(?:向后|向前)延长\s*@视频\d+", re.I)
STANDALONE_NEG_SECTION_RE = re.compile(
    r"(?m)^[ \t]*(?:【\s*(?:负面约束|负面提示词|负向约束|禁止事项|禁用项)\s*】|#{1,6}\s*(?:负面约束|负面提示词|负向约束|禁止事项))\s*$"
)
ROLE_LINE_RE = re.compile(r"^[ \t]*(?:[-*][ \t]+|\|[ \t]*)?(?:\*\*)?@(?:图片|视频|音频)\d+(?:\*\*)?")
NEG_CLAUSE_RE = re.compile(
    r"(?:不出现|不再出现|不得出现|绝不出现|不出场|不添加|没有|严禁出现|严禁|禁止出现|不得|不穿|不持|不带|不戴|不握|不拿|无(?!法|论|须|需|人应答|一例外))"
    r"[^，。；！？\n]{1,64}"
)
EXCLUSION_CLAUSE_RE = re.compile(r"(?:不采用|不照搬|严禁采用|不带入|不当作|不把)([^。；\n]{1,90})")
STANDARD_SHEET_EXCLUSION_RE = re.compile(
    r"^(?:白底|白色背景|纯白底|排版|三视图排版|正/背面排版|原排版|脸部马赛克|面部打码马赛克|面部马赛克|马赛克|边缘白线|原图构图|声纹图|波形图|频谱图|坐标轴|标题文字|配色|画面内容|画面元素|定格首帧|首帧)$"
)
DIALOGUE_QUOTE_RE = re.compile(r"「[^」]{1,160}」|\{[^}]{1,160}\}|“[^”]{1,160}”")
SPEECH_VERB_RE = re.compile(r"(?:开口说|轻声说|低声说|用英语说|用中文说|用普通话说|说道|说[：:「“{]|喊[：:「“{]|问[：:「“{]|对白|台词|辩解|报告|说话|speaks|says)")
ABSENT_CHAR_RE = re.compile(r"(?:不出场|不在画面|未出场|不出现|没有出现)")
VOICE_DESC_LINE_RE = re.compile(
    r"([^，。；\n]{0,28}(?:声线|音色|嗓音|男声|女声|声音)[^，。；\n]{0,36})"
)
PROCESS_LEAK_RE = re.compile(
    r"(纯像素裁掉|裁掉其下方|裁去其|裁剪掉|若后续补绑|按新版本更新|后续段落的(?:生物|角色|道具|场景)|待后续补|测试版本)"
)
PARAM_LEAK_RE = re.compile(
    r"(?:画幅\s*(?:16:9|9:16|21:9|4:3|3:4|1:1)|(?:16:9|9:16)\s*[，,]\s*\d{2,3}\s*fps|\b\d{2,3}\s*fps\b)",
    re.I,
)
NEG_STOPWORDS = frozenset({
    "背景音乐", "配乐", "BGM", "音乐", "旁白", "字幕", "水印", "文字", "标识", "品牌标识",
    "切镜", "剪辑", "叠化", "黑场", "慢动作", "越轴", "推拉", "平移", "推近", "转场", "镜头",
    "画面", "人物", "主角", "角色", "其他人", "其他", "多余", "任何", "明显", "全部", "整体",
    "声音", "对白", "台词", "口型", "回声", "提示音", "鼓点", "节奏", "语气", "情绪", "表情",
    "视角", "机位", "构图", "景别", "特写", "近景", "中景", "远景", "全景", "焦点", "前景", "背景",
    "光线", "光影", "质感", "风格", "细节", "颜色", "色彩", "位置", "方向", "空间", "关系", "状态",
    "动作", "姿势", "视线", "眼神", "呼吸", "身体", "双手", "右手", "左手", "头部", "肩膀", "脚步",
    "参考", "参考图", "素材", "图片", "视频", "音频", "原图", "本段", "全段", "全片", "当前", "过程",
    "开始", "结束", "随后", "接着", "同时", "保持", "稳定", "自然", "清晰", "正常", "一致", "连续",
    "白底", "排版", "马赛克", "边缘白线", "声纹图", "波形图", "首帧", "尾帧", "定格首帧",
})
SUMMARY_STOPWORDS = frozenset({
    "下一段", "续写", "继续", "接着", "然后", "随后", "本段", "这段", "镜头", "画面", "场景",
    "人物", "角色", "道具", "对话", "台词", "说话", "对白", "声音", "声纹", "垫图", "参考",
    "开始", "结束", "出现", "进入", "走近", "看向", "转身", "抬手", "检查", "发现", "讨论",
    "一个", "一起", "两人", "三人", "他们", "她们", "自己", "这里", "那里", "还是", "以及",
    "the", "and", "with", "from", "into", "that", "this", "next", "shot", "scene", "clip",
})


def _norm(text: Any) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold().strip()


def _norm_path(path: Any) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(str(Path(str(path)).resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _extract_prompt_body(text: str) -> tuple[str, int]:
    """Return ``(body_text, start_line_offset_1based)`` skipping outer asset tables when marked."""
    for pat in PROMPT_BODY_MARKERS:
        m = pat.search(text)
        if m:
            prefix = text[: m.end()]
            return text[m.end() :], prefix.count("\n") + 1
    return text, 1


def _match_name_in_text(name: str, text: str) -> bool:
    if not name or not text:
        return False
    clean = name.strip()
    if len(clean) < 2 and clean.isascii():
        return False
    if clean.isascii():
        return bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(clean)}(?![A-Za-z0-9_])", text, re.I))
    return clean in text


def _split_character_field(raw: Any) -> list[str]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    parts = re.split(r"[＋+/、,，&]|和|与", raw)
    out = []
    for p in parts:
        c = p.strip()
        if c and c not in {"场景", "道具", "环境", "空景", "背景", "参考", "垫图"}:
            out.append(c)
    return out


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _resolve_context(
    *,
    directory: str | None = None,
    prev_prompt_path: str | None = None,
    project_id: str | None = None,
    script_id: str | None = None,
) -> dict[str, Any]:
    """Locate working directory, latest previous segment, its manifest, and Vault project_id."""
    import prompt_bindings as pb

    dir_path: Path | None = None
    prev_md: Path | None = None
    prev_binding: Path | None = None

    if prev_prompt_path:
        prev_md, prev_binding = pb.resolve_pair(prev_prompt_path)
        dir_path = Path(directory).resolve() if directory else prev_md.parent
    elif directory:
        dir_path = Path(directory).resolve()
        if not dir_path.is_dir():
            raise ValueError(f"Directory does not exist: {dir_path}")
        seq_file = dir_path / pb.SEQUENCE_FILENAME
        seq_doc = _read_json_safe(seq_file) if seq_file.is_file() else None
        if seq_doc and isinstance(seq_doc.get("scenes"), list):
            ordered_paths: list[str] = []
            for sc in seq_doc["scenes"]:
                for seg in sc.get("segments") or []:
                    if isinstance(seg, dict) and seg.get("path"):
                        ordered_paths.append(seg["path"])
            for cand in reversed(ordered_paths):
                try:
                    c_md, c_bf = pb.resolve_pair(cand)
                except ValueError:
                    continue
                if c_md.is_file() or c_bf.is_file():
                    prev_md, prev_binding = c_md, c_bf
                    break
        if prev_md is None:
            manifests = sorted(
                (p for p in dir_path.glob(f"*{pb.SIDECAR_SUFFIX}") if p.is_file()),
                key=lambda p: p.stat().st_mtime_ns,
                reverse=True,
            )
            for bf in manifests:
                doc = _read_json_safe(bf)
                if doc and doc.get("lifecycle", "active") not in pb.INACTIVE_LIFECYCLES:
                    prev_md, prev_binding = pb.resolve_pair(str(bf))
                    break

    prev_doc = _read_json_safe(prev_binding) if (prev_binding and prev_binding.is_file()) else None
    prev_text = prev_md.read_text(encoding="utf-8", errors="replace") if (prev_md and prev_md.is_file()) else None

    resolved_project_id = project_id
    if not resolved_project_id and isinstance(prev_doc, dict):
        proj = prev_doc.get("project")
        if isinstance(proj, dict) and proj.get("project_id"):
            resolved_project_id = str(proj["project_id"])
        if not resolved_project_id:
            for item in prev_doc.get("assets") or []:
                if isinstance(item, dict):
                    pid = item.get("vault_project_id") or item.get("design_project_id")
                    if pid:
                        resolved_project_id = str(pid)
                        break

    # Resolve project_id from Studio Vault root_path if still unknown.
    resolved_project_name = None
    try:
        import asset_vault as vault

        if vault.vault_path().is_file():
            with vault.connect() as conn:
                if resolved_project_id:
                    row = conn.execute(
                        "SELECT id, name FROM projects WHERE id = ?", (resolved_project_id,)
                    ).fetchone()
                    if row:
                        resolved_project_name = row["name"]
                elif dir_path is not None:
                    dir_norm = _norm_path(dir_path)
                    for row in conn.execute("SELECT id, name, root_path FROM projects WHERE archived = 0"):
                        rp = row["root_path"]
                        if not rp:
                            continue
                        rp_norm = _norm_path(rp)
                        if dir_norm == rp_norm or dir_norm.startswith(rp_norm + os.sep):
                            resolved_project_id = row["id"]
                            resolved_project_name = row["name"]
                            break
    except Exception:
        pass

    return {
        "directory": dir_path,
        "prev_md": prev_md,
        "prev_binding": prev_binding,
        "prev_doc": prev_doc,
        "prev_text": prev_text,
        "project_id": resolved_project_id,
        "project_name": resolved_project_name,
        "script_id": script_id,
    }


def _load_inventory(
    *,
    project_id: str | None,
    directory: Path | None,
) -> dict[str, Any]:
    """Load entities, assets, audio_profiles from Studio Vault plus unregistered local assets."""
    entities: list[dict[str, Any]] = []
    assets: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    try:
        import asset_vault as vault

        if vault.vault_path().is_file():
            with vault.connect() as conn:
                if project_id:
                    ent_rows = conn.execute(
                        "SELECT * FROM entities WHERE project_id = ? OR project_id IS NULL ORDER BY updated_at DESC",
                        (project_id,),
                    ).fetchall()
                else:
                    ent_rows = conn.execute("SELECT * FROM entities ORDER BY updated_at DESC LIMIT 200").fetchall()
                for row in ent_rows:
                    d = dict(row)
                    aliases = json.loads(d.get("aliases_json") or "[]")
                    alias_rows = conn.execute(
                        "SELECT alias FROM entity_aliases WHERE entity_id = ?", (d["id"],)
                    ).fetchall()
                    all_aliases = list(dict.fromkeys([d["canonical_name"], *aliases, *(r["alias"] for r in alias_rows)]))
                    attrs = json.loads(d.get("attributes_json") or "{}")
                    entities.append({
                        "id": d["id"],
                        "kind": d.get("kind") or "character",
                        "canonical_name": d["canonical_name"],
                        "aliases": all_aliases,
                        "description": d.get("description") or "",
                        "attributes": attrs if isinstance(attrs, dict) else {},
                        "default_portrait_asset_id": d.get("default_portrait_asset_id"),
                        "default_turnaround_asset_id": d.get("default_turnaround_asset_id"),
                        "default_voice_asset_id": d.get("default_voice_asset_id"),
                    })

                if project_id:
                    asset_rows = conn.execute(
                        "SELECT a.*, v.id AS ver_id, v.path AS file_path, v.sha256 AS file_sha256, "
                        "v.created_at AS ver_created_at, v.note AS ver_note, "
                        "p.audio_role AS audio_role, p.notes AS audio_notes, p.duration_s AS audio_duration_s "
                        "FROM assets a "
                        "LEFT JOIN asset_versions v ON a.current_version_id = v.id "
                        "LEFT JOIN audio_profiles p ON p.asset_id = a.id "
                        "WHERE a.project_id = ? AND a.lifecycle = 'active' "
                        "ORDER BY COALESCE(v.created_at, a.updated_at) DESC",
                        (project_id,),
                    ).fetchall()
                else:
                    asset_rows = []
                for row in asset_rows:
                    d = dict(row)
                    fp = d.get("file_path")
                    exists = bool(fp and Path(fp).is_file())
                    if fp:
                        seen_paths.add(_norm_path(fp))
                    tags = json.loads(d.get("tags_json") or "[]")
                    assets.append({
                        "source": "vault",
                        "asset_id": d["id"],
                        "version_id": d.get("ver_id"),
                        "title": d.get("title") or (Path(fp).stem if fp else ""),
                        "kind": d.get("kind") or "other",
                        "category": d.get("category") or "",
                        "asset_tier": d.get("asset_tier") or "working",
                        "entity_id": d.get("entity_id"),
                        "tags": tags if isinstance(tags, list) else [],
                        "description": d.get("description") or "",
                        "path": fp,
                        "exists": exists,
                        "sha256": d.get("file_sha256"),
                        "created_at": d.get("ver_created_at") or d.get("updated_at") or d.get("created_at") or "",
                        "audio_role": d.get("audio_role"),
                        "audio_notes": d.get("audio_notes") or "",
                        "audio_duration_s": d.get("audio_duration_s"),
                    })
    except Exception:
        pass

    # Scan local assets/ directory for any unregistered image/audio files.
    if directory is not None and directory.is_dir():
        scan_dirs = [directory / "assets"] if (directory / "assets").is_dir() else []
        for sdir in scan_dirs:
            try:
                files = sorted(sdir.iterdir(), key=lambda p: p.stat().st_mtime_ns, reverse=True)
            except OSError:
                continue
            for p in files:
                if not p.is_file():
                    continue
                suf = p.suffix.lower()
                if suf not in IMAGE_SUFFIXES and suf not in AUDIO_SUFFIXES:
                    continue
                np = _norm_path(p)
                if np in seen_paths:
                    continue
                seen_paths.add(np)
                kind = "image" if suf in IMAGE_SUFFIXES else "audio"
                try:
                    mtime_iso = _mtime_iso(p)
                except OSError:
                    mtime_iso = ""
                assets.append({
                    "source": "local_unregistered",
                    "asset_id": None,
                    "version_id": None,
                    "title": p.stem,
                    "kind": kind,
                    "category": "",
                    "asset_tier": "working",
                    "entity_id": None,
                    "tags": [],
                    "description": "",
                    "path": str(p.resolve()),
                    "exists": True,
                    "sha256": None,
                    "created_at": mtime_iso,
                    "audio_role": None,
                    "audio_notes": "",
                    "audio_duration_s": None,
                })

    return {"entities": entities, "assets": assets}


def _mtime_iso(path: Path) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_historical_asset_roles(directory: Path | None) -> dict[str, list[dict[str, Any]]]:
    """Index historical .assets.json usage & role texts by normalized asset path and asset_id."""
    import prompt_bindings as pb

    history: dict[str, list[dict[str, Any]]] = {}
    if directory is None or not directory.is_dir():
        return history
    for bf in sorted(directory.glob(f"*{pb.SIDECAR_SUFFIX}")):
        doc = _read_json_safe(bf)
        if not doc or not isinstance(doc.get("assets"), list):
            continue
        for item in doc["assets"]:
            if not isinstance(item, dict):
                continue
            rec = {
                "prompt_name": Path(str(doc.get("prompt_path") or bf.stem)).name,
                "role": str(item.get("role") or ""),
                "character": str(item.get("character") or ""),
                "updated_at": str(doc.get("updated_at") or ""),
            }
            for key in (_norm_path(item.get("path")), str(item.get("asset_id") or "")):
                if key:
                    history.setdefault(key, []).append(rec)
    return history


def _count_content_exclusions(role_text: str) -> list[str]:
    """Count non-standard content exclusions inside an asset role description."""
    found: list[str] = []
    for raw in EXCLUSION_CLAUSE_RE.findall(role_text or ""):
        # Stop at first comma/semicolon if sentence switches back to positive clause.
        clause = re.split(r"[。；]", raw)[0]
        parts = re.split(r"[、，,和与或/]+", clause)
        for part in parts:
            item = re.sub(r"^(?:图中|原图|其中的|其中|图片中的|图片|视频中的|视频|它的)", "", part.strip()).strip("的 ")
            if not item or len(item) < 2:
                continue
            if STANDARD_SHEET_EXCLUSION_RE.match(item):
                continue
            if item not in found:
                found.append(item)
    return found


def _is_voiceprint_image(asset: dict[str, Any], voice_ids: set[str]) -> bool:
    if asset.get("kind") != "image":
        return False
    if asset.get("asset_id") and asset["asset_id"] in voice_ids:
        return True
    if _norm(asset.get("category")) in VOICEPRINT_IMAGE_CATEGORIES:
        return True
    title = f"{asset.get('title') or ''} {Path(asset['path']).name if asset.get('path') else ''}"
    return bool(VOICEPRINT_IMAGE_NAME_RE.search(title))


def _is_voice_audio(asset: dict[str, Any], voice_ids: set[str]) -> bool:
    if asset.get("kind") != "audio":
        return False
    if asset.get("audio_role") in NON_VOICE_AUDIO_ROLES:
        return False
    if asset.get("audio_role") == "voiceprint":
        return True
    if asset.get("asset_id") and asset["asset_id"] in voice_ids:
        return True
    if _norm(asset.get("category")) in VOICE_AUDIO_CATEGORIES:
        return True
    title = f"{asset.get('title') or ''} {Path(asset['path']).name if asset.get('path') else ''}"
    return bool(VOICE_AUDIO_NAME_RE.search(title))


def _is_continuity_anchor(asset: dict[str, Any], voice_ids: set[str]) -> bool:
    if asset.get("kind") != "image" or _is_voiceprint_image(asset, voice_ids):
        return False
    if _norm(asset.get("category")) in ANCHOR_CATEGORIES:
        return True
    title = f"{asset.get('title') or ''} {Path(asset['path']).name if asset.get('path') else ''}"
    return bool(ANCHOR_NAME_RE.search(title))


def _is_character_sheet(asset: dict[str, Any], voice_ids: set[str]) -> bool:
    if asset.get("kind") != "image" or _is_voiceprint_image(asset, voice_ids):
        return False
    if _norm(asset.get("category")) in CHARACTER_CATEGORIES:
        return True
    title = f"{asset.get('title') or ''} {Path(asset['path']).name if asset.get('path') else ''}"
    return bool(CHARACTER_SHEET_NAME_RE.search(title))


def _extract_voice_text_from_entity(entity: dict[str, Any]) -> str | None:
    attrs = entity.get("attributes") or {}
    for key in VOICE_TEXT_ATTR_KEYS:
        val = attrs.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    desc = entity.get("description") or ""
    m = VOICE_DESC_LINE_RE.search(desc)
    if m:
        return m.group(1).strip(" ：:，。")
    return None


def _extract_voice_text_from_prompt(text: str | None, char_names: list[str]) -> str | None:
    if not text:
        return None
    for line in text.splitlines():
        if not any(_match_name_in_text(n, line) for n in char_names):
            continue
        if not re.search(r"声线|音色|嗓音|男声|女声", line):
            continue
        # Extract the concise descriptive clause around the voice cue.
        for clause in re.split(r"[。；\n]", line):
            if re.search(r"声线|音色|嗓音|男声|女声", clause):
                cleaned = clause.strip(" -*：:")
                if "：" in cleaned:
                    after_colon = cleaned.rsplit("：", 1)[-1].strip()
                    if re.search(r"声线|音色|嗓音|男声|女声", after_colon):
                        cleaned = after_colon
                # Drop workflow/TODO fragments or negative exclusions.
                cleaned = re.split(r"不得|若后续|不当作|只取", cleaned)[0].strip(" ，,：:")
                if len(cleaned) >= 4:
                    return cleaned[:96]
    return None


def _extract_summary_keywords(summary: str | None, extra_keywords: list[str] | None) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()

    def add(tok: str) -> None:
        t = tok.strip()
        nt = _norm(t)
        if not t or nt in seen or nt in SUMMARY_STOPWORDS:
            return
        if len(t) < 2:
            return
        seen.add(nt)
        terms.append(t)

    for kw in extra_keywords or []:
        if isinstance(kw, str):
            for part in re.split(r"[，,、\s/|｜]+", kw):
                add(part)

    if summary:
        # ASCII words
        for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", summary):
            add(w)
        # CJK chunks and 2-3 char phrases
        for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", summary):
            if len(chunk) <= 4:
                add(chunk)
            else:
                for n in (2, 3):
                    for i in range(0, len(chunk) - n + 1):
                        add(chunk[i : i + n])
    return terms


def _detect_speakers_in_text(text: str, known_names: dict[str, list[str]]) -> set[str]:
    """Identify characters who speak dialogue lines in ``text``."""
    speakers: set[str] = set()
    if not text:
        return speakers
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        has_dialogue = bool(DIALOGUE_QUOTE_RE.search(line) or SPEECH_VERB_RE.search(line))
        # Also catch multi-line pattern: line ends with speech verb, next line has 「...」/{...}
        next_has_quote = (
            idx + 1 < len(lines)
            and bool(DIALOGUE_QUOTE_RE.search(lines[idx + 1]))
            and bool(re.search(r"说|喊|问|答|口|英语|中文|普通话|台词|对白", line))
        )
        if not (has_dialogue or next_has_quote):
            continue
        # Inspect sentence/clauses that contain speech cues, ignoring explicit silent mentions.
        for clause in re.split(r"[。；]", line):
            if not (DIALOGUE_QUOTE_RE.search(clause) or SPEECH_VERB_RE.search(clause) or next_has_quote):
                continue
            if re.search(r"不开口|不说话|闭口|无对白|不出场", clause) and not DIALOGUE_QUOTE_RE.search(clause):
                continue
            for canonical, aliases in known_names.items():
                if any(_match_name_in_text(a, clause) for a in aliases):
                    # Avoid attributing speech to an addressee ("向 Kai 报告", "对 Kai 说") when another speaker is earlier.
                    matched_alias = next(a for a in aliases if _match_name_in_text(a, clause))
                    if re.search(rf"(?:向|对|朝|给|替)\s*{re.escape(matched_alias)}", clause):
                        # Only skip if they aren't also the subject elsewhere in the clause.
                        stripped = re.sub(rf"(?:向|对|朝|给|替)\s*{re.escape(matched_alias)}", "", clause)
                        if not any(_match_name_in_text(a, stripped) for a in aliases):
                            continue
                    speakers.add(canonical)
    return speakers


def _compact_asset_ref(asset: dict[str, Any], *, reason: str, suggested_role: str = "") -> dict[str, Any]:
    return {
        **({"asset_id": asset["asset_id"]} if asset.get("asset_id") else {}),
        **({"version_id": asset["version_id"]} if asset.get("version_id") else {}),
        "title": asset.get("title") or (Path(asset["path"]).stem if asset.get("path") else ""),
        "kind": asset.get("kind") or "image",
        "path": asset.get("path"),
        "exists": bool(asset.get("exists", True)),
        "source": asset.get("source", "vault"),
        **({"created_at": asset["created_at"]} if asset.get("created_at") else {}),
        "reason": reason,
        **({"suggested_role": suggested_role} if suggested_role else {}),
    }


def recommend_continuation_assets(
    *,
    directory: str | None = None,
    prev_prompt_path: str | None = None,
    next_summary: str | None = None,
    characters: list[str] | None = None,
    speaking_characters: list[str] | None = None,
    keywords: list[str] | None = None,
    project_id: str | None = None,
    script_id: str | None = None,
    target_model: str = "seedance25",
    max_image_slots: int | None = None,
) -> dict[str, Any]:
    """Recommend continuity anchors, character sheets, available voice refs, and props/scenes for the next segment."""
    if not directory and not prev_prompt_path and not project_id:
        raise ValueError("action='recommend' requires at least one of: directory, prev_prompt_path, or project_id")

    model = (target_model or "seedance25").strip().lower()
    if model not in {"seedance25", "h3"}:
        raise ValueError(f"target_model must be 'seedance25' or 'h3', got {target_model!r}")
    img_budget = int(max_image_slots) if max_image_slots is not None else (9 if model == "h3" else 8)
    aud_budget = 3 if model == "h3" else 5

    ctx = _resolve_context(
        directory=directory,
        prev_prompt_path=prev_prompt_path,
        project_id=project_id,
        script_id=script_id,
    )
    inv = _load_inventory(project_id=ctx["project_id"], directory=ctx["directory"])
    hist_roles = _load_historical_asset_roles(ctx["directory"])

    entities: list[dict[str, Any]] = inv["entities"]
    all_assets: list[dict[str, Any]] = [a for a in inv["assets"] if a.get("exists")]
    asset_by_id = {a["asset_id"]: a for a in all_assets if a.get("asset_id")}
    asset_by_path = {_norm_path(a["path"]): a for a in all_assets if a.get("path")}
    voice_ids = {e["default_voice_asset_id"] for e in entities if e.get("default_voice_asset_id")}

    prev_doc: dict[str, Any] = ctx["prev_doc"] or {}
    prev_assets: list[dict[str, Any]] = prev_doc.get("assets") or []
    prev_updated_at = str(prev_doc.get("updated_at") or "")
    prev_text = ctx["prev_text"] or ""

    # Build character registry (Vault entities + previous manifest characters + explicit args).
    known_chars: dict[str, dict[str, Any]] = {}
    for ent in entities:
        if ent.get("kind") in {"character", "group", "voice"}:
            known_chars[ent["canonical_name"]] = {
                "canonical": ent["canonical_name"],
                "aliases": ent["aliases"],
                "entity": ent,
            }
    for pa in prev_assets:
        for cname in _split_character_field(pa.get("character")):
            if not any(_norm(cname) in {_norm(a) for a in info["aliases"]} for info in known_chars.values()):
                known_chars[cname] = {"canonical": cname, "aliases": [cname], "entity": None}
    for raw_c in [*(characters or []), *(speaking_characters or [])]:
        if isinstance(raw_c, str) and raw_c.strip():
            cname = raw_c.strip()
            matched = next(
                (k for k, info in known_chars.items() if _norm(cname) in {_norm(a) for a in info["aliases"]}),
                None,
            )
            if not matched:
                known_chars[cname] = {"canonical": cname, "aliases": [cname], "entity": None}

    alias_map = {k: info["aliases"] for k, info in known_chars.items()}

    # Determine present characters & speaking characters for the next segment.
    present_chars: list[str] = []
    if characters:
        for raw_c in characters:
            matched = next(
                (k for k, aliases in alias_map.items() if _norm(raw_c) in {_norm(a) for a in aliases}),
                raw_c.strip(),
            )
            if matched and matched not in present_chars:
                present_chars.append(matched)
    if next_summary:
        for cname, aliases in alias_map.items():
            if cname in present_chars:
                continue
            if any(_match_name_in_text(a, next_summary) for a in aliases):
                # Skip only if next_summary explicitly says this character is absent.
                absent_clause = any(
                    re.search(rf"{re.escape(a)}[^，。；\n]{{0,8}}(?:不出场|不出现|未出场)", next_summary)
                    for a in aliases
                )
                if not absent_clause:
                    present_chars.append(cname)
    if not present_chars:
        # Fall back to characters active in previous segment (plus Vault characters if no previous segment).
        for pa in prev_assets:
            for cname in _split_character_field(pa.get("character")):
                matched = next(
                    (k for k, aliases in alias_map.items() if _norm(cname) in {_norm(a) for a in aliases}),
                    cname,
                )
                if matched in known_chars and matched not in present_chars:
                    present_chars.append(matched)
        if not present_chars:
            present_chars = list(known_chars.keys())

    speaking_set: set[str] = set()
    if speaking_characters:
        for raw_s in speaking_characters:
            matched = next(
                (k for k, aliases in alias_map.items() if _norm(raw_s) in {_norm(a) for a in aliases}),
                raw_s.strip(),
            )
            if matched:
                speaking_set.add(matched)
                if matched not in present_chars:
                    present_chars.append(matched)
    if next_summary:
        for sp in _detect_speakers_in_text(next_summary, alias_map):
            speaking_set.add(sp)
            if sp not in present_chars:
                present_chars.append(sp)

    # Also detect minor/text-only speakers mentioned in previous text + next_summary (even if not in Vault entities).
    text_only_chars: list[str] = []
    for raw_c in [*(characters or []), *(speaking_characters or [])]:
        if isinstance(raw_c, str) and raw_c.strip():
            c = raw_c.strip()
            if c not in present_chars:
                present_chars.append(c)
                text_only_chars.append(c)

    # ------------------------------------------------------------------
    # Bucket 1: Continuity anchors (fresh frame captures / anchors first)
    # ------------------------------------------------------------------
    summary_kws = _extract_summary_keywords(next_summary, keywords)
    continuity_candidates: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    for asset in all_assets:
        if not _is_continuity_anchor(asset, voice_ids):
            continue
        is_fresh = bool(prev_updated_at and asset.get("created_at") and asset["created_at"] > prev_updated_at)
        # Exclude pure prop anchors (e.g. category == 'prop') from continuity tail-frame bucket; they belong to Bucket 4.
        if _norm(asset.get("category")) == "prop":
            continue
        title = asset.get("title") or ""
        kw_hits = sum(1 for kw in summary_kws if _match_name_in_text(kw, title))
        is_last_frame = 1 if re.search(r"(最后一帧|尾帧|last[_ -]?frame)", title, re.I) else 0
        rank = (1 if is_fresh else 0, is_last_frame * 2 + min(3, kw_hits), asset.get("created_at") or "")
        reason = "最新入库的衔接截帧/垫图（晚于上一段）" if is_fresh else "项目已有衔接垫图"
        entry = {
            **_compact_asset_ref(asset, reason=reason),
            "fresh_after_prev": is_fresh,
        }
        continuity_candidates.append((rank, entry))
    continuity_candidates.sort(key=lambda pair: pair[0], reverse=True)
    continuity_anchors = [e for _, e in continuity_candidates[:4]]
    top_continuity = [e for e in continuity_anchors if e.get("fresh_after_prev")][:2]
    if not top_continuity and continuity_anchors:
        top_continuity = continuity_anchors[:1]

    # ------------------------------------------------------------------
    # Bucket 2: Character appearance anchors (costume-locked to prev seg)
    # ------------------------------------------------------------------
    prev_asset_ids_by_char: dict[str, list[dict[str, Any]]] = {}
    for pa in prev_assets:
        if pa.get("kind") != "image":
            continue
        matched_asset = (
            asset_by_id.get(pa.get("asset_id") or "")
            or asset_by_path.get(_norm_path(pa.get("path")))
        )
        if not matched_asset or _is_voiceprint_image(matched_asset, voice_ids):
            continue
        # Skip multi-character last-frame continuity captures here so they don't mask individual character sheets.
        if _is_continuity_anchor(matched_asset, voice_ids) and len(_split_character_field(pa.get("character"))) > 1:
            continue
        for cname in _split_character_field(pa.get("character")):
            canon = next(
                (k for k, aliases in alias_map.items() if _norm(cname) in {_norm(a) for a in aliases}),
                cname,
            )
            prev_asset_ids_by_char.setdefault(canon, []).append(matched_asset)

    character_anchors: list[dict[str, Any]] = []
    optional_candidates: list[dict[str, Any]] = []
    used_keys: set[str] = set()

    def _asset_key(a: dict[str, Any]) -> str:
        return a.get("asset_id") or _norm_path(a.get("path"))

    for c in top_continuity:
        used_keys.add(c.get("asset_id") or _norm_path(c.get("path")))

    for cname in present_chars:
        info = known_chars.get(cname) or {"canonical": cname, "aliases": [cname], "entity": None}
        ent = info.get("entity")
        aliases = info["aliases"]

        # Gather all appearance candidates for this character.
        cand_list: list[dict[str, Any]] = []
        for asset in all_assets:
            if asset.get("kind") != "image" or _is_voiceprint_image(asset, voice_ids):
                continue
            ent_match = bool(ent and asset.get("entity_id") == ent["id"])
            title_match = any(_match_name_in_text(a, asset.get("title") or "") for a in aliases)
            if not (ent_match or title_match):
                continue
            if _is_continuity_anchor(asset, voice_ids) and not ent_match:
                continue
            cand_list.append(asset)

        chosen = None
        reason = ""
        # 1) Prefer the exact look used in previous segment (costume continuity lock).
        prev_for_char = prev_asset_ids_by_char.get(cname) or []
        if prev_for_char:
            chosen = prev_for_char[0]
            reason = "沿用上一段当前造型版本"
        elif ent and ent.get("default_turnaround_asset_id") in asset_by_id:
            chosen = asset_by_id[ent["default_turnaround_asset_id"]]
            reason = "角色默认设定/三视图"
        elif cand_list:
            # Prefer character sheets / variants over generic working frames.
            cand_list.sort(
                key=lambda a: (
                    1 if _is_character_sheet(a, voice_ids) else 0,
                    1 if a.get("asset_tier") == "variant" else 0,
                    a.get("created_at") or "",
                ),
                reverse=True,
            )
            chosen = cand_list[0]
            reason = "匹配角色外观设定图"
        elif ent and ent.get("default_portrait_asset_id") in asset_by_id:
            chosen = asset_by_id[ent["default_portrait_asset_id"]]
            reason = "角色默认头像设定图"

        if chosen is not None:
            ckey = _asset_key(chosen)
            newer = [
                _compact_asset_ref(a, reason="该角色较新变体/垫图")
                for a in cand_list
                if _asset_key(a) != ckey
                and prev_updated_at
                and (a.get("created_at") or "") > prev_updated_at
            ][:2]
            entry = {
                "character": cname,
                **_compact_asset_ref(chosen, reason=reason, suggested_role=f"用于 {cname} 的外貌与服装造型"),
                **({"newer_variants": newer} if newer else {}),
            }
            # Attach cleanliness note if historical roles had >=3 content exclusions.
            exclusions = _historical_exclusions(chosen, hist_roles)
            if len(exclusions) >= 3:
                entry["cleanliness_note"] = (
                    f"该图在历史绑定中曾需排除 {len(exclusions)} 项原图内容（{'、'.join(exclusions[:4])}），"
                    "若已有更干净的成片截帧或净化版本可优先替换。"
                )
            character_anchors.append(entry)
            used_keys.add(ckey)
            for alt in cand_list:
                ak = _asset_key(alt)
                if ak not in used_keys:
                    optional_candidates.append({
                        "group": "character_alternate",
                        "character": cname,
                        **_compact_asset_ref(alt, reason="同角色其他造型/历史版本"),
                    })

    # ------------------------------------------------------------------
    # Bucket 3: Available voice references (voiceprint primary -> MP3 -> text)
    # Never forced to be complete; silently skip entities with no audio reference.
    # ------------------------------------------------------------------
    voice_references: list[dict[str, Any]] = []
    voice_text_profiles: list[dict[str, Any]] = []
    has_explicit_dialogue_signal = bool(speaking_set)

    for cname in present_chars:
        info = known_chars.get(cname) or {"canonical": cname, "aliases": [cname], "entity": None}
        ent = info.get("entity")
        aliases = info["aliases"]

        vp_images: list[dict[str, Any]] = []
        vp_audios: list[dict[str, Any]] = []

        if ent and ent.get("default_voice_asset_id") in asset_by_id:
            va = asset_by_id[ent["default_voice_asset_id"]]
            if va.get("kind") == "image":
                vp_images.append(va)
            elif va.get("kind") == "audio":
                vp_audios.append(va)

        for asset in all_assets:
            ent_match = bool(ent and asset.get("entity_id") == ent["id"])
            title_src = f"{asset.get('title') or ''} {Path(asset['path']).name if asset.get('path') else ''}"
            name_match = any(_match_name_in_text(a, title_src) for a in aliases)
            if not (ent_match or name_match):
                continue
            if _is_voiceprint_image(asset, voice_ids) and all(_asset_key(x) != _asset_key(asset) for x in vp_images):
                vp_images.append(asset)
            elif _is_voice_audio(asset, voice_ids) and all(_asset_key(x) != _asset_key(asset) for x in vp_audios):
                vp_audios.append(asset)

        voice_text = _extract_voice_text_from_entity(ent) if ent else None
        if not voice_text:
            for va in vp_audios:
                if va.get("audio_notes"):
                    voice_text = va["audio_notes"]
                    break
        if not voice_text:
            voice_text = _extract_voice_text_from_prompt(prev_text, aliases)

        is_speaking = cname in speaking_set
        priority = "speaking" if is_speaking else ("auto_standby" if not has_explicit_dialogue_signal else "standby")

        if vp_images:
            primary = vp_images[0]
            rec: dict[str, Any] = {
                "character": cname,
                "mode": "voiceprint_image",
                "priority": priority,
                **_compact_asset_ref(
                    primary,
                    reason="库内已有声纹图（优先自动带上）",
                    suggested_role=f"只取 {cname} 的声线音色，不当作画面内容",
                ),
            }
            if vp_audios:
                rec["alternate_audio"] = _compact_asset_ref(
                    vp_audios[0],
                    reason="同角色备用音频音色参考（需要音频槽位时可切换）",
                    suggested_role=f"用于 {cname} 的音色参考",
                )
            if voice_text:
                rec["voice_text_description"] = voice_text
            voice_references.append(rec)
        elif vp_audios:
            primary = vp_audios[0]
            rec = {
                "character": cname,
                "mode": "audio_file",
                "priority": priority,
                **_compact_asset_ref(
                    primary,
                    reason="库内已有音频音色参考（无声纹图时自动带上）",
                    suggested_role=f"用于 {cname} 的音色参考",
                ),
            }
            if voice_text:
                rec["voice_text_description"] = voice_text
            voice_references.append(rec)
        elif voice_text:
            voice_text_profiles.append({
                "character": cname,
                "mode": "text_description",
                "priority": priority,
                "description": voice_text,
                "source": "vault_entity" if (ent and _extract_voice_text_from_entity(ent)) else "prev_prompt",
            })
        # Else: character has no audio file and no text voice description -> silently skip!

    # ------------------------------------------------------------------
    # Bucket 4: Scene & prop anchors matching next_summary / keywords / prev scene
    # ------------------------------------------------------------------
    prev_scene_keys = set()
    for pa in prev_assets:
        if pa.get("kind") != "image":
            continue
        if _norm(pa.get("character")) in {"场景", "环境", "空景"} or re.search(r"场景|空景", str(pa.get("role") or "")):
            k = pa.get("asset_id") or _norm_path(pa.get("path"))
            if k:
                prev_scene_keys.add(k)

    prop_scene_scored: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    matched_explicit_kws: set[str] = set()
    explicit_kw_list = _extract_summary_keywords(None, keywords)

    # Mark explicit keywords already covered by continuity anchors or character anchors.
    for covered in [*top_continuity, *character_anchors]:
        cov_text = f"{covered.get('title') or ''} {covered.get('suggested_role') or ''}"
        for ekw in explicit_kw_list:
            if _match_name_in_text(ekw, cov_text):
                matched_explicit_kws.add(_norm(ekw))

    for asset in all_assets:
        if asset.get("kind") != "image":
            continue
        ak = _asset_key(asset)
        if ak in used_keys or _is_voiceprint_image(asset, voice_ids):
            continue
        # Skip character sheets already owned by a specific character entity.
        if _is_character_sheet(asset, voice_ids) and asset.get("entity_id"):
            continue
        cat_norm = _norm(asset.get("category"))
        title = asset.get("title") or ""
        tags_text = " ".join(str(t) for t in asset.get("tags") or [])
        # Generic reference/transition frames must match on title or tags (avoid noisy prose hits in description).
        if cat_norm == "reference":
            direct_text = f"{title} {tags_text}"
        else:
            direct_text = f"{title} {tags_text} {asset.get('description') or ''}"
        hist_text = (
            " ".join(r["role"] for r in (hist_roles.get(ak) or []) + (hist_roles.get(_norm_path(asset.get("path"))) or []))
            if cat_norm in {"scene", "prop", "垫图", "场景", "道具", "环境", "空景"}
            else ""
        )
        searchable = f"{direct_text} {hist_text}".strip()

        direct_hits = [kw for kw in summary_kws if _match_name_in_text(kw, direct_text)]
        hist_hits = [kw for kw in summary_kws if kw not in direct_hits and hist_text and _match_name_in_text(kw, hist_text)]
        kw_hits = [*direct_hits, *hist_hits]
        for ekw in explicit_kw_list:
            if _match_name_in_text(ekw, searchable):
                matched_explicit_kws.add(_norm(ekw))

        is_prev_scene = ak in prev_scene_keys
        if not direct_hits and not is_prev_scene and not (hist_hits and any(_norm(h) in {_norm(e) for e in explicit_kw_list} for h in hist_hits)):
            continue

        exclusions = _historical_exclusions(asset, hist_roles)
        reason = (
            f"匹配本段关键词（{'、'.join(kw_hits[:3])}）"
            if kw_hits
            else "上一段使用的场景结构参考"
        )
        entry = {
            **_compact_asset_ref(asset, reason=reason),
            "category": asset.get("category") or ("scene" if is_prev_scene else "prop"),
            "matched_keywords": kw_hits[:5],
        }
        if len(exclusions) >= 3:
            entry["cleanliness_note"] = (
                f"该图在历史绑定中曾需排除 {len(exclusions)} 项原图内容（{'、'.join(exclusions[:4])}），"
                "若已有更干净的实景截帧或净化变体可优先替换，以减少正文里的负面排除描述。"
            )
        score = (
            len(direct_hits) * 4 + len(hist_hits) + (2 if is_prev_scene else 0) + (2 if cat_norm in {"prop", "scene"} else 0),
            -len(exclusions),
            asset.get("created_at") or "",
        )
        prop_scene_scored.append((score, entry))

    prop_scene_scored.sort(key=lambda pair: pair[0], reverse=True)
    prop_and_scene_anchors = [e for _, e in prop_scene_scored[:4]]
    unmatched_keywords = [kw for kw in explicit_kw_list if _norm(kw) not in matched_explicit_kws]

    # ------------------------------------------------------------------
    # Bucket 5: Assemble ordered @图片N / @音频N recommended_slots within model budget
    # ------------------------------------------------------------------
    recommended_slots: list[dict[str, Any]] = []
    slot_keys: set[str] = set()
    img_idx = 0
    aud_idx = 0

    def _try_add_slot(item: dict[str, Any], slot_group: str) -> bool:
        nonlocal img_idx, aud_idx
        key = item.get("asset_id") or _norm_path(item.get("path"))
        if not key or key in slot_keys:
            return False
        kind = item.get("kind") or "image"
        if kind == "image":
            if img_idx >= img_budget:
                optional_candidates.append({"group": f"overflow_{slot_group}", **item})
                return False
            img_idx += 1
            tag = f"@图片{img_idx}"
            slot_num = img_idx
        else:
            if aud_idx >= aud_budget:
                optional_candidates.append({"group": f"overflow_{slot_group}", **item})
                return False
            aud_idx += 1
            tag = f"@音频{aud_idx}"
            slot_num = aud_idx
        slot_keys.add(key)
        slot_rec = {
            "slot": slot_num,
            "tag": tag,
            "kind": kind,
            "group": slot_group,
            **({"character": item["character"]} if item.get("character") else {}),
            **({"asset_id": item["asset_id"]} if item.get("asset_id") else {}),
            **({"version_id": item["version_id"]} if item.get("version_id") else {}),
            "title": item.get("title"),
            "path": item.get("path"),
            "reason": item.get("reason"),
            **({"suggested_role": item["suggested_role"]} if item.get("suggested_role") else {}),
            **({"cleanliness_note": item["cleanliness_note"]} if item.get("cleanliness_note") else {}),
        }
        recommended_slots.append(slot_rec)
        return True

    for item in top_continuity:
        _try_add_slot(item, "continuity_anchor")
    for item in prop_and_scene_anchors[:2]:
        _try_add_slot(item, "prop_or_scene")
    for item in character_anchors:
        _try_add_slot(item, "character")
    # Auto-attach available voice references (speaking first; standby included when no explicit dialogue signal).
    for item in voice_references:
        if item["priority"] in {"speaking", "auto_standby"}:
            _try_add_slot(item, "voice_reference")
        else:
            optional_candidates.append({"group": "standby_voice_reference", **item})
    # Fill remaining budget with any extra prop/scene matches.
    for item in prop_and_scene_anchors[2:]:
        _try_add_slot(item, "prop_or_scene")

    return {
        "status": "ok",
        "target_model": model,
        "slot_budget": {"max_images": img_budget, "max_audio": aud_budget},
        "context": {
            "directory": str(ctx["directory"]) if ctx["directory"] else None,
            "project_id": ctx["project_id"],
            "project_name": ctx["project_name"],
            "prev_prompt_path": str(ctx["prev_md"]) if ctx["prev_md"] else None,
            "detected_characters": present_chars,
            "detected_speakers": sorted(speaking_set),
        },
        "recommended_slots": recommended_slots,
        "continuity_anchors": continuity_anchors,
        "character_anchors": character_anchors,
        "voice_references": voice_references,
        **({"voice_text_profiles": voice_text_profiles} if voice_text_profiles else {}),
        "prop_and_scene_anchors": prop_and_scene_anchors,
        **({"unmatched_keywords": unmatched_keywords} if unmatched_keywords else {}),
        **({"optional_candidates": optional_candidates[:12]} if optional_candidates else {}),
    }


def _historical_exclusions(asset: dict[str, Any], hist_roles: dict[str, list[dict[str, Any]]]) -> list[str]:
    merged: list[str] = []
    keys = [asset.get("asset_id") or "", _norm_path(asset.get("path"))]
    for k in keys:
        for rec in hist_roles.get(k) or []:
            for ex in _count_content_exclusions(rec.get("role") or ""):
                if ex not in merged:
                    merged.append(ex)
    return merged


# --------------------------------------------------------------------------------------------------
# Flexible, non-blocking advisory continuity check (zero project- or genre-hardcoded wordlists)
# --------------------------------------------------------------------------------------------------

def _extract_content_terms(text: str, *, min_freq: int = 1) -> set[str]:
    """Extract recurring CJK (2-4 char) and ASCII content terms purely from text."""
    counts: Counter[str] = Counter()
    for word in re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", text):
        nw = _norm(word)
        if nw not in SUMMARY_STOPWORDS and word not in NEG_STOPWORDS:
            counts[word] += 1
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        if len(chunk) <= 4:
            if chunk not in NEG_STOPWORDS and chunk not in SUMMARY_STOPWORDS:
                counts[chunk] += 1
        else:
            for n in (2, 3):
                for i in range(0, len(chunk) - n + 1):
                    sub = chunk[i : i + n]
                    if sub not in NEG_STOPWORDS and sub not in SUMMARY_STOPWORDS:
                        counts[sub] += 1
    return {tok for tok, c in counts.items() if c >= min_freq}


def _split_positive_and_negative_body(body: str) -> tuple[str, list[tuple[int, str]], list[tuple[int, str]]]:
    """Separate asset-role lines, positive text, and negative clauses outside asset-role lines."""
    pos_lines: list[str] = []
    neg_clauses: list[tuple[int, str]] = []
    role_lines: list[tuple[int, str]] = []

    for idx, line in enumerate(body.splitlines(), start=1):
        if ROLE_LINE_RE.match(line):
            role_lines.append((idx, line))
            continue
        cleaned = line
        for m in NEG_CLAUSE_RE.finditer(line):
            clause = m.group(0).strip()
            neg_clauses.append((idx, clause))
            cleaned = cleaned.replace(m.group(0), " ")
        pos_lines.append(cleaned)
    return "\n".join(pos_lines), neg_clauses, role_lines


def audit_continuation_prompt(
    *,
    prompt_path: str | None = None,
    prompt_text: str | None = None,
    prev_prompt_path: str | None = None,
    assets: list[dict[str, Any]] | None = None,
    project_id: str | None = None,
    directory: str | None = None,
) -> dict[str, Any]:
    """Run a purely advisory, non-blocking continuity & attention-focus self-check on a prompt."""
    import prompt_bindings as pb

    md_path: Path | None = None
    bound_doc: dict[str, Any] | None = None
    if prompt_path:
        md_path, bf = pb.resolve_pair(prompt_path)
        if prompt_text is None and md_path.is_file():
            prompt_text = md_path.read_text(encoding="utf-8", errors="replace")
        if bf.is_file():
            bound_doc = _read_json_safe(bf)
        if directory is None:
            directory = str(md_path.parent)
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        raise ValueError("action='audit' requires an existing prompt_path or nonempty prompt_text")

    bound_assets: list[dict[str, Any]] = list(assets) if assets is not None else list((bound_doc or {}).get("assets") or [])

    # Auto-locate previous segment from bound_doc sequence or prompt-sequence.json if not supplied.
    resolved_prev = prev_prompt_path
    if not resolved_prev and isinstance(bound_doc, dict):
        seq = bound_doc.get("sequence")
        if isinstance(seq, dict) and seq.get("prev_path"):
            resolved_prev = str(seq["prev_path"])
    if not resolved_prev and md_path is not None:
        seq_file = md_path.parent / pb.SEQUENCE_FILENAME
        seq_doc = _read_json_safe(seq_file) if seq_file.is_file() else None
        if seq_doc and isinstance(seq_doc.get("scenes"), list):
            flat: list[str] = [
                seg["path"]
                for sc in seq_doc["scenes"]
                for seg in (sc.get("segments") or [])
                if isinstance(seg, dict) and seg.get("path")
            ]
            target_norm = _norm_path(md_path)
            for i, p_str in enumerate(flat):
                if _norm_path(p_str) == target_norm and i > 0:
                    resolved_prev = flat[i - 1]
                    break

    ctx = _resolve_context(
        directory=directory,
        prev_prompt_path=resolved_prev,
        project_id=project_id or ((bound_doc or {}).get("project") or {}).get("project_id"),
    )
    # Never compare a file against itself if it's already the latest in prompt-sequence.json.
    if md_path is not None and ctx["prev_md"] is not None and _norm_path(md_path) == _norm_path(ctx["prev_md"]):
        ctx["prev_md"] = None
        ctx["prev_doc"] = None
        ctx["prev_text"] = None

    inv = _load_inventory(project_id=ctx["project_id"], directory=ctx["directory"])
    entities: list[dict[str, Any]] = inv["entities"]
    all_assets: list[dict[str, Any]] = [a for a in inv["assets"] if a.get("exists")]
    voice_ids = {e["default_voice_asset_id"] for e in entities if e.get("default_voice_asset_id")}

    body, line_offset = _extract_prompt_body(prompt_text)
    is_extension = bool(EXTENSION_MODE_RE.search(body))
    pos_text, neg_clauses, role_lines = _split_positive_and_negative_body(body)

    advisory_notes: list[dict[str, Any]] = []

    # 1. Check whether any speaking character has an existing Vault/local voice asset that wasn't attached.
    known_names: dict[str, dict[str, Any]] = {}
    for ent in entities:
        if ent.get("kind") in {"character", "group", "voice"}:
            known_names[ent["canonical_name"]] = {"aliases": ent["aliases"], "entity": ent}
    alias_map = {k: v["aliases"] for k, v in known_names.items()}
    speakers = _detect_speakers_in_text(body, alias_map)

    bound_voice_chars: set[str] = set()
    for ba in bound_assets:
        role_s = f"{ba.get('role') or ''} {ba.get('path') or ''} {ba.get('asset_name') or ''}"
        is_v = (
            ba.get("kind") == "audio"
            or bool(VOICEPRINT_IMAGE_NAME_RE.search(role_s))
            or bool(VOICE_AUDIO_NAME_RE.search(role_s))
            or (ba.get("asset_id") and ba["asset_id"] in voice_ids)
        )
        if not is_v:
            continue
        for cname, aliases in alias_map.items():
            if any(_match_name_in_text(a, f"{ba.get('character') or ''} {role_s}") for a in aliases):
                bound_voice_chars.add(cname)

    # Also detect if voiceprint is mentioned inline in prompt body when assets weren't passed to audit.
    if not bound_assets:
        for _, rline in role_lines:
            if VOICEPRINT_IMAGE_NAME_RE.search(rline) or VOICE_AUDIO_NAME_RE.search(rline):
                for cname, aliases in alias_map.items():
                    if any(_match_name_in_text(a, rline) for a in aliases):
                        bound_voice_chars.add(cname)

    for sp in sorted(speakers):
        if sp in bound_voice_chars:
            continue
        info = known_names.get(sp)
        if not info:
            continue
        ent = info["entity"]
        aliases = info["aliases"]
        avail_vp = None
        avail_audio = None
        for asset in all_assets:
            ent_match = bool(ent and asset.get("entity_id") == ent["id"])
            title_src = f"{asset.get('title') or ''} {Path(asset['path']).name if asset.get('path') else ''}"
            name_match = any(_match_name_in_text(a, title_src) for a in aliases)
            if not (ent_match or name_match):
                continue
            if _is_voiceprint_image(asset, voice_ids) and avail_vp is None:
                avail_vp = asset
            elif _is_voice_audio(asset, voice_ids) and avail_audio is None:
                avail_audio = asset
        chosen_voice = avail_vp or avail_audio
        if chosen_voice is not None:
            advisory_notes.append({
                "code": "available_voice_not_attached",
                "level": "suggestion",
                "character": sp,
                "asset_id": chosen_voice.get("asset_id"),
                "path": chosen_voice.get("path"),
                "message": (
                    f"角色 {sp} 在本段有对白，且库内已有声音参考「{chosen_voice.get('title')}」，"
                    "建议自动带上（声纹图优先，无声纹图可用音频参考）。"
                ),
            })

    # 2. Standalone negative section hint (non-extension mode).
    neg_sec_match = STANDALONE_NEG_SECTION_RE.search(body)
    if neg_sec_match:
        rel_line = body[: neg_sec_match.start()].count("\n") + line_offset
        advisory_notes.append({
            "code": "standalone_negative_section",
            "level": "suggestion",
            "line": rel_line,
            "excerpt": neg_sec_match.group(0).strip(),
            "message": "正文中单独列出了负面约束段落；如其中包含本段本来不会出现的元素，容易分散模型注意力，建议仅保留必要约束并优先改用正面描述。",
        })

    # 3. Data-driven cross-segment negative carryover check (zero hardcoded project/genre nouns).
    if not is_extension and ctx["prev_text"]:
        prev_body, _ = _extract_prompt_body(ctx["prev_text"])
        prev_pos, _, _ = _split_positive_and_negative_body(prev_body)
        # Candidate positive terms from previous segment:
        # (a) known Vault entities appearing positively in prev_pos;
        # (b) terms from prev_assets character/titles;
        # (c) recurring content nouns appearing >= 2 times positively in prev_pos.
        prev_terms: set[str] = set()
        for cname, aliases in alias_map.items():
            for a in aliases:
                if _match_name_in_text(a, prev_pos):
                    prev_terms.add(a)
        for pa in (ctx["prev_doc"] or {}).get("assets") or []:
            for tok in _extract_content_terms(f"{pa.get('character') or ''} {pa.get('asset_name') or ''}", min_freq=1):
                prev_terms.add(tok)
        prev_terms |= _extract_content_terms(prev_pos, min_freq=2)

        # Positive context of current segment (positive body + current bound asset descriptions + role lines).
        cur_positive_blob = "\n".join([
            pos_text,
            *(rline for _, rline in role_lines),
            *(f"{a.get('character') or ''} {a.get('role') or ''} {a.get('asset_name') or ''}" for a in bound_assets),
        ])
        # Strip exclusions inside role lines so an excluded artifact isn't miscounted as positive.
        cur_positive_blob = EXCLUSION_CLAUSE_RE.sub(" ", cur_positive_blob)

        leaked_terms: list[str] = []
        for term in sorted(prev_terms, key=len, reverse=True):
            if term in NEG_STOPWORDS or len(term) < 2:
                continue
            # Skip sub-terms already covered by a longer leaked term.
            if any(term in longer for longer in leaked_terms):
                continue
            if _match_name_in_text(term, cur_positive_blob):
                continue
            if any(_match_name_in_text(term, clause) for _, clause in neg_clauses):
                leaked_terms.append(term)
        if leaked_terms:
            advisory_notes.append({
                "code": "prev_segment_negative_carryover",
                "level": "suggestion",
                "terms": leaked_terms[:10],
                "message": (
                    f"检测到前一段出现的元素（{'、'.join(leaked_terms[:8])}）未在本段正面正文与参考图中出现，"
                    "却写进了本段负面词；视频模型无跨段记忆，省略这些词通常更有利于注意力集中。"
                ),
            })

    # 4. Negative density & repeated negative phrases hint.
    neg_chars = sum(len(c) for _, c in neg_clauses)
    body_chars = max(1, len(body))
    neg_ratio = round(neg_chars / body_chars, 4)
    neg_phrase_counts = Counter(re.sub(r"\s+", "", c) for _, c in neg_clauses if len(c) >= 6)
    repeated_neg = [phrase for phrase, cnt in neg_phrase_counts.items() if cnt >= 2]
    if neg_ratio > 0.10 or repeated_neg:
        advisory_notes.append({
            "code": "negative_density_or_repetition",
            "level": "suggestion",
            "negative_char_ratio": neg_ratio,
            **({"repeated_phrases": repeated_neg[:5]} if repeated_neg else {}),
            "message": (
                f"正文负向描述占比较高（{neg_ratio * 100:.1f}%，共 {len(neg_clauses)} 处）"
                + (f"且有重复句（{'；'.join(repeated_neg[:3])}）" if repeated_neg else "")
                + "，可按需精简并改用正面视觉描述。"
            ),
        })

    # 5. Process / workflow notes or output params inside copyable prompt body.
    proc_hits = [m.group(0) for m in PROCESS_LEAK_RE.finditer(body)]
    param_hits = [m.group(0) for m in PARAM_LEAK_RE.finditer(body)]
    if proc_hits or param_hits:
        advisory_notes.append({
            "code": "process_or_param_note_in_body",
            "level": "suggestion",
            "items": list(dict.fromkeys([*proc_hits, *param_hits]))[:6],
            "message": "检测到制作/裁图/待办说明或画幅帧率参数混入视频正文，建议移至正文之外的备注区。",
        })

    # 6. Dirty reference fighting hint (role line with >= 3 non-standard content exclusions).
    dirty_refs: list[dict[str, Any]] = []
    for lno, rline in role_lines:
        ex = _count_content_exclusions(rline)
        if len(ex) >= 3:
            tag_m = re.search(r"@(?:图片|视频|音频)\d+", rline)
            dirty_refs.append({
                "tag": tag_m.group(0) if tag_m else f"L{lno}",
                "line": lno + line_offset - 1,
                "excluded_items": ex[:6],
            })
    if dirty_refs:
        advisory_notes.append({
            "code": "dirty_reference_hint",
            "level": "suggestion",
            "references": dirty_refs,
            "message": (
                f"参考素材（{'、'.join(d['tag'] for d in dirty_refs)}）排除了多项原图内容，"
                "如已生成更干净的成片截帧或净化变体，换用干净垫图往往比在正文里堆负面词更稳。"
            ),
        })

    return {
        "status": "clean" if not advisory_notes else "has_suggestions",
        "mode": "video_extension" if is_extension else "standalone_generation",
        "prompt_path": str(md_path) if md_path else None,
        "prev_prompt_path": str(ctx["prev_md"]) if ctx["prev_md"] else None,
        "metrics": {
            "body_chars": len(body),
            "negative_clause_count": len(neg_clauses),
            "negative_char_ratio": neg_ratio,
            "detected_speakers": sorted(speakers),
        },
        "advisory_notes": advisory_notes,
    }
