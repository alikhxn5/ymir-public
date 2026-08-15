"""scripts/restore-tunnel.sh: serving the owner API without exposing it.

Run:  cd ~/ymir && bash scripts/test.sh -q   (NOT a bare unittest discover)

WHY THIS EXISTS (2026-08-10)
----------------------------
ymir.ilovemcars.com is normally served by a cloudflared connector on the Mac
Studio. The Studio has been unreachable since 2026-08-05, so the hostname has
no origin. This script supplies one from the MacBook.

That hostname is the OWNER surface: the full Ymir API, no token, no per-request
auth. Cloudflare Access is the only thing between it and the open internet.
`scripts/studio_watch.py` already calls a 200 there an EMERGENCY, in those
words, because a 200 means Access is not in front of it. This script is the
thing most likely to CAUSE that emergency, since it is what attaches an origin
to the hostname. So the properties below are not stylistic.

What is pinned here:

  * the origin is read from config.json, not assumed to be loopback. web.host is
    the Tailscale address on this machine and nothing listens on 127.0.0.1, so
    the assumed value produced a tunnel that served 502s. The first version of
    this script had exactly that bug, from a `except Exception` that turned a
    NameError into a confident wrong default;
  * a bind wildcard is translated, because 0.0.0.0 is not a destination;
  * config.json being unreadable is FATAL rather than defaulted, because every
    value the script could invent is a guess about where to send owner traffic;
  * it refuses to run without a Cloudflare login instead of creating anything;
  * it refuses to expose a hostname whose local origin is not answering;
  * a 200 from the hostname TEARS THE TUNNEL DOWN and exits non-zero;
  * so does any status that is not the expected 302;
  * the generated ingress ends in a catch-all 404, so a hostname added later
    cannot silently inherit the owner API;
  * the generated ingress does NOT serve the guest hostname, whose links
    device-bind against whichever machine answers;
  * stop mode removes the config file, which is what makes the watcher go quiet
    instead of reporting a deliberate stop as a failure forever.

Fully offline. cloudflared, curl and launchctl are stubs; no tunnel is created,
no network request leaves, and no launchd job is touched.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "restore-tunnel.sh"

#: Records every invocation so a test can assert the tunnel was actually
#: stopped, and fakes the two subcommands the script uses.
CLOUDFLARED_STUB = r"""#!/bin/bash
echo "cloudflared $*" >> "$STUB_LOG"
case "$*" in
  *"tunnel token"*)
    for a in "$@"; do
      if [ "$prev" = "--cred-file" ]; then
        printf '{"AccountTag":"acct","TunnelSecret":"s","TunnelID":"%s"}' \
          "${STUB_TUNNEL_ID:-11111111-2222-3333-4444-555555555555}" > "$a"
      fi
      prev="$a"
    done
    exit "${STUB_TOKEN_RC:-0}"
    ;;
  *"ingress validate"*) exit "${STUB_VALIDATE_RC:-0}" ;;
esac
exit 0
"""

LAUNCHCTL_STUB = r"""#!/bin/bash
echo "launchctl $*" >> "$STUB_LOG"
case "$1" in
  print)   [ -n "$STUB_JOB_LOADED" ] && exit 0 || exit 113 ;;
esac
exit 0
"""

#: Returns the status the scenario asks for. The hostname status is what the
#: safety gate reads; the local origin has its own knob.
CURL_STUB = r"""#!/bin/bash
url="${@: -1}"
echo "curl $url" >> "$STUB_LOG"
case "$url" in
  *ymir.ilovemcars.com*) printf '%s' "${STUB_HOSTNAME_CODE:-302}" ;;
  *)                     printf '%s' "${STUB_ORIGIN_CODE:-200}" ;;
