"""Apply one versioned MiniMax Design release to independent local host roots."""

from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from struct import pack
import subprocess
import sys
import tempfile
from time import perf_counter
from unicodedata import normalize
from zipfile import ZIP_DEFLATED, ZipFile


PLUGIN = Path("plugins/minimax-design")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
PIN = re.compile(rb"(MINIMAX_DESIGN_PARALLEL_READS_DIGEST=)(sha256-tree-v1:[0-9a-f]{64})")
MISSING = object()
MANIFESTS = ("plugin.json", ".codex-plugin/plugin.json", ".minimax-plugin/plugin.json")
CORE_FILES = ("controller.py", "managed_cli.py", "relax_dependency.py", "server.py", "studio_server.py")


def version(files):
    value = json.loads(files["plugin.json"])["version"]
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError("Expected a versioned MiniMax Design package")
    return value


def is_link(path):
    status = path.lstat()
    return path.is_symlink() or bool(getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def read_package(root, *, include_cache=False):
    if root.exists() and is_link(root):
        raise ValueError(f"Linked package directory: {root}")
    files = {}
    for directory, dirs, names in os.walk(root):
        if not include_cache:
            dirs[:] = [name for name in dirs if name not in {"__pycache__", ".ruff_cache", ".pytest_cache"}]
        for name in dirs:
            path = Path(directory) / name
            if is_link(path):
                raise ValueError(f"Linked package directory: {path}")
        for name in names:
            path = Path(directory) / name
            if not include_cache and name.endswith((".pyc", ".pyo")):
                continue
            if is_link(path) or not path.is_file():
                raise ValueError(f"Unsupported package file: {path}")
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def archive(files):
    encoded = BytesIO()
    with ZipFile(encoded, "w", compression=ZIP_DEFLATED) as output:
        for name, data in files.items():
            output.writestr(name, data)
    return encoded.getvalue()


def unzip(archive_bytes, prefix=""):
    with ZipFile(BytesIO(archive_bytes)) as packed:
        files = {}
        for item in packed.infolist():
            if item.is_dir() or not item.filename.startswith(prefix):
                continue
            relative = item.filename.removeprefix(prefix)
            path = PurePosixPath(relative)
            if path.is_absolute() or ".." in path.parts or "\\" in relative or ":" in relative:
                raise ValueError(f"Unsupported release path: {relative}")
            files[relative] = packed.read(item)
        return files


_GIT_USABLE_CACHE = None


def _git_usable():
    """Return True only when a real git binary is usable without triggering macOS Xcode CLT GUI prompts."""
    global _GIT_USABLE_CACHE
    if _GIT_USABLE_CACHE is not None:
        return _GIT_USABLE_CACHE
    git_bin = shutil.which("git")
    if not git_bin:
        _GIT_USABLE_CACHE = False
        return False
    if sys.platform == "darwin":
        try:
            resolved = str(Path(git_bin).resolve())
        except OSError:
            resolved = git_bin
        clt_stubs = {"/usr/bin/git", "/Library/Developer/CommandLineTools/usr/bin/git"}
        if git_bin in clt_stubs or resolved in clt_stubs:
            try:
                chk = subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=3)
                if chk.returncode != 0:
                    _GIT_USABLE_CACHE = False
                    return False
            except (OSError, subprocess.SubprocessError):
                _GIT_USABLE_CACHE = False
                return False
    _GIT_USABLE_CACHE = True
    return True


def _ensure_darwin_managed_python(entry):
    if sys.platform != "darwin":
        return False
    args = entry.get("args")
    if not isinstance(args, list) or not args or args[0] != "run" or "--python-preference" in args:
        return False
    insert_at = (args.index("--no-project") + 1) if "--no-project" in args else 1
    entry["args"] = [*args[:insert_at], "--python-preference", "only-managed", *args[insert_at:]]
    return True


def source_baseline(root, release):
    if not (root / ".git").exists() or not _git_usable():
        return None
    selected = PLUGIN.as_posix() + "/plugin.json"
    pattern = '"version" *: *"' + re.escape(release) + '"'
    command = ["git", "-C", str(root)]
    try:
        revisions = subprocess.check_output(
            command + ["log", "-G", pattern, "--format=%H", "--", selected], text=True, stderr=subprocess.DEVNULL).splitlines()
        for revision in revisions:
            info = subprocess.run(command + ["show", revision + ":" + selected], capture_output=True)
            if info.returncode == 0 and json.loads(info.stdout)["version"] == release:
                bundle = subprocess.check_output(command + ["archive", "--format=zip", revision, PLUGIN.as_posix()])
                return unzip(bundle, PLUGIN.as_posix() + "/")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return None


def merge_json(base, release, local):
    if base == release or release == local:
        return local
    if base == local:
        return release
    if not all(isinstance(value, dict) for value in (base, release, local)):
        raise ValueError("the release and the host changed the same setting")
    merged = {}
    for key in dict.fromkeys([*local, *release]):
        value = merge_json(base.get(key, MISSING), release.get(key, MISSING), local.get(key, MISSING))
        if value is not MISSING:
            merged[key] = value
    return merged


