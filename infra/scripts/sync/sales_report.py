#!/usr/bin/env python3
"""Sales report: enquiries, deals, quotes and money on one page.

The income watcher (income_mail_sync.py) follows money that arrived and drops an enquiry nobody paid for
after 14 days, so lost enquiries were never counted. This report keeps them. It joins three sources:

* Fastwork mails (read-only): every "new order" mail is an enquiry, a later payment by the same buyer is a win;
* the income CRM: open deals by stage and service, overdue next actions, won and lost deals, lost reasons, quotes;
* the CRM revenue ledger: money booked per kind of work.

    python3 sales_report.py                      # print the report (default: this calendar year)
    python3 sales_report.py --since 2026-01-01   # another start
    python3 sales_report.py --json               # machine output
    python3 sales_report.py --publish            # write opportunities/planning/SALES-REPORT.md

Rules
* Read-only on Gmail, the CRM and the ledger; ``--publish`` writes one knowledge store page and nothing else.
* The page names order codes, deal ids and service kinds, never buyers or companies.
* A buyer counts once per period, whatever number of enquiries they sent. A buyer who had already paid
  before the period's first enquiry (``HISTORY_DAYS`` back) is returning and stays out of the new-buyer rate.
* Won and lost deals and quotes count when they closed or were written in the period; open deals always count.
* An unpaid enquiry younger than ``OPEN_DAYS`` is still open, not lost.
* Why an enquiry was lost is not in the mails. The CRM holds it: when a deal closes as lost, log an activity
  whose outcome starts with ``lost:<reason>`` (reasons: ``LOST_REASONS``). A lost deal without one is
  counted as "not recorded", never guessed.
* A rate is shown with its counts; under ``SMALL_SAMPLE`` it is marked as too small to judge.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Any, Iterable

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "utils")]
import income_mail_sync as ims  # noqa: E402

REPORT_PATH = "opportunities/planning/SALES-REPORT.md"
HISTORY_DAYS = 365   # mails read before the period, to know who had already paid
OPEN_DAYS = 30       # an unpaid enquiry is still worth an answer this long
STAGE_CAP = 100      # the CRM hands over at most this many deals per stage
QUOTE_CAP = 50       # and this many quotes, newest first
SMALL_SAMPLE = 30    # fewer cases than this: show the counts, do not judge the rate
OPEN_STAGES = ("lead", "contacted", "discovery", "proposal", "negotiation")
STAGE_TH = {"lead": "ลีด", "contacted": "ติดต่อแล้ว", "discovery": "คุยความต้องการ", "proposal": "ส่งข้อเสนอแล้ว",
            "negotiation": "ต่อรอง"}
LOST_REASONS = {"price": "ราคา", "no-reply": "เงียบหาย", "timing": "ยังไม่ใช่เวลา", "competitor": "เลือกเจ้าอื่น",
                "scope": "งานไม่ตรงกับที่รับ", "slow": "เราตอบช้า", "trust": "ยังไม่มั่นใจในผลงาน",
                "duplicate": "ซ้ำ", "not-fit": "คัดออกเอง"}
NOT_A_LOSS = ("duplicate", "not-fit")  # closed by us before any offer: kept out of the win rate
# Deal sources shown by name. Any other text in that field may hold a person's name and is shown as "other".
SOURCES = ("fastwork-enquiry", "store-check", "research", "research-web", "research-agency", "research-overseas",
           "research-pilot", "existing-client", "referral", "website")
# Offer codes shown by name, for the same reason; any other text shows its service line only.
OFFERS = ("SEO-1", "SEO-2", "SEO-3", "SEO-MONTHLY", "BOT-1", "BOT-2", "BOT-CARE", "AUTO-1", "EDU-1", "WEB-1", "WEB-2", "CARE-1", "CARE-2",
          "PARTNER-8H", "SPRINT-20H", "AIACT", "AISEC", "YAEKCHIN-PILOT", "SUANKLANG-PILOT", "POSTTOSALE-PILOT")
LOST_RE = re.compile(r"^\s*lost:\s*([a-z-]+)", re.IGNORECASE)
# One service line joins the offer codes (deal ``service_type``, the part before the first "-") with the kinds
# of work the income watcher reads from order mails and ledger rows.
LINES: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("SEO", ("SEO",), ("SEO รายเดือน",)),
    ("แชตบอตและอัตโนมัติ", ("BOT", "AUTO"), ("AI chatbot / automation",)),
    ("คอร์สสร้างเว็บด้วย AI", ("EDU",), ("คอร์สสร้างเว็บด้วย AI",)),
    ("เว็บไซต์และดูแลเว็บ", ("WEB", "CARE"), ("เว็บหน้าเดียว",)),
    ("รับช่วงงานและพัฒนา", ("PARTNER", "SPRINT", "HOUR"), ("Shopify funnel",)),
    ("ตรวจและทำเอกสาร AI", ("AIACT", "AISEC"), ()),
    ("สินค้าของเรา", ("YAEKCHIN", "SUANKLANG", "POSTTOSALE"), ()),
)
OTHER_LINE = "อื่นๆ"
OTHER_WORK = "งานอื่น"  # the income watcher's name for work it does not know: two of these need not be the same work
QUOTE_TH = {"draft": "ร่าง", "sent": "ส่งแล้ว", "accepted": "ลูกค้ารับ", "declined": "ลูกค้าไม่รับ", "withdrawn": "ถอน"}


@dataclass
class Buyer:
    """One buyer's path in the period; ``key`` never leaves this module."""

    key: str
    first: dt.date
    refs: list[tuple[dt.date, str, str]] = field(default_factory=list)  # (date, order code, kind of work)
    paid: list[tuple[dt.date, str]] = field(default_factory=list)
    approved: list[str] = field(default_factory=list)  # kinds of work approved: bought, also without a payment mail
    returning: bool = False
    unanswered: bool = True  # no payment or approval of the newest enquiry

    @property
    def kind(self) -> str:
        """The kind of work first asked for."""
        return self.refs[0][2]

    @property
    def won(self) -> bool:
        return bool(self.paid or self.approved)


