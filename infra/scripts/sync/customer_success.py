#!/usr/bin/env python3
"""Customer success status: who the customers are, how healthy each one is, what renews, what is at risk.

Reads three places and writes one private page. It never writes to a customer, never changes a price
or a term, and never touches the CRM:

- the customer register, a private YAML file in the knowledge store (``clients/customer-register.yaml``;
  shape: ``infra/templates/customer-success/customer-register.example.yaml``);
- the CRM ledger (revenue rows), for payments, renewal dates and recurring revenue;
- the support tickets in the tasks cell (``project=support``), for SLA, satisfaction, complaints and feedback.

    customer_success.py report                      # print the page (dry run)
    customer_success.py report --publish --alert    # write clients/CUSTOMER-STATUS.md, one alert a day to the owner
    customer_success.py record --type feedback --customer demo-shop --channel chat \\
        --title "..." [--text "..."] [--priority 4] [--product seo-monthly] [--theme keywords] [--csat 5]
                                                    # show the ticket; --yes writes it

A part of the health score with no data is left out and shown as missing, never counted as good.
When the register, ledger or tickets cannot be read, nothing is published and the exit code is 2.
"""
from __future__ import annotations

import argparse
import calendar
import contextlib
import datetime as dt
import fcntl
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

import yaml

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "utils")]

BANGKOK = ZoneInfo("Asia/Bangkok")
REGISTER_PATH = "clients/customer-register.yaml"
STATUS_PATH = "clients/CUSTOMER-STATUS.md"
STATE_FILE = Path.home() / ".local" / "state" / "customer-success" / "state.json"
SCHEMA = "customer-register.v1"

STATUSES = {"active", "past", "trial"}
TRENDS = {"up", "flat", "down"}
OFFERS = {"none", "drafted", "sent", "accepted", "declined"}
SEVERITIES = {"low", "medium", "high"}
TICKET_TYPES = ("question", "defect", "outage", "change-request", "billing", "privacy", "security", "complaint",
                "feedback", "requirement", "feature-request")
VOICE_TYPES = ("complaint", "feedback", "requirement", "feature-request")
CHANNELS = ("email", "platform", "form", "chat", "call")
START_P1 = {"security", "outage"}

# Business hours (SERVICE-TERMS section 4) and SLA per priority, in business hours: (first response, resolution).
OPEN, CLOSE = dt.time(10, 0), dt.time(18, 0)
DAY_HOURS = 8
SLA: dict[int, tuple[float, float | None]] = {1: (2, DAY_HOURS), 2: (4, 3 * DAY_HOURS), 3: (DAY_HOURS, 5 * DAY_HOURS),
                                              4: (2 * DAY_HOURS, None)}

WEIGHTS = {"payment": 30, "satisfaction": 25, "support": 20, "results": 15, "contact": 10}
PART_TH = {"payment": "การจ่าย/ซื้อซ้ำ", "satisfaction": "ความพอใจ", "support": "เรื่องที่แจ้ง", "results": "ผลงาน",
           "contact": "การติดต่อ"}
MIN_COVERAGE = 50     # percent of the weights with data; below it there is no colour
RESULTS_FRESH = 45    # days a results note stays valid
RATING_FRESH = 365
RENEWAL_WINDOW = 30   # days before a renewal date that it is listed
OFFER_WINDOW = 7      # days before it that a missing offer becomes an alert (delivery kit, section 9)
PENDING_DAYS = 14
UNDECIDED_DAYS = 14
CONCENTRATION = 0.5
MESSAGE_LIMIT = 7900


class RegisterError(ValueError):
    pass


# ---------------------------------------------------------------------------------------------
# Register
# ---------------------------------------------------------------------------------------------
def as_date(value: Any, where: str) -> dt.date | None:
    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        raise RegisterError(f"{where}: not a date (YYYY-MM-DD): {value!r}") from None


def _choice(value: Any, allowed: set[str], where: str) -> str:
    if value not in allowed:
        raise RegisterError(f"{where}: {value!r} is not one of {sorted(allowed)}")
    return str(value)


