# -*- coding: utf-8 -*-
"""Git-like lightweight edit ledger, final deliverable binding, and repeatable-defer safe cleanup.

Seamlessly bridges existing ``edit-project.json`` + ``edit-project-A..O.json`` + ``edit-series.json``
without breaking ``align_edit_timeline`` / ``music_timeline.py`` / ``dialogue_timeline.py``:

- ``edit-project.json`` remains the single current HEAD manifest in the edit folder.
- Complete commit DAG history lives in compact ``.edit-ledger/ledger.json`` + shared SQLite ``edit_commits``.
- Supports selecting 1 or multiple finals, unlimited repeatable ``defer`` (挂起) with per-window
  no-nag suppression (``snoozed_in_window``), and 4-gate safe cleanup that NEVER deletes shared
  ``origin`` / ``global`` / ``universe`` / BGM / SFX / voiceprint / cross-script assets.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

import asset_vault as vault

LEDGER_DIRNAME = ".edit-ledger"
LEDGER_FILENAME = "ledger.json"
LEDGER_SCHEMA = "minimax-design.edit-ledger.v1"
SESSION_STATUSES = ("active", "pending_final", "deferred", "finalized_cleaned", "abandoned_cleaned")
CLEANUP_POLICIES = ("final_and_ledger_only", "keep_sources")

DELIVERABLES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS work_sessions (
  id TEXT PRIMARY KEY,
  project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
  script_id TEXT REFERENCES scripts(id) ON DELETE SET NULL,
  title TEXT NOT NULL,
  work_dir TEXT NOT NULL,
  work_dir_norm TEXT NOT NULL,
  edit_project_path TEXT,
  session_kind TEXT NOT NULL DEFAULT 'edit',
  status TEXT NOT NULL DEFAULT 'active',
  head_commit_id TEXT,
  branch TEXT NOT NULL DEFAULT 'main',
  candidates_json TEXT NOT NULL DEFAULT '[]',
  sources_json TEXT NOT NULL DEFAULT '{}',
  intermediates_json TEXT NOT NULL DEFAULT '[]',
  deferred_count INTEGER NOT NULL DEFAULT 0,
  last_deferred_at TEXT,
  defer_note TEXT,
  snoozed_in_window TEXT,
  host TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sessions_status ON work_sessions(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS ix_sessions_workdir ON work_sessions(work_dir_norm);

CREATE TABLE IF NOT EXISTS edit_commits (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES work_sessions(id) ON DELETE CASCADE,
  parent_id TEXT,
  version_label TEXT NOT NULL,
  branch TEXT NOT NULL DEFAULT 'main',
  tag TEXT,
  host TEXT,
  message TEXT NOT NULL,
  recipe_json TEXT NOT NULL,
  diff_summary_json TEXT NOT NULL DEFAULT '{}',
  input_fingerprints_json TEXT NOT NULL DEFAULT '{}',
  output_path TEXT,
  output_sha256 TEXT,
  quality_report_json TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_commits_session ON edit_commits(session_id, created_at);

CREATE TABLE IF NOT EXISTS deliverables (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES work_sessions(id) ON DELETE CASCADE,
  script_id TEXT REFERENCES scripts(id) ON DELETE SET NULL,
  asset_id TEXT REFERENCES assets(id) ON DELETE SET NULL,
  version_id TEXT,
  commit_id TEXT REFERENCES edit_commits(id) ON DELETE SET NULL,
  label TEXT,
  path TEXT NOT NULL,
  path_norm TEXT NOT NULL,
  sha256 TEXT,
  quality_report_json TEXT,
  is_primary INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_deliverables_script ON deliverables(script_id);
CREATE INDEX IF NOT EXISTS ix_deliverables_path ON deliverables(path_norm);
"""

vault.register_schema(DELIVERABLES_SCHEMA_SQL)


def _deliverable_usage_hook(conn, asset_id: str) -> dict[str, Any]:
    rows = [dict(r) for r in conn.execute(
        "SELECT id, session_id, script_id, label, path FROM deliverables WHERE asset_id = ?", (asset_id,))]
    return {"deliverables": rows} if rows else {}


vault.register_usage_hook(_deliverable_usage_hook)


# --------------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------------

def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _is_regular_non_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
        return False
    return stat.S_ISREG(info.st_mode)


def _file_fp(path: Path) -> list[int] | None:
    if not _is_regular_non_link(path):
        return None
    st = path.stat()
    return [st.st_size, st.st_mtime_ns]


def _resolve_rel(base: Path, raw: str | None) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = Path(raw)
    return (p if p.is_absolute() else (base / raw.replace("\\", "/"))).resolve()


_SCRATCH_DIR_NAMES = frozenset({".mmd_tmp", ".subtitle_work", "inspect_tmp", "__pycache__"})


def _is_scratch_intermediate_path(path: Path) -> bool:
    return any(part.lower() in _SCRATCH_DIR_NAMES for part in path.parts)


def _match_vault_version(conn, raw_path: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT v.id AS version_id, v.asset_id, v.version_no, v.sha256, a.title, a.asset_tier, a.kind, a.category "
        "FROM asset_versions v JOIN assets a ON a.id = v.asset_id "
        "WHERE v.path_norm = ? ORDER BY v.version_no DESC LIMIT 1",
        (vault.path_key(raw_path),),
    ).fetchone()
    if row is not None:
        return dict(row)
    p = Path(raw_path)
    if _is_regular_non_link(p) and p.stat().st_size <= 256 * 1024 * 1024:
        try:
            sha = vault.file_sha256(p)
            row2 = conn.execute(
                "SELECT v.id AS version_id, v.asset_id, v.version_no, v.sha256, a.title, a.asset_tier, a.kind, a.category "
                "FROM asset_versions v JOIN assets a ON a.id = v.asset_id "
                "WHERE v.sha256 = ? ORDER BY v.created_at DESC LIMIT 1",
                (sha,),
            ).fetchone()
            if row2 is not None:
                return dict(row2)
        except OSError:
            pass
    return None


