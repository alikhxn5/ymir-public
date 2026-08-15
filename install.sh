#!/bin/bash
# install.sh — set up Ymir. Idempotent: safe to re-run any time.
#
# Creates .venv if missing, installs requirements, renders the launchd plists
# for this checkout, and generates config.json from config.example.json (with a
# fresh random web token) if it doesn't already exist. Never overwrites an
# existing config.json and never loads launchd services — that last step is
# deliberately manual (see next steps).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"

PY="$HERE/.venv/bin/python"

if [ ! -x "$PY" ]; then
  echo "• creating .venv (python3 -m venv .venv)…"
  python3 -m venv .venv
else
  echo "• .venv already exists — skipping"
fi

echo "• upgrading pip…"
"$PY" -m pip install --quiet --upgrade pip

echo "• installing requirements…"
"$PY" -m pip install --quiet -r requirements.txt

# The shell scripts derive the repo root from their own location, but a launchd
# plist can't — it needs literal absolute paths. Render them for THIS checkout
# from the tracked templates so a fresh install isn't dead on arrival.
echo "• rendering launchd plists for $HERE…"
bash "$HERE/scripts/render-plists.sh"

if [ ! -f "$HERE/config.json" ]; then
  echo "• generating config.json from config.example.json (fresh web token)…"
  "$PY" - <<'PYEOF'
import json, secrets

with open("config.example.json") as f:
    cfg = json.load(f)
cfg.setdefault("web", {})["token"] = secrets.token_hex(16)  # 32 hex chars
with open("config.json", "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
PYEOF
  chmod 600 "$HERE/config.json"
else
  echo "• config.json already exists — leaving it untouched"
fi

mkdir -p "$HERE/data" "$HERE/work"

echo
echo "• install complete. Next steps (manual, in order):"
echo
echo "  1. Run 'claude' once and sign in to the Claude Code account whose Max"
echo "     plan Ymir should use. Ymir is hard-locked to that CLI and does not"
echo "     need an Anthropic API key in config.json."
echo "     Then set imessage.chat_identifier in config.json to your self-chat id."
echo
echo "  2. Grant Full Disk Access (needed to read Messages' chat.db):"
echo "     System Settings > Privacy & Security > Full Disk Access"
echo "     add: $HERE/.venv/bin/python"
echo "     (re-grant after any 'brew upgrade python' — the watchdog will nag you)"
echo
echo "  3. Load the launchd agents when you're ready (the plists just rendered"
echo "     already point at $HERE):"
echo "       cp scripts/com.adept.ymir.plist scripts/com.adept.ymir.watchdog.plist scripts/com.adept.ymir.healthcheck.plist ~/Library/LaunchAgents/"
echo "       launchctl bootstrap \"gui/\$(id -u)\" ~/Library/LaunchAgents/com.adept.ymir.plist"
echo "       launchctl bootstrap \"gui/\$(id -u)\" ~/Library/LaunchAgents/com.adept.ymir.watchdog.plist"
echo "       launchctl bootstrap \"gui/\$(id -u)\" ~/Library/LaunchAgents/com.adept.ymir.healthcheck.plist"
echo
echo "  (this script does NOT load launchd services for you)"
echo
echo "  If you ever MOVE this repo, re-run ./install.sh (or just"
echo "  'bash scripts/render-plists.sh'), bootout all three loaded jobs, then"
echo "  re-copy and bootstrap all three plists. The copies in"
echo "  ~/Library/LaunchAgents keep the old path until they are reloaded."
