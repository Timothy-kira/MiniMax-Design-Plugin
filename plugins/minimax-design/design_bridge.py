"""Use the installed Design MCP's documented local project interfaces."""
import atexit
from contextlib import contextmanager
import heapq
from http.client import IncompleteRead
from hashlib import sha256 as hash_bytes
import json
from pathlib import Path
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.request import HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPHandler, OpenerDirector, Request

import controller
from controller import directory, read_json, save, settings, sha256

PLUGIN_VERSION = json.loads(Path(__file__).with_name("plugin.json").read_bytes())["version"]

ENDPOINT = "http://127.0.0.1:18810/mcp"
_LAUNCH_LOCK = threading.Lock()
_DELIVERABLE_ASSET_TYPES = {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".webm", ".wav", ".mp3", ".flac", ".m4a"}


def _is_project_not_open(error):
    text = str(error or "").lower()
    return ("project_not_open" in text or "project is not open" in text
            or "no open project" in text or "no active project" in text)


def _true_media_suffix(path):
    """Detect real container/image suffix from magic bytes so misnamed files (e.g. JPEG as .png) import cleanly."""
    suffix = Path(path).suffix.lower()
    try:
        with Path(path).open("rb") as stream:
            head = stream.read(16)
    except OSError:
        return suffix
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return ".wav"
    if head.startswith(b"fLaC"):
        return ".flac"
    return suffix


def local_opener():
    # The fixed loopback endpoint uses HTTP. Do not load a trust store, proxies or redirects.
    opener = OpenerDirector()
    for handler in (HTTPHandler(), HTTPDefaultErrorHandler(), HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def port_ready():
    try:
        with socket.create_connection(("127.0.0.1", 18810), timeout=0.5):
            return True
    except OSError:
        return False


def wake_design():
    with _LAUNCH_LOCK:
        if port_ready():
            return {"launched": False}
        explicit = settings().get("design_executable")
        if explicit:
            executable = Path(explicit)
            if not executable.is_file():
                raise ValueError("Configured MiniMax Design executable was not found")
            command = [str(executable)]
        elif os.name == "nt":
            local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
            executable = local / "Programs/MiniMax Design/current/MiniMax Design.exe"
            if not executable.is_file():
                raise RuntimeError("MiniMax Design is not installed at its standard Windows path")
            command = [str(executable)]
        elif sys.platform == "darwin":
            applications = (Path("/Applications"), Path.home() / "Applications")
            app = next((folder / "MiniMax Design.app" for folder in applications
                        if (folder / "MiniMax Design.app").is_dir()), None)
            if app is None:
                raise RuntimeError("MiniMax Design.app was not found")
            command = ["/usr/bin/open", "-a", str(app)]
        else:
            executable = shutil.which("minimax-design")
            if not executable:
                raise RuntimeError("Linux needs an installed MiniMax Design executable or a running local Design MCP")
            command = [executable]
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
                         creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        deadline = time.monotonic() + 22
        while time.monotonic() < deadline:
            if port_ready():
                return {"launched": True}
            time.sleep(0.35)
        raise RuntimeError("MiniMax Design was started, but its local MCP did not become reachable")


@contextmanager
def connect(wake=True, timeout=25, *, raw=False):
    if wake:
        wake_design()
    opener = local_opener()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    index = 0

    def rpc(method, params, notification=False, *, raw_response=False):
        nonlocal index
        index += 1
        packet = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            packet["id"] = index
        response_timeout = max(70, timeout) if params.get("name") == "open_project" else timeout
        with opener.open(Request(ENDPOINT, json.dumps(packet).encode(), headers), timeout=response_timeout) as response:
            if session := response.headers.get("Mcp-Session-Id"):
                headers["Mcp-Session-Id"] = session
            if notification:
                return {}
            if "text/event-stream" in response.headers.get("Content-Type", ""):
                for line in response:
                    if line.startswith(b"data:"):
                        result = json.loads(line[5:])
                        if result.get("id") == index:
                            break
                else:
                    raise ConnectionError("Design MCP closed before its response")
            else:
                result = json.load(response)
        if raw_response:
            return result
        if "error" in result:
            raise RuntimeError(str(result["error"]))
        return result["result"]

    def call(name, **arguments):
        result = rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise RuntimeError(str(result.get("structuredContent") or result.get("content")))
        if "structuredContent" in result:
            return result["structuredContent"]
        chunks = [block["text"] for block in result.get("content", []) if block.get("type") == "text"]
        return json.loads(chunks[0]) if len(chunks) == 1 else chunks

    try:
        init = rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                  "clientInfo": {"name": "minimax-design-compute", "version": PLUGIN_VERSION}})
        headers["MCP-Protocol-Version"] = init["protocolVersion"]
        rpc("notifications/initialized", {}, notification=True)
        if raw:
            def forward(method, params):
                return rpc(method, params, raw_response=True)

            yield init, forward
        else:
            yield call
    finally:
        if "Mcp-Session-Id" in headers:
            try:
                with opener.open(Request(ENDPOINT, headers=headers, method="DELETE"), timeout=3):
                    pass
            except OSError:
                pass


