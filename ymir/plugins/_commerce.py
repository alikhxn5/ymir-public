"""Pure commerce / unit-economics math (ported verbatim from jarvis.commerce).

No I/O, no third-party dependencies, standard library only. Every function is a
pure function: same inputs always give the same outputs. Money is rounded to
cents (2 decimal places) on the way out so the results are presentation-ready.

These helpers back the Shopify / e-commerce handlers: landed cost, sale fees,
margin and pricing, breakeven, ROI, reorder point, and economic order quantity.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_commerce -v
"""

from __future__ import annotations

import math


def _money(x: float) -> float:
    """Round to cents. Adding 0.0 normalises -0.0 to 0.0."""
    return round(float(x) + 0.0, 2)


def _finite(name: str, x: float) -> float:
    """Reject NaN/inf so they cannot silently poison the math downstream."""
    x = float(x)
    if not math.isfinite(x):
        raise ValueError(f"{name} must be a finite number")
    return x


def landed_unit_cost(
    unit_cost: float,
    qty: float,
    freight_total: float = 0.0,
    duty_rate: float = 0.0,
    extra_per_unit: float = 0.0,
) -> dict:
    """Fully-landed per-unit cost of imported goods.

        per_unit = unit_cost
                 + freight_total / qty
                 + unit_cost * duty_rate
                 + extra_per_unit

    Returns {"per_unit", "total", "freight_per_unit", "duty_per_unit"} where
    ``total`` is per_unit * qty (the landed cost of the whole order).
    """
    unit_cost = _finite("unit_cost", unit_cost)
    qty = _finite("qty", qty)
    freight_total = _finite("freight_total", freight_total)
    duty_rate = _finite("duty_rate", duty_rate)
    extra_per_unit = _finite("extra_per_unit", extra_per_unit)
    if qty <= 0:
        raise ValueError("qty must be > 0")
    if unit_cost < 0:
        raise ValueError("unit_cost must be >= 0")
    if freight_total < 0:
        raise ValueError("freight_total must be >= 0")
    if duty_rate < 0:
        raise ValueError("duty_rate must be >= 0")
    if extra_per_unit < 0:
        raise ValueError("extra_per_unit must be >= 0")

    freight_per_unit = freight_total / qty
    duty_per_unit = unit_cost * duty_rate
    per_unit = unit_cost + freight_per_unit + duty_per_unit + extra_per_unit
    return {
        "per_unit": _money(per_unit),
        "total": _money(per_unit * qty),
        "freight_per_unit": _money(freight_per_unit),
        "duty_per_unit": _money(duty_per_unit),
    }


def sale_fees(
    price: float,
    payment_rate: float = 0.029,
    payment_flat: float = 0.30,
    platform_rate: float = 0.0,
) -> float:
    """Total fees charged on ONE sale at ``price``.

    Payment processing is a percentage plus a flat per-transaction fee; the
    optional platform/marketplace fee is a flat percentage of price.
    """
    fees = price * payment_rate + payment_flat + price * platform_rate
    return _money(fees)


def margin_at_price(
    price: float,
    landed_unit: float,
    payment_rate: float = 0.029,
    payment_flat: float = 0.30,
    platform_rate: float = 0.0,
) -> dict:
    """Economics of selling one unit at ``price``.

    Returns {"revenue", "fees", "cogs", "gross_profit", "margin_pct"} where
    margin_pct is gross_profit as a percentage of revenue.

    ``price`` must be > 0 (a sale price of zero or negative has no meaningful
    margin percentage; division would either be undefined or sign-flip into a
    misleadingly "positive" margin).
    """
    price = _finite("price", price)
    landed_unit = _finite("landed_unit", landed_unit)
    if price <= 0:
        raise ValueError("price must be > 0")
    fees = sale_fees(price, payment_rate, payment_flat, platform_rate)
    gross_profit = price - fees - landed_unit
    margin_pct = gross_profit / price * 100.0
    return {
        "revenue": _money(price),
        "fees": _money(fees),
        "cogs": _money(landed_unit),
        "gross_profit": _money(gross_profit),
        "margin_pct": round(margin_pct, 2),
    }


