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


def has_doubao_personal_plugin(workspace, plugin_name="minimax-design"):
    """Return True if Doubao Work's workspace/plugins/ holds an installed personal plugin named plugin_name."""
    if workspace is None:
        return False
    plugins_root = workspace / "plugins"
    if not plugins_root.is_dir():
        return False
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
            return True
    return False


_MANAGED_SKILL_ALLOWED_TOP = {"SKILL.md", "meta.yaml", "agents", "references", "scripts", "assets"}


def plan_retire_doubao_conflicting_user_skills(workspaces, release):
    """Find MiniMax-Design duplicate skill dirs in .user_skills that would hijack Doubao Cloud skill names.

    Doubao Desktop automatically uploads every folder inside `.user_skills/` to Doubao Cloud as a
    standalone personal skill (`source_type=USER`). Those standalone cloud skills share one namespace
    with personal plugin skills, causing Doubao's 'Update Personal Plugin' ZIP uploader to fail with
    `Error: skill name already exists` and causing an endless 30s background upload retry loop (`623010003`).
    Only pure managed copies (matching frontmatter name and containing zero custom user files) are retired.
    """
    managed = {"minimax-design"} | {
        PurePosixPath(name.removeprefix("skills/")).parts[0]
        for name in release
        if name.startswith("skills/")
    }
    retire_dirs = []
    preserved_custom = []
    seen_dirs = set()
    for workspace in workspaces:
        if workspace is None:
            continue
        skills_dir = workspace / ".user_skills"
        if not skills_dir.is_dir() or is_link(skills_dir):
            continue
        for skill in sorted(managed):
            candidate = skills_dir / skill
            if not candidate.is_dir() or is_link(candidate):
                continue
            resolved = candidate.resolve()
            if resolved in seen_dirs:
                continue
            seen_dirs.add(resolved)
            skill_md = read_file(candidate / "SKILL.md")
            if skill_md is None or skill_frontmatter_name(skill_md) != skill:
                continue
            try:
                pkg = read_package(candidate)
            except ValueError:
                continue
            custom = [
                rel for rel in pkg
                if PurePosixPath(rel).parts[0] not in _MANAGED_SKILL_ALLOWED_TOP
            ]
            if custom:
                preserved_custom.append({"path": str(candidate), "skill": skill, "custom_files": sorted(custom)})
            else:
                retire_dirs.append(candidate)
    return retire_dirs, preserved_custom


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
                " If Doubao reports 'skill name already exists' when updating, first delete conflicting "
                "standalone duplicate skills (such as "
                + ", ".join(missing_skills or ["studio-vault", "continue-video-prompt"])
                + ") under '插件·技能·伙伴 → 技能 → 我的技能', then click '更新个人插件' on MiniMax Design."
            )
            stale.append({
                "plugin_id": plugin_dir.name,
                "path": str(plugin_dir),
                "missing_skills": missing_skills,
                "outdated_files": len(outdated_files),
                "action_required": (
                    f"Update installed personal plugin {plugin_dir.name} in Doubao Work Plugin Manager "
                    f"with {doubao_zip_path} (use '更新个人插件', not '新建个人插件' or the single-Skill uploader)."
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
        retire_user_skill_dirs, preserved_custom_user_skills = plan_retire_doubao_conflicting_user_skills(
            plugin_workspaces, release
        )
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
                "Local duplicate .user_skills copies were retired so Doubao Desktop stops re-uploading them. "
                "If Doubao Plugin Manager still reports 'skill name already exists', delete the duplicate "
                "standalone skills under '插件·技能·伙伴 → 技能 → 我的技能', then click '更新个人插件' on MiniMax Design."
            )
        if preserved_custom_user_skills:
            doubao_receipt["preserved_custom_user_skills"] = preserved_custom_user_skills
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
