"""Offline tests for ymir.plugins._commerce — pure unit-economics math.

No network, no I/O. These exercise the money-rounding contract and the
algebraic relationships between the functions: landed cost with freight + duty,
the price_for_margin <-> margin_at_price round-trip, breakeven, reorder point,
EOQ, and ROI, plus the documented error cases.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_commerce -v
"""

from __future__ import annotations

import math
import unittest

from ymir.plugins import _commerce as commerce


class TestLandedUnitCost(unittest.TestCase):
    def test_freight_and_duty(self):
        # unit 10, qty 100, freight 250 total -> 2.50/unit, duty 15% -> 1.50,
        # extra 0.40 handling. per_unit = 10 + 2.50 + 1.50 + 0.40 = 14.40
        r = commerce.landed_unit_cost(
            unit_cost=10.0, qty=100, freight_total=250.0, duty_rate=0.15,
            extra_per_unit=0.40,
        )
        self.assertEqual(r["freight_per_unit"], 2.50)
        self.assertEqual(r["duty_per_unit"], 1.50)
        self.assertEqual(r["per_unit"], 14.40)
        self.assertEqual(r["total"], 1440.00)

    def test_total_is_per_unit_times_qty(self):
        r = commerce.landed_unit_cost(5.0, 30, freight_total=33.0, duty_rate=0.1)
        self.assertAlmostEqual(r["total"], round(r["per_unit"] * 30, 2), places=2)

    def test_no_freight_no_duty(self):
        r = commerce.landed_unit_cost(7.25, 10)
        self.assertEqual(r["per_unit"], 7.25)
        self.assertEqual(r["freight_per_unit"], 0.0)
        self.assertEqual(r["duty_per_unit"], 0.0)
        self.assertEqual(r["total"], 72.50)

    def test_rounded_to_cents(self):
        r = commerce.landed_unit_cost(10.0, 3, freight_total=10.0)  # 3.3333.../unit
        self.assertEqual(r["freight_per_unit"], 3.33)
        self.assertEqual(r["per_unit"], 13.33)

    def test_total_consistency_property(self):
        # Property: total == round(per_unit * qty, 2) and per_unit is the sum of
        # the rounded components within a cent, across a grid of inputs.
        for unit in (0.0, 1.0, 7.25, 10.0, 99.99):
            for qty in (1, 3, 30, 100, 250):
                for freight in (0.0, 10.0, 250.0):
                    for duty in (0.0, 0.1, 0.15):
                        r = commerce.landed_unit_cost(
                            unit, qty, freight_total=freight, duty_rate=duty,
                        )
                        # Contract: total is the order cost computed from the
                        # PRECISE per-unit, so it equals _money(raw_per_unit*qty).
                        raw_per_unit = (
                            unit + (freight / qty) + unit * duty
                        )
                        self.assertEqual(
                            r["total"], round(raw_per_unit * qty + 0.0, 2),
                            msg=f"unit={unit} qty={qty} freight={freight} duty={duty}",
                        )
                        # per_unit equals the cost build-up within the rounding
                        # of its three components (each up to half a cent).
                        rebuilt = (
                            unit + r["freight_per_unit"] + r["duty_per_unit"]
                        )
                        self.assertAlmostEqual(r["per_unit"], rebuilt, delta=0.0151)
                        # Documented limitation: displayed per_unit * qty can
                        # drift from total by up to half a cent per unit.
                        self.assertLessEqual(
                            abs(r["total"] - r["per_unit"] * qty),
                            0.005 * qty + 0.01,
                        )

    def test_bad_qty_raises(self):
        with self.assertRaises(ValueError):
            commerce.landed_unit_cost(10.0, 0)
        with self.assertRaises(ValueError):
            commerce.landed_unit_cost(10.0, -5)

    def test_negative_money_inputs_raise(self):
        # A negative unit cost / freight / duty / handling is nonsensical and
        # would otherwise produce a negative landed cost.
        with self.assertRaises(ValueError):
            commerce.landed_unit_cost(-10.0, 100, freight_total=250.0)
        with self.assertRaises(ValueError):
            commerce.landed_unit_cost(10.0, 100, freight_total=-250.0)
        with self.assertRaises(ValueError):
            commerce.landed_unit_cost(10.0, 100, duty_rate=-0.5)
        with self.assertRaises(ValueError):
            commerce.landed_unit_cost(10.0, 100, extra_per_unit=-1.0)

    def test_nonfinite_inputs_raise(self):
        with self.assertRaises(ValueError):
            commerce.landed_unit_cost(float("nan"), 100)
        with self.assertRaises(ValueError):
            commerce.landed_unit_cost(10.0, float("inf"))


