#!/usr/bin/env sh
# Cross-platform macOS (Intel / Apple Silicon) & Linux zero-CLT out-of-the-box installer.
# Works in headless shells with NO Xcode Command Line Tools, NO GUI, NO preinstalled Python,
# NO git, and NO uv: downloads standalone uv (with GitHub release tarball fallback) and runs
# install.py strictly via uv's standalone managed Python 3.12 (--python-preference only-managed)
# so Apple's /usr/bin/python3 and /usr/bin/git CLT stubs are never invoked.
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

find_uv() {
    if command -v uv >/dev/null 2>&1; then
        command -v uv
        return 0
    fi
    for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" "/opt/homebrew/bin/uv" "/usr/local/bin/uv"; do
        if [ -x "$candidate" ]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

install_uv_tarball_fallback() {
    os="$(uname -s)"
    arch="$(uname -m)"
    case "${os}:${arch}" in
        Darwin:arm64|Darwin:aarch64) target="aarch64-apple-darwin" ;;
        Darwin:x86_64) target="x86_64-apple-darwin" ;;
        Linux:x86_64) target="x86_64-unknown-linux-gnu" ;;
        Linux:aarch64|Linux:arm64) target="aarch64-unknown-linux-gnu" ;;
        *)
            echo "[minimax-design] Unsupported platform for tarball fallback: ${os} ${arch}" >&2
            return 1
            ;;
    esac
    url="https://github.com/astral-sh/uv/releases/latest/download/uv-${target}.tar.gz"
    tmp_dir="$(mktemp -d)"
    trap 'rm -rf "$tmp_dir"' EXIT INT TERM
    echo "[minimax-design] Falling back to standalone uv archive: $url" >&2
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf --retry 3 "$url" -o "$tmp_dir/uv.tar.gz"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$tmp_dir/uv.tar.gz" "$url"
    else
        return 1
    fi
    tar -xzf "$tmp_dir/uv.tar.gz" -C "$tmp_dir"
    mkdir -p "$HOME/.local/bin"
    uv_extracted="$(find "$tmp_dir" -type f -name uv | head -n 1 || true)"
    if [ -z "$uv_extracted" ]; then
        return 1
    fi
    cp "$uv_extracted" "$HOME/.local/bin/uv"
    chmod +x "$HOME/.local/bin/uv"
    uvx_extracted="$(find "$tmp_dir" -type f -name uvx | head -n 1 || true)"
    if [ -n "$uvx_extracted" ]; then
        cp "$uvx_extracted" "$HOME/.local/bin/uvx"
        chmod +x "$HOME/.local/bin/uvx"
    fi
    rm -rf "$tmp_dir"
    trap - EXIT INT TERM
    return 0
}

UV_BIN="$(find_uv || true)"
if [ -z "$UV_BIN" ]; then
    echo "[minimax-design] uv not found; installing standalone uv (no Xcode CLT or GUI required)..." >&2
    if command -v curl >/dev/null 2>&1; then
        (curl -LsSf https://astral.sh/uv/install.sh | sh) || install_uv_tarball_fallback
    elif command -v wget >/dev/null 2>&1; then
        (wget -qO- https://astral.sh/uv/install.sh | sh) || install_uv_tarball_fallback
    else
        echo "[minimax-design] Error: neither curl nor wget is available to download uv." >&2
        exit 1
    fi
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
    UV_BIN="$(find_uv || true)"
    if [ -z "$UV_BIN" ]; then
        echo "[minimax-design] Error: uv installation finished but binary was not found in PATH or ~/.local/bin." >&2
        exit 1
    fi
fi

echo "[minimax-design] Using uv: $UV_BIN (managed standalone Python 3.12, zero CLT)" >&2
export UV_PYTHON_PREFERENCE="only-managed"
exec "$UV_BIN" run --no-project --python 3.12 --python-preference only-managed python -X utf8 -B "$SCRIPT_DIR/install.py" "$@"
