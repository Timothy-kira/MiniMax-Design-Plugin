# -*- coding: utf-8 -*-
"""Open, extensible editing audio library (SFX, BGM, ambience, voiceprints) inside Studio Vault.

Strictly for reusable editing audio assets (e.g. ear-twitch SFX, blinks, kisses, keyboard typing,
heartbeats, full/lossless BGM tracks, ambient beds, character voiceprints) — completely isolated
from temporary stems created by ``audio-separation``.

Every registered editing audio asset defaults to ``asset_tier='origin'`` and ``reuse_scope='global'``
(or ``'universe'`` when scoped to a project) so deliverable cleanup never deletes it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import struct
import unicodedata
from typing import Any

import asset_vault as vault

AUDIO_ROLES = ("sfx", "bgm", "ambience", "voiceprint")
ATTACK_TYPES = ("instant", "swell", "sustained")
COMPLETENESS_VALUES = ("full_verified", "preview_clip", "excerpt", "unknown")
LOSSLESS_SUFFIXES = {".flac", ".wav", ".aif", ".aiff", ".alac", ".wv"}
LOSSLESS_CODECS = {"flac", "alac", "wavpack", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_s16be", "pcm_s24be"}
CREDIT_FILENAMES = ("音效来源.txt", "音频来源.txt", "source.txt", "credits.txt", "license.txt")

# Suggested non-restrictive category prefixes (callers can pass ANY custom category string).
SUGGESTED_SFX_CATEGORIES = (
    "微动作/反应",
    "日常拟音",
    "动作打击",
    "转场点题",
    "环境特效",
)

AUDIO_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS audio_profiles (
  asset_id TEXT PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
  audio_role TEXT NOT NULL,
  sfx_category TEXT,
  trigger_actions_json TEXT NOT NULL DEFAULT '[]',
  attack_type TEXT,
  loopable INTEGER NOT NULL DEFAULT 0,
  pack_name TEXT,
  artist TEXT,
  album TEXT,
  has_vocals INTEGER,
  moods_json TEXT NOT NULL DEFAULT '[]',
  tempo_feel TEXT,
  bpm REAL,
  musical_key TEXT,
  edition TEXT,
  track_completeness TEXT NOT NULL DEFAULT 'unknown',
  license TEXT,
  origin_url TEXT,
  author TEXT,
  notes TEXT,
  duration_s REAL,
  sample_rate INTEGER,
  channels INTEGER,
  codec TEXT,
  bitrate_bps INTEGER,
  is_lossless INTEGER NOT NULL DEFAULT 0,
  track_group_key TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audio_role ON audio_profiles(audio_role, track_completeness, is_lossless);
CREATE INDEX IF NOT EXISTS ix_audio_group ON audio_profiles(track_group_key);

CREATE TABLE IF NOT EXISTS audio_cues (
  id TEXT PRIMARY KEY,
  asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  version_id TEXT,
  label TEXT NOT NULL,
  cue_kind TEXT,
  start_s REAL NOT NULL,
  end_s REAL,
  notes TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audio_cues_asset ON audio_cues(asset_id, start_s);

CREATE TABLE IF NOT EXISTS audio_usages (
  id TEXT PRIMARY KEY,
  asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  version_id TEXT,
  script_id TEXT REFERENCES scripts(id) ON DELETE SET NULL,
  scene_label TEXT,
  usage_role TEXT NOT NULL,
  in_s REAL,
  out_s REAL,
  gain_db REAL,
  bgm_loudness_group TEXT,
  notes TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audio_usages_asset ON audio_usages(asset_id);
CREATE INDEX IF NOT EXISTS ix_audio_usages_script ON audio_usages(script_id);
"""

vault.register_schema(AUDIO_SCHEMA_SQL)


def _usage_hook(conn, asset_id: str) -> dict[str, Any]:
    rows = [dict(r) for r in conn.execute(
        "SELECT u.script_id, s.title AS script_title, u.scene_label, u.usage_role, u.in_s, u.out_s, "
        "u.gain_db, u.bgm_loudness_group FROM audio_usages u LEFT JOIN scripts s ON s.id = u.script_id "
        "WHERE u.asset_id = ? ORDER BY u.created_at DESC", (asset_id,))]
    return {"audio_usages": rows} if rows else {}


vault.register_usage_hook(_usage_hook)


# --------------------------------------------------------------------------------------------------
# Fast stdlib audio probing + credit parser + BGM version ranking
# --------------------------------------------------------------------------------------------------