class TestSaleFees(unittest.TestCase):
    def test_default_stripe_like_fees(self):
        # 100 * 0.029 + 0.30 = 3.20
        self.assertEqual(commerce.sale_fees(100.0), 3.20)

    def test_with_platform_rate(self):
        # 50 * 0.029 + 0.30 + 50 * 0.10 = 1.45 + 0.30 + 5.00 = 6.75
        self.assertEqual(commerce.sale_fees(50.0, platform_rate=0.10), 6.75)


class TestMarginAtPrice(unittest.TestCase):
    def test_basic_economics(self):
        r = commerce.margin_at_price(price=100.0, landed_unit=40.0)
        # fees = 3.20, gp = 100 - 3.20 - 40 = 56.80, margin = 56.8%
        self.assertEqual(r["revenue"], 100.0)
        self.assertEqual(r["fees"], 3.20)
        self.assertEqual(r["cogs"], 40.0)
        self.assertEqual(r["gross_profit"], 56.80)
        self.assertEqual(r["margin_pct"], 56.80)

    def test_loss_making_negative_margin(self):
        r = commerce.margin_at_price(price=10.0, landed_unit=12.0)
        self.assertLess(r["gross_profit"], 0)
        self.assertLess(r["margin_pct"], 0)

    def test_zero_price_raises(self):
        # A price of 0 is a total loss, not a 0% margin. It must not silently
        # report margin_pct == 0.0 (which reads as break-even).
        with self.assertRaises(ValueError):
            commerce.margin_at_price(price=0.0, landed_unit=40.0)

    def test_negative_price_raises(self):
        # A negative price would sign-flip into a misleadingly positive margin.
        with self.assertRaises(ValueError):
            commerce.margin_at_price(price=-10.0, landed_unit=5.0)


class TestPriceForMargin(unittest.TestCase):
    def test_round_trip_default_fees(self):
        # The headline contract: price_for_margin then margin_at_price returns
        # the target margin. The closed form is exact in continuous terms;
        # rounding price to whole cents perturbs the realized margin by at most
        # one half-cent expressed as a percentage of price, so the round-trip
        # tolerance is scaled by price (tiny prices => looser absolute tolerance).
        for target in (10.0, 25.0, 33.33, 50.0, 60.0):
            for landed in (5.0, 12.5, 40.0, 99.99):
                p = commerce.price_for_margin(landed, target)
                back = commerce.margin_at_price(p["price"], landed)
                tol = 0.5 / p["price"] * 100.0 + 1e-6  # max margin shift from cent-rounding
                self.assertAlmostEqual(
                    back["margin_pct"], target, delta=tol,
                    msg=f"target={target} landed={landed} price={p['price']}",
                )

    def test_round_trip_realistic_prices_tight(self):
        # At normal product prices the round-trip is accurate to a tenth of a pct.
        for target in (20.0, 35.0, 55.0):
            for landed in (40.0, 99.99, 250.0):
                p = commerce.price_for_margin(landed, target)
                back = commerce.margin_at_price(p["price"], landed)
                self.assertAlmostEqual(back["margin_pct"], target, places=1)

    def test_round_trip_with_platform_rate(self):
        target, landed = 40.0, 20.0
        p = commerce.price_for_margin(landed, target, platform_rate=0.05)
        back = commerce.margin_at_price(p["price"], landed, platform_rate=0.05)
        self.assertAlmostEqual(back["margin_pct"], target, places=1)
        self.assertEqual(p["margin_pct"], back["margin_pct"])
        self.assertEqual(p["gross_profit"], back["gross_profit"])

    def test_zero_margin_covers_costs(self):
        p = commerce.price_for_margin(20.0, 0.0)
        back = commerce.margin_at_price(p["price"], 20.0)
        self.assertAlmostEqual(back["margin_pct"], 0.0, places=1)

    def test_unreachable_target_raises(self):
        # payment_rate 0.029 + margin 100% -> denom < 0
        with self.assertRaises(ValueError):
            commerce.price_for_margin(10.0, 100.0)
        # exactly at the boundary: denom == 0 should also raise
        with self.assertRaises(ValueError):
            commerce.price_for_margin(10.0, 97.1)

    def test_negative_margin_round_trip(self):
        # A negative target margin (selling below cost) is reachable and the
        # round-trip must still hold (tolerance scaled by price for the cent
        # rounding, same contract as the positive round-trip tests).
        p = commerce.price_for_margin(20.0, -25.0)
        back = commerce.margin_at_price(p["price"], 20.0)
        tol = 0.5 / p["price"] * 100.0 + 1e-6
        self.assertAlmostEqual(back["margin_pct"], -25.0, delta=tol)
        self.assertLess(p["gross_profit"], 0)

    def test_negative_landed_raises(self):
        with self.assertRaises(ValueError):
            commerce.price_for_margin(-100.0, 20.0)


