"""Restore the reviewed v2.4 source passages in a shared, offline Markdown library."""
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener
from zipfile import ZipFile


def fetch_archive(url):
    # Some Windows hosts have a stale system proxy. Retry a transport failure directly.
    try:
        with build_opener().open(url, timeout=15) as response:
            return response.read()
    except HTTPError:
        raise
    except (URLError, TimeoutError, ConnectionError):
        with build_opener(ProxyHandler({})).open(url, timeout=20) as response:
            return response.read()


def read_existing(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def put_file(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        temporary = Path(staged.name)
    try:
        temporary.write_bytes(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def original_passages(archive, name, record):
    lines = archive.read("higgsfield-fight-scene/" + name).splitlines(keepends=True)
    content = b"".join(line for first, last in record["lines"] for line in lines[first - 1:last])
    if sha256(content).hexdigest() != record["sha256"]:
        raise ValueError(f"Passage checksum mismatch: {name}")
    return content


def directory_index(edition):
    groups = {
        "入口与编排": [],
        "书籍和视频资料综述": [],
        "截拳道视频笔记": [],
        "咏春视频笔记": [],
    }
    for name, record in edition["documents"].items():
        if name.startswith("references/sources/video-wc/"):
            group = "咏春视频笔记"
        elif name.startswith("references/sources/video/"):
            group = "截拳道视频笔记"
        elif name.startswith("references/sources/"):
            group = "书籍和视频资料综述"
        else:
            group = "入口与编排"
        groups[group].append(f"- [{record['topic']}]({name})")
    title = f"# Higgsfield Fight Scene v{edition['version']} 原文目录"
    lines = [title, "", "中文目录用于导航。链接内为作者原文选段，文件名沿用原附件。"]
    for title, entries in groups.items():
        if entries:
            lines.extend(["", f"## {title}", "", *entries])
    return ("\n".join(lines) + "\n").encode("utf-8")


def open_library(edition, storage):
    # The same selection resolves to the same library across hosts and Git line endings.
    identity = json.dumps(edition, sort_keys=True, ensure_ascii=True).encode()
    root = storage / ("v" + edition["version"] + "-" + sha256(identity).hexdigest()[:12])
    missing = {}
    for name, record in edition["documents"].items():
        if Path(name).is_absolute() or ".." in Path(name).parts or "\\" in name or ":" in name:
            raise ValueError(f"Invalid reference path: {name}")
        current = read_existing(root / name)
        if current is None or sha256(current).hexdigest() != record["sha256"]:
            missing[name] = record

    if missing:
        payload = fetch_archive(edition["url"])
        if sha256(payload).hexdigest() != edition["archive_sha256"]:
            raise ValueError("Original Higgsfield archive differs from the reviewed edition")
        with ZipFile(BytesIO(payload)) as archive:
            verified = {name: original_passages(archive, name, record) for name, record in missing.items()}
        for name, content in verified.items():
            put_file(root / name, content)

    index = directory_index(edition)
    if read_existing(root / "目录.md") != index:
        put_file(root / "目录.md", index)
    return root


if __name__ == "__main__":
    edition = json.loads(Path(__file__).with_name("v2.4.json").read_bytes())
    app_data = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.environ.get("XDG_DATA_HOME")
    data_root = Path(app_data) if app_data else Path.home() / ".local/share"
    print(open_library(edition, data_root / "MiniMaxDesign/skill-library/higgsfield-fight-scene"))
