"""List, preview or finalize the explicitly registered products of one edit project."""

import argparse
import hashlib
import json
import os
import re
from pathlib import Path, PureWindowsPath
import stat
import tempfile


from media_index import PROJECT_INDEX


RECEIPT = ".episode-cleanup.json"
INTERMEDIATES_RECEIPT = ".episode-intermediates-cleanup.json"
RECEIPTS = (RECEIPT, INTERMEDIATES_RECEIPT)
SERIES_CLEANUP_QUEUE = ".series-cleanup-queue.json"


def regular_path(path):
    """Inspect without following symbolic links or Windows reparse points."""
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"Link or reparse point: {component}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected an individual regular file: {path}")
    return info


def fingerprint(info):
    if info is None:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def preview_digest(plan):
    snapshot = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(snapshot).hexdigest()


def path_text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonempty file path")
    return value


def owned(root, value):
    # Apply the Windows filename rules on all hosts so saved manifests are portable.
    text = path_text(value)
    name = PureWindowsPath(text)
    if name.anchor or not name.parts:
        raise ValueError(f"Expected an episode-relative file path: {text}")
    for part in name.parts:
        if (part == ".." or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                or any(ord(c) < 32 or c in '<>:"|?*' for c in part)):
            raise ValueError(f"Unsafe episode-relative file path: {text}")
    return root.joinpath(*name.parts)


def paths(section, key):
    values = section.get(key, [])
    if not isinstance(values, list):
        raise ValueError(f"{key} must be an array of paths")
    return [path_text(value) for value in values]