def can_reconnect(error):
    return not isinstance(error, HTTPError) or error.code in (404, 408, 410, 502, 503, 504)


class DesignSession:
    """Own one native MCP session and its project selection."""

    def __init__(self):
        self.lock = threading.Lock()
        self.context = self.call = self.project = None

    def reset(self):
        context = self.context
        self.context = self.call = self.project = None
        if context is not None:
            context.__exit__(None, None, None)

    def close(self):
        with self.lock:
            self.reset()

    def start(self):
        context = connect()
        self.call = context.__enter__()
        self.context = context

    @contextmanager
    def delivery(self, project_id):
        with self.lock:
            for attempt in range(2):
                try:
                    if self.call is None:
                        self.start()
                    try:
                        project = self.call("open_project", projectId=project_id)["project"]
                    except RuntimeError as open_err:
                        if not (_is_project_not_open(open_err) or "list_projects" in str(open_err).lower()):
                            raise
                        self.call("list_projects")
                        project = self.call("open_project", projectId=project_id)["project"]
                    break
                except (OSError, IncompleteRead) as error:
                    self.reset()
                    if attempt or not can_reconnect(error):
                        raise
            # Only the project lookup above can be replayed. Delivery may already
            # have committed if its response is interrupted.
            try:
                yield self.call, project
            except (OSError, IncompleteRead):
                self.reset()
                raise


class ReadSession(DesignSession):
    def __init__(self):
        super().__init__()
        self.project_folders = {}

    def reset(self):
        self.project_folders = {}
        super().reset()

    def _remember_projects(self, payload):
        if not isinstance(payload, dict):
            return
        projects = payload.get("projects")
        if isinstance(projects, list):
            for entry in projects:
                if not isinstance(entry, dict):
                    continue
                pid = entry.get("projectId") or entry.get("id")
                folder = entry.get("folderPath")
                if _present_id(pid) and _present_id(folder):
                    self.project_folders[pid] = folder
        proj = payload.get("project")
        if isinstance(proj, dict):
            pid = proj.get("projectId") or proj.get("id")
            folder = proj.get("folderPath")
            if _present_id(pid) and _present_id(folder):
                self.project_folders[pid] = folder

    def open_project(self, project_id):
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("Provide a Design project ID")
        with self.lock:
            for attempt in range(2):
                try:
                    if self.call is None:
                        self.start()
                        self._remember_projects(self.call("list_projects"))
                    self.project = None
                    try:
                        result = self.call("open_project", projectId=project_id)
                    except RuntimeError as open_err:
                        if not (_is_project_not_open(open_err) or "list_projects" in str(open_err).lower()):
                            raise
                        self._remember_projects(self.call("list_projects"))
                        result = self.call("open_project", projectId=project_id)
                    self._remember_projects(result)
                    self.project = project_id
                    return result
                except (OSError, IncompleteRead) as error:
                    self.reset()
                    if attempt or not can_reconnect(error):
                        raise

    def query(self, name, project=None, **args):
        if name != "list_projects" and (not isinstance(project, str) or not project.strip()):
            raise ValueError("Provide a Design project ID")
        with self.lock:
            for attempt in range(2):
                try:
                    if self.call is None:
                        self.start()
                        if name != "list_projects":
                            self._remember_projects(self.call("list_projects"))
                    if project is not None and project != self.project:
                        self.project = None
                        self._remember_projects(self.call("open_project", projectId=project))
                        self.project = project
                    try:
                        result = self.call(name, **args)
                    except RuntimeError as call_err:
                        if project is None or not _is_project_not_open(call_err):
                            raise
                        # The user switched or closed the active project in Design UI: reopen once and retry.
                        self.project = None
                        self._remember_projects(self.call("list_projects"))
                        self._remember_projects(self.call("open_project", projectId=project))
                        self.project = project
                        result = self.call(name, **args)
                    if name == "list_projects":
                        self._remember_projects(result)
                    return result
                except (OSError, IncompleteRead) as error:
                    self.reset()
                    if attempt or not can_reconnect(error):
                        raise