def probe_audio_specs(path: Path) -> dict[str, Any]:
    """Probe duration, sample rate, channels, codec & lossless flag using stdlib fast paths first."""
    suffix = path.suffix.lower()
    is_lossless = suffix in LOSSLESS_SUFFIXES
    out: dict[str, Any] = {"is_lossless": is_lossless, "codec": suffix.lstrip(".") or None}
    try:
        size = path.stat().st_size
    except OSError:
        return out

    # 1. Fast WAV parser (0 ms, no subprocess)
    if suffix == ".wav":
        try:
            with path.open("rb") as fh:
                head = fh.read(12)
                if len(head) == 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                    sr = ch = bps = data_bytes = None
                    while True:
                        ch_hdr = fh.read(8)
                        if len(ch_hdr) < 8:
                            break
                        cid, csize = ch_hdr[:4], struct.unpack("<I", ch_hdr[4:8])[0]
                        if cid == b"fmt " and csize >= 16:
                            fmt = fh.read(csize)
                            fmt_tag, ch, sr, _br, _ba, bps = struct.unpack("<HHIIHH", fmt[:16])
                            out["codec"] = f"pcm_f{bps}le" if fmt_tag == 3 else f"pcm_s{bps}le"
                            out["is_lossless"] = fmt_tag in (1, 3, 0xFFFE)
                        elif cid == b"data":
                            data_bytes = csize
                            break
                        else:
                            fh.seek(csize + (csize & 1), os.SEEK_CUR)
                    if sr and ch:
                        out["sample_rate"], out["channels"] = sr, ch
                        if data_bytes and bps:
                            out["duration_s"] = round(data_bytes / (sr * ch * (bps / 8)), 4)
                            out["bitrate_bps"] = int(sr * ch * bps)
                    return out
        except OSError:
            pass

    # 2. Fast FLAC STREAMINFO parser (0 ms, no subprocess)
    if suffix == ".flac":
        try:
            with path.open("rb") as fh:
                if fh.read(4) == b"fLaC":
                    hdr = fh.read(4)
                    if len(hdr) == 4 and (hdr[0] & 0x7F) == 0:
                        info = fh.read(34)
                        if len(info) >= 18:
                            packed = int.from_bytes(info[10:18], "big")
                            sr = (packed >> 44) & 0xFFFFF
                            ch = ((packed >> 41) & 0x7) + 1
                            total_samples = packed & 0xFFFFFFFFF
                            out["codec"] = "flac"
                            out["is_lossless"] = True
                            if sr:
                                out["sample_rate"] = sr
                                out["channels"] = ch
                                if total_samples:
                                    out["duration_s"] = round(total_samples / sr, 4)
                                    if out["duration_s"] > 0:
                                        out["bitrate_bps"] = int(size * 8 / out["duration_s"])
                            return out
        except OSError:
            pass

    # 3. Fallback to fast_media metadata if available (handles MP3 / M4A / AAC / OGG)
    try:
        from media_tools import run_media_tool

        info = run_media_tool("fast_media.py", ["metadata", str(path)])
        audio = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
        fmt = info.get("format", {})
        if audio:
            codec = str(audio.get("codec_name") or "").lower()
            out["codec"] = codec or out["codec"]
            if codec in LOSSLESS_CODECS:
                out["is_lossless"] = True
            if audio.get("sample_rate"):
                out["sample_rate"] = int(float(audio["sample_rate"]))
            if audio.get("channels"):
                out["channels"] = int(audio["channels"])
            dur = audio.get("duration") or fmt.get("duration")
            if dur:
                out["duration_s"] = round(float(dur), 4)
            br = audio.get("bit_rate") or fmt.get("bit_rate")
            if br:
                out["bitrate_bps"] = int(float(br))
            embedded = {**(fmt.get("tags") or {}), **(audio.get("tags") or {})}
            lowered = {str(k).casefold(): str(v).strip() for k, v in embedded.items() if isinstance(v, str) and v.strip()}
            if lowered.get("title"):
                out["_embedded_title"] = lowered["title"]
            if lowered.get("artist"):
                out["_embedded_artist"] = lowered["artist"]
            if lowered.get("album"):
                out["_embedded_album"] = lowered["album"]
    except Exception:
        pass
    return out


_URL_RE = re.compile(r"https?://[^\s<>\"'）)]+")
_LICENSE_RE = re.compile(r"\b(CC0(?:\s*1\.0)?|CC[- ]BY(?:[- ](?:SA|NC|ND))?(?:\s*[0-9.]+)?|Public Domain|MIT|Royalty[- ]?Free)\b", re.I)


def parse_sibling_credits(file_path: Path) -> dict[str, Any]:
    """Extract author, origin_url, license and title from sibling ``音效来源.txt`` / ``source.txt``."""
    folder = file_path.parent
    credit_file = next((folder / name for name in CREDIT_FILENAMES if (folder / name).is_file()), None)
    if credit_file is None:
        return {}
    try:
        text = credit_file.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {}
    info: dict[str, Any] = {"credit_file": str(credit_file)}
    urls = _URL_RE.findall(text)
    if urls:
        info["origin_url"] = urls[0]
    lic = _LICENSE_RE.search(text)
    if lic:
        info["license"] = lic.group(1).strip()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = re.match(r"^(?:作者|author|creator|by)\s*[:：]\s*(.+)$", line, re.I)
        if m:
            info["author"] = m.group(1).strip()
            continue
        m = re.match(r"^(?:许可|协议|版权|license)\s*[:：]\s*(.+)$", line, re.I)
        if m and "license" not in info:
            info["license"] = m.group(1).strip()
            continue
        m = re.match(r"^(?:来源|链接|网址|url|source)\s*[:：]\s*(https?://\S+)", line, re.I)
        if m:
            info["origin_url"] = m.group(1).strip()
            continue
        # Handle "Title — Author" (e.g. "Kiss - Polite — Vrymaa")
        if "—" in line and "author" not in info and not line.startswith("http"):
            left, _, right = line.partition("—")
            if left.strip() and right.strip():
                info.setdefault("title", left.strip())
                info["author"] = right.strip()
    return info


