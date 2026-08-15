"""_uscal date math against independently known 2026/2027 dates."""

import unittest
from datetime import date, timedelta

from ymir.plugins import _uscal as u


class TestEaster(unittest.TestCase):
    def test_known_easters(self):
        self.assertEqual(u.easter(2026), date(2026, 4, 5))
        self.assertEqual(u.easter(2027), date(2027, 3, 28))
        self.assertEqual(u.easter(2024), date(2024, 3, 31))


class TestNyseHolidays(unittest.TestCase):
    def test_2026(self):
        h = u.nyse_holidays(2026)
        self.assertEqual(h[date(2026, 1, 1)], "New Year's Day")
        self.assertEqual(h[date(2026, 1, 19)], "Martin Luther King Jr. Day")
        self.assertEqual(h[date(2026, 2, 16)], "Washington's Birthday")
        self.assertEqual(h[date(2026, 4, 3)], "Good Friday")
        self.assertEqual(h[date(2026, 5, 25)], "Memorial Day")
        self.assertEqual(h[date(2026, 6, 19)], "Juneteenth")
        # July 4 2026 is a Saturday: observed Friday July 3.
        self.assertEqual(h[date(2026, 7, 3)], "Independence Day")
        self.assertNotIn(date(2026, 7, 4), h)
        self.assertEqual(h[date(2026, 9, 7)], "Labor Day")
        self.assertEqual(h[date(2026, 11, 26)], "Thanksgiving")
        self.assertEqual(h[date(2026, 12, 25)], "Christmas Day")

    def test_2027_weekend_shifts(self):
        h = u.nyse_holidays(2027)
        self.assertEqual(h[date(2027, 1, 1)], "New Year's Day")
        self.assertEqual(h[date(2027, 3, 26)], "Good Friday")
        # Juneteenth 2027 is a Saturday: observed Friday June 18.
        self.assertEqual(h[date(2027, 6, 18)], "Juneteenth")
        # July 4 2027 is a Sunday: observed Monday July 5.
        self.assertEqual(h[date(2027, 7, 5)], "Independence Day")
        # Christmas 2027 is a Saturday: observed Friday December 24.
        self.assertEqual(h[date(2027, 12, 24)], "Christmas Day")

    def test_new_years_saturday_unobserved(self):
        # Jan 1 2022 was a Saturday: NYSE took no substitute day.
        h = u.nyse_holidays(2022)
        self.assertNotIn(date(2021, 12, 31), h)
        self.assertNotIn(date(2022, 1, 1), h)


class TestFederal(unittest.TestCase):
    def test_2026_has_all_eleven(self):
        h = u.federal_holidays(2026)
        self.assertEqual(len(h), 11)
        self.assertEqual(h[date(2026, 10, 12)], "Columbus Day")
        self.assertEqual(h[date(2026, 11, 11)], "Veterans Day")
        self.assertEqual(h[date(2026, 11, 26)], "Thanksgiving")


class TestTradingDays(unittest.TestCase):
    def test_weekend_and_holiday(self):
        self.assertFalse(u.is_trading_day(date(2026, 8, 15)))  # Saturday
        self.assertFalse(u.is_trading_day(date(2026, 9, 7)))   # Labor Day
        self.assertTrue(u.is_trading_day(date(2026, 8, 13)))   # Thursday
        self.assertEqual(u.next_trading_day(date(2026, 9, 5)), date(2026, 9, 8))

    def test_early_closes(self):
        e = u.nyse_early_closes(2026)
        self.assertIn(date(2026, 11, 27), e)   # day after Thanksgiving
        self.assertIn(date(2026, 12, 24), e)   # Christmas Eve (Thursday)
        # July 3 2026 is the observed July-4 holiday, not a half day.
        self.assertNotIn(date(2026, 7, 3), e)

    def test_open_close_exist(self):
        o = u.market_open_local(date(2026, 8, 13))
        c = u.market_close_local(date(2026, 8, 13))
        self.assertLess(o, c)
        # market_open_local renders 9:30 ET in the MACHINE's zone, so the hour
        # it produces depends on where the machine is. This used to assert the
        # local hour was 8:30 or 9:30, which hardcodes US Central and Eastern
        # and fails on a clone anywhere else. A UTC CI runner was the first
        # environment to say so.
        #
        # What the module actually promises is zone-independent: a regular
        # session runs 9:30 to 16:00 Eastern, which is six and a half hours
        # however it is rendered locally.
        self.assertEqual(c - o, timedelta(hours=6, minutes=30))
        self.assertEqual((u.NYSE_OPEN_ET.hour, u.NYSE_OPEN_ET.minute), (9, 30))
        self.assertEqual((u.NYSE_CLOSE_ET.hour, u.NYSE_CLOSE_ET.minute), (16, 0))


if __name__ == "__main__":
    unittest.main()
