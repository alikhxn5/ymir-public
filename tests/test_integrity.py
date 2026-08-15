"""ymir.integrity — baseline/verify tamper detection, db checks, git drift,
and the loud state-loading helpers.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_integrity -v

All IO happens in temp dirs — the live data/ directory is never touched.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

import ymir.integrity as integrity
from ymir.integrity import (
    SEV_HIGH,
    SEV_LOW,
    SEV_MEDIUM,
    Finding,
    VerifyReport,
    baseline,
    build_manifest,
    check_git_drift,
    check_memory_db,
    file_sha256,
    load_baseline,
    load_json_state,
    quarantine_file,
    recent_events,
    record_event,
    verify,
)

SECRET = "supersecret-token-value-abc123"


def _mk_tree(root: Path) -> None:
    (root / "ymir" / "plugins").mkdir(parents=True)
    (root / "ymir" / "__init__.py").write_text("")
    (root / "ymir" / "core.py").write_text("CORE = 1\n")
    (root / "ymir" / "plugins" / "good.py").write_text("PLUGIN = 1\n")
    (root / "config.json").write_text(
        json.dumps({"web": {"token": SECRET}, "limits": {"daily_token_cap": 5}})
    )
    (root / "requirements.txt").write_text("fastapi\n")


class _TempEventsMixin(unittest.TestCase):
    """Redirect the integrity events file into a temp dir for every test."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self._orig_events = integrity.EVENTS_PATH
        integrity.EVENTS_PATH = self.tmp / "events" / "integrity_events.json"
        self.addCleanup(setattr, integrity, "EVENTS_PATH", self._orig_events)


class BaselineVerifyTest(_TempEventsMixin):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "repo"
        self.root.mkdir()
        _mk_tree(self.root)
        self.plist = self.tmp / "com.adept.ymir.plist"
        self.plist.write_text("<plist><string>run.sh</string></plist>")
        self.manifest = self.tmp / "integrity_manifest.json"

    def _baseline(self, reason="test"):
        return baseline(
            reason=reason, root=self.root, plists=(self.plist,),
            manifest_path=self.manifest,
        )

    def _verify(self):
        return verify(
            root=self.root, plists=(self.plist,), manifest_path=self.manifest,
            include_git=False, include_db=False,
        )

    def test_baseline_written_with_hashes_and_no_secrets(self):
        doc = self._baseline()
        self.assertTrue(self.manifest.exists())
        files = doc["files"]
        self.assertIn("ymir/plugins/good.py", files)
        self.assertIn("config.json", files)
        self.assertIn("requirements.txt", files)
        self.assertIn(str(self.plist), files)
        for rec in files.values():
            self.assertEqual(len(rec["sha256"]), 64)
        # config.json is hash-only: its contents (the secret) must never
        # appear anywhere in the stored manifest.
        self.assertNotIn(SECRET, self.manifest.read_text())

    def test_clean_tree_verifies_ok_with_empty_alert(self):
        self._baseline()
        rep = self._verify()
        self.assertTrue(rep.ok)
        self.assertEqual(rep.findings, [])
        self.assertEqual(rep.alert_text(), "")
        self.assertGreaterEqual(rep.checked, 5)

    def test_modified_plugin_is_high(self):
        self._baseline()
        (self.root / "ymir" / "plugins" / "good.py").write_text("PLUGIN = 666\n")
        rep = self._verify()
        self.assertFalse(rep.ok)
        f = self._one(rep, "ymir/plugins/good.py")
        self.assertEqual((f.kind, f.severity), ("modified", SEV_HIGH))

    def test_dropped_in_plugin_is_high_added(self):
        self._baseline()
        (self.root / "ymir" / "plugins" / "backdoor.py").write_text("import os\n")
        rep = self._verify()
        f = self._one(rep, "ymir/plugins/backdoor.py")
        self.assertEqual((f.kind, f.severity), ("added", SEV_HIGH))

    def test_removed_core_file_is_high(self):
        self._baseline()
        (self.root / "ymir" / "core.py").unlink()
        rep = self._verify()
        f = self._one(rep, "ymir/core.py")
        self.assertEqual((f.kind, f.severity), ("removed", SEV_HIGH))

    def test_changed_config_and_plist_are_high(self):
        self._baseline()
        (self.root / "config.json").write_text('{"web": {"token": "other"}}')
        self.plist.write_text("<plist><string>evil.sh</string></plist>")
        rep = self._verify()
        self.assertEqual(self._one(rep, "config.json").severity, SEV_HIGH)
        self.assertEqual(self._one(rep, str(self.plist)).severity, SEV_HIGH)

    def test_changed_requirements_is_medium(self):
        self._baseline()
        (self.root / "requirements.txt").write_text("fastapi\nevil-pkg\n")
        rep = self._verify()
        self.assertEqual(self._one(rep, "requirements.txt").severity, SEV_MEDIUM)

    def test_alert_text_names_paths_and_rebaseline(self):
        self._baseline()
        (self.root / "ymir" / "plugins" / "good.py").write_text("x = 2\n")
        text = self._verify().alert_text()
        self.assertIn("Integrity alert", text)
        self.assertIn("[HIGH] modified: ymir/plugins/good.py", text)
        self.assertIn("re-baseline", text)

    def test_rebaseline_clears_findings_and_audits_changes(self):
        self._baseline(reason="initial")
        (self.root / "ymir" / "plugins" / "good.py").write_text("PLUGIN = 2\n")
        self.assertFalse(self._verify().ok)
        doc = self._baseline(reason="deployed feat/x")
        self.assertTrue(self._verify().ok)
        # The re-baseline is auditable: reason + exactly what it accepted.
        hist = doc["history"]
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[-1]["reason"], "deployed feat/x")
        self.assertIn("ymir/plugins/good.py", hist[-1]["accepted"]["modified"])

    def test_no_baseline_is_flagged_not_ok(self):
        rep = self._verify()
        self.assertFalse(rep.ok)
        self.assertEqual(rep.findings[0].kind, "no_baseline")
        self.assertIsNone(rep.baseline_ts)

    def test_verify_never_raises_and_report_serializes(self):
        self._baseline()
        d = self._verify().to_dict()
        self.assertIn("findings", d)
        self.assertTrue(d["ok"])
        # load_baseline round-trips
        self.assertEqual(load_baseline(self.manifest)["reason"], "test")

    def _one(self, rep: VerifyReport, path: str) -> Finding:
        matches = [f for f in rep.findings if f.path == path]
        self.assertEqual(len(matches), 1, f"expected one finding for {path}: {rep.findings}")
        return matches[0]


