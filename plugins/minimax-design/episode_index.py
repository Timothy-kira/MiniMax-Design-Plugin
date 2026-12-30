"""Read and maintain the episode registry shared by editing and cleanup."""

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath

from controller import exclusive_file_lock, read_json, save


INDEX_FILENAME = "edit-series.json"
EPISODE_KINDS = {"regular", "special"}
EPISODE_FIELDS = {"id", "episode", "title", "season", "number", "kind", "position_confirmed",
                  "project", "script", "files", "tags", "notes"}


def text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value


def index_file(index):
    path = Path(text(os.fspath(index), "index"))
    if not path.is_absolute():
        raise ValueError("Use an absolute edit-series.json path or series directory")
    if path.is_dir():
        path = path / INDEX_FILENAME
    if path.name != INDEX_FILENAME:
        raise ValueError("Use edit-series.json as the series index name")
    if path.is_symlink():
        raise ValueError("The series index must be a local manifest, not a symbolic link")
    return path.resolve()


def series_lock(index_path):
    lock = index_path.with_name(".series-index.lock")
    return exclusive_file_lock(lock, "Another operation is updating this series index; retry shortly")


def read_series(index):
    path = index_file(index)
    return path, read_json(path)


def write_series(index_path, document):
    """Publish validated metadata while the caller holds the series lock."""
    series_entries(index_path, document)
    save(index_path, document)


def _file_path(base, value):
    path = text(value, "file path")
    windows = PureWindowsPath(path)
    if os.name != "nt" and windows.anchor:
        if Path(path).is_absolute():
            return str(Path(path).resolve())
        # Keep historical Windows references readable on another host.
        return windows.as_posix()
    return str((base / path.replace("\\", "/")).resolve())


def _text_array(values, field):
    if not isinstance(values, list):
        raise ValueError(f"{field} must be an array")
    return [text(value, field) for value in values]


def _positive_or_unknown(value, field):
    if value is not None and (type(value) is not int or value < 1):
        raise ValueError(f"{field} must be a positive integer or null")
    return value


def _entry(index_path, row):
    if not isinstance(row, dict):
        raise ValueError("Each series episode must be an object")
    title = text(row.get("title", row.get("episode")), "episode title")
    name = text(row.get("episode", title), "episode label")
    legacy_identity = json.dumps([name, row.get("project"), row.get("script")], ensure_ascii=False).encode("utf-8")
    identity = text(row.get("id", "legacy-" + hashlib.sha256(legacy_identity).hexdigest()[:16]), "episode ID")
    kind = row.get("kind", "regular")
    if not isinstance(kind, str) or kind not in EPISODE_KINDS:
        raise ValueError("episode kind must be regular or special")
    position_confirmed = row.get("position_confirmed", True)
    if type(position_confirmed) is not bool:
        raise ValueError("position_confirmed must be a boolean")
    base = index_path.parent
    files = row.get("files", {})
    if not isinstance(files, dict):
        raise ValueError("files must map categories to arrays of file paths")
    mapped = {text(category, "file category"): list(dict.fromkeys(_file_path(base, value) for value in
              _text_array(values, f"files.{category}"))) for category, values in files.items()}
    primary = {role: _file_path(base, row[role]) if row.get(role) is not None else None
               for role in ("script", "project")}
    notes = row.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise ValueError("notes must be a string or null")
    return {"id": identity, "episode": name, "title": title,
            "season": _positive_or_unknown(row.get("season"), "season"),
            "number": _positive_or_unknown(row.get("number"), "episode number"),
            "kind": kind, "position_confirmed": position_confirmed, **primary, "files": mapped,
            "tags": list(dict.fromkeys(_text_array(row.get("tags", []), "tags"))), "notes": notes}


def series_entries(index_path, document):
    if not isinstance(document, dict) or not isinstance(document.get("episodes"), list):
        raise ValueError("The series index must contain an episodes array")
    entries = [_entry(index_path, row) for row in document["episodes"]]
    if len({row["id"].casefold() for row in entries}) != len(entries):
        raise ValueError("Episode IDs must be unique")
    numbered = [row for row in timeline_entries(entries) if row["number"] is not None]
    positions = [(row["season"], row["number"]) for row in numbered if row["season"] is not None]
    if len(set(positions)) != len(positions):
        raise ValueError("Confirmed regular episodes must have unique season and episode numbers")
    # Unseasoned entries keep their slots relative to known seasons and legacy entries.
    categorized = [row for row in numbered if row["season"] is not None]
    unseasoned = [row for row in numbered if row["season"] is None]
    ordered_slots = {}
    for original, order in ((categorized, sorted(categorized, key=lambda row: (row["season"], row["number"]))),
                            (unseasoned, sorted(unseasoned, key=lambda row: row["number"]))):
        ordered_slots.update({old["id"]: new for old, new in zip(original, order)})
    return [ordered_slots.get(row["id"], row) for row in entries]


