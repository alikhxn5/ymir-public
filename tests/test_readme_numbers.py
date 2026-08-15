"""The README's "Counted scale" table must match the code it describes.

WHY THIS EXISTS (2026-08-14)
----------------------------
A rewrite of the README opened its scale section with "Every number here comes
from a command you can run. Nothing is asserted from memory." Two of the nine
numbers in it were wrong within the hour, because two doc files had been
deleted and two commits had landed. The section whose entire premise was that
its figures are reproducible was the section that drifted first.

It also claimed `scripts/healthcheck.sh` pinned the plugin and intent counts.
It does not. The health check asserts that no two plugins claim the same intent
and prints the plugin count; it never compares either number to anything. The
README described a guard that did not exist, which is worse than describing no
guard at all.

So the guard exists now, and it is this file. It parses the table out of
README.md and checks each row. The README says the suite goes red when the two
disagree, and that sentence is true because of this test.

Design notes, since the obvious version of this test is a bad one:

  * Volatile counts are NOT in the table. Tracked files and commit totals move
    with every commit, so pinning them exactly would mean a test that fails on
    every push, which trains everyone to ignore it.
  * Line counts are checked within 5%, and the README states them rounded
    ("about 58,000"). An exact line count is precision the reader does not need
    and the repo cannot hold still.
  * The test-method count is a FLOOR. The README says "at least 3,500". Tests
    get added; that should never break the build.

Fully offline: reads files and imports the plugin package. No network, no
`claude -p`.
"""

from __future__ import annotations

import pathlib
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
README = REPO / "README.md"