class TestBreakevenUnits(unittest.TestCase):
    def test_basic_breakeven(self):
        # price 50, landed 20, fees = 50*0.029+0.30 = 1.75
        # contribution = 50 - 1.75 - 20 = 28.25
        # fixed 1000 -> ceil(1000/28.25) = ceil(35.39..) = 36
        r = commerce.breakeven_units(1000.0, 50.0, 20.0)
        self.assertEqual(r["contribution_per_unit"], 28.25)
        self.assertEqual(r["units"], 36)
        self.assertIsInstance(r["units"], int)

    def test_exact_division_no_rounding_up(self):
        # contribution = 28.25; fixed = 28.25 * 4 = 113.0 -> exactly 4 units
        r = commerce.breakeven_units(113.0, 50.0, 20.0)
        self.assertEqual(r["units"], 4)

    def test_nonpositive_contribution_raises(self):
        with self.assertRaises(ValueError):
            commerce.breakeven_units(1000.0, 10.0, 12.0)

    def test_contribution_rounding_to_zero_raises(self):
        # Raw contribution is a sub-cent positive sliver (rounds to 0.00). It
        # must raise rather than report "0.00 contribution, N units" — an
        # internally inconsistent result.
        # fees(20) = 0.88, contribution_raw = 20 - 0.88 - 19.118 = ~0.002
        with self.assertRaises(ValueError):
            commerce.breakeven_units(50.0, 20.0, 19.118)

    def test_reported_contribution_matches_divisor(self):
        # The reported contribution_per_unit is exactly the value used to
        # compute units (both rounded to cents): units == ceil(fixed / reported).
        r = commerce.breakeven_units(1000.0, 50.0, 20.0)
        self.assertEqual(
            r["units"], math.ceil(1000.0 / r["contribution_per_unit"])
        )

    def test_negative_fixed_costs_raises(self):
        with self.assertRaises(ValueError):
            commerce.breakeven_units(-500.0, 50.0, 20.0)

    def test_zero_fixed_costs_is_zero_units(self):
        r = commerce.breakeven_units(0.0, 50.0, 20.0)
        self.assertEqual(r["units"], 0)


class TestRoi(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(commerce.roi_pct(250.0, 1000.0), 25.0)

    def test_negative_profit(self):
        self.assertEqual(commerce.roi_pct(-100.0, 500.0), -20.0)

    def test_bad_investment_raises(self):
        with self.assertRaises(ValueError):
            commerce.roi_pct(100.0, 0.0)


class TestReorderPoint(unittest.TestCase):
    def test_no_safety(self):
        # 12/day * 7 days = 84
        self.assertEqual(commerce.reorder_point(12.0, 7.0), 84.0)

    def test_with_safety_days(self):
        # 12 * (7 + 3) = 120
        self.assertEqual(commerce.reorder_point(12.0, 7.0, safety_days=3.0), 120.0)

    def test_negative_inputs_raise(self):
        # Negative demand / lead / safety would yield a negative reorder point.
        with self.assertRaises(ValueError):
            commerce.reorder_point(-5.0, 7.0)
        with self.assertRaises(ValueError):
            commerce.reorder_point(5.0, -7.0)
        with self.assertRaises(ValueError):
            commerce.reorder_point(5.0, 2.0, safety_days=-10.0)

    def test_zero_demand_is_zero(self):
        self.assertEqual(commerce.reorder_point(0.0, 7.0, safety_days=3.0), 0.0)


class TestEoq(unittest.TestCase):
    def test_known_value(self):
        # D=1000, S=10, H=2 -> sqrt(2*1000*10/2) = sqrt(10000) = 100
        self.assertEqual(commerce.eoq(1000.0, 10.0, 2.0), 100.0)

    def test_matches_formula(self):
        d, s, h = 5000.0, 25.0, 1.5
        self.assertAlmostEqual(
            commerce.eoq(d, s, h), math.sqrt(2 * d * s / h), places=4
        )

    def test_zero_demand(self):
        self.assertEqual(commerce.eoq(0.0, 50.0, 3.0), 0.0)

    def test_bad_holding_cost_raises(self):
        with self.assertRaises(ValueError):
            commerce.eoq(1000.0, 10.0, 0.0)

    def test_bad_negative_inputs_raise(self):
        with self.assertRaises(ValueError):
            commerce.eoq(-1.0, 10.0, 2.0)
        with self.assertRaises(ValueError):
            commerce.eoq(1000.0, -1.0, 2.0)

    def test_nonfinite_inputs_raise(self):
        # NaN would otherwise propagate silently through sqrt to a NaN result.
        with self.assertRaises(ValueError):
            commerce.eoq(float("nan"), 10.0, 2.0)
        with self.assertRaises(ValueError):
            commerce.eoq(1000.0, 10.0, float("inf"))


if __name__ == "__main__":
    unittest.main()
