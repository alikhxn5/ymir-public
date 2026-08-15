"""ymir.icloud_sync — discovery-based backup set, secret redaction, manifest
checksums, verified restore, and retry-on-unavailable scheduling.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_icloud_sync -v

All paths (DATA/ROOT/ICLOUD_BASE/BACKUP_DIR) are patched into temp dirs —
the live data/ directory and the real iCloud backup are never touched.
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path

import ymir.icloud_sync as ics
from ymir.config import Config
from ymir.integrity import file_sha256
from ymir.memory import Memory

TOKEN = "tailnet-bearer-XYZZY-donotleak"
APIKEY = "sk-ant-donotleak-000"


class FakeScheduler:
    def __init__(self):
        self.registered: list[tuple] = []

    def register(self, name, run, every_hours=None, at_hour=None):
        self.registered.append((name, every_hours, at_hour))


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "repo"
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        self.icloud = base / "icloud"  # only exists if a test creates it
        self.backup = self.icloud / "Ymir" / "backup"

        self._orig = {
            n: getattr(ics, n)
            for n in ("DATA", "ROOT", "ICLOUD_BASE", "YMIR_DIR", "BACKUP_DIR")
        }
        ics.DATA = self.data
        ics.ROOT = self.root
        ics.ICLOUD_BASE = self.icloud
        ics.YMIR_DIR = self.icloud / "Ymir"
        ics.BACKUP_DIR = self.backup
        self.addCleanup(self._restore)

        self.memory = Memory(path=self.data / "memory.db")
        self.addCleanup(self.memory.close)
        self.memory.add("chat", "user", "remember this")

    def _restore(self):
        for k, v in self._orig.items():
            setattr(ics, k, v)

    def _syncer(self, extras: dict | None = None) -> ics.ICloudSync:
        return ics.ICloudSync(Config(extras=extras or {}), self.memory)

    def _write_config(self, obj) -> None:
        (self.root / "config.json").write_text(
            obj if isinstance(obj, str) else json.dumps(obj)
        )


class DiscoveryTest(_Base):
    def test_discovers_all_json_state_files_sorted(self):
        for name in (
            "selfmonitor_state.json", "markets_state.json", "usage.json",
            "imessage.state.json", "prefs.json", "workouts_seen.json",
        ):
            (self.data / name).write_text("{}")
        (self.data / "ymir.log").write_text("not json")  # non-json: skipped
        (self.data / "memory.db-wal").write_bytes(b"x")  # never in the set
        found = ics.discover_state_files(self.data)
        self.assertEqual(found, sorted(found))
        self.assertIn("selfmonitor_state.json", found)
        self.assertIn("imessage.state.json", found)
        self.assertNotIn("ymir.log", found)

    def test_exclude_list_and_size_cap_respected(self):
        (self.data / "usage.json").write_text("{}")
        (self.data / ics.STATUS_FILE).write_text("{}")  # explicit exclude
        big = self.data / "huge.json"
        with open(big, "wb") as f:  # sparse — cheap
            f.truncate(ics.MAX_STATE_FILE_BYTES + 1)
        found = ics.discover_state_files(self.data)
        self.assertEqual(found, ["usage.json"])

    def test_guest_state_never_leaves_the_machine(self):
        # The terms every guest accepts say their data is stored on the owner's
        # machine and name exactly two third parties (Cloudflare, Anthropic).
        # Sweeping the consent ledger / usage counters into Apple iCloud would
        # add a third and contradict the disclosure.
        (self.data / "usage.json").write_text("{}")
        (self.data / "guests_consent.json").write_text("{}")
        (self.data / "guests_usage.json").write_text("{}")
        (self.data / "guests").mkdir()
        (self.data / "guests" / "wilma.json").write_text("{}")
        (self.data / "guests" / "wilma_prefs.json").write_text("{}")
        found = ics.discover_state_files(self.data)
        self.assertEqual(found, ["usage.json"])
        self.assertNotIn("guests_consent.json", found)
        self.assertNotIn("guests_usage.json", found)
        self.assertNotIn("wilma.json", found)   # glob is non-recursive
        self.assertNotIn("wilma_prefs.json", found)  # her chat-set prefs too

    def test_clubroom_state_never_leaves_the_machine(self):
        (self.data / "usage.json").write_text("{}")
        (self.data / "clubroom.json").write_text(
            '{"decisions":[{"text":"private board decision"}]}')
        found = ics.discover_state_files(self.data)
        self.assertEqual(found, ["usage.json"])
        self.assertNotIn("clubroom.json", found)

    def test_quarantined_corrupt_files_not_globbed(self):
        (self.data / "usage.json.corrupt-1").write_text("junk")
        self.assertEqual(ics.discover_state_files(self.data), [])


# --------------------------------------------------------------------------- #
# Backup-vs-local-only classification. The backup set is default-INCLUDE
# (discovery based), so a brand-new state file silently starts flowing to
# iCloud unless someone rules on it. This ledger forces that ruling: every
# top-level data/*.json name the codebase writes must appear in exactly one
# of the two sets below, and an unclassified newcomer fails the tests.

BACKED_UP = frozenset({
    "almanac_state.json",
    "billys_lowstock.json", "billys_summary.json", "bizreviews_state.json",
    "chiefofstaff_state.json", "commerce_ledger_state.json",
    "congress_legislators.json", "congress_state.json", "deadline_watch.json",
    "edgar_ciks.json", "facts_extract_state.json", "finance.json",
    "gates.json", "health_monitor.json", "imessage.state.json",
    "insiders_state.json", "instagram_state.json", "integrity_events.json",
    "integrity_manifest.json", "kernel_checkpoints.json", "ledger.json",
    "life.json", "markets_open_brief.json", "markets_state.json",
    "meds_state.json",
    "morningbrief_state.json", "nightshift_queue.json", "prefs.json",
    "proactive_state.json", "provider_health.json", "schedule.json",
    # radar_health.json, radar_mail_seen.json and radar_seen.json were
    # classified here by 4abb480 (2026-08-13) ahead of the plugin that writes
    # them, which is still on the `radar` branch. The staleness half of this
    # test caught that and main has been red since, so they come back with the
    # plugin rather than sitting here describing a file nothing produces.
    "selfmonitor_state.json", "selfupdate_notified.json",
    "selfupdate_state.json", "soundcloud_failed.json",
    "soundcloud_feeds.json", "soundcloud_sc2music.json",
    "soundcloud_seen.json", "usage.json", "valuewatch_state.json",
    "voice_profile.json", "watchlist.json", "weeklypost.state.json",
    "workouts_seen.json", "worldbrief_state.json", "wsbbuzz_state.json",
})
# Must stay on this machine (see EXCLUDE_STATE_FILES for the reasons):
# guest consent/usage ledgers, clubroom state, the backup job's own status.
LOCAL_ONLY = frozenset({
    "clubroom.json",
    "guests_consent.json",
    "guests_usage.json",
    "icloud_backup_status.json",
})
# Names built from variables, invisible to the DATA / "x.json" scan below:
# guestweb writes base / "guests_consent.json" (base defaults to DATA) and
# icloud_sync writes DATA / STATUS_FILE.
SCAN_SUPPLEMENT = frozenset({
    "guests_consent.json", "guests_usage.json", "icloud_backup_status.json",
})
_STATE_LITERAL_RE = re.compile(r'DATA\s*/\s*"([A-Za-z0-9_.-]+\.json)"')


def _codebase_state_files() -> set[str]:
    """Every top-level data/*.json name referenced as a DATA / "..." literal
    anywhere in the ymir package, plus the variable-built supplement."""
    names = set(SCAN_SUPPLEMENT)
    for py in sorted(Path(ics.__file__).resolve().parent.rglob("*.py")):
        try:
            names.update(_STATE_LITERAL_RE.findall(py.read_text()))
        except OSError:
            continue
    return names


class ClassificationTest(unittest.TestCase):
    """A state file nobody classified must fail loudly here, not quietly
    start syncing to iCloud. Guest transcripts are protected only by
    directory nesting (data/guests/), so the top-level ledger is the guard."""

    def test_every_codebase_state_file_is_classified(self):
        scanned = _codebase_state_files()
        self.assertGreater(len(scanned), 40, "source scan looks broken")
        self.assertFalse(BACKED_UP & LOCAL_ONLY)
        unclassified = scanned - BACKED_UP - LOCAL_ONLY
        self.assertFalse(
            unclassified,
            "state file(s) with no backup-vs-local-only ruling: "
            f"{sorted(unclassified)}. Decide whether each may leave the "
            "machine, then add it to BACKED_UP or LOCAL_ONLY here (and to "
            "EXCLUDE_STATE_FILES in ymir/icloud_sync.py if it stays local).",
        )
        stale = (BACKED_UP | LOCAL_ONLY) - scanned
        self.assertFalse(
            stale,
            f"classified but no longer written anywhere: {sorted(stale)}",
        )

    def test_local_only_class_is_exactly_the_exclude_list(self):
        self.assertEqual(LOCAL_ONLY, ics.EXCLUDE_STATE_FILES)

    def test_discovery_over_every_known_file_matches_classification(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for name in BACKED_UP | LOCAL_ONLY:
                (d / name).write_text("{}")
            self.assertEqual(ics.discover_state_files(d), sorted(BACKED_UP))


class BackupTest(_Base):
    def setUp(self):
        super().setUp()
        self.icloud.mkdir(parents=True)

    def test_backup_covers_discovered_files_with_checksums(self):
        self._write_config({"web": {"token": TOKEN}})
        for name in ("selfmonitor_state.json", "chiefofstaff_state.json"):
            (self.data / name).write_text(json.dumps({"seen": [name]}))
        res = self._syncer()._backup_now_blocking()
        self.assertTrue(res["ok"], res)
        for name in ("memory.db", "config.json", "selfmonitor_state.json",
                     "chiefofstaff_state.json"):
            self.assertIn(name, res["files"])
            self.assertTrue((self.backup / name).exists())
        manifest = json.loads((self.backup / "manifest.json").read_text())
        self.assertEqual(manifest["manifest_version"], 2)
        for name in res["files"]:
            expected = manifest["checksums"][name]["sha256"]
            self.assertEqual(expected, file_sha256(self.backup / name), name)

    def test_status_file_written_on_success(self):
        res = self._syncer()._backup_now_blocking()
        status = json.loads((self.data / ics.STATUS_FILE).read_text())
        self.assertEqual(status["ok"], res["ok"])
        self.assertGreater(status["ts"], 0)

    def test_backup_via_async_wrapper(self):
        res = asyncio.run(self._syncer().backup_now())
        self.assertTrue(res["ok"], res)

    def test_db_snapshot_is_consistent_sqlite(self):
        self._syncer()._backup_now_blocking()
        snap = Memory(path=self.backup / "memory.db")
        self.addCleanup(snap.close)
        self.assertEqual(snap.history("chat")[-1]["content"], "remember this")

    def test_unchanged_state_files_skip_the_copy_but_stay_in_manifest(self):
        (self.data / "usage.json").write_text('{"n": 1}')
        (self.data / "markets_state.json").write_text('{"cycle": 1}')
        s = self._syncer()
        first = s._backup_now_blocking()
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["unchanged"], 0)  # no previous manifest yet
        kept_ino = (self.backup / "usage.json").stat().st_ino
        # usage.json is untouched; markets_state.json grows a new revision.
        (self.data / "markets_state.json").write_text('{"cycle": 22}')
        second = s._backup_now_blocking()
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["unchanged"], 1)
        # skipped: same inode, so no temp+replace touched the backup copy...
        self.assertEqual((self.backup / "usage.json").stat().st_ino, kept_ino)
        # ...but it is still listed in the manifest with a valid checksum,
        # and the db snapshot stays unconditional.
        manifest = json.loads((self.backup / "manifest.json").read_text())
        for name in ("memory.db", "usage.json", "markets_state.json"):
            self.assertIn(name, second["files"])
            self.assertIn(name, manifest["files"])
            self.assertEqual(
                manifest["checksums"][name]["sha256"],
                file_sha256(self.backup / name), name)
        # changed file: re-copied with the new content
        self.assertEqual(
            (self.backup / "markets_state.json").read_text(), '{"cycle": 22}')


class RedactionTest(_Base):
    def setUp(self):
        super().setUp()
        self.icloud.mkdir(parents=True)

    def test_secrets_blanked_everywhere_numbers_kept(self):
        self._write_config({
            "anthropic_api_key": APIKEY,
            "web": {"token": TOKEN, "port": 8787},
            "limits": {"daily_token_cap": 2_000_000},
            "plugins": [{"api_key": "plug-secret", "name": "x"},
                        {"client_secret": "oauth-secret"}],
        })
        self._syncer()._backup_now_blocking()
        copy = json.loads((self.backup / "config.json").read_text())
        self.assertEqual(copy["anthropic_api_key"], "")
        self.assertEqual(copy["web"]["token"], "")
        self.assertEqual(copy["plugins"][0]["api_key"], "")
        self.assertEqual(copy["plugins"][1]["client_secret"], "")
        self.assertEqual(copy["web"]["port"], 8787)
        # daily_token_cap is numeric under a "token"-matching key: kept intact
        self.assertEqual(copy["limits"]["daily_token_cap"], 2_000_000)
        # no secret string anywhere in the backup dir
        for p in self.backup.rglob("*"):
            if p.is_file() and p.suffix == ".json":
                text = p.read_text()
                self.assertNotIn(TOKEN, text, p.name)
                self.assertNotIn(APIKEY, text, p.name)

    def test_unparseable_config_becomes_stub_not_leak(self):
        self._write_config('{"web": {"token": "' + TOKEN + '"')  # torn JSON
        self._syncer()._backup_now_blocking()
        text = (self.backup / "config.json").read_text()
        self.assertNotIn(TOKEN, text)
        self.assertIn("unparseable", text)

    def test_redact_secrets_unit(self):
        out = ics._redact_secrets({
            "Access-Key": "a", "nested": [{"PASSWORD": "b"}], "plain": "keep",
            "retry_count": 3,
        })
        self.assertEqual(out["Access-Key"], "")
        self.assertEqual(out["nested"][0]["PASSWORD"], "")
        self.assertEqual(out["plain"], "keep")
        self.assertEqual(out["retry_count"], 3)

    def test_guest_and_club_config_is_removed_from_the_icloud_copy(self):
        private = {
            "guests": {"people": [{"name": "Private Guest",
                                    "persona": "private context"}]},
            "kinbrief": {"location": "Private City",
                                "job_roles": ["private role"]},
            "clubroom": {"chat_identifier": "private-group-id"},
            "limits": {"daily_token_cap": 123},
        }
        self._write_config(private)
        self._syncer()._backup_now_blocking()
        copy = json.loads((self.backup / "config.json").read_text())
        marker = {"_redacted": "local-only configuration"}
        self.assertEqual(copy["guests"], marker)
        self.assertEqual(copy["kinbrief"], marker)
        self.assertEqual(copy["clubroom"], marker)
        self.assertEqual(copy["limits"]["daily_token_cap"], 123)
        text = (self.backup / "config.json").read_text()
        for secret in ("Private Guest", "private context", "Private City",
                       "private role", "private-group-id"):
            self.assertNotIn(secret, text)


class UnavailableTest(_Base):
    def test_backup_noop_with_status_when_icloud_off(self):
        # self.icloud was never created — simulates signed-out iCloud
        res = self._syncer()._backup_now_blocking()
        self.assertEqual(res, {"ok": False, "reason": "icloud_unavailable"})
        status = json.loads((self.data / ics.STATUS_FILE).read_text())
        self.assertFalse(status["ok"])
        self.assertEqual(status["reason"], "icloud_unavailable")

    def test_schedule_registers_even_when_icloud_unavailable(self):
        sched = FakeScheduler()
        self._syncer().schedule(sched)  # old code returned early here
        self.assertEqual(len(sched.registered), 1)
        self.assertEqual(sched.registered[0][0], "icloud_backup")

    def test_schedule_respects_disabled(self):
        sched = FakeScheduler()
        self._syncer({"icloud_sync": {"enabled": False}}).schedule(sched)
        self.assertEqual(sched.registered, [])


class RestoreTest(_Base):
    def setUp(self):
        super().setUp()
        self.icloud.mkdir(parents=True)
        (self.data / "usage.json").write_text('{"2026-07-27": {"input": 1, "output": 2, "by_model": {}}}')
        (self.data / "selfmonitor_state.json").write_text('{"alerted": {}}')
        self._syncer()._backup_now_blocking()
        self.dest = Path(self._tmp.name) / "restore-target"

    def test_dry_run_returns_steps_only(self):
        out = self._syncer().restore_from_icloud(dest=self.dest)
        self.assertIn("Manual steps", out)
        self.assertFalse(self.dest.exists())

    def test_apply_restores_and_verifies_checksums(self):
        out = self._syncer().restore_from_icloud(dest=self.dest, apply=True)
        self.assertIn("Restored into", out)
        self.assertNotIn("CHECKSUM", out.upper().replace("CHECKSUM MISMATCH", ""))
        for name in ("memory.db", "usage.json", "selfmonitor_state.json"):
            self.assertTrue((self.dest / name).exists(), name)
        self.assertEqual(
            json.loads((self.dest / "usage.json").read_text()),
            {"2026-07-27": {"input": 1, "output": 2, "by_model": {}}},
        )

    def test_tampered_state_file_is_skipped_and_reported(self):
        (self.backup / "usage.json").write_text('{"2026-07-27": {"input": 999999}}')
        out = self._syncer().restore_from_icloud(dest=self.dest, apply=True)
        self.assertIn("checksum mismatch", out)
        self.assertIn("usage.json", out.split("SKIPPED")[1])
        self.assertFalse((self.dest / "usage.json").exists())
        # untampered files still restored
        self.assertTrue((self.dest / "selfmonitor_state.json").exists())

    def test_tampered_db_snapshot_is_skipped(self):
        with open(self.backup / "memory.db", "ab") as f:
            f.write(b"EVIL")
        out = self._syncer().restore_from_icloud(dest=self.dest, apply=True)
        self.assertIn("memory.db", out.split("SKIPPED")[1])
        self.assertFalse((self.dest / "memory.db").exists())

    def test_foreign_file_in_backup_dir_is_flagged_unverified(self):
        (self.backup / "dropped_in.json").write_text("{}")
        out = self._syncer().restore_from_icloud(dest=self.dest, apply=True)
        self.assertIn("without a manifest checksum", out)
        self.assertIn("dropped_in.json", out)

    def test_refuses_over_live_wal(self):
        self.dest.mkdir(parents=True)
        (self.dest / "memory.db-wal").write_bytes(b"live")
        out = self._syncer().restore_from_icloud(dest=self.dest, apply=True)
        self.assertIn("Refusing to restore", out)
        self.assertFalse((self.dest / "memory.db").exists())

    def test_no_backup_dir_is_graceful(self):
        import shutil
        shutil.rmtree(self.backup)
        out = self._syncer().restore_from_icloud(dest=self.dest, apply=True)
        self.assertIn("No backup found", out)

    def test_legacy_manifest_without_checksums_warns(self):
        m = json.loads((self.backup / "manifest.json").read_text())
        del m["checksums"]
        (self.backup / "manifest.json").write_text(json.dumps(m))
        out = self._syncer().restore_from_icloud(dest=self.dest, apply=True)
        self.assertIn("nothing was verified", out)
        self.assertTrue((self.dest / "usage.json").exists())


if __name__ == "__main__":
    unittest.main()
