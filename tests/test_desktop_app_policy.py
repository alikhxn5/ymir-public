"""Desktop app policy lives in ONE place, and the dead remote plugin is gone.

Why this file exists. The app allow/deny policy used to be two private names
inside `ymir/plugins/remote.py`, and `ymir/transports/web.py` reached across
and imported them so the HTTP desktop-control path and the plugin could not
disagree. The plugin itself was dead code: `config.load()` hard-locks
`models.backend` to "claude-code", so `ctx.brain.cc` is always true in the
shipped configuration, and `RemotePlugin.handle` refused on that check before
it ever captured a screen. The deterministic `mac:` gate in `Brain.gate` routes
to the `device` intent, never to `remote`, so nothing reached the plugin's loop
either. What was NOT dead was the app policy, because `/api/remote/action`
still enforces it on every web-driven click.

So the plugin was deleted and the policy moved down into `ymir/plugins/_desktop.py`,
next to `frontmost_app()`, which is the value it judges. These tests pin both
halves of that:

  1. The policy still behaves exactly as it did, including the exact-match rule
     that stops a lookalike process name from satisfying an allowlist entry.
  2. The dead plugin stays deleted and the transport keeps reading the single
     surviving copy, so nobody restores a second policy that can drift out of
     step with the one the web path actually enforces.

Offline: no screenshots, no subprocesses, no model calls.
"""

from __future__ import annotations

import importlib
import unittest

from ymir.plugins import _desktop
from ymir.plugins.base import discover
from ymir.transports import web as web_mod


class AppPolicyTests(unittest.TestCase):
    """`app_allowed` decides whether desktop control may act on the frontmost
    app. Every branch here fails CLOSED, because the cost of a wrong "yes" is a
    remote click landing in somebody's password manager."""

    def test_unknown_frontmost_app_is_refused(self):
        # frontmost_app() returns "" when it cannot ask System Events. Not
        # knowing what is on screen must never read as permission to type.
        self.assertFalse(_desktop.app_allowed("", [], []))
        self.assertFalse(_desktop.app_allowed("   ", [], []))

    def test_denied_app_is_refused_even_with_no_allowlist(self):
        self.assertFalse(_desktop.app_allowed("1Password", [], ["1Password"]))

    def test_deny_beats_allow(self):
        # A name on both lists is refused. The deny list is the lock.
        self.assertFalse(_desktop.app_allowed("Notes", ["Notes"], ["Notes"]))

    def test_matching_ignores_case_and_padding(self):
        self.assertFalse(_desktop.app_allowed("  keychain access ", [],
                                              ["Keychain Access"]))
        self.assertTrue(_desktop.app_allowed(" notes ", ["Notes"], []))

    def test_an_allowlist_turns_the_policy_into_deny_by_default(self):
        self.assertTrue(_desktop.app_allowed("Notes", ["Notes"], []))
        self.assertFalse(_desktop.app_allowed("Safari", ["Notes"], []))

    def test_allowlist_entries_match_exactly_not_as_substrings(self):
        # THE ONE THAT MATTERS. A process called "Notes Helper" must not be
        # able to satisfy an allowlist that only ever said "Notes", or an
        # imposter name is all it takes to be typed into.
        self.assertFalse(_desktop.app_allowed("Notes Helper", ["Notes"], []))
        self.assertFalse(_desktop.app_allowed("Not", ["Notes"], []))

    def test_no_allowlist_means_deny_list_only(self):
        self.assertTrue(_desktop.app_allowed("Safari", [], ["1Password"]))

    def test_blank_entries_in_either_list_are_ignored(self):
        # A config with a stray empty string must not accidentally deny or
        # allow the blank-named "app" that no window ever has.
        self.assertTrue(_desktop.app_allowed("Safari", ["", "  "], ["", "  "]))

    def test_the_default_deny_list_still_covers_the_credential_apps(self):
        # These are the apps desktop control refuses without any configuration
        # at all. Losing one of them is a silent downgrade, so name them.
        low = {a.lower() for a in _desktop.DEFAULT_DENIED_APPS}
        for app in ("keychain access", "system settings", "1password",
                    "bitwarden", "passwords"):
            self.assertIn(app, low)


class DeadRemotePluginTests(unittest.TestCase):
    """The plugin is deleted. These fail on the old tree, which is the point:
    a revert that quietly brings back a second copy of the app policy, or an
    intent whose handler can only ever refuse, gets caught here."""

    def test_the_remote_plugin_module_no_longer_exists(self):
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("ymir.plugins.remote")

    def test_no_plugin_claims_the_remote_intent(self):
        intents = {i for p in discover() for i in p.intents}
        self.assertNotIn(
            "remote", intents,
            "the remote intent is back — its handler refused on every shipped"
            " configuration, so routing to it can only waste a round trip")

    def test_the_transport_holds_no_second_copy_of_the_policy(self):
        # web.py must reach the policy through _desktop and nowhere else. A
        # module-level copy here is how the transport and the enforcement point
        # drift apart, which is the bug this arrangement exists to prevent.
        for name in ("_app_allowed", "_DEFAULT_DENIED_APPS",
                     "app_allowed", "DEFAULT_DENIED_APPS"):
            self.assertFalse(
                hasattr(web_mod, name),
                f"ymir/transports/web.py defines its own {name}; the app"
                " policy belongs to ymir/plugins/_desktop.py alone")

    def test_the_web_path_enforces_the_policy_from_desktop(self):
        # Patching _desktop must be enough to change what the transport
        # decides. If it is not, some other copy is in the loop.
        source = importlib.import_module("ymir.transports.web")
        self.assertIs(source._desktop.app_allowed, _desktop.app_allowed)
        self.assertIs(source._desktop.DEFAULT_DENIED_APPS,
                      _desktop.DEFAULT_DENIED_APPS)


if __name__ == "__main__":
    unittest.main()