#: Rows are "| label | value | ... |". The value column is what is checked.
_ROW = re.compile(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|")


def _table() -> dict:
    """The Counted scale table as {label: raw value string}."""
    text = README.read_text()
    start = text.index("## Counted scale")
    end = text.index("\n## ", start + 1)
    rows = {}
    for line in text[start:end].splitlines():
        m = _ROW.match(line)
        if not m:
            continue
        label, value = m.group(1).strip(), m.group(2).strip()
        if not label or set(label) <= set("- ") or label.startswith("---"):
            continue
        rows[label] = value
    return rows


def _int(s: str) -> int:
    """First integer in a cell, commas stripped: "about 58,000 lines" -> 58000."""
    m = re.search(r"[\d,]+", s)
    if not m:
        raise AssertionError("no number in %r" % s)
    return int(m.group(0).replace(",", ""))


class ReadmeNumbersMatchReality(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = _table()
        if not cls.rows:
            raise unittest.SkipTest("no Counted scale table found in README.md")

    def cell(self, label: str) -> str:
        self.assertIn(label, self.rows,
                      "README's Counted scale table lost its %r row. If the row "
                      "was removed on purpose, remove its check here too." % label)
        return self.rows[label]

    # ------------------------------------------------------------- exact

    def test_plugin_and_intent_counts_are_exact(self):
        from ymir.plugins.base import discover
        plugins = discover()
        intents = {i for p in plugins for i in p.intents}
        self.assertEqual(_int(self.cell("plugins")), len(plugins),
                         "README plugin count is stale")
        self.assertEqual(_int(self.cell("routable intents")), len(intents),
                         "README intent count is stale")

    def test_test_file_count_is_at_least_what_the_readme_claims(self):
        """A floor, not an exact figure. The published tree is a curated
        subset (scripts/public-exclude.txt) and carries fewer test files than
        this repo, so an exact count could not hold in both."""
        n = len(list((REPO / "tests").glob("*.py")))
        claimed = _int(self.cell("test files"))
        self.assertGreaterEqual(
            n, claimed,
            "README claims at least %d test files, found %d" % (claimed, n))

    # -------------------------------------------------------------- floor

    def test_test_method_count_is_at_least_what_the_readme_claims(self):
        found = 0
        for p in (REPO / "tests").glob("*.py"):
            found += len(re.findall(r"^\s*(?:async\s+)?def test_",
                                    p.read_text(errors="ignore"), re.M))
        claimed = _int(self.cell("test methods"))
        self.assertGreaterEqual(
            found, claimed,
            "README claims at least %d test methods, found %d. Lower the "
            "claim or find the tests that went missing." % (claimed, found))

    # ---------------------------------------------------------- within 5%

    def assert_within_5pc(self, label: str, actual: int):
        claimed = _int(self.cell(label))
        drift = abs(actual - claimed) / max(actual, 1)
        self.assertLessEqual(
            drift, 0.05,
            "README says %s is about %d, actual is %d (%.1f%% off). Round the "
            "README to the nearest thousand." % (label, claimed, actual, drift * 100))

    def test_package_line_count_is_close(self):
        n = sum(len(p.read_text(errors="ignore").splitlines())
                for p in (REPO / "ymir").rglob("*.py"))
        self.assert_within_5pc("the `ymir/` package", n)

    def test_kernel_line_count_is_close(self):
        n = sum(len(p.read_text(errors="ignore").splitlines())
                for p in (REPO / "ymir" / "kernel").glob("*.py"))
        self.assert_within_5pc("the agent kernel", n)


class ReadmeDoesNotClaimGuardsThatDoNotExist(unittest.TestCase):
    """The specific false claim that prompted this file, pinned so it cannot
    come back: healthcheck.sh does not verify the README's counts."""

    def test_readme_does_not_credit_healthcheck_with_pinning_counts(self):
        text = README.read_text().lower()
        self.assertNotIn("healthcheck.sh:129-139", text,
                         "README cites healthcheck.sh as the guard on its "
                         "counts. It is not; this file is.")

    def test_readme_does_not_cite_a_file_the_published_tree_excludes(self):
        """A citation to a file nobody receives is a dead link at best.

        The README cited scripts/studio_watch.py and scripts/newsyslog-ymir.conf
        as evidence for a claim about hardcoded paths. Both are excluded from
        the published tree by scripts/public-exclude.txt, so a reader who
        followed either got nothing, and the claim they supported was about the
        very thing their exclusion had already fixed.
        """
        excl = REPO / "scripts" / "public-exclude.txt"
        if not excl.exists():
            self.skipTest("no exclusion list")
        paths = [ln.split("#", 1)[0].strip()
                 for ln in excl.read_text().splitlines()]
        paths = [p for p in paths if p and "/" in p]
        text = README.read_text()
        cited = sorted({p for p in paths if p in text})
        self.assertEqual(
            cited, [],
            "README cites files that are not in the published tree:\n  "
            + "\n  ".join(cited))

    def test_no_other_tracked_doc_restates_the_plugin_count(self):
        """Three files once carried three different plugin counts.

        README said 67, CLAUDE.md said 66, ROADMAP.md said 60, and all three
        shipped together with the README linking to the other two. A reader who
        checks one number checks them all. Only the README states the figures
        now, because only the README has a test behind it.
        """
        pattern = re.compile(r"\b\d{2,}\s+(?:auto-discovered\s+)?"
                             r"(?:plugins|intents|routable intents)\b", re.I)
        # A number explicitly marked as history is not drift. ROADMAP.md's
        # "Historical baseline: ~33 auto-discovered plugins" is a record of
        # where the project started and is supposed to stay at 33.
        historical = re.compile(r"historical|baseline|as of|originally", re.I)
        offenders = []
        for name in ("CLAUDE.md", "ROADMAP.md", "ASSUMPTIONS.md"):
            p = REPO / name
            if not p.exists():
                continue
            text = p.read_text(errors="ignore")
            lines = text.splitlines()
            for m in pattern.finditer(text):
                idx = text[:m.start()].count("\n")
                window = "\n".join(lines[max(0, idx - 2):idx + 2])
                if historical.search(window):
                    continue
                offenders.append("%s:%d: %r" % (name, idx + 1, m.group(0)))
        self.assertEqual(
            offenders, [],
            "a second file states a plugin or intent count. Point it at the "
            "README instead, which is the one place with a test behind it:\n  "
            + "\n  ".join(offenders))