READS = ReadSession()
DELIVERIES = DesignSession()
atexit.register(READS.close)
atexit.register(DELIVERIES.close)


def list_projects():
    return READS.query("list_projects")


def _extract_project_entries(payload):
    if isinstance(payload, dict):
        items = payload.get("projects")
        if isinstance(items, list):
            return [entry for entry in items if isinstance(entry, dict)]
    if isinstance(payload, list):
        return [entry for entry in payload if isinstance(entry, dict)]
    return []


def ensure_design(project_id=None, project_name=None):
    launch = wake_design()
    projects = list_projects()
    if project_id is None and project_name is None:
        return {**launch, "projects": projects}
    if project_id is not None and project_name is not None:
        raise ValueError("Provide either project_id or project_name, not both")
    target_id = project_id
    if project_name is not None:
        needle = project_name.strip().casefold()
        if not needle:
            raise ValueError("project_name must be nonempty")
        entries = _extract_project_entries(projects)
        exact = [e for e in entries if str(e.get("name", "")).strip().casefold() == needle]
        matches = exact or [e for e in entries if needle in str(e.get("name", "")).strip().casefold()]
        if not matches:
            raise ValueError(f"Design project matching '{project_name}' was not found")
        if len(matches) > 1:
            names = ", ".join(str(e.get("name") or e.get("projectId") or e.get("id")) for e in matches)
            raise ValueError(f"Multiple Design projects match '{project_name}': {names}")
        target_id = matches[0].get("projectId") or matches[0].get("id")
        if not _present_id(target_id):
            raise ValueError(f"Matched Design project '{project_name}' has no projectId")
    opened = READS.open_project(target_id)
    return {**launch, "projects": projects, "opened_project": opened}


def design_asset_search(project_id, text=None, type=None, attributes=None, lifecycle=None, order=None,
                        limit=20, cursor=None):
    options = {"text": text, "type": type, "attributes": attributes, "lifecycle": lifecycle,
               "order": order, "limit": limit, "cursor": cursor}
    return READS.query("composition_search", project=project_id,
                       **{key: value for key, value in options.items() if value is not None})


_COMPOSITION_BATCH_LIMIT = 20
_MEMBER_PAGE_LIMIT = 50
_MAX_MEMBER_PAGES = 40
_DESIGN_READ_ERRORS = (OSError, IncompleteRead, RuntimeError, ValueError)


def _present_id(value):
    return isinstance(value, str) and bool(value.strip())


def _composition_error(composition_id, code, message):
    return {"id": composition_id, "error": {"code": code, "message": message}}


def _read_member_pages(project_id, composition_id):
    members, cursors = [], set()
    composition = None
    cursor = None
    for _ in range(_MAX_MEMBER_PAGES):
        query = {"compositionId": composition_id, "limit": _MEMBER_PAGE_LIMIT}
        if cursor is not None:
            query["cursor"] = cursor
        page = READS.query("composition_get", project=project_id, **query)
        if (not isinstance(page, dict) or page.get("id") != composition_id
                or not isinstance(page.get("items"), list)):
            raise ValueError("Design did not return the requested composition member page")
        if composition is None:
            composition = {key: value for key, value in page.items() if key not in {"items", "nextCursor"}}
        elif page.get("revision") != composition.get("revision"):
            raise RuntimeError("CURSOR_STALE: Design composition revision changed during pagination")
        members.extend(page["items"])
        cursor = page.get("nextCursor")
        if cursor is None:
            return {**composition, "members": members}
        if not _present_id(cursor) or cursor in cursors:
            raise ValueError("Design returned an invalid or repeated member cursor")
        cursors.add(cursor)
    raise ValueError(f"Design member read exceeded {_MAX_MEMBER_PAGES} pages")


def _resolve_omitted_members(project_id, item):
    for attempt in range(2):
        try:
            return _read_member_pages(project_id, item["id"])
        except _DESIGN_READ_ERRORS as error:
            stale = "CURSOR_STALE" in str(error)
            if not stale or attempt:
                issue = _composition_error(item["id"], "CURSOR_STALE" if stale else "MEMBER_READ_FAILED", str(error))
                return {**item, **issue}