def resolve_deliverable_ancestry(
    conn,
    targets: list[Path],
    *,
    work_dir: Path | None = None,
    recipe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Trace multi-generation editing provenance ('源片的源片' -> 中间片 -> 成片) and join Studio Vault lineage_edges."""
    import sys as _sys

    edit_scripts = Path(__file__).resolve().parent / "skills" / "edit-from-source" / "scripts"
    if str(edit_scripts) not in _sys.path:
        _sys.path.insert(0, str(edit_scripts))
    from media_input import trace_media_provenance

    seed_paths: list[Path] = []
    seen_seeds: set[str] = set()
    for t in targets or []:
        if t is None:
            continue
        pk = vault.path_key(t)
        if pk not in seen_seeds:
            seen_seeds.add(pk)
            seed_paths.append(t)

    if isinstance(recipe, dict) and work_dir is not None:
        for sinfo in (recipe.get("sources") or {}).values():
            if isinstance(sinfo, dict) and sinfo.get("path"):
                sp = _resolve_rel(work_dir, sinfo["path"])
                if sp and vault.path_key(sp) not in seen_seeds:
                    seen_seeds.add(vault.path_key(sp))
                    seed_paths.append(sp)

    direct_all: list[dict[str, Any]] = []
    inter_map: dict[str, dict[str, Any]] = {}
    root_map: dict[str, dict[str, Any]] = {}
    all_edges: list[dict[str, Any]] = []
    vault_upstream: list[dict[str, Any]] = []
    seen_vault_up: set[str] = set()
    max_depth = 0
    any_tracked = False

    for sp in seed_paths:
        tr = trace_media_provenance(sp)
        if not tr.get("tracked"):
            continue
        any_tracked = True
        max_depth = max(max_depth, int(tr.get("max_generation_depth") or 0))
        all_edges.extend(tr.get("edges") or [])
        for ds in tr.get("direct_sources") or []:
            vmatch = _match_vault_version(conn, ds["path"])
            direct_all.append({**ds, **({"vault": vmatch} if vmatch else {})})
        for im in tr.get("intermediate_sources") or []:
            pk = vault.path_key(im["path"])
            if pk not in inter_map:
                vmatch = _match_vault_version(conn, im["path"])
                inter_map[pk] = {**im, **({"vault": vmatch} if vmatch else {})}
        for rs in tr.get("root_sources") or []:
            pk = vault.path_key(rs["path"])
            vmatch = _match_vault_version(conn, rs["path"])
            rec = root_map.get(pk)
            if rec is None:
                rec = {**rs, **({"vault": vmatch} if vmatch else {})}
                root_map[pk] = rec
            else:
                for role in rs.get("roles") or []:
                    if role not in rec["roles"]:
                        rec["roles"].append(role)
                for iv in rs.get("intervals") or []:
                    if iv not in rec["intervals"]:
                        rec["intervals"].append(iv)
                rec["max_level"] = max(int(rec.get("max_level", 1)), int(rs.get("max_level", 1)))
            if vmatch and vmatch.get("version_id"):
                vlin = vault.lineage(conn, vmatch["version_id"], depth=6)
                for anc in vlin.get("ancestors") or []:
                    if anc["id"] not in seen_vault_up:
                        seen_vault_up.add(anc["id"])
                        vault_upstream.append({**anc, "downstream_root_path": rs["path"]})

    return {
        "tracked": any_tracked or bool(vault_upstream),
        "max_generation_depth": max_depth,
        "direct_sources": direct_all,
        "intermediate_sources": list(inter_map.values()),
        "root_sources": list(root_map.values()),
        "vault_upstream_ancestors": vault_upstream,
        "edges": all_edges,
    }


def _compute_recipe_diff(prev: dict[str, Any] | None, curr: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(prev, dict):
        return {"initial": True, "video_clips": len((curr.get("timeline") or {}).get("video") or []),
                "audio_tracks": len((curr.get("timeline") or {}).get("audio") or [])}
    changes: dict[str, Any] = {}
    p_tl, c_tl = prev.get("timeline") or {}, curr.get("timeline") or {}
    if p_tl.get("video") != c_tl.get("video"):
        changes["video_changed"] = True
        changes["video_clips_before"] = len(p_tl.get("video") or [])
        changes["video_clips_after"] = len(c_tl.get("video") or [])
    if p_tl.get("audio") != c_tl.get("audio"):
        changes["audio_changed"] = True
        changes["audio_tracks_before"] = len(p_tl.get("audio") or [])
        changes["audio_tracks_after"] = len(c_tl.get("audio") or [])
    if p_tl.get("subtitles") != c_tl.get("subtitles"):
        changes["subtitles_changed"] = True
    if prev.get("sources") != curr.get("sources"):
        old_keys, new_keys = set(prev.get("sources") or {}), set(curr.get("sources") or {})
        changes["sources_added"] = sorted(new_keys - old_keys)
        changes["sources_removed"] = sorted(old_keys - new_keys)
    if (prev.get("output") or {}).get("path") != (curr.get("output") or {}).get("path"):
        changes["output_changed"] = {"from": (prev.get("output") or {}).get("path"),
                                     "to": (curr.get("output") or {}).get("path")}
    return changes or {"metadata_only": True}


def _next_version_label(existing_labels: list[str]) -> str:
    if not existing_labels:
        return "v1"
    last = existing_labels[-1]
    if re.fullmatch(r"[A-Z]", last):
        return chr(ord(last) + 1) if last != "Z" else "AA"
    m = re.fullmatch(r"v(\d+)", last)
    if m:
        return f"v{int(m.group(1)) + 1}"
    return f"v{len(existing_labels) + 1}"


def _write_disk_ledger(conn, session_id: str) -> Path:
    sess = _session_view(conn, session_id)
    work_dir = Path(sess["work_dir"])
    ledger_path = work_dir / LEDGER_DIRNAME / LEDGER_FILENAME
    commits = [vault._row(r) for r in conn.execute(
        "SELECT * FROM edit_commits WHERE session_id = ? ORDER BY created_at", (session_id,))]
    finals = [vault._row(r) for r in conn.execute(
        "SELECT * FROM deliverables WHERE session_id = ? ORDER BY created_at", (session_id,))]
    payload = {
        "schema": LEDGER_SCHEMA,
        "session_id": session_id,
        "title": sess["title"],
        "script_id": sess.get("script_id"),
        "project_id": sess.get("project_id"),
        "status": sess["status"],
        "branch": sess["branch"],
        "head_commit_id": sess["head_commit_id"],
        "deferred_count": sess["deferred_count"],
        "finals": finals,
        "commits": commits,
        "updated_at": vault.now_iso(),
    }
    _atomic_write_json(ledger_path, payload)
    return ledger_path


def _session_view(conn, session_id: str, *, compact: bool = False) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM work_sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown session_id: {session_id}")
    s = vault._row(row)
    s.pop("work_dir_norm", None)
    if s.get("script_id"):
        scr = conn.execute("SELECT title FROM scripts WHERE id = ?", (s["script_id"],)).fetchone()
        s["script_title"] = scr[0] if scr else None
    s["commit_count"] = conn.execute("SELECT COUNT(*) FROM edit_commits WHERE session_id = ?", (session_id,)).fetchone()[0]
    live_cands = []
    for c in s.get("candidates") or []:
        p = Path(c) if isinstance(c, str) else Path(c.get("path", ""))
        if _is_regular_non_link(p):
            live_cands.append({"path": str(p), "size_bytes": p.stat().st_size,
                               "label": c.get("label") if isinstance(c, dict) else p.name})
    s["live_candidates"] = live_cands
    if compact:
        return {
            "session_id": s["id"],
            "title": s["title"],
            "script_id": s.get("script_id"),
            "script_title": s.get("script_title"),
            "work_dir": s["work_dir"],
            "status": s["status"],
            "deferred_count": s["deferred_count"],
            "defer_note": s.get("defer_note"),
            "candidate_count": len(live_cands),
            "candidates": [c["path"] for c in live_cands],
            "updated_at": s["updated_at"],
        }
    return s


# --------------------------------------------------------------------------------------------------
# Core operations
# --------------------------------------------------------------------------------------------------

def start_session(
    work_dir: str | Path,
    *,
    title: str | None = None,
    script_id: str | None = None,
    project_id: str | None = None,
    session_kind: str = "edit",
    host: str | None = None,
) -> dict[str, Any]:
    wd = Path(vault._text(str(work_dir), "work_dir"))
    if not wd.is_absolute():
        raise ValueError("work_dir must be an absolute directory path")
    wd.mkdir(parents=True, exist_ok=True)
    wd = wd.resolve()
    ts = vault.now_iso()
    with vault.connect(True) as conn:
        sid = vault.resolve_script(conn, script_id)
        pid = vault.resolve_project(conn, project_id)
        if sid and not pid:
            pid = conn.execute("SELECT project_id FROM scripts WHERE id = ?", (sid,)).fetchone()[0]
        hit = conn.execute(
            "SELECT id FROM work_sessions WHERE work_dir_norm = ? AND status IN ('active', 'pending_final', 'deferred') "
            "ORDER BY updated_at DESC LIMIT 1", (vault.path_key(wd),),
        ).fetchone()
        if hit:
            sess = _session_view(conn, hit[0])
            sess["resumed"] = True
            return {"session": sess}
        sess_id = vault.new_id("ses")
        ep = wd / "edit-project.json"
        conn.execute(
            "INSERT INTO work_sessions VALUES (?,?,?,?,?,?,?,?,'active',NULL,'main','[]','{}','[]',0,NULL,NULL,NULL,?,?,?)",
            (sess_id, pid, sid, title or wd.name, str(wd), vault.path_key(wd),
             str(ep) if ep.is_file() else None, session_kind, host or os.environ.get("RELAX_AGENT_HOST"), ts, ts),
        )
        return {"session": _session_view(conn, sess_id), "resumed": False}


def _snapshot_sort_key(path: Path) -> tuple[int, int, str]:
    name = path.name
    if name == "edit-project.json":
        return (2, 0, name)
    m = re.fullmatch(r"edit-project-([A-Z]+)\.json", name)
    if m:
        val = 0
        for ch in m.group(1):
            val = val * 26 + (ord(ch) - ord("A") + 1)
        return (0, val, name)
    m = re.fullmatch(r"edit-project-v?(\d+)\.json", name, re.I)
    if m:
        return (0, int(m.group(1)), name)
    return (1, int(path.stat().st_mtime_ns), name)


def import_edit_project(
    project_path: str | Path,
    *,
    script_id: str | None = None,
    project_id: str | None = None,
    title: str | None = None,
    host: str | None = None,
) -> dict[str, Any]:
    """Seamlessly absorb existing ``edit-project.json`` + sibling ``edit-project-A..O.json`` into a Git commit chain."""
    p = Path(vault._text(str(project_path), "project_path"))
    if p.is_dir():
        p = p / "edit-project.json"
    if not p.is_absolute() or p.name != "edit-project.json" or not p.is_file():
        raise ValueError(f"Expected existing absolute edit-project.json path: {p}")
    p = p.resolve()
    wd = p.parent
    head_doc = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(head_doc, dict):
        raise ValueError("edit-project.json must contain a JSON object")

    # Gather historical snapshots without touching edit-project.json!
    snap_paths: dict[str, Path] = {}
    for snap in wd.glob("edit-project-*.json"):
        if snap.is_file() and not snap.is_symlink():
            snap_paths[vault.path_key(snap)] = snap.resolve()
    for rel in (head_doc.get("cleanup") or {}).get("snapshots") or []:
        sp = _resolve_rel(wd, rel)
        if sp and sp.is_file() and sp != p:
            snap_paths[vault.path_key(sp)] = sp
    ordered_snaps = sorted(snap_paths.values(), key=_snapshot_sort_key) + [p]

    with vault.connect(True) as conn:
        sid = vault.resolve_script(conn, script_id)
        if sid is None:
            match = conn.execute("SELECT id FROM scripts WHERE project_path IS NOT NULL").fetchall()
            for r in match:
                sp = conn.execute("SELECT project_path FROM scripts WHERE id = ?", (r[0],)).fetchone()[0]
                if sp and vault.path_key(sp) == vault.path_key(p):
                    sid = r[0]
                    break
        pid = vault.resolve_project(conn, project_id)
        if sid and not pid:
            pid = conn.execute("SELECT project_id FROM scripts WHERE id = ?", (sid,)).fetchone()[0]

        existing = conn.execute("SELECT id FROM work_sessions WHERE work_dir_norm = ? ORDER BY updated_at DESC LIMIT 1",
                                (vault.path_key(wd),)).fetchone()
        ts = vault.now_iso()
        if existing:
            sess_id = existing[0]
        else:
            sess_id = vault.new_id("ses")
            conn.execute(
                "INSERT INTO work_sessions VALUES (?,?,?,?,?,?,?,?,'active',NULL,'main','[]','{}','[]',0,NULL,NULL,NULL,?,?,?)",
                (sess_id, pid, sid, title or head_doc.get("title") or wd.name, str(wd), vault.path_key(wd),
                 str(p), "edit", host or os.environ.get("RELAX_AGENT_HOST"), ts, ts),
            )

        imported_commits = []
        existing_labels = [r[0] for r in conn.execute(
            "SELECT version_label FROM edit_commits WHERE session_id = ? ORDER BY created_at", (sess_id,))]
        parent_id = conn.execute("SELECT head_commit_id FROM work_sessions WHERE id = ?", (sess_id,)).fetchone()[0]
        prev_doc = None
        if parent_id:
            pr = conn.execute("SELECT recipe_json FROM edit_commits WHERE id = ?", (parent_id,)).fetchone()
            if pr:
                prev_doc = vault._loads(pr[0])

        candidates: dict[str, dict[str, Any]] = {}
        sources_map: dict[str, dict[str, Any]] = {}
        intermediates: set[str] = set()

        for sp in ordered_snaps:
            try:
                doc = json.loads(sp.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            vlabel = str(doc.get("version") or sp.stem.replace("edit-project-", "") or _next_version_label(existing_labels))
            if sp != p and sp.name != "edit-project.json":
                intermediates.add(str(sp))
            # Collect sources / candidates / intermediates
            for skey, sinfo in (doc.get("sources") or {}).items():
                if isinstance(sinfo, dict) and sinfo.get("path"):
                    abs_s = _resolve_rel(wd, sinfo["path"])
                    if abs_s:
                        sources_map[skey] = {**sinfo, "path": str(abs_s)}
            out_info = doc.get("output") or {}
            out_abs = _resolve_rel(wd, out_info.get("path") if isinstance(out_info, dict) else None)
            if out_abs and out_abs.is_file():
                candidates[vault.path_key(out_abs)] = {"path": str(out_abs), "label": f"{vlabel}: {out_abs.name}"}
            cln = doc.get("cleanup") or {}
            for exp in cln.get("exports") or []:
                eabs = _resolve_rel(wd, exp)
                if eabs and eabs.is_file():
                    candidates[vault.path_key(eabs)] = {"path": str(eabs), "label": eabs.name}
            for inter in cln.get("intermediates") or []:
                iabs = _resolve_rel(wd, inter)
                if iabs and iabs.is_file():
                    intermediates.add(str(iabs))

            if vlabel in existing_labels and sp != p:
                prev_doc = doc
                continue
            # Avoid duplicate identical head commit on re-import
            if prev_doc == doc and parent_id is not None:
                continue
            cid = vault.new_id("cmt")
            diff = _compute_recipe_diff(prev_doc, doc)
            fps = {k: v.get("sha256") for k, v in (doc.get("sources") or {}).items() if isinstance(v, dict)}
            out_sha = vault.file_sha256(out_abs) if (out_abs and out_abs.is_file()) else None
            msg = f"Imported {sp.name} (version {vlabel})"
            conn.execute(
                "INSERT INTO edit_commits VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, sess_id, parent_id, vlabel, "main", None, host or "import", msg,
                 vault._json(doc), vault._json(diff), vault._json(fps),
                 str(out_abs) if out_abs else None, out_sha, None, vault.now_iso()),
            )
            parent_id = cid
            prev_doc = doc
            existing_labels.append(vlabel)
            imported_commits.append({"commit_id": cid, "version_label": vlabel, "file": sp.name})

        # Determine status: finalized if legacy .episode-cleanup.json already chose a final
        cur_status = conn.execute("SELECT status FROM work_sessions WHERE id = ?", (sess_id,)).fetchone()[0]
        receipt = wd / ".episode-cleanup.json"
        if receipt.is_file() and cur_status not in ("finalized_cleaned", "abandoned_cleaned"):
            new_status = "finalized_cleaned"
        elif candidates and cur_status == "active":
            new_status = "pending_final"
        else:
            new_status = cur_status

        conn.execute(
            "UPDATE work_sessions SET edit_project_path=?, head_commit_id=COALESCE(?, head_commit_id), status=?, "
            "candidates_json=?, sources_json=?, intermediates_json=?, script_id=COALESCE(?, script_id), "
            "project_id=COALESCE(?, project_id), updated_at=? WHERE id=?",
            (str(p), parent_id, new_status, vault._json(list(candidates.values())),
             vault._json(sources_map), vault._json(sorted(intermediates)), sid, pid, vault.now_iso(), sess_id),
        )
        ledger_path = _write_disk_ledger(conn, sess_id)
        return {
            "session": _session_view(conn, sess_id),
            "imported_commits": imported_commits,
            "ledger_path": str(ledger_path),
            "edit_project_compatible": True,
        }


def record_commit(
    session_id: str,
    *,
    message: str,
    recipe: dict[str, Any] | None = None,
    version_label: str | None = None,
    branch: str | None = None,
    tag: str | None = None,
    output_path: str | None = None,
    quality_report: dict[str, Any] | None = None,
    intermediates: list[str] | None = None,
    sources: dict[str, Any] | None = None,
    host: str | None = None,
    write_head_edit_project: bool = True,
) -> dict[str, Any]:
    """Append an immutable Git-like commit, keeping ``edit-project.json`` as HEAD (no flat A..O sprawl)."""
    msg = vault._text(message, "message")
    with vault.connect(True) as conn:
        sess = _session_view(conn, session_id)
        wd = Path(sess["work_dir"])
        ep = wd / "edit-project.json"
        parent_id = sess.get("head_commit_id")
        prev_doc = None
        if parent_id:
            pr = conn.execute("SELECT recipe_json FROM edit_commits WHERE id = ?", (parent_id,)).fetchone()
            if pr:
                prev_doc = vault._loads(pr[0])
        if recipe is None:
            if ep.is_file():
                recipe = json.loads(ep.read_text(encoding="utf-8-sig"))
            elif isinstance(prev_doc, dict):
                recipe = dict(prev_doc)
            else:
                recipe = {"version": "v1", "sources": {}, "timeline": {"video": [], "audio": [], "subtitles": []}}
        existing_labels = [r[0] for r in conn.execute(
            "SELECT version_label FROM edit_commits WHERE session_id = ? ORDER BY created_at", (session_id,))]
        vlabel = version_label or _next_version_label(existing_labels)
        br = branch or sess["branch"] or "main"
        cid = vault.new_id("cmt")

        doc = dict(recipe)
        doc["version"] = vlabel
        if sources:
            doc["sources"] = {**(doc.get("sources") or {}), **sources}
        out_abs = _resolve_rel(wd, output_path) if output_path else _resolve_rel(
            wd, (doc.get("output") or {}).get("path") if isinstance(doc.get("output"), dict) else None
        )
        if out_abs:
            doc["output"] = {**(doc.get("output") or {}), "path": str(out_abs)}
        if quality_report:
            doc["quality_report"] = quality_report
        ancestry = resolve_deliverable_ancestry(conn, [out_abs] if out_abs else [], work_dir=wd, recipe=doc)
        if ancestry.get("tracked"):
            doc["source_lineage"] = {
                "max_generation_depth": ancestry["max_generation_depth"],
                "root_sources": ancestry["root_sources"],
                "intermediate_sources": ancestry["intermediate_sources"],
                "direct_sources": ancestry["direct_sources"],
                "vault_upstream_ancestors": ancestry["vault_upstream_ancestors"],
            }
        # Backward-compatible ledger block — ignored by align_edit_timeline / music_timeline.py!
        doc["ledger"] = {"schema": LEDGER_SCHEMA, "session_id": session_id, "head_commit_id": cid, "branch": br}

        diff = _compute_recipe_diff(prev_doc, doc)
        fps = {}
        for skey, sinfo in (doc.get("sources") or {}).items():
            if isinstance(sinfo, dict):
                fps[skey] = sinfo.get("sha256")
        out_sha = vault.file_sha256(out_abs) if (out_abs and _is_regular_non_link(out_abs)) else None

        conn.execute(
            "INSERT INTO edit_commits VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, session_id, parent_id, vlabel, br, tag, host or os.environ.get("RELAX_AGENT_HOST"), msg,
             vault._json(doc), vault._json(diff), vault._json(fps),
             str(out_abs) if out_abs else None, out_sha, vault._json(quality_report) if quality_report else None,
             vault.now_iso()),
        )

        # Update session candidates, sources, intermediates and status
        cands = {vault.path_key(c["path"] if isinstance(c, dict) else c): (c if isinstance(c, dict) else {"path": c})
                 for c in (sess.get("candidates") or [])}
        if out_abs and _is_regular_non_link(out_abs):
            cands[vault.path_key(out_abs)] = {"path": str(out_abs), "label": f"{vlabel}: {out_abs.name}", "commit_id": cid}
        merged_sources = {**(sess.get("sources") or {}), **(doc.get("sources") or {})}
        # Protect discovered root masters ("源片的源片") as shared_origin & mark intermediate hops for optional cleanup
        for r_idx, rs in enumerate(ancestry.get("root_sources") or []):
            rp = Path(rs["path"])
            if _is_regular_non_link(rp) and not _is_scratch_intermediate_path(rp):
                already = any(
                    isinstance(v, dict) and v.get("path") and vault.path_key(v["path"]) == vault.path_key(rp)
                    for v in merged_sources.values()
                )
                if not already:
                    merged_sources[f"auto_root_{r_idx + 1}_{rp.stem[:24]}"] = {
                        "path": str(rp),
                        "disposition": "shared_origin",
                        "roles": rs.get("roles") or ["root_source"],
                    }
        merged_inter = set(sess.get("intermediates") or [])
        for inter in intermediates or []:
            iabs = _resolve_rel(wd, inter)
            if iabs:
                merged_inter.add(str(iabs))
        new_status = "pending_final" if cands and sess["status"] == "active" else sess["status"]
        conn.execute(
            "UPDATE work_sessions SET head_commit_id=?, branch=?, edit_project_path=?, status=?, candidates_json=?, "
            "sources_json=?, intermediates_json=?, updated_at=? WHERE id=?",
            (cid, br, str(ep) if write_head_edit_project else sess.get("edit_project_path"), new_status,
             vault._json(list(cands.values())), vault._json(merged_sources), vault._json(sorted(merged_inter)),
             vault.now_iso(), session_id),
        )
        if write_head_edit_project:
            _atomic_write_json(ep, doc)
        ledger_path = _write_disk_ledger(conn, session_id)
        return {"commit_id": cid, "version_label": vlabel, "diff": diff,
                **({"source_lineage": doc["source_lineage"]} if "source_lineage" in doc else {}),
                "edit_project_path": str(ep) if write_head_edit_project else None,
                "ledger_path": str(ledger_path), "session": _session_view(conn, session_id)}


def pending_sessions(*, window_id: str | None = None, include_snoozed: bool = False,
                     compact: bool = False) -> list[dict[str, Any]]:
    with vault.connect() as conn:
        rows = conn.execute(
            "SELECT id, snoozed_in_window FROM work_sessions WHERE status IN ('pending_final', 'deferred') "
            "ORDER BY updated_at DESC"
        ).fetchall()
        out = []
        for r in rows:
            if window_id and not include_snoozed and r["snoozed_in_window"] == window_id:
                continue
            out.append(_session_view(conn, r["id"], compact=compact))
        return out


def defer_session(session_id: str, *, window_id: str | None = None, note: str | None = None) -> dict[str, Any]:
    """Postpone finalization indefinitely (repeatable with zero cap). Snoozes only the current window."""
    with vault.connect(True) as conn:
        sess = _session_view(conn, session_id)
        if sess["status"] in ("finalized_cleaned", "abandoned_cleaned"):
            raise ValueError(f"Session is already closed ({sess['status']})")
        new_count = int(sess["deferred_count"]) + 1
        ts = vault.now_iso()
        conn.execute(
            "UPDATE work_sessions SET status='deferred', deferred_count=?, last_deferred_at=?, "
            "defer_note=COALESCE(?, defer_note), snoozed_in_window=?, updated_at=? WHERE id=?",
            (new_count, ts, note, window_id, ts, session_id),
        )
        _write_disk_ledger(conn, session_id)
        return {"session": _session_view(conn, session_id), "deferred_count": new_count,
                "snoozed_in_window": window_id}


def _check_protection(conn, path: Path, session_id: str, finals_keys: set[str], work_dir: Path) -> str | None:
    """Gate 2: return a non-empty protection reason if ``path`` MUST NEVER be deleted."""
    pk = vault.path_key(path)
    if pk in finals_keys:
        return "selected_final_deliverable"
    if path.name in ("edit-project.json", LEDGER_FILENAME, "edit-series.json"):
        return "ledger_or_series_manifest"
    if LEDGER_DIRNAME in path.parts:
        return "edit_ledger_file"
    # Check existing deliverables table
    if conn.execute("SELECT 1 FROM deliverables WHERE path_norm = ?", (pk,)).fetchone():
        return "bound_deliverable"
    # Check other active/deferred/pending sessions
    for r in conn.execute("SELECT id, sources_json, candidates_json FROM work_sessions WHERE id != ? AND "
                          "status NOT IN ('abandoned_cleaned')", (session_id,)):
        for sinfo in (vault._loads(r["sources_json"], {}) or {}).values():
            if isinstance(sinfo, dict) and sinfo.get("path") and vault.path_key(sinfo["path"]) == pk:
                return f"referenced_by_session:{r['id']}"
        for c in (vault._loads(r["candidates_json"], []) or []):
            cp = c["path"] if isinstance(c, dict) else c
            if cp and vault.path_key(cp) == pk:
                return f"candidate_in_session:{r['id']}"
    # Check Vault asset usage & origin/global/universe protection (covers BGM/SFX/voiceprint/character/scene origins!)
    ver = conn.execute("SELECT asset_id FROM asset_versions WHERE path_norm = ? OR blob_path = ? LIMIT 1",
                       (pk, str(path))).fetchone()
    if ver:
        usage = vault._usage(conn, ver[0])
        if usage.get("protected"):
            return "vault_protected_shared_or_origin_asset"
        if usage.get("script_count", 0) > 1 or usage.get("entity_defaults") or usage.get("collections") or usage.get("audio_usages"):
            return "vault_cross_referenced_asset"
    # Never delete files outside work_dir unless explicitly owned inside work_dir!
    try:
        path.resolve().relative_to(work_dir.resolve())
    except ValueError:
        return "external_shared_file_outside_workdir"
    return None


def _build_cleanup_plan(conn, session_id: str, finals: list[str], policy: str) -> dict[str, Any]:
    vault._choice(policy, CLEANUP_POLICIES, "policy")
    sess = _session_view(conn, session_id)
    wd = Path(sess["work_dir"]).resolve()

    # Gate 1: validate every selected final
    resolved_finals = []
    finals_keys: set[str] = set()
    for raw in finals:
        fp = _resolve_rel(wd, raw)
        if fp is None or not _is_regular_non_link(fp) or fp.stat().st_size == 0:
            raise ValueError(f"Selected final must be an existing nonempty regular file: {raw}")
        pk = vault.path_key(fp)
        if pk not in finals_keys:
            finals_keys.add(pk)
            resolved_finals.append({"path": str(fp), "size_bytes": fp.stat().st_size, "fp": _file_fp(fp)})

    # Build candidate deletion set: unselected candidates + intermediates + flat edit-project-*.json + disposable sources
    to_check: dict[str, tuple[Path, str]] = {}
    for c in sess.get("candidates") or []:
        cp = _resolve_rel(wd, c["path"] if isinstance(c, dict) else c)
        if cp and _is_regular_non_link(cp):
            to_check[vault.path_key(cp)] = (cp, "unselected_candidate")
    for inter in sess.get("intermediates") or []:
        ip = _resolve_rel(wd, inter)
        if ip and _is_regular_non_link(ip):
            to_check.setdefault(vault.path_key(ip), (ip, "intermediate"))
    for snap in wd.glob("edit-project-*.json"):
        if _is_regular_non_link(snap):
            to_check.setdefault(vault.path_key(snap.resolve()), (snap.resolve(), "superseded_flat_snapshot"))
    if policy == "final_and_ledger_only":
        for skey, sinfo in (sess.get("sources") or {}).items():
            if not isinstance(sinfo, dict) or not sinfo.get("path"):
                continue
            sp = _resolve_rel(wd, sinfo["path"])
            if not sp or not _is_regular_non_link(sp):
                continue
            if sinfo.get("disposition") == "shared_origin":
                continue
            to_check.setdefault(vault.path_key(sp), (sp, f"disposable_source:{skey}"))

    resolved_final_paths = [Path(f["path"]) for f in resolved_finals]
    final_ancestry = resolve_deliverable_ancestry(conn, resolved_final_paths, work_dir=wd) if resolved_final_paths else {}
    protected_root_keys = {
        vault.path_key(rs["path"])
        for rs in (final_ancestry.get("root_sources") or [])
        if rs.get("path") and not _is_scratch_intermediate_path(Path(rs["path"]))
    }

    delete_items, protected_kept = [], []
    for pk, (path, category) in sorted(to_check.items()):
        reason = "root_ancestor_master_source" if pk in protected_root_keys else _check_protection(conn, path, session_id, finals_keys, wd)
        if reason is not None:
            protected_kept.append({"path": str(path), "category": category, "reason": reason})
        else:
            delete_items.append({"path": str(path), "category": category,
                                 "size_bytes": path.stat().st_size, "fp": _file_fp(path)})

    # Also explicitly list protected shared sources if policy == keep_sources or shared_origin
    for skey, sinfo in (sess.get("sources") or {}).items():
        if isinstance(sinfo, dict) and sinfo.get("path"):
            sp = _resolve_rel(wd, sinfo["path"])
            if sp and _is_regular_non_link(sp) and vault.path_key(sp) not in to_check:
                protected_kept.append({"path": str(sp), "category": f"source:{skey}",
                                       "reason": "keep_sources_policy" if policy == "keep_sources" else "shared_origin"})

    plan = {
        "session_id": session_id,
        "policy": policy,
        "finals": resolved_finals,
        "delete": delete_items,
        "protected_kept": protected_kept,
        "reclaim_bytes": sum(d["size_bytes"] for d in delete_items),
        "ledger_kept": [str(wd / "edit-project.json"), str(wd / LEDGER_DIRNAME / LEDGER_FILENAME)],
    }
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]
    plan["preview_id"] = f"prev-{digest}"
    return plan


def preview_finalize(session_id: str, *, finals: list[str], policy: str = "final_and_ledger_only") -> dict[str, Any]:
    if not isinstance(finals, list) or not finals:
        raise ValueError("Provide finals: a nonempty list of 1 or more final deliverable file paths")
    with vault.connect() as conn:
        return _build_cleanup_plan(conn, session_id, finals, policy)


def finalize_and_clean(
    session_id: str,
    *,
    finals: list[str],
    preview_id: str,
    user_request: str,
    policy: str = "final_and_ledger_only",
    labels: list[str] | None = None,
    host: str | None = None,
) -> dict[str, Any]:
    """Gate 3 & 4: Verify preview_id + user_request, bind finals + commit ledger FIRST, then safely unlink."""
    vault._text(user_request, "user_request")
    vault._text(preview_id, "preview_id")
    if not isinstance(finals, list) or not finals:
        raise ValueError("Provide finals: a nonempty list of 1 or more final deliverable file paths")

    with vault.connect(True) as conn:
        plan = _build_cleanup_plan(conn, session_id, finals, policy)
        if plan["preview_id"] != preview_id:
            raise ValueError(f"Preview mismatch (files or selection changed since preview): "
                             f"expected {plan['preview_id']}, got {preview_id}")
        sess = _session_view(conn, session_id)
        wd = Path(sess["work_dir"]).resolve()
        sid = sess.get("script_id")
        pid = sess.get("project_id")
        head_cid = sess.get("head_commit_id")

        # Register & bind every selected final deliverable (and link every root/parent source into Vault lineage_edges!) BEFORE deleting anything!
        head_recipe = None
        if head_cid:
            hr = conn.execute("SELECT recipe_json FROM edit_commits WHERE id = ?", (head_cid,)).fetchone()
            if hr and hr[0]:
                head_recipe = vault._loads(hr[0], {})

        bound_finals = []
        for idx, item in enumerate(plan["finals"]):
            fp = Path(item["path"])
            sha = vault.file_sha256(fp)
            label = (labels[idx] if labels and idx < len(labels) else None) or ("primary_final" if idx == 0 else f"final_{idx + 1}")
            ancestry = resolve_deliverable_ancestry(conn, [fp], work_dir=wd, recipe=head_recipe)
            if not ancestry.get("tracked") and isinstance(head_recipe, dict) and head_recipe.get("source_lineage"):
                ancestry = dict(head_recipe["source_lineage"], tracked=True)

            parent_ver_ids: list[str] = []
            seen_pvers: set[str] = set()
            for rs in ancestry.get("root_sources") or []:
                rp = Path(rs["path"])
                p_vid = (rs.get("vault") or {}).get("version_id")
                p_aid = (rs.get("vault") or {}).get("asset_id")
                if not p_vid and _is_regular_non_link(rp) and not _is_scratch_intermediate_path(rp):
                    # Auto-register untouched root master ("源片的源片") as protected origin reference in Studio Vault!
                    p_aid, p_vid, _ = vault.register_asset(
                        conn, rp, title=rp.stem, asset_tier="origin",
                        project_id=pid, script_id=sid,
                        tags=["auto_captured_root_source"], usage_role="source_master",
                    )
                    rs["vault"] = {"asset_id": p_aid, "version_id": p_vid, "asset_tier": "origin"}
                if p_vid and p_vid not in seen_pvers:
                    seen_pvers.add(p_vid)
                    parent_ver_ids.append(p_vid)

            for src_node in [*(ancestry.get("direct_sources") or []), *(ancestry.get("intermediate_sources") or [])]:
                svid = (src_node.get("vault") or {}).get("version_id")
                if svid and svid not in seen_pvers:
                    seen_pvers.add(svid)
                    parent_ver_ids.append(svid)

            prov_payload: dict[str, Any] = {
                "session_id": session_id,
                "head_commit_id": head_cid,
                "user_request": user_request,
            }
            if ancestry.get("tracked"):
                prov_payload["source_lineage"] = {
                    "max_generation_depth": ancestry.get("max_generation_depth", 0),
                    "root_sources": ancestry.get("root_sources", []),
                    "intermediate_sources": ancestry.get("intermediate_sources", []),
                    "direct_sources": ancestry.get("direct_sources", []),
                    "vault_upstream_ancestors": ancestry.get("vault_upstream_ancestors", []),
                    "edges": ancestry.get("edges", []),
                }

            aid, vid, _ = vault.register_asset(
                conn, fp, title=f"{sess['title']} ({label})", asset_tier="output",
                reuse_scope="script_only", project_id=pid, script_id=sid,
                tags=["final_deliverable", label], usage_role="final_deliverable",
                parents=parent_ver_ids or None,
                provenance=prov_payload,
            )
            if sid:
                vault.bind_asset(conn, sid, aid, usage_role="final_deliverable", selection_state="final",
                                 pinned_version_id=vid)
            did = vault.new_id("dlv")
            conn.execute(
                "INSERT INTO deliverables VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (did, session_id, sid, aid, vid, head_cid, label, str(fp), vault.path_key(fp), sha, None,
                 1 if idx == 0 else 0, vault.now_iso()),
            )
            bound_finals.append({
                "deliverable_id": did,
                "asset_id": aid,
                "version_id": vid,
                "label": label,
                "path": str(fp),
                "sha256": sha,
                "parent_version_ids": parent_ver_ids,
                **({"source_lineage": prov_payload["source_lineage"]} if "source_lineage" in prov_payload else {}),
            })

        # Tag head commit as final
        if head_cid:
            conn.execute("UPDATE edit_commits SET tag = COALESCE(tag, 'final-v1') WHERE id = ?", (head_cid,))
        conn.execute(
            "UPDATE work_sessions SET status='finalized_cleaned', snoozed_in_window=NULL, updated_at=? WHERE id=?",
            (vault.now_iso(), session_id),
        )
        ledger_path = _write_disk_ledger(conn, session_id)

    # Gate 4: unlink only after DB + ledger.json are durably committed!
    deleted, failed = [], []
    for item in plan["delete"]:
        p = Path(item["path"])
        try:
            if _file_fp(p) == item["fp"]:
                p.unlink()
                deleted.append(item["path"])
            else:
                failed.append({"path": item["path"], "reason": "changed_during_finalize"})
        except OSError as exc:
            failed.append({"path": item["path"], "reason": str(exc)})
    return {
        "session_id": session_id,
        "status": "finalized_cleaned",
        "policy": policy,
        "finals": bound_finals,
        "deleted_count": len(deleted),
        "deleted": deleted,
        "protected_kept": plan["protected_kept"],
        "failed": failed,
        "reclaimed_bytes": plan["reclaim_bytes"],
        "ledger_path": str(ledger_path),
    }


def abandon_and_clean(session_id: str, *, preview_id: str | None = None, user_request: str | None = None,
                      policy: str = "final_and_ledger_only", apply: bool = False) -> dict[str, Any]:
    with vault.connect(True) as conn:
        plan = _build_cleanup_plan(conn, session_id, [], policy)
        if not apply:
            return plan
        vault._text(user_request, "user_request")
        if plan["preview_id"] != preview_id:
            raise ValueError("Preview mismatch for abandon_and_clean")
        conn.execute("UPDATE work_sessions SET status='abandoned_cleaned', snoozed_in_window=NULL, updated_at=? WHERE id=?",
                     (vault.now_iso(), session_id))
        ledger_path = _write_disk_ledger(conn, session_id)
    deleted = []
    for item in plan["delete"]:
        p = Path(item["path"])
        if _file_fp(p) == item["fp"]:
            p.unlink(missing_ok=True)
            deleted.append(item["path"])
    return {"session_id": session_id, "status": "abandoned_cleaned", "deleted": deleted,
            "protected_kept": plan["protected_kept"], "ledger_path": str(ledger_path)}


def list_finals(*, script_id: str | None = None, session_id: str | None = None) -> dict[str, Any]:
    clauses, params = ["1=1"], []
    with vault.connect() as conn:
        if script_id:
            clauses.append("script_id = ?")
            params.append(vault.resolve_script(conn, script_id))
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        rows = [vault._row(r) for r in conn.execute(
            f"SELECT * FROM deliverables WHERE {' AND '.join(clauses)} ORDER BY created_at DESC", params)]
        for r in rows:
            r["exists"] = os.path.isfile(r["path"])
            r.pop("path_norm", None)
    return {"finals": rows}


def studio_deliverable(action: str, **kw) -> dict[str, Any]:
    if action == "start_session":
        return start_session(kw.get("work_dir"), title=kw.get("title"), script_id=kw.get("script_id"),
                             project_id=kw.get("project_id"), session_kind=kw.get("session_kind") or "edit",
                             host=kw.get("host"))
    if action == "import_edit_project":
        return import_edit_project(kw.get("project_path"), script_id=kw.get("script_id"),
                                   project_id=kw.get("project_id"), title=kw.get("title"), host=kw.get("host"))
    if action == "record_commit":
        return record_commit(
            vault._text(kw.get("session_id"), "session_id"), message=kw.get("message"),
            recipe=kw.get("recipe"), version_label=kw.get("version_label"), branch=kw.get("branch"),
            tag=kw.get("tag"), output_path=kw.get("output_path"), quality_report=kw.get("quality_report"),
            intermediates=kw.get("intermediates"), sources=kw.get("sources"), host=kw.get("host"),
            write_head_edit_project=bool(kw.get("write_head_edit_project", True)),
        )
    if action == "log":
        sid = vault._text(kw.get("session_id"), "session_id")
        with vault.connect() as conn:
            sess = _session_view(conn, sid)
            commits = [vault._row(r) for r in conn.execute(
                "SELECT id, parent_id, version_label, branch, tag, host, message, diff_summary_json, "
                "output_path, output_sha256, quality_report_json, created_at "
                "FROM edit_commits WHERE session_id = ? ORDER BY created_at", (sid,))]
            return {"session": sess, "commits": commits}
    if action == "diff":
        with vault.connect() as conn:
            a = conn.execute("SELECT * FROM edit_commits WHERE id = ?", (vault._text(kw.get("from_commit"), "from_commit"),)).fetchone()
            b = conn.execute("SELECT * FROM edit_commits WHERE id = ?", (vault._text(kw.get("to_commit"), "to_commit"),)).fetchone()
            if not a or not b:
                raise ValueError("Both from_commit and to_commit must exist")
            return {"from_commit": a["id"], "to_commit": b["id"],
                    "from_label": a["version_label"], "to_label": b["version_label"],
                    "diff": _compute_recipe_diff(vault._loads(a["recipe_json"]), vault._loads(b["recipe_json"]))}
    if action == "export_recipe":
        with vault.connect() as conn:
            cid = kw.get("commit_id")
            if not cid:
                sess = _session_view(conn, vault._text(kw.get("session_id"), "session_id"))
                cid = sess.get("head_commit_id")
            row = conn.execute("SELECT * FROM edit_commits WHERE id = ?", (cid,)).fetchone()
            if not row:
                raise ValueError(f"Unknown commit_id: {cid}")
            recipe = vault._loads(row["recipe_json"])
            if kw.get("output"):
                out = Path(kw["output"])
                if not out.is_absolute():
                    raise ValueError("output must be an absolute path")
                _atomic_write_json(out, recipe)
            return {"commit_id": row["id"], "version_label": row["version_label"],
                    "recipe": recipe, "written_to": kw.get("output")}
    if action == "pending":
        items = pending_sessions(window_id=kw.get("window_id"), include_snoozed=bool(kw.get("include_snoozed", False)))
        return {"pending_count": len(items), "sessions": items}
    if action == "defer":
        return defer_session(vault._text(kw.get("session_id"), "session_id"),
                             window_id=kw.get("window_id"), note=kw.get("note"))
    if action == "preview_finalize":
        return preview_finalize(vault._text(kw.get("session_id"), "session_id"),
                                finals=kw.get("finals") or [], policy=kw.get("policy") or "final_and_ledger_only")
    if action == "finalize_and_clean":
        return finalize_and_clean(
            vault._text(kw.get("session_id"), "session_id"), finals=kw.get("finals") or [],
            preview_id=kw.get("preview_id"), user_request=kw.get("user_request"),
            policy=kw.get("policy") or "final_and_ledger_only", labels=kw.get("labels"), host=kw.get("host"),
        )
    if action == "abandon_and_clean":
        return abandon_and_clean(
            vault._text(kw.get("session_id"), "session_id"), preview_id=kw.get("preview_id"),
            user_request=kw.get("user_request"), policy=kw.get("policy") or "final_and_ledger_only",
            apply=bool(kw.get("apply", False)),
        )
    if action == "list_finals":
        return list_finals(script_id=kw.get("script_id"), session_id=kw.get("session_id"))
    if action == "lineage":
        with vault.connect() as conn:
            target_paths: list[Path] = []
            wd: Path | None = None
            recipe_doc: dict[str, Any] | None = None
            vault_lin: dict[str, Any] | None = None

            if kw.get("deliverable_id"):
                drow = conn.execute("SELECT * FROM deliverables WHERE id = ?", (kw["deliverable_id"],)).fetchone()
                if not drow:
                    raise ValueError(f"Unknown deliverable_id: {kw['deliverable_id']}")
                target_paths.append(Path(drow["path"]))
                if drow["version_id"]:
                    vault_lin = vault.lineage(conn, drow["version_id"], depth=int(kw.get("depth") or 6))
                    prow = conn.execute("SELECT provenance_json FROM asset_versions WHERE id = ?", (drow["version_id"],)).fetchone()
                    if prow and prow[0]:
                        saved_p = vault._loads(prow[0], {})
                        if isinstance(saved_p, dict) and saved_p.get("source_lineage"):
                            return {"deliverable_id": drow["id"], "path": drow["path"],
                                    "vault_lineage": vault_lin, "source_lineage": saved_p["source_lineage"]}
            if kw.get("path") or kw.get("output_path"):
                raw_p = str(kw.get("path") or kw.get("output_path"))
                p_obj = Path(raw_p).expanduser()
                if not p_obj.is_absolute():
                    raise ValueError("path must be an absolute file path")
                target_paths.append(p_obj.resolve() if p_obj.exists() else p_obj)
                vrow = conn.execute(
                    "SELECT id FROM asset_versions WHERE path_norm = ? ORDER BY version_no DESC LIMIT 1",
                    (vault.path_key(p_obj),),
                ).fetchone()
                if vrow:
                    vault_lin = vault.lineage(conn, vrow[0], depth=int(kw.get("depth") or 6))
            if kw.get("session_id"):
                sess = _session_view(conn, vault._text(kw.get("session_id"), "session_id"))
                wd = Path(sess["work_dir"])
                cid = kw.get("commit_id") or sess.get("head_commit_id")
                if cid:
                    crow = conn.execute("SELECT recipe_json, output_path FROM edit_commits WHERE id = ?", (cid,)).fetchone()
                    if crow:
                        recipe_doc = vault._loads(crow["recipe_json"], {})
                        if crow["output_path"] and not target_paths:
                            target_paths.append(Path(crow["output_path"]))
                if not target_paths:
                    for frow in conn.execute("SELECT path, version_id FROM deliverables WHERE session_id = ?", (sess["id"],)):
                        target_paths.append(Path(frow["path"]))
                        if frow["version_id"] and vault_lin is None:
                            vault_lin = vault.lineage(conn, frow["version_id"], depth=int(kw.get("depth") or 6))
            if not target_paths and not recipe_doc:
                raise ValueError("Provide path, deliverable_id, or session_id for studio_deliverable(action='lineage')")
            anc = resolve_deliverable_ancestry(conn, target_paths, work_dir=wd, recipe=recipe_doc)
            if not anc.get("tracked") and isinstance(recipe_doc, dict) and recipe_doc.get("source_lineage"):
                anc = dict(recipe_doc["source_lineage"], tracked=True)
            return {
                "targets": [str(p) for p in target_paths],
                "source_lineage": anc,
                **({"vault_lineage": vault_lin} if vault_lin is not None else {}),
            }
    raise ValueError(f"Unsupported studio_deliverable action: {action}")
