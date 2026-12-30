"""Inspect and provision the separately released Relax Agent companion."""

from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import stat
import subprocess
import tempfile
from threading import Thread
import tomllib
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile


REQUIRED_VERSION = "1.39.12"
PACKAGE_URL = (
    "https://github.com/Timothy-kira/relax-agent/releases/download/"
    f"v{REQUIRED_VERSION}/relax-agent-v{REQUIRED_VERSION}.zip"
)
PACKAGE_SHA256 = "71507bfec2cb2875497e11db23dc30425aa08f3f8850099063b3ec85b134044c"
MARKETPLACE = "relax-agent-companion"
COLAB_MODULES = ("colab_accounts.py", "colab_transport.py", "resource_pool.py")
WATCH_ADAPTERS = {
    "codex": "codex_chat_event.py",
    "antigravity": "antigravity_sidecar.py",
    "minimax": "minimax_watch_event.py",
}
MANIFESTS = {
    "codex": ".codex-plugin/plugin.json",
    "antigravity": "plugin.json",
    "minimax": ".minimax-plugin/plugin.json",
}
HOST_CONFIGS = {
    "codex": ".mcp.json",
    "antigravity": "mcp_config.json",
    "minimax": "servers.mcp.json",
}
PACKAGE_LIMIT = 32 * 1024 * 1024
UNPACKED_LIMIT = 128 * 1024 * 1024
RELEASE_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def version_key(version):
    return tuple(map(int, version.split("."))) if isinstance(version, str) and RELEASE_VERSION.fullmatch(version) else ()


