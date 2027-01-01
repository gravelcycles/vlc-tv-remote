#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="$HOME/.local/share/tv-remote"
PLIST_DIR="$HOME/Library/LaunchAgents"
LABEL="com.local.tv-remote"
PLIST_PATH="$PLIST_DIR/$LABEL.plist"
LOG_PATH="$HOME/Library/Logs/tv-remote.log"
UID_NUM="$(id -u)"

mkdir -p "$INSTALL_DIR" "$PLIST_DIR" "$HOME/Library/Logs"

cp "$SCRIPT_DIR/server.py" "$INSTALL_DIR/server.py"
cp "$SCRIPT_DIR/index.html" "$INSTALL_DIR/index.html"
cp "$SCRIPT_DIR/uninstall.sh" "$INSTALL_DIR/uninstall.sh"
chmod +x "$INSTALL_DIR/server.py" "$INSTALL_DIR/uninstall.sh"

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

# Unload any previous instance cleanly, wait for it to finish, then load
launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
for _ in {1..20}; do
  launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || break
  sleep 0.1
done
launchctl bootstrap "gui/$UID_NUM" "$PLIST_PATH"
launchctl kickstart -k "gui/$UID_NUM/$LABEL"

echo "Installed and started $LABEL"
echo "  App files:  $INSTALL_DIR"
echo "  Plist:      $PLIST_PATH"
echo "  Log:        $LOG_PATH"
