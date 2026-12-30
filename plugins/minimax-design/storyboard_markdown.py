"""Synchronize exact text edits across existing Markdown storyboard cuts."""

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile

import controller


HEADING = re.compile(
    r"(?m)^[ \t]*\|[ \t]*时间[ \t]*\|[ \t]*动作与切镜[ \t]*\|[ \t]*\r?\n"
    r"[ \t]*\|[ \t]*:?-+:?[ \t]*\|[ \t]*:?-+:?[ \t]*\|[ \t]*\r?\n"
)
ROW = re.compile(
    r"[ \t]*\|[ \t]*(?:\*\*)?(\d+(?:\.\d{1,3})?)[ \t]*[–—-][ \t]*"
    r"(\d+(?:\.\d{1,3})?)[ \t]*秒(?:\*\*)?[ \t]*\|[ \t]*(.*?)[ \t]*\|[ \t]*(?:\r?\n|$)"
)
ASSET = re.compile(r"@(图片|视频|音频)\d+")
ROLE = re.compile(r"(?m)^[ \t]*-[ \t]+(@(?:图片|视频|音频)\d+)[ \t\u3000]+([^\r\n]+)")
UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")


@dataclass(frozen=True)
class Shot:
    start_ms: int
    end_ms: int
    body: str
    span: tuple[int, int]


@dataclass(frozen=True)
class Table:
    shots: list[Shot]
    roles: dict[str, str]

    @property
    def end_ms(self):
        return self.shots[-1].end_ms


@dataclass(frozen=True)
class Document:
    path: Path
    original: bytes
    text: str
    tables: list[Table]


def _ms(value):
    whole, _, fraction = value.partition(".")
    return int(whole) * 1000 + int(fraction.ljust(3, "0"))


def _read(path):
    if not isinstance(path, str) or not Path(path).is_absolute() or Path(path).suffix.lower() != ".md":
        raise ValueError("Provide an absolute Markdown (.md) path")
    file = Path(path).resolve(strict=True)
    data = file.read_bytes()
    text = data.decode("utf-8")
    tables = []
    previous_end = 0
    for heading in HEADING.finditer(text):
        roles = {}
        for name, role in ROLE.findall(text[previous_end:heading.start()]):
            if name in roles:
                raise ValueError(f"{file}: duplicate asset role {name} before table {len(tables)}")
            roles[name] = role.strip()
        shots = []
        cursor = heading.end()
        while match := ROW.match(text, cursor):
            start, end = (_ms(value) for value in match.group(1, 2))
            if end <= start or start != (shots[-1].end_ms if shots else 0):
                raise ValueError(f"{file}: table {len(tables)} has a gap or overlapping rows at {start} ms")
            body = match[3]
            if not body or UNESCAPED_PIPE.search(body):
                raise ValueError(f"{file}: table {len(tables)} needs two columns at {start} ms; escape pipes inside the shot")
            shots.append(Shot(start, end, body, match.span(3)))
            cursor = match.end()
        if not shots or text[cursor:].lstrip(" \t").startswith("|"):
            raise ValueError(f"{file}: table {len(tables)} has a missing or invalid timed row")
        tables.append(Table(shots, roles))
        previous_end = cursor
    if not tables:
        raise ValueError(f"{file}: no '| 时间 | 动作与切镜 |' storyboard table found")
    return Document(file, data, text, tables)


def _window(table, start, duration):
    from editorial_tools import split_storyboard

    end = start + duration
    if start < 0 or end > table.end_ms:
        raise ValueError(f"Segment window {start}–{end} ms exceeds its mother table")
    shots = [{"id": str(s.start_ms), "start_ms": s.start_ms, "end_ms": s.end_ms} for s in table.shots]
    cuts = [point for point in (start, end) if 0 < point < table.end_ms]
    result = split_storyboard({"duration_ms": table.end_ms, "shots": shots}, cuts)
    if result["continuity_review"]:
        raise ValueError("Segment boundary crosses a mother shot. Align it to a row before synchronizing")
    return result["segments"][int(start > 0)]["shots"]


def _asset_map(source, target, text):
    def replace(match):
        tag = match[0]
        role = source.get(tag)
        candidates = [
            name for name, value in target.items()
            if role is not None and value == role and name.startswith("@" + match[1])
        ]
        if len(candidates) != 1:
            raise ValueError(f"{tag} has no unique matching asset role in the segment; reconcile the role lines first")
        return candidates[0]

    return ASSET.sub(replace, text)


def _replace_once(text, before, after):
    start = text.find(before)
    if start < 0 or text.find(before, start + 1) >= 0:
        raise ValueError("The 'before' text must identify exactly one occurrence in the timed row")
    return text[:start] + after + text[start + len(before):]


def _atomic_group(documents, replacements):
    """Stage new data and originals on their volumes, then restore the set on failure."""
    lock_root = controller.ROOT / "editorial" / "storyboard-locks"
    lock_root.mkdir(parents=True, exist_ok=True)
    staged = {}
    committed = []
    retained = set()
    with ExitStack() as stack:
        for path in sorted(documents):
            lock_key = hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
            stack.enter_context(controller.exclusive_file_lock(lock_root / f"{lock_key}.lock", "Another storyboard edit is running"))
        try:
            for path, data in replacements.items():
                directory = Path(tempfile.mkdtemp(prefix=".storyboard-sync-", dir=path.parent))
                before, after = directory / "original.md", directory / "edited.md"
                staged[path] = (before, after)
                before.write_bytes(documents[path].original)
                after.write_bytes(data)
                for file in (before, after):
                    shutil.copymode(path, file)
            if any(path.read_bytes() != document.original for path, document in documents.items()):
                raise ValueError("A storyboard changed during preview or staging. Preview again")
            for path, (_, after) in staged.items():
                if path.read_bytes() != documents[path].original:
                    raise ValueError(f"{path} changed during synchronization. Preview again")
                os.replace(after, path)
                committed.append(path)
        except BaseException:
            for path in reversed(committed):
                before, _ = staged[path]
                try:
                    if path.read_bytes() != replacements[path]:
                        raise OSError("The edited file was changed externally")
                    os.replace(before, path)
                except OSError:
                    retained.add(before)
            if retained:
                paths = ", ".join(str(path) for path in sorted(retained))
                raise RuntimeError(f"Could not restore every storyboard. Original backups retained: {paths}")
            raise
        finally:
            for before, after in staged.values():
                if before not in retained:
                    before.unlink(missing_ok=True)
                    after.unlink(missing_ok=True)
                    before.parent.rmdir()