def plugin_manifest(root, host):
    paths = (MANIFESTS[host], *dict.fromkeys(MANIFESTS.values()))
    for relative in dict.fromkeys(paths):
        try:
            data = json.loads((root / relative).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("name") in {"relax-agent", "kaggle-agent"}:
            return data
    return {}


def current_host(host):
    name = host or os.environ.get("RELAX_AGENT_HOST") or "codex"
    if name not in MANIFESTS:
        raise ValueError("Unsupported Relax Agent host")
    return name


def _native_roots(minimax_data_dir):
    home = Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    minimax_home = Path(minimax_data_dir or os.environ.get("MINIMAX_DATA_DIR") or home / ".minimax")
    return {
        "codex": codex_home / "minimax-design-companions" / "relax-agent",
        "antigravity": home / ".gemini" / "config" / "plugins" / "relax-agent",
        "minimax": minimax_home / "plugins" / "relax-agent",
    }


def _codex_flags(codex_home):
    try:
        with (codex_home / "config.toml").open("rb") as stream:
            configured = tomllib.load(stream).get("plugins", {})
    except FileNotFoundError:
        return {}
    if not isinstance(configured, dict):
        return {}
    return {key: info.get("enabled") for key, info in configured.items() if isinstance(info, dict)}


def _codex_cache(codex_home):
    cache = codex_home / "plugins" / "cache"
    return sorted(
        (*cache.glob("*/relax-agent/*"), *cache.glob("*/kaggle-agent/*")),
        key=lambda path: version_key(path.name), reverse=True,
    )


def _cached_identity(path):
    return f"{path.parent.name}@{path.parent.parent.name}"


@dataclass(frozen=True)
class Candidate:
    path: Path
    host: str
    version: str | None
    transport: bool
    watch: bool
    override: bool

    @property
    def compatible(self):
        return self.transport and self.watch and version_key(self.version) >= version_key(REQUIRED_VERSION)


def _candidates(host, minimax_data_dir=None):
    override = os.environ.get("H3_COLAB_RELAX_MCP")
    if override:
        paths = [(Path(override), host)]
    else:
        roots = _native_roots(minimax_data_dir)
        codex_home = roots["codex"].parent.parent
        flags = _codex_flags(codex_home)
        codex = [path for path in _codex_cache(codex_home) if flags.get(_cached_identity(path)) is not False]
        candidates = {"codex": codex}
        # Some installations retain the original public plugin directory name.
        candidates.update({name: [roots[name], roots[name].with_name("kaggle-agent")]
                           for name in ("antigravity", "minimax")})
        order = (host, *(name for name in MANIFESTS if name != host))
        paths = [(root / "mcp", name) for name in order for root in candidates[name]]

    seen = set()
    for path, owner in paths:
        mcp = path.resolve()
        if mcp in seen:
            continue
        seen.add(mcp)
        manifest = plugin_manifest(mcp.parent, owner)
        transport = all((mcp / module).is_file() for module in COLAB_MODULES)
        watch = all((mcp / module).is_file() for module in ("stage_watch.py", WATCH_ADAPTERS[host]))
        if manifest or transport:
            yield Candidate(mcp, owner, manifest.get("version"), transport, watch, bool(override))


def _selected(host, minimax_data_dir=None):
    local = list(_candidates(host, minimax_data_dir))
    own = [candidate for candidate in local if candidate.host == host]
    local = own or local
    ready = next((candidate for candidate in local if candidate.compatible), None)
    return ready or next((candidate for candidate in local if candidate.transport), None) or (local[0] if local else None)


def legacy_module_path():
    host = current_host(None)
    local = list(_candidates(host))
    candidate = (next((entry for entry in local if entry.host == host and entry.compatible), None)
                 or next((entry for entry in local if entry.compatible), None)
                 or next((entry for entry in local if entry.transport), None))
    if candidate is None:
        raise RuntimeError("Relax Agent is required for Colab. Run relax_dependency_status to check the local version.")
    return candidate.path


def dependency_status(*, host=None, minimax_data_dir=None):
    """Read local files only. Do not run the companion or query the network."""
    host = current_host(host)
    candidate = _selected(host, minimax_data_dir)
    if candidate is None:
        state = "manual_update_required" if os.environ.get("H3_COLAB_RELAX_MCP") else "needs_install"
    elif candidate.compatible:
        state = "ready"
    elif candidate.override or not version_key(candidate.version) or version_key(candidate.version) >= version_key(REQUIRED_VERSION):
        state = "manual_update_required"
    else:
        state = "needs_upgrade"
    return {
        "status": state,
        "host": host,
        "required_version": REQUIRED_VERSION,
        "installed_version": candidate.version if candidate else None,
        "path": str(candidate.path) if candidate else None,
        "source_url": PACKAGE_URL,
        "installation_requires_authorization": state == "needs_install",
    }


def _download_package():
    with urlopen(PACKAGE_URL, timeout=15) as response:
        payload = response.read(PACKAGE_LIMIT + 1)
    if len(payload) > PACKAGE_LIMIT:
        raise ValueError("Relax Agent package exceeds the download size limit")
    return payload


def _io_path(path):
    """Use extended paths for native Windows file I/O, keeping normal paths for host tools."""
    if os.name != "nt":
        return path
    normal = os.path.abspath(path)
    if normal.startswith("\\\\?\\"):
        return Path(normal)
    if normal.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + normal[2:])
    return Path("\\\\?\\" + normal)


