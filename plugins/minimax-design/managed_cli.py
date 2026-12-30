"""Launch the official Colab CLI with isolated credentials and bounded execution."""
from functools import partial
from importlib.metadata import PackageNotFoundError
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from urllib.request import urlopen

BASELINE = "0.8.0"
VERSION = re.compile(r"\d+\.\d+\.\d+")
EXEC_PRELUDE = "import os; os.makedirs('/content', exist_ok=True); os.chdir('/content')"
PRE_SCRIPT_EXIT_CODE = 75
PRE_SCRIPT_MARKER = "H3_COLAB_EXEC_BEFORE_SCRIPT: websocket_unavailable"
POLL_SCRIPT = "# MiniMax detached log observer\n"
POLL_STAGE = "H3_COLAB_POLL_STAGE "


class PreludeWebsocketUnavailable(RuntimeError):
    """The official exec command has yet to submit the caller's script."""


def install_exec_compat(timeout_seconds, *, poll_stage=None):
    """Harden the known Jupyter client pair in this disposable CLI child."""
    from importlib.metadata import version

    try:
        if (version("google-colab-cli"), version("jupyter-kernel-client")) not in {
            ("0.8.0", "0.9.0"), ("0.8.1", "0.9.0"),
        }:
            return False
    except PackageNotFoundError:
        return False

    import websocket
    from colab_cli.runtime import ColabRuntime
    from jupyter_kernel_client import wsclient

    client_type = wsclient.KernelWebSocketClient
    start_channels = client_type.start_channels
    run_websocket = client_type._run_websocket
    execute_code = ColabRuntime.execute_code
    connect_deadline = time.monotonic() + timeout_seconds - 6

    def start_with_handshake(client, *args, **kwargs):
        # The manager has already completed REST startup. Only extend the
        # readiness wait, ending early if the websocket listener has exited.
        deadline = min(connect_deadline, time.monotonic() + 60)
        if poll_stage:
            poll_stage("websocket_handshake")
        ready = client.connection_ready
        original_wait = ready.wait

        def wait_for_open(timeout):
            while client.connection_thread.is_alive():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or original_wait(min(0.1, remaining)):
                    break
            return ready.is_set()

        ready.wait = wait_for_open
        try:
            start_channels(client, *args, **kwargs)
        finally:
            del ready.wait

    def run_with_ping_timeout(client):
        socket = client.kernel_socket
        if socket is not None and client.ping_interval:
            socket.run_forever = partial(socket.run_forever, ping_timeout=min(20, client.ping_interval / 2))
        run_websocket(client)

    def execute_with_prelude_cleanup(runtime, code, *args, **kwargs):
        if runtime._kernel_client is not None or code != EXEC_PRELUDE:
            if poll_stage and code.startswith(POLL_SCRIPT):
                poll_stage("awaiting_remote_observer")
            return execute_code(runtime, code, *args, **kwargs)
        try:
            # Let the official CLI persist any newly allocated kernel ID first.
            # After this check, this invocation can submit only the CLI prelude.
            if poll_stage:
                poll_stage("kernel_startup")
            client = runtime.kernel_client._manager.client
            if not client.connection_ready.is_set():
                raise PreludeWebsocketUnavailable()
            if poll_stage:
                # This observer reads only absolute paths. Reuse the connected kernel;
                # the official CLI's /content chdir would be a redundant remote round trip.
                return []
            return execute_code(runtime, code, *args, **kwargs)
        except Exception as error:
            disconnected = (isinstance(error, (PreludeWebsocketUnavailable, websocket.WebSocketConnectionClosedException))
                            or (type(error) is RuntimeError and str(error) == "Connection was lost."))
            # Stop local channels only. The VM and kernel belong to the job.
            if disconnected and runtime._kernel_client is not None:
                runtime._kernel_client._manager.client.timeout = 1
            runtime.stop()
            if disconnected:
                raise PreludeWebsocketUnavailable() from error
            raise

    # In 0.9.0 this module's Thread constructs only the websocket listener.
    wsclient.Thread = partial(wsclient.Thread, daemon=True)
    client_type.start_channels = start_with_handshake
    client_type._run_websocket = run_with_ping_timeout
    ColabRuntime.execute_code = execute_with_prelude_cleanup
    return True