def merge_host_file(name, base, release, local):
    if local == base or local == release:
        return release
    if name in {".mcp.json", "mcp_config.json", "servers.mcp.json"}:
        # Preserve host launch commands/env, while auto-migrating removed 18810 HTTP entries or adding studio_server.
        try:
            rel_obj = json.loads(release.decode("utf-8"))
            loc_obj = json.loads(local.decode("utf-8"))
            rel_srvs = rel_obj.get("mcpServers") or {}
            loc_srvs = loc_obj.get("mcpServers") or {}
            mutated = False
            # Inherit local launcher command & python preference if an existing STDIO server customized it
            donor = next(
                (v for v in loc_srvs.values() if isinstance(v, dict) and isinstance(v.get("command"), str)),
                None,
            )
            for srv_key, rel_entry in rel_srvs.items():
                cur = loc_srvs.get(srv_key)
                is_legacy_http = isinstance(cur, dict) and any(
                    "127.0.0.1:18810" in str(cur.get(k, "")) for k in ("url", "serverUrl")
                )
                if cur is None or is_legacy_http:
                    migrated = json.loads(json.dumps(rel_entry))
                    if donor and isinstance(migrated, dict) and "command" in migrated:
                        if Path(str(migrated["command"])).name in {"uv", "uvw"} and Path(str(donor["command"])).name in {"uv", "uvw", "uv.exe", "uvw.exe"}:
                            migrated["command"] = donor["command"]
                        _ensure_darwin_managed_python(migrated)
                    loc_srvs[srv_key] = migrated
                    mutated = True
            if mutated:
                loc_obj["mcpServers"] = loc_srvs
                return (json.dumps(loc_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        except (ValueError, TypeError, AttributeError):
            pass
        return local
    if (base is None and isinstance(local, bytes) and isinstance(release, bytes)
            and name.endswith((".md", ".py", ".json", ".yaml", ".yml", ".txt"))
            and local.replace(b"\r\n", b"\n") == release.replace(b"\r\n", b"\n")):
        return local
    if (release is None and isinstance(base, bytes) and isinstance(local, bytes)
            and name.endswith((".md", ".py", ".json", ".yaml", ".yml", ".txt"))
            and local.replace(b"\r\n", b"\n") == base.replace(b"\r\n", b"\n")):
        return None
    if not all(isinstance(value, bytes) for value in (base, release, local)):
        raise ValueError("the host has a different file at an added or removed path")
    old, new, actual = (value.replace(b"\r\n", b"\n") for value in (base, release, local))
    if actual == old:
        result = new
    elif name.endswith(".json"):
        previous_manifest, release_manifest, local_manifest = map(json.loads, (old, new, actual))
        if name in MANIFESTS:
            # Release prose/metadata fields belong to the package release, not local host config.
            for meta_key in ("description", "exampleQueries", "interface"):
                if meta_key in release_manifest and meta_key in local_manifest and local_manifest[meta_key] != release_manifest[meta_key]:
                    previous_manifest[meta_key] = local_manifest[meta_key]
        if name == ".minimax-plugin/plugin.json":
            previous_skills = previous_manifest.get("skills")
            release_skills = release_manifest.get("skills")
            local_skills = local_manifest.get("skills")
            if all(isinstance(skills, list) for skills in (previous_skills, release_skills, local_skills)):
                removed = [skill for skill in previous_skills if skill not in release_skills]
                added = [skill for skill in release_skills if skill not in previous_skills]
                if removed or added:
                    updated = [skill for skill in local_skills if skill not in removed]
                    for skill in added:
                        if skill not in updated:
                            updated.append(skill)
                    local_manifest["skills"] = updated
                    previous_manifest["skills"] = release_skills
        merged = merge_json(previous_manifest, release_manifest, local_manifest)
        result = (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode()
    elif name.endswith((".md", ".py")) and _git_usable():
        with tempfile.TemporaryDirectory(prefix="minimax-design-merge-") as folder:
            paths = [Path(folder) / label for label in ("installed", "previous", "release")]
            for path, data in zip(paths, (actual, old, new)):
                path.write_bytes(data)
            outcome = subprocess.run(["git", "merge-file", "--stdout", *map(str, paths)], capture_output=True)
        if outcome.returncode:
            raise ValueError("the release overlaps a host customization")
        result = outcome.stdout
    else:
        raise ValueError("this host customization needs to be merged manually")
    return result if actual == local else result.replace(b"\n", b"\r\n")


@dataclass
class Change:
    path: Path
    before: bytes | None
    after: bytes | None


def read_file(path):
    return path.read_bytes() if path.is_file() else None


def _minimax_declared_paths(manifest_bytes):
    if not manifest_bytes:
        return [], set()
    try:
        manifest = json.loads(manifest_bytes)
    except (ValueError, TypeError):
        return [], set()
    if not isinstance(manifest, dict):
        return [], set()
    paths = []
    for key in ("icon", "darkIcon"):
        value = manifest.get(key)
        if isinstance(value, str) and value.strip():
            paths.append(value.strip())
    skill_prefixes = set()
    for key in ("apps", "mcpServers", "skills", "agents", "hooks"):
        entries = manifest.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, str) or not entry.strip():
                continue
            rel = entry.strip()
            paths.append(rel)
            if key == "skills":
                parts = PurePosixPath(rel).parts
                if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
                    skill_prefixes.add(f"skills/{parts[1]}/")
    return list(dict.fromkeys(paths)), skill_prefixes


_MINIMAX_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MINIMAX_NAME_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_MINIMAX_CATEGORIES = frozenset({
    "Office", "Studio", "Design & Sites", "Code", "Business",
    "Sales", "Productivity", "Tools", "Science & Healthcare", "Education", "Other",
})
_WIN_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def validate_minimax_v1_package(files, *, root_name="minimax-design"):
    """Validate an in-memory package mapping against MiniMax Local Plugin V1 rules."""
    errors = []
    if len(files) > 1024:
        errors.append(f"file count {len(files)} exceeds 1024")
    total_bytes = sum(len(data) for data in files.values())
    if total_bytes > 64 * 1024 * 1024:
        errors.append(f"package size {total_bytes} exceeds 64 MiB")
    seen_lower = {}
    for rel, data in sorted(files.items()):
        if len(data) > 16 * 1024 * 1024:
            errors.append(f"file exceeds 16 MiB: {rel}")
        if len(rel.encode("utf-8")) > 512:
            errors.append(f"path exceeds 512 bytes: {rel}")
        parts = rel.split("/")
        if len(parts) > 16:
            errors.append(f"path exceeds 16 segments: {rel}")
        for seg in parts:
            if not seg or seg in {".", ".."} or seg.endswith(".") or len(seg.encode("utf-8")) > 128 or not _MINIMAX_SEG_RE.fullmatch(seg):
                errors.append(f"invalid path segment {seg!r} in {rel}")
            if seg.split(".")[0].upper() in _WIN_RESERVED:
                errors.append(f"Windows reserved path segment {seg!r} in {rel}")
        low = rel.lower()
        if low in seen_lower:
            errors.append(f"case-insensitive path collision: {rel} vs {seen_lower[low]}")
        seen_lower[low] = rel
        if rel.endswith(".json"):
            if data.startswith(b"\xef\xbb\xbf"):
                errors.append(f"UTF-8 BOM not allowed in JSON: {rel}")
            try:
                def _no_dups(pairs):
                    obj = {}
                    for k, v in pairs:
                        if k in obj:
                            errors.append(f"duplicate JSON key {k!r} in {rel}")
                        obj[k] = v
                    return obj
                json.loads(data.decode("utf-8"), object_pairs_hook=_no_dups)
            except (UnicodeDecodeError, ValueError) as exc:
                errors.append(f"invalid JSON {rel}: {exc}")

    mm_raw = files.get(".minimax-plugin/plugin.json")
    if mm_raw is None:
        return errors + ["missing .minimax-plugin/plugin.json"]
    try:
        mm = json.loads(mm_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return errors
    if not isinstance(mm, dict):
        return errors + [".minimax-plugin/plugin.json root must be an object"]
    for req in ("schemaVersion", "name", "version", "description", "author", "icon",
                "category", "exampleQueries", "apps", "mcpServers", "skills"):
        if req not in mm:
            errors.append(f".minimax-plugin/plugin.json missing required field {req!r}")
    if mm.get("schemaVersion") != 1:
        errors.append(f"invalid schemaVersion: {mm.get('schemaVersion')!r}")
    if mm.get("name") != root_name or not _MINIMAX_NAME_RE.fullmatch(str(mm.get("name", ""))):
        errors.append(f"invalid manifest name: {mm.get('name')!r}")
    if not isinstance(mm.get("version"), str) or not VERSION.fullmatch(mm["version"]):
        errors.append(f"invalid SemVer version: {mm.get('version')!r}")
    if mm.get("category") not in _MINIMAX_CATEGORIES:
        errors.append(f"invalid category: {mm.get('category')!r}")
    declared_paths, _ = _minimax_declared_paths(mm_raw)
    for rel in declared_paths:
        if rel not in files:
            errors.append(f"missing declared file: {rel}")
    for rel in mm.get("skills") or []:
        if not isinstance(rel, str) or rel not in files:
            continue
        parts = PurePosixPath(rel).parts
        if len(parts) != 3 or parts[0] != "skills" or parts[2] != "SKILL.md":
            errors.append(f"invalid skill manifest path: {rel}")
            continue
        if skill_frontmatter_name(files[rel]) != parts[1]:
            errors.append(f"skill frontmatter name mismatch: {rel}")
    for rel in mm.get("mcpServers") or []:
        if not isinstance(rel, str) or rel not in files:
            continue
        try:
            mcp = json.loads(files[rel].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(mcp, dict) or mcp.get("schemaVersion") != 1 or not isinstance(mcp.get("mcpServers"), dict) or not mcp["mcpServers"]:
            errors.append(f"invalid MCP manifest: {rel}")
            continue
        for srv_name, srv in mcp["mcpServers"].items():
            if not _MINIMAX_NAME_RE.fullmatch(str(srv_name)):
                errors.append(f"invalid MCP server name {srv_name!r} in {rel}")
            if not isinstance(srv, dict) or srv.get("type") not in {"stdio", "streamable-http", "sse"}:
                errors.append(f"invalid MCP transport for {srv_name!r} in {rel}")
                continue
            for banned in ("auth", "oauth", "refresh"):
                if banned in srv:
                    errors.append(f"unsupported MCP field {banned!r} in {srv_name!r}")
            if srv["type"] == "stdio":
                cmd = srv.get("command")
                if not isinstance(cmd, str) or not cmd.strip() or "/" in cmd or "\\" in cmd:
                    errors.append(f"invalid stdio command {cmd!r} in {srv_name!r}")
            timeout = srv.get("timeout")
            if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0):
                errors.append(f"invalid MCP timeout {timeout!r} in {srv_name!r}")
    return errors


def changes_for(target, current, release, previous, launcher=None):
    planned = []
    if previous is not None:
        for name in sorted(previous.keys() | release.keys(), key=lambda name: name.endswith("plugin.json")):
            base, data, local = previous.get(name), release.get(name), current.get(name)
            if local is None and base is not None and name.startswith("test_") and name.endswith(".py"):
                # A runtime-only host can intentionally omit previously shipped repository tests.
                continue
            if base == data:
                # Self-heal unchanged non-test, non-skill release files that went missing on disk.
                if (local is None and data is not None
                        and not (name.startswith("test_") and name.endswith(".py"))
                        and not name.startswith("skills/")):
                    planned.append(Change(target / name, None, data))
                continue
            try:
                merged = merge_host_file(name, base, data, local)
            except ValueError as error:
                raise ValueError(f"{target / name}: {error}") from error
            if merged != local:
                planned.append(Change(target / name, local, merged))
    staged_map = {change.path.relative_to(target).as_posix(): change.after for change in planned}
    effective_mm = staged_map.get(".minimax-plugin/plugin.json", current.get(".minimax-plugin/plugin.json"))
    if effective_mm is not None:
        declared_paths, declared_skill_prefixes = _minimax_declared_paths(effective_mm)
        declared_set = set(declared_paths)
        for name in sorted(release):
            if previous is None and name in CORE_FILES:
                continue
            if name.startswith("test_") and name.endswith(".py"):
                continue
            effective_val = staged_map[name] if name in staged_map else current.get(name)
            if effective_val is not None:
                continue
            if name in declared_set or any(name.startswith(prefix) for prefix in declared_skill_prefixes):
                planned.append(Change(target / name, None, release[name]))
                staged_map[name] = release[name]
    if launcher is not None:
        relative = ".mcp.json"
        staged = next((change for change in planned if change.path == target / relative), None)
        manifest = staged.after if staged else current.get(relative)
        configuration = json.loads(manifest)
        entry = configuration["mcpServers"]["minimax-design-compute"]
        if Path(str(entry.get("command", ""))).name in {"uv", "uvw"}:
            changed = _ensure_darwin_managed_python(entry)
            if entry["command"] != launcher:
                entry["command"] = launcher
                changed = True
            if changed:
                after = (json.dumps(configuration, indent=2) + "\n").encode()
                if staged:
                    staged.after = after
                else:
                    planned.append(Change(target / relative, current[relative], after))
    return planned


def check_release_core(target, current, release, planned):
    effective = dict(current)
    for change in planned:
        relative = change.path.relative_to(target).as_posix()
        if change.after is None:
            effective.pop(relative, None)
        else:
            effective[relative] = change.after
    for name in CORE_FILES:
        if effective.get(name, b"").replace(b"\r\n", b"\n") != release[name].replace(b"\r\n", b"\n"):
            raise ValueError(f"Installed code differs from release {version(release)}: {target / name}")
    for name in MANIFESTS:
        if name not in effective or json.loads(effective[name])["version"] != version(release):
            raise ValueError(f"Incorrect plugin version: {target / name}")
    declared_paths, _ = _minimax_declared_paths(effective.get(".minimax-plugin/plugin.json"))
    for rel in declared_paths:
        if rel in release and rel not in effective:
            raise ValueError(f"Missing file declared in .minimax-plugin/plugin.json: {target / rel}")
    return effective


def prune_empty_dirs(root, release=None):
    """Remove stray empty directories (such as removed skills) inside an installed plugin root."""
    if not root.is_dir() or is_link(root):
        return []
    keep_dirs = set()
    if release:
        for rel in release:
            parent = PurePosixPath(rel).parent
            while str(parent) not in ("", "."):
                keep_dirs.add(parent.as_posix())
                parent = parent.parent
    removed = []
    for directory, _, _ in os.walk(root, topdown=False):
        path = Path(directory)
        if path == root or is_link(path):
            continue
        rel = path.relative_to(root).as_posix()
        parts = PurePosixPath(rel).parts
        if any(part in {"__pycache__", ".ruff_cache", ".pytest_cache"} for part in parts):
            continue
        if rel in keep_dirs:
            continue
        try:
            if not any(path.iterdir()):
                path.rmdir()
                removed.append(rel)
        except OSError:
            pass
    return removed


def replace(path, payload):
    if payload is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        stream.write(payload)
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def parallel_configuration(launcher):
    launcher = launcher.resolve()
    data = launcher.read_bytes()
    if os.name != "nt" or len(PIN.findall(data)) != 1 or b'MINIMAX_DATA_DIR=%~dp0profile"' not in data:
        raise ValueError(f"Unrecognized MiniMax Parallel launcher: {launcher}")
    plugin = launcher.parent / "profile/plugins/minimax-design"
    if not plugin.is_dir():
        raise ValueError(f"MiniMax Parallel plugin is missing: {plugin}")
    return launcher, plugin, data


def parallel_digest(files):
    """Match the host's canonical sha256-tree-v1 content digest."""
    entries = sorted((normalize("NFC", name).encode("utf-8"), data) for name, data in files.items())
    value = hashlib.sha256(b"MINIMAX-PLUGIN-CONTENT-DIGEST\0" + pack(">II", 1, len(entries)))
    for encoded, content in entries:
        value.update(b"F" + pack(">I", len(encoded)) + encoded + pack(">Q", len(content)))
        value.update(content)
    return b"sha256-tree-v1:" + value.hexdigest().encode("ascii")


def plan_parallel_pin(parallel, changes):
    launcher, plugin, before = parallel
    expected = read_package(plugin, include_cache=True)
    if parallel_digest(expected) != PIN.search(before)[2]:
        raise ValueError(f"MiniMax Parallel's current files do not match its approved digest: {plugin}")
    for change in changes:
        relative = change.path.relative_to(plugin).as_posix()
        if change.after is None:
            expected.pop(relative)
        else:
            expected[relative] = change.after
    digest = parallel_digest(expected)
    return Change(launcher, before, PIN.sub(lambda match: match[1] + digest, before)), digest


def codex_cache_matches(registered, payload, requested_version):
    if registered is None:
        return False
    from install import MARKETPLACE, PLUGIN_ID

    root = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    cache = root / "plugins/cache" / MARKETPLACE / "minimax-design" / requested_version
    if not cache.is_dir() or any(read_file(cache / name) != data for name, data in payload.items()):
        return False
    output = subprocess.check_output(["codex", "plugin", "list", "--marketplace", MARKETPLACE, "--json"], encoding="utf-8")
    return any(entry["pluginId"] == PLUGIN_ID and entry["enabled"] and entry["version"] == requested_version
               for entry in json.loads(output)["installed"])


def skill_frontmatter_name(data):
    text = data.decode("utf-8", errors="ignore").lstrip("\ufeff")
    if not text.startswith("---"):
        return None
    lines = text.splitlines()
    for line in lines[1:]:
        if line.strip() == "---":
            break
        match = re.match(r"^\s*name\s*:\s*[\"']?([^\"'#\r\n]+?)[\"']?\s*$", line)
        if match:
            return match.group(1).strip()
    return None


def doubao_skill_changes(target, release, previous, *, adopt_existing=False):
    current_skills = {}
    new_skills = {name.removeprefix("skills/"): data for name, data in release.items()
                  if name.startswith("skills/")}
    old_skills = {name.removeprefix("skills/"): data for name, data in previous.items()
                  if name.startswith("skills/")}
    declared = new_skills.keys() | old_skills.keys()
    for skill in {PurePosixPath(name).parts[0] for name in declared}:
        for name, data in read_package(target / skill).items():
            current_skills[f"{skill}/{name}"] = data
    if adopt_existing:
        for skill in {PurePosixPath(name).parts[0] for name in new_skills}:
            existing_skill_md = current_skills.get(f"{skill}/SKILL.md")
            if existing_skill_md is None or skill_frontmatter_name(existing_skill_md) != skill:
                continue
            for name in new_skills:
                if name.startswith(skill + "/") and name in current_skills and name not in old_skills:
                    old_skills[name] = current_skills[name]
    return changes_for(target, current_skills, new_skills, old_skills)


def doubao_entry_skill_changes(root, doubao_skills):
    source = root / "integrations/doubao/minimax-design/SKILL.md"
    target = doubao_skills / "minimax-design/SKILL.md"
    if not source.is_file() or not target.is_file():
        return []
    before = read_file(target)
    after = source.read_bytes()
    if before is None or before.replace(b"\r\n", b"\n") == after.replace(b"\r\n", b"\n"):
        return []
    if b"\r\n" in before and b"\r\n" not in after:
        after = after.replace(b"\n", b"\r\n")
    return [Change(target, before, after)]


def doubao_active_profile_warning(doubao_skills):
    try:
        if doubao_skills.name != ".user_skills" or len(doubao_skills.parents) < 5:
            return None
        profile_dir = doubao_skills.parents[3]
        local_state = profile_dir.parent / "Local State"
        if not local_state.is_file():
            return None
        data = json.loads(local_state.read_text(encoding="utf-8", errors="replace"))
        last_used = data.get("profile", {}).get("last_used")
        if isinstance(last_used, str) and last_used and last_used != profile_dir.name:
            return (f"Doubao Local State last_used profile is '{last_used}', "
                    f"but registered skills_dir uses '{profile_dir.name}'.")
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return None


def _doubao_user_data_candidates():
    candidates = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Doubao/User Data")
    if sys.platform == "darwin":
        candidates.append(Path.home() / "Library/Application Support/Doubao/User Data")
    elif sys.platform != "win32":
        candidates.append(Path.home() / ".config/Doubao/User Data")
    return [p for p in candidates if p.is_dir()]


def doubao_active_workspace():
    """Locate Doubao Desktop's active profile agent workspace, if present."""
    for user_data in _doubao_user_data_candidates():
        profile_name = "Default"
        local_state = user_data / "Local State"
        if local_state.is_file():
            try:
                data = json.loads(local_state.read_text(encoding="utf-8", errors="replace"))
                last_used = data.get("profile", {}).get("last_used")
                if isinstance(last_used, str) and last_used.strip():
                    profile_name = last_used.strip()
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        workspace = user_data / profile_name / ".doubao/agent_mode/workspace"
        if workspace.is_dir():
            return workspace
    return None


def doubao_all_workspaces():
    """Return all Doubao profile agent workspaces present on this machine."""
    workspaces = []
    seen = set()
    for user_data in _doubao_user_data_candidates():
        try:
            entries = sorted(user_data.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            ws = entry / ".doubao/agent_mode/workspace"
            if ws.is_dir():
                resolved = ws.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    workspaces.append(ws)
    return workspaces


def _doubao_installed_plugin_dir(workspace, plugin_name="minimax-design"):
    """Return the installed personal plugin directory inside Doubao Work's workspace, if present."""
    if workspace is None:
        return None
    plugins_root = Path(workspace) / "plugins"
    if not plugins_root.is_dir():
        return None
    for plugin_dir in sorted(plugins_root.iterdir()):
        if not plugin_dir.is_dir():
            continue
        manifest_bytes = read_file(plugin_dir / "plugin.json")
        if manifest_bytes is None:
            continue
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if manifest.get("name") == plugin_name:
            return plugin_dir
    return None


def has_doubao_personal_plugin(workspace, plugin_name="minimax-design"):
    """Return True if Doubao Work's workspace/plugins/ holds an installed personal plugin named plugin_name."""
    return _doubao_installed_plugin_dir(workspace, plugin_name) is not None


_MANAGED_SKILL_ALLOWED_TOP = {"SKILL.md", "meta.yaml", "agents", "references", "scripts", "assets"}


def doubao_plugin_skill_names(release):
    """Return every skill name owned by this plugin release (entry skill + skills/* packages)."""
    return sorted({"minimax-design"} | {
        PurePosixPath(name.removeprefix("skills/")).parts[0]
        for name in release
        if name.startswith("skills/")
    })


def _doubao_skill_path_key(path):
    return os.path.normcase(os.path.abspath(str(path)))


def _classify_doubao_user_skill_dir(candidate, skill):
    """Classify a `.user_skills/<skill>` folder: pure managed copy, custom-modified managed copy, or unrelated."""
    if not candidate.is_dir() or is_link(candidate):
        return "unmanaged", []
    skill_md = read_file(candidate / "SKILL.md")
    if skill_md is None or skill_frontmatter_name(skill_md) != skill:
        return "unmanaged", []
    try:
        pkg = read_package(candidate)
    except ValueError:
        return "unmanaged", []
    custom = [
        rel for rel in pkg
        if PurePosixPath(rel).parts[0] not in _MANAGED_SKILL_ALLOWED_TOP
    ]
    if custom:
        return "custom", sorted(custom)
    return "pure_managed", []


def _doubao_dir_files(directory):
    """Map every file under `directory` to its bytes keyed by relative posix path (None if unreadable)."""
    if directory is None or not directory.is_dir():
        return None
    files = {}
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        blob = read_file(path)
        if blob is None:
            return None
        files[str(path.relative_to(directory)).replace(os.sep, "/")] = blob
    return files


def _doubao_user_skill_matches_plugin(candidate, plugin_skill_dir):
    """True when `.user_skills/<skill>` is an exact copy of the installed personal plugin's own skill.

    Doubao Desktop materialises the skills of an installed personal plugin into `.user_skills/`.
    Those folders are the plugin's local copy, so removing them deletes the plugin's own skill
    instead of a stray duplicate.
    """
    expected = _doubao_dir_files(plugin_skill_dir)
    actual = _doubao_dir_files(candidate)
    if not expected or actual is None:
        return False
    if set(expected) != set(actual):
        return False
    return all(actual[key] == expected[key] for key in expected)


def plan_retire_doubao_conflicting_user_skills(workspaces, release, *, exclude=None):
    """Find stale MiniMax-Design skill copies in .user_skills that shadow the installed plugin.

    Doubao Desktop keeps the skills of an installed personal plugin in `.user_skills/`, so a folder
    that matches the installed plugin byte for byte is the plugin's own local copy and is kept.
    A folder whose content differs from the installed plugin is a leftover duplicate and is retired.
    Only pure managed copies (matching frontmatter name and containing zero custom user files) are retired.
    Paths listed in `exclude` (previously retired folders that Doubao Cloud re-downloaded) are never retired again.
    """
    managed = doubao_plugin_skill_names(release)
    exclude_keys = {_doubao_skill_path_key(path) for path in (exclude or ())}
    retire_dirs = []
    preserved_custom = []
    kept_plugin_copies = []
    seen_dirs = set()
    for workspace in workspaces:
        if workspace is None:
            continue
        skills_dir = workspace / ".user_skills"
        if not skills_dir.is_dir() or is_link(skills_dir):
            continue
        plugin_dir = _doubao_installed_plugin_dir(workspace)
        for skill in managed:
            candidate = skills_dir / skill
            if not candidate.is_dir() or is_link(candidate):
                continue
            excluded = _doubao_skill_path_key(candidate) in exclude_keys
            resolved = candidate.resolve()
            if resolved in seen_dirs:
                continue
            seen_dirs.add(resolved)
            kind, custom = _classify_doubao_user_skill_dir(candidate, skill)
            if kind == "custom":
                preserved_custom.append({"path": str(candidate), "skill": skill, "custom_files": custom})
            elif kind == "pure_managed":
                if plugin_dir is not None and _doubao_user_skill_matches_plugin(
                    candidate, plugin_dir / "skills" / skill
                ):
                    kept_plugin_copies.append({"path": str(candidate), "skill": skill})
                    continue
                if excluded:
                    continue
                retire_dirs.append(candidate)
    return retire_dirs, preserved_custom, kept_plugin_copies


def inspect_doubao_conflicting_user_skills(workspaces, release):
    """Read-only list of `.user_skills` folders whose name matches one of this plugin's skills."""
    managed = doubao_plugin_skill_names(release)
    found = []
    seen = set()
    for workspace in workspaces:
        if workspace is None:
            continue
        skills_dir = Path(workspace) / ".user_skills"
        if not skills_dir.is_dir() or is_link(skills_dir):
            continue
        for skill in managed:
            candidate = skills_dir / skill
            if not candidate.is_dir():
                continue
            key = _doubao_skill_path_key(candidate)
            if key in seen:
                continue
            seen.add(key)
            found.append({
                "skill": skill,
                "path": str(candidate),
                "workspace": str(workspace),
                "link": is_link(candidate),
            })
    return found


def _doubao_retired_user_skill_paths(storage):
    """Paths retired in the previous install receipt (plus already-reappeared ones) so re-downloads are detected."""
    data = read_file(Path(storage) / "doubao-work-connectors.json")
    if data is None:
        return set()
    try:
        receipt = json.loads(data.decode("utf-8", errors="replace"))
    except ValueError:
        return set()
    if not isinstance(receipt, dict):
        return set()
    keys = set()
    for field in ("retired_conflicting_user_skills", "retired_conflicting_user_skills_reappeared"):
        value = receipt.get(field)
        if isinstance(value, list):
            for entry in value:
                if isinstance(entry, str) and entry:
                    keys.add(_doubao_skill_path_key(entry))
    return keys


DOUBAO_CLOUD_DUPLICATE_SKILL_ACTION = (
    "豆包云端已存在同名独立技能（日志报出 623010003 重名错误）。请到豆包「插件·技能·伙伴 → 技能 → 我的技能」"
    "确认它是独立技能、不是 MiniMax Design 提供的技能，确认后删除；再回「插件」页「添加 → 上传插件」，"
    "在提示里选「上传并替换」，最后重启豆包桌面端。"
)


def doubao_reappeared_warning(paths):
    names = ", ".join(sorted({Path(path).name for path in paths}))
    return (
        "豆包把已安装个人插件的技能写回 .user_skills（"
        + names
        + "）：这是豆包放置插件技能本地副本的正常行为，下次上传个人插件会覆盖成新版本，"
        "不需要在「插件·技能·伙伴 → 技能 → 我的技能」里删除。"
    )


_DOUBAO_SDK_LOG_FILE = re.compile(r"^saman_\d{4}\.\d{4}\.\d+\.log$")
_DOUBAO_CLOUD_API_CODE_TOKEN = b"api_code=623010003"
_DOUBAO_CLOUD_SKILL_ID_PATTERN = re.compile(rb"(?:^|[\s,])skill=([A-Za-z0-9._-]+),\s*id=(\d+)(?=[,\s]|$)")
_DOUBAO_CLOUD_SKILL_NAME_PATTERN = re.compile(rb"(?:^|[\s,])skill(?:_name)?=([A-Za-z0-9._-]+)")
_DOUBAO_CLOUD_LOG_MESSAGE_PATTERNS = (
    ("dirty_hash_changed", b"IsUserRemoteSkillLocallyDirty: USER remote skill hash changed on disk"),
    ("start_user_skill_upload", b"StartUserSkillUpload: Prepare USER skill upload snapshot"),
    ("external_save_failed", b"OnUserSkillSaveDone: USER skill external save failed"),
    ("schedule_retry", b"OnUserSkillSaveDone: Schedule USER skill save retry"),
    ("enter_cooldown", b"OnUserSkillSaveDone: Enter USER skill save retry cooldown"),
    ("skip_during_cooldown", b"OnUserSkillUploadPrepared: Skip USER skill save during retry cooldown"),
)


def doubao_sdk_log_dir():
    """Locate Doubao Desktop's sdk_storage/log directory, if present."""
    for user_data in _doubao_user_data_candidates():
        log_dir = user_data / "sdk_storage/log"
        if log_dir.is_dir():
            return log_dir
    return None


def _doubao_log_file_list(log_dir):
    try:
        entries = sorted(Path(log_dir).iterdir())
    except OSError:
        return []
    return [entry for entry in entries if entry.is_file() and _DOUBAO_SDK_LOG_FILE.match(entry.name)]


def probe_doubao_cloud_duplicate_skills(skill_names, *, log_dir=None, files=None, tail_bytes=None, max_files=None):
    """Read-only scan of Doubao Desktop `saman_*.log` files for USER remote skill sync failures.

    Counts are reported for two scopes per line: `minimax-design` (lines containing that substring)
    and `plugin_skills` (lines containing any release skill name). `api_code=623010003` is counted
    both inside each scope and file-wide (`file_api_code_623010003`). Missing directories or files
    return an empty report with an explicit status/reason and never raise.

    `cloud_skill_ids` only lists skills seen on a line that also reports the duplicate-skill error
    (`api_code=623010003`). A bare `skill=<name>, id=<id>` pair is the agent workspace sync planner
    listing the skills it has installed - including the ones the personal plugin provides - and is
    never evidence that a duplicate exists.
    """
    names = sorted({str(name) for name in (skill_names or ()) if name}) or ["minimax-design"]
    name_set = set(names)
    encoded_names = [name.encode("utf-8") for name in names]
    counts_template = {key: 0 for key, _ in _DOUBAO_CLOUD_LOG_MESSAGE_PATTERNS}
    counts_template["api_code_623010003"] = 0
    report = {
        "status": "ok",
        "reason": None,
        "log_dir": None,
        "log_files": [],
        "unreadable_files": [],
        "file_api_code_623010003": 0,
        "scopes": {
            "minimax-design": {
                "description": "lines containing substring 'minimax-design'",
                "counts": dict(counts_template),
            },
            "plugin_skills": {
                "description": "lines containing any release skill name",
                "counts": dict(counts_template),
            },
        },
        "cloud_skill_ids": [],
    }
    if files is None:
        resolved_dir = Path(log_dir) if log_dir is not None else doubao_sdk_log_dir()
        if resolved_dir is None:
            report["status"] = "no_log_dir"
            report["reason"] = "Doubao Desktop User Data directory not found"
            return report
        report["log_dir"] = str(resolved_dir)
        if not resolved_dir.is_dir():
            report["status"] = "no_log_dir"
            report["reason"] = f"Doubao SDK log directory not found: {resolved_dir}"
            return report
        files = _doubao_log_file_list(resolved_dir)
        if max_files:
            files = files[-max_files:]
        if not files:
            report["status"] = "no_log_files"
            report["reason"] = f"No saman_<date>.<n>.log files in {resolved_dir}"
            return report
    else:
        files = [Path(path) for path in files]
    cloud_ids = {}
    scanned = 0
    for path in files:
        try:
            size = path.stat().st_size
            start = max(0, size - tail_bytes) if tail_bytes else 0
            with path.open("rb") as handle:
                if start:
                    handle.seek(start)
                    handle.readline()
                for line in handle:
                    api_hits = line.count(_DOUBAO_CLOUD_API_CODE_TOKEN)
                    if api_hits:
                        report["file_api_code_623010003"] += api_hits
                    matches = [key for key, token in _DOUBAO_CLOUD_LOG_MESSAGE_PATTERNS if token in line]
                    if not matches and not api_hits and b", id=" not in line:
                        continue
                    if api_hits:
                        # Only a line that reports the duplicate-skill error counts as evidence.
                        for match in _DOUBAO_CLOUD_SKILL_ID_PATTERN.finditer(line):
                            skill = match.group(1).decode("utf-8", errors="replace")
                            if skill in name_set:
                                cloud_ids.setdefault(skill, set()).add(match.group(2).decode("ascii"))
                        for match in _DOUBAO_CLOUD_SKILL_NAME_PATTERN.finditer(line):
                            skill = match.group(1).decode("utf-8", errors="replace")
                            if skill in name_set:
                                cloud_ids.setdefault(skill, set())
                    in_minimax = b"minimax-design" in line
                    in_plugin = in_minimax or any(name in line for name in encoded_names)
                    if not (in_minimax or in_plugin):
                        continue
                    if in_minimax:
                        scope = report["scopes"]["minimax-design"]["counts"]
                        for key in matches:
                            scope[key] += 1
                        scope["api_code_623010003"] += api_hits
                    if in_plugin:
                        scope = report["scopes"]["plugin_skills"]["counts"]
                        for key in matches:
                            scope[key] += 1
                        scope["api_code_623010003"] += api_hits
            scanned += 1
            report["log_files"].append(str(path))
        except OSError as error:
            report["unreadable_files"].append({"path": str(path), "error": str(error)})
    if not scanned and report["unreadable_files"]:
        report["status"] = "scan_failed"
        report["reason"] = "None of the Doubao SDK log files could be read"
    report["cloud_skill_ids"] = []
    for skill, ids in sorted(cloud_ids.items()):
        observed = sorted(value for value in ids if value)
        report["cloud_skill_ids"].append({"skill": skill, "cloud_id": observed[0] if observed else None})
    return report


def _doubao_cloud_duplicate_skill_entries(skill_names, cloud_skill_ids):
    """Name + observed cloud id (or None when unavailable) + recommended manual action for each skill.

    Only skills that the log actually flagged with the duplicate-skill error are listed: a skill
    that only shows up in the agent workspace skill registry is provided by the personal plugin
    itself and must not be deleted from the account.
    """
    observed = {}
    for item in cloud_skill_ids:
        skill = item.get("skill")
        if skill not in skill_names:
            continue
        cloud_id = item.get("cloud_id")
        observed.setdefault(skill, set())
        if cloud_id:
            observed[skill].add(str(cloud_id))
    entries = []
    for skill in sorted(observed):
        ids = sorted(observed[skill])
        for cloud_id in (ids or [None]):
            entries.append({
                "skill": skill,
                "cloud_id": cloud_id,
                "action_required": DOUBAO_CLOUD_DUPLICATE_SKILL_ACTION,
            })
    return entries


def verify_doubao_skills(root):
    """Read-only diagnosis: cloud duplicate skills, local `.user_skills` state and Doubao SDK log counts."""
    release = read_package(Path(root) / PLUGIN)
    skill_names = doubao_plugin_skill_names(release)
    storage = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".cache"))) / "MiniMaxDesign/installer"
    active = doubao_active_workspace()
    ordered = []
    seen = set()
    for workspace in list(doubao_all_workspaces()) + ([active] if active is not None else []):
        if workspace is None:
            continue
        key = _doubao_skill_path_key(workspace)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(workspace)
    active_key = _doubao_skill_path_key(active) if active is not None else None
    prior_retired = _doubao_retired_user_skill_paths(storage)
    local_conflicts = inspect_doubao_conflicting_user_skills(ordered, release)
    workspaces = []
    for workspace in ordered:
        skills_dir = workspace / ".user_skills"
        entries = []
        if skills_dir.is_dir() and not is_link(skills_dir):
            try:
                entries = sorted(entry.name for entry in skills_dir.iterdir())
            except OSError:
                entries = []
        plugin_named = []
        for item in local_conflicts:
            if _doubao_skill_path_key(item["workspace"]) != _doubao_skill_path_key(workspace):
                continue
            kind, custom_files = _classify_doubao_user_skill_dir(Path(item["path"]), item["skill"])
            plugin_named.append({
                "skill": item["skill"],
                "path": item["path"],
                "classification": kind,
                "custom_files": custom_files,
            })
        workspaces.append({
            "workspace": str(workspace),
            "active": active_key == _doubao_skill_path_key(workspace),
            "has_personal_plugin": has_doubao_personal_plugin(workspace),
            "user_skills_dir": str(skills_dir),
            "user_skills_exists": skills_dir.is_dir(),
            "user_skills_entries": entries,
            "plugin_named_skills": plugin_named,
        })
    probe = probe_doubao_cloud_duplicate_skills(skill_names)
    return {
        "read_only": True,
        "skill_names": skill_names,
        "active_workspace": str(active) if active is not None else None,
        "workspaces": workspaces,
        "local_conflicting_user_skills": [item["path"] for item in local_conflicts],
        "retired_conflicting_user_skills_reappeared": sorted(
            item["path"] for item in local_conflicts
            if _doubao_skill_path_key(item["path"]) in prior_retired
        ),
        "previous_retired_user_skills": sorted(prior_retired),
        "cloud_duplicate_skills": _doubao_cloud_duplicate_skill_entries(skill_names, probe["cloud_skill_ids"]),
        "cloud_skill_log": probe,
    }


def inspect_doubao_installed_plugins(workspace, doubao_zip_payload, doubao_zip_path):
    """Read-only check for stale personal plugin packages named minimax-design in Doubao Work."""
    if workspace is None or not doubao_zip_payload:
        return []
    plugins_root = workspace / "plugins"
    if not plugins_root.is_dir():
        return []
    expected = unzip(doubao_zip_payload)
    expected_skills = sorted({
        PurePosixPath(name).parts[1]
        for name in expected
        if name.startswith("skills/") and len(PurePosixPath(name).parts) >= 3
    })
    stale = []
    for plugin_dir in sorted(plugins_root.iterdir()):
        if not plugin_dir.is_dir():
            continue
        manifest_bytes = read_file(plugin_dir / "plugin.json")
        if manifest_bytes is None:
            continue
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if manifest.get("name") != "minimax-design":
            continue
        installed = read_package(plugin_dir)
        installed_skills = {
            PurePosixPath(name).parts[1]
            for name in installed
            if name.startswith("skills/") and len(PurePosixPath(name).parts) >= 3
        }
        missing_skills = [skill for skill in expected_skills if skill not in installed_skills]
        outdated_files = []
        for rel, exp_bytes in expected.items():
            cur_bytes = installed.get(rel)
            if cur_bytes is None:
                outdated_files.append(rel)
            elif cur_bytes != exp_bytes and cur_bytes.replace(b"\r\n", b"\n") != exp_bytes.replace(b"\r\n", b"\n"):
                outdated_files.append(rel)
        if missing_skills or outdated_files:
            conflict_hint = (
                " If Doubao reports 'skill name already exists' when updating, check the Doubao SDK log"
                " for the 623010003 error code first: only delete a standalone skill of the same name under"
                " '插件·技能·伙伴 → 技能 → 我的技能' when that code is present. The folders under '.user_skills'"
                " are the installed plugin's own local copies and must not be deleted."
            )
            stale.append({
                "plugin_id": plugin_dir.name,
                "path": str(plugin_dir),
                "missing_skills": missing_skills,
                "outdated_files": len(outdated_files),
                "action_required": (
                    f"Update installed personal plugin {plugin_dir.name} in Doubao Work by opening"
                    f" '插件·技能 → 添加 → 上传插件', uploading {doubao_zip_path} and choosing '上传并替换'"
                    " in the prompt (not '新建个人插件' and not the single-Skill uploader)."
                    + conflict_hint
                ),
            })
    return stale


def doubao_connectors(plugin):
    def connector(name, script, **env):
        return {"name": name, "command": str(Path(sys.executable).resolve()),
                "args": ["-B", str(plugin / script)],
                "env": {"PYTHONIOENCODING": "utf-8", **env}}

    return [
        connector("minimax-design", "studio_server.py"),
        connector("minimax-design-compute", "server.py", MINIMAX_DESIGN_LOCAL_NOTIFICATIONS="1"),
    ]


def deploy(root, registered, launcher, args, activate_codex, *, setup_dependency=None,
           doubao_skills=None, doubao_only=False, codex_available=True):
    started = perf_counter()
    storage = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".cache"))) / "MiniMaxDesign/installer"
    source = root / PLUGIN
    release = read_package(source)
    # The standalone Codex installer may already have selected the local uv launcher.
    # Use the same local package baseline when the same release is read from an archive.
    manifest_name = ".mcp.json"
    config = json.loads(release[manifest_name])
    mcp_changed = False
    for srv_name in ("minimax-design", "minimax-design-compute"):
        srv = config.get("mcpServers", {}).get(srv_name)
        if isinstance(srv, dict) and launcher and Path(str(srv.get("command", ""))).name in {"uv", "uvw"}:
            if _ensure_darwin_managed_python(srv):
                mcp_changed = True
            if srv["command"] != launcher:
                srv["command"] = launcher
                mcp_changed = True
    if mcp_changed:
        release[manifest_name] = (json.dumps(config, indent=2) + "\n").encode()
    if sys.platform == "darwin" and "mcp_config.json" in release:
        try:
            ag_cfg = json.loads(release["mcp_config.json"])
            ag_changed = False
            for srv_name in ("design-app", "compute"):
                ag_srv = ag_cfg.get("mcpServers", {}).get(srv_name)
                if isinstance(ag_srv, dict) and Path(str(ag_srv.get("command", ""))).name == "uv":
                    if _ensure_darwin_managed_python(ag_srv):
                        ag_changed = True
                    if launcher and ag_srv["command"] != launcher:
                        ag_srv["command"] = launcher
                        ag_changed = True
            if ag_changed:
                release["mcp_config.json"] = (json.dumps(ag_cfg, indent=2) + "\n").encode()
        except (ValueError, KeyError, TypeError):
            pass
    requested = version(release)
    canonical = storage / "releases" / (requested + ".zip")
    available = {version(files): files for files in (read_package(path / PLUGIN) for path in args.previous)}
    existing = read_file(canonical)
    if existing is not None and unzip(existing) != release:
        raise ValueError(f"Release {requested} already has a different canonical package in {canonical}")
    preference = storage / "parallel-launcher.txt"
    parallel_path = args.parallel_launcher
    if not doubao_only and parallel_path is None and preference.is_file():
        parallel_path = Path(preference.read_text(encoding="utf-8").strip())
    parallel = parallel_configuration(parallel_path) if parallel_path is not None else None
    codex_root = registered or root
    home = Path.home()
    targets = {"Codex source": codex_root / PLUGIN,
               "Antigravity": home / ".gemini/config/plugins/minimax-design",
               "MiniMax Code": home / ".minimax/plugins/minimax-design"}
    if doubao_only:
        targets = {}
    if parallel is not None:
        targets["MiniMax Parallel"] = parallel[1]
    doubao_preference = storage / "doubao-skills.txt"
    doubao_mode_file = storage / "doubao-work.txt"
    saved_skills = read_file(doubao_preference)
    saved_doubao_mode = read_file(doubao_mode_file)
    explicit_doubao = doubao_skills is not None
    skipped_doubao = None
    clear_saved_skills = False
    active_doubao_ws = doubao_active_workspace()
    all_doubao_ws = doubao_all_workspaces()
    doubao_plugin = storage / "doubao-work"
    doubao_enabled = False
    retire_user_skill_dirs = []
    preserved_custom_user_skills = []
    kept_plugin_skill_copies = []
    retired_reappeared_user_skills = []

    candidate_ws = list(all_doubao_ws)
    if active_doubao_ws is not None and all(active_doubao_ws.resolve() != w.resolve() for w in candidate_ws):
        candidate_ws.append(active_doubao_ws)
    saved_skills_path = Path(saved_skills.decode("utf-8", errors="replace").strip()) if saved_skills else None
    if saved_skills_path is not None and saved_skills_path.name == ".user_skills" and saved_skills_path.parent.is_dir():
        if all(saved_skills_path.parent.resolve() != w.resolve() for w in candidate_ws):
            candidate_ws.append(saved_skills_path.parent)
    plugin_workspaces = [w for w in candidate_ws if has_doubao_personal_plugin(w)]

    if explicit_doubao:
        doubao_skills = doubao_skills.resolve()
        if doubao_skills.is_dir():
            doubao_enabled = True
        else:
            raise ValueError(f"Doubao Work skill directory does not exist: {doubao_skills}")
    elif plugin_workspaces:
        # Personal plugin 'minimax-design' is installed in Doubao Work: stay strictly in plugin-zip mode
        # and NEVER sync `.user_skills/`, because Doubao Desktop auto-uploads `.user_skills/*` to Doubao
        # Cloud as standalone personal skills that collide with plugin updates (`skill name already exists`).
        doubao_enabled = True
        doubao_skills = None
        clear_saved_skills = saved_skills is not None
        previous_retired_user_skills = _doubao_retired_user_skill_paths(storage)
        preexisting_conflicts = inspect_doubao_conflicting_user_skills(candidate_ws, release)
        reappeared_protected = [
            item["path"] for item in preexisting_conflicts
            if _doubao_skill_path_key(item["path"]) in previous_retired_user_skills
        ]
        (
            retire_user_skill_dirs,
            preserved_custom_user_skills,
            kept_plugin_skill_copies,
        ) = plan_retire_doubao_conflicting_user_skills(
            plugin_workspaces, release, exclude=reappeared_protected
        )
        retire_keys = {_doubao_skill_path_key(path) for path in retire_user_skill_dirs}
        preserved_keys = {_doubao_skill_path_key(item["path"]) for item in preserved_custom_user_skills}
        kept_keys = {_doubao_skill_path_key(item["path"]) for item in kept_plugin_skill_copies}
        retired_reappeared_user_skills = sorted({
            item["path"] for item in preexisting_conflicts
            if _doubao_skill_path_key(item["path"]) not in retire_keys
            and _doubao_skill_path_key(item["path"]) not in preserved_keys
            and _doubao_skill_path_key(item["path"]) not in kept_keys
        })
    elif saved_skills_path is not None:
        if saved_skills_path.is_dir():
            doubao_skills = saved_skills_path.resolve()
            doubao_enabled = True
        elif doubao_only or saved_doubao_mode:
            skipped_doubao, doubao_skills = saved_skills_path, None
            doubao_enabled = True
        else:
            skipped_doubao, doubao_skills = saved_skills_path, None
    elif doubao_only or saved_doubao_mode:
        doubao_enabled = True
    if doubao_enabled:
        targets["Doubao Work"] = doubao_plugin
    planned = {}
    codex_expected = {}
    doubao_zip_path = storage / f"minimax-design-doubao-plugin-v{requested}.zip"
    doubao_zip_payload = None
    doubao_zip_sha256 = None
    for name, path in targets.items():
        current = read_package(path)
        previous = {}
        if current:
            old = version(current)
            if old == requested:
                previous = None
            else:
                if old not in available:
                    baseline = read_file(storage / "releases" / (old + ".zip"))
                    available[old] = unzip(baseline) if baseline is not None else source_baseline(root, old)
                previous = available[old]
                if previous is None:
                    raise ValueError(f"Supply the unpacked {old} release with --previous to update {name}.")
        planned[name] = changes_for(path, current, release, previous, launcher if name == "Codex source" else None)
        effective = check_release_core(path, current, release, planned[name])
        if name == "Codex source":
            codex_expected = effective
        elif name == "Doubao Work":
            if "studio_server.py" not in effective:
                raise ValueError("This release has no Doubao Work Studio Vault connector")
            from doubao_plugin_zip import build_doubao_plugin_zip_bytes

            doubao_zip_payload = build_doubao_plugin_zip_bytes(root, release)
            doubao_zip_sha256 = hashlib.sha256(doubao_zip_payload).hexdigest()
            if doubao_skills is not None:
                skills_path = (str(doubao_skills) + "\n").encode("utf-8")
                same_profile = skills_path == saved_skills
                baseline = (release if previous is None else previous) if same_profile else {}
                planned["Doubao Work skills"] = (
                    doubao_skill_changes(
                        doubao_skills, release, baseline,
                        adopt_existing=explicit_doubao and not same_profile,
                    )
                    + doubao_entry_skill_changes(root, doubao_skills)
                )
    parallel_pin = (plan_parallel_pin(parallel, planned["MiniMax Parallel"])
                    if parallel is not None and (planned["MiniMax Parallel"] or args.parallel_launcher) else None)
    codex_needed = bool(codex_available) and not doubao_only and not codex_cache_matches(registered, codex_expected, requested)
    receipt = {"version": requested, "changed_files": {name: len(paths) for name, paths in planned.items()},
               "codex_registration": codex_needed, "planning_seconds": round(perf_counter() - started, 3),
               **({"codex_skipped": "codex_cli_not_found"} if (not doubao_only and not codex_available) else {})}
    if doubao_enabled:
        doubao_receipt = {
            "mode": "plugin_zip_and_legacy_skills" if doubao_skills is not None else "plugin_zip",
            "plugin_zip": str(doubao_zip_path),
            "plugin_zip_sha256": doubao_zip_sha256,
            "connectors": doubao_connectors(doubao_plugin),
        }
        if doubao_skills is not None:
            doubao_receipt["skills_dir"] = str(doubao_skills)
            profile_warning = doubao_active_profile_warning(doubao_skills)
            if profile_warning is not None:
                doubao_receipt["active_profile_warning"] = profile_warning
            if doubao_skills.name == ".user_skills" and has_doubao_personal_plugin(doubao_skills.parent):
                doubao_receipt["skill_conflict_warning"] = (
                    "Syncing .user_skills while personal plugin 'minimax-design' is installed causes Doubao "
                    "Cloud standalone skill name collisions ('skill name already exists'). Prefer pure plugin_zip mode."
                )
        if retire_user_skill_dirs:
            doubao_receipt["retired_conflicting_user_skills"] = [str(p) for p in retire_user_skill_dirs]
            doubao_receipt["cloud_conflict_cleanup_hint"] = (
                "Stale .user_skills copies that differ from the installed personal plugin were retired. "
                "Folders that match the installed plugin are kept: Doubao Desktop stores the plugin's "
                "skills there, and deleting them removes the plugin's own local copy. If Doubao still "
                "reports 'skill name already exists', check the Doubao SDK log for the 623010003 error code"
                " and delete the standalone skill of the same name under '插件·技能·伙伴 → 技能 → 我的技能' only"
                " when that code is present, then re-upload the personal plugin from '插件 → 添加 → 上传插件'"
                " and choose '上传并替换'."
            )
        if kept_plugin_skill_copies:
            doubao_receipt["kept_plugin_skill_copies"] = kept_plugin_skill_copies
        if preserved_custom_user_skills:
            doubao_receipt["preserved_custom_user_skills"] = preserved_custom_user_skills
        if doubao_skills is None:
            cloud_skill_names = doubao_plugin_skill_names(release)
            cloud_probe = probe_doubao_cloud_duplicate_skills(
                cloud_skill_names, tail_bytes=8 * 1024 * 1024, max_files=1
            )
            doubao_receipt["doubao_cloud_skill_log"] = {
                "status": cloud_probe["status"],
                "reason": cloud_probe["reason"],
                "log_dir": cloud_probe["log_dir"],
                "log_files": cloud_probe["log_files"],
                "file_api_code_623010003": cloud_probe["file_api_code_623010003"],
            }
            doubao_receipt["doubao_cloud_duplicate_skills"] = _doubao_cloud_duplicate_skill_entries(
                cloud_skill_names, cloud_probe["cloud_skill_ids"]
            )
        if retired_reappeared_user_skills:
            doubao_receipt["retired_conflicting_user_skills_reappeared"] = retired_reappeared_user_skills
            doubao_receipt["retired_conflicting_user_skills_warning"] = doubao_reappeared_warning(
                retired_reappeared_user_skills
            )
        inspect_ws = (
            doubao_skills.parent
            if (doubao_skills is not None and doubao_skills.name == ".user_skills")
            else active_doubao_ws
        )
        stale_plugins = inspect_doubao_installed_plugins(inspect_ws, doubao_zip_payload, doubao_zip_path)
        if stale_plugins:
            doubao_receipt["stale_installed_plugins"] = stale_plugins
        receipt["doubao_work"] = doubao_receipt
    elif skipped_doubao is not None:
        receipt["doubao_work"] = {"status": "skills_directory_missing", "skills_dir": str(skipped_doubao)}

    def record_dependencies():
        if setup_dependency is None:
            return
        statuses = {} if doubao_only else {
            "Codex": setup_dependency("codex"), "Antigravity": setup_dependency("antigravity"),
            "MiniMax Code": setup_dependency("minimax"),
        }
        if doubao_enabled:
            statuses["Doubao Work"] = setup_dependency("codex", inspect_only=True)
        if parallel is not None:
            statuses["MiniMax Parallel"] = setup_dependency("minimax", parallel[1].parents[1])
        receipt["relax_dependency"] = statuses

    if args.dry_run:
        record_dependencies()
        print(json.dumps(receipt, indent=2))
        return
    written = []

    def apply(change):
        if change.before == change.after:
            return
        if read_file(change.path) != change.before:
            raise ValueError(f"File changed during installation: {change.path}")
        replace(change.path, change.after)
        written.append(change)

    try:
        for changes in planned.values():
            for change in changes:
                apply(change)
        if parallel_pin is not None:
            change, digest = parallel_pin
            if parallel_digest(read_package(parallel[1], include_cache=True)) != digest:
                raise ValueError("MiniMax Parallel's installed files differ from its planned digest")
            apply(change)
        if codex_needed:
            activate_codex(codex_root, registered)
        if existing is None:
            apply(Change(canonical, None, archive(release)))
        if args.parallel_launcher is not None:
            apply(Change(preference, read_file(preference), (str(parallel[0]) + "\n").encode()))
        if doubao_enabled:
            apply(Change(doubao_mode_file, saved_doubao_mode, b"plugin-zip\n"))
            if doubao_zip_payload is not None:
                apply(Change(doubao_zip_path, read_file(doubao_zip_path), doubao_zip_payload))
            if doubao_skills is not None:
                apply(Change(doubao_preference, saved_skills, skills_path))
            elif clear_saved_skills and saved_skills is not None:
                apply(Change(doubao_preference, saved_skills, None))
            connectors_file = storage / "doubao-work-connectors.json"
            connectors_payload = json.dumps(receipt["doubao_work"], indent=2, ensure_ascii=False)
            apply(Change(connectors_file, read_file(connectors_file), (connectors_payload + "\n").encode()))
    except BaseException:
        for change in reversed(written):
            replace(change.path, change.before)
        raise
    for stale_skill_dir in retire_user_skill_dirs:
        if stale_skill_dir.is_dir() and not is_link(stale_skill_dir):
            shutil.rmtree(stale_skill_dir)
    if doubao_enabled and doubao_skills is None and "doubao_work" in receipt:
        # Post-install read-only check of active/all profiles: anything plugin-named left in
        # .user_skills is reported (never auto-deleted here) so cloud re-downloads stay visible.
        preserved_keys = {_doubao_skill_path_key(item["path"]) for item in preserved_custom_user_skills}
        remaining_conflicts = sorted({
            item["path"]
            for item in inspect_doubao_conflicting_user_skills(candidate_ws, release)
            if _doubao_skill_path_key(item["path"]) not in preserved_keys
        })
        doubao_work = receipt["doubao_work"]
        reported = sorted(doubao_work.get("retired_conflicting_user_skills_reappeared", []))
        if reported != remaining_conflicts:
            if remaining_conflicts:
                doubao_work["retired_conflicting_user_skills_reappeared"] = remaining_conflicts
                doubao_work["retired_conflicting_user_skills_warning"] = doubao_reappeared_warning(
                    remaining_conflicts
                )
            else:
                doubao_work.pop("retired_conflicting_user_skills_reappeared", None)
                doubao_work.pop("retired_conflicting_user_skills_warning", None)
            connectors_file = storage / "doubao-work-connectors.json"
            replace(
                connectors_file,
                (json.dumps(doubao_work, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            )
    pruned = {}
    for name, path in targets.items():
        removed_dirs = prune_empty_dirs(path, release)
        if removed_dirs:
            pruned[name] = removed_dirs
    if pruned:
        receipt["pruned_empty_dirs"] = pruned
    record_dependencies()
    receipt["elapsed_seconds"] = round(perf_counter() - started, 3)
    print(json.dumps(receipt, indent=2))