def infer_completeness(path: Path, edition: str | None = None, duration_s: float | None = None) -> str:
    hay = f"{path.stem} {edition or ''}".casefold()
    if any(tok in hay for tok in ("试听", "preview", "sample", "snippet", "30s")):
        return "preview_clip"
    if any(tok in hay for tok in ("节选", "excerpt", "clip", "cut")):
        return "excerpt"
    if path.suffix.lower() in LOSSLESS_SUFFIXES or any(tok in hay for tok in ("完整版", "完整", "full", "lossless", "无损", "extended", "original")):
        return "full_verified"
    if duration_s is not None and duration_s >= 75.0:
        return "full_verified"
    return "unknown"


def infer_license(path: Path) -> str | None:
    m = _LICENSE_RE.search(path.stem)
    return m.group(1).strip() if m else None


def canonical_track_group(title: str) -> str:
    """Normalize a BGM track title so preview/full/lossless editions group into one asset."""
    s = unicodedata.normalize("NFKC", title)
    # Remove trailing catalog/numeric suffixes like "-4816413" or parenthetical edition markers
    s = re.sub(r"[（(][^()（）]*(?:试听|完整|无损|管弦|官方|apple|preview|full|lossless|cc[- ]?by|cc0|flac|wav|mp3|ver|版)[^()（）]*[）)]", "", s, flags=re.I)
    s = re.sub(r"[-_]\d{5,}$", "", s)
    s = re.sub(r"\s+", " ", s).strip(" -_·")
    return vault.norm(s)


def _version_quality_rank(completeness: str, is_lossless: bool, bitrate_bps: int | None) -> tuple[int, int, int]:
    comp_score = {"full_verified": 3, "unknown": 2, "excerpt": 1, "preview_clip": 0}.get(completeness, 1)
    return (comp_score, 1 if is_lossless else 0, int(bitrate_bps or 0))


def _audio_view(conn, asset_id: str, *, with_versions: bool = False) -> dict[str, Any]:
    asset = vault._asset_view(conn, asset_id, with_versions=with_versions)
    prof = conn.execute("SELECT * FROM audio_profiles WHERE asset_id = ?", (asset_id,)).fetchone()
    if prof:
        p = vault._row(prof)
        p["loopable"] = bool(p.get("loopable"))
        p["is_lossless"] = bool(p.get("is_lossless"))
        p["has_vocals"] = None if p.get("has_vocals") is None else bool(p["has_vocals"])
        asset["audio"] = p
    cues = [dict(r) for r in conn.execute(
        "SELECT id, version_id, label, cue_kind, start_s, end_s, notes FROM audio_cues "
        "WHERE asset_id = ? ORDER BY start_s", (asset_id,))]
    asset["cues"] = cues
    usages = [dict(r) for r in conn.execute(
        "SELECT u.id, u.script_id, s.title AS script_title, u.scene_label, u.usage_role, u.in_s, u.out_s, "
        "u.gain_db, u.bgm_loudness_group FROM audio_usages u LEFT JOIN scripts s ON s.id = u.script_id "
        "WHERE u.asset_id = ? ORDER BY u.created_at DESC", (asset_id,))]
    asset["usages"] = usages
    warnings = []
    if prof and prof["track_completeness"] == "preview_clip":
        warnings.append("Current active version is a preview_clip; prefer a full_verified/lossless edition before final mix.")
    if warnings:
        asset["warnings"] = warnings
    return asset


def _reindex_audio(conn, asset_id: str) -> None:
    asset = vault._get(conn, "assets", asset_id)
    prof = conn.execute("SELECT * FROM audio_profiles WHERE asset_id = ?", (asset_id,)).fetchone()
    if not prof:
        return
    p = vault._row(prof)
    ver = conn.execute("SELECT path FROM asset_versions WHERE id = ?", (asset.get("current_version_id"),)).fetchone()
    fname = Path(ver[0]).name if ver else ""
    parts = [
        asset["title"], asset.get("category"), asset.get("description"), *asset["tags"],
        p["audio_role"], p.get("sfx_category"), *p.get("trigger_actions", []),
        p.get("pack_name"), p.get("artist"), p.get("album"), *p.get("moods", []),
        p.get("tempo_feel"), p.get("edition"), p.get("author"), p.get("license"), p.get("notes"), fname,
    ]
    vault._reindex(conn, "asset", asset_id, parts)


# --------------------------------------------------------------------------------------------------
# Core API
# --------------------------------------------------------------------------------------------------

