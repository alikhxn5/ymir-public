# ASSUMPTIONS

Load-bearing assumptions Ymir runs on, and what actually verifies each
one. An UNTESTED row means no automation checks it today; those rows are
mirrored into ROADMAP.md so they become scheduled work. Stated per the
rule that an assumption you have not written down is one that comes back
to haunt you.

Last audited: 2026-08-13.

| # | Assumption | If it breaks | Verified by |
|---|-----------|--------------|-------------|
| 1 | The daemon's pinned interpreter keeps its Full Disk Access grant (survives OS and Homebrew changes) | iMessage poll wedges while launchd reports the daemon healthy | watchdog FDA canary, every 5 min, alert-only (a restart cannot fix TCC) |
| 2 | The live chat.db schema and attributedBody format still decode | Inbound messages stop or garble silently | end-to-end canary: `canary_send.py` + `canary_verify.py` exercise the real send/read path |
| 3 | A fresh `.heartbeat` mtime means the event loop is alive | Hung loop runs forever undetected (KeepAlive only covers exits) | watchdog signal 1 + `kickstart -k` self-heal |
| 4 | The owner web app answers on its configured port | Web surface dark for the owner | watchdog signal 2 + self-heal |
| 5 | The watchdog itself is running | Silent monitor: outages alert nobody | selfmonitor plugin checks the watchdog liveness stamp + `launchctl print` (mutual dead-man) |
| 6 | Public guest surfaces are reachable from outside the host | Guests locked out with no signal from on-box layers | offbox_watch.sh probes SSH + public endpoints from the second Mac |
| 7 | The offbox venv python holds a Messages Automation grant | Layer 3 is mute exactly when it is needed | **UNTESTED** (named unverified in offbox_watch.sh itself) |
| 8 | Messages.app on the shared Apple ID delivers alerts | Every alert layer goes mute at once (seen 2026-08-04) | **UNTESTED**: no independent second channel exists; not claimed |
| 9 | The MacBook is awake often enough for offbox checks to run | Outage windows pass unobserved | **UNTESTED**: a sleeping laptop runs no checks |
| 10 | The Claude Code keychain login on Max stays valid | Every model call fails | **UNTESTED** proactively; surfaces reactively via per-category failure messages on next use |
| 11 | The three mains (MacBook, Studio, GitHub) match at deploy time | Deploying stale code; silent divergence | **UNTESTED** by automation; manual check-all-three habit only |

## Maintenance rule

Any new plugin, transport, or watchdog change that leans on something not
in this table adds a row in the same commit. A row that gains automated
coverage moves its verifier out of UNTESTED in the same commit that ships
the check.