esac
exit 0
"""


def write_exec(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class RestoreTunnelBase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="tunnel-test-"))
        (self.dir / "data").mkdir()
        self.home = self.dir / "home"
        (self.home / ".cloudflared").mkdir(parents=True)
        # launchd's agent directory. cp into a missing directory is where the
        # script died before it ever reached the Access gate.
        (self.home / "Library" / "LaunchAgents").mkdir(parents=True)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.log = self.dir / "stub.log"
        write_exec(self.bin / "cloudflared", CLOUDFLARED_STUB)
        write_exec(self.bin / "launchctl", LAUNCHCTL_STUB)
        write_exec(self.bin / "curl", CURL_STUB)

        # A checkout shaped like the real one: the script reads config.json for
        # the origin and runs the venv python and the plist renderer.
        (self.dir / "scripts").mkdir()
        for name in ("render-plists.sh",):
            (self.dir / "scripts" / name).write_text("#!/bin/bash\nexit 0\n")
        (self.dir / "scripts" / "com.adept.ymir.tunnel.plist").write_text(
            "<?xml version='1.0'?><plist version='1.0'><dict/></plist>")
        venv = self.dir / ".venv" / "bin"
        venv.mkdir(parents=True)
        os.symlink(REPO / ".venv" / "bin" / "python", venv / "python")
        # The connector's log, pre-seeded with the line the script waits for, so
        # the wait returns on its first look instead of burning its real
        # timeout in every test. The cases that care about a connector which
        # never registers clear this file themselves.
        (self.dir / "data" / "tunnel.log").write_text(
            "INF Registered tunnel connection connIndex=0\n")
        self.set_config(host="198.51.100.7", port=8787)

    def set_config(self, **web):
        (self.dir / "config.json").write_text(json.dumps({"web": web}))

    @property
    def config_path(self) -> Path:
        return self.home / ".cloudflared" / "ymir-macbook.yml"

    def login(self):
        (self.home / ".cloudflared" / "cert.pem").write_text("stub cert")

    def run_script(self, *args, **env_over):
        env = {
            **os.environ,
            "PATH": "%s:%s" % (self.bin, os.environ.get("PATH", "")),
            "HOME": str(self.home),
            "STUB_LOG": str(self.log),
            "CLOUDFLARED": str(self.bin / "cloudflared"),
            "YMIR_TUNNEL_WAIT_TRIES": "1",
        }
        env.update({k: str(v) for k, v in env_over.items()})
        script = self.dir / "scripts" / "restore-tunnel.sh"
        script.write_bytes(SCRIPT.read_bytes())
        return subprocess.run(["/bin/bash", str(script), *args],
                              capture_output=True, text=True, timeout=180,
                              env=env)

    def stub_calls(self) -> str:
        return self.log.read_text() if self.log.exists() else ""


class TheOriginIsReadNotAssumed(RestoreTunnelBase):
    """The bug that shipped in the first draft of this script.

    It derived config.json's path from __file__, which is undefined when python
    reads the program from stdin. The NameError hit a bare `except Exception`
    and the function returned the DEFAULT http://127.0.0.1:8787 — on a machine
    where Ymir binds the Tailscale address and loopback refuses connections.
    """

    def test_the_configured_host_is_used(self):
        out = self.run_script("--status").stdout
        self.assertIn("http://198.51.100.7:8787", out,
                      "the origin ignored web.host and fell back to a default; "
                      "a tunnel built on that forwards to a closed port")

    def test_a_non_default_port_is_used(self):
        self.set_config(host="10.0.0.4", port=9999)
        self.assertIn("http://10.0.0.4:9999", self.run_script("--status").stdout)

    def test_a_bind_wildcard_becomes_a_destination(self):
        # 0.0.0.0 means "bind everything". cloudflared has to DIAL something.
        for wildcard in ("0.0.0.0", "::"):
            with self.subTest(host=wildcard):
                self.set_config(host=wildcard, port=8787)
                self.assertIn("http://127.0.0.1:8787",
                              self.run_script("--status").stdout)

    def test_an_unreadable_config_is_fatal_not_defaulted(self):
        (self.dir / "config.json").write_text("{ this is not json")
        proc = self.run_script("--status")
        self.assertNotEqual(proc.returncode, 0,
                            "a broken config produced a confident answer about "
                            "where to send the owner's traffic")


class ItRefusesBeforeItCanDoHarm(RestoreTunnelBase):
    def test_without_a_login_it_creates_nothing(self):
        proc = self.run_script()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("cloudflared tunnel login", proc.stderr)
        self.assertFalse(self.config_path.exists())
        self.assertNotIn("tunnel token", self.stub_calls(),
                         "it went looking for credentials without a login")

    def test_a_dead_local_origin_stops_it(self):
        # A tunnel to a dead origin turns an honest 530 into a 502 and makes the
        # hostname look like it is the thing that is broken.
        self.login()
        proc = self.run_script(STUB_ORIGIN_CODE="000")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not answering", proc.stderr)
        self.assertNotIn("bootstrap", self.stub_calls())


class TheAccessGate(RestoreTunnelBase):
    """A 200 on this hostname means the owner API is on the open internet."""

    def setUp(self):
        super().setUp()
        self.login()

    def test_a_200_tears_the_tunnel_back_down(self):
        proc = self.run_script(STUB_HOSTNAME_CODE="200", STUB_JOB_LOADED="1")
        self.assertNotEqual(proc.returncode, 0, "it left the tunnel up")
        self.assertIn("bootout", self.stub_calls(),
                      "the owner API answered 200 and the tunnel was NOT "
                      "stopped, so it stayed exposed")

    def test_the_200_message_names_the_exposure(self):
        proc = self.run_script(STUB_HOSTNAME_CODE="200", STUB_JOB_LOADED="1")
        self.assertIn("Access", proc.stderr)
        self.assertIn("200", proc.stderr)

    def test_an_unexpected_status_also_stops_it(self):
        # Not 302 and not 200 is not understood, and an unrecognised state on
        # this hostname is not something to leave running unattended.
        proc = self.run_script(STUB_HOSTNAME_CODE="404", STUB_JOB_LOADED="1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("bootout", self.stub_calls())

    def test_a_302_is_the_only_thing_it_accepts(self):
        proc = self.run_script(STUB_HOSTNAME_CODE="302", STUB_JOB_LOADED="1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self.config_path.exists())


class TheGeneratedIngress(RestoreTunnelBase):
    def setUp(self):
        super().setUp()
        self.login()
        self.run_script(STUB_JOB_LOADED="1")
        self.yaml = self.config_path.read_text()

    def test_it_points_at_the_configured_origin(self):
        self.assertIn("http://198.51.100.7:8787", self.yaml)

    def test_it_ends_in_a_catch_all(self):
        # Without a terminal rule a hostname added to this tunnel later inherits
        # whatever the last rule was, which here is the owner API.
        self.assertTrue(self.yaml.rstrip().endswith("http_status:503"),
                        "the catch-all is missing or not last, so it catches "
                        "nothing and a new hostname would reach the owner API")

    def test_the_catch_all_says_unavailable_not_gone(self):
        # This tunnel also carries tools/pulse/rotation, whose services live on
        # the Studio, so this connector answers for them while it runs. 404
        # would tell a crawler they are gone; 503 says temporarily away, which
        # is what is actually true. Only the guest hostname is allowed to 404,
        # and that rule is checked separately below.
        n404 = self.yaml.count("http_status:404")
        self.assertEqual(n404, 1,
                         "http_status:404 may appear exactly once, as the "
                         "chat.ilovemcars.com parking rule; found %d" % n404)

    def test_it_parks_the_guest_hostname_on_404_instead_of_serving_it(self):
        # Guest links device-bind on first open against the token database of
        # whichever machine answers. Serving guests from the MacBook while their
        # bindings live on the Studio locks them out, and only a token rotation
        # frees them. So the hostname must never forward anywhere — but it also
        # must not fall through to the bare 503 catch-all (owner's call,
        # 2026-08-12): the healthy guest surface answers 404 at / by design
        # (only /g/<token> and /gapi/* exist), so a synthetic 404 is the one
        # parked response indistinguishable from a live root, and the
        # /gapi/ping watchdog probes fail just as cleanly as they did on 503.
        lines = [ln.strip() for ln in self.yaml.splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
        self.assertIn("- hostname: chat.ilovemcars.com", lines)
        after = lines[lines.index("- hostname: chat.ilovemcars.com") + 1]
        self.assertEqual(after, "service: http_status:404",
                         "chat must be parked on a synthetic 404, never "
                         "routed to an origin; got %r" % after)

    def test_the_credentials_are_not_world_readable(self):
        creds = self.home / ".cloudflared" / "ymir-guest.json"
        self.assertTrue(creds.exists())
        self.assertEqual(stat.S_IMODE(creds.stat().st_mode) & 0o077, 0,
                         "the tunnel credentials are readable by other users")


class StopModeGoesQuiet(RestoreTunnelBase):
    """Stopping on purpose must not read as a failure forever.

    offbox_watch.sh gates its tunnel.job check on this config file existing. If
    stop mode left the file behind, the watcher would report a failure every
    five minutes from the moment the Studio correctly took the hostname back —
    the same permanent-expected-failure shape that made wire.exit worthless.
    """

    def test_stop_removes_the_config_that_claims_the_hostname(self):
        self.login()
        self.run_script(STUB_JOB_LOADED="1")
        self.assertTrue(self.config_path.exists())
        proc = self.run_script("--stop")
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(self.config_path.exists(),
                         "the watcher will keep reporting a deliberate stop as "
                         "a dark hostname")

    def test_stop_unloads_the_job(self):
        self.login()
        self.run_script("--stop")
        self.assertIn("bootout", self.stub_calls())

    def test_stop_keeps_the_credentials(self):
        # Bringing it back should not need another browser login.
        self.login()
        self.run_script(STUB_JOB_LOADED="1")
        self.run_script("--stop")
        self.assertTrue((self.home / ".cloudflared" / "ymir-guest.json").exists())


if __name__ == "__main__":
    unittest.main()