def register_audio(
    path: str | Path,
    *,
    audio_role: str = "sfx",
    title: str | None = None,
    sfx_category: str | None = None,
    trigger_actions: list[str] | None = None,
    attack_type: str | None = None,
    loopable: bool | None = None,
    pack_name: str | None = None,
    artist: str | None = None,
    album: str | None = None,
    has_vocals: bool | None = None,
    moods: list[str] | None = None,
    tempo_feel: str | None = None,
    bpm: float | None = None,
    musical_key: str | None = None,
    edition: str | None = None,
    track_completeness: str | None = None,
    license: str | None = None,
    origin_url: str | None = None,
    author: str | None = None,
    notes: str | None = None,
    tags: list[str] | None = None,
    project_id: str | None = None,
    script_id: str | None = None,
    entity: str | None = None,
    reuse_scope: str | None = None,
    storage: str = "reference",
    group_bgm_versions: bool = True,
    force_current: bool = False,
) -> dict[str, Any]:
    vault._choice(audio_role, AUDIO_ROLES, "audio_role")
    if attack_type is not None:
        vault._choice(attack_type, ATTACK_TYPES, "attack_type")
    if track_completeness is not None:
        vault._choice(track_completeness, COMPLETENESS_VALUES, "track_completeness")
    p = Path(path)
    if not p.is_absolute():
        raise ValueError("Audio path must be absolute")
    p = p.resolve()
    if not p.is_file():
        raise ValueError(f"Audio file does not exist: {p}")

    specs = probe_audio_specs(p)
    credits = parse_sibling_credits(p)
    resolved_title = title or credits.get("title") or specs.get("_embedded_title") or p.stem
    resolved_artist = artist or specs.get("_embedded_artist")
    resolved_album = album or specs.get("_embedded_album")
    resolved_author = author or credits.get("author") or resolved_artist
    resolved_url = origin_url or credits.get("origin_url")
    resolved_license = license or credits.get("license") or infer_license(p)
    resolved_completeness = track_completeness or (
        infer_completeness(p, edition, specs.get("duration_s")) if audio_role == "bgm" else "full_verified"
    )
    resolved_loopable = bool(loopable) if loopable is not None else (audio_role == "ambience")
    resolved_scope = reuse_scope or ("universe" if project_id else "global")
    group_key = canonical_track_group(resolved_title) if audio_role == "bgm" else None
    triggers = vault._str_list(trigger_actions, "trigger_actions")
    mood_list = vault._str_list(moods, "moods")
    tag_list = vault._str_list([audio_role, *(tags or []), *( [sfx_category] if sfx_category else [] )], "tags")

    media_meta = {
        k: specs[k] for k in ("duration_s", "sample_rate", "channels", "codec", "bitrate_bps", "is_lossless")
        if specs.get(k) is not None
    }
    prov = {
        "audio_role": audio_role,
        "edition": edition,
        "track_completeness": resolved_completeness,
        "is_lossless": specs.get("is_lossless", False),
        "bitrate_bps": specs.get("bitrate_bps"),
        "license": resolved_license,
        "origin_url": resolved_url,
        "author": resolved_author,
    }

    with vault.connect(True) as conn:
        # Multi-version BGM grouping: attach preview/full/lossless editions of same song to one asset_id.
        grouped_aid = None
        if audio_role == "bgm" and group_bgm_versions and group_key:
            hit = conn.execute(
                "SELECT p.asset_id, p.track_completeness, p.is_lossless, p.bitrate_bps "
                "FROM audio_profiles p JOIN assets a ON a.id = p.asset_id "
                "WHERE p.audio_role = 'bgm' AND p.track_group_key = ? AND a.lifecycle = 'active' LIMIT 1",
                (group_key,),
            ).fetchone()
            if hit:
                grouped_aid = hit["asset_id"]
                existing_rank = _version_quality_rank(hit["track_completeness"], bool(hit["is_lossless"]), hit["bitrate_bps"])
                new_rank = _version_quality_rank(resolved_completeness, bool(specs.get("is_lossless")), specs.get("bitrate_bps"))
                promote = force_current or (new_rank >= existing_rank)
                vid = vault._add_version(conn, grouped_aid, p, storage=storage, provenance=prov,
                                         note=edition or resolved_completeness, make_current=promote, media=media_meta)
                if promote:
                    conn.execute(
                        "UPDATE audio_profiles SET edition=COALESCE(?, edition), track_completeness=?, "
                        "license=COALESCE(?, license), origin_url=COALESCE(?, origin_url), author=COALESCE(?, author), "
                        "artist=COALESCE(?, artist), album=COALESCE(?, album), duration_s=COALESCE(?, duration_s), "
                        "sample_rate=COALESCE(?, sample_rate), channels=COALESCE(?, channels), codec=COALESCE(?, codec), "
                        "bitrate_bps=COALESCE(?, bitrate_bps), is_lossless=?, updated_at=? WHERE asset_id=?",
                        (edition, resolved_completeness, resolved_license, resolved_url, resolved_author,
                         resolved_artist, resolved_album, specs.get("duration_s"), specs.get("sample_rate"),
                         specs.get("channels"), specs.get("codec"), specs.get("bitrate_bps"),
                         1 if specs.get("is_lossless") else 0, vault.now_iso(), grouped_aid),
                    )
                _reindex_audio(conn, grouped_aid)
                view = _audio_view(conn, grouped_aid, with_versions=True)
                view["version_id"] = vid
                view["grouped_into_existing"] = True
                view["promoted_to_current"] = promote
                if resolved_completeness == "preview_clip":
                    view.setdefault("warnings", []).append(
                        "Registered file looks like a preview_clip; full/lossless version remains preferred when present."
                    )
                return view

        aid, vid, created = vault.register_asset(
            conn, p, title=resolved_title, asset_tier="origin", kind="audio",
            category=sfx_category or audio_role, reuse_scope=resolved_scope,
            project_id=project_id, script_id=script_id, entity=entity,
            tags=tag_list, description=notes, storage=storage, provenance=prov,
            usage_role=audio_role, media=media_meta,
        )
        ts = vault.now_iso()
        old = conn.execute("SELECT * FROM audio_profiles WHERE asset_id = ?", (aid,)).fetchone()
        if old:
            old_d = vault._row(old)
            triggers = vault._str_list([*old_d.get("trigger_actions", []), *triggers], "trigger_actions")
            mood_list = vault._str_list([*old_d.get("moods", []), *mood_list], "moods")
            conn.execute(
                "UPDATE audio_profiles SET audio_role=?, sfx_category=COALESCE(?, sfx_category), trigger_actions_json=?, "
                "attack_type=COALESCE(?, attack_type), loopable=?, pack_name=COALESCE(?, pack_name), "
                "artist=COALESCE(?, artist), album=COALESCE(?, album), has_vocals=COALESCE(?, has_vocals), moods_json=?, "
                "tempo_feel=COALESCE(?, tempo_feel), bpm=COALESCE(?, bpm), musical_key=COALESCE(?, musical_key), "
                "edition=COALESCE(?, edition), track_completeness=?, license=COALESCE(?, license), "
                "origin_url=COALESCE(?, origin_url), author=COALESCE(?, author), notes=COALESCE(?, notes), "
                "duration_s=COALESCE(?, duration_s), sample_rate=COALESCE(?, sample_rate), channels=COALESCE(?, channels), "
                "codec=COALESCE(?, codec), bitrate_bps=COALESCE(?, bitrate_bps), is_lossless=?, "
                "track_group_key=COALESCE(?, track_group_key), updated_at=? WHERE asset_id=?",
                (audio_role, sfx_category, vault._json(triggers), attack_type, 1 if resolved_loopable else 0, pack_name,
                 resolved_artist, resolved_album, None if has_vocals is None else (1 if has_vocals else 0),
                 vault._json(mood_list), tempo_feel, bpm, musical_key, edition, resolved_completeness, resolved_license,
                 resolved_url, resolved_author, notes, specs.get("duration_s"), specs.get("sample_rate"),
                 specs.get("channels"), specs.get("codec"), specs.get("bitrate_bps"),
                 1 if specs.get("is_lossless") else 0, group_key, ts, aid),
            )
        else:
            conn.execute(
                "INSERT INTO audio_profiles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (aid, audio_role, sfx_category, vault._json(triggers), attack_type, 1 if resolved_loopable else 0,
                 pack_name, resolved_artist, resolved_album, None if has_vocals is None else (1 if has_vocals else 0),
                 vault._json(mood_list), tempo_feel, bpm, musical_key, edition, resolved_completeness,
                 resolved_license, resolved_url, resolved_author, notes, specs.get("duration_s"),
                 specs.get("sample_rate"), specs.get("channels"), specs.get("codec"), specs.get("bitrate_bps"),
                 1 if specs.get("is_lossless") else 0, group_key, ts),
            )
        if audio_role == "voiceprint" and entity:
            eid = vault.resolve_entity_id(conn, entity)
            conn.execute("UPDATE entities SET default_voice_asset_id = COALESCE(default_voice_asset_id, ?), updated_at = ? "
                         "WHERE id = ?", (aid, ts, eid))
        _reindex_audio(conn, aid)
        view = _audio_view(conn, aid, with_versions=True)
        view["created"] = created
        view["version_id"] = vid
        return view


