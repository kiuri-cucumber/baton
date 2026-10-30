#!/usr/bin/env bash
set -euo pipefail

SOURCE_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)"
BIN_DIR="${BATON_BIN_DIR:-$HOME/.local/bin}"
CLAUDE_DIR="${BATON_CLAUDE_DIR:-$HOME/.claude}"
CODEX_DIR="${BATON_CODEX_DIR:-$HOME/.codex}"
OPENCODE_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
UNINSTALL=0

case "${1:-}" in
    '') ;;
    --uninstall) UNINSTALL=1 ;;
    --help|-h) echo "Usage: install.sh [--uninstall]"; exit 0 ;;
    *) echo "Usage: install.sh [--uninstall]" >&2; exit 1 ;;
esac
if [ "$#" -gt 1 ]; then
    echo "Usage: install.sh [--uninstall]" >&2
    exit 1
fi

owns_link() {
    [ -L "$1" ] || return 1
    local target
    target="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1")"
    case "$target" in
        "$SOURCE_DIR"/*) return 0 ;;
        *) return 1 ;;
    esac
}

manage_link() {
    local source="$1" destination="$2"
    if [ "$UNINSTALL" = 1 ]; then
        if owns_link "$destination"; then
            rm "$destination"
            echo "Removed $destination"
        else
            echo "Kept $destination (not a baton-owned symlink)"
        fi
    elif [ ! -e "$source" ]; then
        echo "Skipped $source (source missing)"
    elif { [ -e "$destination" ] || [ -L "$destination" ]; } && ! owns_link "$destination"; then
        echo "$destination: skipped (exists)"
    else
        mkdir -p "$(dirname -- "$destination")"
        ln -sfn "$source" "$destination"
        echo "Linked $destination -> $source"
    fi
}

manage_link "$SOURCE_DIR/baton" "$BIN_DIR/baton"
if [ -d "$CLAUDE_DIR" ] || [ "$UNINSTALL" = 1 ]; then
    manage_link "$SOURCE_DIR/skills/claude" "$CLAUDE_DIR/skills/baton"
else
    echo "Skipped $CLAUDE_DIR (directory missing)"
fi
if [ -d "$CODEX_DIR" ] || [ "$UNINSTALL" = 1 ]; then
    manage_link "$SOURCE_DIR/skills/codex" "$CODEX_DIR/skills/baton"
else
    echo "Skipped $CODEX_DIR (directory missing)"
fi
if [ -d "$OPENCODE_DIR" ] || [ "$UNINSTALL" = 1 ]; then
    manage_link "$SOURCE_DIR/skills/opencode" "$OPENCODE_DIR/skills/baton"
else
    echo "Skipped $OPENCODE_DIR (directory missing)"
fi
