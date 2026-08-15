"""This repository is going public. Nothing personal may be tracked in it.

Run:  cd ~/ymir && bash scripts/test.sh -q   (NOT a bare unittest discover)

WHY THIS EXISTS (2026-08-10)
----------------------------
The plan puts "Ymir public README + repo visible under real name" on 2026-08-25
and a public ship on 2026-09-15. The audit for that found the owner's actual
phone number written into eight tracked files as a fallback recipient, and this
machine's tailnet address in a test fixture added the same day.

Both were easy to miss for the same reason: they were correct, working code.
The number really was the right recipient and the address really was the right
origin. Nothing failed, so nothing complained. A repository becomes unpublishable
one plausible constant at a time, and the day it goes public is far too late to
start looking.

So this scans what `git ls-files` tracks — the exact set publication exposes —
and fails on the patterns that must never be in it.

What is deliberately NOT claimed here:

  * this does not read git HISTORY. A string scrubbed from the working tree is
    still in the commits that carried it, and only a history rewrite removes it.
    Making that judgement is the owner's, not a test's; see the note in the
    class below so the limit is stated rather than implied;
  * this is a pattern scan, not a proof. It catches the shapes that have already
    gone wrong once. It cannot recognise a personal detail written in prose.

Fully offline: reads tracked file contents, nothing else.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

#: Reserved by NANP for fiction, so it can never reach a real person: the 555
#: exchange in any area code, in either spelling. Fixtures that need a
#: phone-shaped string use these.
FICTIONAL = re.compile(r"^\+1555|^555|^\d{3}-555-\d{4}$|^\+1\d{3}555\d{4}$")

#: Token-shaped strings that are DELIBERATE fixtures, listed by exact value so
#: that any other token shape still fails. tests/test_audit.py feeds this one to
#: the audit log to prove secrets are redacted before they are written, which is
#: a test that cannot be written without a secret-shaped string in it.
ALLOWED_TOKEN_FIXTURES = ("ghp_ABCDEFGHIJKLMNOPQRSTUV",)

#: RFC 5737 documentation ranges plus the tailnet-wide addresses that identify
#: no particular machine. Anything else in 100.64/10 is a real device.
DOC_ADDRESSES = ("100.100.100.200", "100.64.0.0", "100.64.0.42")

#: A North American number in the +1XXXXXXXXXX or XXX-XXX-XXXX shapes.
PHONE = re.compile(r"\+1[0-9]{10}\b|\b[0-9]{3}-[0-9]{3}-[0-9]{4}\b")

#: A Tailscale address: the 100.64.0.0/10 CGNAT block Tailscale assigns from.
TAILNET = re.compile(r"\b100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])"
                     r"\.[0-9]{1,3}\.[0-9]{1,3}\b")

#: The last two shapes were added 2026-08-14 after GitHub's push protection
#: rejected the first publish over a Slack token fixture this pattern did not
#: know about. A local scan that is narrower than the host's is a scan that
#: hands you the failure at the worst possible moment.
SECRET_ISH = re.compile(
    r"-----BEGIN (?:RSA |OPENSSH |EC |PGP )?PRIVATE KEY-----"
    r"|\bsk-[A-Za-z0-9]{20,}"
    r"|\bghp_[A-Za-z0-9]{20,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}"
    r"|\bAKIA[0-9A-Z]{16}\b")


#: An email address. The allowlist below is domains, not addresses, because the
#: synthetic ones are already domain-scoped by convention (RFC 2606 reserves
#: example.*) and a per-address list would grow with every new fixture.
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

#: Domains that cannot reach a real person, plus vendor addresses that identify
#: a company rather than an individual. Anything else is a real mailbox until
#: argued otherwise.
ALLOWED_EMAIL_DOMAINS = frozenset({
    "example.com", "example.org", "example.net", "example.edu",
    "evil.example", "evil.example.com", "acme.com", "bigco.com",
    "github.com", "anthropic.com", "hackerrank.com", "localhost",
})

#: A macOS home directory written as an absolute path. Two costs: it breaks the
#: checkout anywhere else, and the directory component is usually a real name.
#: The generic placeholders are the ones a reader is meant to substitute.
HOME_PATH = re.compile(r"/Users/([A-Za-z0-9_.-]+)")
ALLOWED_HOME_NAMES = frozenset({
    "you", "user", "username", "owner", "someone", "me", "nobody",
    "test", "example", "YOUR_NAME", "x",
})

#: A Cloudflare Access team subdomain. The team name is the tenant identifier
#: for the whole zero-trust org, so publishing it names the org and its login
#: endpoint. `team.` is the documentation placeholder used by the web tests.
ACCESS_TEAM = re.compile(r"\b([a-z0-9][a-z0-9-]*)\.cloudflareaccess\.com\b")
ALLOWED_ACCESS_TEAMS = frozenset({"team", "example", "your-team", "myteam"})

#: This file necessarily contains the patterns it hunts for, so scanning it
#: finds itself. Excluding it by name is narrower than weakening any pattern.
SELF = "tests/test_publishable.py"


def _not_published() -> tuple:
    """Path prefixes that are tracked here but never shipped.

    scripts/public-exclude.txt is shared with scripts/export-public.sh, which
    builds the tree that actually goes out. The two must read the same list. If
    only the export knew, these scans would fail forever on files that never
    ship, and a suite that is always red is a suite nobody reads. If only this
    file knew, an excluded path could quietly reappear in the export.
    """
    p = REPO / "scripts" / "public-exclude.txt"
    try:
        out = []
        for raw in p.read_text().splitlines():
            line = raw.split("#", 1)[0].strip()
            if line:
                out.append(line)
        return tuple(out)
    except OSError:
        return ()


NOT_PUBLISHED = _not_published()


def _published(name: str) -> bool:
    """True when this path is part of the public release.

    When YMIR_PUBLISHABLE_ROOT is set the tree has already been curated, so
    everything in it ships by definition and nothing is skipped.
    """
    if os.environ.get("YMIR_PUBLISHABLE_ROOT", "").strip():
        return name != SELF
    if name == SELF:
        return False
    return not any(name == x or name.startswith(x + "/") for x in NOT_PUBLISHED)


def _mask(s: str) -> str:
    """Keep the first two characters, hide the rest.

    A failure message names a file and a line so the value can be found in the
    tree. It must not print the value itself: test output ends up in CI logs
    and pasted into issues, which is one more place the thing this file exists
    to contain would then live.
    """
    s = str(s)
    return s if len(s) <= 2 else s[:2] + "*" * (len(s) - 2)


def _mask_email(addr: str) -> str:
    local, _, domain = addr.partition("@")
    return "%s@%s" % (_mask(local), domain)


def _private_tokens() -> tuple:
    """Third-party strings (names, a town, handles) live OUTSIDE the tracked
    tree. Listing them here would publish the very strings this scan exists to
    keep out, which is the trap the first version of this file walked into.

    data/gates_private_tokens.json (untracked, a JSON list) supplies them on the
    owner's machines. A fresh clone scans the pattern checks and nothing is lost
    but the extras. tests/test_kinbrief.py uses the same file for the same
    reason; this is deliberately the same mechanism, not a second one.
    """
    p = REPO / "data" / "gates_private_tokens.json"
    try:
        return tuple(str(t).strip().lower() for t in json.loads(p.read_text())
                     if str(t).strip())
    except Exception:  # noqa: BLE001 — absent file just narrows the scan
        return ()


#: Binary payloads. Decoded as text they produce byte soup, and byte soup hits
#: every pattern here eventually: a screenshot matched the email regex with
#: "4c@G.Yi". Scanning them for text patterns finds noise, never a leak.
BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".icns",
    ".woff", ".woff2", ".ttf", ".otf", ".pdf", ".zip", ".gz",
    ".mp3", ".mp4", ".m4a", ".wav", ".sqlite3", ".db",
})


def _is_binary(path: Path) -> bool:
    if path.suffix.lower() in BINARY_SUFFIXES:
        return True
    try:  # a NUL byte in the first 8KB is the classic heuristic
        return b"\0" in path.open("rb").read(8192)
    except OSError:
        return True


def tracked_files():
    """The set publication exposes.

    Normally that is `git ls-files` here. Set YMIR_PUBLISHABLE_ROOT to point the
    same scans at a built export instead (scripts/export-public.sh), so the tree
    that actually ships is the tree that gets checked. Checking only this repo
    would pass a curated export that reintroduced a file, and checking only the
    export would let this repo rot.
    """
    root = os.environ.get("YMIR_PUBLISHABLE_ROOT", "").strip()
    if root:
        base = Path(root).resolve()
        for path in sorted(base.rglob("*")):
            if not path.is_file() or ".git/" in str(path):
                continue
            if _is_binary(path):
                continue
            try:
                yield str(path.relative_to(base)), path.read_text(errors="ignore")
            except (OSError, UnicodeDecodeError):
                continue
        return
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO,
                         capture_output=True, text=True, timeout=60)
    for name in out.stdout.split("\0"):
        if not name:
            continue
        path = REPO / name
        if _is_binary(path):
            continue
        try:
            yield name, path.read_text(errors="ignore")
        except (OSError, UnicodeDecodeError):
            continue


class NothingPersonalIsTracked(unittest.TestCase):
    """Scans the working tree only.

    THE LIMIT, PLAINLY: git history is not scanned and is not clean. The phone
    number removed on 2026-08-10 is still present in the commits that carried
    it, and `git log -S` finds it in seven of them. Publishing the repository
    with its history intact publishes those commits too. Removing them means
    rewriting 292 commits, which changes every SHA and breaks the Studio's
    checkout — a decision with real cost, which is why it is the owner's to make
    and is written down here instead of being quietly implied by a green test.
    """

    @classmethod
    def setUpClass(cls):
        cls.files = list(tracked_files())
        if not cls.files:
            raise unittest.SkipTest("not a git checkout, or nothing tracked")

    def test_no_real_phone_number_is_tracked(self):
        hits = []
        for name, text in self.files:
            for match in PHONE.finditer(text):
                number = match.group(0)
                if FICTIONAL.search(number):
                    continue
                line = text[:match.start()].count("\n") + 1
                hits.append("%s:%d: %s" % (name, line, number))
        self.assertEqual(hits, [],
                         "a real phone number is tracked in a repository that "
                         "is going public. Use a 555 number in fixtures and "
                         "read real recipients from config.json or "
                         "YMIR_ALERT_TARGET:\n  " + "\n  ".join(hits))

    def test_no_tailnet_address_is_tracked(self):
        # A tailnet address names a specific machine on the owner's private
        # network. It is not a credential, and it is still not something to
        # publish alongside a description of what runs on it.
        hits = []
        for name, text in self.files:
            for match in TAILNET.finditer(text):
                addr = match.group(0)
                if addr in DOC_ADDRESSES:
                    continue
                line = text[:match.start()].count("\n") + 1
                hits.append("%s:%d: %s" % (name, line, addr))
        self.assertEqual(hits, [],
                         "a private tailnet address is tracked. Use the RFC "
                         "5737 documentation ranges (192.0.2.0/24, "
                         "198.51.100.0/24, 203.0.113.0/24) in fixtures:\n  "
                         + "\n  ".join(hits))

    def test_no_private_key_or_api_token_is_tracked(self):
        hits = []
        for name, text in self.files:
            for match in SECRET_ISH.finditer(text):
                if match.group(0) in ALLOWED_TOKEN_FIXTURES:
                    continue
                line = text[:match.start()].count("\n") + 1
                hits.append("%s:%d" % (name, line))
        self.assertEqual(hits, [], "a key or token shape is tracked: %s" % hits)

    def test_no_real_email_address_is_tracked(self):
        """Added 2026-08-14. A pre-publication audit found the owner's personal
        Gmail hardcoded as a grep needle in a site probe and repeated in that
        probe's fixture. Neither was a mistake at the time: the address really
        is the one the site publishes. There was simply no pattern for it here,
        because the first version of this file scanned phones, tailnet addresses
        and key shapes and stopped."""
        hits = []
        for name, text in self.files:
            if not _published(name):
                continue
           
            for m in EMAIL.finditer(text):
                addr = m.group(0)
                domain = addr.rsplit("@", 1)[-1].lower()
                if domain in ALLOWED_EMAIL_DOMAINS:
                    continue
                line = text[:m.start()].count("\n") + 1
                hits.append("%s:%d: %s" % (name, line, _mask_email(addr)))
        self.assertEqual(hits, [],
                         "a real email address is tracked. Read it from config "
                         "or an env var, and use an example.com address in "
                         "fixtures:\n  " + "\n  ".join(hits))

    def test_no_absolute_home_directory_is_tracked(self):
        """README claims nothing in the repo hardcodes a home directory. That
        claim was false in eight files, and in most of them the directory
        component was the owner's full legal name run together."""
        hits = []
        for name, text in self.files:
            if not _published(name):
                continue
           
            for m in HOME_PATH.finditer(text):
                who = m.group(1)
                if who in ALLOWED_HOME_NAMES:
                    continue
                line = text[:m.start()].count("\n") + 1
                hits.append("%s:%d: /Users/%s" % (name, line, _mask(who)))
        self.assertEqual(hits, [],
                         "an absolute home path is tracked. Derive the repo "
                         "root from the file's own location, or use /Users/you "
                         "in prose:\n  " + "\n  ".join(hits))

    def test_no_real_cloudflare_access_team_is_tracked(self):
        """The Access team subdomain is the tenant identifier for the whole
        zero-trust organisation. Publishing it names the org and hands over its
        login endpoint."""
        hits = []
        for name, text in self.files:
            if not _published(name):
                continue
           
            for m in ACCESS_TEAM.finditer(text):
                if m.group(1) in ALLOWED_ACCESS_TEAMS:
                    continue
                line = text[:m.start()].count("\n") + 1
                hits.append("%s:%d: %s.cloudflareaccess.com"
                            % (name, line, _mask(m.group(1))))
        self.assertEqual(hits, [],
                         "a real Access team subdomain is tracked. Read it from "
                         "config.json (web.access_team_domain), and use "
                         "team.cloudflareaccess.com in fixtures:\n  "
                         + "\n  ".join(hits))

    def test_no_private_third_party_token_is_tracked(self):
        """Names of guests, friends and family. The audit found one friend's
        first name used as the canonical guest id in help text the plugin prints
        to users, and another pair named in a module docstring as the example
        link recipients. They are real people who did not choose to be in a
        public repository.

        Skips when the untracked token file is absent, which is the case on a
        fresh clone. That is stated rather than silently passing.
        """
        tokens = _private_tokens()
        if not tokens:
            self.skipTest("data/gates_private_tokens.json absent, "
                          "third-party name scan not run")
        hits = []
        for name, text in self.files:
            if not _published(name):
                continue
           
            low = text.lower()
            for tok in tokens:
                for m in re.finditer(r"\b%s\b" % re.escape(tok), low):
                    line = text[:m.start()].count("\n") + 1
                    hits.append("%s:%d: %s" % (name, line, _mask(tok)))
        self.assertEqual(hits, [],
                         "a third-party personal name is tracked. Replace it "
                         "with a placeholder:\n  " + "\n  ".join(hits[:40]))

    def test_the_fixture_allowlist_stays_small_and_fake(self):
        # An allowlist is a hole. It is written down so it has to be argued for,
        # and every entry must be visibly synthetic rather than merely expired.
        self.assertLessEqual(len(ALLOWED_TOKEN_FIXTURES), 3)
        for value in ALLOWED_TOKEN_FIXTURES:
            body = value.split("_", 1)[-1]
            self.assertIn(body, "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
                          "%r is allowlisted but does not look synthetic" % value)

    def test_the_private_config_is_not_tracked(self):
        names = {name for name, _ in self.files}
        self.assertNotIn("config.json", names,
                         "config.json holds the owner's chat identifier, tokens "
                         "and host bindings. It is gitignored for a reason.")

    def test_the_example_config_carries_no_real_values(self):
        # The example is what a reader copies. If it ever holds a live value,
        # that value is both published and about to be someone else's default.
        example = REPO / "config.example.json"
        if not example.exists():
            self.skipTest("no config.example.json")
        text = example.read_text()
        real_numbers = [m.group(0) for m in PHONE.finditer(text)
                        if not FICTIONAL.search(m.group(0))]
        self.assertEqual(real_numbers, [],
                         "config.example.json contains a real phone number")
        # Same exemption the tracked-file scan uses: 100.64.0.0 is the network
        # address of the CGNAT block, which names no machine and is exactly what
        # an example should show.
        real_addrs = [m.group(0) for m in TAILNET.finditer(text)
                      if m.group(0) not in DOC_ADDRESSES]
        self.assertEqual(real_addrs, [],
                         "config.example.json contains a tailnet address")