def import_folder(
    folder_path: str | Path,
    *,
    audio_role: str = "sfx",
    sfx_category: str | None = None,
    pack_name: str | None = None,
    tags: list[str] | None = None,
    project_id: str | None = None,
    reuse_scope: str | None = None,
    recursive: bool = True,
) -> dict[str, Any]:
    """Batch-import an editing SFX / BGM / ambience / voiceprint folder, preserving subdir categories & credit files."""
    vault._choice(audio_role, AUDIO_ROLES, "audio_role")
    root = Path(vault._text(str(folder_path), "folder_path"))
    if not root.is_absolute() or not root.is_dir():
        raise ValueError("folder_path must be an existing absolute directory")
    imported, skipped = [], []
    walker = os.walk(root) if recursive else [(str(root), [], os.listdir(root))]
    for cur, dirs, files in walker:
        if recursive:
            dirs[:] = [d for d in dirs if d not in vault.SKIP_DIRS and not d.startswith(".")]
        cur_p = Path(cur)
        sub_cat = sfx_category
        if sub_cat is None and audio_role == "sfx" and cur_p != root:
            sub_cat = cur_p.relative_to(root).as_posix()
        for name in sorted(files):
            fp = cur_p / name
            if not fp.is_file() or fp.suffix.lower() not in vault.AUDIO_SUFFIXES:
                continue
            try:
                res = register_audio(
                    fp, audio_role=audio_role, sfx_category=sub_cat,
                    pack_name=pack_name or root.name, tags=tags,
                    project_id=project_id, reuse_scope=reuse_scope,
                )
                imported.append({"asset_id": res["id"], "title": res["title"], "path": str(fp),
                                 "completeness": res.get("audio", {}).get("track_completeness"),
                                 "is_lossless": res.get("audio", {}).get("is_lossless")})
            except Exception as exc:
                skipped.append({"path": str(fp), "error": str(exc)})
    return {"folder": str(root), "audio_role": audio_role, "imported_count": len(imported),
            "imported": imported, "skipped": skipped}


