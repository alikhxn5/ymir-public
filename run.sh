#!/bin/bash
# run.sh — launchd entrypoint for Ymir.
#
# Wraps the daemon in `caffeinate` so the Mac won't idle-sleep while Ymir is
# running. The sleep assertion lives exactly as long as this process: stop or
# unload Ymir and normal sleep resumes.
#   -i: prevent idle system sleep (works on battery too)
#   -s: prevent system sleep on AC
#   -m: prevent disk idle sleep
#
# `exec` replaces this shell so launchd supervises the python process directly
# (signals, KeepAlive, exit status all apply to the daemon, not a wrapper).
# `-u` keeps stdout/stderr unbuffered so data/launchd.log is live.
set -eu

# Repo root is derived from THIS FILE's own location, so the daemon starts from
# wherever the checkout sits — never from $PWD (launchd sets its own) and never
# from a hardcoded home directory (that made a fresh install dead on arrival).
# Same idiom as scripts/selfupdate.sh and scripts/operator.sh.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

# launchd gives us a minimal PATH. Ymir shells out to the `claude` CLI (Max
# plan) and Homebrew tools (ffmpeg, yt-dlp, cliclick), so put their locations
# on PATH explicitly or those features fail with "not found".
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

exec /usr/bin/caffeinate -i -s -m "$DIR/.venv/bin/python" -u -m ymir.main