class TheAlertRecipientIsNotHardcoded(unittest.TestCase):
    """The three alerting scripts must agree, and none may carry a number.

    They deliberately share one fallback so that a page goes to the same place
    from any machine. That shared fallback was a literal phone number; it is an
    environment variable now, and the honest answer when nothing is configured
    is that the page is undeliverable.
    """

    SCRIPTS = ("scripts/studio_watch.py", "scripts/canary_send.py",
               "scripts/canary_verify.py")

    def test_each_script_resolves_the_fallback_from_the_environment(self):
        for rel in self.SCRIPTS:
            if not (REPO / rel).exists():
                continue  # not in this tree; see scripts/public-exclude.txt
            with self.subTest(script=rel):
                text = (REPO / rel).read_text()
                # assertIn on a whole source file prints the whole source file
                # on failure. A guard nobody can read the output of is a guard
                # nobody acts on.
                self.assertTrue("YMIR_ALERT_TARGET" in text,
                                "%s does not read the recipient from the "
                                "environment" % rel)
                self.assertNotRegex(
                    text, r'DEFAULT_TARGET\s*=\s*["\']\+?[0-9]',
                    "%s hardcodes a recipient again" % rel)

    def test_the_shell_watcher_uses_the_same_variable(self):
        sh = REPO / "scripts" / "offbox_watch.sh"
        if not sh.exists():
            self.skipTest("offbox_watch.sh is not part of this tree")
        text = sh.read_text()
        self.assertIn("YMIR_ALERT_TARGET", text)


if __name__ == "__main__":
    unittest.main()
