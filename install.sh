#!/usr/bin/env bash
# Installs the bot for the current user (no root). Safe to run again after moving the folder.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || { echo "Python 3.12 or newer is needed."; exit 1; }
UNITS="$HOME/.config/systemd/user"; BIN="$HOME/.local/bin"; APPS="$HOME/.local/share/applications"
mkdir -p "$UNITS" "$BIN" "$APPS" "$HOME/.config/deal-watcher"
for u in "$DIR"/systemd/*.service; do sed "s#@DIR@#$DIR#g" "$u" > "$UNITS/$(basename "$u")"; done
install -m 755 "$DIR/bin/popups" "$DIR/bin/deal-hunter" "$BIN/"
if [ ! -f "$DIR/local.toml" ]; then
  topic="deal-hunter-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
  printf 'ntfy_topic = "%s"\n\n[watch_topics]\n' "$topic" > "$DIR/local.toml"; chmod 600 "$DIR/local.toml"
  echo "Phone alerts: subscribe to $topic in the ntfy app."
fi
entry() { printf '[Desktop Entry]\nType=Application\nName=%s\nExec=%s\nIcon=%s\nTerminal=false\nCategories=Utility;\n' "$2" "$3" "$4" > "$APPS/$1.desktop"; }
entry deal-hunter "Deal Hunter" "$BIN/deal-hunter" "$DIR/icon.svg"
entry bot-popups-off "Bot popups: turn OFF" "$BIN/popups off" notifications-disabled-symbolic
entry bot-popups-on "Bot popups: turn ON" "$BIN/popups on" notifications-symbolic
[ -n "${NO_START:-}" ] || { systemctl --user daemon-reload; systemctl --user enable --now deal-watcher.service; echo "Running. Open \"Deal Hunter\" from the app menu to change what it looks for."; }