def buyer_key(name: str) -> str:
    """One key per buyer name; only case and spacing between words may differ from mail to mail."""
    return " ".join(name.split()).casefold()


def answers(later: ims.Event, enquiry: ims.Event) -> bool:
    """Whether a later mail settles this very enquiry: its order was approved, or its buyer paid for that work
    (an approval names the order, a payment the work: 40 of 40 real payment mails did on 2026-12-25)."""
    if later.stage == "approved" and enquiry.ref:
        return later.ref == enquiry.ref
    return (later.stage == "paid" and bool(later.buyer and enquiry.buyer)
            and buyer_key(later.buyer or "") == buyer_key(enquiry.buyer or "")
            and (not later.work or not enquiry.work or buyer_key(later.work) == buyer_key(enquiry.work)))


def buyers_from(events: Iterable[ims.Event], since: dt.date) -> list[Buyer]:
    """Buyers who enquired on or after ``since``, each with the payments that followed."""
    # Gmail ids grow with time (129 of 129 order mails checked against internalDate on 2026-12-25).
    ordered = sorted((e for e in events if e.platform == "fastwork"), key=lambda e: (e.date, e.mail_id))
    payments: dict[str, list[tuple[int, dt.date, str]]] = defaultdict(list)
    first_at: dict[str, int] = {}  # place of the first enquiry in the mail order: a date alone cannot tell which came first
    newest: dict[str, tuple[int, ims.Event]] = {}
    for at, event in enumerate(ordered):
        if event.stage == "paid" and event.buyer:
            payments[buyer_key(event.buyer)].append((at, event.date, ims.work_type("fastwork", event.work)[0]))
    found: dict[str, Buyer] = {}
    for at, event in enumerate(ordered):
        if event.stage != "ordered" or event.date < since:
            continue
        # An enquiry whose buyer could not be read stands for itself.
        key = buyer_key(event.buyer) if event.buyer else f"ref:{event.ref}"
        buyer = found.setdefault(key, Buyer(key, event.date))
        first_at.setdefault(key, at)
        newest[key] = (at, event)
        buyer.refs.append((event.date, event.ref or "?", ims.work_type("fastwork", event.work)[0]))
    for buyer in found.values():
        history = payments.get(buyer.key, [])
        buyer.returning = any(e.stage in ("paid", "approved") and e.buyer and buyer_key(e.buyer) == buyer.key
                              for e in ordered[:first_at[buyer.key]])
        buyer.unanswered = not any(answers(event, newest[buyer.key][1]) for event in ordered[newest[buyer.key][0] + 1:])
        buyer.paid = [(day, kind) for at, day, kind in history if at > first_at[buyer.key]]
        kinds = {ref: kind for _, ref, kind in buyer.refs}
        buyer.approved = [kinds[e.ref] for e in ordered if e.stage == "approved" and e.ref in kinds]
    return sorted(found.values(), key=lambda b: b.first)


