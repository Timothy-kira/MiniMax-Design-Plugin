"""Expose the local Design MCP to a Doubao Work STDIO connector."""
from contextlib import ExitStack
from http.client import IncompleteRead
import json
import os
import sys
import threading

from design_bridge import connect
from runtime_lifecycle import trim_process_memory


GLOBAL_TOOLS = {"list_projects", "create_project", "open_project"}
PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
DEFAULT_IDLE_RELEASE_SECONDS = 180.0


def _idle_release_seconds():
    raw = os.environ.get("MINIMAX_DESIGN_IDLE_RELEASE_SECONDS", str(DEFAULT_IDLE_RELEASE_SECONDS)).strip()
    try:
        value = float(raw)
        return value if value > 0 else 0.0
    except ValueError:
        return DEFAULT_IDLE_RELEASE_SECONDS


def _is_project_not_open_reply(reply):
    if not isinstance(reply, dict):
        return False
    text = json.dumps(reply, ensure_ascii=False).lower()
    return ("project_not_open" in text or "project is not open" in text
            or "no open project" in text or "no active project" in text)


def rpc_error(code, message):
    return {"error": {"code": code, "message": message}}


def failed(reply):
    return "error" in reply or reply["result"].get("isError", False)


def project_schema(tool):
    if tool["name"] in GLOBAL_TOOLS:
        return tool
    schema = tool["inputSchema"]
    project = {"type": "string", "minLength": 1,
               "description": "The intended Design project ID from list_projects or create_project."}
    properties = {**schema.get("properties", {}), "projectId": project}
    return {**tool, "inputSchema": {**schema, "properties": properties,
                                    "required": [*schema.get("required", []), "projectId"]}}


class DesignConnector:
    """Run one native session per process and serialize selection with tool calls."""

    def __init__(self, *, idle_timeout=None):
        self.session = ExitStack()
        self.forward = self.initialization = None
        self.project = None
        self.projects_listed = False
        self._lock = threading.RLock()
        self._idle_timeout = _idle_release_seconds() if idle_timeout is None else float(idle_timeout)
        self._idle_timer = None

    def _cancel_idle_timer(self):
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _arm_idle_timer(self):
        self._cancel_idle_timer()
        if self._idle_timeout <= 0 or self.forward is None:
            return
        timer = threading.Timer(self._idle_timeout, self._on_idle_timeout)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _on_idle_timeout(self):
        with self._lock:
            self._idle_timer = None
            if self.forward is not None:
                self.close()
                trim_process_memory()

    def close(self):
        with self._lock:
            self._cancel_idle_timer()
            self.forward = self.initialization = self.project = None
            self.projects_listed = False
            self.session.close()

    def call(self, params):
        raw_arguments = params.get("arguments")
        name, arguments = params.get("name"), ({} if raw_arguments is None else raw_arguments)
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return rpc_error(-32602, "Provide a tool name and an arguments object.")

        project = arguments.get("projectId")
        if name not in {"list_projects", "create_project"} and (
                not isinstance(project, str) or not project.strip()):
            return rpc_error(-32602, "Provide the intended projectId from list_projects or create_project.")

        normalized = {**params, "arguments": arguments}
        if name == "list_projects" or not self.projects_listed:
            lookup = normalized if name == "list_projects" else {"name": "list_projects", "arguments": {}}
            reply = self.forward("tools/call", lookup)
            if not failed(reply):
                self.projects_listed = True
            if name == "list_projects" or failed(reply):
                return reply

        if name in {"open_project", "create_project"}:
            self.project = None
            reply = self.forward("tools/call", normalized)
            if name == "open_project" and not failed(reply):
                self.project = project
            return reply

        if self.project != project:
            self.project = None
            selection = self.forward("tools/call", {"name": "open_project",
                                                    "arguments": {"projectId": project}})
            if failed(selection):
                return selection
            self.project = project

        native_arguments = {key: value for key, value in arguments.items() if key != "projectId"}
        reply = self.forward("tools/call", {**params, "arguments": native_arguments})
        if failed(reply) and _is_project_not_open_reply(reply):
            self.project = None
            listed = self.forward("tools/call", {"name": "list_projects", "arguments": {}})
            if failed(listed):
                return listed
            selection = self.forward("tools/call", {"name": "open_project",
                                                    "arguments": {"projectId": project}})
            if failed(selection):
                return selection
            self.project = project
            return self.forward("tools/call", {**params, "arguments": native_arguments})
        return reply

    def handle(self, method, params=None):
        with self._lock:
            self._cancel_idle_timer()
            try:
                if method == "ping":
                    return {"result": {}}
                if method not in {"initialize", "tools/list", "tools/call"}:
                    return rpc_error(-32601, f"Unknown method: {method}")
                if params is None:
                    params = {}
                if not isinstance(params, dict):
                    return rpc_error(-32602, "MCP params must be an object.")

                read_only = (method in {"initialize", "tools/list"}
                             or (method == "tools/call" and params.get("name") == "list_projects"))
                for attempt in range(2):
                    reused = self.forward is not None
                    try:
                        if self.forward is None:
                            self.initialization, self.forward = self.session.enter_context(connect(timeout=45, raw=True))
                        if method == "initialize":
                            requested = params.get("protocolVersion")
                            version = (requested if isinstance(requested, str) and requested in PROTOCOL_VERSIONS
                                       else self.initialization["protocolVersion"])
                            instructions = self.initialization.get("instructions", "")
                            return {"result": {**self.initialization, "protocolVersion": version,
                                               "capabilities": {"tools": {"listChanged": False}},
                                               "instructions": instructions + "\nPass projectId explicitly to each "
                                               "project tool. This connector selects the project for that tool call."}}
                        if method == "tools/call":
                            return self.call(params)
                        reply = self.forward(method, params)
                        if "result" in reply:
                            result = reply["result"]
                            reply["result"] = {**result, "tools": [project_schema(tool) for tool in result["tools"]]}
                        return reply
                    except (OSError, RuntimeError, IncompleteRead, ValueError) as error:
                        # An interrupted tool might already have committed. Close the native
                        # session so the next explicit call can reconnect without replaying it.
                        self.close()
                        if attempt == 0 and reused and read_only and isinstance(error, (OSError, IncompleteRead)):
                            continue
                        return rpc_error(-32000, f"MiniMax Design connection failed: {error}")
            finally:
                self._arm_idle_timer()


def main():
    connector = DesignConnector()
    try:
        for line in sys.stdin.buffer:
            request_id = None
            try:
                packet = json.loads(line)
            except ValueError:
                reply = rpc_error(-32700, "Invalid JSON.")
            else:
                if not isinstance(packet, dict) or not isinstance(packet.get("method"), str):
                    reply = rpc_error(-32600, "Invalid MCP request.")
                elif "id" not in packet:
                    continue
                else:
                    request_id = packet["id"]
                    raw_params = packet.get("params")
                    reply = connector.handle(packet["method"], {} if raw_params is None else raw_params)
            result = {**reply, "jsonrpc": "2.0", "id": request_id}
            sys.stdout.buffer.write(json.dumps(result, ensure_ascii=True).encode() + b"\n")
            sys.stdout.buffer.flush()
    finally:
        connector.close()


if __name__ == "__main__":
    main()
