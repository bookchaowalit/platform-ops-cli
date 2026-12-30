"""Due-date registry: which returns a business has to think about, and on which day, from the country profile."""

from __future__ import annotations

import calendar
import datetime as dt
from typing import Any, Mapping

from .ledger import day

PERIODS = {"month": 1, "quarter": 3, "half": 6, "year": 12}


def add_months(date: dt.date, months: int, to_day: int | str | None = None) -> dt.date:
    index = date.year * 12 + date.month - 1 + months
    year, month = divmod(index, 12)
    last = calendar.monthrange(year, month + 1)[1]
    wanted = last if to_day == "last" else to_day or date.day
    return dt.date(year, month + 1, min(int(wanted), last))


def working_day(date: dt.date, holidays: set[dt.date], rule: str) -> dt.date:
    if rule == "none":
        return date
    step = dt.timedelta(days=1 if rule == "next" else -1)
    while date.weekday() >= 5 or date in holidays:
        date += step
    return date


def due(rule: Mapping[str, Any], period_end: dt.date) -> dt.date:
    """rule: {months, day, plus_days} counted from the end of the period, {days} after it, or {fixed: MM-DD, years}."""
    if rule.get("fixed"):
        month, date = (int(x) for x in str(rule["fixed"]).split("-"))
        year = period_end.year + int(rule.get("years", 0))
        return dt.date(year, month, min(date, calendar.monthrange(year, month)[1]))
    if "days" in rule:
        return period_end + dt.timedelta(days=int(rule["days"]))
    # A period that ends on the last day of a month is counted to the last day of the later month.
    whole = period_end.day == calendar.monthrange(period_end.year, period_end.month)[1]
    out = add_months(period_end, int(rule["months"]), rule.get("day") or ("last" if whole else None))
    return out + dt.timedelta(days=int(rule.get("plus_days", 0)))


def period_ends(kind: str, start: dt.date, until: dt.date, year_end: str) -> list[dt.date]:
    """Period ends between two days. year_end is MM-DD of the financial year; quarters and halves follow it."""
    month, date = (int(x) for x in year_end.split("-"))
    size, ends = PERIODS[kind], []
    for year in range(start.year - 1, until.year + 2):
        last = calendar.monthrange(year, month)[1]
        whole = date >= last or (month == 2 and date == 28)  # 28 February means the end of the month in a leap year too
        anchor = dt.date(year, month, last if whole else date)
        for step in range(0, 12, size):
            end = add_months(anchor, -step, "last" if whole else anchor.day)
            if start <= end <= until:
                ends.append(end)
    return sorted(set(ends))


def applies(obligation: Mapping[str, Any], facts: Mapping[str, Any]) -> str:
    """yes, no, or ask when a fact is not known: an unknown fact must not hide a duty."""
    unknown = False
    for name, wanted in (obligation.get("when") or {}).items():
        have = facts.get(name)
        if have is None:
            unknown = True
        elif have not in wanted if isinstance(wanted, list) else have != wanted:
            return "no"
    # Some returns are only for the months in which something was paid; a person knows which.
    return "ask" if unknown or obligation.get("occasional") else "yes"


def _year_end(item: Mapping[str, Any], facts: Mapping[str, Any]) -> str:
    """A VAT return is for a calendar month or quarter, or the quarters the tax office gave; the rest follows the year."""
    if item.get("period") == "month":
        return "12-31"
    if item.get("period") == "quarter" and "vat_registered" in (item.get("when") or {}):
        return str(facts.get("vat_quarter_end", "12-31"))
    return str(facts["year_end"])


def _on(facts: Mapping[str, Any], date: dt.date) -> dict[str, Any]:
    """The facts as they were on a day: ``vat_registered`` may be the day the business registered."""
    since = facts.get("vat_registered")
    if since is None or isinstance(since, bool):
        return dict(facts)
    return {**facts, "vat_registered": day(since) <= date}


def build(country: Mapping[str, Any], facts: Mapping[str, Any], start: Any, until: Any, *, today: Any = None) -> list[dict[str, Any]]:
    """Every due date from ``start`` to ``until``.

    facts: legal_form, vat_registered, employer, withholds ... and year_end (MM-DD). ``when`` of an obligation names the
    facts that decide, and a prepayment is due before its period ends. The later electronic day is used only with
    ``files_online: true``, and only while the profile says that it is in force.
    """
    start, until = day(start), day(until)
    holidays = {day(x) for x in country.get("holidays") or []}
    known = {x.year for x in holidays}
    facts = {"year_end": country.get("tax_year_end", "12-31"), **facts}
    rows = []
    for item in country["calendar"]:
        year_end = item.get("year_end") or _year_end(item, facts)
        if item.get("event"):
            verdict = applies(item, _on(facts, day(today) if today else start))
            if verdict == "no":
                continue
            rows.append({"id": item["id"], "title": item["title"], "th": item["th"], "period_end": None, "due": None,
                         "legal_due": None, "applies": verdict, "event": item["event"], "source": item["source"],
                         "checked": item.get("checked", "opened"), "note": item.get("note", ""), "holidays_known": True})
            continue
        for end in period_ends(item["period"], start - dt.timedelta(days=800), until + dt.timedelta(days=370), year_end):
            if item.get("first_half_only") and end in period_ends("year", end, end, year_end):
                continue
            if item.get("only_months") and end.month not in item["only_months"]:
                continue
            if (item.get("from") and end < day(item["from"])) or (item.get("until") and end > day(item["until"])):
                continue
            verdict = applies(item, _on(facts, end))
            if verdict == "no":
                continue
            other = next((x["due"] for x in item.get("exceptions") or [] if f"{end:%m-%d}" == x["period_end"] and end <= day(x["until"])), None)
            legal = due(other or item["due"], end)
            moved = working_day(legal, holidays, item.get("weekend", country.get("weekend_rule", "none")))
            online = item.get("online")
            note = item.get("note", "")
            if online and (not online.get("until") or legal <= day(online["until"])):
                # Not moved over a weekend: no page says that the later online day moves too, so show the early one.
                later = max(moved, due(online["due"], end))
                if facts.get("files_online"):
                    moved = later
                elif later > moved:  # the paper day is the safe one until somebody says that this business files online
                    note = "; ".join(x for x in (note, f"ยื่นออนไลน์ได้ถึง {later}") if x)
            if start <= moved <= until:
                rows.append({"id": item["id"], "title": item["title"], "th": item["th"], "period_end": end, "due": moved,
                             "legal_due": legal, "applies": verdict, "event": "", "source": item["source"],
                             "checked": item.get("checked", "opened"), "note": note,
                             "holidays_known": moved.year in known})
    return sorted(rows, key=lambda r: (r["due"] or dt.date.max, r["id"]))


def alerts(rows: list[Mapping[str, Any]], today: Any, days: int = 30) -> list[dict[str, Any]]:
    today = day(today)
    out = []
    for row in rows:
        if row.get("due") and row.get("status", "open") not in ("done", "not-needed"):
            left = (row["due"] - today).days
            if left <= days:
                out.append({**row, "days_left": left, "state": "late" if left < 0 else "soon"})
    return out
