#!/usr/bin/env sh
# Cross-platform macOS (Intel / Apple Silicon) & Linux zero-CLT bootstrap installer.
# Installs standalone uv (no Xcode Command Line Tools or GUI required) and runs install.py
# with uv's standalone managed Python 3.12 so Apple's /usr/bin/python3 stub is never needed.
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

UV_BIN="$(find_uv || true)"
if [ -z "$UV_BIN" ]; then
    echo "[minimax-design] uv not found; installing standalone uv (no Xcode Command Line Tools or GUI required)..." >&2
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | sh
    elif command -v wget >/dev/null 2>&1; then
        wget -qO- https://astral.sh/uv/install.sh | sh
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

echo "[minimax-design] Using uv: $UV_BIN" >&2
exec "$UV_BIN" run --no-project --python 3.12 python -X utf8 -B "$SCRIPT_DIR/install.py" "$@"