def load_register(text: str) -> dict[str, Any]:
    """The checked register. A typo stops the run: a silently ignored field would hide a customer at risk."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RegisterError(f"the register is not valid YAML: {str(exc).splitlines()[0]}") from None
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise RegisterError(f"the register needs schema: {SCHEMA}")
    if set(raw) - {"schema", "holidays", "customers"}:
        raise RegisterError(f"unknown top-level fields {sorted(set(raw) - {'schema', 'holidays', 'customers'}, key=str)}")
    if not isinstance(raw.get("customers"), list) or not raw["customers"]:
        raise RegisterError("the register has no customers")
    known = {"id", "name", "crm_client", "match", "one_off", "line", "product", "status", "services", "cycle_months", "term_end",
             "offer", "ratings", "results", "last_contact", "risks", "next_step", "follow_up"}
    customers, seen = [], set()
    for index, item in enumerate(raw["customers"]):
        where = f"customers[{index}]"
        if not isinstance(item, dict) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", str(item.get("id") or "")):
            raise RegisterError(f"{where}: needs an id in small letters, digits and dashes")
        where = str(item["id"])
        if where in seen:
            raise RegisterError(f"{where}: listed twice")
        seen.add(where)
        if set(item) - known:
            raise RegisterError(f"{where}: unknown fields {sorted(set(item) - known)}")
        c = {**item, "id": where}
        c["name"] = str(item.get("name") or where)
        c["status"] = _choice(item.get("status"), STATUSES, f"{where}.status")
        c["match"] = [str(m).lower() for m in item.get("match") or []]
        if any(len(m) < 4 for m in c["match"]):
            raise RegisterError(f"{where}.match: a text under 4 characters matches too much")
        c["cycle_months"] = int(item.get("cycle_months") or 0)
        c["one_off"] = {int(n) for n in item.get("one_off") or []}  # ledger rows that are not the cycle's fee
        c["term_end"] = as_date(item.get("term_end"), f"{where}.term_end")
        c["last_contact"] = as_date(item.get("last_contact"), f"{where}.last_contact")
        c["offer"] = _choice(item.get("offer") or "none", OFFERS, f"{where}.offer")
        c["ratings"] = [{"date": as_date(r.get("date"), f"{where}.ratings"), "stars": float(r["stars"]),
                         "source": str(r.get("source") or "")} for r in item.get("ratings") or []]
        if any(not r["date"] or not 1 <= r["stars"] <= 5 for r in c["ratings"]):
            raise RegisterError(f"{where}.ratings: each needs a date and stars from 1 to 5")
        results = item.get("results") or None
        if results:
            results = {"trend": _choice(results.get("trend"), TRENDS, f"{where}.results.trend"),
                       "as_of": as_date(results.get("as_of"), f"{where}.results.as_of"), "note": results.get("note") or ""}
            if not results["as_of"]:
                raise RegisterError(f"{where}.results: needs as_of")
        c["results"] = results
        c["risks"] = [{"severity": _choice(r.get("severity"), SEVERITIES, f"{where}.risks.severity"),
                       "note": str(r.get("note") or "")} for r in item.get("risks") or []]
        step = item.get("next_step") or None
        c["next_step"] = {"what": str(step.get("what") or ""), "due": as_date(step.get("due"), f"{where}.next_step.due"),
                          "owner": str(step.get("owner") or "owner")} if step else None
        customers.append(c)
    holidays = {as_date(d, "holidays") for d in raw.get("holidays") or []}
    return {"customers": customers, "holidays": holidays}


# ---------------------------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------------------------
def add_months(day: dt.date, months: int) -> dt.date:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return dt.date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def assign_payments(customers: list[dict[str, Any]], rows: list[dict[str, Any]]) -> tuple[dict[str, list[dict]], list[int]]:
    """(customer id -> payments oldest first, ids of the ledger rows that belong to nobody).

    Adjustments, top-ups, refunds and dispute rows (signed as stored) are added to the revenue row their
    chain leads to, so an amount can end at zero or below: income, but no purchase. A row goes to its CRM client; only a row without
    one goes to the single customer whose ``match`` text is in it (two that match leave it unassigned)."""
    by_client = {int(c["crm_client"]): c["id"] for c in customers if c.get("crm_client")}
    from income_mail_sync import root_row  # noqa: PLC0415 - the ledger's own rule for what a row corrects

    by_id = {int(r["id"]): r for r in rows}
    net: dict[int, float] = defaultdict(float)
    orphans, corrections = [], set()
    for r in rows:
        root = root_row(r, by_id)
        if int(root["id"]) != int(r["id"]) and (root.get("entry_type") or "revenue") == "revenue":
            net[int(root["id"])] += float(r["amount"])
            corrections.add(int(r["id"]))
        elif (r.get("entry_type") or "revenue") != "revenue":
            orphans.append(int(r["id"]))
    out: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if (r.get("entry_type") or "revenue") != "revenue" or int(r["id"]) in corrections:
            continue
        owner = by_client.get(int(r["client_id"])) if r.get("client_id") else None
        if owner is None and not r.get("client_id"):
            text = " ".join(str(r.get(k) or "") for k in ("idempotency_key", "description", "source_name")).lower()
            hits = [c["id"] for c in customers if any(m in text for m in c["match"])]
            owner = hits[0] if len(hits) == 1 else None
        if owner is None:
            orphans.append(int(r["id"]))
            continue
        out[owner].append({"id": int(r["id"]), "date": dt.date.fromisoformat(str(r["revenue_date"])[:10]),
                           "amount": round(float(r["amount"]) + net[int(r["id"])], 2),
                           "currency": (r.get("currency") or "THB").upper(), "received": bool(r.get("received"))})
    for payments in out.values():
        payments.sort(key=lambda p: (p["date"], p["id"]))
    return dict(out), sorted(orphans)


def cycle_payments(customer: dict[str, Any], payments: list[dict]) -> list[dict]:
    return [p for p in payments if p["id"] not in customer["one_off"]]


def next_renewal(customer: dict[str, Any], payments: list[dict]) -> dt.date | None:
    """The end of the agreed term when there is one, else one cycle after the last payment."""
    if customer["status"] != "active":
        return None
    if customer["term_end"]:
        return customer["term_end"]
    paid = cycle_payments(customer, payments)
    if customer["cycle_months"] and paid:
        return add_months(paid[-1]["date"], customer["cycle_months"])
    return None


# ---------------------------------------------------------------------------------------------
# Tickets
# ---------------------------------------------------------------------------------------------
def when(value: Any) -> dt.datetime | None:
    if not value:
        return None
    moment = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)).astimezone(BANGKOK)


def business_hours(start: dt.datetime, end: dt.datetime, holidays: set[dt.date] = frozenset()) -> float:
    """Working hours between two moments: Monday to Friday, OPEN to CLOSE, Bangkok time, no holidays."""
    start, end = start.astimezone(BANGKOK), end.astimezone(BANGKOK)
    total, day = 0.0, start.date()
    while day <= end.date():
        if day.weekday() < 5 and day not in holidays:
            a = max(start, dt.datetime.combine(day, OPEN, BANGKOK))
            b = min(end, dt.datetime.combine(day, CLOSE, BANGKOK))
            total += max(0.0, (b - a).total_seconds() / 3600)
        day += dt.timedelta(days=1)
    return total


def _tag(tags: list[str], prefix: str) -> str | None:
    return next((t[len(prefix):] for t in tags if t.startswith(prefix)), None)


NOTE_TIME = r"(?m)^(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?(?:Z|[+-]\d\d:\d\d)) "


def _logged(notes: str, word: str) -> dt.datetime | None:
    """The time on the last ``<ISO time> <word>`` line of the ticket log."""
    found = re.findall(NOTE_TIME + re.escape(word) + r"\b", notes)
    return when(found[-1]) if found else None


def parse_ticket(task: dict[str, Any], now: dt.datetime, holidays: set[dt.date] = frozenset()) -> dict[str, Any] | None:
    """One support ticket with its SLA result, or None for a dry run, spam or a cancelled ticket."""
    tags = [str(t) for t in task.get("tags") or []]
    if "dry-run" in tags or "spam" in tags or task.get("status") == "cancelled" \
            or (task.get("archived_at") and task.get("status") != "done"):  # put away unfinished: a duplicate or a mistake
        return None
    notes = task.get("notes") or ""
    priority = min(4, max(1, int(task.get("priority") or 4)))
    opened = _logged(notes, "received") or when(task["created_at"])
    responded = when(task.get("started_at"))
    closed = when(task.get("completed_at"))
    is_open = task.get("status") != "done"
    solved = None if is_open and "resolved" not in tags else (_logged(notes, "resolved") or closed)
    first_limit, fix_limit = SLA[priority]
    first = business_hours(opened, responded or closed or now, holidays)
    fix = business_hours(opened, solved or now, holidays)
    past = "history" in tags  # written down long after it happened: it counts as feedback, not for the SLA
    csat = _tag(tags, "csat:")
    return {
        "number": task["id"], "ref": task.get("external_id") or f"#{task['id']}", "type": _tag(tags, "type:") or "question",
        "customer": _tag(tags, "cust:"), "product": _tag(tags, "product:"), "theme": _tag(tags, "theme:"),
        "roadmap": _tag(tags, "roadmap:"), "priority": priority, "opened": opened, "open": is_open,
        "csat": int(csat) if csat and csat.isdigit() and 1 <= int(csat) <= 5 else None, "reopened": "reopened" in tags,
        # None = no answer on record and still inside the limit: neither met nor broken.
        "first_ok": None if past or (not responded and first <= first_limit) else first <= first_limit,
        "fix_ok": None if past or fix_limit is None or (solved is None and fix <= fix_limit) else fix <= fix_limit,
        "waiting": "wait:customer" in tags, "history": past,
        "unanswered": not past and not is_open and not responded,  # closed, but nobody wrote down the first answer
    }


def ticket_customer(ticket: dict[str, Any], customers: list[dict[str, Any]]) -> str | None:
    ref = ticket["customer"] or ""
    for c in customers:
        if ref == c["id"] or (c.get("crm_client") and ref == f"crm-income:{c['crm_client']}"):
            return c["id"]
    return None


def share(values: list[bool | None]) -> tuple[int, int]:
    judged = [v for v in values if v is not None]
    return sum(judged), len(judged)


def feedback_groups(tickets: list[dict[str, Any]], today: dt.date,
                    customers: list[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """Customer voice per product and theme, and whether the roadmap has an answer yet.

    A group goes to the roadmap review when two customers say the same thing, or one complains."""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for t in tickets:
        if t["type"] in VOICE_TYPES:
            groups[(t["product"] or "ไม่ระบุ", t["theme"] or "ไม่ระบุ")].append(t)
    out = []
    for (product, theme), items in sorted(groups.items()):
        people = {ticket_customer(t, customers) or t["customer"] or t["ref"] for t in items}
        decisions = sorted({t["roadmap"] for t in items if t["roadmap"]})
        complaint = any(t["type"] == "complaint" for t in items)
        waiting = (today - min(t["opened"].date() for t in items)).days
        out.append({"product": product, "theme": theme, "count": len(items), "customers": len(people),
                    "complaint": complaint, "decisions": decisions, "days": waiting,
                    "needs_decision": not decisions and (complaint or len(people) >= 2),
                    "late": not decisions and (complaint or len(people) >= 2) and waiting > UNDECIDED_DAYS})
    return sorted(out, key=lambda g: (not g["needs_decision"], -g["customers"], -g["count"], g["product"], g["theme"]))


# ---------------------------------------------------------------------------------------------
# Health and churn
# ---------------------------------------------------------------------------------------------
def health(customer: dict[str, Any], payments: list[dict], tickets: list[dict[str, Any]], today: dt.date) -> dict[str, Any]:
    """0-100 from the parts that have data. ``coverage`` says how much of the score is known."""
    parts: dict[str, float | None] = dict.fromkeys(WEIGHTS)
    paid = cycle_payments(customer, payments)
    if paid and customer["cycle_months"]:
        late = (today - add_months(paid[-1]["date"], customer["cycle_months"])).days
        parts["payment"] = 100 if late <= 0 else 70 if late <= 7 else 35 if late <= 30 else 0
    elif payments and not customer["cycle_months"]:
        parts["payment"] = 100 if len(payments) >= 2 else 70
    stars = [r["stars"] for r in customer["ratings"] if (today - r["date"]).days <= RATING_FRESH]
    stars += [t["csat"] for t in tickets if t["csat"]]
    if stars:
        parts["satisfaction"] = max(0.0, (sum(stars) / len(stars) - 1) / 4 * 100)
    live = [t for t in tickets if not t["history"]]
    if live:
        broken = sum(1 for t in live if t["first_ok"] is False or t["fix_ok"] is False)
        complaints = sum(1 for t in live if t["type"] == "complaint" and t["open"])
        parts["support"] = max(0, 100 - 25 * broken - 40 * complaints)
    results = customer["results"]
    if results and (today - results["as_of"]).days <= RESULTS_FRESH:
        parts["results"] = {"up": 100, "flat": 60, "down": 15}[results["trend"]]
    if customer["last_contact"]:
        silent = (today - customer["last_contact"]).days
        parts["contact"] = 100 if silent <= 14 else 60 if silent <= 30 else 20
    known = {k: v for k, v in parts.items() if v is not None}
    coverage = sum(WEIGHTS[k] for k in known)
    score = round(sum(WEIGHTS[k] * v for k, v in known.items()) / coverage) if coverage else None
    if score is None or coverage < MIN_COVERAGE:
        band = "unknown"
    else:
        band = "green" if score >= 75 else "yellow" if score >= 50 else "red"
    return {"score": score, "coverage": coverage, "band": band, "parts": parts,
            "missing": [k for k, v in parts.items() if v is None]}


def churn(customer: dict[str, Any], payments: list[dict], tickets: list[dict[str, Any]], renewal: dt.date | None,
          today: dt.date) -> tuple[str, list[str]]:
    """(low | medium | high, the reasons). Only for customers still with us."""
    points, why = 0, []
    if customer["cycle_months"] and renewal and renewal < today:
        late = (today - renewal).days
        points += 3 if late > 7 else 1
        why.append(f"เลยวันต่ออายุ {late} วัน")
    results = customer["results"]
    if results and results["trend"] == "down" and (today - results["as_of"]).days <= RESULTS_FRESH:
        points += 2
        why.append(f"ผลงานลดลง ({results['note']})" if results["note"] else "ผลงานลดลง")
    if any(t["type"] == "complaint" and t["open"] for t in tickets):
        points += 3
        why.append("มีคำร้องเรียนที่ยังไม่ปิด")
    marks = sorted([(r["date"], r["stars"]) for r in customer["ratings"]]
                   + [(t["opened"].date(), t["csat"]) for t in tickets if t["csat"]])
    if marks and marks[-1][1] <= 3:
        points += 2
        why.append(f"คะแนนล่าสุด {marks[-1][1]:g}/5")
    if renewal and 0 <= (renewal - today).days <= RENEWAL_WINDOW and customer["offer"] in ("none", "drafted"):
        points += 1
        why.append("ใกล้ต่ออายุแต่ยังไม่ได้ส่งข้อเสนอ")
    if customer["last_contact"] and (today - customer["last_contact"]).days > 30:
        points += 1
        why.append("ไม่ได้ติดต่อเกิน 30 วัน")
    for risk in customer["risks"]:
        points += {"low": 0, "medium": 1, "high": 2}[risk["severity"]]
        why.append(risk["note"])
    return ("high" if points >= 4 else "medium" if points >= 2 else "low"), why


# ---------------------------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------------------------
def build_report(register: dict[str, Any], rows: list[dict[str, Any]], tasks: list[dict[str, Any]],
                 now: dt.datetime) -> dict[str, Any]:
    now = now.astimezone(BANGKOK)
    today, customers = now.date(), register["customers"]
    payments, orphans = assign_payments(customers, rows)
    tickets = [t for t in (parse_ticket(task, now, register["holidays"]) for task in tasks) if t]
    year_ago = today - dt.timedelta(days=365)
    income: dict[str, float] = defaultdict(float)
    foreign: dict[str, float] = defaultdict(float)
    lines = []
    for c in customers:
        mine = payments.get(c["id"], [])
        for p in mine:  # all of them: a chargeback with its fee is a loss and counts as one
            if p["date"] > year_ago:
                if p["currency"] == "THB":
                    income[c["id"]] += p["amount"]
                else:
                    foreign[p["currency"]] += p["amount"]
        mine = [p for p in mine if p["amount"] > 0]
        own = [t for t in tickets if ticket_customer(t, customers) == c["id"]]
        renewal, fees = next_renewal(c, mine), cycle_payments(c, mine)
        level, why = churn(c, mine, own, renewal, today) if c["status"] != "past" else ("-", [])
        score = health(c, mine, own, today) if c["status"] != "past" else None
        if score and score["band"] == "green" and level == "high":
            score["band"] = "yellow"  # good history does not make a customer who may leave a green one
        lines.append({"customer": c, "payments": mine, "tickets": own, "renewal": renewal, "health": score,
                      "churn": level, "why": why,
                      "mrr": round(fees[-1]["amount"] / c["cycle_months"], 2)
                      if c["status"] == "active" and c["cycle_months"] and fees and fees[-1]["currency"] == "THB" else 0.0,
                      "pending": [p for p in mine if not p["received"] and (today - p["date"]).days > PENDING_DAYS]})
    buyers = [x for x in lines if x["payments"]]
    total, earned = sum(income.values()), sum(v for v in income.values() if v > 0)  # shares: of what came in, not of the net
    top = max(income.items(), key=lambda kv: kv[1], default=(None, 0.0))
    recurring = sum(max(0.0, income[x["customer"]["id"]]) for x in lines if x["customer"]["cycle_months"])
    before = {x["customer"]["id"] for x in buyers
              if any(90 < (today - p["date"]).days <= 180 for p in x["payments"])}
    kept = {x["customer"]["id"] for x in buyers if x["customer"]["id"] in before
            and any((today - p["date"]).days <= 90 for p in x["payments"])}
    stars = [(r["date"], r["stars"]) for c in customers for r in c["ratings"] if r["date"] > year_ago]
    csat = [t["csat"] for t in tickets if t["csat"] and t["opened"].date() > year_ago]
    return {
        "today": today, "lines": lines, "tickets": tickets, "orphans": orphans,
        "feedback": feedback_groups(tickets, today, customers),
        "metrics": {
            "mrr": sum(x["mrr"] for x in lines), "income": total, "foreign": dict(foreign),
            "recurring_share": recurring / earned if earned else None,
            "top": top[0], "top_share": top[1] / earned if earned else None,
            "buyers": len(buyers), "repeat": sum(1 for x in buyers if len(x["payments"]) >= 2),
            "kept": len(kept), "before": len(before),
            "stars": (sum(s for _d, s in stars) / len(stars), len(stars)) if stars else None,
            "csat": (sum(csat) / len(csat), len(csat)) if csat else None,
            "first": share([t["first_ok"] for t in tickets]), "fix": share([t["fix_ok"] for t in tickets]),
            "reopened": sum(t["reopened"] for t in tickets), "open": sum(t["open"] for t in tickets),
        },
    }


BAND_TH = {"green": "🟢 ดี", "yellow": "🟡 เฝ้าดู", "red": "🔴 เสี่ยง", "unknown": "⚪ ข้อมูลไม่พอ"}
CHURN_TH = {"low": "ต่ำ", "medium": "กลาง", "high": "**สูง**", "-": "-"}
OFFER_TH = {"none": "ยังไม่มี", "drafted": "ร่างแล้ว รอเจ้าของส่ง", "sent": "ส่งแล้ว", "accepted": "ตกลงแล้ว",
            "declined": "ไม่ต่อ"}


def cell(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text)).replace("|", "\\|").strip() or "-"


def pct(part: float | None) -> str:
    return "ยังไม่มีข้อมูล" if part is None else f"{part * 100:.0f}%"


def ratio(pair: tuple[int, int]) -> str:
    return f"{pair[0] / pair[1] * 100:.0f}% ({pair[0]}/{pair[1]})" if pair[1] else "ยังไม่มีข้อมูล"


def render(report: dict[str, Any]) -> str:
    today, m, lines = report["today"], report["metrics"], report["lines"]
    names = {x["customer"]["id"]: x["customer"]["name"] for x in lines}
    out = ["---", "title: สถานะลูกค้า", "status: generated", "tags: [customer-success, retention, report]",
           f"updated: {today}", "description: สุขภาพลูกค้า วันต่ออายุ ความเสี่ยง งานซัพพอร์ต และเสียงลูกค้า สร้างอัตโนมัติ", "---", "",
           "# สถานะลูกค้า", "",
           f"อัปเดต {today} · สร้างโดย `customer_success.py` อย่าแก้ไฟล์นี้ด้วยมือ (แก้ที่ [customer-register.yaml](customer-register.yaml))", "",
           "## ภาพรวม", "", "| ตัววัด | ค่า |", "|---|---|",
           f"| รายได้ประจำต่อเดือน | {m['mrr']:,.0f} บาท |",
           f"| รายได้ 12 เดือน | {m['income']:,.0f} บาท"
           + "".join(f" + {v:,.0f} {k}" for k, v in sorted(m["foreign"].items())) + " |",
           f"| ส่วนที่มาจากลูกค้าประจำ (เฉพาะเงินบาท) | {pct(m['recurring_share'])} |",
           f"| ลูกค้ารายใหญ่สุด (เฉพาะเงินบาท) | {cell(names.get(m['top'], '-'))} {pct(m['top_share'])}"
           + (" ⚠️ พึ่งรายเดียวเกินครึ่ง" if (m["top_share"] or 0) >= CONCENTRATION else "") + " |",
           f"| ลูกค้าที่ซื้อซ้ำ | {m['repeat']} จาก {m['buyers']} ราย |",
           f"| ลูกค้าช่วง 91-180 วันก่อนที่ยังซื้อใน 90 วันนี้ | {ratio((m['kept'], m['before']))} |",
           "| คะแนนรีวิวที่จดไว้ใน 12 เดือน | " + (f"{m['stars'][0]:.1f}/5 จาก {m['stars'][1]} รีวิว" if m["stars"] else "ยังไม่มีข้อมูล") + " |",
           "| CSAT หลังปิดเรื่อง | " + (f"{m['csat'][0]:.1f}/5 จาก {m['csat'][1]} เรื่อง" if m["csat"] else "ยังไม่มีข้อมูล") + " |",
           f"| ตอบครั้งแรกทันเวลา (เป้า 95%) | {ratio(m['first'])} |",
           f"| แก้เสร็จทันเวลา (เป้า 85%) | {ratio(m['fix'])} |",
           f"| เรื่องที่ยังเปิด / เปิดซ้ำ | {m['open']} / {m['reopened']} |", "",
           "## ลูกค้าที่ดูแลอยู่", "",
           "| ลูกค้า | บริการ | สุขภาพ | รู้ข้อมูล | โอกาสเลิก | เหตุผล | ก้าวต่อไป |", "|---|---|---|---:|---|---|---|"]
    order = {"high": 0, "medium": 1, "low": 2, "-": 3}
    for x in sorted((x for x in lines if x["health"]), key=lambda x: (order[x["churn"]], x["customer"]["id"])):
        c, h, step = x["customer"], x["health"], x["customer"]["next_step"]
        score = f" {h['score']}" if h["band"] != "unknown" else ""
        plan = "**ยังไม่กำหนด**"
        # No warning sign found is only good news when enough is known about the customer.
        risk = "ยังบอกไม่ได้" if h["band"] == "unknown" and x["churn"] == "low" else CHURN_TH[x["churn"]]
        if step:
            plan = cell(step["what"] + (f" (ภายใน {step['due']})" if step["due"] else ""))
        out.append(f"| {cell(c['name'])} | {cell(', '.join(c.get('services') or []))} | {BAND_TH[h['band']]}{score} "
                   f"| {h['coverage']}% | {risk} | {cell('; '.join(x['why']))} "
                   f"| {plan} |")
    missing = [f"- {cell(x['customer']['name'])}: ยังไม่มีข้อมูล {', '.join(PART_TH[k] for k in x['health']['missing'])}"
               for x in lines if x["health"] and x["health"]["missing"]]
    out += ["", *missing] if missing else []
    out += ["", "## ต่ออายุ", ""]
    renewals = sorted((x for x in lines if x["renewal"]), key=lambda x: x["renewal"])
    if renewals:
        out += ["| วันที่ | อีกกี่วัน | ลูกค้า | ยอดล่าสุด | ข้อเสนอ |", "|---|---:|---|---:|---|"]
        for x in renewals:
            last = f"{x['payments'][-1]['amount']:,.0f} {x['payments'][-1]['currency']}" if x["payments"] else "-"
            out.append(f"| {x['renewal']} | {(x['renewal'] - today).days} | {cell(x['customer']['name'])} | {last} "
                       f"| {OFFER_TH[x['customer']['offer']]} |")
    else:
        out.append("ไม่มีลูกค้าที่มีรอบต่ออายุ")
    past = sorted((x for x in lines if x["customer"]["status"] == "past" and x["customer"].get("follow_up")),
                  key=lambda x: x["payments"][-1]["date"] if x["payments"] else dt.date.min, reverse=True)
    out += ["", "## ลูกค้าเก่าที่ชวนกลับได้", ""]
    if past:
        out += ["| ลูกค้า | ซื้อล่าสุด | ผ่านมา | สิ่งที่น่าเสนอ |", "|---|---|---:|---|"]
        for x in past:
            last = x["payments"][-1]["date"] if x["payments"] else None
            out.append(f"| {cell(x['customer']['name'])} | {last or 'ก่อนเริ่มสมุด'} "
                       f"| {f'{(today - last).days} วัน' if last else '-'} | {cell(x['customer']['follow_up'])} |")
    else:
        out.append("ไม่มี")
    out += ["", "## เสียงลูกค้ากับแผนพัฒนา", ""]
    if report["feedback"]:
        out += ["| สินค้า | เรื่อง | จำนวน | ลูกค้า | การตัดสินใจ |", "|---|---|---:|---:|---|"]
        for g in report["feedback"]:
            verdict = ", ".join(g["decisions"]) or (("**เกินกำหนดตัดสิน**" if g["late"] else "รอตัดสิน")
                                                    if g["needs_decision"] else "เก็บไว้ก่อน (รายเดียว)")
            out.append(f"| {cell(g['product'])} | {cell(g['theme'])}{' ⚠️ ร้องเรียน' if g['complaint'] else ''} | {g['count']} "
                       f"| {g['customers']} | {cell(verdict)} |")
    else:
        out.append("ยังไม่มีรายการ")
    gaps = [f"- รายรับแถว {', '.join(map(str, report['orphans']))} ในสมุดยังไม่รู้ว่าเป็นของลูกค้ารายไหน"] if report["orphans"] else []
    gaps += [f"- {cell(x['customer']['name'])}: จ่ายแล้วแต่ยังไม่ได้รับเงินเกิน {PENDING_DAYS} วัน "
             f"({', '.join(str(p['date']) for p in x['pending'])})" for x in lines if x["pending"]]
    gaps += [f"- {cell(x['customer']['name'])}: ไม่มีรายรับในสมุด" for x in lines
             if not x["payments"] and x["customer"]["status"] != "trial"]
    known = [x["customer"] for x in lines]
    gaps += [f"- เรื่อง {t['ref']} ไม่ได้ผูกกับลูกค้าในทะเบียน" for t in report["tickets"] if not ticket_customer(t, known)]
    gaps += [f"- เรื่อง {t['ref']} ปิดแล้วแต่ไม่ได้บันทึกเวลาตอบครั้งแรก" for t in report["tickets"] if t["unanswered"]]
    out += ["", "## ข้อมูลที่ต้องตามเก็บ", "", *(gaps or ["ไม่มี"])]
    return "\n".join(out) + "\n"


@contextlib.contextmanager
def one_at_a_time(lock: Path) -> Iterator[None]:
    """One run at a time on this machine. The task token lives only on the workstation, so that is enough."""
    lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


# ---------------------------------------------------------------------------------------------
# Alert to the owner
# ---------------------------------------------------------------------------------------------
def alert_items(report: dict[str, Any]) -> dict[str, str]:
    """key -> Thai line for the owner. A key is told once."""
    today, items = report["today"], {}
    for x in report["lines"]:
        c = x["customer"]
        if x["renewal"] and c["offer"] in ("none", "drafted") and (x["renewal"] - today).days <= OFFER_WINDOW:
            items[f"renewal:{c['id']}:{x['renewal']}"] = f"{c['name']}: ต่ออายุ {x['renewal']} ข้อเสนอ{OFFER_TH[c['offer']]}"
        if x["churn"] == "high":
            items[f"churn:{c['id']}:{today:%Y-%m}"] = f"{c['name']}: เสี่ยงเลิกสูง - {'; '.join(x['why'])}"
        step = c["next_step"]
        if step and step["due"] and step["due"] < today and c["status"] != "past":
            items[f"step:{c['id']}:{step['due']}"] = f"{c['name']}: เลยกำหนด \"{step['what']}\" ({step['due']})"
    for t in report["tickets"]:
        if t["open"] and (t["first_ok"] is False or (t["fix_ok"] is False and not t["waiting"])):
            items[f"sla:{t['ref']}"] = f"เรื่อง {t['ref']} (P{t['priority']}) เกินเวลา"
        if t["type"] == "complaint" and t["open"]:
            items[f"complaint:{t['ref']}"] = f"คำร้องเรียน {t['ref']} ยังไม่ปิด"
    for g in report["feedback"]:
        if g["late"]:
            items[f"roadmap:{g['product']}:{g['theme']}"] = f"เสียงลูกค้าเรื่อง {g['theme']} ({g['product']}) รอตัดสินเกิน {UNDECIDED_DAYS} วัน"
    return items


def send_alert(report: dict[str, Any], *, state_file: Path | None = None,
               queue: Callable[[dict[str, Any]], tuple[str, Any]] | None = None) -> str:
    state_file = state_file or STATE_FILE
    with one_at_a_time(state_file.parent / "alert.lock"):
        return _send_alert(report, state_file, queue)


def _send_alert(report: dict[str, Any], state_file: Path,
                queue: Callable[[dict[str, Any]], tuple[str, Any]] | None) -> str:
    today = report["today"].isoformat()
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    items, told = alert_items(report), set(state.get("notified", []))
    new = {k: v for k, v in items.items() if k not in told}
    if not new:
        return "nothing new"
    if state.get("last_alert") == today:
        return "already alerted today"
    if queue is None:
        from income_mail_sync import _queue_notification as queue  # noqa: PLC0415
    head, tail = "เรื่องลูกค้าที่ต้องดู (ยังไม่ได้ส่งอะไรถึงลูกค้า):", f"สรุปเต็ม: knowledge-base {STATUS_PATH}"
    sent, size = {}, len(head) + len(tail) + 2
    for key, line in new.items():  # what does not fit is told the next day, not dropped
        line = f"• {line[:1000]}"
        if size + len(line) + 1 > MESSAGE_LIMIT:
            break
        sent[key], size = line, size + len(line) + 1
    message = "\n".join([head, *sent.values(), tail])
    outcome, _entry = queue({"title": "ลูกค้า: ต่ออายุ ความเสี่ยง และเรื่องค้าง", "message": message,
                             "notification_type": "platform_check", "severity": "warning", "channel": "console",
                             "metadata": {"source": "customer_success", "items": len(sent)},
                             "dedupe_key": f"customer-success:{today}"})
    # Any other outcome is an alert of today that was queued before: what it said is not known, so tell again tomorrow.
    done = set(sent) if outcome == "created" else set()
    state_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_file.write_text(json.dumps({"notified": sorted(told | done), "last_alert": today}, indent=1), encoding="utf-8")
    return f"alert {outcome} ({len(sent)} items)"


# ---------------------------------------------------------------------------------------------
# Record a ticket
# ---------------------------------------------------------------------------------------------
def ticket_fields(args: argparse.Namespace, customers: list[dict[str, Any]], number: str) -> dict[str, Any]:
    customer = next((c for c in customers if c["id"] == args.customer), None)
    if customer is None:
        raise RegisterError(f"customer {args.customer!r} is not in the register ({', '.join(c['id'] for c in customers)})")
    for name in ("product", "theme", "roadmap"):
        value = getattr(args, name)
        if value and not re.fullmatch(r"[a-z0-9][a-z0-9-]*", value):
            raise RegisterError(f"--{name}: small letters, digits and dashes only")
    ref = f"crm-income:{customer['crm_client']}" if customer.get("crm_client") else customer["id"]
    product = args.product or customer.get("product")
    tags = [f"line:{customer.get('line') or 'unknown'}", f"type:{args.type}", f"ch:{args.channel}", f"cust:{ref}",
            *([f"product:{product}"] if product else []), *([f"theme:{args.theme}"] if args.theme else []),
            *([f"roadmap:{args.roadmap}"] if args.roadmap else []), *([f"csat:{args.csat}"] if args.csat else []),
            *(["history"] if args.history else [])]
    priority = args.priority or (1 if args.type in START_P1 else 3 if args.type in ("defect", "complaint", "billing") else 4)
    fields = {"title": f"{number} · {args.title}", "description": args.text or args.title, "project": "support",
              "priority": priority, "tags": tags}
    if args.received:  # the SLA counts from when the customer wrote, not from when it was written down
        try:
            received = dt.datetime.fromisoformat(args.received)
        except ValueError:
            raise RegisterError("--received: use 2030-01-31T14:05") from None
        received = received if received.tzinfo else received.replace(tzinfo=BANGKOK)
        fields["notes"] = f"{received.isoformat(timespec='minutes')} received via {args.channel}"
    return fields


def next_ticket_id(tasks: list[dict[str, Any]], today: dt.date) -> str:
    prefix = f"SUP-{today:%Y%m%d}-"
    used = [int(str(t["external_id"])[len(prefix):]) for t in tasks
            if str(t.get("external_id") or "").startswith(prefix) and str(t["external_id"])[len(prefix):].isdigit()]
    return f"{prefix}{max(used, default=0) + 1:03d}"


# ---------------------------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------------------------
def read_register(store: Any, path: Path | None) -> dict[str, Any]:
    if path:
        return load_register(path.read_text(encoding="utf-8"))
    found = store.get(REGISTER_PATH) if store else None
    if not found:
        raise RegisterError(f"no {REGISTER_PATH} in the knowledge store")
    return load_register(found[0].decode("utf-8"))


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument("--register", type=Path, help="read the register from this file instead of the knowledge store")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("report", help="print the status page")
    r.add_argument("--publish", action="store_true", help=f"write it to {STATUS_PATH}")
    r.add_argument("--alert", action="store_true", help="queue one alert a day for the owner")
    t = sub.add_parser("record", help="record what a customer said as a support ticket")
    t.add_argument("--type", required=True, choices=TICKET_TYPES)
    t.add_argument("--customer", required=True, help="id in the register")
    t.add_argument("--channel", required=True, choices=CHANNELS)
    t.add_argument("--title", required=True)
    t.add_argument("--text", help="the message, with passwords, card numbers and personal data taken out")
    t.add_argument("--received", help="when the customer wrote, Bangkok time (2030-01-31T14:05); default: now")
    t.add_argument("--priority", type=int, choices=(1, 2, 3, 4))
    t.add_argument("--product")
    t.add_argument("--theme", help="a short word that groups the same request, e.g. keyword-overlap")
    t.add_argument("--roadmap", help="the task number or short name of the decision that answers it")
    t.add_argument("--history", action="store_true", help="an old, finished matter: saved as closed, left out of the SLA")
    t.add_argument("--csat", type=int, choices=(1, 2, 3, 4, 5))
    t.add_argument("--yes", action="store_true", help="write it (without it: only show it)")
    return p


def main(argv: list[str] | None = None, *, store: Any = None, ledger: Any = None, tasks: Any = None,
         queue: Callable[..., Any] | None = None, now: dt.datetime | None = None) -> int:
    args = parser().parse_args(argv)
    now = now or dt.datetime.now(BANGKOK)
    try:
        if store is None and (args.register is None or getattr(args, "publish", False)):
            from knowledge_store import open_store  # noqa: PLC0415
            store = open_store(diary=False)
        register = read_register(store, args.register)
        if tasks is None:
            from task_store import open_task_store  # noqa: PLC0415
            tasks = open_task_store(None, "owner-cli", channel="cli")
        tickets = tasks.list(project="support", include_archived=True)
        if args.command == "report":
            if ledger is None:
                from crm_ledger import open_crm_ledger  # noqa: PLC0415
                ledger = open_crm_ledger()
            rows, _totals = ledger.revenue_all()
    except Exception as exc:  # noqa: BLE001 - a half-read page would call a customer at risk healthy
        detail = f": {exc}" if isinstance(exc, RegisterError) else ""
        print(f"customer_success: not written, a source cannot be read ({type(exc).__name__}{detail})", file=sys.stderr)
        return 2
    if args.command == "record":
        today = now.astimezone(BANGKOK).date()
        try:
            with one_at_a_time(STATE_FILE.parent / "record.lock") if args.yes else contextlib.nullcontext():
                number = next_ticket_id(tasks.list(project="support", include_archived=True) if args.yes else tickets, today)
                fields = ticket_fields(args, register["customers"], number)
                print(json.dumps({"ticket": number, **fields}, ensure_ascii=False, indent=2))
                if not args.yes:
                    print("dry run: add --yes to write it")
                    return 0
                if tasks.find_external("support", number):  # taken from another machine since the list was read
                    raise RegisterError(f"{number} was just taken, run it again")
                outcome, task = tasks.upsert_external("support", number, fields)
        except RegisterError as exc:
            print(f"customer_success: {exc}", file=sys.stderr)
            return 2
        if args.history:
            tasks.complete(task)
        print(f"{outcome}: {number} (task {task}){', closed' if args.history else ''}")
        return 0
    report = build_report(register, rows, tickets, now)
    text = render(report)
    if args.publish:
        from income_mail_sync import publish  # noqa: PLC0415
        if store is None:
            print("customer_success: the knowledge store is not configured, not published", file=sys.stderr)
            return 2
        print(f"published {STATUS_PATH} version {publish(store, text, STATUS_PATH)}")
    else:
        print(text)
    if args.alert:
        print(send_alert(report, queue=queue))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