def _extract_package(payload, staging, host):
    if hashlib.sha256(payload).hexdigest() != PACKAGE_SHA256:
        raise ValueError("Relax Agent release SHA-256 did not match the MiniMax Design pin")
    staging = _io_path(staging)
    root = staging / "relax-agent"
    try:
        with ZipFile(BytesIO(payload)) as archive:
            entries = archive.infolist()
            if len(entries) > 3000 or sum(member.file_size for member in entries) > UNPACKED_LIMIT:
                raise ValueError("Relax Agent release exceeds the extraction size limit")
            seen = set()
            for member in entries:
                relative = member.filename.rstrip("/").split("/")
                mode = member.external_attr >> 16
                if (relative[0] != "relax-agent" or any(
                        part in {"", ".", ".."} or part.endswith((".", " ")) or re.search(r"[\\:*?\"<>|\x00-\x1f]", part)
                        for part in relative) or stat.S_ISLNK(mode)):
                    raise ValueError("Unsafe path in Relax Agent release")
                entry_name = member.filename.rstrip("/").casefold()
                if entry_name in seen:
                    raise ValueError("Duplicate path in Relax Agent release")
                seen.add(entry_name)
                destination = staging.joinpath(*relative)
                if member.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as data, destination.open("xb") as target:
                        shutil.copyfileobj(data, target)
                    if mode & 0o111:
                        destination.chmod(0o755)
    except (BadZipFile, FileExistsError) as error:
        raise ValueError("Malformed Relax Agent release ZIP") from error

    manifest_path = root / MANIFESTS[host]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"Relax Agent release does not contain a valid {host} manifest") from error
    if (not isinstance(manifest, dict) or manifest.get("name") != "relax-agent"
            or manifest.get("version") != REQUIRED_VERSION):
        raise ValueError("Relax Agent release version or plugin identity does not match the pin")
    required = [root / HOST_CONFIGS[host], *(root / "mcp" / name for name in (
        *COLAB_MODULES, "stage_watch.py", WATCH_ADAPTERS[host],
    ))]
    if host == "codex":
        market = root / ".agents/plugins/marketplace.json"
        try:
            data = json.loads(market.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError("Relax Agent release has no valid Codex marketplace manifest") from error
        if not isinstance(data, dict) or data.get("name") != MARKETPLACE:
            raise ValueError("Unexpected Relax Agent marketplace name")
    if not all(path.is_file() for path in required):
        raise ValueError("Relax Agent release is missing required runtime or host files")
    return root


def _codex_command():
    command = shutil.which("codex")
    if command is None:
        raise ValueError("The Codex CLI is required to register Relax Agent")
    return command


def _codex(*arguments):
    completed = subprocess.run(
        [_codex_command(), "plugin", *arguments], capture_output=True, check=False, encoding="utf-8", errors="replace",
        timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode:
        raise ValueError(f"Codex could not complete Relax Agent registration ({arguments[0]})")
    return completed.stdout


def _disable_codex_registrations(plugin_ids):
    """Keep the old marketplace and cache while disabling duplicate tool registration."""
    with subprocess.Popen(
        [_codex_command(), "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as server:
        responses = Queue()

        def receive_replies():
            for line in server.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and "id" in message:
                    responses.put(message)
            responses.put({})

        def send(message):
            server.stdin.write(json.dumps(message) + "\n")
            server.stdin.flush()

        def expect(request_id):
            try:
                reply = responses.get(timeout=15)
            except Empty as error:
                raise ValueError("Codex did not confirm the Relax Agent registration change") from error
            if reply.get("id") != request_id or "result" not in reply:
                raise ValueError("Codex rejected the Relax Agent registration change")
            return reply["result"]

        Thread(target=receive_replies, daemon=True).start()
        try:
            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "minimax-design-companion", "version": REQUIRED_VERSION},
            }})
            expect(1)
            send({"method": "initialized"})
            send({"id": 2, "method": "config/batchWrite", "params": {"edits": [
                {"keyPath": f"plugins.{json.dumps(plugin_id)}.enabled", "value": False, "mergeStrategy": "replace"}
                for plugin_id in plugin_ids
            ]}})
            if expect(2).get("status") != "ok":
                raise ValueError("Codex could not disable the prior Relax Agent registration")
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()


