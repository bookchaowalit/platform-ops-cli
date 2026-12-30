"""Registers of administration: receivables and payables by age, subscriptions, contracts and documents."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from decimal import Decimal
from typing import Any, Iterable, Mapping

from .duedates import add_months
from .ledger import day
from .money import ZERO, dec, money

BUCKETS = ((0, "not due"), (30, "1-30"), (60, "31-60"), (90, "61-90"), (None, "over 90"))
PER_YEAR = {"weekly": Decimal(52), "monthly": Decimal(12), "quarterly": Decimal(4), "yearly": Decimal(1), "one_time": ZERO}
CONTRACT_FIELDS = ("id", "title", "party", "type", "start", "status", "owner", "document")
DOCUMENT_FIELDS = ("id", "kind", "date", "title", "location")


def bucket(days_late: int) -> str:
    for top, name in BUCKETS:
        if top is None or days_late <= top:
            return name
    raise AssertionError("unreachable")


def aging(items: Iterable[Mapping[str, Any]], as_of: Any) -> dict[str, Any]:
    """items: doc, party, due, open. Late days count from the due date, not from the invoice date."""
    as_of = day(as_of)
    totals = {name: ZERO for _, name in BUCKETS}
    parties: dict[str, dict[str, Decimal]] = defaultdict(lambda: {name: ZERO for _, name in BUCKETS})
    rows = []
    for item in items:
        amount = dec(item["open"])
        if not amount:
            continue
        late = max((as_of - day(item["due"])).days, 0)
        name = bucket(late)
        totals[name] += amount
        parties[str(item["party"])][name] += amount
        rows.append({**item, "days_late": late, "bucket": name})
    rows.sort(key=lambda r: (-r["days_late"], str(r["doc"])))
    return {"rows": rows, "totals": totals, "parties": dict(parties), "total": sum(totals.values(), ZERO)}


def next_billing(date: Any, interval: str, today: Any) -> dt.date | None:
    months = {"monthly": 1, "quarterly": 3, "yearly": 12}.get(interval)
    first, today = day(date), day(today)
    if first >= today:
        return first
    if interval == "weekly":
        return first + dt.timedelta(days=-(-(today - first).days // 7) * 7)
    if not months:
        return None
    step = 0
    while (found := add_months(first, step * months)) < today:
        step += 1
    return found


def subscription_costs(rows: Iterable[Mapping[str, Any]], today: Any, notice_days: int = 14) -> dict[str, Any]:
    """Cost a month and a year by currency, and what renews soon. Usage plans need their own average."""
    today, out, soon = day(today), [], []
    yearly: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for row in rows:
        if row.get("status", "active") not in ("active", "trial"):
            continue
        interval, currency = row["billing_interval"], row.get("currency", "THB")
        if interval == "usage":
            each = dec(row.get("average_month")) * 12
        elif interval in PER_YEAR:
            each = dec(row["amount"]) * PER_YEAR[interval]
        else:
            raise ValueError(f"{row.get('name')}: unknown billing interval {interval!r}")
        yearly[currency] += each
        renews = next_billing(row["next_billing_date"], interval, today) if row.get("next_billing_date") else None
        item = {**row, "year": money(each, currency), "month": money(each / 12, currency), "renews": renews}
        out.append(item)
        if renews and (renews - today).days <= notice_days:
            soon.append(item)
    return {"rows": sorted(out, key=lambda r: -r["year"]), "renewing": soon,
            "year": {c: money(v, c) for c, v in yearly.items()}, "month": {c: money(v / 12, c) for c, v in yearly.items()}}


def check_contracts(rows: Iterable[Mapping[str, Any]], today: Any, warn_days: int = 60) -> list[dict[str, Any]]:
    """What to act on: a missing field, an end or a notice day that is near, no signed copy."""
    today, out, seen = day(today), [], set()

    def flag(row: Mapping[str, Any], kind: str, detail: str, date: dt.date | None = None) -> None:
        out.append({"id": row.get("id"), "title": row.get("title"), "kind": kind, "detail": detail, "date": date})

    for row in rows:
        missing = [f for f in CONTRACT_FIELDS if not row.get(f)]
        if missing:
            flag(row, "missing", ", ".join(missing))
        if row.get("id") in seen:
            flag(row, "duplicate", "the same id is used twice")
        seen.add(row.get("id"))
        if row.get("status") not in ("active", "draft", "ended"):
            flag(row, "status", "status must be active, draft or ended")
        if row.get("status") != "active":
            continue
        if not row.get("signed_on"):
            flag(row, "unsigned", "active with no signing date")
        if not row.get("end"):
            continue
        end = day(row["end"])
        if row.get("start") and end < day(row["start"]):
            flag(row, "dates", "ends before it starts", end)
        notice = end - dt.timedelta(days=int(row.get("notice_days") or 0))
        if end < today:
            flag(row, "ended", "the end date has passed but it is still active", end)
        elif row.get("auto_renew") and today <= notice <= today + dt.timedelta(days=warn_days):
            flag(row, "notice", "last day to give notice before it renews by itself", notice)
        elif row.get("auto_renew") and notice < today:
            flag(row, "renews", "the notice day has passed: it renews", end)
        elif end <= today + dt.timedelta(days=warn_days):
            flag(row, "ends", "ends soon", end)
    return out


def check_documents(rows: Iterable[Mapping[str, Any]], today: Any, retention_years: int,
                    by_kind: Mapping[str, int] | None = None) -> list[dict[str, Any]]:
    """Missing papers and the day from which an old one may go. It never says to delete one under a hold."""
    today, out = day(today), []
    for row in rows:
        missing = [f for f in DOCUMENT_FIELDS if not row.get(f)]
        if missing:
            out.append({"id": row.get("id"), "kind": "missing", "detail": ", ".join(missing), "date": None})
            continue
        year_end = dt.date(day(row["date"]).year, 12, 31)
        keep = add_months(year_end, 12 * max(int(row.get("retention_years") or 0), (by_kind or {}).get(row["kind"], retention_years)))
        if row.get("hold"):
            out.append({"id": row["id"], "kind": "hold", "detail": str(row["hold"]), "date": None})
        elif keep < today:
            out.append({"id": row["id"], "kind": "may-go", "detail": "kept long enough; the owner decides", "date": keep})
    return out
