"""Focused tests for scheduler retry spacing."""

from __future__ import annotations

import unittest

from ymir.scheduler import BACKOFF_EXTRA_CAP_S, Job, Scheduler


async def _noop() -> None:
    return None


class SchedulerBackoffTest(unittest.TestCase):
    def setUp(self) -> None:
        self.scheduler = Scheduler()
        self.job = Job("interval", _noop, every_hours=1)

    def test_repeated_failures_add_bounded_fibonacci_delay(self) -> None:
        self.scheduler._state[self.job.name] = 1000

        self.scheduler._note_backoff(self.job)
        self.assertEqual(self.scheduler._retry_extra[self.job.name], 0)
        self.assertTrue(self.scheduler._due(self.job, 4600))

        self.scheduler._note_backoff(self.job)
        self.assertEqual(self.scheduler._retry_extra[self.job.name], 3600)
        self.assertFalse(self.scheduler._due(self.job, 8199))
        self.assertTrue(self.scheduler._due(self.job, 8200))

        for _ in range(20):
            self.scheduler._note_backoff(self.job)
        self.assertEqual(
            self.scheduler._retry_extra[self.job.name], BACKOFF_EXTRA_CAP_S
        )

    def test_success_clears_backoff(self) -> None:
        self.scheduler._note_backoff(self.job)
        self.scheduler._note_backoff(self.job)
        self.scheduler._clear_backoff(self.job.name)
        self.assertNotIn(self.job.name, self.scheduler._retry_extra)
        self.assertNotIn(self.job.name, self.scheduler._fail_counts)

    def test_daily_job_does_not_back_off(self) -> None:
        daily = Job("daily", _noop, at_hour=7)
        self.scheduler._note_backoff(daily)
        self.assertNotIn(daily.name, self.scheduler._retry_extra)


if __name__ == "__main__":
    unittest.main()
