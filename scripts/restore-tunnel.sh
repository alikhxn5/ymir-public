#!/usr/bin/env bash
# restore-tunnel.sh — point ymir.ilovemcars.com at THIS machine's Ymir.
#
# WHY THIS EXISTS (2026-08-10)
# ----------------------------
# The tunnel that serves ymir.ilovemcars.com runs on the Mac Studio, which is
# behind FileVault with no auto-login and has been unreachable since 2026-08-05.
# The hostname still resolves and Cloudflare Access still guards it, so the DNS
# record and the Access application are both intact; what is missing is only an
# origin. This script supplies one from the MacBook.
#
# It reuses the EXISTING `ymir-guest` tunnel rather than creating a new one.
# That is the whole point: creating a second tunnel would mean repointing DNS,
# and the Access application is bound to that hostname. Re-pointing it is how
# you end up with the owner API answering 200 to the open internet because the
# Access app got orphaned. Reusing the tunnel touches neither.
#
# Requires `cloudflared tunnel login` to have been run first (it needs a browser
# and is therefore the owner's step, not this script's).
#
# Usage:
#   cloudflared tunnel login          # once, interactive, opens a browser
#   bash scripts/restore-tunnel.sh    # everything else
#   bash scripts/restore-tunnel.sh --status
#   bash scripts/restore-tunnel.sh --stop
#
# THE SAFETY GATE
# ---------------
# ymir.ilovemcars.com serves the OWNER surface: the full Ymir API, no token, no
# per-request auth. Cloudflare Access is the only thing between it and the
# internet. So this script verifies the hostname answers 302 (redirect to the
# Access login) after the tunnel comes up, and TEARS THE TUNNEL DOWN if it
# answers 200. A 200 means Access is not in front of it, and an exposed owner
# API is far worse than a hostname that stays down while the owner is away.
# `scripts/studio_watch.py` calls the same 200 an EMERGENCY; this script simply
# refuses to be the thing that causes it.

set -euo pipefail

TUNNEL_NAME="ymir-guest"
HOSTNAME_YMIR="ymir.ilovemcars.com"
CF_DIR="$HOME/.cloudflared"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR="$(cd "$HERE/.." && pwd)"
CONFIG="$CF_DIR/ymir-macbook.yml"
LABEL="com.adept.ymir.tunnel"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
CLOUDFLARED="${CLOUDFLARED:-$(command -v cloudflared || echo /opt/homebrew/bin/cloudflared)}"

say() { printf '  %s\n' "$*"; }
die() { printf '\n  STOP: %s\n' "$*" >&2; exit 1; }

# The origin cloudflared should forward to. Read from config.json rather than
# hardcoded: web.host is the Tailscale address on this machine, not loopback,
# and a hardcoded 127.0.0.1 here would forward to a port nothing is listening
# on while every local check still passed. That exact mistake was live in
# watchdog.sh until today.
#
# The config path is passed in as argv[1]. An earlier version derived it from
# __file__, which is not defined when python reads the program from stdin, so
# it raised NameError, hit a bare `except Exception`, and returned the DEFAULT
# 127.0.0.1:8787 — a plausible-looking answer that was wrong on this machine,
# where Ymir binds the Tailscale address and nothing listens on loopback. The
# tunnel would have served 502s. No fallback here now: if config.json cannot be
# read, that is fatal, because every value this function could invent is a
# guess about where to send the owner's traffic.
origin_url() {
  "$DIR/.venv/bin/python" -c '
import json, sys
w = json.load(open(sys.argv[1])).get("web", {})
host, port = w.get("host") or "127.0.0.1", w.get("port", 8787)
# 0.0.0.0 and :: are BINDS, not destinations. cloudflared has to dial something.
if host in ("0.0.0.0", "::"):
    host = "127.0.0.1"
print("http://%s:%s" % (host, port))
' "$DIR/config.json"
}

status_code() { curl -s -o /dev/null -m 15 -w '%{http_code}' "https://$HOSTNAME_YMIR/" || echo 000; }

stop_tunnel() {
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  say "tunnel service stopped and unloaded"
}