def _silence_colab_update_check():
    """Avoid redundant PyPI update checks on every disposable Colab CLI exec/poll invocation."""
    try:
        from colab_cli import config as cli_config
        for attr in ("check_for_updates", "maybe_check_for_updates", "notify_update"):
            if callable(getattr(cli_config, attr, None)):
                setattr(cli_config, attr, lambda *a, **kw: None)
    except Exception:
        pass
    try:
        from colab_cli import update_check as cli_update
        for attr in ("check_for_updates", "maybe_check_for_updates", "notify_update", "run_update_check"):
            if callable(getattr(cli_update, attr, None)):
                setattr(cli_update, attr, lambda *a, **kw: None)
    except Exception:
        pass


def wsl_exec(timeout_seconds, executable, args):
    from importlib.metadata import distribution

    cli = Path(executable).resolve()
    python = cli.with_name("python")
    if not python.is_file() or not (cli.parent.parent / "pyvenv.cfg").is_file():
        os.execv(executable, [executable, *args])
    if Path(sys.executable) != python:
        os.execv(str(python), [str(python), "-I", "-B", "-u", str(Path(__file__).resolve()),
                             "--wsl-exec", str(timeout_seconds), executable, *args])
    package = distribution("google-colab-cli")
    script = next(iter(package.entry_points.select(group="console_scripts", name="colab")), None)
    if (not cli.is_file()
            or not Path(package.locate_file("")).resolve().is_relative_to(Path(sys.prefix).resolve())
            or not script or script.value != "colab_cli.cli:main"):
        raise ValueError("The WSL venv must contain the official Colab CLI entry point")
    install_exec_compat(timeout_seconds)
    _silence_colab_update_check()
    sys.argv[:] = [executable, *args]
    try:
        return script.load()()
    except PreludeWebsocketUnavailable:
        print(PRE_SCRIPT_MARKER, file=sys.stderr, flush=True)
        return PRE_SCRIPT_EXIT_CODE


def wsl_exec_supported(profile):
    path = PurePosixPath(profile.get("executable") or "")
    return (profile["transport"] == "wsl" and not profile.get("network_route_spec")
            and path.is_absolute() and path.name == "colab" and path.parent.name == "bin")


def configured(legacy, profile):
    if wsl_exec_supported(profile) and callable(getattr(legacy, "_run_process", None)):
        return WSLExecCLI(legacy)
    return legacy


class WSLExecCLI:
    def __init__(self, legacy):
        self.legacy = legacy

    def run_colab(self, account, argv, timeout_seconds=60, stdin=None, on_output=None, allocation_id=None):
        if not argv or argv[0] != "exec" or allocation_id is not None:
            options = {"timeout_seconds": timeout_seconds, "stdin": stdin, "on_output": on_output}
            if allocation_id is not None:
                options["allocation_id"] = allocation_id
            return self.legacy.run_colab(account, argv, **options)
        profile = self.legacy.colab_accounts.resolve(account)
        if not wsl_exec_supported(profile):
            return self.legacy.run_colab(account, argv, timeout_seconds=timeout_seconds,
                                         stdin=stdin, on_output=on_output)
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 86400:
            raise ValueError("Colab CLI timeout must be an integer from 1 to 86400 seconds")
        if stdin is not None and (not isinstance(stdin, str) or len(stdin.encode()) > self.legacy.MAX_STDIN_BYTES):
            raise ValueError("Remote stdin must be text within the fixed 16 MiB bound")
        arguments = self.legacy._validate_argv(profile, argv, stdin)
        command, env = self.legacy.build_process(profile, arguments)
        if not self.legacy._credential_present(profile) or not profile.get("verified_email"):
            return {"exit_code": 78, "stdout": "", "stderr": "Exec requires the verified Colab ADC profile"}

        executable = profile["executable"]
        position = command.index(executable, command.index("--exec") + 1)
        command[position:position] = [
            "python3", "-I", "-B", "-u",
            self.legacy.target_path(profile, str(Path(__file__).resolve())),
            "--wsl-exec", str(timeout_seconds),
        ]
        return self.legacy._run_process(profile, arguments, command, env, timeout_seconds, stdin, on_output)