def rate(part: int, whole: int) -> dict[str, Any]:
    return {"part": part, "whole": whole, "rate": round(part / whole, 4) if whole else None,
            "small_sample": whole < SMALL_SAMPLE}


def funnel(buyers: list[Buyer], today: dt.date) -> dict[str, Any]:
    fresh = [b for b in buyers if not b.returning]

    def settled(buyer: Buyer) -> bool:
        return buyer.won or (today - buyer.refs[-1][0]).days > OPEN_DAYS

    def won_of(group: list[Buyer]) -> dict[str, Any]:
        done = [b for b in group if settled(b)]
        return rate(sum(b.won for b in done), len(done))

    kinds: dict[str, dict[str, Any]] = {}
    for kind in sorted({b.kind for b in fresh}):
        mine = [b for b in fresh if b.kind == kind]
        kinds[kind] = {"enquiries": sum(len(b.refs) for b in mine), "buyers": len(mine),
                       "won_any": sum(b.won for b in mine),
                       "won_same_kind": sum(kind != OTHER_WORK and kind in [*(k for _, k in b.paid), *b.approved] for b in mine),
                       "win_rate": won_of(mine)}
    waits = [(b.paid[0][0] - b.first).days for b in fresh if b.paid]  # an approval comes weeks after the payment
    waiting = [{"date": b.refs[-1][0].isoformat(), "ref": b.refs[-1][1], "kind": b.refs[-1][2],
                "days": days} for b in buyers  # someone who paid before waits for an answer to a new enquiry too
               if b.unanswered and (days := (today - b.refs[-1][0]).days) <= OPEN_DAYS]
    return {"enquiries": sum(len(b.refs) for b in buyers), "buyers": len(buyers), "new_buyers": len(fresh),
            "won": sum(b.won for b in fresh), "win_rate": won_of(fresh),
            "unpaid_closed": sum(settled(b) and not b.won for b in fresh),
            "median_days_to_pay": median(waits) if waits else None,
            "kinds": kinds, "waiting": sorted(waiting, key=lambda w: w["days"])}


def lost_reason(activities: Iterable[dict[str, Any]]) -> str | None:
    """The newest ``lost:<reason>`` outcome of a deal; None when missing or not a known reason."""
    found = [(str(a.get("activity_date") or a.get("created_at") or "")[:10], str(a.get("created_at") or ""),
              int(a.get("id") or 0), match.group(1).lower())  # on one day the one written last wins
             for a in activities if (match := LOST_RE.match(str(a.get("outcome") or "")))]
    reason = max(found)[-1] if found else None
    return reason if reason in LOST_REASONS else None


def as_day(value: Any) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def in_period(deals: list[dict[str, Any]], since: dt.date) -> list[dict[str, Any]]:
    """Open deals, and the deals closed on or after ``since`` (no close date: the last change)."""
    return [d for d in deals if d.get("stage") in OPEN_STAGES
            or ((day := as_day(d.get("actual_close_date") or d.get("updated_at"))) and day >= since)]


def service_name(code: Any) -> str:
    """The offer code, or its line's name when the text is not one of ours."""
    return code if code in OFFERS else line_of_code(code)


