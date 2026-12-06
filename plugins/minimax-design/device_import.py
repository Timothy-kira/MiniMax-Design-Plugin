"""Copy originals from a mounted device or media folder to a local project."""

import argparse
from collections import defaultdict
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import sys
import tempfile

from controller import exclusive_file_lock


MEDIA = frozenset("""
    .mp4 .mov .m4v .mkv .avi .mxf .mts .m2ts .mpg .mpeg .webm .osv .360 .insv
    .jpg .jpeg .png .heic .heif .tif .tiff .dng .arw .cr2 .cr3 .nef .raf .rw2
    .wav .bwf .mp3 .aac .m4a .flac .aif .aiff .opus
""".split())
BLOCK_SIZE = 1024 * 1024
PREFIX_SIZE = 64 * 1024
DJI_DATE = re.compile(r"^DJI_(\d{8})\d{6}(?:_|\.)", re.IGNORECASE)


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _check(path, info):
    now = path.lstat()
    if _linked(now) or _identity(now) != _identity(info):
        raise OSError(f"Media changed during import: {path}")


def _media_files(root):
    with os.scandir(root) as entries:
        files = sorted(entries, key=lambda entry: (entry.name.casefold(), entry.name))
    for entry in files:
        if entry.name.startswith("."):
            continue
        if not entry.is_dir(follow_symlinks=False) and Path(entry.name).suffix.lower() not in MEDIA:
            continue
        path = Path(entry.path)
        # Windows DirEntry.stat() does not provide the file ID used by fstat().
        info = path.lstat()
        if _linked(info) or (stat.S_ISDIR(info.st_mode) and
                             getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_SYSTEM):
            continue
        if stat.S_ISDIR(info.st_mode):
            yield from _media_files(path)
        elif stat.S_ISREG(info.st_mode):
            yield path, info


def _open_checked(path, info):
    stream = path.open("rb")
    # On Windows path and descriptor stats can report different ctime semantics.
    if _identity(os.fstat(stream.fileno()))[:4] == _identity(info)[:4]:
        return stream
    stream.close()
    raise OSError(f"Media changed during import: {path}")


def _digest(stream):
    stream.seek(0)
    return hashlib.file_digest(stream, "sha256").digest()


def _local_signature(path, info, signatures, *, full=False):
    _check(path, info)
    prefix, digest = signatures.get(path, (None, None))
    if prefix is None or (full and digest is None):
        with _open_checked(path, info) as existing:
            if prefix is None:
                prefix = hashlib.sha256(existing.read(PREFIX_SIZE)).digest()
            if full:
                digest = prefix if info.st_size <= PREFIX_SIZE else _digest(existing)
        _check(path, info)
        signatures[path] = (prefix, digest)
    return prefix, digest


def _duplicate(source, originals, signatures):
    if not originals:
        return None
    prefix = hashlib.sha256(source.read(PREFIX_SIZE)).digest()
    digest = None
    for path, info in originals:
        try:
            known_prefix, _ = _local_signature(path, info, signatures)
            if known_prefix != prefix:
                continue
            _, known_digest = _local_signature(path, info, signatures, full=True)
        except OSError:
            # A missing or unreadable local copy cannot prove a duplicate.
            continue
        if digest is None:
            digest = prefix if info.st_size <= PREFIX_SIZE else _digest(source)
        if digest == known_digest:
            try:
                _check(path, info)
            except OSError:
                continue
            return path
    return None


def _publish(temp, directory, name):
    # Both operations fail if the name was claimed since the directory was scanned.
    path = Path(name)
    index = 1
    while True:
        target = directory / (name if index == 1 else f"{path.stem} ({index}){path.suffix}")
        if os.path.lexists(target):
            index += 1
            continue
        try:
            if os.name == "nt":
                temp.rename(target)
            else:
                os.link(temp, target)
            return target
        except FileExistsError:
            index += 1


