#!/bin/bash
# Install or reload the auto-restart watcher as a login service. Safe to re-run.
#   install.sh            install, or reload after editing auto_restart.py
#   install.sh --remove   stop it and remove the service (state and log are kept)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
LABEL=dev.livin.claude-auto-restart
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
STATE="$HOME/.local/state/claude-auto-restart"
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
for _ in 1 2 3 4 5 6 7 8 9 10; do          # bootout returns before the old job is gone
  launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || break
  sleep 0.5
done
if [ "${1:-}" = "--remove" ]; then
  rm -f "$PLIST" "$HOME/.local/bin/claude-auto-restart"
  echo "Removed. State and log stay in $STATE"
  exit 0
fi

mkdir -p "$STATE" "$HOME/Library/LaunchAgents" "$HOME/.local/bin"
chmod +x "$HERE/auto_restart.py"
ln -sf "$HERE/auto_restart.py" "$HOME/.local/bin/claude-auto-restart"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<!--
  Restarts stale Claude Code sessions in Herdr tabs (new version, account switch, usage limit).
  Written by $HERE/install.sh: edit that, not this file.
-->
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>$LABEL</string>
	<key>ProgramArguments</key>
	<array>
		<string>/usr/bin/python3</string>
		<string>$HERE/auto_restart.py</string>
		<string>run</string>
	</array>
	<key>EnvironmentVariables</key>
	<dict>
		<key>PATH</key>
		<string>$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
	</dict>
	<key>RunAtLoad</key>
	<true/>
	<key>KeepAlive</key>
	<true/>
	<key>ThrottleInterval</key>
	<integer>30</integer>
	<key>StandardOutPath</key>
	<string>$STATE/launchd.log</string>
	<key>StandardErrorPath</key>
	<string>$STATE/launchd.log</string>
</dict>
</plist>
EOF
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed. Log: $STATE/log   Pause: touch $STATE/disabled   Check: claude-auto-restart status"