def _store_version_files(folder_path):
    """Map store/<version_id>.* stems to absolute file paths in one fast scandir pass."""
    if not _present_id(folder_path):
        return {}
    store_dir = Path(folder_path) / "store"
    try:
        entries = os.scandir(store_dir)
    except OSError:
        return {}
    mapping = {}
    with entries:
        for entry in entries:
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            stem = Path(entry.name).stem
            if stem and stem not in mapping:
                mapping[stem] = entry.path
    return mapping


def _enrich_member_paths(item, store_map):
    if not store_map or not isinstance(item, dict):
        return item
    members = item.get("members")
    if not isinstance(members, list):
        return item
    enriched = []
    changed = False
    for member in members:
        if not isinstance(member, dict) or "local_path" in member:
            enriched.append(member)
            continue
        ver_id = member.get("versionId")
        if not _present_id(ver_id):
            res = member.get("resource")
            if isinstance(res, dict):
                ver_id = res.get("currentVersionId") or res.get("versionId")
                inner = res.get("resource")
                if not _present_id(ver_id) and isinstance(inner, dict):
                    ver_id = inner.get("currentVersionId") or inner.get("versionId")
        local_path = store_map.get(ver_id) if _present_id(ver_id) else None
        if local_path:
            enriched.append({**member, "local_path": local_path})
            changed = True
        else:
            enriched.append(member)
    return {**item, "members": enriched} if changed else item


def design_asset_members(project_id, composition_ids):
    if not _present_id(project_id):
        raise ValueError("Provide a Design project ID")
    if (not isinstance(composition_ids, list) or not composition_ids
            or not all(_present_id(value) for value in composition_ids)):
        raise ValueError("Provide one or more Design composition IDs")
    requested = list(dict.fromkeys(composition_ids))
    results = {}
    for offset in range(0, len(requested), _COMPOSITION_BATCH_LIMIT):
        batch = requested[offset:offset + _COMPOSITION_BATCH_LIMIT]
        try:
            page = READS.query("composition_get", project=project_id, compositionIds=batch)
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list) or len(items) != len(batch):
                raise ValueError("Design did not return one result per requested composition")
        except _DESIGN_READ_ERRORS as error:
            results.update({key: _composition_error(key, "COMPOSITION_READ_FAILED", str(error)) for key in batch})
            continue
        for key, item in zip(batch, items):
            if not isinstance(item, dict) or item.get("id") != key:
                item = _composition_error(key, "COMPOSITION_READ_FAILED", "Design returned a different composition ID")
            elif not item.get("error"):
                if item.get("membersOmitted") is True:
                    item = _resolve_omitted_members(project_id, item)
                elif not isinstance(item.get("members"), list):
                    item = _composition_error(key, "MEMBER_READ_FAILED", "Design returned no composition member list")
            results[key] = item
    store_map = _store_version_files(READS.project_folders.get(project_id))
    if store_map:
        results = {key: _enrich_member_paths(item, store_map) for key, item in results.items()}
    return {"items": [results[key] for key in composition_ids]}


def project_tasks(project_id, limit=20, cursor=None, status=None, operation=None,
                  resource_id=None, composition_id=None):
    options = {"limit": limit, "cursor": cursor, "status": status, "operation": operation,
               "resourceId": resource_id, "compositionId": composition_id}
    return READS.query("task_query", project=project_id, mode="list",
                       query={k: v for k, v in options.items() if v is not None})


def place_design_asset(project_id, composition_id, version_id, role):
    selection = (project_id, composition_id, version_id, role)
    if any(not isinstance(value, str) or not value.strip() for value in selection):
        raise ValueError("Provide a Design project, composition, version and placement role")
    request_id = "design-reuse-" + hash_bytes(json.dumps(selection).encode()).hexdigest()[:32]
    with DELIVERIES.delivery(project_id) as (call, _):
        asset = call("resource_get", versionId=version_id)
        if asset["version"]["id"] != version_id or asset["resource"]["currentVersionId"] != version_id:
            raise ValueError("The selected version is no longer current; confirm the intended Design asset")
        return call("deliver", requestId=request_id, sources=[{"key": "asset", "versionId": version_id}],
                    output={"resources": [{"key": "asset", "mode": "reuse"}],
                            "composition": {"compositionId": composition_id,
                                            "placements": [{"key": "asset", "role": role}]}})