def _copy(stream, path, info, directory):
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".ingest-", suffix=".part", delete=False) as output:
        temporary = Path(output.name)
        try:
            stream.seek(0)
            shutil.copyfileobj(stream, output, length=BLOCK_SIZE)
            output.flush()
            if output.tell() != info.st_size:
                raise OSError(f"Incomplete media transfer: {path}")
            _check(path, info)
            os.fsync(output.fileno())
            output.close()
            os.utime(temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
            return _publish(temporary, directory, path.name)
        finally:
            output.close()
            temporary.unlink(missing_ok=True)


def _recording_date(path, info):
    if stamp := DJI_DATE.match(path.name):
        try:
            return datetime.strptime(stamp[1], "%Y%m%d").date().isoformat(), "recording_filename"
        except ValueError:
            pass
    return datetime.fromtimestamp(info.st_mtime).date().isoformat(), "last_modified"


def _source_directory(source):
    folder = Path(source).expanduser()
    if not folder.is_absolute():
        raise ValueError("Provide an absolute source path")
    folder = folder.resolve(strict=True)
    if not folder.is_dir():
        raise ValueError("Source must be a mounted device or media directory")
    return folder


def _date_selection(dates):
    if dates is None:
        return None
    if not isinstance(dates, (list, tuple)) or not dates:
        raise ValueError("Provide one or more dates as YYYY-MM-DD")
    selected = set()
    for value in dates:
        try:
            valid = isinstance(value, str) and date.fromisoformat(value).isoformat() == value
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(f"Invalid recording date: {value!r}; expected YYYY-MM-DD")
        selected.add(value)
    return selected


def _selected_media(source, selected_dates, allowed_paths=None):
    allowed = {Path(path) for path in allowed_paths} if allowed_paths is not None else None
    files = []
    for path, info in _media_files(source):
        if allowed is not None and path not in allowed:
            continue
        day, basis = _recording_date(path, info)
        if selected_dates is None or day in selected_dates:
            files.append((path, info, day, basis))
    if allowed is not None and len(files) != len(allowed):
        raise ValueError("One or more selected originals are missing or outside the requested recording dates")
    return files


def scan_device_media(source, dates=None):
    """List mounted media and group by recording date without reading file contents."""
    folder = _source_directory(source)
    files = _selected_media(folder, _date_selection(dates))
    days = defaultdict(lambda: {"count": 0, "bytes": 0})
    items = []
    for path, info, day, basis in files:
        days[day]["count"] += 1
        days[day]["bytes"] += info.st_size
        items.append({
            "source": str(path), "relative_path": path.relative_to(folder).as_posix(),
            "recording_date": day, "date_basis": basis, "bytes": info.st_size,
            "mtime_ns": info.st_mtime_ns,
        })
    return {
        "source": str(folder), "files": items, "days": dict(sorted(days.items())),
        "count": len(items), "bytes": sum(day["bytes"] for day in days.values()),
    }


def import_device_media(source, destination, device=None, *, allowed_paths=None, on_item=None, dates=None):
    """Import supported originals; every skipped file has a verified local copy."""
    incoming = _source_directory(source)
    project = Path(destination).expanduser()
    if not project.is_absolute():
        raise ValueError("Provide an absolute destination path")
    selected_dates = _date_selection(dates)
    if device is not None:
        if (not device or device != device.strip(" .") or len(device) > 80
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', device)
                or PureWindowsPath(device).is_reserved()):
            raise ValueError("Provide a device label, not a path")
        device_folder = project / device
        project = device_folder / "原片"
    project = project.resolve()
    # A device root may also be a mounted folder on the same physical drive.
    if project.is_relative_to(incoming) or incoming.is_relative_to(project):
        raise ValueError("Source and destination must be separate directory trees")
    files = _selected_media(incoming, selected_dates, allowed_paths)
    if selected_dates is not None and not files:
        raise ValueError("No supported originals match the requested recording dates")
    result = {
        "source": str(incoming), "destination": str(project),
        "copied": 0, "duplicates": 0, "errors": 0,
        "bytes_copied": 0, "bytes_not_written": 0, "items": [],
    }
    if not files:
        return result

    project.mkdir(parents=True, exist_ok=True)
    if device is not None:
        edits = device_folder / "剪辑"
        if edits.resolve().is_relative_to(incoming):
            raise ValueError("The edits folder must be outside the source device")
        edits.mkdir(exist_ok=True)
        result["edits_directory"] = str(edits.resolve())
    with exclusive_file_lock(project / ".device-import.lock", "An import is already using this destination"):
        by_size = defaultdict(list)
        for path, info in _media_files(project):
            by_size[info.st_size].append((path, info))
        signatures = {}
        for path, info, day, basis in files:
            item = {"source": str(path), "bytes": info.st_size}
            result["items"].append(item)
            try:
                if info.st_size == 0:
                    raise OSError("Empty media file")
                if device is not None or selected_dates is not None:
                    item.update(recording_date=day, date_basis=basis)
                with _open_checked(path, info) as stream:
                    candidates = by_size[info.st_size]
                    duplicate = _duplicate(stream, candidates, signatures)
                    _check(path, info)
                    if duplicate is not None:
                        item.update(status="duplicate", destination=str(duplicate))
                        result["duplicates"] += 1
                        result["bytes_not_written"] += info.st_size
                        continue
                    target_dir = project
                    if device is not None:
                        target_dir = project / day
                        target_dir.mkdir(exist_ok=True)
                        if _linked(target_dir.lstat()):
                            raise OSError(f"Date directory is linked: {target_dir}")
                    copied = _copy(stream, path, info, target_dir)
                candidates.append((copied, copied.stat()))
                item.update(status="copied", destination=str(copied))
                result["copied"] += 1
                result["bytes_copied"] += info.st_size
            except OSError as error:
                item.update(status="error", error=str(error))
                result["errors"] += 1
            finally:
                if on_item is not None:
                    on_item(item, result)
    return result


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    # Existing scripted callers used the two paths without an import subcommand.
    if args and args[0] not in {"scan", "import", "--help", "-h"}:
        args.insert(0, "import")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    scan = commands.add_parser("scan", help="List supported originals without copying")
    transfer = commands.add_parser("import", help="Copy supported originals with content deduplication")
    for command in (scan, transfer):
        command.add_argument("source")
        command.add_argument("--date", dest="dates", action="append", metavar="YYYY-MM-DD",
                             help="Include this recording date; repeat to include more dates")
    transfer.add_argument("destination")
    transfer.add_argument("--device", help="Group the originals by device and date under the destination")
    opts = parser.parse_args(args)
    try:
        if opts.operation == "scan":
            report = scan_device_media(opts.source, opts.dates)
        else:
            report = import_device_media(opts.source, opts.destination, opts.device, dates=opts.dates)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(report.get("errors")))


if __name__ == "__main__":
    raise SystemExit(main())