def price_for_margin(
    landed_unit: float,
    target_margin_pct: float,
    payment_rate: float = 0.029,
    payment_flat: float = 0.30,
    platform_rate: float = 0.0,
) -> dict:
    """Price needed to hit ``target_margin_pct`` net of fees and COGS.

    Closed form, derived from margin_pct = gross_profit / price:

        price = (payment_flat + landed_unit)
                / (1 - payment_rate - platform_rate - target_margin_pct/100)

    Raises ValueError if the denominator is <= 0 (target unreachable: the rate
    fees plus desired margin consume the whole price) or if the inputs imply a
    non-positive price.
    Returns {"price", "margin_pct", "gross_profit"}.
    """
    landed_unit = _finite("landed_unit", landed_unit)
    target_margin_pct = _finite("target_margin_pct", target_margin_pct)
    if landed_unit < 0:
        raise ValueError("landed_unit must be >= 0")
    denom = 1.0 - payment_rate - platform_rate - target_margin_pct / 100.0
    if denom <= 0:
        raise ValueError(
            "target margin unreachable: denominator <= 0 "
            "(payment_rate + platform_rate + target_margin/100 >= 1)"
        )

    price = (payment_flat + landed_unit) / denom
    price = _money(price)
    if price <= 0:
        raise ValueError("computed price is non-positive; target unreachable")
    econ = margin_at_price(price, landed_unit, payment_rate, payment_flat, platform_rate)
    return {
        "price": price,
        "margin_pct": econ["margin_pct"],
        "gross_profit": econ["gross_profit"],
    }


def breakeven_units(
    fixed_costs: float,
    price: float,
    landed_unit: float,
    payment_rate: float = 0.029,
    payment_flat: float = 0.30,
    platform_rate: float = 0.0,
) -> dict:
    """Units to sell to cover ``fixed_costs``.

        contribution = price - sale_fees(price) - landed_unit
        units        = ceil(fixed_costs / contribution)

    Returns {"units", "contribution_per_unit"}. Raises ValueError if
    ``fixed_costs`` is negative, or if the per-unit contribution rounds to <= 0
    cents (each sale loses money or contributes nothing, breakeven impossible).
    """
    fixed_costs = _finite("fixed_costs", fixed_costs)
    price = _finite("price", price)
    landed_unit = _finite("landed_unit", landed_unit)
    if fixed_costs < 0:
        raise ValueError("fixed_costs must be >= 0")

    raw = price - sale_fees(price, payment_rate, payment_flat, platform_rate) - landed_unit
    # Round before testing/dividing so the reported contribution and the unit
    # count are consistent: a contribution that rounds to 0.00 cannot break even
    # and must not silently report a finite (but astronomically large) count.
    contribution = _money(raw)
    if contribution <= 0:
        raise ValueError(
            "contribution per unit <= 0: cannot break even at this price"
        )

    units = math.ceil(fixed_costs / contribution)
    return {
        "units": int(units),
        "contribution_per_unit": contribution,
    }


def roi_pct(gross_profit: float, investment: float) -> float:
    """Return on investment as a percentage: gross_profit / investment * 100."""
    gross_profit = _finite("gross_profit", gross_profit)
    investment = _finite("investment", investment)
    if investment <= 0:
        raise ValueError("investment must be > 0")
    return round(gross_profit / investment * 100.0, 2)


def reorder_point(
    avg_daily_units: float,
    lead_time_days: float,
    safety_days: float = 0.0,
) -> float:
    """Inventory level at which to reorder.

        avg_daily_units * (lead_time_days + safety_days)

    All inputs must be non-negative: a negative demand rate or lead/safety time
    is meaningless and would yield a negative (nonsensical) reorder threshold.
    """
    avg_daily_units = _finite("avg_daily_units", avg_daily_units)
    lead_time_days = _finite("lead_time_days", lead_time_days)
    safety_days = _finite("safety_days", safety_days)
    if avg_daily_units < 0:
        raise ValueError("avg_daily_units must be >= 0")
    if lead_time_days < 0:
        raise ValueError("lead_time_days must be >= 0")
    if safety_days < 0:
        raise ValueError("safety_days must be >= 0")
    return round(avg_daily_units * (lead_time_days + safety_days), 4)


def eoq(annual_units: float, order_cost: float, holding_cost_per_unit: float) -> float:
    """Economic order quantity: sqrt(2 * D * S / H).

    D = annual demand in units, S = fixed cost per order,
    H = annual holding cost per unit.
    """
    annual_units = _finite("annual_units", annual_units)
    order_cost = _finite("order_cost", order_cost)
    holding_cost_per_unit = _finite("holding_cost_per_unit", holding_cost_per_unit)
    if holding_cost_per_unit <= 0:
        raise ValueError("holding_cost_per_unit must be > 0")
    if annual_units < 0 or order_cost < 0:
        raise ValueError("annual_units and order_cost must be >= 0")
    return round(math.sqrt(2.0 * annual_units * order_cost / holding_cost_per_unit), 4)