def synchronize(mother, segments, edits=None, preview_sha256=None):
    """Check existing cuts, preview exact row edits, or apply a matching preview."""
    from editorial_tools import _identity, _sha

    base = _read(mother)
    if not isinstance(segments, list) or not segments:
        raise ValueError("Supply the active segment paths and their mother table offsets")
    if edits is not None and not isinstance(edits, list):
        raise ValueError("Provide edits as an array")
    if preview_sha256 is not None and not edits:
        raise ValueError("Provide the exact edits from the preview to apply")
    documents = {base.path: base}
    bindings = {}
    local_rows = []
    checks = []
    for part in segments:
        if not isinstance(part, dict) or set(part) != {"path", "section", "start_ms"}:
            raise ValueError("Each segment needs path, section and start_ms")
        section, offset = part["section"], part["start_ms"]
        if type(section) is not int or not 0 <= section < len(base.tables) or type(offset) is not int:
            raise ValueError("Segment section is a zero-based mother table index, and start_ms is an integer")
        doc = _read(part["path"])
        if doc.path in documents or len(doc.tables) != 1:
            raise ValueError(f"{doc.path}: use a distinct segment file with exactly one timing table")
        documents[doc.path] = doc
        source, target = base.tables[section], doc.tables[0]
        try:
            window = _window(source, offset, target.end_ms)
        except ValueError as error:
            raise ValueError(f"{doc.path}: {error}") from error
        actual = [(row.start_ms, row.end_ms) for row in target.shots]
        if actual != [(row["start_ms"], row["end_ms"]) for row in window]:
            raise ValueError(f"{doc.path}: row times differ from mother table {section}; reconcile timing before editing")
        checks.append({"path": str(doc.path), "section": section, "start_ms": offset, "end_ms": offset + target.end_ms})
        originals = {s.start_ms: s for s in source.shots}
        for shot in target.shots:
            start = shot.start_ms + offset
            bindings.setdefault((section, start), []).append((doc, target, shot))
            try:
                mapped = _asset_map(source.roles, target.roles, originals[start].body)
            except ValueError as error:
                local_rows.append({"path": str(doc.path), "start_ms": shot.start_ms, "reason": str(error)})
            else:
                if mapped != shot.body:
                    local_rows.append({"path": str(doc.path), "start_ms": shot.start_ms, "reason": "Segment-specific wording differs"})

    changes = {}
    for edit in edits or []:
        if not isinstance(edit, dict) or set(edit) != {"section", "start_ms", "before", "after"}:
            raise ValueError("Each edit needs section, start_ms, before and after")
        section, start, before, after = (edit[key] for key in ("section", "start_ms", "before", "after"))
        if (type(section) is not int or type(start) is not int or not isinstance(before, str)
                or not isinstance(after, str) or not before or before == after or re.search(r"[\r\n]", before + after)
                or UNESCAPED_PIPE.search(after)):
            raise ValueError("Use integer section and start_ms with a nonempty original span and a different single-row replacement")
        key = (section, start)
        if key not in bindings:
            raise ValueError(f"No aligned segment covers mother table {section} at {start} ms")
        source = base.tables[section]
        original = next(s for s in source.shots if s.start_ms == start)
        for doc, table, shot in [(base, source, original), *bindings[key]]:
            path_changes = changes.setdefault(doc.path, {})
            prior = path_changes.get(shot.span, shot.body)
            try:
                result = _replace_once(
                    prior,
                    _asset_map(source.roles, table.roles, before),
                    _asset_map(source.roles, table.roles, after),
                )
            except ValueError as error:
                raise ValueError(f"{doc.path}, row {shot.start_ms} ms: {error}") from error
            if not result.strip():
                raise ValueError("A synchronized shot must retain its action text")
            path_changes[shot.span] = result

    updates = {}
    report = []
    for path, spans in changes.items():
        document = documents[path]
        updated = document.text
        for (lo, hi), after in sorted(spans.items(), reverse=True):
            prior = document.text[lo:hi]
            if prior != after:
                report.append({"path": str(path), "before": prior, "after": after})
                updated = updated[:lo] + after + updated[hi:]
        if updated != document.text:
            updates[path] = updated.encode("utf-8")
    token = _identity({
        "sources": {str(path): _sha(doc.original) for path, doc in documents.items()},
        "outputs": {str(path): _sha(data) for path, data in updates.items()},
        "segments": checks,
        "edits": edits or [],
    })
    if preview_sha256 is not None:
        if preview_sha256 != token:
            raise ValueError("Storyboard files or edit instructions changed. Preview again")
        _atomic_group(documents, updates)
    return {
        "mode": "applied" if preview_sha256 is not None else "preview" if edits else "verified",
        "preview_sha256": token,
        "segments": checks,
        "different_rows": local_rows,
        "changes": report,
    }