def _task_binding(project_id, task_id):
    key = hash_bytes(json.dumps([project_id, task_id]).encode()).hexdigest()
    binding = controller.ROOT / "design-task-handoffs" / f"{key}.json"
    record = {"provider": "design", "project_id": project_id, "task_id": task_id}
    return binding, record


def _record_verified_task(project_id, task_id, result):
    task = result.get("task") if isinstance(result, dict) else None
    if not isinstance(task, dict) or task.get("id") != task_id:
        raise ValueError("Design did not return the requested task ID")
    binding, record = _task_binding(project_id, task_id)
    save(binding, {**record, "status": task.get("status"), "revision": task.get("revision")})
    return {**record, "task": task}


def continue_task(project_id, task_id, wait=False):
    if not _present_id(project_id) or not _present_id(task_id):
        raise ValueError("Provide the original Design project ID and task ID")
    if wait:
        # Verify and record the task before a wait that could be interrupted.
        with connect(timeout=45) as call:
            call("list_projects")
            call("open_project", projectId=project_id)
            _record_verified_task(project_id, task_id, call("task_query", mode="get", taskId=task_id))
            result = call("task_wait", taskId=task_id)
    else:
        result = READS.query("task_query", project=project_id, mode="get", taskId=task_id)
    return _record_verified_task(project_id, task_id, result)


def recover_design_task(project_id, task_id=None, session_id=None, tool_use_id=None, user_message_id=None):
    if not _present_id(project_id):
        raise ValueError("Provide the original Design project ID")
    provenance = {key: value for key, value in {
        "sessionId": session_id, "toolUseId": tool_use_id, "userMessageId": user_message_id,
    }.items() if value is not None}
    if task_id is not None:
        if not _present_id(task_id) or provenance:
            raise ValueError("Provide either a Design task ID or exact conversation provenance")
    else:
        if (not _present_id(session_id) or (tool_use_id is None and user_message_id is None)
                or not all(_present_id(value) for value in provenance.values())):
            raise ValueError("Provide a session ID and its tool call or user message ID to recover a Design task")
        result = READS.query("task_query", project=project_id, mode="list", query={**provenance, "limit": 2})
        items = result.get("items") if isinstance(result, dict) else None
        if not isinstance(items, list) or not all(isinstance(item, dict) and _present_id(item.get("id")) for item in items):
            raise ValueError("Design did not return valid task candidates")
        cursor = result.get("nextCursor")
        if len(items) != 1 or cursor:
            status = "ambiguous" if items or cursor else "not_found"
            return {"project_id": project_id, "status": status, "candidates": items, "next_cursor": cursor}
        task_id = items[0]["id"]
    result = READS.query("task_query", project=project_id, mode="get", taskId=task_id)
    return _record_verified_task(project_id, task_id, result)


def list_handoffs(limit=20):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Limit must be an integer from 1 to 100")
    def candidates():
        for provider, folder_name in (("design", "design-task-handoffs"), ("colab", "jobs")):
            try:
                entries = os.scandir(controller.ROOT / folder_name)
            except FileNotFoundError:
                continue
            with entries:
                for entry in entries:
                    if provider == "design" and entry.name.endswith(".json"):
                        path = entry.path
                        stat = entry.stat
                    elif provider == "colab" and entry.name.startswith("h3-"):
                        path = os.path.join(entry.path, "status.json")
                        stat = None
                    else:
                        continue
                    try:
                        stamp = (stat() if stat else os.stat(path)).st_mtime_ns
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    yield stamp, path, provider

    recent = heapq.nlargest(limit, candidates())
    items = []
    for _, filename, provider in recent:
        path = Path(filename)
        try:
            record = read_json(path)
            if not isinstance(record, dict):
                raise ValueError("Expected a JSON object")
            if provider == "colab":
                record = {"provider": provider, "task_id": path.parent.name, "status": record["phase"],
                          "runtime_released": record.get("runtime_released")}
        except (OSError, ValueError, KeyError) as error:
            record = {"provider": provider, "path": str(path), "error": str(error)}
            if provider == "colab":
                record["task_id"] = path.parent.name
        items.append(record)
    return {"items": items}


def read_workflow(project_id, source_node_id):
    graph = READS.query("get_comfyui_workflow", project=project_id, source_node_id=source_node_id)
    preflight = READS.query("preflight_comfyui_workflow", project=project_id, source_node_id=source_node_id)
    return {"source_node_id": source_node_id, "workflow": graph, "model_dependencies": preflight}