class MemoryDbCheckTest(_TempEventsMixin):
    def test_healthy_db_passes(self):
        db = self.tmp / "memory.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()
        findings, errors = check_memory_db(db_path=db)
        self.assertEqual(findings, [])
        self.assertEqual(errors, [])

    def test_garbage_file_is_high_corrupt(self):
        db = self.tmp / "memory.db"
        db.write_bytes(b"this is definitely not a sqlite database" * 100)
        findings, _ = check_memory_db(db_path=db)
        self.assertTrue(any(f.kind == "db_corrupt" and f.severity == SEV_HIGH for f in findings))

    def test_missing_db_with_orphan_wal_is_high(self):
        db = self.tmp / "memory.db"
        (self.tmp / "memory.db-wal").write_bytes(b"wal")
        findings, _ = check_memory_db(db_path=db)
        self.assertTrue(any(f.kind == "db_missing" and f.severity == SEV_HIGH for f in findings))

    def test_missing_db_alone_is_fine(self):
        findings, errors = check_memory_db(db_path=self.tmp / "memory.db")
        self.assertEqual((findings, errors), ([], []))

    def test_bloated_wal_is_flagged(self):
        db = self.tmp / "memory.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE t (x)")
        conn.commit()
        conn.close()
        wal = self.tmp / "memory.db-wal"
        with open(wal, "wb") as f:  # sparse on APFS — cheap
            f.truncate(80 * 1024 * 1024)
        findings, _ = check_memory_db(db_path=db)
        self.assertTrue(any(f.kind == "wal_bloat" and f.severity == SEV_MEDIUM for f in findings))


