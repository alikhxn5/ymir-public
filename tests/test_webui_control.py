"""The CONTROL panel must resolve a command on the ANSWER, not on frame order.

Why this exists (live failure, 2026-08-14): `sendControl` queues exactly one
pending entry per "mac: …" command, but `controlResolve` shifted one entry per
`type:"reply"` frame — and the server stamped every outbound frame `reply`. So
one command spent its slot on the approval prompt, the "⏳ on it…" ack found the
queue empty on the next frame, and the plugin's real answer fell through to
`addMessage()`, which renders into `chat-log` — the main chat, sitting BEHIND
the CONTROL overlay. Two device commands ran to completion and the owner saw
nothing but a spinner; both answers were recovered from `memory.db` afterwards.
A long job makes it worse: `_late_ack` repeats "⏳ still working…" on a timer,
so each repeat ate another slot.

The contract these tests hold:
  - a `notice` (approval prompt, scheduler push) RENDERS in the panel and
    never consumes the pending slot,
  - an `interim` ack never consumes it either,
  - the terminal `reply` resolves the command IN the panel, and never leaks
    into the hidden main chat while a command is outstanding.

Fully offline: node runs a temp harness over our own webui/app.js. No network,
no real timers.

Run:  cd ~/ymir && bash scripts/test.sh tests.test_webui_control -v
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

#: Same shape as tests/test_webui_ws.py's stub, plus real child tracking: this
#: bug is entirely about WHICH log a message lands in, so appendChild has to
#: record rather than no-op.
HARNESS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const appPath = process.argv[2];
const scenario = process.argv[3];

const out = { sent: [], controlLog: [], chatLog: [], typing: [] };

function textOf(node) {
  if (!node) return "";
  if (node.textContent) return node.textContent;
  if (node.innerHTML) return String(node.innerHTML).replace(/<[^>]*>/g, "");
  return (node.children || []).map(textOf).join(" ").trim();
}

function makeEl(id) {
  const el = {
    id, _handlers: {}, children: [],
    addEventListener(t, fn) { (el._handlers[t] = el._handlers[t] || []).push(fn); },
    removeEventListener() {},
    setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
    classList: {
      _s: new Set(),
      add(...c) { c.forEach((x) => this._s.add(x)); },
      remove(...c) { c.forEach((x) => this._s.delete(x)); },
      toggle() {}, contains(c) { return this._s.has(c); },
    },
    style: {},
    appendChild(c) { el.children.push(c); return c; },
    insertAdjacentHTML() {}, insertAdjacentText() {},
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

globalThis.window = globalThis;
globalThis.document = {
  getElementById: byId,
  createElement: (tag) => makeEl("<" + tag + ">"),
  querySelector: (sel) => makeEl("q:" + sel),
  querySelectorAll: () => [],
  addEventListener() {},
  visibilityState: "hidden",
  documentElement: makeEl("<html>"),
};
const store = { ymir_token: "tok" };            // booted authenticated
globalThis.localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
globalThis.location = { protocol: "http:", host: "ymir.test:8787" };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.requestAnimationFrame = () => 0;
globalThis.fetch = () => new Promise(() => {});
globalThis.prompt = () => "tok";

class FakeWS {
  constructor(url) { FakeWS.last = this; this.readyState = 1; }
  send(raw) { out.sent.push(JSON.parse(raw)); }
  close() {}
}
FakeWS.CONNECTING = 0; FakeWS.OPEN = 1; FakeWS.CLOSING = 2; FakeWS.CLOSED = 3;
globalThis.WebSocket = FakeWS;

globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};

vm.runInThisContext(fs.readFileSync(appPath, "utf8"), { filename: appPath });

const ws = FakeWS.last;
ws.readyState = 1;
if (ws.onopen) ws.onopen({});

const deliver = (frame) => ws.onmessage({ data: JSON.stringify(frame) });

// Issue one CONTROL command exactly the way the panel does.
function command(text) {
  byId("control-input").value = text;
  byId("control-send").click();
}

const APPROVAL = "⚠ Run this on your Mac?\n“screenshot”\n"
  + "It gets shell + file access as you (web tools blocked).\n"
  + "Reply YES to proceed, NO to cancel.";
const ANSWER = "the screen shows Chrome and a Terminal";

if (scenario === "typed-frames") {
  // The fixed server contract: notice, interim, then the terminal reply.
  command("screenshot");
  deliver({ type: "notice", text: APPROVAL, files: [] });
  deliver({ type: "interim", text: "⏳ on it…" });
  deliver({ type: "reply", text: ANSWER, files: [] });
} else if (scenario === "long-job-many-acks") {
  // _late_ack repeats on a timer. Every repeat must stay non-claiming, or a
  // slow job orphans its own answer the way a fast one did.
  command("index the whole disk");
  deliver({ type: "notice", text: APPROVAL, files: [] });
  deliver({ type: "interim", text: "⏳ on it…" });
  deliver({ type: "interim", text: "⏳ still working…" });
  deliver({ type: "interim", text: "⏳ still working…" });
  deliver({ type: "reply", text: ANSWER, files: [] });
} else if (scenario === "notice-with-no-command") {
  // A scheduler push with nothing outstanding belongs in the main chat.
  deliver({ type: "notice", text: "market brief: SPY +0.4%", files: [] });
}

out.controlLog = (byId("control-log").children || []).map(textOf);
out.chatLog = (byId("chat-log").children || []).map(textOf);
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ControlPanelFrameRoutingTest(unittest.TestCase):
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

    def test_the_approval_prompt_renders_in_the_panel(self):
        # The gate is the whole security story. A `notice` the client does not
        # handle is a gate the owner never sees.
        out = self.run_scenario("typed-frames")
        panel = " ".join(out["controlLog"])
        self.assertIn("Run this on your Mac?", panel,
                      "the approval prompt never reached the CONTROL panel")

    def test_the_answer_resolves_the_command_in_the_panel(self):
        out = self.run_scenario("typed-frames")
        panel = " ".join(out["controlLog"])
        self.assertIn("the screen shows", panel,
                      "the answer did not resolve the pending command")

    def test_the_answer_never_leaks_into_the_hidden_main_chat(self):
        # The exact live symptom: CONTROL is an overlay, so anything routed to
        # chat-log while it is open is invisible.
        out = self.run_scenario("typed-frames")
        chat = " ".join(out["chatLog"])
        self.assertNotIn("the screen shows", chat,
                         "the answer fell through to the main chat log again")

    def test_repeated_acks_do_not_orphan_the_answer(self):
        out = self.run_scenario("long-job-many-acks")
        panel = " ".join(out["controlLog"])
        chat = " ".join(out["chatLog"])
        self.assertIn("the screen shows", panel)
        self.assertNotIn("the screen shows", chat,
                         "a long job's repeated acks consumed the slot")

    def test_a_push_with_no_pending_command_goes_to_the_main_chat(self):
        out = self.run_scenario("notice-with-no-command")
        self.assertIn("market brief", " ".join(out["chatLog"]),
                      "a proactive notice vanished instead of rendering")

    def test_app_js_parses(self):
        r = subprocess.run([shutil.which("node"), "--check", str(APP_JS)],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