def version_file(project_id, version_id):
    if not isinstance(version_id, str) or not version_id.strip():
        raise ValueError("Provide the exact Design version ID")
    output = READS.query("get_output", project=project_id, versionId=version_id)
    if not isinstance(output, dict) or output.get("versionId") != version_id:
        raise ValueError("Design did not return the requested version")
    path = output.get("path")
    if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
        raise ValueError("The requested Design version has no readable local file")
    return path


def stage_video(video, root, request_id, digest, staged=None):
    with tempfile.NamedTemporaryFile(dir=root, prefix=".minimax-design-", delete=False) as output:
        temporary = Path(output.name)
    try:
        shutil.copyfile(video, temporary)
        if sha256(temporary) != digest:
            raise ValueError("Staged video failed integrity verification")
        if staged is None:
            token = temporary.name.removeprefix(".minimax-design-")
            staged = root / f"H3-Colab-{request_id}-{token}.mp4"
        if staged.is_symlink() or staged.exists():
            raise ValueError("Design staging target already exists")
        temporary.replace(staged)
        return staged
    finally:
        temporary.unlink(missing_ok=True)


def stage_identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def release_video_stage(call, staged, identity, delivery, digest):
    if not isinstance(delivery, dict) or delivery.get("status") != "completed":
        return
    resources = delivery.get("outputs", delivery.get("resources"))
    if not isinstance(resources, list) or len(resources) != 1:
        return
    resource = resources[0]
    if not isinstance(resource, dict) or resource.get("availability") != "available":
        return
    version = resource.get("versionId")
    if not isinstance(version, str) or not version:
        return
    try:
        output = call("get_output", versionId=version)
        if not isinstance(output, dict) or output.get("versionId") != version:
            return
        path = Path(output["path"])
        if (not path.is_absolute() or path.is_symlink() or not path.is_file()
                or not path.resolve(strict=True).is_relative_to(staged.parent) or path.samefile(staged)
                or path.stat().st_size != identity[2] or sha256(path) != digest):
            return
        if not staged.is_symlink() and stage_identity(staged) == identity:
            staged.unlink()
    except (OSError, IncompleteRead, RuntimeError, ValueError, TypeError, KeyError):
        # Delivery is already recorded. Keep the stage if read-back cannot prove independence.
        return


def deliver_video(job_id, project_id, composition_id, name, segment_id=None):
    if not 1 <= len(name.strip()) <= 200:
        raise ValueError("Design resource name must be 1–200 characters")
    job = directory(job_id)
    if segment_id is None:
        receipt = read_json(job / "artifact.json")
        if "segment_outputs" in receipt:
            raise ValueError("Select a verified segment_id from video_status")
        stem = "video"
    else:
        receipts = read_json(job / "segment-outputs.json")
        receipt = next((item for item in receipts if item["id"] == segment_id), None)
        if receipt is None:
            raise ValueError("Select a verified segment_id from video_status")
        stem = f"video-{receipt['id']}"
    video = job / f"{stem}.mp4"
    if video.stat().st_size != receipt["size_bytes"]:
        raise ValueError("Local video changed after checksum verification")
    if receipt["size_bytes"] > 50 * 1024 * 1024:
        raise ValueError(f"Design workspace-file delivery limit is 50 MiB. Original MP4: {video.resolve()}. "
                         "Use a smaller proxy or individual segments for canvas delivery.")
    request_key = f"{project_id}/{composition_id}"
    if segment_id is not None:
        request_key += f"/{segment_id}"
    request_id = f"{job_id}-{hash_bytes(request_key.encode()).hexdigest()[:16]}"
    binding = job / f"design-{request_id}.json"
    with controller.exclusive_file_lock(binding.with_suffix(".lock"), "This delivery is in progress"):
        prior = binding.exists()
        record = read_json(binding) if prior else {"project_id": project_id, "composition_id": composition_id, "name": name}
        if record["name"] != name:
            raise ValueError("An earlier request for this destination used a different resource name")
        digest = receipt["sha256"]
        if prior and sha256(video) != digest:
            raise ValueError("Local video changed after checksum verification")
        if "receipt" in record:
            previous_receipt = record["receipt"]
            delivery = previous_receipt.get("delivery") if isinstance(previous_receipt, dict) else None
            if not isinstance(delivery, dict) or delivery.get("status") != "unknown":
                return previous_receipt
        with DELIVERIES.delivery(project_id) as (call, project):
            root = Path(project["folderPath"]).resolve(strict=True)
            owned = record.get("stage")
            if owned:
                staged = Path(owned["path"])
                if staged.parent != root or not staged.name.startswith(f"H3-Colab-{request_id}-"):
                    raise ValueError("The Design workspace changed since this delivery was prepared")
            elif prior:
                suffix = f"-{segment_id}" if segment_id is not None else ""
                staged = root / f"H3-Colab-{job_id}{suffix}.mp4"
            else:
                staged = stage_video(video, root, request_id, digest)
                owned = record["stage"] = {"path": str(staged), "identity": stage_identity(staged)}
                try:
                    save(binding, record)
                except BaseException:
                    try:
                        if not staged.is_symlink() and stage_identity(staged) == owned["identity"]:
                            staged.unlink()
                    except OSError:
                        pass
                    raise
            if prior:
                if staged.is_symlink():
                    raise ValueError("Design staging target is a symlink")
                if not staged.exists():
                    stage_video(video, root, request_id, digest, staged)
                    if owned:
                        owned["identity"] = stage_identity(staged)
                        save(binding, record)
                elif not staged.is_file() or sha256(staged) != digest:
                    raise ValueError("Existing Design staging file has different content")
            delivered = call("deliver", requestId=request_id, sources=[{"path": str(staged)}],
                             output={"resources": [{"mode": "create", "name": name}],
                                     "composition": {"compositionId": composition_id,
                                                     "placements": [{"role": "成片"}]}})
            save(binding, {**record, "receipt": delivered})
            if owned and isinstance(delivered, dict):
                release_video_stage(call, staged, owned["identity"], delivered.get("delivery"), digest)
        return delivered


