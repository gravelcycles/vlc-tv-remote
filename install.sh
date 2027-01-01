#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="$HOME/.local/share/tv-remote"
PLIST_DIR="$HOME/Library/LaunchAgents"
LABEL="com.local.tv-remote"
PAD_LABEL="com.local.tv-remote-pad"
PLIST_PATH="$PLIST_DIR/$LABEL.plist"
PAD_PLIST_PATH="$PLIST_DIR/$PAD_LABEL.plist"
LOG_PATH="$HOME/Library/Logs/tv-remote.log"
PAD_LOG_PATH="$HOME/Library/Logs/tv-remote-pad.log"
PAD_BIN="$INSTALL_DIR/tv-remote-pad"
PAD_HASH_FILE="$INSTALL_DIR/pad.c.sha256"
UID_NUM="$(id -u)"

mkdir -p "$INSTALL_DIR" "$PLIST_DIR" "$HOME/Library/Logs"

cp "$SCRIPT_DIR/server.py" "$INSTALL_DIR/server.py"
cp "$SCRIPT_DIR/index.html" "$INSTALL_DIR/index.html"
cp "$SCRIPT_DIR/uninstall.sh" "$INSTALL_DIR/uninstall.sh"
chmod +x "$INSTALL_DIR/server.py" "$INSTALL_DIR/uninstall.sh"

# Compile dedicated mouse-only helper ONLY when pad.c changes so macOS
# Accessibility permission stays valid across server.py / index.html updates.
if [[ -f "$SCRIPT_DIR/pad.c" ]] && command -v clang >/dev/null 2>&1; then
  NEW_HASH="$(shasum -a 256 "$SCRIPT_DIR/pad.c" | awk '{print $1}')"
  OLD_HASH="$(cat "$PAD_HASH_FILE" 2>/dev/null || true)"
  if [[ ! -x "$PAD_BIN" || "$NEW_HASH" != "$OLD_HASH" ]]; then
    echo "Compiling tv-remote-pad helper..."
    clang -O2 -Wall -Wextra \
      -framework CoreGraphics -framework ApplicationServices \
      "$SCRIPT_DIR/pad.c" -o "$PAD_BIN"
    chmod 755 "$PAD_BIN"
    codesign --force --sign - --identifier "$PAD_LABEL" "$PAD_BIN" >/dev/null 2>&1 || true
    printf '%s\n' "$NEW_HASH" > "$PAD_HASH_FILE"
  fi
fi

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>

  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>$INSTALL_DIR/server.py</string>
  </array>

  <key>WorkingDirectory</key>
  <string>$INSTALL_DIR</string>

  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>

  <key>RunAtLoad</key>
  <true/>

  <key>KeepAlive</key>
  <true/>

  <key>StandardOutPath</key>
  <string>$LOG_PATH</string>

  <key>StandardErrorPath</key>
  <string>$LOG_PATH</string>
</dict>
</plist>
EOF

reload_agent() {
  local lbl="$1"
  local plist="$2"
  launchctl bootout "gui/$UID_NUM/$lbl" 2>/dev/null || true
  for _ in {1..20}; do
    launchctl print "gui/$UID_NUM/$lbl" >/dev/null 2>&1 || break
    sleep 0.1
  done
  launchctl bootstrap "gui/$UID_NUM" "$plist"
  launchctl kickstart -k "gui/$UID_NUM/$lbl"
}

reload_agent "$LABEL" "$PLIST_PATH"

if [[ -x "$PAD_BIN" ]]; then
  cat > "$PAD_PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$PAD_LABEL</string>

  <key>ProgramArguments</key>
  <array>
    <string>$PAD_BIN</string>
  </array>

  <key>RunAtLoad</key>
  <true/>

  <key>KeepAlive</key>
  <true/>

  <key>StandardOutPath</key>
  <string>$PAD_LOG_PATH</string>

  <key>StandardErrorPath</key>
  <string>$PAD_LOG_PATH</string>
</dict>
</plist>
EOF
  reload_agent "$PAD_LABEL" "$PAD_PLIST_PATH"
fi

echo "Installed and started $LABEL"
echo "  App files:  $INSTALL_DIR"
echo "  Pad helper: $PAD_BIN"
echo "  Log:        $LOG_PATH"
