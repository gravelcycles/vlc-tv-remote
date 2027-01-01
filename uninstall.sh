#!/bin/zsh
set -euo pipefail

LABEL="com.local.tv-remote"
PAD_LABEL="com.local.tv-remote-pad"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
PAD_PLIST_PATH="$HOME/Library/LaunchAgents/$PAD_LABEL.plist"
INSTALL_DIR="$HOME/.local/share/tv-remote"
UID_NUM="$(id -u)"

launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
launchctl bootout "gui/$UID_NUM/$PAD_LABEL" 2>/dev/null || true
rm -f "$PLIST_PATH" "$PAD_PLIST_PATH" "$HOME/.config/tv-remote/pad.sock"
rm -rf "$INSTALL_DIR"

echo "Stopped and removed $LABEL and $PAD_LABEL"