def timeline_entries(entries, kind="regular"):
    return [row for row in entries if row["position_confirmed"] and row["kind"] == kind]


def _paths(row, file_kind=None):
    paths = [path for role in ("script", "project") if file_kind in (None, role) and (path := row[role])]
    if file_kind is None:
        for values in row["files"].values():
            paths.extend(values)
    else:
        paths.extend(row["files"].get(file_kind, []))
    return list(dict.fromkeys(paths))


def resolve_episode(index_path, entries, selector):
    selector = text(selector, "episode selector")
    label = selector.casefold()
    exact_ids = [row for row in entries if label == row["id"].casefold()]
    if exact_ids:
        return exact_ids
    exact_titles = [row for row in entries if label in {row["title"].casefold(), row["episode"].casefold()}]
    if exact_titles:
        return exact_titles
    try:
        path_key = os.path.normcase(_file_path(index_path.parent, selector))
    except (OSError, ValueError):
        return []
    return [row for row in entries if any(os.path.normcase(path) == path_key for path in _paths(row))]


def _window(value, field):
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a nonnegative integer")
    return value


def series_index(index, episode=None, season=None, before=1, after=1, kind=None, query=None, file_kind=None):
    path, document = read_series(index)
    entries = series_entries(path, document)
    season = _positive_or_unknown(season, "season")
    before, after = _window(before, "before"), _window(after, "after")
    if kind is not None and (not isinstance(kind, str) or kind not in EPISODE_KINDS):
        raise ValueError("kind must be regular or special")
    term = text(query, "query").casefold() if query is not None else None
    if file_kind is not None:
        text(file_kind, "file_kind")

    def match(row):
        if kind is not None and row["kind"] != kind or file_kind is not None and not _paths(row, file_kind):
            return False
        terms = [row["id"], row["title"], row["episode"], row["notes"] or "", *row["tags"], *_paths(row, file_kind)]
        return term is None or any(term in item.casefold() for item in terms)

    def view(row):
        return {**row, "matching_files": _paths(row, file_kind)} if file_kind is not None else row

    scope = [row for row in entries if (season is None or row["season"] == season)
             and (kind is None or row["kind"] == kind)]
    response = {"index": str(path), "series_title": document.get("title", path.parent.name), "status": "ok",
                "episodes": [view(row) for row in scope if match(row)], "episode": None,
                "previous": [], "next": [], "previous_season": None, "next_season": None}
    if episode is not None:
        matches = resolve_episode(path, scope, episode)
        if len(matches) != 1:
            return {**response, "status": "ambiguous" if matches else "episode_not_found",
                    "matches": [view(row) for row in matches]}
        selected = matches[0]
        response["episode"] = view(selected)
        season = selected["season"]
        if selected["position_confirmed"]:
            timeline = timeline_entries(entries, selected["kind"])
            i = timeline.index(selected)
            response["previous"] = [view(row) for row in timeline[max(0, i - before):i]]
            response["next"] = [view(row) for row in timeline[i + 1:i + 1 + after]]
    if season is not None:
        known = sorted({row["season"] for row in entries if row["season"] is not None})
        if season not in known:
            return {**response, "status": "season_not_found"}
        i = known.index(season)
        for key, adjacent in (("previous_season", known[i - 1] if i else None),
                              ("next_season", known[i + 1] if i + 1 < len(known) else None)):
            if adjacent is not None:
                response[key] = {"season": adjacent,
                                 "episodes": [view(row) for row in entries if row["season"] == adjacent and match(row)]}
    return response


def upsert_series_episode(index, episode):
    path = index_file(index)
    if not isinstance(episode, dict) or set(episode) - EPISODE_FIELDS:
        raise ValueError("Supply an episode object with supported series fields")
    identity = text(episode.get("id"), "episode ID")
    with series_lock(path):
        document = read_json(path) if path.is_file() else {"episodes": []}
        series_entries(path, document)
        rows = document["episodes"]
        position = next((i for i, previous in enumerate(rows)
                         if _entry(path, previous)["id"].casefold() == identity.casefold()), None)
        if position is None:
            rows.append(dict(episode))
            value = rows[-1]
        else:
            prior = rows[position]
            identity = _entry(path, prior)["id"]
            value = rows[position] = {**prior, **episode, "id": identity}
        entry = _entry(path, value)
        write_series(path, document)
    return {"index": str(path), "status": "created" if position is None else "updated", "episode": entry}
