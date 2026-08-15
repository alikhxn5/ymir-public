"""The owner web UI's /ws reconnect loop must stop when there is no token.

Why this exists: a tab opened without a stored token dials /ws with token="",
the server closes it with 4401 and logs an auth failure, and ws.onclose used to
schedule another connect() unconditionally. Once the token prompt was declined
or suppressed (backgrounded tab), the tab redialed every 15s forever: 270
"auth failure ... reason=no-token" lines in one evening of data/ymir.log, all
from this machine's own tailnet address. The server-side logging is correct and
stays; the client must stop knocking.

The contract, executed for real: these tests run webui/app.js under node with a
stubbed DOM/WebSocket/timer environment and drive the close paths:
  - a 4401 close with the prompt declined schedules NO reconnect (the strip
    reads "sealed" instead),
  - a non-4401 close (real outage) still retries with backoff,
  - a 4401 close where the user DID enter a token retries immediately
    (backoff reset to 1s, not the 15s an outage ramped up to),
  - tapping the conn shard after a declined prompt reconnects on the spot,
  - tapping the conn shard while an outage retry is pending dials exactly
    once: the click's connect() must cancel the scheduled redial, or the
    stale timer dials a second parallel socket and every reply renders twice,
  - the same disease on the REST side: a tokenless /api poll answered 401
    seals apiQuiet (no further fetches from the 12s strip poll), and a token
    entered at the conn shard lifts the seal on the next tick.

Fully offline: node runs a temp harness, no network, no real timers.

Run:  cd ~/ymir && bash scripts/test.sh tests.test_webui_ws -v
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
APP_JS = REPO / "webui" / "app.js"

#: A DOM/browser stub just deep enough to boot app.js's IIFE under node.
#: Timers are recorded, never fired, so the harness controls every retry.
#: fetch never resolves, so the strip's own polls cannot mask the ws path.
HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const appPath = process.argv[2];
const scenario = process.argv[3];

const out = { sockets: [], delays: [], prompts: 0, stripWord: null, fetches: [] };

function makeEl(id) {
  const el = {
    id, _handlers: {},
    addEventListener(t, fn) { (el._handlers[t] = el._handlers[t] || []).push(fn); },
    removeEventListener() {},
    setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    style: { setProperty() {} },
    appendChild(c) { return c; }, insertAdjacentHTML() {}, insertAdjacentText() {},
    querySelector: () => makeEl(id + ":q"), querySelectorAll: () => [],
    remove() {}, focus() {}, blur() {},
    click() { (el._handlers.click || []).forEach((fn) => fn({})); },
    dataset: {}, files: [],
    textContent: "", innerHTML: "", value: "", placeholder: "",
    disabled: false, scrollTop: 0, scrollHeight: 0, offsetWidth: 0,
  };
  return el;
}
const els = {};
const byId = (id) => (els[id] = els[id] || makeEl(id));

globalThis.window = globalThis;                 // visualViewport stays undefined
globalThis.document = {
  getElementById: byId,
  createElement: (tag) => makeEl("<" + tag + ">"),
  querySelector: (sel) => makeEl("q:" + sel),
  querySelectorAll: () => [],
  addEventListener() {},
  visibilityState: "hidden",
  documentElement: makeEl("<html>"),
};
const store = {};
globalThis.localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
globalThis.location = { protocol: "http:", host: "ymir.test:8787" };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.requestAnimationFrame = () => 0;
let fetchImpl = () => new Promise(() => {});     // default: polls hang, never resolve
globalThis.fetch = (path) => { out.fetches.push(String(path)); return fetchImpl(path); };

let promptReturns = "";
globalThis.prompt = () => { out.prompts += 1; return promptReturns; };

class FakeWS {
  constructor(url) {
    out.sockets.push(url); FakeWS.all.push(this); FakeWS.last = this;
    this.readyState = 0; this.closed = false;
  }
  send() {}
  close() { this.closed = true; }
}
FakeWS.all = [];
FakeWS.CONNECTING = 0; FakeWS.OPEN = 1; FakeWS.CLOSING = 2; FakeWS.CLOSED = 3;
globalThis.WebSocket = FakeWS;

// Timer ids are stable across flush() rounds so clearTimeout works for real:
// the double-connect fix hinges on connect() cancelling a scheduled redial,
// and a no-op clearTimeout stub would hide exactly that.
let timerSeq = 0;
const timers = [];
globalThis.setTimeout = (fn, ms) => {
  const id = ++timerSeq;
  timers.push({ id, fn, ms }); out.delays.push(ms);
  return id;
};
globalThis.clearTimeout = (id) => {
  const i = timers.findIndex((t) => t.id === id);
  if (i >= 0) timers.splice(i, 1);
};
const intervals = [];                            // recorded, fired only by hand
globalThis.setInterval = (fn) => { intervals.push(fn); return 0; };
globalThis.clearInterval = () => {};

// Run one round of every timer queued so far; new timers wait for the next call.
function flush() {
  const due = timers.splice(0, timers.length);
  due.forEach((t) => t.fn());
}
const closeLast = (code) => {
  const s = FakeWS.last; s.closed = true; if (s.onclose) s.onclose({ code });
};

// The double-connect scenario needs a stored token BEFORE app.js boots, so
// the boot dial carries it and the shard click skips the prompt entirely.
if (scenario === "shard-during-outage-retry") store["ymir_token"] = "tok-1";
// The api-seal scenario needs the server rejecting BEFORE app.js boots, so
// the boot strip poll draws the 401 web.py sends a tokenless /api call.
if (scenario === "api-seal-poll") {
  fetchImpl = () => Promise.resolve({ ok: false, status: 401, json: async () => null });
}

// Executing the app source IS the test: this runs our own tracked
// webui/app.js (no untrusted input) against the stubs above.
vm.runInThisContext(fs.readFileSync(appPath, "utf8"), { filename: appPath });

// Model the live failure: the server rejects EVERY tokenless dial with 4401,
// so each flushed reconnect gets closed the way web.py closes it.
function rejectAllDials(rounds) {
  closeLast(4401);
  for (let i = 0; i < rounds; i++) {
    const before = out.sockets.length;
    flush();
    if (out.sockets.length > before) closeLast(4401);
  }
}

if (scenario === "declined-4401") {
  // No token stored, prompt declined: the loop must die, not tick every 15s.
  rejectAllDials(6);
  out.stripWord = byId("strip-word").textContent;
} else if (scenario === "outage-retries") {
  // A real outage (non-4401) must keep the existing retry behaviour.
  closeLast(1006);
  flush();
} else if (scenario === "fresh-token-backoff") {
  // Ramp backoff up with outage closes, then present a fresh token on 4401:
  // the retry must be immediate (1s), not the outage's 15s.
  for (let i = 0; i < 5; i++) { closeLast(1006); flush(); }
  promptReturns = "fresh-tok";
  closeLast(4401);
} else if (scenario === "shard-resumes") {
  // Declined once (sealed, no timers pending), then the user taps the conn
  // shard and enters a token: the socket must reopen synchronously.
  rejectAllDials(6);
  const before = out.sockets.length;
  promptReturns = "tok-2";
  byId("conn-dot").click();
  out.socketsBeforeClick = before;
} else if (scenario === "shard-during-outage-retry") {
  // Token stored (seeded above), daemon drops (1006): onclose schedules a
  // redial. Tapping the conn shard before that timer fires must dial exactly
  // once — the click's connect() has to orphan the pending timer, or the
  // stale timer dials a second parallel socket and every reply renders twice.
  closeLast(1006);            // outage: schedules connect() in backoff ms
  byId("conn-dot").click();   // ws is null, TOKEN set: dials immediately
  flush(); flush();           // the stale timer (and any chain) must be dead
  out.liveSockets = FakeWS.all.filter((s) => !s.closed).length;
} else if (scenario === "api-seal-poll") {
  // Boot's tokenless strip poll drew a 401 (fetchImpl above): apiQuiet must
  // seal and stop fetching, then resume once the conn shard takes a token.
  // Async because apiQuiet awaits fetch: setImmediate (real node, not the
  // stubbed timers) settles each round, and this branch prints out itself.
  document.visibilityState = "visible";
  const settle = () => new Promise((r) => setImmediate(r));
  const tick = () => intervals.forEach((fn) => fn());
  (async () => {
    await settle();                    // boot poll lands: 401 engages the seal
    out.fetchesAfterBoot = out.fetches.length;
    for (let i = 0; i < 6; i++) { tick(); await settle(); }
    out.fetchesWhileSealed = out.fetches.length;
    promptReturns = "tok-3";
    byId("conn-dot").click();          // token entered: the seal must lift
    tick(); await settle();
    out.fetchesAfterToken = out.fetches.length;
    out.pendingTimers = timers.length;
    console.log(JSON.stringify(out));
  })();
}
if (scenario !== "api-seal-poll") {
  out.pendingTimers = timers.length;
  console.log(JSON.stringify(out));
}
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class WsReconnectTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.harness = Path(cls.dir.name) / "harness.js"
        cls.harness.write_text(HARNESS)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def run_scenario(self, name):
        r = subprocess.run(
            [shutil.which("node"), str(self.harness), str(APP_JS), name],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_boot_dials_once_without_a_token(self):
        # The single tokenless attempt at boot is deliberate (prompt only after
        # a reachable server rejects us): one line in the log, not a loop.
        out = self.run_scenario("outage-retries")
        self.assertIn("token=", out["sockets"][0])
        self.assertTrue(out["sockets"][0].endswith("token="))

    def test_declined_4401_stops_redialing(self):
        out = self.run_scenario("declined-4401")
        # boot socket only: no reconnect ever queued once the prompt declined
        self.assertEqual(len(out["sockets"]), 1,
                         "tokenless tab kept redialing /ws: %r" % (out["sockets"],))
        self.assertEqual(out["pendingTimers"], 0)
        self.assertEqual(out["prompts"], 1)          # asked once, not per retry
        self.assertEqual(out["stripWord"], "sealed")  # the UI says why it stopped

    def test_outage_close_still_retries(self):
        out = self.run_scenario("outage-retries")
        self.assertEqual(len(out["sockets"]), 2)      # boot + one retry
        self.assertEqual(out["delays"][0], 1000)      # first retry after 1s

    def test_fresh_token_resets_backoff(self):
        out = self.run_scenario("fresh-token-backoff")
        # 5 outage closes ramped the backoff toward 15s; a fresh token must
        # retry at 1s, not make the user wait out an outage's backoff.
        self.assertGreaterEqual(max(out["delays"][:-1]), 8000)
        self.assertEqual(out["delays"][-1], 1000)

    def test_conn_shard_click_reconnects_with_the_new_token(self):
        out = self.run_scenario("shard-resumes")
        self.assertEqual(out["socketsBeforeClick"], 1)
        self.assertEqual(len(out["sockets"]), 2,
                         "tapping the conn shard did not reopen the socket")
        self.assertIn("token=tok-2", out["sockets"][-1])

    def test_shard_tap_during_pending_outage_retry_dials_exactly_once(self):
        # Outage close scheduled a redial (up to 15s out); tapping the shard
        # dials on the spot. The click must cancel the pending timer: boot
        # dial + click dial = 2 sockets total, and no third from the stale
        # timer when it fires, else two parallel sockets each get every
        # reply and the chat renders everything twice until page reload.
        out = self.run_scenario("shard-during-outage-retry")
        self.assertEqual(len(out["sockets"]), 2,
                         "stale outage timer dialed on top of the shard "
                         "click: %r" % (out["sockets"],))
        self.assertEqual(out["liveSockets"], 1,
                         "more than one live socket after the shard tap")
        self.assertEqual(out["pendingTimers"], 0)

    def test_tokenless_401_seals_api_polls_until_token_entered(self):
        # REST twin of the /ws fix: the boot strip poll fetches /api/status
        # once, draws 401 with no token, and apiQuiet seals. Six interval
        # ticks must add zero fetches (each used to add a WARN line to the
        # server log), and a token entered at the conn shard must let the
        # next tick fetch again (status + agents).
        out = self.run_scenario("api-seal-poll")
        self.assertEqual(out["fetchesAfterBoot"], 1, out["fetches"])
        self.assertEqual(out["fetchesWhileSealed"], out["fetchesAfterBoot"],
                         "sealed apiQuiet kept fetching: %r" % (out["fetches"],))
        self.assertEqual(out["fetchesAfterToken"], out["fetchesWhileSealed"] + 2,
                         "api polls did not resume after the token was entered")

    def test_app_js_parses(self):
        r = subprocess.run([shutil.which("node"), "--check", str(APP_JS)],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
