"""Copy originals from a mounted device or media folder to a local project."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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

import controller


MEDIA = frozenset("""
    .mp4 .mov .m4v .mkv .avi .mxf .mts .m2ts .mpg .mpeg .webm .osv .360 .insv
    .jpg .jpeg .png .heic .heif .tif .tiff .dng .arw .cr2 .cr3 .nef .raf .rw2
    .wav .bwf .mp3 .aac .m4a .flac .aif .aiff .opus
""".split())
BLOCK_SIZE = 1024 * 1024
PREFIX_SIZE = 64 * 1024
PIPELINE_BATCH_SIZE = 4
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


def _media_files(root, cancelled=None):
    with os.scandir(root) as entries:
        files = sorted(entries, key=lambda entry: (entry.name.casefold(), entry.name))
    for entry in files:
        _check_cancel(cancelled)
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
            yield from _media_files(path, cancelled)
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


def _duplicate(source, originals, signatures, digest_source=None):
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
            if info.st_size <= PREFIX_SIZE:
                digest = prefix
            else:
                digest = digest_source() if digest_source is not None else _digest(source)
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


class ImportCancelled(Exception):
    """A local import stopped at a safe checkpoint."""


def _check_cancel(cancelled):
    if cancelled is not None and cancelled():
        raise ImportCancelled


@dataclass
class StagedCopy:
    temporary: Path
    stage_stat: os.stat_result
    source: Path
    source_stat: os.stat_result
    digest: bytes | None


def _stage_copy(stream, path, info, directory, temporary_prefix, cancelled, *, hash_copy=False, sync_now=False):
    with tempfile.NamedTemporaryFile(dir=directory, prefix=temporary_prefix, suffix=".part", delete=False) as output:
        temporary = Path(output.name)
        try:
            stream.seek(0)
            hasher = hashlib.sha256() if hash_copy else None
            if hasher is None and cancelled is None:
                shutil.copyfileobj(stream, output, length=BLOCK_SIZE)
            else:
                while block := stream.read(BLOCK_SIZE):
                    _check_cancel(cancelled)
                    output.write(block)
                    if hasher is not None:
                        hasher.update(block)
            output.flush()
            if output.tell() != info.st_size:
                raise OSError(f"Incomplete media transfer: {path}")
            _check(path, info)
            if sync_now:
                os.fsync(output.fileno())
            written = os.fstat(output.fileno())
            output.close()
            staged = temporary.lstat()
            if _linked(staged) or _identity(written)[:3] != _identity(staged)[:3]:
                raise OSError(f"Staged media changed during import: {path}")
            return StagedCopy(temporary, staged, path, info, hasher.digest() if hasher is not None else None)
        except BaseException:
            output.close()
            temporary.unlink(missing_ok=True)
            raise


def _sync_copy(staged):
    _check(staged.temporary, staged.stage_stat)
    with staged.temporary.open("r+b") as output:
        info = os.fstat(output.fileno())
        if _identity(info)[:4] != _identity(staged.stage_stat)[:4]:
            raise OSError(f"Staged media changed during import: {staged.source}")
        os.fsync(output.fileno())
    _check(staged.temporary, staged.stage_stat)


def _publish_copy(staged):
    _check(staged.source, staged.source_stat)
    _check(staged.temporary, staged.stage_stat)
    _check_directory(staged.temporary.parent)
    info = staged.source_stat
    times = (info.st_atime_ns, info.st_mtime_ns)
    if os.utime in os.supports_follow_symlinks:
        os.utime(staged.temporary, ns=times, follow_symlinks=False)
    else:
        os.utime(staged.temporary, ns=times)
    before = staged.temporary.lstat()
    if _linked(before) or _identity(before)[:3] != _identity(staged.stage_stat)[:3]:
        raise OSError(f"Staged media changed during import: {staged.source}")
    _check(staged.source, staged.source_stat)
    target = _publish(staged.temporary, staged.temporary.parent, staged.source.name)
    if staged.digest is not None:
        try:
            from media_tools import prime_import_digest

            published = target.lstat()
            if _identity(before)[:4] == _identity(published)[:4]:
                prime_import_digest(target, staged.digest.hex(), expected_stat=published)
        except (ImportError, OSError):
            pass  # The original is already durable. A cache write is optional.
    return target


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


def _selected_media(source, selected_dates, allowed_paths=None, cancelled=None):
    allowed = {Path(path) for path in allowed_paths} if allowed_paths is not None else None
    files = []
    for path, info in _media_files(source, cancelled):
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


def import_paths(source, destination, device):
    incoming = _source_directory(source)
    project = Path(destination).expanduser()
    if not project.is_absolute():
        raise ValueError("Provide an absolute destination path")
    edits = None
    if device is not None:
        if (not isinstance(device, str) or not device or device != device.strip(" .") or len(device) > 80
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', device)
                or PureWindowsPath(device).is_reserved()):
            raise ValueError("Provide a device label, not a path")
        device_folder = project / device
        project = device_folder / "原片"
        edits = (device_folder / "剪辑").resolve()
        if edits.is_relative_to(incoming):
            raise ValueError("The edits folder must be outside the source device")
    project = project.resolve()
    if project.is_relative_to(incoming) or incoming.is_relative_to(project):
        raise ValueError("Source and destination must be separate directory trees")
    return incoming, project, edits


def _validate_allowed_paths(allowed_paths):
    if allowed_paths is not None and (
        not isinstance(allowed_paths, (list, tuple))
        or any(not isinstance(path, (str, os.PathLike)) or not Path(path).is_absolute() for path in allowed_paths)
    ):
        raise ValueError("Provide an array of absolute allowed_paths")


def selected_originals(incoming, dates, allowed_paths, cancelled=None):
    selected_dates = _date_selection(dates)
    _validate_allowed_paths(allowed_paths)
    files = _selected_media(incoming, selected_dates, allowed_paths, cancelled)
    if selected_dates is not None and not files:
        raise ValueError("No supported originals match the requested recording dates")
    return [(path, _identity(info), day, basis) for path, info, day, basis in files]


def import_root():
    override = os.environ.get("MINIMAX_DESIGN_IMPORT_HOME")
    return Path(override).expanduser().resolve() if override else controller.ROOT / "device-import"


def import_lock():
    root = import_root()
    root.mkdir(parents=True, exist_ok=True)
    return controller.exclusive_file_lock(root / "device-import.lock", "Another device import is running")


def _check_directory(path):
    if _linked(path.lstat()) or path.resolve() != path:
        raise OSError(f"Destination directory is linked or changed: {path}")


def _prepare_item(original, project, grouped, dated, by_size, signatures, temporary_prefix, cancelled, pipeline):
    path, expected, day, basis = original
    size = expected[2]
    item = {"source": str(path), "bytes": size}
    staged = None
    try:
        if size == 0:
            raise OSError("Empty media file")
        if grouped or dated:
            item.update(recording_date=day, date_basis=basis)
        info = path.lstat()
        if _linked(info) or _identity(info) != expected:
            raise OSError(f"Media changed during import: {path}")

        def stage(hash_copy=False):
            directory = project / day if grouped else project
            _check_directory(project)
            directory.mkdir(exist_ok=True)
            if grouped:
                _check_directory(directory)
            return _stage_copy(stream, path, info, directory, temporary_prefix, cancelled,
                               hash_copy=hash_copy, sync_now=not pipeline)

        def digest_source():
            nonlocal staged
            try:
                staged = stage(hash_copy=True)
            except OSError:
                # A full destination can still prove that a source is already present.
                return _digest(stream)
            return staged.digest

        with _open_checked(path, info) as stream:
            duplicate = _duplicate(stream, by_size[size], signatures, digest_source if pipeline else None)
            _check(path, info)
            if duplicate is not None:
                duplicate_stat = next(candidate_stat for candidate, candidate_stat in by_size[size] if candidate == duplicate)
                item.update(status="duplicate", destination=str(duplicate),
                            _source_stat=info, _destination_identity=_identity(duplicate_stat),
                            _original=original)
                return item, None
            if staged is None:
                staged = stage()
            prepared, staged = staged, None
            return item, prepared
    except OSError as error:
        item.update(status="error", error=str(error))
        return item, None
    finally:
        if staged is not None:
            staged.temporary.unlink(missing_ok=True)


def _commit_batch(batch, cancelled, *, sync_staged=True):
    try:
        # File data must reach storage before any name in the batch becomes visible.
        for item, staged in batch:
            if staged is not None and sync_staged:
                try:
                    _check_cancel(cancelled)
                    _sync_copy(staged)
                except OSError as error:
                    item.update(status="error", error=str(error))
        _check_cancel(cancelled)
        # A cancellation received during publication takes effect at the next batch.
        for item, staged in batch:
            try:
                if item.get("status") == "duplicate":
                    _check(Path(item["source"]), item.pop("_source_stat"))
                    local = Path(item["destination"])
                    try:
                        current = local.lstat()
                        unchanged = not _linked(current) and _identity(current) == item["_destination_identity"]
                    except OSError:
                        unchanged = False
                    if not unchanged:
                        item.update(status="retry")
                    else:
                        item.pop("_original", None)
                elif staged is not None and "status" not in item:
                    target = _publish_copy(staged)
                    item.update(status="copied", destination=str(target))
                    try:
                        item["_destination_identity"] = _identity(target.lstat())
                    except OSError:
                        pass
            except OSError as error:
                item.pop("destination", None)
                item.pop("_destination_identity", None)
                item.pop("_original", None)
                item.update(status="error", error=str(error))
        return [item for item, _ in batch]
    finally:
        for _, staged in batch:
            if staged is not None:
                staged.temporary.unlink(missing_ok=True)


def _pipeline(files, prepare, record, cancelled):
    batch = []
    sizes = set()
    pending = None
    pending_sizes = set()

    def drain():
        nonlocal pending
        if pending is not None:
            completed, pending = pending, None
            record(completed.result())
            pending_sizes.clear()

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="device-import-writer") as writer:
        try:
            for original in files:
                _check_cancel(cancelled)
                size = original[1][2]
                if size in sizes or len(batch) == PIPELINE_BATCH_SIZE:
                    drain()
                    pending = writer.submit(_commit_batch, batch, cancelled)
                    pending_sizes.update(sizes)
                    batch, sizes = [], set()
                if size in pending_sizes:
                    # Duplicates must see a prior same-sized original's actual publication.
                    drain()
                batch.append(prepare(original))
                sizes.add(size)
            drain()
            record(_commit_batch(batch, cancelled))
        finally:
            for _, staged in batch:
                if staged is not None:
                    staged.temporary.unlink(missing_ok=True)
            if pending is not None:
                try:
                    drain()
                except ImportCancelled:
                    pass


def transfer_originals(incoming, project, edits, files, *, dated, pipeline, on_item=None, on_batch=None,
                       cancelled=None, temporary_prefix=".ingest-"):
    result = {
        "source": str(incoming), "destination": str(project),
        "copied": 0, "duplicates": 0, "errors": 0,
        "bytes_copied": 0, "bytes_not_written": 0, "items": [],
    }
    if not files:
        return result
    project.mkdir(parents=True, exist_ok=True)
    _check_directory(project)
    if edits is not None:
        edits.mkdir(parents=True, exist_ok=True)
        _check_directory(edits)
        result["edits_directory"] = str(edits)
    with controller.exclusive_file_lock(project / ".device-import.lock", "An import is already using this destination"):
        by_size = defaultdict(list)
        for path, info in _media_files(project, cancelled):
            by_size[info.st_size].append((path, info))
        signatures = {}

        def prepare(original, *, use_pipeline=pipeline):
            return _prepare_item(original, project, edits is not None, dated, by_size, signatures,
                                 temporary_prefix, cancelled, use_pipeline)

        def record(items):
            destination_identities = []
            for index, item in enumerate(items):
                if item["status"] == "retry":
                    original = item["_original"]
                    retry = prepare(original, use_pipeline=False)
                    item = _commit_batch([retry], cancelled, sync_staged=False)[0]
                    if item["status"] == "retry":
                        item.pop("_original")
                        item.pop("destination")
                        item.update(status="error", error="Local duplicate changed during strict import retry")
                    items[index] = item
                destination_identities.append(item.pop("_destination_identity", None))
                status = item["status"]
                if status == "copied":
                    target = Path(item["destination"])
                    try:
                        by_size[item["bytes"]].append((target, target.lstat()))
                    except OSError:
                        pass
                    result["copied"] += 1
                    result["bytes_copied"] += item["bytes"]
                elif status == "duplicate":
                    result["duplicates"] += 1
                    result["bytes_not_written"] += item["bytes"]
                else:
                    result["errors"] += 1
                result["items"].append(item)
                if on_item is not None:
                    on_item(item, result)
            if items and on_batch is not None:
                on_batch(items, destination_identities)

        if pipeline:
            _pipeline(files, prepare, record, cancelled)
        else:
            for original in files:
                _check_cancel(cancelled)
                record(_commit_batch([prepare(original)], cancelled, sync_staged=False))
    return result


def import_device_media(source, destination, device=None, *, allowed_paths=None, on_item=None, dates=None, pipeline=False):
    """Import supported originals; every skipped file has a verified local copy."""
    incoming, project, edits = import_paths(source, destination, device)
    with import_lock():
        files = selected_originals(incoming, dates, allowed_paths)
        return transfer_originals(incoming, project, edits, files, dated=dates is not None,
                                  pipeline=pipeline, on_item=on_item)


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
    transfer.add_argument("--pipeline", action="store_true", help="Overlap staging with destination batch sync")
    transfer.add_argument("--allow-path", dest="allowed_paths", action="append",
                          help="Import only this exact path from the scan; repeat for more originals")
    opts = parser.parse_args(args)
    try:
        if opts.operation == "scan":
            report = scan_device_media(opts.source, opts.dates)
        else:
            report = import_device_media(opts.source, opts.destination, opts.device, dates=opts.dates,
                                         allowed_paths=opts.allowed_paths, pipeline=opts.pipeline)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(report.get("errors")))


if __name__ == "__main__":
    raise SystemExit(main())
