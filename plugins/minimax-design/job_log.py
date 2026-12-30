"""Bound worker text logs and follow the retained files across rotation."""
import codecs
from contextlib import AbstractContextManager, ExitStack
import os

from model_cards import _open_reader


RUN_LOG_BYTES = 8 * 1024 * 1024


class RunLog:
    def __init__(self, path, limit=RUN_LOG_BYTES):
        if limit < 4:
            raise ValueError("Log size must fit a UTF-8 character")
        self.path = path
        self.limit = limit

    def __enter__(self):
        self.stream = self.path.open("ab")
        self.size = self.stream.tell()
        self.rotate_at = self.limit
        return self

    def __exit__(self, *exc):
        self.stream.close()

    def write(self, line):
        payload = line.replace("\n", os.linesep).encode("utf-8")
        start = 0
        while start < len(payload):
            end = min(start + self.limit, len(payload))
            # Keep each rotated file independently readable when one line exceeds the limit.
            while end < len(payload) and payload[end] & 0xC0 == 0x80:
                end -= 1
            self._append(payload[start:end])
            start = end

    def _append(self, payload):
        if self.size and self.size + len(payload) > self.rotate_at:
            self.stream.close()
            try:
                self.path.replace(self.path.with_suffix(".log.1"))
            except PermissionError:
                # An external Windows viewer can deny renames. Continue logging and retry later.
                self.rotate_at = self.size + max(1024 * 1024, len(payload))
            else:
                self.rotate_at = self.limit
            finally:
                self.stream = self.path.open("ab")
                self.size = self.stream.tell()
        self.stream.write(payload)
        self.stream.flush()
        self.size += len(payload)


class LogCursor(AbstractContextManager):
    def __init__(self, path):
        self.path = path
        self.offsets = {}
        self.pins = {}
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def __exit__(self, *exc):
        for fd in self.pins.values():
            os.close(fd)
        self.pins.clear()

    def read(self, limit=1024 * 1024):
        with ExitStack() as files:
            snapshots = {}
            for path in (self.path, self.path.with_suffix(".log.1")):
                try:
                    stream = files.enter_context(open(path, "rb", opener=_open_reader))
                except FileNotFoundError:
                    continue
                stat = os.fstat(stream.fileno())
                key = (stat.st_dev, stat.st_ino)
                if os.name == "nt":
                    # NTFS creation time distinguishes replacements without pinning a delete-pending name.
                    key += (getattr(stat, "st_birthtime_ns", stat.st_ctime_ns),)
                elif key not in self.pins:
                    # POSIX may immediately reuse an unlinked inode. Keep its identity until our next poll.
                    self.pins[key] = os.dup(stream.fileno())
                snapshots[key] = stream
            data = bytearray()
            for key, stream in reversed(snapshots.items()):
                stream.seek(self.offsets.get(key, 0))
                data.extend(stream.read(limit - len(data)))
                self.offsets[key] = stream.tell()
        for stale in self.offsets.keys() - snapshots.keys():
            del self.offsets[stale]
            if stale in self.pins:
                os.close(self.pins.pop(stale))
        return self.decoder.decode(data)