def _stage_local_asset(source_path, root, request_id, index, digest):
    suffix = _true_media_suffix(source_path)
    with tempfile.NamedTemporaryFile(dir=root, prefix=".minimax-asset-", delete=False) as output:
        temporary = Path(output.name)
    try:
        shutil.copyfile(source_path, temporary)
        if sha256(temporary) != digest:
            raise ValueError(f"Staged asset failed integrity verification: {source_path}")
        token = temporary.name.removeprefix(".minimax-asset-")
        staged = root / f"Asset-{request_id}-{index + 1}-{token}{suffix}"
        if staged.is_symlink() or staged.exists():
            raise ValueError("Design asset staging target already exists")
        temporary.replace(staged)
        return staged, stage_identity(staged), suffix
    finally:
        temporary.unlink(missing_ok=True)


def _release_asset_stages(call, staged_items, delivery):
    if not isinstance(delivery, dict) or delivery.get("status") != "completed":
        return
    resources = delivery.get("outputs", delivery.get("resources"))
    if not isinstance(resources, list) or len(resources) != len(staged_items):
        return
    for (staged, identity, digest), resource in zip(staged_items, resources):
        if not isinstance(resource, dict) or resource.get("availability") != "available":
            continue
        version = resource.get("versionId")
        if not isinstance(version, str) or not version:
            continue
        try:
            output = call("get_output", versionId=version)
            if not isinstance(output, dict) or output.get("versionId") != version:
                continue
            path = Path(output["path"])
            if (not path.is_absolute() or path.is_symlink() or not path.is_file()
                    or not path.resolve(strict=True).is_relative_to(staged.parent) or path.samefile(staged)
                    or path.stat().st_size != identity[2] or sha256(path) != digest):
                continue
            if not staged.is_symlink() and stage_identity(staged) == identity:
                staged.unlink()
        except (OSError, IncompleteRead, RuntimeError, ValueError, TypeError, KeyError):
            continue