def import_legacy(index_path: str | Path, *, project_id: str | None = None) -> dict[str, Any]:
    """Losslessly import an existing ``edit-audio-library.json`` into Studio Vault."""
    p = Path(vault._text(str(index_path), "index_path"))
    if p.is_dir():
        p = p / "edit-audio-library.json"
    if not p.is_absolute() or not p.is_file():
        raise ValueError(f"Legacy audio library not found: {p}")
    doc = json.loads(p.read_text(encoding="utf-8-sig"))
    assets = doc.get("assets")
    if not isinstance(assets, list):
        raise ValueError("Invalid edit-audio-library.json format")
    imported, missing = [], []
    for row in assets:
        if not isinstance(row, dict) or not row.get("path"):
            continue
        fp = (p.parent / row["path"]).resolve() if not os.path.isabs(row["path"]) else Path(row["path"]).resolve()
        if not fp.is_file():
            missing.append(str(fp))
            continue
        role = row.get("kind") if row.get("kind") in AUDIO_ROLES else "bgm"
        res = register_audio(
            fp, audio_role=role, title=row.get("title"), artist=row.get("artist"),
            tags=row.get("tags") or [], notes=row.get("origin"), project_id=project_id,
        )
        imported.append({"asset_id": res["id"], "title": res["title"], "path": str(fp)})
    return {"index": str(p), "imported_count": len(imported), "imported": imported, "missing": missing}