case "${1:-}" in
  --stop)
    stop_tunnel
    # Removing the config is what tells offbox_watch.sh the job is gone ON
    # PURPOSE. Leaving it in place would make the watcher report a stopped
    # tunnel as a failure every five minutes for as long as the Studio is
    # serving the hostname perfectly well, which is how an owner is trained to
    # ignore a watchdog. The credentials stay: they are what makes bringing it
    # back a single command instead of another browser login.
    rm -f "$CONFIG"
    say "removed $CONFIG, so the watcher knows this Mac is no longer the origin"
    say "ymir.ilovemcars.com now has no origin from this Mac."
    say "credentials kept — re-run this script to bring it back, no login needed."
    exit 0
    ;;
  --status)
    say "service:  $(launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | awk '/state = /{print $3; exit}' || echo 'not loaded')"
    say "hostname: https://$HOSTNAME_YMIR/ -> $(status_code)"
    # Assigned first rather than interpolated straight into say. Inside
    # `say "$(origin_url)"` the failure of origin_url is discarded by the
    # command substitution, so a config.json that cannot be parsed printed a
    # blank origin under a zero exit — a status report that looked fine while
    # being unable to say where traffic goes.
    if origin="$(origin_url 2>&1)"; then
      say "origin:   $origin"
    else
      say "origin:   CANNOT BE DETERMINED"
      say "          $DIR/config.json could not be read:"
      say "          $(printf '%s' "$origin" | tail -1)"
    fi
    [ -f "$CF_DIR/$TUNNEL_NAME.json" ] && say "creds:    present" || say "creds:    MISSING"
    [ -f "$CONFIG" ] && say "claimed:  yes, this Mac is the declared origin" \
                     || say "claimed:  no, this Mac is not the declared origin"
    # Non-zero when the origin is unknown, so a cron or a caller that only reads
    # the exit code is not told everything is fine.
    [ -n "${origin:-}" ] && [ "${origin#http}" != "$origin" ]
    exit $?
    ;;
esac

# ---------------------------------------------------------------- preflight --
say "preflight"

[ -x "$CLOUDFLARED" ] || die "cloudflared not installed. brew install cloudflared"

if [ ! -f "$CF_DIR/cert.pem" ]; then
  die "not logged in to Cloudflare.

  Run this yourself first — it opens a browser and needs you to pick the
  ilovemcars.com zone:

      cloudflared tunnel login

  Then run this script again. The login writes $CF_DIR/cert.pem,
  which is what lets this script fetch the existing tunnel's credentials
  without creating a new tunnel or touching DNS."
fi

ORIGIN="$(origin_url)"
say "origin will be $ORIGIN"

code="$(curl -s -o /dev/null -m 8 -w '%{http_code}' "$ORIGIN/" || echo 000)"
[ "$code" = "200" ] || die "Ymir is not answering at $ORIGIN (got $code).
  Start the daemon before exposing the hostname — a tunnel to a dead origin
  serves 502s to a hostname that is currently honestly reporting 530."
say "local Ymir answering 200"

# ------------------------------------------------------- tunnel credentials --
say ""
say "fetching credentials for the existing '$TUNNEL_NAME' tunnel"

if [ ! -f "$CF_DIR/$TUNNEL_NAME.json" ]; then
  "$CLOUDFLARED" tunnel token --cred-file "$CF_DIR/$TUNNEL_NAME.json" "$TUNNEL_NAME" \
    || die "could not fetch credentials for '$TUNNEL_NAME'.
  Check the tunnel still exists:  cloudflared tunnel list"
  chmod 600 "$CF_DIR/$TUNNEL_NAME.json"
  say "credentials written to $CF_DIR/$TUNNEL_NAME.json (chmod 600)"
else
  say "credentials already present"
fi

TUNNEL_ID="$("$DIR/.venv/bin/python" -c "
import json,sys
print(json.load(open('$CF_DIR/$TUNNEL_NAME.json')).get('TunnelID',''))
")"
[ -n "$TUNNEL_ID" ] || die "credentials file has no TunnelID"
say "tunnel id $TUNNEL_ID"

# -------------------------------------------------------------- ingress cfg --
# Only ymir.ilovemcars.com is routed. The Studio's config also served
# chat.ilovemcars.com (the GUEST surface), and that one must never forward
# here: guest links device-bind on first open against the token database of
# whichever machine answers, so serving guests from the MacBook while their
# bindings live on the Studio would lock them out, and only a token rotation
# frees them. Guest CHAT comes back when the Studio does; until then the
# hostname is parked on a synthetic 404 (see the rule below for why 404).
cat > "$CONFIG" <<YAML
# Written by scripts/restore-tunnel.sh on the MacBook. Not the Studio's config.
# The Studio keeps its own ~/.cloudflared/ymir-guest.yml, which also serves
# chat.ilovemcars.com; this one routes ONLY the owner hostname and parks the
# guest hostname on a synthetic 404.
tunnel: $TUNNEL_ID
credentials-file: $CF_DIR/$TUNNEL_NAME.json
originRequest:
  connectTimeout: 10s
  noHappyEyeballs: true

