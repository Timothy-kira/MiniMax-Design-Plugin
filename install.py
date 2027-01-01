"""Select the local platform's uv launcher and install this local Codex plugin."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys


MARKETPLACE = "minimax-design-local"
PLUGIN_ID = f"minimax-design@{MARKETPLACE}"


def codex_launcher():
    command = "uvw" if os.name == "nt" else "uv"
    found = shutil.which(command)
    if found is not None:
        if sys.platform == "darwin":
            return str(Path(found).resolve())
        return command
    if os.name != "nt":
        for candidate in (
            Path.home() / ".local/bin/uv",
            Path.home() / ".cargo/bin/uv",
            Path("/opt/homebrew/bin/uv"),
            Path("/usr/local/bin/uv"),
        ):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        raise SystemExit(
            "uv was not found on PATH or in ~/.local/bin. On macOS (no Xcode Command Line Tools needed) "
            "or Linux, run 'sh install.sh' or install uv first: curl -LsSf https://astral.sh/uv/install.sh | sh"
        )
    raise SystemExit(f"Install uv with the '{command}' launcher available on PATH, or run '.\\install.ps1'.")


def ensure_platform_mcp_args(entry):
    """On macOS, force uv to use standalone managed Python so Apple's /usr/bin/python3 CLT stub is never triggered."""
    if sys.platform != "darwin":
        return False
    args = entry.get("args")
    if not isinstance(args, list) or not args or args[0] != "run":
        return False
    if "--python-preference" in args:
        return False
    insert_at = (args.index("--no-project") + 1) if "--no-project" in args else 1
    entry["args"] = [*args[:insert_at], "--python-preference", "only-managed", *args[insert_at:]]
    return True


def marketplace_source(*, optional=False):
    try:
        output = subprocess.run(["codex", "plugin", "marketplace", "list"], capture_output=True,
                                encoding="utf-8", check=True).stdout
    except FileNotFoundError as error:
        if optional:
            return None, False
        raise SystemExit(
            "The 'codex' CLI was not found on PATH. Install Codex CLI first, or pass --all-hosts / --doubao-work / --doubao-plugin-zip."
        ) from error
    entry = next((line for line in output.splitlines() if line.startswith(MARKETPLACE + " ")), "")
    return (Path(entry.split(maxsplit=1)[1].strip()).resolve() if entry else None), True


def activate_codex(root, registered, *, quiet=False):
    stdout = subprocess.PIPE if quiet else None
    if registered is None:
        subprocess.run(["codex", "plugin", "marketplace", "add", str(root)], check=True, stdout=stdout)
    subprocess.run(["codex", "plugin", "add", PLUGIN_ID, "--json"], check=True, stdout=stdout)


