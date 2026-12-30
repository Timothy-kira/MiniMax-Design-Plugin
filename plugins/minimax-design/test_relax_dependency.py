"""Exercise the Relax Agent installer through Design's dependency entry points."""
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

import relax_dependency as dependency
import server


PACKAGE_ROOT = "relax-agent/"
RUNTIME_FILES = (
    "agent_server.py",
    "kaggle_server.py",
    "colab_accounts.py",
    "colab_transport.py",
    "resource_pool.py",
    "stage_watch.py",
    "minimax_watch_event.py",
    "codex_chat_event.py",
    "antigravity_sidecar.py",
)


def package_files(version):
    manifest = json.dumps({"name": "relax-agent", "version": version})
    config = json.dumps({"mcpServers": {"relax-agent": {"command": "python"}}})
    files = {f"mcp/{name}": f"VERSION = {version!r}\n" for name in RUNTIME_FILES}
    return {
        **files,
        ".minimax-plugin/plugin.json": manifest,
        ".codex-plugin/plugin.json": manifest,
        ".claude-plugin/plugin.json": manifest,
        "servers.mcp.json": config,
        "mcp_config.json": config,
        "plugin.json": manifest,
    }


def write_package(path, version):
    for relative, contents in package_files(version).items():
        destination = path / relative
        destination.parent.mkdir(exist_ok=True, parents=True)
        destination.write_text(contents, encoding="utf-8")


def build_archive(version, extra_entries=None):
    data = BytesIO()
    with ZipFile(data, "w", compression=ZIP_DEFLATED) as archive:
        for path, contents in package_files(version).items():
            archive.writestr(PACKAGE_ROOT + path, contents)
        for name, contents in (extra_entries or {}).items():
            archive.writestr(name, contents)
    return data.getvalue()


def fetch_archive(monkeypatch, payload, *, digest=None):
    downloads = []

    def fetch():
        downloads.append(dependency.PACKAGE_URL)
        return payload

    monkeypatch.setattr(dependency, "PACKAGE_SHA256", digest or sha256(payload).hexdigest())
    monkeypatch.setattr(dependency, "_download_package", fetch)
    return downloads


@pytest.fixture
def mcode_profile(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.delenv("H3_COLAB_RELAX_MCP", raising=False)
    profile = home / ".minimax"
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(profile))
    monkeypatch.setenv("RELAX_AGENT_HOST", "minimax")
    return profile, profile / "plugins" / "relax-agent"


def call_tool(name, **arguments):
    return server.dispatch({"method": "tools/call", "params": {"name": name, "arguments": arguments}})


def test_dependency_probe_and_unapproved_setup_do_not_download(tmp_path, monkeypatch, mcode_profile):
    _, package = mcode_profile
    downloads = fetch_archive(monkeypatch, build_archive(dependency.REQUIRED_VERSION))

    status = call_tool("relax_dependency_status")["structuredContent"]
    result = call_tool("setup_relax_dependency")["structuredContent"]
    declined = call_tool("setup_relax_dependency", authorized=False)["structuredContent"]
    invalid = call_tool("setup_relax_dependency", authorized="true")

    assert status["status"] == result["status"] == declined["status"] == "needs_install"
    assert result["installed_version"] is None
    assert result["required_version"] == dependency.REQUIRED_VERSION
    assert invalid["structuredContent"]["installation_requires_authorization"] is True
    assert downloads == []
    assert not package.exists()
    assert list(tmp_path.iterdir()) == []


def test_explicit_approval_installs_the_pinned_package(monkeypatch, mcode_profile):
    _, package = mcode_profile
    downloads = fetch_archive(monkeypatch, build_archive(dependency.REQUIRED_VERSION))

    result = call_tool("setup_relax_dependency", authorized=True)["structuredContent"]

    assert result["action"] == "installed"
    assert result["status"] == "ready"
    assert result["installed_version"] == dependency.REQUIRED_VERSION
    assert downloads == [dependency.PACKAGE_URL]
    assert (package / "mcp/minimax_watch_event.py").is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows archive path limit")