def latest():
    try:
        with urlopen("https://pypi.org/pypi/google-colab-cli/json", timeout=5) as response:
            version = json.load(response)["info"]["version"]
        return version if VERSION.fullmatch(version) else None
    except (OSError, ValueError, KeyError):
        return None


def prefix(version, poll_timeout=None):
    if not VERSION.fullmatch(version):
        raise ValueError("Invalid official CLI version")
    # Never use Windows GUI-subsystem 'uvw' here: inside CREATE_NO_WINDOW nested child processes,
    # uvw detaches standard handles and returns empty stdout/stderr (breaking colab whoami/version).
    launcher = "uv"
    command = ["colab"] if poll_timeout is None else [
        "python", "-I", "-B", "-u", "-X", "utf8", str(Path(__file__).resolve()),
        "--pinned-poll", str(poll_timeout), version,
    ]
    return [launcher, "run", "--isolated", "--no-project", "--no-python-downloads",
            "--with", "google-colab-cli==" + version, *command]


def installed_python():
    """Find the dedicated official uv tool environment, including custom UV_TOOL_DIR locations."""
    try:
        result = subprocess.run(["uv", "tool", "dir"], capture_output=True, text=True, encoding="utf-8",
                                timeout=3, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if result.returncode or not result.stdout.strip():
            return None
        directory = Path(result.stdout.strip())
        if directory.is_absolute():
            executable = directory / "google-colab-cli" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            if executable.is_file():
                return str(executable)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass
    return None


def run_installed(version, args, poll_timeout=None, *, pinned=False):
    # Resolve the entry point inside the interpreter that will run it, even if uv replaced
    # the tool environment after the plan was bound. Fall back only before invoking a command.
    from importlib.metadata import distribution

    started = time.monotonic()
    def stage(name):
        print(f"{POLL_STAGE}{name} {time.monotonic() - started:.3f}", file=sys.stderr, flush=True)

    if poll_timeout is not None:
        stage("cli_start")
    entry = None
    try:
        package = distribution("google-colab-cli")
        if package.version == version:
            script = next(iter(package.entry_points.select(group="console_scripts", name="colab")), None)
            if script:
                entry = script.load()
    except (ImportError, AttributeError, ValueError, OSError):
        pass
    if entry is None:
        # A pinned observer already runs inside the requested uv environment.
        # If its entry metadata is broken, surface the setup failure without replay.
        if pinned:
            raise RuntimeError("Could not load the pinned official Colab CLI entry point")
        # Parent NativeCLI already spawned this process with CREATE_NO_WINDOW and captured pipes.
        # Passing CREATE_NO_WINDOW again here drops inherited stdout/stderr pipes in nested uv on Windows.
        return subprocess.call(prefix(version, poll_timeout) + args)
    sys.argv[:] = ["colab", *args]
    _silence_colab_update_check()
    if poll_timeout is not None and install_exec_compat(poll_timeout, poll_stage=stage):
        try:
            return entry()
        except PreludeWebsocketUnavailable:
            print(PRE_SCRIPT_MARKER, file=sys.stderr, flush=True)
            return PRE_SCRIPT_EXIT_CODE
    return entry()


def supports(profile):
    return (not profile.get("network_route_spec") and bool(shutil.which("uv"))
            and Path(profile.get("credential_file") or "/missing").is_file())


class NativeCLI:
    def __init__(self, root, profile, version, legacy):
        self.root = root / "cli-sessions" / profile["id"]
        self.profile = profile
        self.version = version
        self.legacy = legacy
        self.tool_python = installed_python()

    def run_colab(self, account, argv, timeout_seconds=60, stdin=None, on_output=None):
        if account != self.profile["name"]:
            raise ValueError("Managed Colab transport is bound to one account")
        self.root.mkdir(parents=True, exist_ok=True)
        if argv[0] == "drivemount" and len(argv) == 4 and argv[1] == "-s" and argv[3] == "/content/drive":
            if not re.fullmatch(r"h3-[a-f0-9]{24}-[0-9]+", argv[2]) or stdin:
                raise ValueError("Drive mounting requires the exact owned MiniMax Design session")
            args = argv
        else:
            args = self.legacy._validate_argv({**self.profile, "transport": "native"}, argv, stdin)
        observer = argv[0] == "exec" and stdin and stdin.startswith(POLL_SCRIPT)
        fallback = prefix(self.version, timeout_seconds if observer else None)
        command_args = ["--auth", "adc", "--config", str(self.root / "sessions.json"), *args]
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("GOOGLE_", "GCLOUD_", "CLOUDSDK_"))}
        env.update(GOOGLE_APPLICATION_CREDENTIALS=self.profile["credential_file"], PYTHONIOENCODING="utf-8",
                   PYTHONUNBUFFERED="1", NO_COLOR="1")
        def launch(command):
            return subprocess.Popen(command + command_args, env=env,
                                    stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name != "nt",
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)

        if self.tool_python:
            try:
                mode = ["--native-poll", str(timeout_seconds)] if observer else []
                process = launch([self.tool_python, "-I", "-B", "-u", "-X", "utf8", str(Path(__file__).resolve()),
                                  *mode, self.version])
            except OSError:
                self.tool_python = None
                process = launch(fallback)
        else:
            process = launch(fallback)
        buffers = {"stdout": "", "stderr": ""}
        failures = []

        def reader(key):
            def emit(value):
                buffers[key] = (buffers[key] + value)[-262144:]
                if on_output:
                    on_output(value)
            redactor = self.legacy._LineRedactor(emit, whoami=argv[0] == "whoami" and key == "stdout")
            try:
                with getattr(process, key) as stream:
                    while chunk := stream.read1(4096):
                        redactor.feed(chunk)
                redactor.feed(b"", final=True)
            except Exception:
                failures.append(key)

        def writer():
            try:
                with process.stdin:
                    process.stdin.write(stdin.encode("utf-8"))
            except OSError:
                pass

        readers = [threading.Thread(target=reader, args=(key,), daemon=True) for key in buffers]
        for task in readers:
            task.start()
        if stdin is not None:
            threading.Thread(target=writer, daemon=True).start()
        try:
            code = process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                try:
                    subprocess.run(["taskkill.exe", "/F", "/T", "/PID", str(process.pid)], check=False,
                                   stdin=subprocess.DEVNULL, capture_output=True,
                                   timeout=8, creationflags=subprocess.CREATE_NO_WINDOW)
                except (OSError, subprocess.TimeoutExpired):
                    process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait(timeout=8)
            code = 124
        for task in readers:
            task.join(timeout=2)
        if failures or any(task.is_alive() for task in readers):
            if code == 0:
                code = 70
        return {"exit_code": code, **buffers}


if __name__ == "__main__":
    if sys.argv[1] == "--wsl-exec":
        sys.exit(wsl_exec(int(sys.argv[2]), sys.argv[3], sys.argv[4:]))
    if sys.argv[1] in {"--native-poll", "--pinned-poll"}:
        sys.exit(run_installed(sys.argv[3], sys.argv[4:], int(sys.argv[2]), pinned=sys.argv[1] == "--pinned-poll"))
    sys.exit(run_installed(sys.argv[1], sys.argv[2:]))
