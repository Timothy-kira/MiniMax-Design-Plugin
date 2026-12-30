# -*- coding: utf-8 -*-
"""Cross-agent JSON binding manifest between storyboard prompt Markdown files and their assets.

Each storyboard/prompt Markdown file ``<name>.md`` gets a sibling JSON manifest
``<name>.assets.json`` recording the exact ordered ``@图片N`` / ``@视频N`` / ``@音频N``
asset slots, local file paths, SHA-256 checksums, dimensions, character attribution, and
MiniMax Design project/composition/resource/version IDs.

Because the manifest sits right beside the prompt in plain UTF-8 JSON, ANY agent
(Antigravity, Codex, MiniMax Code, Doubao Work) can resolve a prompt's exact ordered
assets in one call with live drift and missing-file diagnostics, without re-scanning
workspaces or guessing across Design projects.
"""

from __future__ import annotations

from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import struct
import subprocess
from typing import Any

import controller

SCHEMA = "minimax-design.prompt-assets.v1"
SEQUENCE_SCHEMA = "minimax-design.prompt-sequence.v1"
SIDECAR_SUFFIX = ".assets.json"
SEQUENCE_FILENAME = "prompt-sequence.json"
REVISIONS_DIRNAME = ".doc-revisions"
VALID_KINDS = ("image", "video", "audio")
VALID_DOC_KINDS = ("prompt", "script")
VALID_LIFECYCLES = ("active", "draft", "superseded", "discarded")
INACTIVE_LIFECYCLES = frozenset({"superseded", "discarded"})
KIND_PREFIX = {"image": "图片", "video": "视频", "audio": "音频"}
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
SHOT_ROW_RE = re.compile(r"^\|\s*(?:\*\*)?(\d+(?:\.\d{1,3})?\s*[–—-]\s*\d+(?:\.\d{1,3})?\s*秒)(?:\*\*)?\s*\|")
PREFIX_KIND = {v: k for k, v in KIND_PREFIX.items()}

