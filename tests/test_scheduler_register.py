"""Focused tests for scheduler job registration."""

from __future__ import annotations

import unittest

from ymir.scheduler import Scheduler


async def _noop() -> None:
    return None


class SchedulerRegisterTest(unittest.TestCase):
    def test_duplicate_job_name_rejected(self) -> None:
        scheduler = Scheduler()
        scheduler.register("brief", _noop, every_hours=1)
        with self.assertRaises(ValueError):
            scheduler.register("brief", _noop, at_hour=7)
        # The original registration survives; only the duplicate is refused.
        self.assertEqual(len(scheduler.jobs), 1)
        self.assertEqual(scheduler.jobs[0].every_hours, 1)


if __name__ == "__main__":
    unittest.main()