ingress:
  - hostname: $HOSTNAME_YMIR
    service: $ORIGIN
  # The guest surface, parked, never forwarded (device-binding, see above).
  # 404 and not the 503 catch-all, on the owner's call (2026-08-12): the
  # healthy guest service answers 404 at / by design — only /g/<token> and
  # /gapi/* routes exist — so a synthetic 404 is the one parked response that
  # looks identical to a live root instead of a bare error page. De-indexing
  # is no loss on a hostname that never wanted crawlers, and the watchdogs
  # probe /gapi/ping expecting 200, so they fail exactly as cleanly on 404 as
  # they did on 503.
  - hostname: chat.ilovemcars.com
    service: http_status:404
  # Everything else gets a synthetic response rather than falling through to the
  # owner API. A catch-all is mandatory: without one, a hostname added to this
  # tunnel later silently inherits the last rule, which here is the owner API.
  #
  # 503 and not 404, learned by watching it. This tunnel also carries
  # tools/pulse/rotation.ilovemcars.com, whose services live on the Studio,
  # so the moment this connector came up it became authoritative for them too
  # and started answering the catch-all on their behalf. They had been returning
  # 530 (origin unreachable), which is true. A 404 says "this is gone", which is
  # false and is the status that gets a page de-indexed. 503 says the service
  # exists and is temporarily away, which is exactly the situation, and it keeps
  # offbox_watch.sh reporting a clean failure for them instead of an unknown.
  - service: http_status:503
YAML
chmod 600 "$CONFIG"
say "wrote $CONFIG"

"$CLOUDFLARED" tunnel --config "$CONFIG" ingress validate \
  || die "ingress config failed validation"
say "ingress validated"

# ------------------------------------------------------------------ launchd --
say ""
say "installing the launchd service"
bash "$DIR/scripts/render-plists.sh" >/dev/null
cp "$DIR/scripts/$LABEL.plist" "$PLIST"
plutil -lint "$PLIST" >/dev/null || die "rendered plist is not valid"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# bootout returns before launchd has finished tearing the job down, and
# bootstrapping into that window fails with a bare "Input/output error" that
# names no cause. Seen live on 2026-08-11: the bootout succeeded, the bootstrap
# lost the race, and the tunnel was left DOWN with the script reporting only
# that bootstrap had failed. Wait for the label to actually disappear.
for _ in $(seq 1 25); do
  launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
  sleep 0.4
done
launchctl enable "gui/$(id -u)/$LABEL" 2>/dev/null || true

if ! launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then
  # One retry, because the wait above is a heuristic and the failure it guards
  # against is silent. A second bare failure is real and must stop the run.
  sleep 3
  launchctl bootstrap "gui/$(id -u)" "$PLIST" \
    || die "bootstrap failed twice. Check: launchctl print-disabled gui/\$(id -u) | grep ymir"
fi
say "service $LABEL bootstrapped"

say "waiting for the tunnel to register its connections"
# Bounded, and overridable so the test suite does not sit through a real
# 60-second timeout on every case that exercises a later step.
for _ in $(seq 1 "${YMIR_TUNNEL_WAIT_TRIES:-30}"); do
  grep -q "Registered tunnel connection" "$DIR/data/tunnel.log" 2>/dev/null && break
  sleep 2
done
conns="$(grep -c "Registered tunnel connection" "$DIR/data/tunnel.log" 2>/dev/null || echo 0)"
say "registered connections: $conns"
[ "$conns" -ge 1 ] || die "the tunnel registered no connections. See $DIR/data/tunnel.log"

# -------------------------------------------------------------- SAFETY GATE --
say ""
say "verifying Cloudflare Access is still in front of the owner API"
sleep 3
code="$(status_code)"
say "https://$HOSTNAME_YMIR/ -> $code"

if [ "$code" = "200" ]; then
  stop_tunnel
  die "ymir.ilovemcars.com answered 200, not 302.

  That means Cloudflare Access is NOT in front of it and the full owner API
  was reachable from the open internet. The tunnel has been stopped and
  unloaded, so the exposure lasted only as long as this check took.

  Do not re-run this script until the Access application for $HOSTNAME_YMIR
  is confirmed in the Cloudflare Zero Trust dashboard."
fi

if [ "$code" != "302" ]; then
  stop_tunnel
  die "expected 302 to the Access login, got $code. Tunnel stopped as a
  precaution — investigate before re-running."
fi

say ""
say "DONE. https://$HOSTNAME_YMIR/ is served from this MacBook, behind Access."
say ""
say "When the Studio comes back it will run this same tunnel. Two connectors"
say "means Cloudflare load-balances between them and you would reach whichever"
say "answers, with different local state. Stop this one first:"
say "    bash scripts/restore-tunnel.sh --stop"