def test_installs_and_cleans_up_long_package_paths(monkeypatch, mcode_profile):
    _, package = mcode_profile
    feature = Path("skills") / ("s" * 125) / "references" / ("r" * 100 + ".md")
    payload = build_archive(dependency.REQUIRED_VERSION, {PACKAGE_ROOT + feature.as_posix(): "Reference"})
    fetch_archive(monkeypatch, payload)

    result = dependency.setup_relax_dependency(authorized=True)

    assert result["status"] == "ready"
    assert len(str(package / feature)) > 260
    assert dependency._io_path(package / feature).read_text(encoding="utf-8") == "Reference"
    assert list(package.parent.glob(".relax-agent-stage-*")) == []


@pytest.mark.parametrize("version", [dependency.REQUIRED_VERSION, "99.0.1"])
def test_compatible_versions_are_reused_without_download_or_rewrite(monkeypatch, mcode_profile, version):
    profile, package = mcode_profile
    write_package(package, version)
    marker = package / "mcp/minimax_watch_event.py"
    original = marker.read_bytes()
    original_mtime = marker.stat().st_mtime_ns
    downloads = fetch_archive(monkeypatch, build_archive(dependency.REQUIRED_VERSION))

    result = dependency.setup_relax_dependency(host="minimax", minimax_data_dir=profile)

    assert result["installed_version"] == version
    assert result["status"] == "ready"
    assert downloads == []
    assert marker.read_bytes() == original
    assert marker.stat().st_mtime_ns == original_mtime


def test_an_existing_older_version_is_upgraded_without_fresh_install_consent(monkeypatch, mcode_profile):
    profile, package = mcode_profile
    write_package(package, "1.39.11")
    state = profile.parent / ".kaggle-agent" / "preserved-job.json"
    state.parent.mkdir()
    state.write_text("existing local job state", encoding="utf-8")
    downloads = fetch_archive(monkeypatch, build_archive(dependency.REQUIRED_VERSION))

    assert dependency.dependency_status(host="minimax", minimax_data_dir=profile)["status"] == "needs_upgrade"
    result = dependency.setup_relax_dependency(host="minimax", minimax_data_dir=profile)

    assert result["action"] == "upgraded"
    assert result["status"] == "ready"
    assert result["installed_version"] == dependency.REQUIRED_VERSION
    assert downloads == [dependency.PACKAGE_URL]
    assert state.read_text(encoding="utf-8") == "existing local job state"


def test_local_older_install_is_upgraded_even_with_a_newer_copy_in_another_host(monkeypatch, mcode_profile):
    profile, package = mcode_profile
    write_package(package, "1.39.11")
    other_host = profile.parent / ".gemini/config/plugins/relax-agent"
    write_package(other_host, "99.0.1")
    config = package / "servers.mcp.json"
    custom_config = b'{"mcpServers":{"relax-agent":{"command":"custom-python"}}}'
    config.write_bytes(custom_config)
    downloads = fetch_archive(monkeypatch, build_archive(dependency.REQUIRED_VERSION))

    status = dependency.dependency_status(host="minimax", minimax_data_dir=profile)
    assert status["status"] == "needs_upgrade"
    assert status["installed_version"] == "1.39.11"
    result = dependency.setup_relax_dependency(host="minimax", minimax_data_dir=profile)

    assert result["action"] == "upgraded"
    assert result["installed_version"] == dependency.REQUIRED_VERSION
    assert downloads == [dependency.PACKAGE_URL]
    assert config.read_bytes() == custom_config
    assert json.loads((other_host / "plugin.json").read_text(encoding="utf-8"))["version"] == "99.0.1"


@pytest.mark.parametrize("failure", ["hash", "traversal"])
def test_invalid_archive_keeps_the_installed_plugin(monkeypatch, mcode_profile, failure):
    profile, package = mcode_profile
    old_version = "1.39.11"
    write_package(package, old_version)
    manifest = package / ".minimax-plugin/plugin.json"
    original = manifest.read_bytes()
    malicious = {"relax-agent/../../escape.py": "unexpected payload"} if failure == "traversal" else {}
    payload = build_archive(dependency.REQUIRED_VERSION, malicious)
    fetch_archive(monkeypatch, payload, digest="0" * 64 if failure == "hash" else None)

    with pytest.raises((OSError, ValueError, RuntimeError)):
        dependency.setup_relax_dependency(host="minimax", minimax_data_dir=profile)

    assert manifest.read_bytes() == original
    assert not (profile.parent / "escape.py").exists()
    assert dependency.dependency_status(host="minimax", minimax_data_dir=profile)["installed_version"] == old_version
