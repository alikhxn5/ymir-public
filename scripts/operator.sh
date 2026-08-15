#!/usr/bin/env bash
# operator.sh — parallel-development harness for Ymir.
#
# Runs independent workstreams in SEPARATE git worktrees: each gets its own
# isolated working directory and branch (no interference), a symlinked .venv,
# and a copied config.json so tests run without touching the live tree. Pair
# each worktree with its own fresh-context Claude Code agent to get true
# parallel development — different flows, isolated workspaces, no shared state.
#
# Usage:
#   scripts/operator.sh new   <name>          create worktree ../ymir-worktrees/<name> on branch feat/<name>
#   scripts/operator.sh list                  show all worktrees + their branch/status
#   scripts/operator.sh status <name>         git status + last commit for one worktree
#   scripts/operator.sh land  <name>          merge feat/<name> into main (fast-forward if possible), keep worktree
#   scripts/operator.sh rm    <name>          remove the worktree (branch is kept unless --force-branch)
#
# Convention: one worktree == one workstream == one agent == one branch.
# The agent is launched separately (Claude Code Agent tool / `claude` in the
# worktree dir); this script only manages the isolated workspaces.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WT_ROOT="$(dirname "$REPO")/ymir-worktrees"
cd "$REPO"

die() { echo "operator: $*" >&2; exit 1; }

_provision() {
  # symlink the venv (agents must never build their own) and copy the live
  # config so offline tests + discovery work; both are gitignored.
  local dir="$1"
  [ -e "$dir/.venv" ] || ln -sfn "$REPO/.venv" "$dir/.venv"
  [ -f "$REPO/config.json" ] && [ ! -f "$dir/config.json" ] && cp "$REPO/config.json" "$dir/config.json"
  return 0
}

cmd_new() {
  local name="${1:?usage: operator.sh new <name>}"
  local dir="$WT_ROOT/$name" branch="feat/$name"
  [ -e "$dir" ] && die "worktree already exists: $dir"
  mkdir -p "$WT_ROOT"
  if git show-ref --verify --quiet "refs/heads/$branch"; then
    git worktree add "$dir" "$branch"
  else
    git worktree add "$dir" -b "$branch"
  fi
  _provision "$dir"
  echo "ready: $dir  (branch $branch)"
  echo "launch an agent with cwd=$dir for an isolated, fresh-context workstream."
}

cmd_list() {
  git worktree list
}

cmd_status() {
  local name="${1:?usage: operator.sh status <name>}"
  local dir="$WT_ROOT/$name"
  [ -d "$dir" ] || die "no such worktree: $dir"
  echo "== $name =="
  git -C "$dir" log --oneline -1
  git -C "$dir" status --short
}

cmd_land() {
  local name="${1:?usage: operator.sh land <name>}"
  local branch="feat/$name"
  git show-ref --verify --quiet "refs/heads/$branch" || die "no branch $branch"
  echo "merging $branch into main..."
  git merge --no-ff "$branch" -m "Merge $branch into main"
  echo "landed $branch."
}

cmd_rm() {
  local name="${1:?usage: operator.sh rm <name>}"
  local dir="$WT_ROOT/$name"
  git worktree remove ${2:+"$2"} "$dir" && echo "removed $dir (branch feat/$name kept)"
}

case "${1:-}" in
  new)    shift; cmd_new "$@" ;;
  list)   shift; cmd_list "$@" ;;
  status) shift; cmd_status "$@" ;;
  land)   shift; cmd_land "$@" ;;
  rm)     shift; cmd_rm "$@" ;;
  *) die "usage: operator.sh {new|list|status|land|rm} [name]" ;;
esac
