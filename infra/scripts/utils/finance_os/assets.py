"""Fixed assets: depreciation schedules, tax limits and disposal."""

from __future__ import annotations

import calendar
import datetime as dt
from decimal import Decimal
from typing import Any, Mapping

from .ledger import day
from .money import ZERO, dec, money

METHODS = ("straight-line", "declining", "immediate", "none")
PRORATE = ("day", "month", "full-year")


def depreciation(asset: Mapping[str, Any], year_end: Any, currency: str = "THB") -> list[dict[str, Any]]:
    """One row for each financial year up to ``year_end``: opening, charge, closing.

    asset: cost, residual, start (the day it is ready for use), method, life_years or rate, prorate,
    cost_limit (the most a tax law lets count), disposed (a date, when it was sold or scrapped).
    """
    name, year_end = asset.get("id", "asset"), day(year_end)
    start, method, prorate = day(asset["start"]), asset.get("method", "straight-line"), asset.get("prorate", "day")
    if method not in METHODS or prorate not in PRORATE:
        raise ValueError(f"{name}: unknown method or prorate")
    cost, residual = dec(asset["cost"]), dec(asset.get("residual"))
    if asset.get("cost_limit"):
        cost = min(cost, dec(asset["cost_limit"]))
    if cost < 0 or residual < 0 or residual > cost:
        raise ValueError(f"{name}: the residual must be between 0 and the cost")
    if method in ("straight-line", "declining") and not asset.get("life_years") and not asset.get("rate"):
        raise ValueError(f"{name}: needs life_years or rate")
    disposed = day(asset["disposed"]) if asset.get("disposed") else None
    rows, book = [], cost
    end = first = _first_year_end(start, year_end)
    while end <= year_end:
        begin = max(start, _year_start(end))
        last = min(end, disposed) if disposed else end
        share = _share(begin, last, end, prorate) if last >= begin else ZERO
        base = book if method == "declining" else cost - residual
        if method == "none":
            charge = ZERO
        elif method == "immediate":
            charge = cost - residual if end == first else ZERO
        elif asset.get("rate"):
            charge = base * dec(asset["rate"]) * share
        else:
            charge = base * share / dec(asset["life_years"])
        charge = min(money(charge, currency), book - residual)
        rows.append({"year_end": end, "opening": book, "charge": charge, "closing": book - charge})
        book -= charge
        if disposed and disposed <= end:
            break
        end = _shift_year(end, 1)
    return rows


def disposal(cost: Any, accumulated: Any, proceeds: Any) -> Decimal:
    """Gain when positive, loss when negative."""
    return dec(proceeds) - (dec(cost) - dec(accumulated))


def _shift_year(date: dt.date, by: int) -> dt.date:
    """The same day another year; the last day of a month stays the last day (29 February)."""
    year = date.year + by
    last = calendar.monthrange(year, date.month)[1]
    return dt.date(year, date.month, last if date.day == calendar.monthrange(date.year, date.month)[1] else min(date.day, last))


def _year_start(end: dt.date) -> dt.date:
    return _shift_year(end, -1) + dt.timedelta(days=1)


def _first_year_end(start: dt.date, year_end: dt.date) -> dt.date:
    end = _shift_year(year_end, start.year - year_end.year)
    return end if end >= start else _shift_year(end, 1)


def _share(begin: dt.date, last: dt.date, end: dt.date, prorate: str) -> Decimal:
    if prorate == "full-year":
        return Decimal(1)
    if prorate == "month":  # the month it starts in counts whole
        return Decimal((last.year - begin.year) * 12 + last.month - begin.month + 1) / 12
    return Decimal((last - begin).days + 1) / Decimal((end - _year_start(end)).days + 1)