def read_object(path):
    with path.open(encoding="utf-8-sig") as stream:
        obj = json.load(stream)
    if not isinstance(obj, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return obj


def external_or_local(base, value):
    return (base / path_text(value)).resolve()


def output_path(base, value):
    # Allow an existing external export as a final, but never grant deletion access to it.
    text = path_text(value)
    windows = PureWindowsPath(text)
    if windows.anchor.startswith(("\\\\?\\", "\\\\.\\")) or (windows.drive and not windows.root):
        raise ValueError(f"Invalid output path: {text}")
    for component in windows.parts[1 if windows.anchor else 0:]:
        if component != ".." and (component.endswith((" ", ".")) or PureWindowsPath(component).is_reserved()
                                  or any(ord(c) < 32 or c in '<>:"|?*' for c in component)):
            raise ValueError(f"Invalid output path: {text}")
    unresolved = base / text
    regular_path(unresolved)
    return unresolved.resolve()


def series_members(series, series_path, keep):
    parent = series_path.parent
    episodes = series.get("episodes")
    if not isinstance(episodes, list):
        raise ValueError(f"Invalid episode list: {series_path}")
    members = set()
    working_projects = set()
    for entry in episodes:
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid episode entry: {series_path}")
        if entry.get("project") is not None:
            members.add(external_or_local(parent, entry["project"]))
        if entry.get("script") is not None:
            keep.add(external_or_local(parent, entry["script"]))
        files = entry.get("files", {})
        if not isinstance(files, dict) or any(not category.strip() for category in files):
            raise ValueError(f"Invalid episode file categories: {series_path}")
        for category in files:
            registered = {external_or_local(parent, value) for value in paths(files, category)}
            keep.update(registered)
            if category == "project":
                working_projects.update(registered)
    return members, working_projects


def protection(project, apply, series_index=None):
    """Read only registered series projects and snapshots, never discover deletion targets."""
    root = project.parent
    keep = {project, *(root / name for name in RECEIPTS)}
    watched = {}

    def read(path, optional=False):
        info = regular_path(path)
        watched[path] = fingerprint(info)
        if optional and info is None:
            return None
        return read_object(path)

    def protect_inputs(doc, manifest):
        base = manifest.parent
        keep.add(manifest)
        sources = doc["sources"]
        if not isinstance(sources, dict):
            raise ValueError(f"Expected a source table: {manifest}")
        for source in sources.values():
            keep.add(external_or_local(base, source["path"]))
        cleanup = doc.get("cleanup", {})
        if not isinstance(cleanup, dict):
            raise ValueError(f"Invalid cleanup section: {manifest}")
        for value in paths(cleanup, "keep"):
            keep.add(external_or_local(base, value))
        return cleanup

    def read_project(manifest, peer):
        doc = read(manifest)
        cleanup = protect_inputs(doc, manifest)
        for value in paths(cleanup, "snapshots"):
            snapshot = owned(manifest.parent, value)
            protect_inputs(read(snapshot), snapshot)
        if peer:
            if doc.get("output"):
                keep.add(external_or_local(manifest.parent, doc["output"]["path"]))
            for key in ("exports", "intermediates"):
                for value in paths(cleanup, key):
                    keep.add(owned(manifest.parent, value).resolve())
            for name in RECEIPTS:
                receipt = manifest.parent / name
                keep.add(receipt)
                saved = read(receipt, optional=True)
                if saved is not None:
                    keep.add(external_or_local(manifest.parent, saved["final"]))
        return doc

    doc = read_project(project, False)
    if series_index is not None:
        series_index = Path(series_index)
        if not series_index.is_absolute() or series_index.name != "edit-series.json":
            raise ValueError("Pass an absolute edit-series.json path")
        regular_path(series_index)
        indexes = (series_index.resolve(strict=True),)
    else:
        indexes = (parent / "edit-series.json" for parent in (root, *root.parents))
    selected_index = None
    for series_path in indexes:
        series = read(series_path, optional=series_index is None)
        if series is None:
            continue
        selected_index = str(series_path)
        # The queue is protected even when the series index shares the episode directory.
        # Its worker updates queue progress independently of the frozen cleanup plan.
        keep.update((series_path, series_path.parent / SERIES_CLEANUP_QUEUE))
        members, working_projects = series_members(series, series_path, keep)
        if apply and project not in members:
            raise ValueError(f"Register {project} in {series_path} before applying cleanup")
        for peer in (members | working_projects) - {project}:
            read_project(peer, True)
        break
    return doc, keep, watched, selected_index


def save_choice(path, receipt):
    # Publish a complete immutable receipt without replacing a competing choice.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".episode-choice-")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            os.rename(tmp, path)  # Unlike POSIX rename, fails if the target exists.
        else:
            os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def generated_indexes(root):
    """Only include filenames generated by preview tools in this episode's cache."""
    cache = root / PROJECT_INDEX
    try:
        info = cache.lstat()
    except FileNotFoundError:
        return set()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        return set()
    return {path for path in cache.iterdir() if re.fullmatch(
        r"(?:f-[a-f0-9]{24}\.pts\.z|frames-[a-f0-9]{64}\.(?:pts\.z|json)|source-[a-f0-9]{64}\.json)",
        path.name,
    ) and path.is_file() and not path.is_symlink()}


def run(project, final, apply, expect_preview=None, intermediates_only=False, series_index=None):
    project = project.absolute()
    if project.is_dir():
        project = project / "edit-project.json"
    if project.name != "edit-project.json":
        raise ValueError("Pass the episode directory or its edit-project.json")
    regular_path(project)
    project = project.resolve(strict=True)
    if apply and final is None:
        raise ValueError("--apply requires an explicitly confirmed --final")
    if expect_preview is not None and not apply:
        raise ValueError("--expect-preview is only used with --apply")
    if intermediates_only and apply and not expect_preview:
        raise ValueError("--intermediates-only --apply requires the reviewed --expect-preview")
    root = project.parent
    doc, keep, watched, selected_index = protection(project, apply, series_index)
    settings = doc.get("cleanup", {})
    exports = {owned(root, p) for p in paths(settings, "exports")}
    intermediates = {owned(root, p) for p in paths(settings, "intermediates")} | generated_indexes(root)
    registered = intermediates if intermediates_only else exports | intermediates
    choices = set(exports)
    if doc.get("output"):
        choices.add(output_path(root, doc["output"]["path"]))
    if intermediates_only:
        keep.update(path.resolve() for path in choices)

    receipt_path = root / (INTERMEDIATES_RECEIPT if intermediates_only else RECEIPT)
    receipt = None
    for name in RECEIPTS:
        path = root / name
        info = regular_path(path)
        watched[path] = fingerprint(info)
        if info is not None:
            saved_receipt = read_object(path)
            keep.add(external_or_local(root, saved_receipt["final"]))
            if path == receipt_path:
                receipt = saved_receipt
    selected = output_path(root, final) if final is not None else None
    if receipt is not None:
        if intermediates_only and (receipt.get("scope") != "intermediates_only"
                                   or receipt.get("series_index") != selected_index):
            raise ValueError("The confirmed cleanup belongs to a different series index")
        saved = output_path(root, receipt["final"])
        if selected is not None and selected != saved:
            raise ValueError(f"Already confirmed a different final: {saved}")
        selected = saved
        choices.add(saved)

    files = {p: regular_path(p) for p in registered | choices}
    candidates = {p: files[p] for p in choices if files[p] and files[p].st_size > 0
                  and p.resolve() not in watched and p.resolve() != receipt_path}
    if selected is not None and selected not in candidates:
        raise ValueError("Selected final must be a nonempty existing registered export or output")

    def display(path):
        return (path.relative_to(root) if path.is_relative_to(root) else path).as_posix()

    def row(path, info):
        return {"path": display(path), "bytes": info.st_size}

    report = {"status": "list", "final": display(selected) if selected else None,
              "candidates": [row(p, candidates[p]) for p in sorted(candidates)], "files": [], "bytes": 0}
    if intermediates_only:
        report["scope"] = "intermediates_only"
    if selected is None:
        return report

    selected_id = fingerprint(candidates[selected])
    if receipt is not None and selected_id != receipt["final_identity"]:
        raise ValueError(f"The confirmed final has changed: {selected}")
    keep.add(selected.resolve())

    todo = {}
    frozen = receipt["files"] if receipt is not None else None
    for path in sorted(registered):
        info = files[path]
        if info is None or info.st_nlink > 1:
            continue
        resolved = path.resolve()
        if resolved in keep or any(parent in keep for parent in resolved.parents):
            continue
        name = path.relative_to(root).as_posix()
        identity = fingerprint(info)
        if frozen is not None:
            if name not in frozen:
                continue
            if frozen[name] != identity:
                raise ValueError(f"Registered file has changed since final confirmation: {path}")
        todo[path] = identity
        report["files"].append(row(path, info))
        report["bytes"] += info.st_size

    plan = {"final": report["final"], "final_identity": selected_id,
            "files": {p.relative_to(root).as_posix(): ident for p, ident in todo.items()}}
    if intermediates_only:
        plan["scope"] = report["scope"]
        if selected_index is not None:
            plan["series_index"] = selected_index
    report["preview_id"] = preview_digest(plan)
    if not apply:
        report["status"] = ("pending" if todo else "completed") if receipt else "preview"
        return report
    if expect_preview is not None and expect_preview != report["preview_id"]:
        if receipt is None or expect_preview != preview_digest(receipt):
            raise ValueError("The preview has changed; review the updated plan before confirming")

    # Any manifest edits (including new protection) invalidate this run. The next
    # invocation reads fresh manifests and resumes only the originally confirmed set.
    def verify():
        for path, identity in watched.items():
            if fingerprint(regular_path(path)) != identity:
                raise ValueError(f"Project state changed; recheck the cleanup: {path}")
        if fingerprint(regular_path(selected)) != selected_id:
            raise ValueError(f"The confirmed final has changed: {selected}")

    removed = []
    verify()
    if receipt is None:
        save_choice(receipt_path, plan)
        watched[receipt_path] = fingerprint(regular_path(receipt_path))
    for path, identity in todo.items():
        info = regular_path(path)
        if info is None:
            continue
        verify()
        if fingerprint(info) != identity or info.st_nlink > 1:
            raise ValueError(f"File changed during cleanup: {path}")
        path.unlink()
        removed.append(row(path, info))
    verify()
    report.update(status="completed", files=[], bytes=0, removed=removed,
                  removed_bytes=sum(entry["bytes"] for entry in removed))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--final", help="confirmed export path as shown in the candidate list")
    parser.add_argument("--apply", action="store_true", help="delete the listed disposable files")
    parser.add_argument("--expect-preview", help="apply only the reviewed initial preview_id")
    parser.add_argument("--intermediates-only", action="store_true", help="retain every registered export")
    parser.add_argument("--series-index", type=Path, help="absolute index path for peer and asset protection")
    args = parser.parse_args()
    try:
        print(json.dumps(run(args.project, args.final, args.apply, args.expect_preview,
                             args.intermediates_only, args.series_index),
                         ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Cleanup stopped: {exc}\n")


if __name__ == "__main__":
    main()
