"""The live-screen poller must gate on tab visibility.

Why this exists: pollScreen hits /api/remote/screenshot every 1.5s while the
live screen is on, and the server answers each hit by spawning a screencapture
subprocess (web.py). The screen timer was the only poller in webui/app.js
without a visibility gate: the strip/status/agents polls all check
document.visibilityState before fetching, so a backgrounded tab with the
stream on kept a screencapture process spawning on the host every 1.5s until
the tab was closed. Two-part fix under test: pollScreen skips its fetch while
the tab is hidden, and a visibilitychange to hidden while the stream is on
calls stopScreen(), so a hidden tab holds no screen timer at all.

The contract, executed for real: these tests run webui/app.js under node with
a stubbed DOM/WebSocket/timer environment, switch the live screen on via its
toggle, and drive visibility:
  - a 1.5s tick while the tab is hidden fetches NO screenshot, and the next
    tick after the tab returns fetches exactly one (the gate is visibility),
  - visibilitychange to hidden while streaming clears the 1.5s interval, so
    a backgrounded tab is fully stopped, not just skipping ticks.

Fully offline: node runs a temp harness, no network, no real timers.

Run:  cd ~/ymir && bash scripts/test.sh tests.test_webui_screen -v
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
#: Intervals get real ids (so clearInterval works) but never fire on their
#: own; the harness ticks them and flips visibility by hand.
HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const appPath = process.argv[2];
const scenario = process.argv[3];

const out = { shots: 0 };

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

const docHandlers = {};
globalThis.window = globalThis;                 // visualViewport stays undefined
globalThis.document = {
  getElementById: byId,
  createElement: (tag) => makeEl("<" + tag + ">"),
  querySelector: (sel) => makeEl("q:" + sel),
  querySelectorAll: () => [],
  addEventListener(t, fn) { (docHandlers[t] = docHandlers[t] || []).push(fn); },
  visibilityState: "visible",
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
globalThis.prompt = () => "";

// Every fetch hangs (no network); the harness only counts screenshot hits.
globalThis.fetch = (url) => {
  if (String(url).startsWith("/api/remote/screenshot")) out.shots += 1;
  return new Promise(() => {});
};

class FakeWS {
  constructor() { this.readyState = 0; }
  send() {}
  close() {}
}
FakeWS.CONNECTING = 0; FakeWS.OPEN = 1; FakeWS.CLOSING = 2; FakeWS.CLOSED = 3;
globalThis.WebSocket = FakeWS;

let timerSeq = 0;
globalThis.setTimeout = () => ++timerSeq;       // real ids, never fired
globalThis.clearTimeout = () => {};
const intervals = [];
globalThis.setInterval = (fn, ms) => {
  const id = ++timerSeq;
  intervals.push({ id, fn, ms });
  return id;
};
globalThis.clearInterval = (id) => {
  const i = intervals.findIndex((t) => t.id === id);
  if (i >= 0) intervals.splice(i, 1);
};

// The 1.5s screen timer is the only interval at that period (strip is 12s,
// status 5s, agents 4s, recorder 250ms), so ms identifies it.
const screenTicks = () => intervals.filter((t) => t.ms === 1500);
const fireVisibility = (state) => {
  globalThis.document.visibilityState = state;
  (docHandlers.visibilitychange || []).forEach((fn) => fn({}));
};

// Executing the app source IS the test: this runs our own tracked
// webui/app.js (no untrusted input) against the stubs above.
vm.runInThisContext(fs.readFileSync(appPath, "utf8"), { filename: appPath });

byId("screen-toggle").click();                  // live screen on
out.shotsAfterStart = out.shots;                // the immediate pollScreen
out.timerAfterStart = screenTicks().length;

if (scenario === "hidden-tick-skips") {
  // Flip visibility WITHOUT the event, so only the per-tick gate is in play.
  globalThis.document.visibilityState = "hidden";
  screenTicks().forEach((t) => t.fn());
  out.shotsWhileHidden = out.shots;
  globalThis.document.visibilityState = "visible";
  screenTicks().forEach((t) => t.fn());
  out.shotsWhenBack = out.shots;
} else if (scenario === "hidden-event-stops") {
  fireVisibility("hidden");
  out.timerWhileHidden = screenTicks().length;
}
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ScreenPollVisibilityTest(unittest.TestCase):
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

    def test_toggle_starts_stream_with_one_immediate_shot(self):
        out = self.run_scenario("hidden-tick-skips")
        self.assertEqual(out["shotsAfterStart"], 1)
        self.assertEqual(out["timerAfterStart"], 1)

    def test_hidden_tick_fetches_no_screenshot(self):
        out = self.run_scenario("hidden-tick-skips")
        # each background tick used to cost a screencapture subprocess
        self.assertEqual(out["shotsWhileHidden"], out["shotsAfterStart"],
                         "hidden tab still polled /api/remote/screenshot")
        self.assertEqual(out["shotsWhenBack"], out["shotsAfterStart"] + 1)

    def test_hidden_event_stops_the_stream(self):
        out = self.run_scenario("hidden-event-stops")
        self.assertEqual(out["timerWhileHidden"], 0,
                         "backgrounded tab still holds the 1.5s screen timer")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