def full_stages(deals: list[dict[str, Any]]) -> list[str]:
    """Stages the CRM may have cut short: judged on what it sent, before any filter by date."""
    return [stage for stage, count in Counter(d.get("stage") for d in deals).items() if count >= STAGE_CAP]


def pipeline(deals: list[dict[str, Any]], today: dt.date, reasons: dict[int, str | None]) -> dict[str, Any]:
    open_deals = [d for d in deals if d.get("stage") in OPEN_STAGES]
    won = [d for d in deals if d.get("stage") == "closed_won"]
    closed_lost = [d for d in deals if d.get("stage") == "closed_lost"]
    lost = [d for d in closed_lost if reasons.get(d["id"]) not in NOT_A_LOSS]
    value: dict[str, float] = defaultdict(float)
    weighted: dict[str, float] = defaultdict(float)
    for deal in open_deals:
        amount, currency = float(deal.get("deal_value") or 0), deal.get("currency") or "THB"
        value[currency] += amount
        weighted[currency] += amount * float(deal.get("probability") or 0) / 100
    won_thb = [float(d["deal_value"]) for d in won if d.get("deal_value") and (d.get("currency") or "THB") == "THB"]
    return {
        "open": len(open_deals),
        "full_stages": full_stages(deals),
        "stages": {s: n for s in OPEN_STAGES if (n := sum(d["stage"] == s for d in open_deals))},
        "services": dict(Counter(service_name(d.get("service_type")) for d in open_deals).most_common()),
        "sources": dict(Counter(d["source"] if d.get("source") in SOURCES else OTHER_LINE for d in open_deals).most_common()),
        "value": dict(value), "weighted": {k: round(v, 2) for k, v in weighted.items()},
        "never_contacted": sum(not d.get("last_contact_date") for d in open_deals),
        "overdue": [d["id"] for d in open_deals if (day := as_day(d.get("next_action_date"))) and day < today],
        "no_next_step": [d["id"] for d in open_deals if not d.get("next_action")],
        "won": len(won), "lost": len(lost), "win_rate": rate(len(won), len(won) + len(lost)),
        "average_won_thb": round(sum(won_thb) / len(won_thb), 2) if won_thb else None,
        "lost_reasons": dict(Counter(reasons.get(d["id"]) or "not-recorded" for d in closed_lost).most_common()),
    }


def line_of_code(code: Any) -> str:
    head = str(code or "").upper().split("-")[0]
    return next((name for name, codes, _ in LINES if head in codes), OTHER_LINE)


def kind_of_code(code: str) -> str:
    """The income watcher's name for the work of an offer code; the line's name when it has none for it."""
    line = line_of_code(code)
    if line in ("เว็บไซต์และดูแลเว็บ", "รับช่วงงานและพัฒนา") and code != "WEB-1":
        return line  # these lines hold more than the one kind the watcher knows
    return next((kinds[0] for name, _, kinds in LINES if name == line and kinds), line)


def line_of_kind(kind: str) -> str:
    return next((name for name, _, kinds in LINES if kind in kinds or kind == name), OTHER_LINE)