def deliver_asset_to_design(project_id, paths, composition_id=None, composition_name=None,
                            role="参考图", names=None):
    """Import one or more local images/audio/videos into a Design project (auto-opening closed projects) and optional canvas."""
    if not _present_id(project_id):
        raise ValueError("Provide a Design project ID")
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or not paths or any(not isinstance(p, str) or not p.strip() for p in paths):
        raise ValueError("Provide one or more absolute local asset file paths")
    if composition_id is not None and not _present_id(composition_id):
        raise ValueError("composition_id must be a nonempty string")
    if composition_name is not None and not _present_id(composition_name):
        raise ValueError("composition_name must be a nonempty string")
    if composition_id and composition_name:
        raise ValueError("Provide either composition_id or composition_name, not both")
    if not _present_id(role):
        raise ValueError("role must be a nonempty string")
    if names is not None:
        if not isinstance(names, list) or len(names) != len(paths) or any(not _present_id(n) for n in names):
            raise ValueError("names must match the length of paths with nonempty strings")

    validated = []
    for idx, raw_path in enumerate(paths):
        path = Path(raw_path)
        if not path.is_absolute() or not path.is_file():
            raise ValueError(f"Asset path must be an existing absolute local file: {raw_path}")
        resolved = path.resolve(strict=True)
        suffix = _true_media_suffix(resolved)
        if suffix not in _DELIVERABLE_ASSET_TYPES:
            raise ValueError(f"Unsupported local asset type '{suffix}': {resolved}")
        size_bytes = resolved.stat().st_size
        if size_bytes <= 0:
            raise ValueError(f"Asset file is empty: {resolved}")
        if size_bytes > 50 * 1024 * 1024:
            raise ValueError(f"Design workspace-file delivery limit is 50 MiB: {resolved}")
        display_name = names[idx].strip() if names is not None else resolved.stem[:200]
        validated.append((resolved, display_name, sha256(resolved), suffix))

    target_comp_id = composition_id
    if target_comp_id is None and composition_name is not None:
        try:
            search = design_asset_search(project_id, text=composition_name.strip(), limit=20)
            items = search.get("items") if isinstance(search, dict) else None
            if isinstance(items, list):
                needle = composition_name.strip().casefold()
                for item in items:
                    if isinstance(item, dict) and str(item.get("name", "")).strip().casefold() == needle:
                        cid = item.get("id")
                        if _present_id(cid):
                            target_comp_id = cid
                            break
        except _DESIGN_READ_ERRORS:
            target_comp_id = None

    request_seed = json.dumps(
        [project_id, target_comp_id, composition_name, role, [(name, dig) for _, name, dig, _ in validated]],
        ensure_ascii=False,
    )
    request_id = "asset-" + hash_bytes(request_seed.encode()).hexdigest()[:24]

    with DELIVERIES.delivery(project_id) as (call, project):
        root = Path(project["folderPath"]).resolve(strict=True)
        staged_items = []
        sources_payload = []
        resources_payload = []
        placements_payload = []
        try:
            for idx, (resolved, display_name, digest, suffix) in enumerate(validated):
                staged, identity, actual_suffix = _stage_local_asset(resolved, root, request_id, idx, digest)
                staged_items.append((staged, identity, digest))
                key = f"asset_{idx + 1}"
                sources_payload.append({"key": key, "path": str(staged)})
                resources_payload.append({"key": key, "mode": "create", "name": display_name})
                placements_payload.append({"key": key, "role": role})
            output_spec = {"resources": resources_payload}
            if target_comp_id is not None:
                output_spec["composition"] = {"compositionId": target_comp_id, "placements": placements_payload}
            elif composition_name is not None:
                output_spec["composition"] = {"mode": "create", "name": composition_name.strip(),
                                              "placements": placements_payload}
            delivered = call("deliver", requestId=request_id, sources=sources_payload, output=output_spec)
            if isinstance(delivered, dict):
                _release_asset_stages(call, staged_items, delivered.get("delivery"))
        except BaseException:
            for staged, identity, _ in staged_items:
                try:
                    if not staged.is_symlink() and staged.exists() and stage_identity(staged) == identity:
                        staged.unlink()
                except OSError:
                    pass
            raise

    store_map = _store_version_files(str(root))
    delivery_obj = delivered.get("delivery") if isinstance(delivered, dict) else None
    outputs_list = (delivery_obj.get("outputs", delivery_obj.get("resources"))
                    if isinstance(delivery_obj, dict) else None) or []
    summary_items = []
    for idx, (resolved, display_name, digest, suffix) in enumerate(validated):
        out = outputs_list[idx] if idx < len(outputs_list) and isinstance(outputs_list[idx], dict) else {}
        ver_id = out.get("versionId")
        summary_items.append({
            "source_path": str(resolved),
            "name": display_name,
            "detected_suffix": suffix,
            "sha256": digest,
            "resourceId": out.get("resourceId"),
            "versionId": ver_id,
            "local_path": store_map.get(ver_id) if _present_id(ver_id) else None,
        })
    return {
        "project_id": project_id,
        "composition_id": (
            (delivery_obj.get("compositionId") if isinstance(delivery_obj, dict) else None)
            or target_comp_id
        ),
        "composition_name": composition_name,
        "request_id": request_id,
        "items": summary_items,
        "delivery": delivered,
    }
