"""Audit log (ymir.audit): append-only enforcement, hash-chain tamper
evidence, secret redaction, best-effort writes, and the call-site wiring
(approvals, prefs, imessage send, kernel spawn).

All offline — temp SQLite files, fake subprocess, recorder emits. Never
touches DATA/audit.sqlite3.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_audit -v
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ymir import audit as audit_mod
from ymir.audit import Audit, emit, redact, sha256_hex, summarize


class Recorder:
    """Stands in for audit.emit at a call site; captures raw kwargs."""

    def __init__(self):
        self.rows: list[dict] = []

    def __call__(self, **kw):
        self.rows.append(kw)
        return len(self.rows)

    def by_action(self, action: str) -> list[dict]:
        return [r for r in self.rows if r.get("action") == action]


# --------------------------------------------------------------------------- #
# store basics: append + read, append-only surface, WAL
# --------------------------------------------------------------------------- #

class AuditStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "audit.sqlite3"
        self.store = Audit(self.path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_append_and_read_back(self):
        rid = self.store.append(actor="owner", action="prefs.set",
                                target="region", args={"old": "US", "new": "UK"},
                                result="ok", approval_id="abc123")
        self.assertIsInstance(rid, int)
        rows = self.store.read(limit=5)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["actor"], "owner")
        self.assertEqual(row["action"], "prefs.set")
        self.assertEqual(row["target"], "region")
        self.assertEqual(row["result"], "ok")
        self.assertEqual(row["approval_id"], "abc123")
        self.assertIn("UK", row["args_summary"])
        self.assertTrue(row["ts"])
        self.assertTrue(row["hash"])
        self.assertTrue(row["prev_hash"])

    def test_read_is_newest_first_and_filtered(self):
        for i in range(3):
            self.store.append(actor="a", action=f"act{i}")
        self.store.append(actor="b", action="other")
        rows = self.store.read(limit=10)
        self.assertEqual(rows[0]["action"], "other")
        self.assertEqual([r["action"] for r in self.store.read(actor="a")],
                         ["act2", "act1", "act0"])
        self.assertEqual(len(self.store.read(action="other")), 1)

    def test_append_only_no_update_or_delete_api(self):
        for name in ("update", "delete", "remove", "clear", "purge", "truncate"):
            self.assertFalse(hasattr(self.store, name),
                             f"append-only store must not expose {name}()")

    def test_wal_mode_is_active(self):
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")

    def test_non_serialisable_args_do_not_crash(self):
        rid = self.store.append(actor="a", action="weird",
                                args={"s": {1, 2, 3}})
        self.assertIsInstance(rid, int)
        self.assertEqual(len(self.store.read()), 1)

    def test_durable_across_reopen(self):
        self.store.append(actor="a", action="persisted")
        again = Audit(self.path)
        rows = again.read()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "persisted")
        self.assertIsNone(again.verify_chain())


# --------------------------------------------------------------------------- #
# hash chain: verification + tamper detection
# --------------------------------------------------------------------------- #

class ChainTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "audit.sqlite3"
        self.store = Audit(self.path)
        for i in range(4):
            self.store.append(actor="a", action=f"act{i}", args={"i": i})

    def tearDown(self):
        self._tmp.cleanup()

    def _raw(self, sql: str, params=()):
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            conn.execute(sql, params)
            conn.commit()

    def test_intact_chain_verifies(self):
        self.assertIsNone(self.store.verify_chain())

    def test_empty_chain_verifies(self):
        empty = Audit(Path(self._tmp.name) / "empty.sqlite3")
        self.assertIsNone(empty.verify_chain())

    def test_edited_row_is_detected_at_its_index(self):
        # An attacker rewrites historical row content (id=2 → scan index 1).
        self._raw("UPDATE audit SET args_summary = '{\"i\": 999}' WHERE id = 2")
        self.assertEqual(self.store.verify_chain(), 1)

    def test_deleted_row_is_detected(self):
        # Deleting a middle row breaks the prev_hash link of the row after it.
        self._raw("DELETE FROM audit WHERE id = 2")
        # remaining scan order: id1 (idx0), id3 (idx1), id4 (idx2)
        self.assertEqual(self.store.verify_chain(), 1)

    def test_rehashed_edit_is_still_detected_downstream(self):
        # A smarter attacker edits row 2 AND recomputes its own hash so the
        # row is self-consistent — the next row's prev_hash still betrays it.
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM audit WHERE id = 2").fetchone()
            forged_summary = '{"i": 999}'
            forged_hash = Audit._row_hash(
                row["prev_hash"], row["ts"], row["actor"], row["action"],
                row["target"], forged_summary, row["result"], row["approval_id"],
            )
            conn.execute("UPDATE audit SET args_summary = ?, hash = ? WHERE id = 2",
                         (forged_summary, forged_hash))
            conn.commit()
        # id2 (idx1) now verifies on its own; id3 (idx2) breaks the chain.
        self.assertEqual(self.store.verify_chain(), 2)

    def test_result_field_is_hash_covered(self):
        # Flipping a "failed" to an "ok" is exactly the edit an attacker wants.
        self.store.append(actor="a", action="x", result="failed")
        self._raw("UPDATE audit SET result = 'ok' WHERE id = 5")
        self.assertEqual(self.store.verify_chain(), 4)


# --------------------------------------------------------------------------- #
# redaction + truncation
# --------------------------------------------------------------------------- #

class RedactionTests(unittest.TestCase):
    def test_secret_keys_are_redacted_recursively(self):
        s = summarize({"config": {"web": {"token": "tok_1234567890"}},
                       "api_key": "shpat_abcdefghijklmno", "note": "hi"})
        self.assertNotIn("tok_1234567890", s)
        self.assertNotIn("shpat_abcdefghijklmno", s)
        self.assertIn("hi", s)
        self.assertIn("[redacted]", s)

    def test_value_shaped_secrets_in_strings_are_scrubbed(self):
        for blob in (
            "Authorization: Bearer abcdef1234567890",
            "here is sk-proj-abcdef123456789012345",
            "password: hunter2hunter2",
            "ghp_ABCDEFGHIJKLMNOPQRSTUV",
        ):
            s = summarize(blob)
            self.assertIn("[redacted]", s, blob)
        self.assertNotIn("hunter2", summarize("password: hunter2hunter2"))

    def test_truncation(self):
        s = summarize("x" * 2000)
        self.assertLessEqual(len(s), audit_mod.MAX_SUMMARY + 32)
        self.assertTrue(s.startswith("x" * 100))
        self.assertIn("…(+", s)

    def test_redact_does_not_mutate_input(self):
        src = {"token": "abc", "keep": "y"}
        out = redact(src)
        self.assertEqual(src["token"], "abc")
        self.assertEqual(out["token"], "[redacted]")

    def test_sha256_hex(self):
        self.assertEqual(sha256_hex("abc"),
                         hashlib.sha256(b"abc").hexdigest())

    def test_stored_row_never_contains_secret(self):
        with tempfile.TemporaryDirectory() as td:
            store = Audit(Path(td) / "a.sqlite3")
            store.append(actor="plugin", action="x",
                         args={"password": "supersecret99", "n": 1})
            row = store.read()[0]
            self.assertNotIn("supersecret99", json.dumps(row))


# --------------------------------------------------------------------------- #
# best-effort emit: a failing audit write must never reach the caller
# --------------------------------------------------------------------------- #

class _ExplodingAudit(Audit):
    def append(self, **kw):  # noqa: D102
        raise sqlite3.OperationalError("disk I/O error")


class EmitTests(unittest.TestCase):
    def test_emit_swallows_store_construction_failure(self):
        with mock.patch.object(audit_mod, "get_audit",
                               side_effect=RuntimeError("no store")):
            self.assertIsNone(emit(actor="a", action="x"))  # must not raise

    def test_emit_swallows_append_failure(self):
        with tempfile.TemporaryDirectory() as td:
            broken = _ExplodingAudit(Path(td) / "a.sqlite3")
            with mock.patch.object(audit_mod, "_default", broken):
                self.assertIsNone(emit(actor="a", action="x"))  # must not raise

    def test_emit_writes_through_default_store(self):
        with tempfile.TemporaryDirectory() as td:
            store = Audit(Path(td) / "a.sqlite3")
            with mock.patch.object(audit_mod, "_default", store):
                rid = emit(actor="a", action="x", target="t")
            self.assertIsInstance(rid, int)
            self.assertEqual(store.read()[0]["action"], "x")


# --------------------------------------------------------------------------- #
# call-site wiring: approvals
# --------------------------------------------------------------------------- #

class ApprovalAuditTests(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_granted_is_audited_and_linked(self):
        from ymir.approval import Approvals
        rec = Recorder()

        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                pass

            task = asyncio.ensure_future(
                ap.ask("chat1", "Do the thing?", notify, timeout=5))
            await asyncio.sleep(0)
            self.assertTrue(ap.resolve("chat1", "yes"))
            ok = await task
            return ap, ok

        with mock.patch("ymir.approval.emit", rec):
            ap, ok = self._run(scenario())
        self.assertTrue(ok)
        req = rec.by_action("approval.request")
        got = rec.by_action("approval.granted")
        self.assertEqual(len(req), 1)
        self.assertEqual(len(got), 1)
        self.assertEqual(req[0]["approval_id"], got[0]["approval_id"])
        self.assertEqual(ap.last_id, req[0]["approval_id"])
        self.assertEqual(got[0]["result"], "ok")
        self.assertIn("Do the thing?", str(req[0]["args"]))

    def test_denied_is_audited(self):
        from ymir.approval import Approvals
        rec = Recorder()

        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                pass

            task = asyncio.ensure_future(ap.ask("c", "risky?", notify, timeout=5))
            await asyncio.sleep(0)
            ap.resolve("c", "no")
            return await task

        with mock.patch("ymir.approval.emit", rec):
            ok = self._run(scenario())
        self.assertFalse(ok)
        denied = rec.by_action("approval.denied")
        self.assertEqual(len(denied), 1)
        self.assertEqual(denied[0]["result"], "failed")

    def test_timeout_is_audited(self):
        from ymir.approval import Approvals
        rec = Recorder()

        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                pass

            return await ap.ask("c", "slow?", notify, timeout=0.01)

        with mock.patch("ymir.approval.emit", rec):
            ok = self._run(scenario())
        self.assertFalse(ok)
        t = rec.by_action("approval.timeout")
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0]["result"], "failed")
        self.assertEqual(t[0]["approval_id"],
                         rec.by_action("approval.request")[0]["approval_id"])

    def test_superseding_ask_keeps_new_approval_resolvable(self):
        # The old ask's cleanup must not orphan the replacement future.
        from ymir.approval import Approvals
        rec = Recorder()

        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                pass

            first = asyncio.ensure_future(ap.ask("c", "one?", notify, timeout=5))
            await asyncio.sleep(0)
            second = asyncio.ensure_future(ap.ask("c", "two?", notify, timeout=5))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertTrue(ap.resolve("c", "yes"))  # must reach the SECOND ask
            return await first, await second

        with mock.patch("ymir.approval.emit", rec):
            first_ok, second_ok = self._run(scenario())
        self.assertFalse(first_ok)
        self.assertTrue(second_ok)
        self.assertEqual(len(rec.by_action("approval.superseded")), 1)
        self.assertEqual(len(rec.by_action("approval.granted")), 1)


# --------------------------------------------------------------------------- #
# call-site wiring: prefs, imessage send, kernel spawn/outcome
# --------------------------------------------------------------------------- #

class PrefsAuditTests(unittest.TestCase):
    def test_prefs_set_audits_old_to_new(self):
        from ymir.plugins import meta
        rec = Recorder()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(meta, "PREFS_PATH", Path(td) / "prefs.json"), \
                 mock.patch.object(meta, "audit_emit", rec):
                meta.prefs_set("region", "UK")
                meta.prefs_set("region", "FR")
        self.assertEqual(len(rec.rows), 2)
        first, second = rec.rows
        self.assertEqual(first["action"], "prefs.set")
        self.assertEqual(first["target"], "region")
        self.assertEqual(first["args"]["region"]["old"], "US")  # DEFAULTS
        self.assertEqual(first["args"]["region"]["new"], "UK")
        self.assertEqual(second["args"]["region"]["old"], "UK")
        self.assertEqual(second["args"]["region"]["new"], "FR")


class IMessageAuditTests(unittest.TestCase):
    def test_send_text_success_logs_hash_not_body(self):
        from ymir.transports import imessage as im
        rec = Recorder()
        fake = SimpleNamespace(returncode=0, stderr="")
        body = "the launch code is password: hunter2hunter2"
        with mock.patch.object(im.subprocess, "run", return_value=fake), \
             mock.patch.object(im, "audit_emit", rec):
            self.assertTrue(im.send_text("+1555", body))
        row = rec.rows[-1]
        self.assertEqual(row["action"], "imessage.send_text")
        self.assertEqual(row["target"], "+1555")
        self.assertEqual(row["result"], "ok")
        args = row["args"]
        marked = f"{im.REPLY_MARKER} {body}"
        self.assertEqual(args["len"], len(marked))
        self.assertEqual(args["sha256"], sha256_hex(marked))
        # the body itself must never appear in the audit args
        self.assertNotIn("hunter2", json.dumps(args, default=str))
        self.assertNotIn("launch code", json.dumps(args, default=str))

    def test_send_text_failure_is_audited(self):
        from ymir.transports import imessage as im
        rec = Recorder()
        fake = SimpleNamespace(returncode=1, stderr="osascript: no service")
        with mock.patch.object(im.subprocess, "run", return_value=fake), \
             mock.patch.object(im, "audit_emit", rec):
            self.assertFalse(im.send_text("+1555", "hello"))
        row = rec.rows[-1]
        self.assertEqual(row["result"], "failed")
        self.assertIn("no service", row["args"]["stderr"])

    def test_send_file_failure_is_audited_with_basename_only(self):
        from ymir.transports import imessage as im
        rec = Recorder()
        fake = SimpleNamespace(returncode=1, stderr="boom")
        with mock.patch.object(im.subprocess, "run", return_value=fake), \
             mock.patch.object(im, "audit_emit", rec):
            self.assertFalse(im.send_file("+1555", "/private/tmp/dir/note.m4a"))
        row = rec.rows[-1]
        self.assertEqual(row["action"], "imessage.send_file")
        self.assertEqual(row["result"], "failed")
        self.assertEqual(row["args"]["file"], "note.m4a")
        self.assertNotIn("/private/tmp", json.dumps(row["args"], default=str))


class _FakeBrain:
    async def agent(self, prompt, system="", tools=None, chat_id=None):
        return "the answer"

    async def chat(self, prompt, system="", max_tokens=1000, history=None,
                   chat_id=None):
        return '{"ok": true, "gap": ""}'

    async def judge(self, prompt, system="", max_tokens=1000, chat_id=None):
        return '{"ok": true, "gap": ""}'


class KernelAuditTests(unittest.TestCase):
    def test_spawn_outside_loop_is_audited_failed(self):
        from ymir.kernel import process as kproc
        rec = Recorder()
        with mock.patch.object(kproc, "audit_emit", rec):
            k = kproc.Kernel(None, None)
            p = k.spawn("do a thing", owner="chat9")
        self.assertEqual(p.state, "failed")
        row = rec.by_action("agent.spawn")[-1]
        self.assertEqual(row["result"], "failed")
        self.assertEqual(row["actor"], "chat9")
        self.assertEqual(row["target"], p.id)
        self.assertEqual(row["args"]["tools"], kproc.SAFE_TOOLS)

    def test_spawn_and_done_are_audited(self):
        from ymir.kernel import process as kproc
        rec = Recorder()

        async def notify(chat_id, reply):
            pass

        async def scenario():
            k = kproc.Kernel(_FakeBrain(), notify, report_results=False,
                             self_verify=False, ground_results=False)
            p = k.spawn("research something", owner="me")
            await p._task
            return p

        with mock.patch.object(kproc, "audit_emit", rec):
            p = asyncio.run(scenario())
        self.assertEqual(p.state, "done")
        spawn = rec.by_action("agent.spawn")[-1]
        done = rec.by_action("agent.done")[-1]
        self.assertEqual(spawn["result"], "ok")
        self.assertEqual(spawn["target"], p.id)
        self.assertEqual(done["result"], "ok")
        self.assertEqual(done["target"], p.id)


if __name__ == "__main__":
    unittest.main()