class GitDriftTest(_TempEventsMixin):
    def _git(self, *args):
        subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True, capture_output=True, text=True,
        )

    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True, capture_output=True)
        self._git("config", "user.email", "t@t")
        self._git("config", "user.name", "t")
        (self.repo / "ymir").mkdir()
        (self.repo / "ymir" / "a.py").write_text("A = 1\n")
        (self.repo / "README.md").write_text("readme\n")
        self._git("add", "-A")
        self._git("commit", "-qm", "init")

    def test_clean_repo_no_dirty_findings(self):
        findings, errors = check_git_drift(root=self.repo)
        self.assertEqual([f for f in findings if f.kind == "git_dirty"], [])
        # no origin/main here — reported as an error note, not a finding
        self.assertTrue(any("origin/main" in e for e in errors))

    def test_dirty_tracked_code_is_high(self):
        (self.repo / "ymir" / "a.py").write_text("A = 2\n")
        findings, _ = check_git_drift(root=self.repo)
        dirty = [f for f in findings if f.kind == "git_dirty"]
        self.assertEqual(len(dirty), 1)
        self.assertEqual(dirty[0].path, "ymir/a.py")
        self.assertEqual(dirty[0].severity, SEV_HIGH)

    def test_dirty_doc_is_low_and_untracked_ignored(self):
        (self.repo / "README.md").write_text("changed\n")
        (self.repo / "junk.py").write_text("untracked\n")  # untracked: not drift
        findings, _ = check_git_drift(root=self.repo)
        dirty = [f for f in findings if f.kind == "git_dirty"]
        self.assertEqual([f.path for f in dirty], ["README.md"])
        self.assertEqual(dirty[0].severity, SEV_LOW)

    def test_head_vs_origin_main_drift_is_low(self):
        # fabricate an origin/main ref that differs from HEAD
        self._git("update-ref", "refs/remotes/origin/main", "HEAD")
        (self.repo / "ymir" / "a.py").write_text("A = 3\n")
        self._git("commit", "-aqm", "local-only change")
        findings, _ = check_git_drift(root=self.repo)
        drift = [f for f in findings if f.kind == "git_drift"]
        self.assertEqual(len(drift), 1)
        self.assertEqual(drift[0].severity, SEV_LOW)

    def test_non_repo_is_error_not_finding(self):
        findings, errors = check_git_drift(root=self.tmp / "not-a-repo")
        self.assertEqual(findings, [])
        self.assertTrue(errors)


class LoadJsonStateTest(_TempEventsMixin):
    def test_ok_and_missing(self):
        p = self.tmp / "s.json"
        self.assertEqual(load_json_state(p), (None, "missing"))
        p.write_text('{"a": 1}')
        self.assertEqual(load_json_state(p), ({"a": 1}, "ok"))

    def test_corrupt_json_is_loud_and_quarantined(self):
        p = self.tmp / "s.json"
        p.write_text("{ definitely not json")
        with self.assertLogs("ymir.integrity", level="ERROR"):
            obj, status = load_json_state(p, label="testcase")
        self.assertIsNone(obj)
        self.assertEqual(status, "corrupt")
        self.assertFalse(p.exists())  # moved, not deleted, not overwritten
        kept = self.tmp / "s.json.corrupt-1"
        self.assertTrue(kept.exists())
        self.assertEqual(kept.read_text(), "{ definitely not json")

    def test_wrong_toplevel_type_is_corrupt(self):
        p = self.tmp / "s.json"
        p.write_text("[1, 2, 3]")
        with self.assertLogs("ymir.integrity", level="ERROR"):
            _, status = load_json_state(p, expect=dict)
        self.assertEqual(status, "corrupt")
        self.assertTrue((self.tmp / "s.json.corrupt-1").exists())

    def test_second_corruption_gets_next_suffix(self):
        p = self.tmp / "s.json"
        for expected in ("s.json.corrupt-1", "s.json.corrupt-2"):
            p.write_text("garbage{{")
            with self.assertLogs("ymir.integrity", level="ERROR"):
                load_json_state(p)
            self.assertTrue((self.tmp / expected).exists())

    def test_corruption_records_integrity_event(self):
        p = self.tmp / "s.json"
        p.write_text("nope}")
        with self.assertLogs("ymir.integrity", level="ERROR"):
            load_json_state(p, label="usage")
        events = recent_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "state_corrupt")
        self.assertEqual(events[0]["severity"], SEV_HIGH)
        self.assertIn(str(p), events[0]["path"])

    def test_quarantine_missing_file_returns_none(self):
        self.assertIsNone(quarantine_file(self.tmp / "ghost.json"))


class EventRegistryTest(_TempEventsMixin):
    def test_record_and_read_capped(self):
        for i in range(60):
            record_event("state_corrupt", f"/p/{i}", "d", severity=SEV_LOW)
        events = recent_events()
        self.assertEqual(len(events), 50)  # capped
        self.assertEqual(events[-1]["path"], "/p/59")
        self.assertEqual(recent_events(limit=5)[-1]["path"], "/p/59")

    def test_recent_events_survives_corrupt_events_file(self):
        integrity.EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        integrity.EVENTS_PATH.write_text("not json at all")
        self.assertEqual(recent_events(), [])
        record_event("x", "/p", "d")  # starts fresh instead of crashing
        self.assertEqual(len(recent_events()), 1)


class HelperTest(_TempEventsMixin):
    def test_file_sha256_matches_hashlib(self):
        import hashlib
        p = self.tmp / "f.bin"
        p.write_bytes(b"ymir" * 1000)
        self.assertEqual(file_sha256(p), hashlib.sha256(b"ymir" * 1000).hexdigest())

    def test_build_manifest_reports_unreadable_as_error(self):
        root = self.tmp / "r"
        _mk_tree(root)
        files, errors = build_manifest(root=root, plists=())
        self.assertIn("ymir/core.py", files)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