def by_line(kinds: dict[str, dict[str, Any]], deals: list[dict[str, Any]], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enquiries, deals and booked money of each service line, side by side."""
    lines = {name: {"line": name, "enquired": 0, "bought_it": 0, "open": 0, "won": 0, "lost": 0,
                    "value": defaultdict(float), "booked": defaultdict(float)}
             for name in [*(line[0] for line in LINES), OTHER_LINE]}
    for kind, counts in kinds.items():
        lines[line_of_kind(kind)]["enquired"] += counts["buyers"]
        lines[line_of_kind(kind)]["bought_it"] += counts["won_same_kind"]
    for deal in deals:
        item = lines[line_of_code(deal.get("service_type"))]
        if deal.get("stage") in OPEN_STAGES:
            item["open"] += 1
            item["value"][deal.get("currency") or "THB"] += float(deal.get("deal_value") or 0)
        item["won"] += deal.get("stage") == "closed_won"
        item["lost"] += deal.get("stage") == "closed_lost"
    for row in rows:
        lines[line_of_kind(row["kind"])]["booked"][row["currency"]] += row["amount"]
    return [item | {"value": dict(item["value"]), "booked": dict(item["booked"])} for item in lines.values()
            if item["enquired"] or item["open"] or item["won"] or item["lost"] or item["booked"]]


def quote_counts(quotes: list[dict[str, Any]]) -> dict[str, Any]:
    status = Counter(str(q.get("status") or "draft") for q in quotes)
    return {"total": len(quotes), "status": dict(status),
            "accept_rate": rate(status["accepted"], status["accepted"] + status["declined"])}


def corrected_row(row: dict[str, Any], by_id: dict[int, dict[str, Any]]) -> dict[str, Any] | None:
    """The sale a correction, refund or top-up leads back to, through other corrections; None for a sale."""
    found, seen = None, set()
    while (source := by_id.get(ims.source_row_id(row))) and source["id"] not in seen:
        seen.add(source["id"])
        found = row = source
    return found


def money(rows: list[dict[str, Any]], since: dt.date, today: dt.date) -> list[dict[str, Any]]:
    """Booked money per kind of work and currency, ``since`` to ``today`` (corrections and refunds signed)."""
    kinds: dict[tuple[str, str], dict[str, Any]] = {}
    by_id = {row["id"]: row for row in rows if row.get("id")}
    for row in rows:
        day = as_day(row.get("revenue_date"))
        if day is None or not since <= day <= today:
            continue
        corrected = corrected_row(row, by_id)  # it belongs to the work it corrects
        code = next(iter(str((corrected or row).get("source_name") or "").upper().split()), "")
        # An offer code says what was sold, whatever the other words suggest.
        kind = kind_of_code(code) if code in OFFERS else ims.row_work_type(corrected or row)
        key = (kind, row.get("currency") or "THB")
        item = kinds.setdefault(key, {"kind": key[0], "currency": key[1], "sales": 0, "amount": 0.0})
        item["amount"] = round(item["amount"] + ims.signed_amount(row), 2)
        item["sales"] += corrected is None and (row.get("entry_type") or "revenue") == "revenue"
    for item in kinds.values():
        item["average"] = round(item["amount"] / item["sales"], 2) if item["sales"] else None
    return sorted(kinds.values(), key=lambda k: (k["currency"] != "THB", -k["amount"]))


# ---------------------------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------------------------
def rate_text(value: dict[str, Any]) -> str:
    if value["rate"] is None:
        return "ยังไม่มีข้อมูล"
    note = " (ตัวอย่างน้อย)" if value["small_sample"] else ""
    return f"{value['rate'] * 100:.0f}% ({value['part']}/{value['whole']}){note}"


def amounts_text(values: dict[str, float]) -> str:
    return " + ".join(f"{v:,.0f} {'บาท' if k == 'THB' else k}"
                      for k, v in sorted(values.items(), key=lambda kv: (kv[0] != "THB", kv[0]))) or "0 บาท"


def counts_text(values: dict[str, int], labels: dict[str, str] | None = None) -> str:
    return " · ".join(f"{(labels or {}).get(k, k)} {n}" for k, n in values.items()) or "ไม่มี"


def render(report: dict[str, Any]) -> str:
    f, p, q = report["funnel"], report["pipeline"], report["quotes"]
    overdue = f" (ดีล {', '.join('#' + str(i) for i in p['overdue'][:15])})" if p["overdue"] else ""
    out = ["# รายงานการขาย", "",
           f"ช่วง {report['since']} ถึง {report['today']} · สร้างโดย `sales_report.py` อย่าแก้มือ · "
           "หน้านี้ไม่มีชื่อลูกค้า", "", "## คนทักบน Fastwork กลายเป็นเงินแค่ไหน", "",
           f"- ทักหรือกดสั่ง {f['enquiries']} ครั้ง จาก {f['buyers']} ราย เป็นรายใหม่ {f['new_buyers']} ราย",
           f"- รายใหม่ที่จ่ายเงิน {f['won']} ราย · อัตราปิด {rate_text(f['win_rate'])}",
           f"- เกิน {OPEN_DAYS} วันแล้วไม่จ่าย {f['unpaid_closed']} ราย อีเมลไม่บอกเหตุผล"]
    if report["mails_cut"]:
        out.append("- **อ่านอีเมลไม่ครบ** ตัวเลขส่วนนี้จึงต่ำกว่าจริง ให้เพิ่ม limit")
    if f["median_days_to_pay"] is not None:
        out.append(f"- คนที่ซื้อ จ่ายหลังทักครั้งแรก {f['median_days_to_pay']:g} วัน (ค่ากลาง)")
    out += ["", "| งานที่ทักถามครั้งแรก | ทัก (ครั้ง) | คน | ซื้ออะไรก็ได้ | ซื้องานหมวดที่ถาม | อัตราปิด |",
            "|---|---:|---:|---:|---:|---|"]
    out += [f"| {kind} | {k['enquiries']} | {k['buyers']} | {k['won_any']} | {k['won_same_kind']} "
            f"| {rate_text(k['win_rate'])} |"
            for kind, k in sorted(f["kinds"].items(), key=lambda item: -item[1]["buyers"])]
    out += ["", f"### ยังตอบทัน (ไม่เกิน {OPEN_DAYS} วัน ยังไม่จ่าย)", ""]
    out += [f"- {w['ref']} · {w['kind']} · ทักเมื่อ {w['date']} ({w['days']} วันก่อน)" for w in f["waiting"]] or ["- ไม่มี"]
    out += ["", "## ดีลใน CRM", "",
            f"- เปิดอยู่ {p['open']} ดีล มูลค่า {amounts_text(p['value'])} · คิดตามโอกาสปิด {amounts_text(p['weighted'])}",
            f"- ขั้น: {counts_text(p['stages'], STAGE_TH)}",
            f"- บริการ: {counts_text(p['services'])}",
            f"- ที่มา: {counts_text(p['sources'])}",
            f"- ยังไม่เคยติดต่อ {p['never_contacted']} · เลยวันนัดทำต่อ {len(p['overdue'])}{overdue}"
            f" · ไม่มีขั้นต่อไป {len(p['no_next_step'])}",
            f"- ปิดได้ {p['won']} · ไม่ได้งาน {p['lost']} · อัตราปิด {rate_text(p['win_rate'])}"]
    if p["full_stages"]:
        out.append(f"- ขั้นที่มีตั้งแต่ {STAGE_CAP} ดีล อ่านได้ไม่ครบ: {', '.join(p['full_stages'])}")
    if p["average_won_thb"] is not None:
        out.append(f"- ดีลที่ปิดได้เฉลี่ย {p['average_won_thb']:,.0f} บาท")
    if p["lost_reasons"]:
        out.append(f"- เหตุผลที่ปิดโดยไม่ได้งาน: {counts_text(p['lost_reasons'], LOST_REASONS | {'not-recorded': 'ไม่ได้จดไว้'})}")
    out += ["", "## แต่ละบริการ ตั้งแต่คนทักถึงเงินเข้า", "",
            "| บริการ | รายใหม่ทัก Fastwork | ซื้องานหมวดที่ถาม | ดีลเปิด | มูลค่าดีลเปิด | ปิดได้ | ไม่ได้งาน | เงินลงบัญชี |",
            "|---|---:|---:|---:|---:|---:|---:|---:|"]
    out += [f"| {n['line']} | {n['enquired']} | {n['bought_it']} | {n['open']} | {amounts_text(n['value'])} | {n['won']} "
            f"| {n['lost']} | {amounts_text(n['booked'])} |" for n in report["lines"]]
    out += ["", "## ใบเสนอราคา", "", f"- ทั้งหมด {q['total']} ใบ: {counts_text(q['status'], QUOTE_TH)}",
            f"- ลูกค้ารับ {rate_text(q['accept_rate'])}"
            + (f" · นับได้แค่ {QUOTE_CAP} ใบล่าสุด" if report["quotes_cut"] else ""), "", "## เงินที่ลงบัญชีแล้ว", "",
            "| งาน | รายการรับเงิน | รวม | เฉลี่ยต่อรายการ |", "|---|---:|---:|---:|"]
    for k in report["money"]:
        unit = "บาท" if k["currency"] == "THB" else k["currency"]
        average = f"{k['average']:,.0f} {unit}" if k["average"] is not None else "-"
        out.append(f"| {k['kind']} | {k['sales']} | {k['amount']:,.0f} {unit} | {average} |")
    out += ["", "## จดเหตุผลเมื่อไม่ได้งาน", "",
            "บันทึกกิจกรรมในดีล ให้ช่อง outcome ขึ้นต้นด้วย `lost:` ตามด้วยรหัส เช่น `lost:price`", ""]
    out += [f"- `{code}` {label}" for code, label in LOST_REASONS.items()]
    return "\n".join(out) + "\n"


def page(body: str, current: bytes | None, today: dt.date) -> str:
    created = re.search(rb"^created: (\d{4}-\d\d-\d\d)", current or b"", re.MULTILINE)
    return "\n".join(["---", "title: รายงานการขาย", "status: active", "tags: [sales, report, generated]",
                      f"created: {created.group(1).decode() if created else today.isoformat()}",
                      f"updated: {today.isoformat()}",
                      "description: คนทัก ดีล ใบเสนอราคา และเงินจริงในหน้าเดียว สร้างจาก Fastwork, CRM และบัญชีรายได้",
                      "---", "", body])


def collect(crm: Any, gmail: Any, since: dt.date, today: dt.date, limit: int = 1500) -> dict[str, Any]:
    fastwork = [s for s in ims.SOURCES if s["platform"] == "fastwork"]
    events, gaps, counts = ims.read_events(gmail, since - dt.timedelta(days=HISTORY_DAYS), None, limit, sources=fastwork)
    every_deal, quotes = crm.deals(), crm.quotes()
    deals = in_period(every_deal, since)
    # The CRM also returns the client's notes from other deals: only this deal's own count.
    reasons = {d["id"]: lost_reason(a for a in crm.deal_activities(d["id"]) if a.get("deal_id") == d["id"])
               for d in deals if d.get("stage") == "closed_lost"}
    rows, _ = crm.revenue_all()  # all years: a correction needs the older sale it belongs to
    path, booked = funnel(buyers_from(events, since), today), money(rows, since, today)
    return {"since": since.isoformat(), "today": today.isoformat(), "unread_mails": len(gaps),
            "mails_cut": counts.get("fastwork", 0) >= limit, "quotes_cut": len(quotes) >= QUOTE_CAP,
            "funnel": path, "pipeline": pipeline(deals, today, reasons) | {"full_stages": full_stages(every_deal)}, "lines": by_line(
                path["kinds"], [d for d in deals if reasons.get(d["id"]) not in NOT_A_LOSS], booked),
            "quotes": quote_counts([q for q in quotes if (day := as_day(q.get("created_at"))) and day >= since]),
            "money": booked}


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--since", type=dt.date.fromisoformat, help="first day (default: 1 January of this year)")
    parser.add_argument("--json", action="store_true", help="machine output")
    parser.add_argument("--publish", action="store_true", help=f"write {REPORT_PATH} to the knowledge store")
    args = parser.parse_args(list(argv) if argv is not None else None)
    today = dt.datetime.now(ims.BANGKOK).date()
    since = args.since or today.replace(month=1, day=1)

    from crm_ledger import open_crm_ledger  # noqa: PLC0415 - credentials only when really reading
    report = collect(open_crm_ledger(), ims.Gmail(), since, today)
    body = render(report)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else body)
    if args.publish:
        from knowledge_store import open_store  # noqa: PLC0415
        store = open_store(diary=False)  # the diary's opt-out does not cover this page
        if store is None:
            print("sales-report: the knowledge store is not configured", file=sys.stderr)
            return 2
        found = store.get(REPORT_PATH)
        version = store.put(REPORT_PATH, page(body, found[0] if found else None, today).encode("utf-8"),
                            if_version=found[1] if found else 0)
        print(f"sales-report: published {REPORT_PATH} v{version}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
