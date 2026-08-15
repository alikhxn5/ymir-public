#!/usr/bin/env bash
# Build the public tree from this repo.
#
# The public repo is a CURATED SUBSET published as a single commit, not this
# repo made visible. Two reasons it works that way:
#
#   1. History. 317 commits carry things that were correct at the time and are
#      not publishable now: real balances seeded into a plugin fixture, a phone
#      number in CLAUDE.md, a personal email in eleven commits. Rewriting all of
#      that across five branches, then deleting and recreating the GitHub repo
#      because force-pushed commits stay fetchable by SHA, is a lot of chances
#      to miss one. A fresh single commit has nothing behind it.
#   2. Some files should never ship regardless of history. Scripts that probe
#      the owner's own domain and two named machines, memos addressed to him by
#      name, and the served copy of his personal site are all working code and
#      honest documents. They are simply not part of what this project is.
#
# Nothing is deleted from this repo. The export is a copy.
#
# Usage:  bash scripts/export-public.sh [DEST]     (default: ../ymir-public)
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "${SELF_DIR}/.." && pwd)"
DEST="${1:-$(cd "${SRC}/.." && pwd)/ymir-public}"

# ---------------------------------------------------------------- exclusions
# scripts/public-exclude.txt is the single source of truth, shared with
# tests/test_publishable.py so the scan and the export cannot disagree about
# what "published" means.
EXCLUDE_FILE="${SRC}/scripts/public-exclude.txt"
[ -f "$EXCLUDE_FILE" ] || { echo "missing $EXCLUDE_FILE"; exit 1; }
EXCLUDE=()
while IFS= read -r line; do
  line="${line%%#*}"; line="${line%"${line##*[![:space:]]}"}"
  [ -n "$line" ] && EXCLUDE+=("$line")
done < "$EXCLUDE_FILE"

echo "source : $SRC"
echo "dest   : $DEST"
[ -e "$DEST" ] && { echo "refusing to overwrite existing $DEST"; exit 1; }

mkdir -p "$DEST"
# git ls-files is the source of truth: it is exactly the set publication
# exposes, so an untracked scratch file can never ride along.
kept=0; skipped=0
while IFS= read -r f; do
  drop=0
  for x in "${EXCLUDE[@]}"; do
    case "$f" in "$x"|"$x"/*) drop=1; break ;; esac
  done
  if [ "$drop" = 1 ]; then skipped=$((skipped+1)); continue; fi
  mkdir -p "$DEST/$(dirname "$f")"
  cp "$SRC/$f" "$DEST/$f"
  kept=$((kept+1))
done < <(cd "$SRC" && git ls-files)

echo "kept   : $kept files"
echo "skipped: $skipped files"
echo
echo "Next, in order, and do not skip the scan:"
echo "  cd $DEST"
echo "  YMIR_PUBLISHABLE_ROOT=$DEST bash $SRC/scripts/test.sh -p 'test_publishable.py'"
echo "  git init && git add -A && git commit -m 'Ymir: a self-hosted assistant daemon'"
echo "  gh repo create ymir-public --public --source=. --push"