def studio_audio(action: str, **kw) -> dict[str, Any]:
    if action == "register":
        return register_audio(
            vault._text(kw.get("path"), "path"),
            audio_role=kw.get("audio_role") or "sfx",
            title=kw.get("title"),
            sfx_category=kw.get("sfx_category"),
            trigger_actions=kw.get("trigger_actions"),
            attack_type=kw.get("attack_type"),
            loopable=kw.get("loopable"),
            pack_name=kw.get("pack_name"),
            artist=kw.get("artist"),
            album=kw.get("album"),
            has_vocals=kw.get("has_vocals"),
            moods=kw.get("moods"),
            tempo_feel=kw.get("tempo_feel"),
            bpm=kw.get("bpm"),
            musical_key=kw.get("musical_key"),
            edition=kw.get("edition"),
            track_completeness=kw.get("track_completeness"),
            license=kw.get("license"),
            origin_url=kw.get("origin_url"),
            author=kw.get("author"),
            notes=kw.get("notes"),
            tags=kw.get("tags"),
            project_id=kw.get("project_id"),
            script_id=kw.get("script_id"),
            entity=kw.get("entity"),
            reuse_scope=kw.get("reuse_scope"),
            storage=kw.get("storage") or "reference",
            group_bgm_versions=bool(kw.get("group_bgm_versions", True)),
            force_current=bool(kw.get("force_current", False)),
        )
    if action == "import_folder":
        return import_folder(
            kw.get("folder_path"), audio_role=kw.get("audio_role") or "sfx",
            sfx_category=kw.get("sfx_category"), pack_name=kw.get("pack_name"),
            tags=kw.get("tags"), project_id=kw.get("project_id"),
            reuse_scope=kw.get("reuse_scope"), recursive=bool(kw.get("recursive", True)),
        )
    if action == "import_legacy":
        return import_legacy(kw.get("index_path"), project_id=kw.get("project_id"))
    if action == "update":
        with vault.connect(True) as conn:
            aid = vault.resolve_asset_id(conn, vault._text(kw.get("asset"), "asset"))
            old = conn.execute("SELECT * FROM audio_profiles WHERE asset_id = ?", (aid,)).fetchone()
            if not old:
                raise ValueError(f"Asset is not registered in studio_audio: {aid}")
            d = vault._row(old)
            triggers = vault._str_list(kw["trigger_actions"], "trigger_actions") if kw.get("trigger_actions") is not None else d["trigger_actions"]
            moods = vault._str_list(kw["moods"], "moods") if kw.get("moods") is not None else d["moods"]
            if kw.get("attack_type") is not None:
                vault._choice(kw["attack_type"], ATTACK_TYPES, "attack_type")
            if kw.get("track_completeness") is not None:
                vault._choice(kw["track_completeness"], COMPLETENESS_VALUES, "track_completeness")
            conn.execute(
                "UPDATE audio_profiles SET sfx_category=?, trigger_actions_json=?, attack_type=?, loopable=?, pack_name=?, "
                "artist=?, album=?, has_vocals=?, moods_json=?, tempo_feel=?, bpm=?, musical_key=?, edition=?, "
                "track_completeness=?, license=?, origin_url=?, author=?, notes=?, updated_at=? WHERE asset_id=?",
                (kw.get("sfx_category", d["sfx_category"]), vault._json(triggers),
                 kw.get("attack_type", d["attack_type"]),
                 1 if kw.get("loopable", bool(d["loopable"])) else 0,
                 kw.get("pack_name", d["pack_name"]), kw.get("artist", d["artist"]), kw.get("album", d["album"]),
                 d["has_vocals"] if "has_vocals" not in kw else (None if kw["has_vocals"] is None else (1 if kw["has_vocals"] else 0)),
                 vault._json(moods), kw.get("tempo_feel", d["tempo_feel"]), kw.get("bpm", d["bpm"]),
                 kw.get("musical_key", d["musical_key"]), kw.get("edition", d["edition"]),
                 kw.get("track_completeness", d["track_completeness"]), kw.get("license", d["license"]),
                 kw.get("origin_url", d["origin_url"]), kw.get("author", d["author"]), kw.get("notes", d["notes"]),
                 vault.now_iso(), aid),
            )
            if kw.get("title") or kw.get("tags") is not None:
                cur_a = vault._get(conn, "assets", aid)
                conn.execute("UPDATE assets SET title=?, tags_json=?, updated_at=? WHERE id=?",
                             (kw.get("title") or cur_a["title"],
                              vault._json(vault._str_list(kw["tags"], "tags") if kw.get("tags") is not None else cur_a["tags"]),
                              vault.now_iso(), aid))
            _reindex_audio(conn, aid)
            return _audio_view(conn, aid, with_versions=True)
    if action == "add_cue":
        label = vault._text(kw.get("label"), "label")
        start_s = kw.get("start_s")
        if not isinstance(start_s, (int, float)) or start_s < 0:
            raise ValueError("start_s must be a nonnegative number")
        end_s = kw.get("end_s")
        if end_s is not None and (not isinstance(end_s, (int, float)) or end_s < start_s):
            raise ValueError("end_s must be >= start_s")
        with vault.connect(True) as conn:
            aid = vault.resolve_asset_id(conn, vault._text(kw.get("asset"), "asset"))
            vid = kw.get("version_id") or conn.execute("SELECT current_version_id FROM assets WHERE id = ?", (aid,)).fetchone()[0]
            cid = vault.new_id("cue")
            conn.execute("INSERT INTO audio_cues VALUES (?,?,?,?,?,?,?, ?,?)",
                         (cid, aid, vid, label, kw.get("cue_kind") or "custom", float(start_s),
                          float(end_s) if end_s is not None else None, kw.get("notes"), vault.now_iso()))
            return {"cue_id": cid, "asset": _audio_view(conn, aid)}
    if action == "search":
        return search_audio(**kw)
    if action == "usage":
        if kw.get("record") or kw.get("script_id"):
            with vault.connect(True) as conn:
                aid = vault.resolve_asset_id(conn, vault._text(kw.get("asset"), "asset"))
                prof = conn.execute("SELECT audio_role FROM audio_profiles WHERE asset_id = ?", (aid,)).fetchone()
                role = kw.get("usage_role") or (prof["audio_role"] if prof else "sfx")
                sid = vault.resolve_script(conn, kw.get("script_id"))
                vid = kw.get("version_id") or conn.execute("SELECT current_version_id FROM assets WHERE id = ?", (aid,)).fetchone()[0]
                uid = vault.new_id("aus")
                conn.execute("INSERT INTO audio_usages VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                             (uid, aid, vid, sid, kw.get("scene_label"), role, kw.get("in_s"), kw.get("out_s"),
                              kw.get("gain_db"), kw.get("bgm_loudness_group"), kw.get("notes"), vault.now_iso()))
                if sid:
                    vault.bind_asset(conn, sid, aid, usage_role=role, scene_label=kw.get("scene_label"))
                return {"usage_id": uid, "asset": _audio_view(conn, aid)}
        with vault.connect() as conn:
            aid = vault.resolve_asset_id(conn, vault._text(kw.get("asset"), "asset"))
            return {"asset_id": aid, "usages": _audio_view(conn, aid)["usages"]}
    if action == "check_reuse":
        with vault.connect() as conn:
            aid = vault.resolve_asset_id(conn, vault._text(kw.get("asset"), "asset"))
            target_sid = vault.resolve_script(conn, kw.get("script_id"))
            view = _audio_view(conn, aid)
            usages = view["usages"]
            other_scripts = [u for u in usages if u.get("script_id") and u["script_id"] != target_sid]
            same_script = [u for u in usages if target_sid and u.get("script_id") == target_sid]
            return {
                "asset_id": aid,
                "title": view["title"],
                "collision": bool(other_scripts),
                "other_script_usages": other_scripts,
                "current_script_usages": same_script,
                "total_usages": len(usages),
                "warnings": view.get("warnings", []),
            }
    if action == "bind_theme":
        with vault.connect(True) as conn:
            aid = vault.resolve_asset_id(conn, vault._text(kw.get("asset"), "asset"))
            eid = vault.resolve_entity_id(conn, vault._text(kw.get("entity"), "entity"))
            prof = conn.execute("SELECT audio_role FROM audio_profiles WHERE asset_id = ?", (aid,)).fetchone()
            role = kw.get("role") or (prof["audio_role"] if prof else "bgm")
            col = {"bgm": "theme_asset_id", "ambience": "default_ambience_asset_id",
                   "voiceprint": "default_voice_asset_id"}.get(role, "theme_asset_id")
            conn.execute(f"UPDATE entities SET {col} = ?, updated_at = ? WHERE id = ?", (aid, vault.now_iso(), eid))
            return {"entity_id": eid, "asset_id": aid, "bound_field": col}
    raise ValueError(f"Unsupported studio_audio action: {action}")