def _activate_codex(target):
    codex_home = target.parent.parent
    flags = _codex_flags(codex_home)
    plugin_id = f"relax-agent@{MARKETPLACE}"
    old = sorted({_cached_identity(path) for path in _codex_cache(codex_home)
                  if flags.get(_cached_identity(path)) is True and _cached_identity(path) != plugin_id
                  and version_key(path.name) and version_key(path.name) < version_key(REQUIRED_VERSION)})
    listing = _codex("marketplace", "list")
    registered = next((line.split(maxsplit=1)[1].strip() for line in listing.splitlines()
                       if line.startswith(MARKETPLACE + " ")), None)
    if registered is not None and Path(registered).resolve() != target.resolve():
        raise ValueError("The Relax Agent companion marketplace points to a different local folder")
    created = registered is None
    if created:
        _codex("marketplace", "add", str(target))
    added = False
    try:
        reply = json.loads(_codex("add", plugin_id, "--json"))
        added = True
        if reply.get("pluginId") != plugin_id or reply.get("version") != REQUIRED_VERSION:
            raise ValueError("Codex did not register the pinned Relax Agent version")
    except Exception:
        if added and flags.get(plugin_id) is not True:
            _codex("remove", plugin_id, "--json")
        if created:
            _codex("marketplace", "remove", MARKETPLACE)
        raise
    if old:
        try:
            _disable_codex_registrations(old)
        except Exception:
            # A lost reply can occur after Codex disabled the old registration.
            # Preserve the verified new install when the old result is ambiguous.
            try:
                confirmed = _codex_flags(codex_home)
            except (OSError, ValueError):
                confirmed = {}
            if any(confirmed.get(previous) is not False for previous in old):
                return "Codex could not confirm disabling the previous Relax Agent registration."
    return None


def _checked_target(target):
    for path in [target, *target.parents]:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Relax Agent cannot replace files through a linked install path")
    return target


def _apply_package(package, target, backups, host):
    backups = _io_path(backups)
    files = sorted((path for path in package.rglob("*") if path.is_file()),
                   key=lambda path: path.relative_to(package).as_posix() in MANIFESTS.values())
    changed = []
    try:
        for source in files:
            relative = source.relative_to(package)
            destination = _checked_target(_io_path(target / relative))
            if destination.is_file() and relative.as_posix() in HOST_CONFIGS.values():
                continue  # Keep the host's launcher, environment and local settings on upgrades.
            old = None
            if destination.exists():
                if not destination.is_file():
                    raise ValueError(f"A local directory conflicts with a Relax Agent release file: {relative}")
                old = backups / relative
                old.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(destination, old)
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, destination)
            changed.append((destination, old))
        return _activate_codex(target) if host == "codex" else None
    except BaseException:
        for destination, old in reversed(changed):
            if old is None:
                destination.unlink()
            else:
                os.replace(old, destination)
        raise


def setup_relax_dependency(authorized=False, *, host=None, minimax_data_dir=None):
    """Install after affirmative consent, or upgrade an existing older companion."""
    from controller import exclusive_file_lock

    host = current_host(host)
    options = {"host": host, "minimax_data_dir": minimax_data_dir}
    current = dependency_status(**options)
    if current["status"] not in {"needs_install", "needs_upgrade"}:
        return current
    if current["installation_requires_authorization"] and authorized is not True:
        return current

    target = _native_roots(minimax_data_dir)[host].absolute()
    native = _checked_target(_io_path(target))
    parent = native.parent
    parent.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(parent / ".relax-agent-setup.lock", "Relax Agent is being set up by another process"):
        current = dependency_status(**options)
        if current["status"] not in {"needs_install", "needs_upgrade"}:
            return current
        if current["installation_requires_authorization"] and authorized is not True:
            return current
        manifest = plugin_manifest(native, host)
        if native.exists() and any(native.iterdir()) and not manifest:
            raise ValueError("The Relax Agent install directory contains an unrecognized package")
        if version_key(manifest.get("version")) > version_key(REQUIRED_VERSION):
            raise ValueError("The Relax Agent install directory already contains a newer version")
        with tempfile.TemporaryDirectory(prefix=".relax-agent-stage-", dir=parent) as temporary:
            staging = Path(temporary)
            package = _extract_package(_download_package(), staging, host)
            warning = _apply_package(package, target, staging / "backups", host)
    result = dependency_status(**options)
    result.update(action="installed" if current["status"] == "needs_install" else "upgraded", restart_required=True)
    if warning:
        result["registration_warning"] = warning
    return result