def ensure_cross_device_asr_cuda_runtime(*, dry_run=False):
    """Auto-provision CUDA 12 cuBLAS/cuDNN wheels on Windows/Linux x86_64 NVIDIA hosts when ctranslate2 lacks them.

    Skipped cleanly in 0ms on macOS/Apple Silicon, ARM, CPU-only, AMD/Intel-only, or offline machines.
    Writes status only to stderr so `install.py` stdout remains pure JSON.
    """
    if dry_run or sys.platform not in {"win32", "linux"}:
        return
    if platform.machine().lower() not in {"amd64", "x86_64"}:
        return
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() <= 0:
            return
    except Exception:
        return
    def _has_spec(pkg_name):
        try:
            return importlib.util.find_spec(pkg_name) is not None
        except (ImportError, ValueError):
            return False

    has_cublas = _has_spec("nvidia.cublas")
    if has_cublas:
        return
    uv_bin = shutil.which("uv")
    cmd = (
        [uv_bin, "pip", "install", "--quiet", "--python", sys.executable, "nvidia-cublas-cu12"]
        if uv_bin
        else [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "nvidia-cublas-cu12"]
    )
    try:
        popen_kw = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            popen_kw["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
        else:
            popen_kw["start_new_session"] = True
        subprocess.Popen(cmd, **popen_kw)
    except Exception:
        pass


def dependency_setup(root, args):
    module_root = str(root / "plugins/minimax-design")

    def setup(host, minimax_data_dir=None, *, inspect_only=False):
        target = {"host": host, "minimax_data_dir": minimax_data_dir}
        sys.path.insert(0, module_root)
        try:
            from relax_dependency import dependency_status, setup_relax_dependency

            if args.dry_run or inspect_only:
                return dependency_status(**target)
            try:
                return setup_relax_dependency(authorized=args.authorize_relax, **target)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                return {**dependency_status(**target), "setup_error": str(error)}
        finally:
            sys.path.remove(module_root)

    return setup


def main():
    parser = argparse.ArgumentParser(description="Install MiniMax Design locally.")
    parser.add_argument("--all-hosts", action="store_true",
                        help="Update Codex, Antigravity, MiniMax Code and any configured additional hosts")
    parser.add_argument("--doubao-work", nargs="?", const="", metavar="SKILLS_DIR",
                        help="Install/update Doubao Work local runtime and build its personal plugin ZIP "
                             "(optional legacy SKILLS_DIR also syncs .user_skills)")
    parser.add_argument("--doubao-plugin-zip", nargs="?", const="", metavar="OUTPUT_ZIP",
                        help="Build and validate the Doubao Work personal plugin ZIP only (default: ./minimax-design-doubao-plugin-v<version>.zip)")
    parser.add_argument("--verify-doubao-skills", action="store_true",
                        help="Read-only report of Doubao Cloud duplicate skills, local .user_skills state and Doubao SDK log counts")
    parser.add_argument("--previous", type=Path, action="append", default=[], metavar="PACKAGE_ROOT",
                        help="Provide a previous unpacked release when its baseline is not cached")
    parser.add_argument("--parallel-launcher", type=Path, metavar="CMD",
                        help="Register an existing MiniMax Parallel launcher for this and future updates")
    parser.add_argument("--dry-run", action="store_true", help="Report changes without installing them")
    parser.add_argument("--authorize-relax", action="store_true",
                        help="Authorize a first-time Relax Agent download and installation for the selected hosts")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    if args.doubao_plugin_zip is not None:
        if args.all_hosts or args.doubao_work is not None or args.parallel_launcher:
            parser.error("--doubao-plugin-zip cannot be combined with host installation flags")
        from doubao_plugin_zip import build_doubao_plugin_zip_bytes, validate_doubao_plugin_zip_bytes, write_doubao_plugin_zip
        from install_hosts import PLUGIN, read_package, version

        release_files = read_package(root / PLUGIN)
        ver = version(release_files)
        target = Path(args.doubao_plugin_zip) if args.doubao_plugin_zip else Path.cwd() / f"minimax-design-doubao-plugin-v{ver}.zip"
        if args.dry_run:
            summary = validate_doubao_plugin_zip_bytes(build_doubao_plugin_zip_bytes(root, release_files, require_icon=True))
            print(json.dumps({"dry_run": True, "version": ver, "path": str(target.resolve()), **summary}, ensure_ascii=False, indent=2))
        else:
            summary = write_doubao_plugin_zip(root, target, release_files, require_icon=True)
            print(json.dumps({"version": ver, **summary}, ensure_ascii=False, indent=2))
        return
    if args.verify_doubao_skills:
        if args.doubao_plugin_zip is not None or args.all_hosts or args.doubao_work is not None or args.parallel_launcher:
            parser.error("--verify-doubao-skills cannot be combined with installation flags")
        from install_hosts import verify_doubao_skills

        print(json.dumps(verify_doubao_skills(root), ensure_ascii=False, indent=2))
        return
    include_standard_hosts = args.all_hosts or args.doubao_work is None
    command = codex_launcher() if include_standard_hosts else ("uvw" if os.name == "nt" else "uv")
    if include_standard_hosts:
        registered, codex_available = marketplace_source(optional=bool(args.all_hosts))
    else:
        registered, codex_available = None, False
    if args.all_hosts or args.doubao_work is not None:
        if args.parallel_launcher and not args.all_hosts:
            parser.error("--parallel-launcher requires --all-hosts")
        from install_hosts import deploy

        ensure_cross_device_asr_cuda_runtime(dry_run=args.dry_run)
        deploy(root, registered, command, args, lambda path, existing: activate_codex(path, existing, quiet=True),
               setup_dependency=dependency_setup(root, args),
               doubao_skills=Path(args.doubao_work) if args.doubao_work else None,
               doubao_only=not args.all_hosts,
               codex_available=codex_available)
        return
    if args.previous or args.parallel_launcher:
        parser.error("--previous requires --all-hosts or --doubao-work; --parallel-launcher requires --all-hosts")
    if registered is not None and registered != root:
        raise SystemExit(f"Marketplace {MARKETPLACE} is already configured at {registered}. "
                         "Use --all-hosts to update that source from a release.")
    manifest = root / "plugins/minimax-design/.mcp.json"
    config = json.loads(manifest.read_text(encoding="utf-8"))
    if args.dry_run:
        print(f"Codex would install {PLUGIN_ID} from {root} using {command}.")
        print(json.dumps({"relax_dependency": dependency_setup(root, args)("codex")}, ensure_ascii=False))
        return
    changed = False
    for srv_name in ("minimax-design", "minimax-design-compute"):
        srv = config.get("mcpServers", {}).get(srv_name)
        if not isinstance(srv, dict) or "command" not in srv:
            continue
        if ensure_platform_mcp_args(srv):
            changed = True
        if srv["command"] != command:
            srv["command"] = command
            changed = True
    if changed:
        manifest.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    ensure_cross_device_asr_cuda_runtime(dry_run=args.dry_run)
    activate_codex(root, registered)
    print(json.dumps({"relax_dependency": dependency_setup(root, args)("codex")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