def search_audio(**kw) -> dict[str, Any]:
    limit, offset = vault._limit(kw.get("limit"), kw.get("offset"), maximum=200)
    query = kw.get("query") or kw.get("trigger_action")
    clauses, params = ["a.lifecycle = 'active'"], []
    if kw.get("audio_role"):
        vault._choice(kw["audio_role"], AUDIO_ROLES, "audio_role")
        clauses.append("p.audio_role = ?")
        params.append(kw["audio_role"])
    if kw.get("sfx_category"):
        clauses.append("LOWER(COALESCE(p.sfx_category, '')) LIKE ?")
        params.append("%" + vault.norm(kw["sfx_category"]) + "%")
    if kw.get("attack_type"):
        vault._choice(kw["attack_type"], ATTACK_TYPES, "attack_type")
        clauses.append("p.attack_type = ?")
        params.append(kw["attack_type"])
    if kw.get("loopable") is not None:
        clauses.append("p.loopable = ?")
        params.append(1 if kw["loopable"] else 0)
    if kw.get("has_vocals") is not None:
        clauses.append("p.has_vocals = ?")
        params.append(1 if kw["has_vocals"] else 0)
    if kw.get("is_lossless") is not None:
        clauses.append("p.is_lossless = ?")
        params.append(1 if kw["is_lossless"] else 0)
    if kw.get("full_only"):
        clauses.append("p.track_completeness != 'preview_clip'")
    if kw.get("pack_name"):
        clauses.append("LOWER(COALESCE(p.pack_name, '')) LIKE ?")
        params.append("%" + vault.norm(kw["pack_name"]) + "%")
    if kw.get("min_duration_s") is not None:
        clauses.append("p.duration_s >= ?")
        params.append(float(kw["min_duration_s"]))
    if kw.get("max_duration_s") is not None:
        clauses.append("p.duration_s <= ?")
        params.append(float(kw["max_duration_s"]))
    if kw.get("mood"):
        clauses.append("LOWER(p.moods_json) LIKE ?")
        params.append("%" + vault.norm(kw["mood"]) + "%")
    for tag in vault._str_list(kw.get("tags"), "tags"):
        clauses.append("(LOWER(a.tags_json) LIKE ? OR LOWER(p.trigger_actions_json) LIKE ?)")
        like = "%" + vault.norm(tag) + "%"
        params += [like, like]

    with vault.connect() as conn:
        if kw.get("entity"):
            clauses.append("a.entity_id = ?")
            params.append(vault.resolve_entity_id(conn, kw["entity"]))
        if kw.get("script_id"):
            sid = vault.resolve_script(conn, kw["script_id"])
            clauses.append("(a.id IN (SELECT asset_id FROM audio_usages WHERE script_id = ?) "
                           "OR a.id IN (SELECT asset_id FROM script_assets WHERE script_id = ?))")
            params += [sid, sid]
        if query:
            ids = [i for i in vault.fts_ids(conn, str(query), ["asset"], limit=5000)]
            if not ids:
                return {"items": [], "total": 0, "suggested_sfx_categories": list(SUGGESTED_SFX_CATEGORIES)}
            clauses.append("a.id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(ids))
        where = " AND ".join(clauses)
        rows = conn.execute(
            f"SELECT a.id FROM audio_profiles p JOIN assets a ON a.id = p.asset_id "
            f"WHERE {where} ORDER BY p.is_lossless DESC, (p.track_completeness = 'full_verified') DESC, "
            f"a.updated_at DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        items = [_audio_view(conn, r[0], with_versions=bool(kw.get("with_versions"))) for r in rows]
    return {"items": items, "total": len(items), "suggested_sfx_categories": list(SUGGESTED_SFX_CATEGORIES)}
