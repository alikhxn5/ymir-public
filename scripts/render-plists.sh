#!/usr/bin/env bash
# render-plists.sh — write the launchd plists for THIS checkout.
#
# A plist cannot derive its own location the way a shell script can: launchd
# needs absolute paths in ProgramArguments, WorkingDirectory and the log paths.
# So the repo tracks templates (scripts/*.plist.template) with a __YMIR_DIR__
# placeholder, and this script renders them next to the templates with the real
# path substituted. The rendered scripts/*.plist are gitignored, which keeps one
# machine's home directory out of tracked source.
#
# Idempotent: same checkout in, byte-identical plists out. install.sh runs it;
# run it again by hand after MOVING the repo, then bootout the old jobs before
# re-copying and bootstrapping the rendered plists.
#
# Usage:
#   bash scripts/render-plists.sh
#   YMIR_DIR=/some/other/checkout bash scripts/render-plists.sh   # override

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR="${YMIR_DIR:-$(cd "$HERE/.." && pwd)}"

xml_escape() {
  # A plist is XML: & < > in a path would produce an unparsable file, and
  # launchd fails silently on one. Rare in practice, cheap to be correct.
  local s="$1"
  s="${s//&/&amp;}"
  s="${s//</&lt;}"
  s="${s//>/&gt;}"
  printf '%s' "$s"
}

DIR_XML="$(xml_escape "$DIR")"
# Some jobs reference files that live outside the checkout: the tunnel connector
# reads its ingress config from ~/.cloudflared, next to the login cert and the
# credentials, which is where cloudflared itself puts things. launchd will not
# expand ~ or $HOME in a plist string, so the home directory has to be baked in
# at render time exactly like the repo path is.
#
# Not plain "$HOME": tests/test_plist_templates.py renders with a deliberately
# scrubbed environment (PATH and YMIR_DIR only) so a render cannot depend on
# whatever the developer's shell happens to export, and under `set -u` a bare
# $HOME there is an unbound-variable abort that takes every template with it.
# Tilde expansion against the username reads the password database instead, so
# it answers with HOME unset and agrees with it when set.
HOME_DIR="${YMIR_HOME:-${HOME:-}}"
if [ -z "$HOME_DIR" ]; then
  eval "HOME_DIR=~$(id -un)"
fi
HOME_XML="$(xml_escape "$HOME_DIR")"
rendered=0

shopt -s nullglob
for tpl in "$HERE"/*.plist.template; do
  out="${tpl%.template}"
  skip=0
  # Pure-bash substitution: no sed, so a path containing / or & is not a
  # delimiter or a backreference. The template's own "<!-- TEMPLATE. … -->"
  # banner is dropped, so the rendered plist is exactly the plist launchd
  # wants and nothing else.
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      '<!-- TEMPLATE.'*) skip=1 ;;
    esac
    if [ "$skip" = 1 ]; then
      case "$line" in *'-->'*) skip=0 ;; esac
      continue
    fi
    line="${line//__YMIR_DIR__/$DIR_XML}"
    printf '%s\n' "${line//__YMIR_HOME__/$HOME_XML}"
  done < "$tpl" > "$out.tmp.$$"
  mv -f "$out.tmp.$$" "$out"
  echo "  rendered $(basename "$out")"
  rendered=$((rendered + 1))
done
shopt -u nullglob

if [ "$rendered" -eq 0 ]; then
  echo "render-plists: no *.plist.template found in $HERE" >&2
  exit 1
fi

echo "  repo root: $DIR"