# Matches @图片1 / @视频2 / @音频3 anywhere in a prompt
TAG_RE = re.compile(r"@(图片|视频|音频)(\d+)")
# Matches bullet role lines like: "- @图片1 Spencer 角色图..." or "- **@图片1**：..."
ROLE_BULLET_RE = re.compile(
    r"(?m)^[ \t]*[-*][ \t]+(?:\*\*)?(@(?:图片|视频|音频)\d+)(?:\*\*)?[ \t\u3000:：|｜-]+([^\r\n]+)"
)
# Matches markdown table rows like: "| @图片1 | Spencer 角色图 | ..."
ROLE_TABLE_RE = re.compile(
    r"(?m)^[ \t]*\|[ \t]*(?:\*\*)?(@(?:图片|视频|音频)\d+)(?:\*\*)?[ \t]*\|[ \t]*([^|\r\n]+)\|"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _image_dimensions(path: Path) -> tuple[int, int] | None:
    """Zero-dependency stdlib header probe for PNG / JPEG / WebP image dimensions."""
    try:
        with path.open("rb") as fh:
            head = fh.read(32)
            if len(head) < 24:
                return None
            # PNG
            if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
                w, h = struct.unpack(">II", head[16:24])
                return (int(w), int(h)) if w > 0 and h > 0 else None
            # WebP (VP8 / VP8L / VP8X)
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                chunk = head[12:16]
                if chunk == b"VP8X" and len(head) >= 30:
                    w = 1 + int.from_bytes(head[24:27], "little")
                    h = 1 + int.from_bytes(head[27:30], "little")
                    return (w, h)
                if chunk == b"VP8 " and len(head) >= 30 and head[23:26] == b"\x9d\x01\x2a":
                    w, h = struct.unpack("<HH", head[26:30])
                    return (w & 0x3FFF, h & 0x3FFF)
                if chunk == b"VP8L" and len(head) >= 25:
                    b0, b1, b2, b3 = head[21:25]
                    w = 1 + (((b1 & 0x3F) << 8) | b0)
                    h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
                    return (w, h)
            # JPEG
            if head[:2] == b"\xff\xd8":
                fh.seek(2)
                while True:
                    byte = fh.read(1)
                    if not byte:
                        return None
                    while byte == b"\xff":
                        marker = fh.read(1)
                        if not marker:
                            return None
                        if marker != b"\xff":
                            byte = marker
                            break
                    m = byte[0]
                    if m in (0xD8, 0xD9, 0x01) or (0xD0 <= m <= 0xD7):
                        continue
                    seg_len_b = fh.read(2)
                    if len(seg_len_b) < 2:
                        return None
                    seg_len = struct.unpack(">H", seg_len_b)[0]
                    if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        sof = fh.read(5)
                        if len(sof) < 5:
                            return None
                        h, w = struct.unpack(">HH", sof[1:5])
                        return (int(w), int(h)) if w > 0 and h > 0 else None
                    if seg_len < 2:
                        return None
                    fh.seek(seg_len - 2, os.SEEK_CUR)
    except OSError:
        return None
    return None


def _require_abs_path(value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty absolute path")
    p = Path(value)
    if not p.is_absolute():
        raise ValueError(f"{label} must be an absolute path: {value}")
    return p


def resolve_pair(prompt_or_binding: str) -> tuple[Path, Path]:
    """Return ``(prompt_md_path, binding_json_path)`` from either a ``.md`` or ``.assets.json`` path."""
    p = _require_abs_path(prompt_or_binding, "prompt_path")
    name = p.name
    if name.lower().endswith(SIDECAR_SUFFIX):
        stem = name[: -len(SIDECAR_SUFFIX)]
        binding = p
        prompt = p.with_name(f"{stem}.md")
    elif p.suffix.lower() == ".md":
        prompt = p
        binding = p.with_name(f"{p.stem}{SIDECAR_SUFFIX}")
    else:
        raise ValueError("prompt_path must point to a .md prompt or its sibling .assets.json manifest")
    return prompt, binding


def _binding_lock(binding_path: Path):
    lock_root = controller.ROOT / "editorial" / "prompt-binding-locks"
    lock_root.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(os.path.normcase(str(binding_path)).encode("utf-8")).hexdigest()
    return controller.exclusive_file_lock(
        lock_root / f"{key}.lock",
        "Another operation is updating this prompt asset binding manifest; retry shortly",
    )


def parse_prompt_tags(text: str) -> tuple[list[str], dict[str, str]]:
    """Extract ordered unique ``@图片N``/``@视频N``/``@音频N`` tags and role descriptions from prompt text."""
    roles: dict[str, str] = {}
    for pattern in (ROLE_BULLET_RE, ROLE_TABLE_RE):
        for tag, desc in pattern.findall(text):
            cleaned = desc.strip().strip("*").strip()
            if tag not in roles and cleaned:
                roles[tag] = cleaned

    seen: set[str] = set()
    ordered: list[tuple[int, int, str]] = []
    kind_order = {"图片": 0, "视频": 1, "音频": 2}
    for prefix, num_str in TAG_RE.findall(text):
        tag = f"@{prefix}{int(num_str)}"
        if tag not in seen:
            seen.add(tag)
            ordered.append((kind_order[prefix], int(num_str), tag))
    ordered.sort()
    return [tag for _, _, tag in ordered], roles


def _normalize_tag_and_slot(entry: dict[str, Any], next_slot: dict[str, int]) -> tuple[str, int, str]:
    raw_tag = entry.get("tag")
    raw_kind = entry.get("kind")
    raw_slot = entry.get("slot")

    parsed_kind = None
    parsed_slot = None
    if isinstance(raw_tag, str) and raw_tag.strip():
        m = TAG_RE.fullmatch(raw_tag.strip())
        if m:
            parsed_kind = PREFIX_KIND[m.group(1)]
            parsed_slot = int(m.group(2))

    kind = raw_kind if isinstance(raw_kind, str) and raw_kind in VALID_KINDS else (parsed_kind or "image")
    if raw_kind is not None and raw_kind not in VALID_KINDS:
        raise ValueError(f"Asset kind must be one of {VALID_KINDS}, got {raw_kind!r}")

    if raw_slot is not None:
        if type(raw_slot) is not int or raw_slot < 1:
            raise ValueError(f"Asset slot must be a positive integer, got {raw_slot!r}")
        slot = raw_slot
    elif parsed_slot is not None:
        slot = parsed_slot
    else:
        slot = next_slot[kind]
    next_slot[kind] = max(next_slot[kind], slot + 1)

    tag = raw_tag.strip() if isinstance(raw_tag, str) and raw_tag.strip() else f"@{KIND_PREFIX[kind]}{slot}"
    return kind, slot, tag


def _try_resolve_vault_path(asset_id: str | None, version_id: str | None) -> str | None:
    if not (isinstance(asset_id, str) and asset_id.strip()) and not (isinstance(version_id, str) and version_id.strip()):
        return None
    try:
        import asset_vault

        return asset_vault.resolve_asset_file_path(asset_id=asset_id, version_id=version_id)
    except Exception:
        return None


def _normalize_asset_path(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip()
    if os.name != "nt" and PureWindowsPath(cleaned).anchor and not Path(cleaned).is_absolute():
        return PureWindowsPath(cleaned).as_posix()
    p = Path(cleaned)
    return str(p.resolve()) if p.exists() else str(p)


def _sync_summary(prompt_tags: list[str], bound_tags: list[str]) -> dict[str, Any]:
    p_set = set(prompt_tags)
    b_set = set(bound_tags)
    missing = [t for t in prompt_tags if t not in b_set]
    extra = [t for t in bound_tags if t not in p_set]
    return {
        "prompt_tags": prompt_tags,
        "bound_tags": bound_tags,
        "missing_in_binding": missing,
        "extra_in_binding": extra,
        "in_sync": (not missing and not extra) if prompt_tags else True,
    }


def _validate_lifecycle(value: str | None, *, default: str = "active") -> str:
    if value is None:
        return default
    if not isinstance(value, str) or value not in VALID_LIFECYCLES:
        raise ValueError(f"lifecycle must be one of {VALID_LIFECYCLES}, got {value!r}")
    return value


def _validate_doc_kind(value: str | None, *, default: str = "prompt") -> str:
    if value is None:
        return default
    if not isinstance(value, str) or value not in VALID_DOC_KINDS:
        raise ValueError(f"doc_kind must be one of {VALID_DOC_KINDS}, got {value!r}")
    return value


def _write_snapshot(prompt_md: Path, raw_bytes: bytes, sha_hex: str) -> str:
    """Persist a content-addressed immutable UTF-8 snapshot under ``.doc-revisions/``."""
    rev_dir = prompt_md.parent / REVISIONS_DIRNAME
    rev_dir.mkdir(parents=True, exist_ok=True)
    snap_name = f"{sha_hex[:16]}.md"
    snap_path = rev_dir / snap_name
    if not snap_path.is_file():
        tmp = rev_dir / f".{snap_name}.tmp"
        tmp.write_bytes(raw_bytes)
        os.replace(tmp, snap_path)
    return f"{REVISIONS_DIRNAME}/{snap_name}"


def _append_revision(
    doc: dict[str, Any],
    prompt_md: Path,
    *,
    lifecycle: str,
    summary: str | None = None,
    updated_by: str | None = None,
    force_record: bool = False,
) -> dict[str, Any] | None:
    """Record a version entry & snapshot whenever the document content changed (or forced)."""
    revisions = doc.get("revisions")
    if not isinstance(revisions, list):
        revisions = []
        doc["revisions"] = revisions

    if not prompt_md.is_file():
        return None
    raw_bytes = prompt_md.read_bytes()
    sha_hex = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8", errors="replace")
    tags, _ = parse_prompt_tags(text)
    snap_rel = _write_snapshot(prompt_md, raw_bytes, sha_hex)

    last = revisions[-1] if revisions else None
    content_changed = (last is None) or (last.get("sha256") != sha_hex)
    lifecycle_changed = (last is not None) and (last.get("lifecycle") != lifecycle)
    if not content_changed and not lifecycle_changed and not force_record:
        return last

    rev_num = len(revisions) + 1
    entry: dict[str, Any] = {
        "rev": f"v{rev_num}",
        "recorded_at": _now_iso(),
        "lifecycle": lifecycle,
        "sha256": sha_hex,
        "snapshot": snap_rel,
        "lines": len(text.splitlines()),
        "bytes": len(raw_bytes),
        "asset_tags": tags,
    }
    if isinstance(summary, str) and summary.strip():
        entry["summary"] = summary.strip()
    elif last is None:
        entry["summary"] = "初始版本记录"
    elif content_changed:
        entry["summary"] = "内容更新"
    else:
        entry["summary"] = f"状态变更为 {lifecycle}"
    if isinstance(updated_by, str) and updated_by.strip():
        entry["updated_by"] = updated_by.strip()

    revisions.append(entry)
    doc["current_rev"] = entry["rev"]
    doc["prompt_sha256"] = sha_hex
    return entry


def snapshot_document_version(
    prompt_path: str,
    *,
    summary: str | None = None,
    doc_kind: str | None = None,
    lifecycle: str | None = None,
    superseded_by: str | None = None,
    discard_reason: str | None = None,
    episode: str | None = None,
    notes: str | None = None,
    updated_by: str | None = None,
) -> dict[str, Any]:
    """Record a named revision snapshot for a script or prompt ``.md`` without rewriting assets."""
    prompt_md, binding_file = resolve_pair(prompt_path)
    if binding_file.is_symlink():
        raise ValueError("Binding manifest must be a local file, not a symbolic link")
    if not prompt_md.is_file():
        raise ValueError(f"Document does not exist: {prompt_md}")

    with _binding_lock(binding_file):
        if binding_file.is_file():
            doc = controller.read_json(binding_file)
            if not isinstance(doc, dict):
                raise ValueError(f"Invalid manifest: {binding_file}")
        else:
            doc = {
                "schema": SCHEMA,
                "doc_kind": _validate_doc_kind(doc_kind, default="prompt"),
                "lifecycle": _validate_lifecycle(lifecycle, default="active"),
                "prompt_path": str(prompt_md),
                "assets": [],
                "revisions": [],
            }
        if doc_kind is not None:
            doc["doc_kind"] = _validate_doc_kind(doc_kind)
        elif "doc_kind" not in doc:
            doc["doc_kind"] = "prompt"
        state = _validate_lifecycle(lifecycle, default=doc.get("lifecycle", "active"))
        doc["lifecycle"] = state
        doc["updated_at"] = _now_iso()
        if isinstance(updated_by, str) and updated_by.strip():
            doc["updated_by"] = updated_by.strip()
        if isinstance(episode, str) and episode.strip():
            doc["episode"] = episode.strip()
        if superseded_by:
            doc["superseded_by"] = str(_require_abs_path(superseded_by, "superseded_by"))
        elif state in ("active", "draft"):
            doc.pop("superseded_by", None)
        if isinstance(discard_reason, str) and discard_reason.strip():
            doc["discard_reason"] = discard_reason.strip()
        elif state in ("active", "draft"):
            doc.pop("discard_reason", None)
        if isinstance(notes, str) and notes.strip():
            doc["notes"] = notes.strip()

        rev = _append_revision(
            doc, prompt_md, lifecycle=state, summary=summary, updated_by=updated_by, force_record=bool(summary)
        )
        binding_file.parent.mkdir(parents=True, exist_ok=True)
        controller.save(binding_file, doc)

    return {
        "status": "snapshotted",
        "doc_kind": doc.get("doc_kind", "prompt"),
        "lifecycle": state,
        "usable": state not in INACTIVE_LIFECYCLES,
        "current_rev": doc.get("current_rev"),
        "revision_count": len(doc.get("revisions", [])),
        "latest_revision": rev,
        "binding_path": str(binding_file),
        "prompt_path": str(prompt_md),
    }


def get_document_history(prompt_path: str) -> dict[str, Any]:
    """Return the complete revision ledger for a prompt or script Markdown file."""
    prompt_md, binding_file = resolve_pair(prompt_path)
    prompt_exists = prompt_md.is_file()
    live_sha = _file_sha256(prompt_md) if prompt_exists else None

    if not binding_file.is_file():
        return {
            "status": "untracked",
            "doc_kind": "prompt",
            "lifecycle": "active",
            "usable": True,
            "prompt_path": str(prompt_md),
            "binding_path": str(binding_file),
            "prompt_exists": prompt_exists,
            "revision_count": 0,
            "has_unrecorded_changes": prompt_exists,
            "revisions": [],
        }

    doc = controller.read_json(binding_file)
    if not isinstance(doc, dict):
        raise ValueError(f"Invalid manifest: {binding_file}")
    revisions = doc.get("revisions") if isinstance(doc.get("revisions"), list) else []
    lifecycle = doc.get("lifecycle", "active")
    last_sha = revisions[-1].get("sha256") if revisions else doc.get("prompt_sha256")
    has_unrecorded = bool(prompt_exists and live_sha and last_sha != live_sha)
    return {
        "status": "tracked" if revisions else "no_revisions",
        "doc_kind": doc.get("doc_kind", "prompt"),
        "lifecycle": lifecycle,
        "usable": lifecycle not in INACTIVE_LIFECYCLES,
        **({"superseded_by": doc["superseded_by"]} if doc.get("superseded_by") else {}),
        **({"discard_reason": doc["discard_reason"]} if doc.get("discard_reason") else {}),
        "prompt_path": str(prompt_md),
        "binding_path": str(binding_file),
        "prompt_exists": prompt_exists,
        "current_rev": doc.get("current_rev"),
        "revision_count": len(revisions),
        "has_unrecorded_changes": has_unrecorded,
        "revisions": revisions,
    }


def _load_revision_text(prompt_md: Path, revisions: list[dict[str, Any]], rev_spec: str) -> tuple[str, str]:
    """Resolve ``rev_spec`` ('live', 'latest', 'prev', or 'vN') -> ``(label, text)``."""
    spec = rev_spec.strip().lower()
    if spec == "live":
        if not prompt_md.is_file():
            raise ValueError(f"Live document does not exist: {prompt_md}")
        return f"{prompt_md.name} (live)", prompt_md.read_text(encoding="utf-8", errors="replace")
    target = None
    if spec == "latest" and revisions:
        target = revisions[-1]
    elif spec == "prev" and len(revisions) >= 2:
        target = revisions[-2]
    else:
        for entry in revisions:
            if str(entry.get("rev", "")).lower() == spec:
                target = entry
                break
    if target is None:
        avail = [str(e.get("rev", "")) for e in revisions]
        raise ValueError(f"Revision {rev_spec!r} not found (available: {avail or 'none'})")
    snap_rel = target.get("snapshot")
    if not isinstance(snap_rel, str) or not snap_rel.strip():
        raise ValueError(f"Revision {target.get('rev')} has no stored snapshot")
    snap_path = (prompt_md.parent / snap_rel).resolve()
    if not snap_path.is_file():
        raise ValueError(f"Stored snapshot missing on disk: {snap_path}")
    return f"{prompt_md.name} ({target['rev']})", snap_path.read_text(encoding="utf-8", errors="replace")


def _extract_changed_sections(a_lines: list[str], b_lines: list[str]) -> list[str]:
    """Identify Markdown headings and storyboard timed shot rows touched by the diff."""
    matcher = difflib.SequenceMatcher(None, a_lines, b_lines)
    sections: list[str] = []
    seen: set[str] = set()

    def _nearest_context(lines: list[str], idx: int) -> str | None:
        for pos in range(min(idx, len(lines) - 1), -1, -1):
            line = lines[pos].strip()
            m_shot = SHOT_ROW_RE.match(line)
            if m_shot:
                return f"镜头 {m_shot.group(1)}"
            m_head = HEADING_RE.match(line)
            if m_head:
                return m_head.group(2)
        return None

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        for lines, start, end in ((a_lines, i1, i2), (b_lines, j1, j2)):
            found_row = False
            for k in range(start, end):
                line = lines[k].strip()
                m_shot = SHOT_ROW_RE.match(line)
                if m_shot:
                    lbl = f"镜头 {m_shot.group(1)}"
                    if lbl not in seen:
                        seen.add(lbl)
                        sections.append(lbl)
                    found_row = True
            if not found_row:
                ctx = _nearest_context(lines, start)
                if ctx and ctx not in seen:
                    seen.add(ctx)
                    sections.append(ctx)
    return sections


def _compare_asset_lists(a_assets: list[dict[str, Any]], b_assets: list[dict[str, Any]]) -> dict[str, Any]:
    map_a = {str(x.get("tag", "")): x for x in a_assets if isinstance(x, dict)}
    map_b = {str(x.get("tag", "")): x for x in b_assets if isinstance(x, dict)}
    added = [t for t in map_b if t not in map_a]
    removed = [t for t in map_a if t not in map_b]
    changed = []
    for t in map_a:
        if t in map_b:
            pa, pb = map_a[t].get("path"), map_b[t].get("path")
            va, vb = map_a[t].get("version_id"), map_b[t].get("version_id")
            if pa != pb or va != vb:
                changed.append({"tag": t, "from_path": pa, "to_path": pb, "from_version": va, "to_version": vb})
    return {"added": added, "removed": removed, "changed": changed}


def diff_document_versions(
    prompt_path: str,
    *,
    from_rev: str | None = None,
    to_rev: str | None = None,
    compare_path: str | None = None,
    context_lines: int = 2,
) -> dict[str, Any]:
    """Quickly diff two revisions of one script/prompt OR diff two separate Markdown files."""
    prompt_md, binding_file = resolve_pair(prompt_path)
    ctx_n = max(0, min(10, int(context_lines)))
    asset_changes = None

    if compare_path:
        other_md, other_binding = resolve_pair(compare_path)
        if not other_md.is_file():
            raise ValueError(f"compare_path does not exist: {other_md}")
        if not prompt_md.is_file():
            raise ValueError(f"prompt_path does not exist: {prompt_md}")
        label_a = other_md.name
        text_a = other_md.read_text(encoding="utf-8", errors="replace")
        label_b = prompt_md.name
        text_b = prompt_md.read_text(encoding="utf-8", errors="replace")
        if other_binding.is_file() and binding_file.is_file():
            doc_a = controller.read_json(other_binding)
            doc_b = controller.read_json(binding_file)
            if isinstance(doc_a, dict) and isinstance(doc_b, dict):
                asset_changes = _compare_asset_lists(doc_a.get("assets", []), doc_b.get("assets", []))
    else:
        if not binding_file.is_file():
            raise ValueError(f"No revision history recorded for {prompt_md}; call action='snapshot' or 'bind' first")
        doc = controller.read_json(binding_file)
        revisions = doc.get("revisions") if isinstance(doc, dict) and isinstance(doc.get("revisions"), list) else []
        if not revisions:
            raise ValueError(f"No revision snapshots recorded for {prompt_md}")

        live_sha = _file_sha256(prompt_md) if prompt_md.is_file() else None
        has_live_diff = bool(live_sha and revisions[-1].get("sha256") != live_sha)
        if from_rev is None and to_rev is None:
            if has_live_diff:
                from_rev, to_rev = "latest", "live"
            elif len(revisions) >= 2:
                from_rev, to_rev = "prev", "latest"
            else:
                from_rev, to_rev = "latest", "live"
        elif from_rev is not None and to_rev is None:
            to_rev = "live"
        elif from_rev is None and to_rev is not None:
            from_rev = "prev" if to_rev.lower() == "latest" and len(revisions) >= 2 else "latest"

        label_a, text_a = _load_revision_text(prompt_md, revisions, from_rev)
        label_b, text_b = _load_revision_text(prompt_md, revisions, to_rev)

    a_lines = text_a.splitlines()
    b_lines = text_b.splitlines()
    diff_lines = list(difflib.unified_diff(a_lines, b_lines, fromfile=label_a, tofile=label_b, lineterm="", n=ctx_n))
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    changed_sections = _extract_changed_sections(a_lines, b_lines)

    return {
        "from_label": label_a,
        "to_label": label_b,
        "identical": len(diff_lines) == 0,
        "added_lines": added,
        "removed_lines": removed,
        "changed_sections": changed_sections,
        **({"asset_changes": asset_changes} if asset_changes is not None else {}),
        "unified_diff": "\n".join(diff_lines),
    }


def mark_prompt_lifecycle(
    prompt_path: str,
    lifecycle: str,
    *,
    superseded_by: str | None = None,
    discard_reason: str | None = None,
    summary: str | None = None,
    doc_kind: str | None = None,
    notes: str | None = None,
    updated_by: str | None = None,
) -> dict[str, Any]:
    """Mark a prompt/script's iteration lifecycle (active / draft / superseded / discarded) in ``<name>.assets.json``.

    Preserves any existing bound assets and revision history. Works even if the file was
    never bound before (creating a minimal manifest so cross-agent scans never pick a discarded iteration).
    """
    prompt_md, binding_file = resolve_pair(prompt_path)
    if binding_file.is_symlink():
        raise ValueError("Binding manifest must be a local file, not a symbolic link")
    state = _validate_lifecycle(lifecycle)
    replacement = str(_require_abs_path(superseded_by, "superseded_by")) if superseded_by else None

    with _binding_lock(binding_file):
        if binding_file.is_file():
            doc = controller.read_json(binding_file)
            if not isinstance(doc, dict):
                raise ValueError(f"Invalid prompt asset binding manifest: {binding_file}")
        else:
            prompt_sha = _file_sha256(prompt_md) if prompt_md.is_file() else None
            doc = {
                "schema": SCHEMA,
                "doc_kind": _validate_doc_kind(doc_kind, default="prompt"),
                "prompt_path": str(prompt_md),
                "prompt_sha256": prompt_sha,
                "assets": [],
                "revisions": [],
            }
        if doc_kind is not None:
            doc["doc_kind"] = _validate_doc_kind(doc_kind)
        doc["lifecycle"] = state
        doc["updated_at"] = _now_iso()
        if isinstance(updated_by, str) and updated_by.strip():
            doc["updated_by"] = updated_by.strip()
        if replacement:
            doc["superseded_by"] = replacement
        elif state in ("active", "draft"):
            doc.pop("superseded_by", None)
        if isinstance(discard_reason, str) and discard_reason.strip():
            doc["discard_reason"] = discard_reason.strip()
        elif state in ("active", "draft"):
            doc.pop("discard_reason", None)
        if isinstance(notes, str) and notes.strip():
            doc["notes"] = notes.strip()
        rev_note = summary or discard_reason
        _append_revision(doc, prompt_md, lifecycle=state, summary=rev_note, updated_by=updated_by)
        binding_file.parent.mkdir(parents=True, exist_ok=True)
        controller.save(binding_file, doc)

    return {
        "status": "marked",
        "doc_kind": doc.get("doc_kind", "prompt"),
        "lifecycle": state,
        "usable": state not in INACTIVE_LIFECYCLES,
        "current_rev": doc.get("current_rev"),
        "binding_path": str(binding_file),
        "prompt_path": str(prompt_md),
        "superseded_by": doc.get("superseded_by"),
        "discard_reason": doc.get("discard_reason"),
        "asset_count": len(doc.get("assets", [])),
    }


def bind_prompt_assets(
    prompt_path: str,
    assets: list[dict[str, Any]],
    *,
    project_id: str | None = None,
    project_name: str | None = None,
    episode: str | None = None,
    notes: str | None = None,
    updated_by: str | None = None,
    doc_kind: str = "prompt",
    summary: str | None = None,
    lifecycle: str = "active",
    superseded_by: str | None = None,
    discard_reason: str | None = None,
    supersede_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Create or update ``<prompt>.assets.json`` with validated ordered asset bindings & revision snapshot."""
    prompt_md, binding_file = resolve_pair(prompt_path)
    if binding_file.is_symlink():
        raise ValueError("Binding manifest must be a local file, not a symbolic link")
    if not isinstance(assets, list) or not assets:
        raise ValueError("assets must be a nonempty array of asset binding objects")
    kind_doc = _validate_doc_kind(doc_kind, default="prompt")
    state = _validate_lifecycle(lifecycle, default="active")
    replacement = str(_require_abs_path(superseded_by, "superseded_by")) if superseded_by else None

    prompt_exists = prompt_md.is_file()
    prompt_sha = _file_sha256(prompt_md) if prompt_exists else None
    prompt_tags: list[str] = []
    prompt_roles: dict[str, str] = {}
    if prompt_exists:
        prompt_text = prompt_md.read_text(encoding="utf-8", errors="replace")
        prompt_tags, prompt_roles = parse_prompt_tags(prompt_text)

    next_slot = {k: 1 for k in VALID_KINDS}
    seen_slots: set[tuple[str, int]] = set()
    seen_tags: set[str] = set()
    normalized: list[dict[str, Any]] = []

    for idx, raw in enumerate(assets):
        if not isinstance(raw, dict):
            raise ValueError(f"assets[{idx}] must be an object")
        kind, slot, tag = _normalize_tag_and_slot(raw, next_slot)
        if (kind, slot) in seen_slots:
            raise ValueError(f"Duplicate asset slot ({kind}, {slot})")
        if tag in seen_tags:
            raise ValueError(f"Duplicate asset tag {tag}")
        seen_slots.add((kind, slot))
        seen_tags.add(tag)

        role = raw.get("role")
        if not isinstance(role, str) or not role.strip():
            role = prompt_roles.get(tag, "")
        else:
            role = role.strip()

        asset_id = raw.get("asset_id")
        version_id = raw.get("version_id")
        resolved_path = _normalize_asset_path(raw.get("path"))
        if not resolved_path and (asset_id or version_id):
            resolved_path = _normalize_asset_path(_try_resolve_vault_path(asset_id, version_id))

        record: dict[str, Any] = {
            "slot": slot,
            "tag": tag,
            "kind": kind,
            "role": role,
        }
        for opt_key in (
            "character",
            "asset_name",
            "asset_id",
            "entity_id",
            "vault_project_id",
            "script_id",
            "design_project_id",
            "design_project_name",
            "composition_id",
            "resource_id",
            "version_id",
            "notes",
        ):
            val = raw.get(opt_key)
            if isinstance(val, str) and val.strip():
                record[opt_key] = val.strip()
        if "design_project_id" not in record and isinstance(project_id, str) and project_id.strip():
            record["design_project_id"] = project_id.strip()
        if "design_project_name" not in record and isinstance(project_name, str) and project_name.strip():
            record["design_project_name"] = project_name.strip()

        if resolved_path:
            record["path"] = resolved_path
            p_obj = Path(resolved_path)
            if p_obj.is_file():
                record["bytes"] = p_obj.stat().st_size
                record["sha256"] = _file_sha256(p_obj)
                if kind == "image":
                    dims = _image_dimensions(p_obj)
                    if dims:
                        record["width"], record["height"] = dims
        normalized.append(record)

    kind_rank = {"image": 0, "video": 1, "audio": 2}
    normalized.sort(key=lambda item: (kind_rank[item["kind"]], item["slot"]))

    project_block: dict[str, str] = {}
    if isinstance(project_name, str) and project_name.strip():
        project_block["name"] = project_name.strip()
    if isinstance(project_id, str) and project_id.strip():
        project_block["project_id"] = project_id.strip()

    doc: dict[str, Any] = {
        "schema": SCHEMA,
        "doc_kind": kind_doc,
        "lifecycle": state,
        "prompt_path": str(prompt_md),
        "prompt_sha256": prompt_sha,
        "updated_at": _now_iso(),
        **({"updated_by": updated_by.strip()} if isinstance(updated_by, str) and updated_by.strip() else {}),
        **({"episode": episode.strip()} if isinstance(episode, str) and episode.strip() else {}),
        **({"project": project_block} if project_block else {}),
        **({"superseded_by": replacement} if replacement else {}),
        **({"discard_reason": discard_reason.strip()} if isinstance(discard_reason, str) and discard_reason.strip() else {}),
        **({"notes": notes.strip()} if isinstance(notes, str) and notes.strip() else {}),
        "assets": normalized,
    }

    with _binding_lock(binding_file):
        # Preserve existing revision history when re-binding an existing manifest
        if binding_file.is_file():
            try:
                prev_doc = controller.read_json(binding_file)
                if isinstance(prev_doc, dict) and isinstance(prev_doc.get("revisions"), list):
                    doc["revisions"] = prev_doc["revisions"]
            except Exception:
                pass
        _append_revision(doc, prompt_md, lifecycle=state, summary=summary, updated_by=updated_by)
        binding_file.parent.mkdir(parents=True, exist_ok=True)
        controller.save(binding_file, doc)

    superseded_results: list[dict[str, Any]] = []
    if supersede_paths:
        for old_p in supersede_paths:
            old_md, _ = resolve_pair(old_p)
            if os.path.normcase(str(old_md)) == os.path.normcase(str(prompt_md)):
                continue
            superseded_results.append(
                mark_prompt_lifecycle(
                    str(old_md),
                    "superseded",
                    superseded_by=str(prompt_md),
                    discard_reason=discard_reason or f"Superseded by {prompt_md.name}",
                    updated_by=updated_by,
                )
            )

    sync = _sync_summary(prompt_tags, [a["tag"] for a in normalized])
    missing_files = [a["tag"] for a in normalized if not a.get("path") or not Path(a["path"]).is_file()]
    vault_sync: dict[str, Any] = {}
    try:
        import asset_vault

        slots_for_vault = [
            {
                "tag": a["tag"],
                "path": a.get("path"),
                "sha256": a.get("sha256"),
                "vault_asset_id": a.get("asset_id"),
                "vault_version_id": a.get("version_id"),
            }
            for a in normalized
        ]
        vault_sync = asset_vault.sync_prompt_links(str(prompt_md), slots_for_vault, register_missing=False)
    except Exception:
        vault_sync = {}
    outdated_assets = vault_sync.get("outdated_assets") or []
    advisory_notes: list[dict[str, Any]] = []
    if kind_doc == "prompt" and prompt_exists:
        try:
            import prompt_continuity

            audit_res = prompt_continuity.audit_continuation_prompt(
                prompt_path=str(prompt_md),
                assets=normalized,
                project_id=project_id or project_block.get("project_id"),
            )
            advisory_notes = audit_res.get("advisory_notes") or []
        except Exception:
            advisory_notes = []
    workspace_check: dict[str, Any] = {}
    try:
        import asset_vault

        workspace_check = asset_vault.check_deliverable_workspace(
            prompt_md,
            project_ref=project_id or project_block.get("project_id") or project_block.get("name"),
            reference_paths=[a.get("path") for a in normalized],
            target_kind="prompt",
        )
    except Exception:
        workspace_check = {}

    return {
        "status": "bound" if (sync["in_sync"] and not missing_files) else "bound_with_warnings",
        "doc_kind": kind_doc,
        "lifecycle": state,
        "usable": state not in INACTIVE_LIFECYCLES,
        "current_rev": doc.get("current_rev"),
        "revision_count": len(doc.get("revisions", [])),
        "binding_path": str(binding_file),
        "prompt_path": str(prompt_md),
        "prompt_exists": prompt_exists,
        "asset_count": len(normalized),
        "missing_files": missing_files,
        "sync_check": sync,
        **({"canonical_project": workspace_check["canonical_project"]} if workspace_check.get("canonical_project") else {}),
        **({"workspace_warning": workspace_check["workspace_warning"]} if workspace_check.get("workspace_warning") else {}),
        **({"suggested_canonical_path": workspace_check["suggested_canonical_path"]} if workspace_check.get("suggested_canonical_path") else {}),
        **({"outdated_assets": outdated_assets} if outdated_assets else {}),
        **({"advisory_notes": advisory_notes} if advisory_notes else {}),
        **({"superseded": superseded_results} if superseded_results else {}),
        "manifest": doc,
    }


def get_prompt_assets(prompt_path: str, *, verify_hash: bool = False) -> dict[str, Any]:
    """Read ``<prompt>.assets.json`` with live file-existence, prompt-drift & lifecycle checks."""
    prompt_md, binding_file = resolve_pair(prompt_path)
    prompt_exists = prompt_md.is_file()
    prompt_tags: list[str] = []
    prompt_roles: dict[str, str] = {}
    live_prompt_sha: str | None = None
    if prompt_exists:
        raw_bytes = prompt_md.read_bytes()
        live_prompt_sha = hashlib.sha256(raw_bytes).hexdigest()
        prompt_tags, prompt_roles = parse_prompt_tags(raw_bytes.decode("utf-8", errors="replace"))

    if not binding_file.is_file():
        return {
            "status": "unbound",
            "lifecycle": "active",
            "usable": True,
            "binding_path": str(binding_file),
            "prompt_path": str(prompt_md),
            "prompt_exists": prompt_exists,
            "parsed_prompt_tags": prompt_tags,
            "parsed_prompt_roles": prompt_roles,
            "assets": [],
        }

    doc = controller.read_json(binding_file)
    if not isinstance(doc, dict) or not isinstance(doc.get("assets"), list):
        raise ValueError(f"Invalid prompt asset binding manifest: {binding_file}")

    lifecycle = doc.get("lifecycle", "active")
    if lifecycle not in VALID_LIFECYCLES:
        lifecycle = "active"
    usable = lifecycle not in INACTIVE_LIFECYCLES

    enriched_assets: list[dict[str, Any]] = []
    missing_files: list[str] = []
    changed_files: list[str] = []
    bound_tags: list[str] = []

    for item in doc["assets"]:
        if not isinstance(item, dict):
            continue
        tag = str(item.get("tag", ""))
        bound_tags.append(tag)
        path_str = item.get("path")
        p_obj = Path(path_str) if isinstance(path_str, str) and path_str.strip() else None
        exists = bool(p_obj and p_obj.is_file())
        if not exists:
            missing_files.append(tag)
        entry = {**item, "exists": exists}
        if exists and verify_hash and item.get("sha256") and p_obj is not None:
            match = _file_sha256(p_obj) == item["sha256"]
            entry["sha256_match"] = match
            if not match:
                changed_files.append(tag)
        enriched_assets.append(entry)

    sync = _sync_summary(prompt_tags, bound_tags)
    recorded_sha = doc.get("prompt_sha256")
    prompt_in_sync = (recorded_sha == live_prompt_sha) if (prompt_exists and recorded_sha) else None
    if not usable:
        status = lifecycle
    elif not enriched_assets and prompt_tags:
        status = "unbound"
    else:
        in_sync = sync["in_sync"] and not missing_files and not changed_files
        status = "bound" if in_sync else "out_of_sync"

    warning = None
    if lifecycle == "discarded":
        reason = doc.get("discard_reason") or "已标记为丢弃版本"
        warning = f"DO NOT USE: This prompt version is discarded ({reason})."
        if doc.get("superseded_by"):
            warning += f" Use {doc['superseded_by']} instead."
    elif lifecycle == "superseded":
        target = doc.get("superseded_by") or "a newer version"
        warning = f"DO NOT USE: This prompt version has been superseded by {target}."

    outdated_assets: list[dict[str, Any]] = []
    if any(a.get("asset_id") or a.get("version_id") for a in enriched_assets):
        try:
            import asset_vault

            with asset_vault.connect() as conn:
                for a in enriched_assets:
                    aid, vid = a.get("asset_id"), a.get("version_id")
                    if not aid:
                        continue
                    cur = conn.execute(
                        "SELECT a.current_version_id, v.version_no, v.path FROM assets a "
                        "JOIN asset_versions v ON v.id = a.current_version_id WHERE a.id = ?",
                        (aid,),
                    ).fetchone()
                    if cur and vid and cur[0] != vid:
                        old = conn.execute("SELECT version_no FROM asset_versions WHERE id = ?", (vid,)).fetchone()
                        outdated_assets.append({
                            "tag": a.get("tag"),
                            "asset_id": aid,
                            "bound_version": f"v{old[0]}" if old else vid,
                            "current_version": f"v{cur[1]}",
                            "current_path": cur[2],
                        })
        except Exception:
            outdated_assets = []
    revisions = doc.get("revisions") if isinstance(doc.get("revisions"), list) else []
    return {
        "status": status,
        "doc_kind": doc.get("doc_kind", "prompt"),
        "lifecycle": lifecycle,
        "usable": usable,
        "current_rev": doc.get("current_rev"),
        "revision_count": len(revisions),
        **({"sequence": doc["sequence"]} if isinstance(doc.get("sequence"), dict) else {}),
        **({"warning": warning} if warning else {}),
        **({"outdated_assets": outdated_assets} if outdated_assets else {}),
        **({"superseded_by": doc["superseded_by"]} if doc.get("superseded_by") else {}),
        **({"discard_reason": doc["discard_reason"]} if doc.get("discard_reason") else {}),
        "binding_path": str(binding_file),
        "prompt_path": str(prompt_md),
        "prompt_exists": prompt_exists,
        "prompt_in_sync": prompt_in_sync,
        "updated_at": doc.get("updated_at"),
        "updated_by": doc.get("updated_by"),
        "episode": doc.get("episode"),
        "project": doc.get("project"),
        "notes": doc.get("notes"),
        "asset_count": len(enriched_assets),
        "missing_files": missing_files,
        "changed_files": changed_files,
        "sync_check": sync,
        "assets": enriched_assets,
    }


def _sequence_path(directory: str) -> Path:
    p = _require_abs_path(directory, "directory")
    if p.name == SEQUENCE_FILENAME:
        return p
    return p / SEQUENCE_FILENAME


def _sync_segment_sequence_meta(
    segment_md: Path,
    seq_meta: dict[str, Any],
    *,
    episode: str | None = None,
    updated_by: str | None = None,
) -> None:
    """Back-link scene/segment ordering into a segment's own ``<segment>.assets.json``."""
    _, binding_file = resolve_pair(str(segment_md))
    if binding_file.is_symlink():
        return
    with _binding_lock(binding_file):
        if binding_file.is_file():
            doc = controller.read_json(binding_file)
            if not isinstance(doc, dict):
                return
        else:
            prompt_sha = _file_sha256(segment_md) if segment_md.is_file() else None
            doc = {
                "schema": SCHEMA,
                "doc_kind": "prompt",
                "lifecycle": "active",
                "prompt_path": str(segment_md),
                "prompt_sha256": prompt_sha,
                "assets": [],
                "revisions": [],
            }
        doc["sequence"] = seq_meta
        if isinstance(episode, str) and episode.strip() and not doc.get("episode"):
            doc["episode"] = episode.strip()
        doc["updated_at"] = _now_iso()
        if isinstance(updated_by, str) and updated_by.strip():
            doc["updated_by"] = updated_by.strip()
        binding_file.parent.mkdir(parents=True, exist_ok=True)
        controller.save(binding_file, doc)


def manage_prompt_sequence(
    directory: str,
    *,
    scenes: list[dict[str, Any]] | None = None,
    episode: str | None = None,
    mother_path: str | None = None,
    notes: str | None = None,
    updated_by: str | None = None,
) -> dict[str, Any]:
    """Bind or inspect ordered scenes and 15s/30s sub-segments in ``prompt-sequence.json``.

    When ``scenes`` is provided, writes ``prompt-sequence.json``, computes cumulative scene/episode
    time offsets and ``prev_path`` / ``next_path`` chain links, and back-links ``sequence`` into
    each segment's ``<segment>.assets.json``. When ``scenes`` is omitted, reads ``prompt-sequence.json``
    and performs live file-existence and discarded/superseded-version checks across every slot.
    """
    seq_file = _sequence_path(directory)
    if seq_file.is_symlink():
        raise ValueError("prompt-sequence.json must be a local file, not a symbolic link")

    if scenes is not None:
        if not isinstance(scenes, list) or not scenes:
            raise ValueError("scenes must be a nonempty array of scene objects")
        mother_str = str(_require_abs_path(mother_path, "mother_path")) if mother_path else None
        normalized_scenes: list[dict[str, Any]] = []
        flat_segments: list[tuple[int, int, Path, dict[str, Any]]] = []
        episode_cursor = 0.0

        for s_idx, raw_scene in enumerate(scenes):
            if not isinstance(raw_scene, dict):
                raise ValueError(f"scenes[{s_idx}] must be an object")
            scene_num = raw_scene.get("scene", s_idx + 1)
            if type(scene_num) is not int or scene_num < 1:
                raise ValueError(f"scenes[{s_idx}].scene must be a positive integer")
            scene_title = str(raw_scene.get("title") or f"第{scene_num}场").strip()
            scene_mother = (
                str(_require_abs_path(raw_scene["mother_path"], f"scenes[{s_idx}].mother_path"))
                if raw_scene.get("mother_path")
                else mother_str
            )
            raw_segs = raw_scene.get("segments")
            if not isinstance(raw_segs, list) or not raw_segs:
                raise ValueError(f"scenes[{s_idx}].segments must be a nonempty array")

            scene_cursor = 0.0
            norm_segs: list[dict[str, Any]] = []
            for g_idx, raw_seg in enumerate(raw_segs):
                if isinstance(raw_seg, str):
                    raw_seg = {"path": raw_seg}
                if not isinstance(raw_seg, dict) or not raw_seg.get("path"):
                    raise ValueError(f"scenes[{s_idx}].segments[{g_idx}] requires path")
                seg_md, _ = resolve_pair(raw_seg["path"])
                dur = raw_seg.get("duration_s")
                dur_val = float(dur) if dur is not None else None
                if dur_val is not None and dur_val <= 0:
                    raise ValueError(f"Segment duration_s must be positive: {dur_val}")
                seg_rec: dict[str, Any] = {
                    "segment_index": g_idx + 1,
                    "segment_total": len(raw_segs),
                    "path": str(seg_md),
                    **({"label": str(raw_seg["label"]).strip()} if raw_seg.get("label") else {}),
                    **({"duration_s": dur_val} if dur_val is not None else {}),
                    "scene_offset_s": round(scene_cursor, 3),
                    "episode_offset_s": round(episode_cursor, 3),
                }
                if dur_val is not None:
                    scene_cursor += dur_val
                    episode_cursor += dur_val
                norm_segs.append(seg_rec)
                flat_segments.append((s_idx, g_idx, seg_md, seg_rec))

            normalized_scenes.append(
                {
                    "scene": scene_num,
                    "title": scene_title,
                    **({"mother_path": scene_mother} if scene_mother else {}),
                    "segment_count": len(norm_segs),
                    "duration_s": round(scene_cursor, 3),
                    "segments": norm_segs,
                }
            )

        # Link prev_path & next_path across the full episode chain AND back-link each segment manifest
        for flat_i, (s_idx, g_idx, seg_md, seg_rec) in enumerate(flat_segments):
            prev_p = str(flat_segments[flat_i - 1][2]) if flat_i > 0 else None
            next_p = str(flat_segments[flat_i + 1][2]) if flat_i + 1 < len(flat_segments) else None
            if prev_p:
                seg_rec["prev_path"] = prev_p
            if next_p:
                seg_rec["next_path"] = next_p
            sc = normalized_scenes[s_idx]
            seg_meta: dict[str, Any] = {
                "sequence_path": str(seq_file),
                **({"episode": episode.strip()} if isinstance(episode, str) and episode.strip() else {}),
                "scene": sc["scene"],
                "scene_title": sc["title"],
                "segment_index": seg_rec["segment_index"],
                "segment_total": seg_rec["segment_total"],
                "order_in_episode": flat_i + 1,
                "total_in_episode": len(flat_segments),
                "scene_offset_s": seg_rec["scene_offset_s"],
                "episode_offset_s": seg_rec["episode_offset_s"],
                **({"duration_s": seg_rec["duration_s"]} if "duration_s" in seg_rec else {}),
                **({"mother_path": sc["mother_path"]} if sc.get("mother_path") else {}),
                **({"prev_path": prev_p} if prev_p else {}),
                **({"next_path": next_p} if next_p else {}),
            }
            _sync_segment_sequence_meta(seg_md, seg_meta, episode=episode, updated_by=updated_by)

        seq_doc: dict[str, Any] = {
            "schema": SEQUENCE_SCHEMA,
            "updated_at": _now_iso(),
            **({"updated_by": updated_by.strip()} if isinstance(updated_by, str) and updated_by.strip() else {}),
            **({"episode": episode.strip()} if isinstance(episode, str) and episode.strip() else {}),
            **({"mother_path": mother_str} if mother_str else {}),
            **({"notes": notes.strip()} if isinstance(notes, str) and notes.strip() else {}),
            "scene_count": len(normalized_scenes),
            "segment_count": len(flat_segments),
            "total_duration_s": round(episode_cursor, 3),
            "scenes": normalized_scenes,
        }
        with _binding_lock(seq_file):
            seq_file.parent.mkdir(parents=True, exist_ok=True)
            controller.save(seq_file, seq_doc)

    if not seq_file.is_file():
        return {
            "status": "no_sequence",
            "sequence_path": str(seq_file),
            "scene_count": 0,
            "segment_count": 0,
            "scenes": [],
        }

    seq_doc = controller.read_json(seq_file)
    if not isinstance(seq_doc, dict) or not isinstance(seq_doc.get("scenes"), list):
        raise ValueError(f"Invalid prompt-sequence.json: {seq_file}")

    warnings: list[str] = []
    live_scenes: list[dict[str, Any]] = []
    for sc in seq_doc["scenes"]:
        live_segs = []
        for seg in sc.get("segments", []):
            p_str = seg.get("path", "")
            info = get_prompt_assets(p_str, verify_hash=False) if p_str else {"prompt_exists": False, "lifecycle": "active", "usable": True}
            usable = info.get("usable", True)
            exists = info.get("prompt_exists", False)
            if not exists:
                warnings.append(f"Scene {sc.get('scene')} seg {seg.get('segment_index')}: file missing ({p_str})")
            if not usable:
                rep = info.get("superseded_by")
                msg = f"Scene {sc.get('scene')} seg {seg.get('segment_index')}: marked {info.get('lifecycle')} ({Path(p_str).name})"
                if rep:
                    msg += f" -> replace with {Path(rep).name}"
                warnings.append(msg)
            live_segs.append(
                {
                    **seg,
                    "exists": exists,
                    "lifecycle": info.get("lifecycle", "active"),
                    "usable": usable,
                    "binding_status": info.get("status", "unbound"),
                    "current_rev": info.get("current_rev"),
                    **({"superseded_by": info["superseded_by"]} if info.get("superseded_by") else {}),
                }
            )
        live_scenes.append({**sc, "segments": live_segs})

    return {
        "status": "ok" if not warnings else "needs_attention",
        "sequence_path": str(seq_file),
        "episode": seq_doc.get("episode"),
        "mother_path": seq_doc.get("mother_path"),
        "updated_at": seq_doc.get("updated_at"),
        "scene_count": len(live_scenes),
        "segment_count": sum(len(s["segments"]) for s in live_scenes),
        "total_duration_s": seq_doc.get("total_duration_s", 0.0),
        "warnings": warnings,
        "scenes": live_scenes,
    }


def list_prompt_assets(
    directory: str,
    *,
    recursive: bool = False,
    include_discarded: bool = False,
) -> dict[str, Any]:
    """Scan a directory and summarize prompt Markdown files & their bindings.

    By default ``include_discarded=False`` excludes ``discarded`` and ``superseded`` versions
    from ``items`` (listing their paths under ``excluded``) so agents never pick a discarded
    prompt iteration by mistake.
    """
    root = _require_abs_path(directory, "directory")
    if not root.is_dir():
        raise ValueError(f"Directory does not exist: {root}")

    pattern_md = "**/*.md" if recursive else "*.md"
    pattern_json = f"**/*{SIDECAR_SUFFIX}" if recursive else f"*{SIDECAR_SUFFIX}"
    candidates: dict[str, Path] = {}
    for bf in sorted(root.glob(pattern_json)):
        if bf.is_file():
            md, _ = resolve_pair(str(bf))
            candidates[os.path.normcase(str(md))] = md
    for md in sorted(root.glob(pattern_md)):
        if not md.is_file():
            continue
        key = os.path.normcase(str(md))
        if key in candidates:
            continue
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if TAG_RE.search(text):
            candidates[key] = md

    items: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for _, md_path in sorted(candidates.items(), key=lambda pair: str(pair[1]).lower()):
        info = get_prompt_assets(str(md_path), verify_hash=False)
        row = {
            "prompt_path": info["prompt_path"],
            "binding_path": info["binding_path"],
            "doc_kind": info.get("doc_kind", "prompt"),
            "status": info["status"],
            "lifecycle": info["lifecycle"],
            "usable": info["usable"],
            "current_rev": info.get("current_rev"),
            "revision_count": info.get("revision_count", 0),
            **({"sequence": info["sequence"]} if info.get("sequence") else {}),
            **({"superseded_by": info["superseded_by"]} if info.get("superseded_by") else {}),
            **({"discard_reason": info["discard_reason"]} if info.get("discard_reason") else {}),
            "asset_count": info["asset_count"] if info["status"] != "unbound" else len(info.get("parsed_prompt_tags", [])),
            "missing_files": info.get("missing_files", []),
            "prompt_in_sync": info.get("prompt_in_sync"),
            "tags_in_sync": info.get("sync_check", {}).get("in_sync") if info["status"] != "unbound" else False,
        }
        if not info["usable"] and not include_discarded:
            excluded.append(row)
        else:
            items.append(row)
    # Sort active items by narrative (scene, segment_index) when sequence metadata exists, else filename
    items.sort(
        key=lambda r: (
            0 if r.get("sequence") else 1,
            r.get("sequence", {}).get("scene", 9999),
            r.get("sequence", {}).get("segment_index", 9999),
            r["prompt_path"].lower(),
        )
    )
    return {
        "directory": str(root),
        "count": len(items),
        "excluded_inactive_count": len(excluded),
        "has_sequence": (root / SEQUENCE_FILENAME).is_file(),
        "items": items,
        **({"excluded": excluded} if excluded else {}),
    }


def pack_bound_images(
    prompt_path: str,
    *,
    output_path: str | None = None,
    cols: int = 3,
    max_side: int = 1800,
) -> dict[str, Any]:
    """Pack all bound image assets of ``prompt_path`` into ONE <=1920px labeled JPEG contact sheet."""
    info = get_prompt_assets(prompt_path, verify_hash=False)
    if info["status"] == "unbound":
        raise ValueError(f"No .assets.json binding manifest exists for {info['prompt_path']}; bind assets first")

    pairs: list[str] = []
    missing: list[str] = []
    for item in info["assets"]:
        if item.get("kind") != "image":
            continue
        p = item.get("path")
        if p and item.get("exists"):
            label = f"{item['tag']} {item.get('role') or item.get('character') or Path(p).stem}"[:48]
            pairs.append(f"{label}|{p}")
        else:
            missing.append(item.get("tag", "?"))
    if not pairs:
        raise ValueError("No existing image files found in the bound assets")

    prompt_md, _ = resolve_pair(prompt_path)
    out = Path(output_path) if output_path else prompt_md.with_name(f".asset_check_{prompt_md.stem}.jpg")
    if not out.is_absolute():
        raise ValueError("output_path must be an absolute path")

    script = Path(__file__).resolve().parent / "skills" / "camera-movement" / "scripts" / "blockout_engine.py"
    from media_tools import media_python

    py = media_python(("PIL",))
    proc = subprocess.run(
        [
            py, "-X", "utf8", "-B", str(script),
            "pack-images",
            "--out", str(out),
            "--cols", str(int(cols)),
            "--max-side", str(int(max_side)),
            *pairs,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"pack-images failed: {proc.stderr.strip()[-600:]}")
    packed = json.loads(proc.stdout)
    return {
        "prompt_path": info["prompt_path"],
        "binding_path": info["binding_path"],
        "contact_sheet": packed["path"],
        "width": packed["width"],
        "height": packed["height"],
        "count": packed["count"],
        "elapsed_ms": packed.get("elapsed_ms"),
        "missing_images": missing,
    }


def prompt_asset_bindings(
    action: str,
    prompt_path: str | None = None,
    directory: str | None = None,
    assets: list[dict[str, Any]] | None = None,
    project_id: str | None = None,
    project_name: str | None = None,
    script_id: str | None = None,
    episode: str | None = None,
    notes: str | None = None,
    updated_by: str | None = None,
    doc_kind: str | None = None,
    summary: str | None = None,
    lifecycle: str | None = None,
    superseded_by: str | None = None,
    discard_reason: str | None = None,
    supersede_paths: list[str] | None = None,
    from_rev: str | None = None,
    to_rev: str | None = None,
    compare_path: str | None = None,
    context_lines: int = 2,
    scenes: list[dict[str, Any]] | None = None,
    mother_path: str | None = None,
    verify_hash: bool = False,
    recursive: bool = False,
    include_discarded: bool = False,
    output_path: str | None = None,
    cols: int = 3,
    max_side: int = 1800,
    prev_prompt_path: str | None = None,
    next_summary: str | None = None,
    characters: list[str] | None = None,
    speaking_characters: list[str] | None = None,
    keywords: list[str] | None = None,
    target_model: str = "seedance25",
    max_image_slots: int | None = None,
    prompt_text: str | None = None,
) -> dict[str, Any]:
    """Unified MCP entry point for cross-agent script/prompt version ledger, sequence chains, diffs & asset bindings."""
    if action == "bind":
        if not prompt_path:
            raise ValueError("action='bind' requires prompt_path")
        if assets is None:
            raise ValueError("action='bind' requires assets")
        return bind_prompt_assets(
            prompt_path,
            assets,
            project_id=project_id,
            project_name=project_name,
            episode=episode,
            notes=notes,
            updated_by=updated_by,
            doc_kind=doc_kind or "prompt",
            summary=summary,
            lifecycle=lifecycle or "active",
            superseded_by=superseded_by,
            discard_reason=discard_reason,
            supersede_paths=supersede_paths,
        )
    if action == "snapshot":
        if not prompt_path:
            raise ValueError("action='snapshot' requires prompt_path")
        return snapshot_document_version(
            prompt_path,
            summary=summary,
            doc_kind=doc_kind,
            lifecycle=lifecycle,
            superseded_by=superseded_by,
            discard_reason=discard_reason,
            episode=episode,
            notes=notes,
            updated_by=updated_by,
        )
    if action == "mark":
        if not prompt_path:
            raise ValueError("action='mark' requires prompt_path")
        if not lifecycle:
            raise ValueError("action='mark' requires lifecycle (active, draft, superseded, discarded)")
        return mark_prompt_lifecycle(
            prompt_path,
            lifecycle,
            superseded_by=superseded_by,
            discard_reason=discard_reason,
            summary=summary,
            doc_kind=doc_kind,
            notes=notes,
            updated_by=updated_by,
        )
    if action == "history":
        if not prompt_path:
            raise ValueError("action='history' requires prompt_path")
        return get_document_history(prompt_path)
    if action == "diff":
        if not prompt_path:
            raise ValueError("action='diff' requires prompt_path")
        return diff_document_versions(
            prompt_path,
            from_rev=from_rev,
            to_rev=to_rev,
            compare_path=compare_path,
            context_lines=context_lines,
        )
    if action == "get":
        if not prompt_path:
            raise ValueError("action='get' requires prompt_path")
        return get_prompt_assets(prompt_path, verify_hash=bool(verify_hash))
    if action == "list":
        if not directory:
            raise ValueError("action='list' requires directory")
        return list_prompt_assets(
            directory,
            recursive=bool(recursive),
            include_discarded=bool(include_discarded),
        )
    if action == "sequence":
        if not directory:
            raise ValueError("action='sequence' requires directory")
        return manage_prompt_sequence(
            directory,
            scenes=scenes,
            episode=episode,
            mother_path=mother_path,
            notes=notes,
            updated_by=updated_by,
        )
    if action == "pack":
        if not prompt_path:
            raise ValueError("action='pack' requires prompt_path")
        return pack_bound_images(prompt_path, output_path=output_path, cols=cols, max_side=max_side)
    if action == "recommend":
        import prompt_continuity

        return prompt_continuity.recommend_continuation_assets(
            directory=directory,
            prev_prompt_path=prev_prompt_path,
            next_summary=next_summary,
            characters=characters,
            speaking_characters=speaking_characters,
            keywords=keywords,
            project_id=project_id,
            script_id=script_id,
            target_model=target_model,
            max_image_slots=max_image_slots,
        )
    if action == "audit":
        import prompt_continuity

        return prompt_continuity.audit_continuation_prompt(
            prompt_path=prompt_path,
            prompt_text=prompt_text,
            prev_prompt_path=prev_prompt_path,
            assets=assets,
            project_id=project_id,
            directory=directory,
        )
    raise ValueError("action must be one of: bind, snapshot, mark, history, diff, sequence, get, list, pack, recommend, audit")
