"""Budget against actual, cash forecast with cases, and profitability."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable, Mapping

from .chart import Account
from .money import ZERO, dec, money


def budget_check(budget: Mapping[str, Any], actual: Mapping[str, Any], chart: Mapping[str, Account], currency: str,
                 tolerance: Any = "0.10") -> list[dict[str, Any]]:
    """One row an account. ``bad`` is only for the worse side: cost above plan, income below it."""
    rows = []
    for code in sorted(set(budget) | set(actual)):
        plan, real = money(budget.get(code), currency), money(actual.get(code), currency)
        gap = real - plan
        income = chart[code].type == "income"
        worse = -gap if income else gap
        rows.append({"account": code, "name": chart[code].name_th, "budget": plan, "actual": real, "gap": gap,
                     "share": gap / plan if plan else None, "planned": code in budget,
                     "bad": worse > plan * dec(tolerance) if plan else worse > 0})
    return rows


def forecast(opening: Any, months: Iterable[Mapping[str, Any]], currency: str, *, reserve: Any = 0,
             cases: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Cash month by month for each case. A month has committed (money agreed), likely (not agreed) and out.

    A case says how much of the likely money comes and how the costs move, so a hope is never shown as a fact.
    """
    cases = cases or {"committed only": {"likely": 0, "out": 1}, "expected": {"likely": "0.7", "out": 1},
                      "all of it": {"likely": 1, "out": 1}}
    months, out = list(months), {}
    for name, case in cases.items():
        cash, rows = money(opening, currency), []
        for month in months:
            came = money(dec(month.get("committed")) + dec(month.get("likely")) * dec(case["likely"]), currency)
            went = money(dec(month.get("out")) * dec(case["out"]), currency)
            cash += came - went
            rows.append({"month": month["month"], "in": came, "out": went, "cash": cash, "low": cash < dec(reserve)})
        out[name] = rows
    return out


def runway(cash: Any, monthly_out: Any, monthly_in: Any = 0) -> Decimal | None:
    """Months until the money ends; None when it does not shrink."""
    burn = dec(monthly_out) - dec(monthly_in)
    return None if burn <= 0 else (dec(cash) / burn).quantize(Decimal("0.1"))


def break_even(fixed: Any, price: Any, variable: Any) -> Decimal:
    """Units to sell to pay the fixed costs, always rounded up."""
    margin = dec(price) - dec(variable)
    if margin <= 0:
        raise ValueError("each sale loses money: no volume breaks even")
    units = dec(fixed) / margin
    whole = units.to_integral_value()
    return whole if whole >= units else whole + 1


def ratio(part: Any, whole: Any) -> Decimal | None:
    return (dec(part) / dec(whole)).quantize(Decimal("0.0001")) if dec(whole) else None


def profitability(statements: Mapping[str, Mapping[str, Any]], shared: str = "") -> dict[str, Any]:
    """Margin of each line of business before shared costs, which stay on their own line and are not spread."""
    rows = []
    for unit, s in statements.items():
        if unit == shared:
            continue
        rows.append({"unit": unit, "revenue": s["revenue"], "gross": s["gross"], "contribution": s["before_tax"],
                     "gross_margin": ratio(s["gross"], s["revenue"]), "margin": ratio(s["before_tax"], s["revenue"])})
    rows.sort(key=lambda r: -r["contribution"])
    own = sum((r["contribution"] for r in rows), ZERO)
    common = statements[shared]["before_tax"] if shared in statements else ZERO
    revenue = sum((r["revenue"] for r in rows), ZERO)
    top = max(rows, key=lambda r: r["revenue"], default=None)
    return {"rows": rows, "before_shared": own, "shared": common, "before_tax": own + common,
            "largest_share": ratio(top["revenue"], revenue) if top else None}
