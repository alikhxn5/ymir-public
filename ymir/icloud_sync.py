"""iCloud brain-backup layer for Ymir.

Ymir's "brain" — the SQLite memory DB, config.json, and the small JSON state
files under data/ — is periodically mirrored into iCloud Drive so it backs up
off-machine and can be restored on another Mac (the Studio) later.

CRITICAL: the live WAL SQLite database at data/memory.db must NEVER be synced
directly through iCloud Drive. iCloud can evict/placeholder it and corrupt it.
So the live data/ directory stays LOCAL and untouched; we periodically export a
*consistent snapshot* INTO iCloud using SQLite's online-backup API (via
Memory.backup_to), and copy only the small, stable JSON state files.

Everything here is resilient: if iCloud Drive is unavailable (iCloud off,
signed out), we log a clear warning and no-op — a backup failure must never
affect the daemon.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
from pathlib import Path

from . import log
from .config import DATA, ROOT, Config
from .integrity import file_sha256
from .memory import Memory
from .util import write_json_atomic

# Keys whose STRING values are secrets and must be blanked before a copy of
# config.json leaves the machine for iCloud. Matches anthropic_api_key, web.token
# (the tailnet bearer), and any plugin api key/secret/password. Numeric fields
# like limits.daily_token_cap are left intact (only string values are redacted).
_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|access[_-]?key|"
    r"client[_-]?secret|bearer|credential)",
    re.IGNORECASE,
)
# Guest and club configuration contains names, owner-written persona notes,
# delivery handles, locations, job preferences and group identifiers. Those
# fields are not credentials, so the secret-key matcher cannot catch them, but
# the product promises that this data remains on the source machine.
_LOCAL_ONLY_CONFIG_KEYS = frozenset({"guests", "kinbrief", "clubroom"})


def _redact_secrets(obj):
    """Recursively blank string values under secret-looking keys."""
    if isinstance(obj, dict):
        return {
            k: (
                {"_redacted": "local-only configuration"}
                if k in _LOCAL_ONLY_CONFIG_KEYS
                else ""
                if (_SECRET_KEY_RE.search(k) and isinstance(v, str))
                else _redact_secrets(v)
            )
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_secrets(v) for v in obj]
    return obj

_log = log.get("icloud_sync")

# iCloud Drive base (the local mirror macOS keeps in sync).
ICLOUD_BASE = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
YMIR_DIR = ICLOUD_BASE / "Ymir"
BACKUP_DIR = YMIR_DIR / "backup"

# The backup set is DISCOVERED (every data/*.json), not hardcoded — a stale
# hardcoded list is how eight files drifted to twenty with nobody noticing.
# Files that must NOT go to iCloud are listed here explicitly, with reasons.
EXCLUDE_STATE_FILES = frozenset({
    # Status of the backup job itself — restoring it is circular/meaningless.
    "icloud_backup_status.json",
    # Guest state. The terms every guest accepts say their data is "stored on
    # Alikhan's machine" and names exactly two third parties (Cloudflare for
    # transport, Anthropic for the replies). Sweeping the consent ledger and
    # usage counters — guest names, user-agent strings, timestamps — into Apple
    # iCloud would add a third. Transcripts already sit one level down in
    # data/guests/, which this non-recursive glob never sees.
    "guests_consent.json",
    "guests_usage.json",
    # The clubroom rollout promises its shared decisions, tasks and dates
    # never leave this machine. Its state is top-level, so it must be named
    # explicitly unlike the nested guest transcripts.
    "clubroom.json",
})
# Safety valve: data/*.json files are small state blobs; anything huge is
# either not state or not healthy, and iCloud-syncing it risks eviction pain.
MAX_STATE_FILE_BYTES = 10 * 1024 * 1024

# Where each backup attempt records its outcome (locally, atomic) so the
# monitoring layer can alert on "backups have been failing/off for days"
# instead of the old behavior: silently never scheduled.
STATUS_FILE = "icloud_backup_status.json"


def discover_state_files(data_dir: Path | None = None) -> list[str]:
    """Every backup-worthy JSON state file currently in data/ (sorted).

    Self-maintaining: a new plugin's state file is picked up on the next
    backup run with zero code changes. Quarantined *.corrupt-<n> files and
    dotfiles are naturally excluded by the *.json glob."""
    d = Path(data_dir or DATA)
    out: list[str] = []
    try:
        for p in sorted(d.glob("*.json")):
            if p.name in EXCLUDE_STATE_FILES or not p.is_file():
                continue
            try:
                if p.stat().st_size > MAX_STATE_FILE_BYTES:
                    _log.warning(
                        "state file %s is %dB (> %dB cap) — not backing up",
                        p.name, p.stat().st_size, MAX_STATE_FILE_BYTES,
                    )
                    continue
            except OSError:
                continue
            out.append(p.name)
    except OSError as e:
        _log.warning("could not scan %s for state files: %s", d, e)
    return out


class ICloudSync:
    """Continuously mirror Ymir's brain into iCloud Drive.

    Usage:
        syncer = ICloudSync(cfg, memory)
        syncer.schedule(scheduler)   # registers the periodic backup job
    """

    def __init__(self, cfg: Config, memory: Memory):
        self._cfg = cfg
        self._memory = memory
        block = {}
        if isinstance(cfg.extras, dict):
            block = cfg.extras.get("icloud_sync", {}) or {}
        self._settings: dict = block

    # ---------------------------------------------------------------- config

    @property
    def enabled(self) -> bool:
        return bool(self._settings.get("enabled", True))

    @property
    def every_hours(self) -> float:
        try:
            return float(self._settings.get("every_hours", 6))
        except (TypeError, ValueError):
            return 6.0

    @staticmethod
    def icloud_available() -> bool:
        """True if the iCloud Drive local mirror exists (iCloud on & signed in)."""
        return ICLOUD_BASE.is_dir()

    # ---------------------------------------------------------------- backup

    def _backup_now_blocking(self) -> dict:
        """Blocking backup implementation — run in a thread by backup_now()."""
        if not self.icloud_available():
            _log.warning(
                "iCloud Drive not found at %s — is iCloud on? skipping backup "
                "(will retry on the next scheduled run)",
                ICLOUD_BASE,
            )
            result = {"ok": False, "reason": "icloud_unavailable"}
            self._write_status(result)
            return result

        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        started = time.time()
        copied: list[str] = []
        errors: list[str] = []
        checksums: dict[str, dict] = {}

        def _note_checksum(name: str) -> None:
            """sha256 the file as it landed in the backup dir (that is what a
            future restore must verify against)."""
            try:
                p = BACKUP_DIR / name
                checksums[name] = {"sha256": file_sha256(p), "bytes": p.stat().st_size}
            except OSError as e:
                errors.append(f"{name}: checksum failed: {e}")

        # (a) Consistent DB snapshot via SQLite online-backup — never a raw
        # copy of the live WAL db.
        db_ok = False
        try:
            self._memory.backup_to(BACKUP_DIR / "memory.db")
            db_ok = True
            copied.append("memory.db")
            _note_checksum("memory.db")
        except Exception as e:  # noqa: BLE001
            _log.exception("memory backup failed")
            errors.append(f"memory.db: {e}")

        # (b) config.json — redact the anthropic_api_key in the copy.
        try:
            self._copy_redacted_config()
            copied.append("config.json")
            _note_checksum("config.json")
        except FileNotFoundError:
            _log.info("config.json not present — skipping")
        except Exception as e:  # noqa: BLE001
            _log.exception("config.json backup failed")
            errors.append(f"config.json: {e}")

        # (b cont.) every JSON state file discovered in data/ (self-
        # maintaining set — see discover_state_files / EXCLUDE_STATE_FILES).
        # The previous run's manifest lets us delta-skip unchanged files:
        # re-copying an identical file just makes iCloud re-upload it.
        prev_checksums: dict[str, dict] = {}
        try:
            m = json.loads((BACKUP_DIR / "manifest.json").read_text())
            if isinstance(m, dict) and isinstance(m.get("checksums"), dict):
                prev_checksums = m["checksums"]
        except (OSError, ValueError):
            pass
        unchanged = 0
        for name in discover_state_files():
            src = DATA / name
            if not src.exists():
                continue
            try:
                dst = BACKUP_DIR / name
                # Delta-skip: size+mtime as a cheap pre-filter (copy2 below
                # preserves both), then sha256 against the previous manifest.
                # A byte-identical file is not re-copied but still lands in
                # the new manifest, so restore verifies it exactly as before.
                prev = prev_checksums.get(name) or {}
                st = src.stat()
                if (
                    prev.get("sha256")
                    and prev.get("bytes") == st.st_size
                    and dst.is_file()
                ):
                    dstat = dst.stat()
                    if (
                        dstat.st_size == st.st_size
                        and dstat.st_mtime_ns == st.st_mtime_ns
                        and file_sha256(src) == prev["sha256"]
                    ):
                        copied.append(name)
                        checksums[name] = {
                            "sha256": prev["sha256"], "bytes": st.st_size,
                        }
                        unchanged += 1
                        continue
                # temp+replace: opening an evicted iCloud placeholder for
                # write raises EDEADLK; a rename over it does not.
                tmp = dst.with_name(dst.name + ".tmp")
                shutil.copy2(src, tmp)
                tmp.replace(dst)
                copied.append(name)
                _note_checksum(name)
            except Exception as e:  # noqa: BLE001
                _log.exception("state file %s backup failed", name)
                errors.append(f"{name}: {e}")

        # (c) manifest.json with timestamps + per-file sha256 checksums.
        # restore_from_icloud verifies these before copying anything back.
        manifest = {
            "manifest_version": 2,
            "generated_ts": started,
            "generated_iso": time.strftime(
                "%Y-%m-%dT%H:%M:%S%z", time.localtime(started)
            ),
            "hostname": _hostname(),
            "db_snapshot_ok": db_ok,
            "files": sorted(copied),
            "checksums": checksums,
            "errors": errors,
            "note": (
                "Ymir brain backup. To restore on a new machine (e.g. the Mac "
                "Studio): install Ymir, then call "
                "ICloudSync(cfg, memory).restore_from_icloud() (or copy this "
                "folder's contents into <repo>/data/). memory.db here is a "
                "consistent single-file snapshot — it becomes the live DB and "
                "WAL/-shm files are recreated automatically on first open. "
                "config.json has its anthropic_api_key redacted; set the real "
                "key via YMIR_ANTHROPIC_KEY or edit config.json after restore."
            ),
        }
        try:
            # write_json_atomic = temp in the same dir + os.replace, which is
            # also the safe pattern over evicted iCloud placeholders.
            write_json_atomic(BACKUP_DIR / "manifest.json", manifest, indent=2)
        except Exception as e:  # noqa: BLE001
            _log.exception("manifest write failed")
            errors.append(f"manifest.json: {e}")

        _log.info(
            "icloud backup complete %s",
            log.kv(
                files=len(copied),
                unchanged=unchanged,
                db=db_ok,
                errors=len(errors),
                took=f"{time.time() - started:.2f}s",
            ),
        )
        result = {
            "ok": not errors, "files": copied, "unchanged": unchanged,
            "errors": errors,
        }
        self._write_status(result)
        return result

    def _write_status(self, result: dict) -> None:
        """Record the outcome of a backup attempt locally (atomic, best-
        effort) so monitoring can flag stale/failing backups — the old
        failure mode was 'never scheduled, never alerted'."""
        now = time.time()
        status = {
            "ts": now,
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
            "ok": bool(result.get("ok")),
            "reason": result.get("reason", ""),
            "files": len(result.get("files", []) or []),
            "errors": list(result.get("errors", []) or [])[:10],
            "backup_dir": str(BACKUP_DIR),
        }
        try:
            write_json_atomic(DATA / STATUS_FILE, status, indent=1)
        except Exception:  # noqa: BLE001 — status is advisory, never fatal
            _log.debug("backup status write failed", exc_info=True)

    def _copy_redacted_config(self) -> None:
        src = ROOT / "config.json"
        text = src.read_text()  # raises FileNotFoundError if missing
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            # Can't parse to redact safely — do NOT copy a file that may leak
            # the key. Write a placeholder instead.
            _log.warning("config.json not valid JSON — writing redacted stub")
            write_json_atomic(
                BACKUP_DIR / "config.json",
                {"_note": "source config.json was unparseable"},
                indent=2,
            )
            return
        # Redact ALL secrets, not just anthropic_api_key: config.json also holds
        # web.token (the tailnet web-app bearer) and may hold plugin API keys.
        # Uploading any of them to iCloud in cleartext is the leak.
        data = _redact_secrets(data)
        write_json_atomic(BACKUP_DIR / "config.json", data, indent=2)

    async def backup_now(self) -> dict:
        """Produce one backup into iCloud. Safe: all blocking IO is off-loop."""
        return await asyncio.to_thread(self._backup_now_blocking)

    # --------------------------------------------------------------- restore

    def restore_from_icloud(
        self, dest: Path | None = None, apply: bool = False
    ) -> str:
        """Restore the iCloud backup into a local data/ directory.

        MANUAL use only (e.g. on the Studio). This is NOT wired into the
        scheduler and never runs automatically. By default it only *describes*
        the steps and returns them; pass apply=True to actually copy files.

        The restored memory.db is a consistent single-file snapshot; on first
        open Ymir/SQLite recreates the -wal/-shm sidecars, so you must NOT copy
        any stale -wal/-shm from elsewhere.
        """
        dest = Path(dest or DATA)
        steps = [
            "Ymir iCloud restore",
            f"  source : {BACKUP_DIR}",
            f"  target : {dest}",
            "",
            "Manual steps (or call with apply=True):",
            "  1. Stop Ymir on the target machine (launchctl unload / kill).",
            f"  2. Ensure {dest} exists and contains NO live memory.db-wal/-shm.",
            f"  3. Copy {BACKUP_DIR}/memory.db -> {dest}/memory.db",
            "  4. Copy the JSON state files (config.json, usage.json, ...)",
            f"     from {BACKUP_DIR} into {dest} as desired (apply=True",
            "     verifies each file against the manifest sha256 first).",
            "  5. Restore the real anthropic_api_key (it is redacted in the",
            "     backup): set YMIR_ANTHROPIC_KEY or edit config.json.",
            "  6. Start Ymir — SQLite recreates -wal/-shm on first open.",
        ]
        if not apply:
            return "\n".join(steps)

        # Actually perform the restore.
        if not BACKUP_DIR.is_dir():
            return f"No backup found at {BACKUP_DIR} — nothing to restore."
        dest.mkdir(parents=True, exist_ok=True)
        # Guard: refuse if a live WAL is present at the target.
        for stale in ("memory.db-wal", "memory.db-shm"):
            if (dest / stale).exists():
                return (
                    f"Refusing to restore: live {stale} present at {dest}. "
                    "Stop Ymir and remove it first."
                )

        # Load the manifest's checksums — a file that does not hash to what
        # the backup recorded (bitrot, partial iCloud sync, tampering) is
        # SKIPPED, never silently restored.
        checksums: dict = {}
        try:
            m = json.loads((BACKUP_DIR / "manifest.json").read_text())
            if isinstance(m, dict) and isinstance(m.get("checksums"), dict):
                checksums = m["checksums"]
        except (OSError, ValueError):
            pass
        if not checksums:
            _log.warning(
                "backup manifest has no checksums (pre-v2 backup?) — "
                "restoring WITHOUT verification"
            )

        restored: list[str] = []
        corrupt: list[str] = []
        unverified: list[str] = []
        for src in sorted(BACKUP_DIR.iterdir()):
            if src.name == "manifest.json" or src.is_dir():
                continue
            if src.name.endswith(".tmp"):
                continue  # leftover from an interrupted copy — never restore
            expected = (checksums.get(src.name) or {}).get("sha256")
            if expected:
                try:
                    actual = file_sha256(src)
                except OSError as e:
                    _log.error("restore: cannot hash %s (%s) — skipping", src.name, e)
                    corrupt.append(src.name)
                    continue
                if actual != expected:
                    _log.error(
                        "restore: CHECKSUM MISMATCH for %s — backup copy is "
                        "corrupt or tampered; skipping", src.name,
                    )
                    corrupt.append(src.name)
                    continue
            elif checksums:
                # manifest has checksums but not for this file — restore it,
                # flagged, so a foreign file dropped into the backup dir is
                # at least visible.
                unverified.append(src.name)
            shutil.copy2(src, dest / src.name)
            restored.append(src.name)

        report = "Restored into {}: {}".format(dest, ", ".join(sorted(restored)) or "(nothing)")
        if corrupt:
            report += (
                "\nSKIPPED (checksum mismatch — corrupt/tampered, NOT restored): "
                + ", ".join(sorted(corrupt))
            )
        if unverified:
            report += (
                "\nWARNING (restored without a manifest checksum): "
                + ", ".join(sorted(unverified))
            )
        if not checksums:
            report += "\nWARNING: no checksums in manifest — nothing was verified."
        return report

    # -------------------------------------------------------------- schedule

    def schedule(self, scheduler) -> None:
        """Register the periodic 'icloud_backup' job whenever enabled.

        The job is registered even if iCloud Drive is unavailable at boot —
        each run re-checks availability and no-ops with a logged warning +
        a status-file record, so a signed-out iCloud at boot means RETRIES
        and visible failures, not backups silently off forever."""
        if not self.enabled:
            _log.info("icloud_sync disabled by config — not scheduling")
            return
        if not self.icloud_available():
            _log.warning(
                "iCloud Drive not found at %s — scheduling backup anyway; "
                "each run will retry until iCloud is back (is iCloud on?)",
                ICLOUD_BASE,
            )
        scheduler.register(
            "icloud_backup",
            self.backup_now,
            every_hours=self.every_hours,
        )
        _log.info(
            "icloud backup scheduled %s",
            log.kv(every_hours=self.every_hours, dir=str(BACKUP_DIR)),
        )


def _hostname() -> str:
    try:
        import socket

        return socket.gethostname()
    except Exception:  # noqa: BLE001
        return "unknown"
